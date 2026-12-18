"""MCCBA problem catalog and student sessions, isolated from the other experiments."""

from __future__ import annotations

import json
import hashlib
import os
import re
import logging
from time import perf_counter
from io import BytesIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .mccba_core.agents import prepare_interview_assets, rate_completed_interview
from .mccba_core.agents.demo import is_answer_sufficient, make_followup, recommend_next_question
from .mccba_core.agents.model import assess_answer_with_model, recommend_next_question_with_model
from .mccba_core.agents.followup import make_final_followup
from .mccba_core.config import get_settings
from .mccba_core.models import HintUse, InterviewTurn, SessionState, StudySession, TranscriptSegment


router = APIRouter(prefix="/mccba", tags=["mccba"])
logger = logging.getLogger(__name__)
PROBLEMS = "mccba_problems_v2"
SESSIONS = "mccba_sessions_v2"
HINT_EVENTS = "mccba_hint_events_v2"
EXAMPLE = Path(__file__).resolve().parent / "resources" / "mccba_problem_example.json"
MAX_SCHEMA_BYTES = 700 * 1024
SOLVE_SECONDS = 15 * 60
VOICE_CHECK_TEXT = "안녕하세요? 오늘 날씨가 참 좋습니다."
VOICE_CHECK_MAX_BYTES = 5 * 1024 * 1024


class SegmentIn(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=10000)
    source: Literal["realtime", "file_recovery", "manual"] = "realtime"


class AnswerIn(BaseModel):
    question_id: str
    text: str = Field(min_length=1, max_length=5000)


class GroupAssignmentIn(BaseModel):
    enabled: bool


class ProblemAssignmentIn(BaseModel):
    problem_ids: list[str] = Field(max_length=500)


def db():
    from .main import db as main_db
    return main_db()


def now():
    from .main import now as main_now
    return main_now()


def principal(authorization: str = Header(default="")):
    from .main import principal as main_principal
    return main_principal(authorization)


def require_editor(user=Depends(principal)):
    if user["role"] not in {"teacher", "admin"}:
        raise HTTPException(403, "교사와 관리자만 사용할 수 있습니다.")
    return user


def require_admin(user=Depends(principal)):
    if user["role"] != "admin":
        raise HTTPException(403, "관리자만 그룹 배정을 변경할 수 있습니다.")
    return user


def student_group(user):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 참여할 수 있습니다.")
    group_id = user.get("group_id")
    group = db().collection("groups").document(group_id or "_").get()
    if not group.exists or "mccba" not in (group.to_dict() or {}).get("experiment_ids", []):
        raise HTTPException(403, "MCCBA에 배정되지 않았습니다.")
    return group.to_dict() or {}


def require_student(user=Depends(principal)):
    student_group(user)
    return user


def require_problem_assignment(problem_id: str, user: dict):
    group = student_group(user)
    if problem_id not in group.get("mccba_problem_ids", []):
        raise HTTPException(403, "현재 그룹에 배정되지 않은 문제입니다.")
    problem = db().collection(PROBLEMS).document(problem_id).get()
    if not problem.exists:
        raise HTTPException(404, "등록된 문제가 없습니다.")
    return problem


def validate_problem_schema(value):
    """Validate the existing MCCBA JSON shape while retaining its full reference data."""
    if not isinstance(value, dict):
        raise ValueError("문제 JSON은 객체여야 합니다.")
    required_strings = ("schema_version", "problem_id", "title", "stem", "task")
    for key in required_strings:
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ValueError(f"{key}에 비어 있지 않은 문자열이 필요합니다.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value["problem_id"]):
        raise ValueError("problem_id는 영문, 숫자, 밑줄, 하이픈만 사용할 수 있습니다.")
    if value["schema_version"] != "1.2.0":
        raise ValueError("지원하는 schema_version은 1.2.0입니다.")
    if "stem_math" in value and not isinstance(value["stem_math"], str):
        raise ValueError("stem_math는 문자열이어야 합니다.")
    hints = value.get("hints")
    if not isinstance(hints, list) or len(hints) != 4 or any(not isinstance(hint, str) or not hint.strip() for hint in hints):
        raise ValueError("hints에는 비어 있지 않은 힌트 4개가 필요합니다.")
    answer = value.get("answer")
    if not isinstance(answer, dict) or not isinstance(answer.get("expression"), str) or not answer["expression"].strip():
        raise ValueError("answer.expression이 필요합니다.")
    if not isinstance(value.get("concepts"), list) or not isinstance(value.get("reference_paths"), list) or not isinstance(value.get("common_pitfalls"), list):
        raise ValueError("concepts, reference_paths, common_pitfalls는 배열이어야 합니다.")
    for index, concept in enumerate(value["concepts"], start=1):
        if not isinstance(concept, dict) or any(not isinstance(concept.get(key), str) for key in ("id", "name", "description")) or not isinstance(concept.get("path_ids"), list):
            raise ValueError(f"concepts[{index}]의 구조가 올바르지 않습니다.")
    for index, path in enumerate(value["reference_paths"], start=1):
        if not isinstance(path, dict) or any(not isinstance(path.get(key), str) for key in ("path_id", "name", "role")) or not isinstance(path.get("steps"), list):
            raise ValueError(f"reference_paths[{index}]의 구조가 올바르지 않습니다.")
        for step in path["steps"]:
            if not isinstance(step, dict) or any(not isinstance(step.get(key), str) for key in ("step_id", "situation", "reasoning", "next_action")):
                raise ValueError(f"reference_paths[{index}].steps의 구조가 올바르지 않습니다.")
    for index, pitfall in enumerate(value["common_pitfalls"], start=1):
        if not isinstance(pitfall, dict) or any(not isinstance(pitfall.get(key), str) for key in ("id", "description")):
            raise ValueError(f"common_pitfalls[{index}]의 구조가 올바르지 않습니다.")
    return value


def normalize_voice_check(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", value).lower()


def transcribe_audio(content: bytes, filename: str, prompt: str) -> str:
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise HTTPException(503, "음성 전사 설정이 없습니다.")
    from openai import OpenAI
    audio = BytesIO(content)
    audio.name = filename
    try:
        result = OpenAI(api_key=key).audio.transcriptions.create(
            model=os.getenv("MCCBA_TRANSCRIBE_MODEL", "gpt-transcribe"), file=audio,
            prompt=prompt, response_format="json")
    except Exception as error:
        raise HTTPException(502, "음성 전사 연결에 실패했습니다. 다시 시도해 주세요.") from error
    text = (getattr(result, "text", None) or "").strip()
    if not text:
        raise HTTPException(502, "음성 전사 결과가 비어 있습니다. 다시 녹음해 주세요.")
    return text


@router.get("/schema-example")
def schema_example(_user=Depends(require_editor)):
    return Response(EXAMPLE.read_bytes(), media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="mccba_problem_example.json"'})


@router.get("/editor")
def editor(_user=Depends(require_editor)):
    return [{"id": snap.id, **(snap.to_dict() or {})} for snap in db().collection(PROBLEMS).stream()]


@router.post("/problems/{problem_id}/image")
async def upload_problem_image(problem_id: str, file: UploadFile = File(...), _user=Depends(require_editor)):
    ref = db().collection(PROBLEMS).document(problem_id)
    if not ref.get().exists:
        raise HTTPException(404, "등록된 문제가 없습니다.")
    if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(400, "PNG, JPG, WebP 이미지만 올릴 수 있습니다.")
    content = await file.read(8 * 1024 * 1024 + 1)
    if not content or len(content) > 8 * 1024 * 1024:
        raise HTTPException(400, "이미지는 8MB 이하의 파일이어야 합니다.")
    bucket_name = os.getenv("IMAGE_BUCKET")
    if not bucket_name:
        raise HTTPException(503, "IMAGE_BUCKET 설정이 필요합니다.")
    from google.cloud import storage
    object_name = f"mccba-v2/problems/{problem_id}/image"
    storage.Client().bucket(bucket_name).blob(object_name).upload_from_string(content, content_type=file.content_type)
    ref.update({"image_path": f"gs://{bucket_name}/{object_name}",
                "image_content_type": file.content_type, "image_updated_at": now()})
    return {"image_available": True}


@router.get("/problems/{problem_id}/image")
def problem_image(problem_id: str, user=Depends(principal)):
    if user["role"] == "student":
        own_session(problem_id, user)
    elif user["role"] not in {"teacher", "admin"}:
        raise HTTPException(403, "이미지를 볼 권한이 없습니다.")
    snap = db().collection(PROBLEMS).document(problem_id).get()
    if not snap.exists or not snap.get("image_path"):
        raise HTTPException(404, "문제 이미지가 없습니다.")
    from google.cloud import storage
    bucket_name, object_name = snap.get("image_path")[5:].split("/", 1)
    blob = storage.Client().bucket(bucket_name).blob(object_name)
    if not blob.exists():
        raise HTTPException(404, "문제 이미지가 없습니다.")
    return Response(blob.download_as_bytes(), media_type=snap.get("image_content_type") or "image/png")


@router.get("/groups")
def assignment_groups(user=Depends(require_editor)):
    return [{"id": snap.id, "name": snap.get("name"),
             "enabled": "mccba" in (snap.to_dict() or {}).get("experiment_ids", []),
             "problem_ids": (snap.to_dict() or {}).get("mccba_problem_ids", [])}
            for snap in db().collection("groups").stream()
            if user["role"] == "admin" or snap.id in user.get("group_ids", [])]


@router.put("/groups/{group_id}/problems")
def update_problem_assignment(group_id: str, body: ProblemAssignmentIn, user=Depends(require_editor)):
    if user["role"] not in {"admin", "teacher"} or (
            user["role"] == "teacher" and group_id not in user.get("group_ids", [])):
        raise HTTPException(403, "담당하지 않는 그룹입니다.")
    ref = db().collection("groups").document(group_id)
    if not ref.get().exists:
        raise HTTPException(404, "그룹이 없습니다.")
    if len(set(body.problem_ids)) != len(body.problem_ids):
        raise HTTPException(400, "문제를 중복 없이 선택하세요.")
    for problem_id in body.problem_ids:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", problem_id):
            raise HTTPException(400, "올바른 문제 ID를 선택하세요.")
        if not db().collection(PROBLEMS).document(problem_id).get().exists:
            raise HTTPException(400, "선택한 문제가 없습니다.")
    ref.update({"mccba_problem_ids": body.problem_ids,
                "mccba_assignment_updated_at": now(), "mccba_assignment_updated_by": user["id"]})
    return {"id": group_id, "problem_ids": body.problem_ids}


@router.put("/groups/{group_id}/assignment")
def update_group_assignment(group_id: str, body: GroupAssignmentIn, _user=Depends(require_admin)):
    ref = db().collection("groups").document(group_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(404, "그룹이 없습니다.")
    experiments = list(dict.fromkeys((snap.to_dict() or {}).get("experiment_ids", [])))
    if body.enabled and "mccba" not in experiments:
        experiments.append("mccba")
    elif not body.enabled:
        experiments = [item for item in experiments if item != "mccba"]
    ref.update({"experiment_ids": experiments})
    return {"id": group_id, "name": snap.get("name"), "enabled": body.enabled}


@router.post("/problems/import")
async def import_problem(file: UploadFile = File(...), user=Depends(require_editor)):
    if not (file.filename or "").lower().endswith(".json"):
        raise HTTPException(400, "JSON 파일을 선택하세요.")
    content = await file.read(MAX_SCHEMA_BYTES + 1)
    if len(content) > MAX_SCHEMA_BYTES:
        raise HTTPException(413, "문제 JSON은 700KB 이하여야 합니다.")
    try:
        schema = validate_problem_schema(json.loads(content.decode("utf-8-sig")))
    except (UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise HTTPException(400, f"문제 JSON 오류: {error}") from error
    ref = db().collection(PROBLEMS).document(schema["problem_id"])
    data = {"schema": schema, "title": schema["title"], "created_at": now(), "created_by": user["id"]}
    try:
        ref.create(data)
    except Exception as error:
        from google.api_core.exceptions import Conflict
        if isinstance(error, Conflict):
            raise HTTPException(409, "같은 problem_id의 문제가 이미 있습니다.") from error
        raise
    return {"id": schema["problem_id"], **data}


@router.get("/my")
def my_problems(user=Depends(require_student)):
    assigned = set(student_group(user).get("mccba_problem_ids", []))
    sessions = {snap.get("problem_id"): snap.to_dict() or {} for snap in db().collection(SESSIONS).where("student_id", "==", user["id"]).stream()}
    return [{"id": snap.id, "title": snap.get("title"), "status": sessions.get(snap.id, {}).get("state", "not_started")}
            for snap in db().collection(PROBLEMS).stream() if snap.id in assigned]


def session_ref(problem_id: str, student_id: str):
    digest = hashlib.sha256(f"{problem_id}\x00{student_id}".encode("utf-8")).hexdigest()
    return db().collection(SESSIONS).document(digest)


def own_session(problem_id: str, user: dict) -> tuple[dict, object]:
    require_problem_assignment(problem_id, user)
    ref = session_ref(problem_id, user["id"])
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(404, "이 문제의 풀이 기록이 없습니다.")
    return snap.to_dict() or {}, ref


def require_state(session: dict, allowed: set[str]):
    if session.get("state") not in allowed:
        raise HTTPException(409, "현재 단계에서 이 작업을 할 수 없습니다.")


def deadline_passed(session: dict) -> bool:
    return datetime.now(timezone.utc) >= datetime.fromisoformat(session["deadline_at"])


def public_session(session: dict) -> dict:
    result = {key: value for key, value in session.items() if key not in {"student_id", "group_id", "audio_path", "metadata"}}
    result["audio_available"] = bool(session.get("audio_path"))
    if result.get("state") == "audio_check":
        result.pop("problem", None)
    return result


def core_session(session: dict) -> StudySession:
    model = StudySession.model_validate(session)
    schema_snap = db().collection(PROBLEMS).document(session["problem_id"]).get()
    if not schema_snap.exists:
        raise HTTPException(404, "등록된 문제를 찾을 수 없습니다.")
    model.problem_schema = (schema_snap.to_dict() or {})["schema"]
    started_at = datetime.fromisoformat(session["started_at"])
    events = []
    for snap in db().collection(HINT_EVENTS).where("session_id", "==", session["id"]).stream():
        event = snap.to_dict() or {}
        clicked_at = event.get("clicked_at")
        if clicked_at:
            elapsed = event.get("seconds_from_start")
            if elapsed is None:
                elapsed = max(0, round((datetime.fromisoformat(clicked_at) - started_at).total_seconds(), 2))
            events.append({"number": event["hint_number"], "clicked_at": clicked_at,
                           "seconds_from_start": elapsed})
    model.hint_events = [HintUse.model_validate(item) for item in sorted(events, key=lambda item: item["clicked_at"])]
    return model


def save_core(ref, session: dict, model: StudySession) -> dict:
    update = model.model_dump(mode="json")
    update["updated_at"] = now()
    ref.update(update)
    return {**session, **update}


@router.get("/problems/{problem_id}/session")
def get_student_session(problem_id: str, user=Depends(require_student)):
    session, _ = own_session(problem_id, user)
    return public_session(session)


@router.post("/problems/{problem_id}/audio-check")
async def audio_check(problem_id: str, file: UploadFile = File(...), user=Depends(require_student)):
    require_problem_assignment(problem_id, user)
    suffix = Path(file.filename or "voice-check.webm").suffix.lower()
    if suffix not in {".webm", ".wav", ".mp3", ".m4a", ".ogg", ".mp4"}:
        raise HTTPException(400, "지원하지 않는 음성 형식입니다.")
    content = await file.read(VOICE_CHECK_MAX_BYTES + 1)
    if not content or len(content) > VOICE_CHECK_MAX_BYTES:
        raise HTTPException(400, "목소리 테스트 녹음은 5MB 이하여야 합니다.")
    transcript = transcribe_audio(content, f"voice-check{suffix}", "한국어 음성 입력 확인 문장")
    checked_at = now()
    result = {"expected_text": VOICE_CHECK_TEXT, "transcript": transcript,
              "normalized_match": normalize_voice_check(transcript) == normalize_voice_check(VOICE_CHECK_TEXT),
              "completed_at": checked_at}
    ref = session_ref(problem_id, user["id"])
    fresh = {"id": ref.id, "problem_id": problem_id, "participant_code": user.get("username", user["id"]),
             "student_id": user["id"], "group_id": user["group_id"], "state": "audio_check",
             "execution_mode": "demo" if get_settings().llm_provider == "mock" else "model",
             "created_at": checked_at, "updated_at": checked_at, "audio_check": result,
             "transcript_segments": [], "questions": [], "interview_turns": [],
             "current_question_index": 0, "item_ratings": [], "factor_ratings": [], "metadata": {}}
    try:
        ref.create(fresh)
        return public_session(fresh)
    except Exception as error:
        from google.api_core.exceptions import Conflict
        if not isinstance(error, Conflict):
            raise
    existing = ref.get().to_dict() or {}
    require_state(existing, {"audio_check"})
    ref.update({"audio_check": result, "updated_at": checked_at})
    return public_session({**existing, "audio_check": result, "updated_at": checked_at})


@router.post("/problems/{problem_id}/recording/start")
def start_recording(problem_id: str, user=Depends(require_student)):
    problem = require_problem_assignment(problem_id, user)
    ref = session_ref(problem_id, user["id"])
    snapshot = ref.get()
    if not snapshot.exists:
        raise HTTPException(409, "본 문제 전에 목소리 입력 테스트를 완료해 주세요.")
    existing = snapshot.to_dict() or {}
    if existing.get("state") != "audio_check":
        return public_session(existing)
    stamp = now()
    update = {"state": "recording", "updated_at": stamp, "started_at": stamp,
              "deadline_at": (datetime.fromisoformat(stamp) + timedelta(seconds=SOLVE_SECONDS)).isoformat(),
              "problem": {key: (problem.to_dict() or {})["schema"].get(key) for key in ("title", "stem", "stem_math")}}
    ref.update(update)
    return public_session({**existing, **update})


@router.post("/problems/{problem_id}/hints/{number}")
def reveal_hint(problem_id: str, number: int, user=Depends(require_student)):
    if number not in (1, 2, 3, 4):
        raise HTTPException(400, "힌트 번호는 1~4입니다.")
    session, _ = own_session(problem_id, user)
    require_state(session, {"recording"})
    if deadline_passed(session):
        raise HTTPException(409, "풀이 시간이 끝났습니다.")
    schema = (db().collection(PROBLEMS).document(problem_id).get().to_dict() or {}).get("schema")
    if not schema:
        raise HTTPException(404, "등록된 문제가 없습니다.")
    event = {"student_id": user["id"], "group_id": user["group_id"], "problem_id": problem_id,
             "session_id": session["id"], "hint_number": number, "clicked_at": now()}
    event["seconds_from_start"] = max(0, round((datetime.fromisoformat(event["clicked_at"]) -
                                                   datetime.fromisoformat(session["started_at"])).total_seconds(), 2))
    db().collection(HINT_EVENTS).document().create(event)
    return {"number": number, "text": schema["hints"][number - 1],
            "clicked_at": event["clicked_at"], "seconds_from_start": event["seconds_from_start"]}


@router.get("/sessions/{session_id}/audio")
def recorded_audio(session_id: str, user=Depends(principal)):
    snap = db().collection(SESSIONS).document(session_id).get()
    if not snap.exists:
        raise HTTPException(404, "녹음 기록이 없습니다.")
    session = snap.to_dict() or {}
    if user["role"] == "student":
        if session.get("student_id") != user["id"]:
            raise HTTPException(403, "다른 학생의 녹음은 들을 수 없습니다.")
        require_problem_assignment(session["problem_id"], user)
    elif user["role"] == "teacher":
        from .main import can_read_group
        can_read_group(user, session.get("group_id"))
    elif user["role"] != "admin":
        raise HTTPException(403, "녹음을 들을 권한이 없습니다.")
    audio_path = session.get("audio_path")
    if not audio_path or not audio_path.startswith("gs://"):
        raise HTTPException(404, "저장된 녹음이 없습니다.")
    from google.cloud import storage
    bucket_name, object_name = audio_path[5:].split("/", 1)
    blob = storage.Client().bucket(bucket_name).blob(object_name)
    if not blob.exists():
        raise HTTPException(404, "저장된 녹음이 없습니다.")
    media_type = blob.content_type or "audio/webm"
    return Response(blob.download_as_bytes(), media_type=media_type,
                    headers={"Cache-Control": "private, no-store"})


@router.post("/problems/{problem_id}/transcript")
def add_transcript(problem_id: str, segments: list[SegmentIn], user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"recording"})
    existing = session.get("transcript_segments", [])
    ids = {item["id"] for item in existing}
    for item in segments:
        if item.id not in ids:
            existing.append(TranscriptSegment(id=item.id, order=len(existing) + 1, text=item.text,
                                               source=item.source, created_at=datetime.now(timezone.utc)).model_dump(mode="json"))
            ids.add(item.id)
    ref.update({"transcript_segments": existing, "updated_at": now()})
    return {"count": len(existing)}


@router.post("/problems/{problem_id}/audio")
async def upload_audio(problem_id: str, file: UploadFile = File(...), user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"recording"})
    if session.get("audio_path"):
        return {"uploaded": True}
    suffix = Path(file.filename or "recording.webm").suffix.lower()
    if suffix not in {".webm", ".wav", ".mp3", ".m4a", ".ogg"}:
        raise HTTPException(400, "지원하지 않는 음성 형식입니다.")
    content = await file.read(100 * 1024 * 1024 + 1)
    if len(content) > 100 * 1024 * 1024:
        raise HTTPException(413, "음성 파일은 100MB 이하여야 합니다.")
    if not content:
        raise HTTPException(400, "빈 음성 파일입니다.")
    bucket_name = os.getenv("MCCBA_AUDIO_BUCKET") or os.getenv("IMAGE_BUCKET")
    if not bucket_name:
        raise HTTPException(503, "음성 저장 버킷이 설정되지 않았습니다.")
    from google.cloud import storage
    object_name = f"mccba-v2/{session['id']}/original{suffix}"
    storage.Client().bucket(bucket_name).blob(object_name).upload_from_string(content, content_type=file.content_type or "audio/webm")
    ref.update({"audio_path": f"gs://{bucket_name}/{object_name}", "updated_at": now()})
    return {"uploaded": True}


@router.post("/problems/{problem_id}/transcription/recover")
def recover_transcript(problem_id: str, user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"recording"})
    if not session.get("audio_path"):
        raise HTTPException(422, "전사할 음성 파일이 없습니다.")
    if not os.getenv("OPENAI_API_KEY"):
        raise HTTPException(503, "음성 전사 설정이 없습니다. 전사문을 직접 입력해 주세요.")
    from google.cloud import storage
    bucket_name, object_name = session["audio_path"][5:].split("/", 1)
    content = storage.Client().bucket(bucket_name).blob(object_name).download_as_bytes()
    text = transcribe_audio(content, Path(object_name).name, "한국어 수학 문제 풀이 think-aloud 녹음")
    segment = TranscriptSegment(order=len(session.get("transcript_segments", [])) + 1, text=text, source="file_recovery").model_dump(mode="json")
    segments = [*session.get("transcript_segments", []), segment]
    ref.update({"transcript_segments": segments, "updated_at": now()})
    return {"transcript_segments": segments}


@router.post("/problems/{problem_id}/recording/complete")
def complete_recording(problem_id: str, user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"recording"})
    if not session.get("transcript_segments"):
        raise HTTPException(422, "전사문이 필요합니다.")
    ref.update({"state": "transcript_ready", "finished_at": now(), "updated_at": now()})
    session["state"] = "transcript_ready"
    return public_session(session)


@router.post("/problems/{problem_id}/transcription-token")
async def transcription_token(problem_id: str, user=Depends(require_student)):
    session, _ = own_session(problem_id, user)
    require_state(session, {"recording"})
    if deadline_passed(session):
        raise HTTPException(409, "풀이 시간이 끝났습니다.")
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise HTTPException(503, "실시간 전사 설정이 없습니다.")
    schema = (db().collection(PROBLEMS).document(problem_id).get().to_dict() or {}).get("schema", {})
    keywords = [item.get("name", "") for item in schema.get("concepts", []) if item.get("name")][:20]
    body = {"session": {"type": "transcription", "audio": {"input": {"transcription": {
        "model": os.getenv("MCCBA_REALTIME_TRANSCRIBE_MODEL", "gpt-live-transcribe"),
        "prompt": "한국어로 수학 문제를 풀며 생각을 소리 내어 말하는 녹음",
        "keywords": keywords, "languages": ["ko"], "delay": "low"}, "turn_detection": None}}}}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post("https://api.openai.com/v1/realtime/client_secrets",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                              "OpenAI-Safety-Identifier": hashlib.sha256(session["id"].encode()).hexdigest()}, json=body)
    if response.status_code >= 400:
        raise HTTPException(502, "실시간 전사 세션을 만들지 못했습니다.")
    return response.json()


@router.post("/problems/{problem_id}/interview/prepare")
def prepare_interview(problem_id: str, user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"transcript_ready"})
    model = core_session(session)
    try:
        student_schema, questions = run_interview_step(model, "prepare_interview", prepare_interview_assets, model)
    except Exception as error:
        raise HTTPException(503, f"회고 질문 생성에 실패했습니다: {type(error).__name__}") from error
    model.student_schema = student_schema
    model.questions = questions
    model.state = SessionState.QUESTIONS_READY
    model.current_question_index = 0
    if questions:
        questions[0].status = "active"
        model.interview_turns = [InterviewTurn(question_id=questions[0].id, role="assistant",
                                               text=questions[0].text, kind="base_question")]
    return public_session(save_core(ref, session, model))


@router.post("/problems/{problem_id}/interview/start")
def start_interview(problem_id: str, user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"questions_ready", "interviewing"})
    ref.update({"state": "interviewing", "updated_at": now()})
    session["state"] = "interviewing"
    return public_session(session)


@router.post("/problems/{problem_id}/interview/answers")
def submit_interview_answer(problem_id: str, body: AnswerIn, user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"interviewing"})
    model = core_session(session)
    if model.current_question_index >= len(model.questions):
        raise HTTPException(409, "모든 질문이 완료되었습니다.")
    question = model.questions[model.current_question_index]
    if body.question_id != question.id:
        raise HTTPException(409, "현재 질문과 일치하지 않습니다.")
    model.interview_turns.append(InterviewTurn(question_id=question.id, role="student", text=body.text.strip(), kind="answer"))
    answers = [turn.text for turn in model.interview_turns if turn.question_id == question.id and turn.role == "student"]
    settings = get_settings()
    # The interview has at most two probes; the first retains the existing behavior.
    limit = min(2, max(0, settings.max_followups_per_question))
    if question.followup_count < limit:
        if settings.llm_provider == "mock":
            sufficient = is_answer_sufficient(" ".join(answers))
            followup = make_followup(question)
        else:
            decision = run_interview_step(model, "answer_sufficiency", assess_answer_with_model, question, answers)
            sufficient = decision.sufficient
            followup = decision.followup or make_followup(question)
        if not sufficient:
            if question.followup_count == 1:
                final = run_interview_step(model, "final_followup", make_final_followup, model, question, answers)
                followup = final.question
                model.metadata["interview_generation_history"][-1].update({
                    "question_id": question.id, "grounded": final.grounded,
                    "evidence_segment_id": final.evidence_segment_id, "evidence_quote": final.evidence_quote,
                    "source": "solve_transcript" if final.grounded else "interview_answer"})
            question.followup_count += 1
            model.interview_turns.append(InterviewTurn(question_id=question.id, role="assistant", text=followup, kind="followup"))
            return public_session(save_core(ref, session, model))
    question.status = "answered"
    pending = [item for item in model.questions if item.status == "pending"]
    if not pending:
        model.state = SessionState.INTERVIEW_DONE
        return public_session(save_core(ref, session, model))
    if settings.llm_provider == "mock":
        next_question, reason = recommend_next_question(model, pending)
    else:
        next_question, reason = run_interview_step(model, "next_question_selection", recommend_next_question_with_model, model, pending)
    next_index = model.current_question_index + 1
    selected_index = model.questions.index(next_question)
    if selected_index != next_index:
        model.questions.insert(next_index, model.questions.pop(selected_index))
    for index, item in enumerate(model.questions, start=1):
        item.order = index
    history = model.metadata.get("question_selection_history", [])
    history.append({"after_question_id": question.id, "selected_question_id": next_question.id,
                    "reason": reason, "mode": model.execution_mode})
    model.metadata["question_selection_history"] = history
    model.current_question_index = next_index
    next_question.status = "active"
    model.interview_turns.append(InterviewTurn(question_id=next_question.id, role="assistant",
                                               text=next_question.text, kind="base_question"))
    return public_session(save_core(ref, session, model))


def run_interview_step(session, step, function, *args):
    """Keep an inspectable record of real model steps without adding artificial waits."""
    settings = get_settings()
    started = perf_counter()
    try:
        result = function(*args)
    except Exception as error:
        logger.warning("MCCBA %s failed (%s)", step, type(error).__name__)
        raise HTTPException(503, "회고 질문을 준비하지 못했습니다. 모델 설정을 확인한 뒤 다시 시도해 주세요.") from error
    history = session.metadata.setdefault("interview_generation_history", [])
    history.append({"step": step, "provider": settings.llm_provider,
                    "model": settings.openai_chat_model if settings.llm_provider == "openai" else settings.gemini_model if settings.llm_provider == "google" else None,
                    "llm_called": settings.llm_provider != "mock", "duration_ms": round((perf_counter() - started) * 1000),
                    "created_at": now()})
    return result


@router.post("/problems/{problem_id}/interview/rate")
def rate_interview(problem_id: str, user=Depends(require_student)):
    session, ref = own_session(problem_id, user)
    require_state(session, {"interview_done", "results_ready"})
    if session["state"] == "results_ready":
        return public_session(session)
    model = core_session(session)
    try:
        model.item_ratings, model.factor_ratings = run_interview_step(model, "rate_interview", rate_completed_interview, model)
    except Exception as error:
        raise HTTPException(503, f"평정에 실패했습니다: {type(error).__name__}") from error
    model.state = SessionState.RESULTS_READY
    return public_session(save_core(ref, session, model))


@router.get("/groups/{group_id}/results")
def group_results(group_id: str, user=Depends(require_editor)):
    from .main import can_read_group
    can_read_group(user, group_id)
    if not db().collection("groups").document(group_id).get().exists:
        raise HTTPException(404, "그룹이 없습니다.")
    students = [{"id": snap.id, "name": snap.get("display_name") or snap.id}
                for snap in db().collection("users").where("group_id", "==", group_id).stream()
                if snap.get("role") == "student"]
    sessions = [{"id": snap.id, **(snap.to_dict() or {})} for snap in db().collection(SESSIONS).where("group_id", "==", group_id).stream()]
    hints = [{"id": snap.id, **(snap.to_dict() or {})} for snap in db().collection(HINT_EVENTS).where("group_id", "==", group_id).stream()]
    for session in sessions:
        session["audio_available"] = bool(session.get("audio_path"))
        session.pop("audio_path", None)
        metadata = session.pop("metadata", {})
        session["interview_generation_history"] = metadata.get("interview_generation_history", [])
    return {"students": students, "sessions": sessions, "hint_events": hints}
