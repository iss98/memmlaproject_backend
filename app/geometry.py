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

from .geometry_ai import BOX_GAP, IDLE_MS, ChunkTranscript, assess_chunks, chunk_strokes, feedback_message, public_chunk, transcribe_chunks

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
    cognitive_attribute_ids: list[str] = Field(default_factory=list, max_length=30)
    misconception_ids: list[str] = Field(default_factory=list, max_length=30)
    difficulty: Literal["easy", "medium", "difficult"]
    image_url: str = ""


class CatalogIn(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    description: str = Field(default="", max_length=2000)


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
    brush: Literal["pen", "highlighter"] = "pen"
    color: str = Field(default="#173f5c", pattern=r"^#[0-9a-fA-F]{6}$")
    stroke_width: float = Field(default=2.5, ge=1, le=48)
    started_at: str = Field(max_length=40)
    ended_at: str = Field(max_length=40)


class AnswerIn(BaseModel):
    answer: str = Field(max_length=2000)


class HelpfulnessIn(BaseModel):
    rating: Literal[1, 2, 3, 4]


SCAFFOLD_KINDS = ("fixed", "hint", "box", "error")


def student_order_key(name: str):
    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
                 for part in re.split(r"(\d+)", name))


def scaffold_kind(study_set, problem_id, student_id):
    if study_set["kind"] != "formative":
        return None
    rotation = study_set.get("scaffold_rotation_by_student", {}).get(student_id)
    if rotation is None:
        digest = hashlib.sha256(f'{study_set["id"]}:{student_id}'.encode()).digest()
        rotation = int.from_bytes(digest[:4], "big") % 4
    return SCAFFOLD_KINDS[(study_set["problem_ids"].index(problem_id) + rotation) % 4]


def editor_groups(user):
    return None if user["role"] == "admin" else set(user.get("group_ids", []))


CATALOG_COLLECTIONS = {
    "attributes": "geometry_cognitive_attributes",
    "misconceptions": "geometry_misconceptions",
}


def catalog_collection(store, kind: str):
    if kind not in CATALOG_COLLECTIONS:
        raise HTTPException(404, "없는 분류입니다.")
    return store.collection(CATALOG_COLLECTIONS[kind])


def catalog_fields(body: CatalogIn):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "이름을 입력하세요.")
    return {"name": name, "description": body.description.strip()}


def ensure_unique_catalog_name(collection, name: str, exclude_id: str | None = None):
    if any(s.id != exclude_id and (s.to_dict() or {}).get("name", "").casefold() == name.casefold()
           for s in collection.stream()):
        raise HTTPException(409, "같은 이름이 이미 등록되어 있습니다.")


def problem_fields(body: ProblemIn, store):
    data = body.model_dump()
    if any(not data[key].strip() for key in ("stem", "solution", "answer")):
        raise HTTPException(400, "문제 글, 풀이, 정답을 입력하세요.")
    if data["image_url"] and not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", data["image_url"]):
        raise HTTPException(400, "이미지는 먼저 업로드한 파일을 선택하세요.")
    for key, kind in (("cognitive_attribute_ids", "attributes"), ("misconception_ids", "misconceptions")):
        if len(set(data[key])) != len(data[key]):
            raise HTTPException(400, "인지요소와 오개념을 중복 없이 선택하세요.")
        collection = catalog_collection(store, kind)
        if any(not collection.document(item_id).get().exists for item_id in data[key]):
            raise HTTPException(400, "등록되지 않은 인지요소 또는 오개념이 있습니다.")
    return {key: value.strip() if isinstance(value, str) else value for key, value in data.items()}


def problem_ai_context(problem, store):
    context = dict(problem)
    context["cognitive_attributes"] = problem.get("cognitive_attribute", "")
    for ids_key, kind, result_key in (("cognitive_attribute_ids", "attributes", "cognitive_attributes"),
                                       ("misconception_ids", "misconceptions", "misconception")):
        if ids_key in problem:
            collection = catalog_collection(store, kind)
            context[result_key] = "; ".join((collection.document(item_id).get().to_dict() or {}).get("name", "")
                                            for item_id in problem[ids_key])
    return context


@router.get("/editor")
def editor(user=Depends(require_editor)):
    store = db()
    allowed = editor_groups(user)
    return {
        "problems": [record(s) for s in store.collection("geometry_problems").stream()],
        "attributes": [record(s) for s in catalog_collection(store, "attributes").stream()],
        "misconceptions": [record(s) for s in catalog_collection(store, "misconceptions").stream()],
        "sets": [{**record(s), "has_attempts": set_has_attempts(store, s.id),
                  "can_edit": allowed is None or set(s.to_dict().get("group_ids", [])) <= allowed}
                 for s in store.collection("geometry_sets").stream()
                 if allowed is None or set(s.to_dict().get("group_ids", [])) & allowed],
        "groups": [record(s) for s in store.collection("groups").stream()
                   if allowed is None or s.id in allowed],
    }


@router.post("/catalog/{kind}")
def create_catalog_item(kind: str, body: CatalogIn, user=Depends(require_editor)):
    collection = catalog_collection(db(), kind)
    fields = catalog_fields(body)
    ensure_unique_catalog_name(collection, fields["name"])
    ref = collection.document()
    item = {**fields, "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@router.put("/catalog/{kind}/{item_id}")
def update_catalog_item(kind: str, item_id: str, body: CatalogIn, _user=Depends(require_editor)):
    collection = catalog_collection(db(), kind)
    ref = collection.document(item_id)
    if not ref.get().exists:
        raise HTTPException(404, "인지요소 또는 오개념을 찾을 수 없습니다.")
    fields = catalog_fields(body)
    ensure_unique_catalog_name(collection, fields["name"], item_id)
    ref.set({**fields, "updated_at": now()}, merge=True)
    return record(ref.get())


@router.post("/problems")
def create_problem(body: ProblemIn, user=Depends(require_editor)):
    store = db()
    ref = store.collection("geometry_problems").document()
    item = {**problem_fields(body, store), "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@router.put("/problems/{problem_id}")
def update_problem(problem_id: str, body: ProblemIn, _user=Depends(require_editor)):
    store = db()
    ref = store.collection("geometry_problems").document(problem_id)
    if not ref.get().exists:
        raise HTTPException(404, "기하 문제를 찾을 수 없습니다.")
    if not body.scaffolding.strip() and any(
        snap.get("kind") == "formative" and problem_id in snap.get("problem_ids")
        for snap in store.collection("geometry_sets").stream()
    ):
        raise HTTPException(409, "형성평가 세트에 배정된 문제는 고정 스캐폴딩 문구를 비울 수 없습니다.")
    ref.set({**problem_fields(body, store), "updated_at": now()}, merge=True)
    return record(ref.get())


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
        required = {"stem", "solution", "answer", "difficulty"}
        if not required.issubset(headers):
            raise ValueError("필수 열: " + ", ".join(sorted(required)))
        store = db()
        lookups = {}
        for kind in ("attributes", "misconceptions"):
            lookups[kind] = {(s.to_dict() or {}).get("name", "").casefold(): s.id
                             for s in catalog_collection(store, kind).stream()}
        problems = []
        for row_number, row in enumerate(rows, start=2):
            if not any(value is not None and str(value).strip() for value in row):
                continue
            if len(problems) >= 200:
                raise ValueError("한 번에 200문제까지만 올릴 수 있습니다.")
            values = dict(zip(headers, row))
            try:
                def named_ids(column, kind):
                    names = [name.strip() for name in str(values.get(column) or "").split(";") if name.strip()]
                    missing = [name for name in names if name.casefold() not in lookups[kind]]
                    if missing:
                        raise ValueError(f"미등록 {column}: {', '.join(missing)}")
                    return [lookups[kind][name.casefold()] for name in names]
                body = ProblemIn(
                    stem=str(values.get("stem") or ""), solution=str(values.get("solution") or ""),
                    answer=str(values.get("answer") or ""), scaffolding=str(values.get("scaffolding") or ""),
                    cognitive_attribute_ids=named_ids("cognitive_attribute", "attributes"),
                    misconception_ids=named_ids("misconception", "misconceptions"),
                    difficulty=str(values.get("difficulty") or "").strip().lower(),
                    image_url=str(values.get("image_url") or ""),
                )
                problems.append(problem_fields(body, store))
            except Exception as exc:
                raise ValueError(f"{row_number}행을 확인하세요: {exc}") from exc
        workbook.close()
    except Exception as exc:
        raise HTTPException(400, f"Excel 파일을 읽을 수 없습니다: {exc}") from None
    if not problems:
        raise HTTPException(400, "등록할 문제가 없습니다.")
    batch = store.batch()
    for fields in problems:
        ref = store.collection("geometry_problems").document()
        batch.set(ref, {**fields, "created_by": user["id"], "created_at": now()})
    batch.commit()
    return {"created": len(problems)}


@router.post("/sets")
def create_set(body: SetIn, user=Depends(require_editor)):
    store = db()
    fields = set_fields(body, user, store)
    ref = store.collection("geometry_sets").document()
    item = {**fields, "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


def set_has_attempts(store, set_id):
    return any(store.collection("geometry_attempts").where("set_id", "==", set_id).limit(1).stream())


def set_fields(body: SetIn, user, store):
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
    if len(body.problem_ids) % 4:
        raise HTTPException(400, "문제 세트는 4의 배수로 문제를 선택하세요.")
    for problem_id in body.problem_ids:
        problem_snap = store.collection("geometry_problems").document(problem_id).get()
        if not problem_snap.exists:
            raise HTTPException(400, "선택한 문제가 없습니다.")
        if body.kind == "formative" and not (problem_snap.to_dict() or {}).get("scaffolding", "").strip():
            raise HTTPException(400, "형성평가의 모든 문제에 고정 스캐폴딩 문구를 입력하세요.")
    rotations = {}
    for group_id in body.group_ids:
        students = sorted((record(s) for s in store.collection("users").where("group_id", "==", group_id).stream()
                           if (s.to_dict() or {}).get("role") == "student"),
                          key=lambda item: (student_order_key(item.get("display_name") or item["id"]), item["id"]))
        rotations.update({student["id"]: index % 4 for index, student in enumerate(students)})
    return {**body.model_dump(), "name": body.name.strip(), "scaffold_scheme_version": 1,
            "scaffold_rotation_by_student": rotations}


@router.put("/sets/{set_id}")
def update_set(set_id: str, body: SetIn, user=Depends(require_editor)):
    store = db()
    ref = store.collection("geometry_sets").document(set_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(404, "문제 세트가 없습니다.")
    current = snap.to_dict()
    allowed = editor_groups(user)
    if allowed is not None and not set(current.get("group_ids", [])) <= allowed:
        raise HTTPException(403, "담당하지 않는 그룹이 포함된 세트입니다.")
    changed_assignment = any(getattr(body, key) != current.get(key) for key in ("kind", "problem_ids", "group_ids"))
    if changed_assignment and set_has_attempts(store, set_id):
        raise HTTPException(409, "학생 풀이가 시작된 세트는 이름만 수정할 수 있습니다.")
    if changed_assignment:
        fields = set_fields(body, user, store)
    else:
        if not body.name.strip():
            raise HTTPException(400, "세트 이름을 입력하세요.")
        fields = {"name": body.name.strip()}
    ref.set({**fields, "updated_at": now()}, merge=True)
    return record(ref.get())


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
    if study_set["kind"] == "formative":
        progress = set_progress_ref(set_id, user["id"]).get().to_dict() or {}
        pending_problem_id = progress.get("pending_rating_problem_id")
        if pending_problem_id and pending_problem_id != problem_id:
            raise HTTPException(409, "제출한 문제의 도움 정도를 먼저 응답하세요.")
    return study_set


def attempt_ref(set_id, problem_id, user_id):
    return db().collection("geometry_attempts").document(f"{set_id}_{user_id}_{problem_id}")


def set_progress_ref(set_id, user_id):
    return db().collection("geometry_set_progress").document(f"{set_id}_{user_id}")


def attempt_problem(ref, problem_id):
    attempt = ref.get().to_dict() or {}
    if attempt.get("problem_snapshot"):
        return attempt["problem_snapshot"], False
    snap = db().collection("geometry_problems").document(problem_id).get()
    if not snap.exists:
        raise HTTPException(409, "세트의 문제가 삭제되었습니다.")
    return snap.to_dict(), True


@router.get("/my")
def my_sets(user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 볼 수 있습니다.")
    return [{"id": s.id, "name": s.get("name"), "kind": s.get("kind"),
             "problem_ids": s.get("problem_ids")}
            for s in db().collection("geometry_sets").stream()
            if user.get("group_id") in s.to_dict().get("group_ids", [])]


@router.get("/sets/{set_id}")
def student_set(set_id: str, user=Depends(principal)):
    study_set = assigned_set(set_id, user)
    problems = []
    for problem_id in study_set["problem_ids"]:
        ref = attempt_ref(set_id, problem_id, user["id"])
        item, _ = attempt_problem(ref, problem_id)
        attempt = ref.get().to_dict() or {}
        helps = [record(s) for s in ref.collection("helps").stream()]
        problems.append({"id": problem_id, "stem": item["stem"], "image_url": item.get("image_url", ""),
                         "answer": attempt.get("answer", ""), "answer_saved_at": attempt.get("answer_saved_at"),
                         "submitted_at": attempt.get("submitted_at"),
                         "helpfulness_rating": attempt.get("helpfulness_rating"),
                         "help": helps[0] if helps else None})
    return {"id": set_id, "name": study_set["name"], "kind": study_set["kind"], "problems": problems}


@router.get("/sets/{set_id}/problems/{problem_id}/events")
def student_events(set_id: str, problem_id: str, user=Depends(principal)):
    assigned_problem(set_id, problem_id, user)
    return sorted([record(s) for s in attempt_ref(set_id, problem_id, user["id"]).collection("events").stream()],
                  key=lambda item: (item.get("received_at", ""), item["id"]))


@router.post("/sets/{set_id}/problems/{problem_id}/events")
def add_event(set_id: str, problem_id: str, body: EventIn, user=Depends(principal)):
    study_set = assigned_problem(set_id, problem_id, user)
    ref = attempt_ref(set_id, problem_id, user["id"])
    attempt = ref.get().to_dict() or {}
    if attempt.get("submitted_at"):
        raise HTTPException(409, "제출한 문제는 수정할 수 없습니다.")
    if study_set["kind"] == "formative" and (
        attempt.get("help_kind") or any(ref.collection("helps").limit(1).stream())
    ):
        raise HTTPException(409, "도움을 받은 뒤에는 손글씨를 수정할 수 없습니다.")
    problem, first_activity = attempt_problem(ref, problem_id)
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
             "group_id": user.get("group_id"), "last_activity_at": item["received_at"],
             **({"problem_snapshot": problem} if first_activity else {})}, merge=True)
    return {"id": body.id, **item}


@router.put("/sets/{set_id}/problems/{problem_id}/answer")
def save_answer(set_id: str, problem_id: str, body: AnswerIn, user=Depends(principal)):
    assigned_problem(set_id, problem_id, user)
    ref = attempt_ref(set_id, problem_id, user["id"])
    if (ref.get().to_dict() or {}).get("submitted_at"):
        raise HTTPException(409, "제출한 문제는 수정할 수 없습니다.")
    problem, first_activity = attempt_problem(ref, problem_id)
    item = {"set_id": set_id, "problem_id": problem_id, "student_id": user["id"],
            "group_id": user.get("group_id"), "answer": body.answer, "answer_saved_at": now(),
            **({"problem_snapshot": problem} if first_activity else {})}
    ref.set(item, merge=True)
    return {key: value for key, value in item.items() if key != "problem_snapshot"}


@router.post("/sets/{set_id}/problems/{problem_id}/submit")
def submit_problem(set_id: str, problem_id: str, body: AnswerIn, user=Depends(principal)):
    study_set = assigned_problem(set_id, problem_id, user)
    answer = body.answer.strip()
    if not answer:
        raise HTTPException(400, "정답을 입력한 뒤 제출하세요.")
    ref = attempt_ref(set_id, problem_id, user["id"])
    attempt = ref.get().to_dict() or {}
    if attempt.get("submitted_at"):
        if attempt.get("answer") == answer:
            return {"answer": answer, "submitted_at": attempt["submitted_at"]}
        raise HTTPException(409, "이미 제출한 문제입니다.")
    if study_set["kind"] == "formative":
        received_kind = attempt.get("help_kind")
        if not received_kind and not study_set.get("scaffold_scheme_version"):
            previous = [record(s) for s in ref.collection("helps").stream()]
            received_kind = previous[0].get("kind") if previous else None
        if not received_kind or (study_set.get("scaffold_scheme_version") and
                                 received_kind != scaffold_kind(study_set, problem_id, user["id"])):
            raise HTTPException(409, "도움을 받은 뒤 제출하세요.")
    problem, first_activity = attempt_problem(ref, problem_id)
    fields = {"set_id": set_id, "problem_id": problem_id, "student_id": user["id"],
              "group_id": user.get("group_id"), "answer": answer, "answer_saved_at": now(),
              "submitted_at": now(), **({"problem_snapshot": problem} if first_activity else {})}
    batch = db().batch()
    batch.set(ref, fields, merge=True)
    if study_set["kind"] == "formative":
        batch.set(set_progress_ref(set_id, user["id"]),
                  {"set_id": set_id, "student_id": user["id"],
                   "pending_rating_problem_id": problem_id, "updated_at": fields["submitted_at"]}, merge=True)
    batch.commit()
    return {"answer": answer, "submitted_at": fields["submitted_at"]}


@router.put("/sets/{set_id}/problems/{problem_id}/helpfulness")
def rate_helpfulness(set_id: str, problem_id: str, body: HelpfulnessIn, user=Depends(principal)):
    study_set = assigned_problem(set_id, problem_id, user)
    if study_set["kind"] != "formative":
        raise HTTPException(403, "형성평가에서만 응답할 수 있습니다.")
    ref = attempt_ref(set_id, problem_id, user["id"])
    attempt = ref.get().to_dict() or {}
    if not attempt.get("submitted_at"):
        raise HTTPException(409, "문제를 제출한 뒤 응답하세요.")
    if attempt.get("helpfulness_rating") is not None:
        if attempt["helpfulness_rating"] == body.rating:
            return {"rating": body.rating, "rated_at": attempt.get("helpfulness_rated_at")}
        raise HTTPException(409, "이미 응답했습니다.")
    rated_at = now()
    batch = db().batch()
    batch.set(ref, {"helpfulness_rating": body.rating, "helpfulness_rated_at": rated_at}, merge=True)
    batch.set(set_progress_ref(set_id, user["id"]),
              {"pending_rating_problem_id": None, "updated_at": rated_at}, merge=True)
    batch.commit()
    return {"rating": body.rating, "rated_at": rated_at}


@router.post("/sets/{set_id}/problems/{problem_id}/help")
def get_assigned_help(set_id: str, problem_id: str, user=Depends(principal)):
    study_set = assigned_problem(set_id, problem_id, user)
    if study_set["kind"] != "formative":
        raise HTTPException(403, "총괄평가에는 도움받기가 없습니다.")
    return get_help(set_id, problem_id, scaffold_kind(study_set, problem_id, user["id"]), user)


@router.post("/sets/{set_id}/problems/{problem_id}/help/{kind}")
def get_help(set_id: str, problem_id: str, kind: str, user=Depends(principal)):
    study_set = assigned_problem(set_id, problem_id, user)
    if study_set["kind"] != "formative":
        raise HTTPException(403, "총괄평가에는 도움받기가 없습니다.")
    if kind not in SCAFFOLD_KINDS:
        raise HTTPException(404, "없는 도움 유형입니다.")
    if kind != scaffold_kind(study_set, problem_id, user["id"]):
        raise HTTPException(403, "이 문제에 배정된 도움 유형이 아닙니다.")
    ref = attempt_ref(set_id, problem_id, user["id"])
    attempt = ref.get().to_dict() or {}
    if attempt.get("submitted_at"):
        raise HTTPException(409, "제출한 문제에서는 도움을 받을 수 없습니다.")
    previous = [record(s) for s in ref.collection("helps").stream()]
    if previous:
        return previous[0]
    problem, first_activity = attempt_problem(ref, problem_id)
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
            assessment = assess_chunks({**problem_ai_context(problem, db()), "student_answer": own_answer.get("answer", "")},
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
    help_ref = ref.collection("helps").document("assigned")
    help_ref.set(item)
    ref.set({"set_id": set_id, "problem_id": problem_id, "student_id": user["id"],
             "group_id": user.get("group_id"), "last_activity_at": item["provided_at"], "help_kind": kind,
             "help_received_at": item["provided_at"],
             **({"problem_snapshot": problem} if first_activity else {})}, merge=True)
    return {"id": help_ref.id, **item}


@router.get("/groups/{group_id}/results")
def group_results(group_id: str, user=Depends(require_editor)):
    from .main import group_student

    can_read_group(user, group_id)
    store = db()
    if not store.collection("groups").document(group_id).get().exists:
        raise HTTPException(404, "그룹이 없습니다.")
    students = sorted((group_student(s) for s in store.collection("users").where("group_id", "==", group_id).stream()
                       if (s.to_dict() or {}).get("role") == "student"),
                      key=lambda item: (student_order_key(item.get("display_name") or item["id"]), item["id"]))
    sets = [record(s) for s in store.collection("geometry_sets").stream()
            if group_id in s.to_dict().get("group_ids", [])]
    attempts = []
    allocations = []
    for study_set in sets:
        for student in students:
            for problem_id in study_set["problem_ids"]:
                if study_set["kind"] == "formative":
                    allocations.append({"set_id": study_set["id"], "student_id": student["id"],
                                        "problem_id": problem_id,
                                        "kind": scaffold_kind(study_set, problem_id, student["id"])})
                snap = attempt_ref(study_set["id"], problem_id, student["id"]).get()
                if snap.exists:
                    item = record(snap)
                    item.pop("problem_snapshot", None)
                    helps = [record(help_snap) for help_snap in snap.reference.collection("helps").stream()]
                    item["help_count"] = len(helps)
                    if not item.get("help_kind") and helps:
                        item["help_kind"] = helps[0].get("kind")
                    attempts.append(item)
    return {"students": students,
            "sets": [{key: value for key, value in study_set.items()
                      if key != "scaffold_rotation_by_student"} for study_set in sets],
            "attempts": attempts, "allocations": allocations}


@router.get("/groups/{group_id}/attempts/{attempt_id}")
def attempt_detail(group_id: str, attempt_id: str, user=Depends(require_editor)):
    can_read_group(user, group_id)
    snap = db().collection("geometry_attempts").document(attempt_id).get()
    if not snap.exists or snap.get("group_id") != group_id:
        raise HTTPException(404, "풀이 기록이 없습니다.")
    original = snap.get("problem_snapshot") if "problem_snapshot" in (snap.to_dict() or {}) else \
        (db().collection("geometry_problems").document(snap.get("problem_id")).get().to_dict() or {})
    attempt = record(snap)
    attempt.pop("problem_snapshot", None)
    events = sorted([record(s) for s in snap.reference.collection("events").stream()],
                    key=lambda item: (item.get("received_at", ""), item["id"]))
    return {"attempt": attempt,
            "problem": {key: value for key, value in original.items()
                        if key in {"stem", "image_url"}},
            "events": events,
            "chunks": [public_chunk(chunk) for chunk in chunk_strokes(events)],
            "chunk_rules": {"idle_ms": IDLE_MS, "box_gap": BOX_GAP},
            "helps": sorted([record(s) for s in snap.reference.collection("helps").stream()],
                            key=lambda item: item.get("provided_at", ""))}
