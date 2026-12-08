"""Geometry problem authoring and time-stamped handwriting events."""

from __future__ import annotations

import io
import hashlib
import logging
import os
import re
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from openpyxl import load_workbook
from pydantic import BaseModel, Field
from google.cloud import storage

from .geometry_ai import ChunkTranscript, assess_chunks, chunk_strokes, feedback_message, public_chunk, transcribe_chunks

router = APIRouter(prefix="/geometry", tags=["geometry"])
logger = logging.getLogger(__name__)


def db():
    from .main import db as main_db
    return main_db()


def now():
    return datetime.now(timezone.utc).isoformat()


def record(snapshot):
    return {"id": snapshot.id, **(snapshot.to_dict() or {})}


def principal(authorization: str = Header(default="")):
    from .main import principal as main_principal
    return main_principal(authorization)


def require_editor(user=Depends(principal)):
    if user["role"] not in {"admin", "teacher"}:
        raise HTTPException(403, "교사와 관리자만 사용할 수 있습니다.")
    return user


def can_read_group(user, group_id):
    if user["role"] != "admin" and group_id not in user.get("group_ids", []):
        raise HTTPException(403, "이 그룹을 볼 권한이 없습니다.")


class ProblemIn(BaseModel):
    stem: str = Field(min_length=1, max_length=10000)
    solution: str = Field(min_length=1, max_length=10000)
    answer: str = Field(min_length=1, max_length=2000)
    scaffolding: str = Field(default="", max_length=5000)
    cognitive_attribute: str = Field(default="", max_length=500)
    misconception: str = Field(default="", max_length=2000)
    difficulty: str = Field(default="", max_length=100)
    image_url: str = ""


class SetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["formative", "summative"]
    problem_ids: list[str] = Field(min_length=1, max_length=100)
    group_ids: list[str] = Field(min_length=1, max_length=100)


class PointIn(BaseModel):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    t: int = Field(ge=0)


class EventIn(BaseModel):
    id: str = Field(pattern=r"^[a-f0-9-]{36}$")
    type: Literal["stroke", "erase"]
    area: Literal["worksheet"] = "worksheet"
    points: list[PointIn] = Field(default_factory=list, max_length=1000)
    stroke_id: str | None = None
    started_at: str = Field(max_length=40)
    ended_at: str = Field(max_length=40)


class AnswerIn(BaseModel):
    answer: str = Field(max_length=2000)


def editor_groups(user):
    return None if user["role"] == "admin" else set(user.get("group_ids", []))


def problem_fields(body: ProblemIn):
    data = body.model_dump()
    if any(not data[key].strip() for key in ("stem", "solution", "answer")):
        raise HTTPException(400, "문제 글, 풀이, 정답을 입력하세요.")
    if data["image_url"] and not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", data["image_url"]):
        raise HTTPException(400, "이미지는 먼저 업로드한 파일을 선택하세요.")
    return {key: value.strip() if isinstance(value, str) else value for key, value in data.items()}


@router.get("/editor")
def editor(user=Depends(require_editor)):
    store = db()
    allowed = editor_groups(user)
    return {
        "problems": [record(s) for s in store.collection("geometry_problems").stream()],
        "sets": [record(s) for s in store.collection("geometry_sets").stream()
                 if allowed is None or set(s.to_dict().get("group_ids", [])) & allowed],
        "groups": [record(s) for s in store.collection("groups").stream()
                   if allowed is None or s.id in allowed],
    }


@router.post("/problems")
def create_problem(body: ProblemIn, user=Depends(require_editor)):
    ref = db().collection("geometry_problems").document()
    item = {**problem_fields(body), "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@router.post("/problems/import")
async def import_problems(file: UploadFile = File(...), user=Depends(require_editor)):
    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(400, "Excel .xlsx 파일을 선택하세요.")
    data = await file.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(400, "Excel 파일은 5MB 이하만 올릴 수 있습니다.")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        headers = [str(value or "").strip().lower().replace(" ", "_") for value in next(rows)]
        required = set(ProblemIn.model_fields) - {"image_url"}
        if not required.issubset(headers):
            raise ValueError("필수 열: " + ", ".join(sorted(required)))
        problems = []
        for row_number, row in enumerate(rows, start=2):
            if not any(value is not None and str(value).strip() for value in row):
                continue
            if len(problems) >= 200:
                raise ValueError("한 번에 200문제까지만 올릴 수 있습니다.")
            values = dict(zip(headers, row))
            try:
                body = ProblemIn(**{key: str(values.get(key) or "") for key in ProblemIn.model_fields})
                problems.append(problem_fields(body))
            except Exception as exc:
                raise ValueError(f"{row_number}행을 확인하세요: {exc}") from exc
        workbook.close()
    except Exception as exc:
        raise HTTPException(400, f"Excel 파일을 읽을 수 없습니다: {exc}") from None
    if not problems:
        raise HTTPException(400, "등록할 문제가 없습니다.")
    store = db()
    batch = store.batch()
    for fields in problems:
        ref = store.collection("geometry_problems").document()
        batch.set(ref, {**fields, "created_by": user["id"], "created_at": now()})
    batch.commit()
    return {"created": len(problems)}


@router.post("/sets")
def create_set(body: SetIn, user=Depends(require_editor)):
    store = db()
    if not body.name.strip():
        raise HTTPException(400, "세트 이름을 입력하세요.")
    if len(set(body.problem_ids)) != len(body.problem_ids) or len(set(body.group_ids)) != len(body.group_ids):
        raise HTTPException(400, "문제와 그룹을 중복 없이 선택하세요.")
    allowed = editor_groups(user)
    for group_id in body.group_ids:
        if allowed is not None and group_id not in allowed:
            raise HTTPException(403, "담당하지 않는 그룹입니다.")
        if not store.collection("groups").document(group_id).get().exists:
            raise HTTPException(400, "선택한 그룹이 없습니다.")
    for problem_id in body.problem_ids:
        if not store.collection("geometry_problems").document(problem_id).get().exists:
            raise HTTPException(400, "선택한 문제가 없습니다.")
    ref = store.collection("geometry_sets").document()
    item = {**body.model_dump(), "name": body.name.strip(), "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


def assigned_set(set_id, user):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 문제를 풀 수 있습니다.")
    snap = db().collection("geometry_sets").document(set_id).get()
    if not snap.exists:
        raise HTTPException(404, "문제 세트가 없습니다.")
    item = record(snap)
    if user.get("group_id") not in item["group_ids"]:
        raise HTTPException(403, "배정되지 않은 문제 세트입니다.")
    return item


def assigned_problem(set_id, problem_id, user):
    study_set = assigned_set(set_id, user)
    if problem_id not in study_set["problem_ids"]:
        raise HTTPException(404, "세트에 없는 문제입니다.")
    return study_set


def attempt_ref(set_id, problem_id, user_id):
    return db().collection("geometry_attempts").document(f"{set_id}_{user_id}_{problem_id}")


@router.get("/my")
def my_sets(user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 볼 수 있습니다.")
    return [{"id": s.id, **s.to_dict()} for s in db().collection("geometry_sets").stream()
            if user.get("group_id") in s.to_dict().get("group_ids", [])]


@router.get("/sets/{set_id}")
def student_set(set_id: str, user=Depends(principal)):
    study_set = assigned_set(set_id, user)
    problems = []
    for problem_id in study_set["problem_ids"]:
        snap = db().collection("geometry_problems").document(problem_id).get()
        if not snap.exists:
            raise HTTPException(409, "세트의 문제가 삭제되었습니다.")
        item = snap.to_dict()
        attempt = attempt_ref(set_id, problem_id, user["id"]).get().to_dict() or {}
        problems.append({"id": problem_id, "stem": item["stem"], "image_url": item.get("image_url", ""),
                         "answer": attempt.get("answer", ""), "answer_saved_at": attempt.get("answer_saved_at")})
    return {"id": set_id, "name": study_set["name"], "kind": study_set["kind"], "problems": problems}


@router.get("/sets/{set_id}/problems/{problem_id}/events")
def student_events(set_id: str, problem_id: str, user=Depends(principal)):
    assigned_problem(set_id, problem_id, user)
    return sorted([record(s) for s in attempt_ref(set_id, problem_id, user["id"]).collection("events").stream()],
                  key=lambda item: (item.get("received_at", ""), item["id"]))


@router.post("/sets/{set_id}/problems/{problem_id}/events")
def add_event(set_id: str, problem_id: str, body: EventIn, user=Depends(principal)):
    assigned_problem(set_id, problem_id, user)
    ref = attempt_ref(set_id, problem_id, user["id"])
    events = ref.collection("events")
    existing = events.document(body.id).get()
    if existing.exists:
        return record(existing)
    if body.type == "stroke" and not body.points:
        raise HTTPException(400, "빈 획은 저장할 수 없습니다.")
    if body.type == "erase":
        if not body.stroke_id or not events.document(body.stroke_id).get().exists:
            raise HTTPException(400, "지울 획을 찾을 수 없습니다.")
    elif body.stroke_id:
        raise HTTPException(400, "획 이벤트에 지울 대상이 지정되었습니다.")
    item = {**body.model_dump(exclude={"id"}), "received_at": now()}
    events.document(body.id).set(item)
    ref.set({"set_id": set_id, "problem_id": problem_id, "student_id": user["id"],
             "group_id": user.get("group_id"), "last_activity_at": item["received_at"]}, merge=True)
    return {"id": body.id, **item}


@router.put("/sets/{set_id}/problems/{problem_id}/answer")
def save_answer(set_id: str, problem_id: str, body: AnswerIn, user=Depends(principal)):
    assigned_problem(set_id, problem_id, user)
    ref = attempt_ref(set_id, problem_id, user["id"])
    item = {"set_id": set_id, "problem_id": problem_id, "student_id": user["id"],
            "group_id": user.get("group_id"), "answer": body.answer, "answer_saved_at": now()}
    ref.set(item, merge=True)
    return item


@router.post("/sets/{set_id}/problems/{problem_id}/help/{kind}")
def get_help(set_id: str, problem_id: str, kind: str, user=Depends(principal)):
    study_set = assigned_problem(set_id, problem_id, user)
    if study_set["kind"] != "formative":
        raise HTTPException(403, "총괄평가에는 도움받기가 없습니다.")
    if kind not in {"fixed", "hint", "box", "error"}:
        raise HTTPException(404, "없는 도움 유형입니다.")
    problem = db().collection("geometry_problems").document(problem_id).get().to_dict() or {}
    ref = attempt_ref(set_id, problem_id, user["id"])
    if kind == "fixed":
        message = problem.get("scaffolding", "")
        if not message:
            raise HTTPException(409, "이 문제에 등록된 스캐폴딩 문구가 없습니다.")
        item = {"kind": kind, "message": message, "provided_at": now(), "boxes": []}
    else:
        if not os.getenv("OPENAI_API_KEY"):
            raise HTTPException(503, "OPENAI_API_KEY 설정이 필요합니다.")
        events = sorted([record(s) for s in ref.collection("events").stream()],
                        key=lambda event: (event.get("received_at", ""), event["id"]))
        chunks = chunk_strokes(events)
        if not chunks:
            raise HTTPException(409, "손글씨 풀이를 먼저 작성하세요.")
        event_ids = {event["id"] for event in events}
        problem_image = None
        if problem.get("image_url"):
            bucket_name = os.getenv("IMAGE_BUCKET")
            if not bucket_name:
                raise HTTPException(503, "문제 그림을 읽기 위한 IMAGE_BUCKET 설정이 필요합니다.")
            asset_id = problem["image_url"]
            mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[asset_id.split(".")[-1]]
            try:
                data = storage.Client().bucket(bucket_name).blob(f"modeling/{asset_id}").download_as_bytes()
                problem_image = (data, mime)
            except Exception:
                logger.warning("Geometry problem image could not be loaded")
                raise HTTPException(503, "문제 그림을 읽지 못했습니다.") from None
        try:
            vision_model = os.getenv("GEOMETRY_VISION_MODEL", "gpt-6.2-sol")
            cache = ref.collection("transcriptions")
            cached = {}
            missing = []
            for chunk in chunks:
                fingerprint = hashlib.sha256((vision_model + ":" + ":".join(chunk["stroke_ids"])).encode()).hexdigest()
                chunk["fingerprint"] = fingerprint
                saved = cache.document(fingerprint).get().to_dict()
                if saved:
                    cached[chunk["id"]] = ChunkTranscript(chunk_id=chunk["id"], text=saved["text"],
                                                            uncertain=saved["uncertain"])
                else:
                    missing.append(chunk)
            if missing:
                for entry in transcribe_chunks(missing):
                    cached[entry.chunk_id] = entry
            transcripts = [cached[chunk["id"]] for chunk in chunks]
            for chunk in missing:
                entry = cached[chunk["id"]]
                cache.document(chunk["fingerprint"]).set({"chunk_id": chunk["id"], "stroke_ids": chunk["stroke_ids"],
                                                           "text": entry.text, "uncertain": entry.uncertain,
                                                           "model": vision_model, "created_at": now()})
            own_answer = ref.get().to_dict() or {}
            assessment = assess_chunks({**problem, "student_answer": own_answer.get("answer", "")},
                                       transcripts, kind, problem_image)
        except Exception:
            logger.exception("Geometry AI help failed")
            raise HTTPException(503, "AI 도움을 생성하지 못했습니다. 잠시 후 다시 시도하세요.") from None
        current_ids = {snap.id for snap in ref.collection("events").stream()}
        if current_ids != event_ids:
            raise HTTPException(409, "분석 중 풀이가 바뀌었습니다. 도움을 다시 요청하세요.")
        boxes = [public_chunk(chunk) for chunk in chunks if chunk["id"] in assessment.error_chunk_ids]
        if kind != "box" or assessment.status != "incorrect":
            boxes = []
        item = {"kind": kind, "message": feedback_message(assessment, kind), "provided_at": now(),
                "status": assessment.status, "boxes": boxes, "error_chunk_ids": assessment.error_chunk_ids,
                "chunks": [public_chunk(chunk) for chunk in chunks],
                "transcriptions": [entry.model_dump() for entry in transcripts],
                "vision_model": os.getenv("GEOMETRY_VISION_MODEL", "gpt-6.2-sol"),
                "reasoning_model": os.getenv("GEOMETRY_REASONING_MODEL", "gpt-6.2-astra")}
    help_ref = ref.collection("helps").document()
    help_ref.set(item)
    ref.set({"set_id": set_id, "problem_id": problem_id, "student_id": user["id"],
             "group_id": user.get("group_id"), "last_activity_at": item["provided_at"]}, merge=True)
    return {"id": help_ref.id, **item}


@router.get("/groups/{group_id}/results")
def group_results(group_id: str, user=Depends(require_editor)):
    can_read_group(user, group_id)
    store = db()
    if not store.collection("groups").document(group_id).get().exists:
        raise HTTPException(404, "그룹이 없습니다.")
    students = [record(s) for s in store.collection("users").where("group_id", "==", group_id).stream()]
    sets = [record(s) for s in store.collection("geometry_sets").stream()
            if group_id in s.to_dict().get("group_ids", [])]
    attempts = []
    for study_set in sets:
        for student in students:
            for problem_id in study_set["problem_ids"]:
                snap = attempt_ref(study_set["id"], problem_id, student["id"]).get()
                if snap.exists:
                    item = record(snap)
                    item["help_count"] = sum(1 for _ in snap.reference.collection("helps").stream())
                    attempts.append(item)
    return {"students": students, "sets": sets, "attempts": attempts}


@router.get("/groups/{group_id}/attempts/{attempt_id}")
def attempt_detail(group_id: str, attempt_id: str, user=Depends(require_editor)):
    can_read_group(user, group_id)
    snap = db().collection("geometry_attempts").document(attempt_id).get()
    if not snap.exists or snap.get("group_id") != group_id:
        raise HTTPException(404, "풀이 기록이 없습니다.")
    return {"attempt": record(snap),
            "problem": {key: value for key, value in
                        (db().collection("geometry_problems").document(snap.get("problem_id")).get().to_dict() or {}).items()
                        if key in {"stem", "image_url"}},
            "events": sorted([record(s) for s in snap.reference.collection("events").stream()],
                             key=lambda item: (item.get("received_at", ""), item["id"])),
            "helps": sorted([record(s) for s in snap.reference.collection("helps").stream()],
                            key=lambda item: item.get("provided_at", ""))}
