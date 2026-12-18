"""Experiment API. Firestore is the source of truth for roles, groups and progress."""

from __future__ import annotations

import os
import hashlib
import io
import logging
import random
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, get_args

import firebase_admin
import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth, firestore
from google.cloud import firestore as cloud_firestore, storage
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from .modeling_peer import PEER_NAMES, PeerGenerationError, PeerUnavailable, generate_peer_reply
from .peer_catalog import public_catalog, valid_catalog_id
from .progress import advance_progress

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
logger = logging.getLogger(__name__)
# Firebase permits bounded clock skew for freshly issued tokens. Use the same
# allowance at login, refresh, and every authenticated API request.
AUTH_CLOCK_SKEW_SECONDS = 30


def verify_login_token(token: str):
    try:
        return auth.verify_id_token(token, clock_skew_seconds=AUTH_CLOCK_SKEW_SECONDS)
    except Exception as exc:
        message = str(exc).lower()
        reason = next((label for text, label in (
            ("used too early", "token_not_yet_valid"), ("expired", "expired"),
            ("audience", "project_mismatch"), ("issuer", "issuer_mismatch"),
            ("certificate", "certificate_fetch"), ("signature", "signature"),
        ) if text in message), "verification_failed")
        logger.warning("Firebase login token verification: %s (%s)", reason, type(exc).__name__)
        raise HTTPException(502, "인증 결과를 확인할 수 없습니다.") from None


def db():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


def now():
    return datetime.now(timezone.utc).isoformat()


def record(snapshot):
    return {"id": snapshot.id, **(snapshot.to_dict() or {})}


def group_student(snapshot):
    profile = record(snapshot)
    profile.pop("grade", None)
    profile.pop("gender", None)
    return profile


def username_email(username: str):
    username = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,32}", username):
        raise HTTPException(400, "아이디는 영문 소문자, 숫자, ., _, -로 3~32자여야 합니다.")
    return f"{username}@experiment.example.com"


def principal(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "로그인이 필요합니다.")
    db()
    try:
        token = auth.verify_id_token(authorization[7:], clock_skew_seconds=AUTH_CLOCK_SKEW_SECONDS)
    except Exception:
        raise HTTPException(401, "로그인이 만료되었습니다.") from None
    snap = db().collection("users").document(token["uid"]).get()
    if not snap.exists:
        raise HTTPException(403, "등록되지 않은 계정입니다.")
    return record(snap)


def require_admin(user=Depends(principal)):
    if user["role"] != "admin":
        raise HTTPException(403, "관리자만 사용할 수 있습니다.")
    return user


def require_editor(user=Depends(principal)):
    if user["role"] not in {"admin", "teacher"}:
        raise HTTPException(403, "교사와 관리자만 사용할 수 있습니다.")
    return user


def readable_groups(user):
    if user["role"] == "admin":
        return None
    if user["role"] == "teacher":
        return set(user.get("group_ids", []))
    return {user.get("group_id")}


def can_read_group(user, group_id):
    allowed = readable_groups(user)
    if allowed is not None and group_id not in allowed:
        raise HTTPException(403, "이 그룹을 볼 권한이 없습니다.")


app = FastAPI(title="Experiments API")
origins = [x.strip() for x in os.getenv("FRONTEND_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",") if x.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    experiment_ids: list[str] = Field(default_factory=lambda: ["modeling"])


class UserIn(BaseModel):
    username: str
    password: str = Field(min_length=6)
    display_name: str = Field(min_length=1, max_length=100)
    role: Literal["student", "teacher"]
    group_id: str | None = None
    group_ids: list[str] = Field(default_factory=list)


Gender = Literal["female", "male", "other", "prefer_not_to_say"]


class DemographicsIn(BaseModel):
    grade: int = Field(ge=0, le=12, strict=True)
    gender: Gender


class PhaseIn(BaseModel):
    stem: str = ""
    image_url: str = ""


class ModelingProblemIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phases: list[PhaseIn] = Field(min_length=5, max_length=5)
    catalog_task_id: str | None = Field(default=None, min_length=1, max_length=10)


class ModelingSetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    problem_ids: list[str] = Field(min_length=4, max_length=4)


class SubgroupIn(BaseModel):
    group_id: str
    set_id: str
    student_ids: list[str] = Field(min_length=3, max_length=3)
    name: str = Field(min_length=1, max_length=100)


class MessageIn(BaseModel):
    stage: int = Field(ge=0, le=19)
    text: str = Field(min_length=1, max_length=4000)


class ReadyIn(BaseModel):
    stage: int = Field(ge=0, le=19)


class PreferenceIn(BaseModel):
    stage: int = Field(ge=0, le=19)
    choice: str


class TypingIn(BaseModel):
    stage: int = Field(ge=0, le=19)
    active: bool


class ExportIn(BaseModel):
    subgroup_ids: list[str] = Field(min_length=1)
    problem_numbers: list[int] = Field(min_length=1)


class AffectiveFactorIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    questions: list[str] = Field(min_length=1, max_length=100)


class AffectivePageIn(BaseModel):
    factor_ids: list[str] = Field(min_length=1, max_length=30)


class AffectiveSurveyIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    pages: list[AffectivePageIn] = Field(min_length=1, max_length=20)
    likert_labels: list[str] = Field(min_length=2, max_length=10)
    group_ids: list[str] = Field(min_length=1, max_length=100)


class AffectiveAnswersIn(BaseModel):
    answers: dict[str, int]


class LoginIn(BaseModel):
    username: str
    password: str


class RefreshIn(BaseModel):
    refresh_token: str


@app.get("/health")
def health():
    return {"ok": True}


def firebase_api_key():
    key = os.getenv("FIREBASE_WEB_API_KEY")
    if not key:
        raise HTTPException(503, "백엔드 Firebase 인증 설정이 필요합니다.")
    return key


def auth_profile(uid: str):
    snap = db().collection("users").document(uid).get()
    if not snap.exists:
        raise HTTPException(403, "등록되지 않은 계정입니다.")
    return record(snap)


@app.post("/auth/login")
def login(body: LoginIn):
    key = firebase_api_key()
    email = username_email(body.username)
    try:
        response = httpx.post(
            "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
            params={"key": key},
            json={"email": email, "password": body.password, "returnSecureToken": True},
            timeout=10.0,
        )
    except httpx.RequestError:
        raise HTTPException(503, "인증 서버에 연결할 수 없습니다.") from None
    if response.status_code == 400:
        raise HTTPException(401, "아이디 또는 비밀번호를 확인하세요.")
    if response.status_code != 200:
        raise HTTPException(502, "인증 서버 오류가 발생했습니다.")
    tokens = response.json()
    db()
    decoded = verify_login_token(tokens["idToken"])
    if decoded["uid"] != tokens["localId"]:
        raise HTTPException(502, "인증 결과가 일치하지 않습니다.")
    auth_profile(decoded["uid"])
    return {"id_token": tokens["idToken"], "refresh_token": tokens["refreshToken"],
            "expires_in": int(tokens["expiresIn"])}


@app.post("/auth/refresh")
def refresh_session(body: RefreshIn):
    key = firebase_api_key()
    try:
        response = httpx.post(
            "https://securetoken.googleapis.com/v1/token",
            params={"key": key},
            data={"grant_type": "refresh_token", "refresh_token": body.refresh_token},
            timeout=10.0,
        )
    except httpx.RequestError:
        raise HTTPException(503, "인증 서버에 연결할 수 없습니다.") from None
    if response.status_code == 400:
        raise HTTPException(401, "로그인이 만료되었습니다. 다시 로그인하세요.")
    if response.status_code != 200:
        raise HTTPException(502, "인증 서버 오류가 발생했습니다.")
    tokens = response.json()
    db()
    decoded = verify_login_token(tokens["id_token"])
    if decoded["uid"] != tokens["user_id"]:
        raise HTTPException(502, "인증 결과가 일치하지 않습니다.")
    auth_profile(decoded["uid"])
    return {"id_token": tokens["id_token"], "refresh_token": tokens["refresh_token"],
            "expires_in": int(tokens["expires_in"])}


@app.get("/me")
def me(user=Depends(principal)):
    return user


@app.post("/me/demographics")
def complete_demographics(body: DemographicsIn, user=Depends(principal)):
    store = db()
    ref = store.collection("users").document(user["id"])

    @cloud_firestore.transactional
    def save_missing_fields(transaction):
        snapshot = ref.get(transaction=transaction)
        if not snapshot.exists:
            raise HTTPException(403, "등록되지 않은 계정입니다.")
        profile = record(snapshot)
        minimum_grade = 1 if profile["role"] == "student" else 0
        if body.grade < minimum_grade:
            raise HTTPException(422, "학생은 학년을 선택해야 합니다.")

        changes = {}
        grade = profile.get("grade")
        if type(grade) is not int or not minimum_grade <= grade <= 12:
            changes["grade"] = body.grade
        if profile.get("gender") not in get_args(Gender):
            changes["gender"] = body.gender
        if changes:
            transaction.update(ref, changes)
            profile.update(changes)
        return profile

    return save_missing_fields(store.transaction())


@app.get("/home")
def home(user=Depends(principal)):
    groups = [record(s) for s in db().collection("groups").stream()]
    allowed = readable_groups(user)
    groups = [g for g in groups if allowed is None or g["id"] in allowed]
    experiment_ids = set()
    for group in groups:
        experiment_ids.update(group.get("experiment_ids", []))
    if user["role"] == "student" and user.get("group_id"):
        assigned_geometry = db().collection("geometry_sets").where("group_ids", "array_contains", user["group_id"]).limit(1).stream()
        if next(assigned_geometry, None) is not None:
            experiment_ids.add("geometry")
    if user["role"] == "admin":
        experiment_ids = {"mccba", "modeling", "geometry"}
    return {"user": user, "groups": groups, "experiment_ids": sorted(experiment_ids)}


@app.get("/groups")
def groups(user=Depends(principal)):
    allowed = readable_groups(user)
    return [record(s) for s in db().collection("groups").stream() if allowed is None or s.id in allowed]


@app.get("/groups/{group_id}/results")
def group_results(group_id: str, user=Depends(principal)):
    if user["role"] == "student":
        raise HTTPException(403, "교사와 관리자만 결과를 볼 수 있습니다.")
    can_read_group(user, group_id)
    group = db().collection("groups").document(group_id).get()
    if not group.exists:
        raise HTTPException(404, "그룹이 없습니다.")
    students = [group_student(s) for s in db().collection("users").where("group_id", "==", group_id).stream()]
    subgroups = []
    for snap in db().collection("modeling_subgroups").where("group_id", "==", group_id).stream():
        item = record(snap)
        if item.get("ready_until"):
            item.update(resolve_delayed(snap.reference))
        subgroups.append(item)
    return {"group": record(group), "students": students, "subgroups": subgroups}


@app.get("/admin/roster")
def roster(_user=Depends(require_admin)):
    store = db()
    return {
        "groups": [record(s) for s in store.collection("groups").stream()],
        "users": [record(s) for s in store.collection("users").stream()],
        "modeling_problems": [record(s) for s in store.collection("modeling_problems").stream()],
        "modeling_sets": [record(s) for s in store.collection("modeling_sets").stream()],
        "subgroups": [record(s) for s in store.collection("modeling_subgroups").stream()],
    }


@app.get("/modeling/editor")
def modeling_editor(_user=Depends(require_editor)):
    store = db()
    return {
        "groups": [], "users": [], "subgroups": [],
        "modeling_problems": [record(s) for s in store.collection("modeling_problems").stream()],
        "modeling_sets": [record(s) for s in store.collection("modeling_sets").stream()],
    }


@app.post("/admin/groups")
def create_group(body: GroupIn, _user=Depends(require_admin)):
    ref = db().collection("groups").document()
    item = {"name": body.name.strip(), "experiment_ids": list(set(body.experiment_ids)), "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.post("/admin/users")
def create_user(body: UserIn, _user=Depends(require_admin)):
    store = db()
    group_ids = [body.group_id] if body.role == "student" else body.group_ids
    if body.role == "student" and not body.group_id:
        raise HTTPException(400, "학생의 그룹을 선택하세요.")
    if body.role == "teacher" and not group_ids:
        raise HTTPException(400, "교사에게 연결할 그룹을 선택하세요.")
    for group_id in group_ids:
        if not store.collection("groups").document(group_id).get().exists:
            raise HTTPException(400, "선택한 그룹이 없습니다.")
    email = username_email(body.username)
    try:
        firebase_user = auth.create_user(email=email, password=body.password, display_name=body.display_name.strip())
    except Exception as exc:
        raise HTTPException(400, f"계정을 만들 수 없습니다: {exc}") from None
    item = {"username": body.username.strip().lower(), "display_name": body.display_name.strip(),
            "role": body.role, "group_id": body.group_id if body.role == "student" else None,
            "group_ids": group_ids if body.role == "teacher" else [], "created_at": now()}
    try:
        store.collection("users").document(firebase_user.uid).set(item)
    except Exception:
        auth.delete_user(firebase_user.uid)
        raise
    return {"id": firebase_user.uid, **item}


@app.get("/admin/modeling/catalog")
def modeling_catalog(_user=Depends(require_editor)):
    return public_catalog()


def modeling_problem_fields(body: ModelingProblemIn):
    fields = {"name": body.name.strip(), "phases": [phase.model_dump() for phase in body.phases]}
    if "catalog_task_id" in body.model_fields_set:
        task_id = body.catalog_task_id.strip().upper() if body.catalog_task_id is not None else None
        if task_id is not None and not valid_catalog_id(task_id):
            raise HTTPException(400, "연구 과제 목록에 없는 과제입니다.")
        fields["catalog_task_id"] = task_id
    return fields


@app.post("/admin/modeling/problems")
def create_modeling_problem(body: ModelingProblemIn, _user=Depends(require_editor)):
    ref = db().collection("modeling_problems").document()
    item = {**modeling_problem_fields(body), "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.put("/admin/modeling/problems/{problem_id}")
def update_modeling_problem(problem_id: str, body: ModelingProblemIn, _user=Depends(require_editor)):
    ref = db().collection("modeling_problems").document(problem_id)
    if not ref.get().exists:
        raise HTTPException(404, "모델링 문제가 없습니다.")
    ref.update({**modeling_problem_fields(body), "updated_at": now()})
    return record(ref.get())

def validate_modeling_problem_ids(store, problem_ids: list[str]):
    if len(set(problem_ids)) != 4:
        raise HTTPException(400, "서로 다른 모델링 문제 4개를 선택하세요.")
    for problem_id in problem_ids:
        if not store.collection("modeling_problems").document(problem_id).get().exists:
            raise HTTPException(400, "선택한 모델링 문제가 없습니다.")


@app.post("/admin/modeling/sets")
def create_modeling_set(body: ModelingSetIn, _user=Depends(require_editor)):
    store = db()
    validate_modeling_problem_ids(store, body.problem_ids)
    ref = store.collection("modeling_sets").document()
    item = {"name": body.name.strip(), "problem_ids": body.problem_ids, "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.put("/admin/modeling/sets/{set_id}")
def update_modeling_set(set_id: str, body: ModelingSetIn, _user=Depends(require_editor)):
    store = db()
    ref = store.collection("modeling_sets").document(set_id)
    if not ref.get().exists:
        raise HTTPException(404, "실험 세트가 없습니다.")
    validate_modeling_problem_ids(store, body.problem_ids)
    ref.update({"name": body.name.strip(), "problem_ids": body.problem_ids, "updated_at": now()})
    return record(ref.get())


@app.post("/admin/uploads")
async def upload_image(file: UploadFile = File(...), _user=Depends(require_editor)):
    if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(400, "PNG, JPG, WebP 이미지만 올릴 수 있습니다.")
    data = await file.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(400, "이미지는 8MB 이하만 올릴 수 있습니다.")
    bucket_name = os.getenv("IMAGE_BUCKET")
    if not bucket_name:
        raise HTTPException(503, "IMAGE_BUCKET 설정이 필요합니다.")
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[file.content_type]
    asset_id = f"{uuid.uuid4().hex}.{ext}"
    path = f"modeling/{asset_id}"
    blob = storage.Client().bucket(bucket_name).blob(path)
    blob.upload_from_string(data, content_type=file.content_type)
    return {"url": asset_id}


@app.get("/assets/{asset_id}")
def image_asset(asset_id: str, _user=Depends(principal)):
    if not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", asset_id):
        raise HTTPException(404, "이미지가 없습니다.")
    bucket_name = os.getenv("IMAGE_BUCKET")
    if not bucket_name:
        raise HTTPException(503, "IMAGE_BUCKET 설정이 필요합니다.")
    blob = storage.Client().bucket(bucket_name).blob(f"modeling/{asset_id}")
    if not blob.exists():
        raise HTTPException(404, "이미지가 없습니다.")
    media_type = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[asset_id.split(".")[-1]]
    return Response(blob.download_as_bytes(), media_type=media_type)


@app.post("/admin/subgroups")
def create_subgroup(body: SubgroupIn, _user=Depends(require_admin)):
    store = db()
    if len(set(body.student_ids)) != 3:
        raise HTTPException(400, "서로 다른 학생 3명을 선택하세요.")
    group = store.collection("groups").document(body.group_id).get()
    study_set = store.collection("modeling_sets").document(body.set_id).get()
    if not group.exists or not study_set.exists or len(study_set.get("problem_ids") or []) != 4:
        raise HTTPException(400, "그룹 또는 실험 세트가 없습니다.")
    for uid in body.student_ids:
        snap = store.collection("users").document(uid).get()
        if not snap.exists or snap.get("role") != "student" or snap.get("group_id") != body.group_id:
            raise HTTPException(400, "같은 그룹의 학생 3명을 선택하세요.")
    ref = store.collection("modeling_subgroups").document()
    item = {"name": body.name.strip(), "experiment_code": uuid.uuid4().hex[:8].upper(),
            "group_id": body.group_id, "set_id": body.set_id,
            "student_ids": body.student_ids, "positions": {uid: 0 for uid in body.student_ids},
            "ready": {uid: False for uid in body.student_ids}, "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


def get_subgroup(subgroup_id: str, user):
    snap = db().collection("modeling_subgroups").document(subgroup_id).get()
    if not snap.exists:
        raise HTTPException(404, "소그룹이 없습니다.")
    item = record(snap)
    if user["role"] == "student":
        if user["id"] not in item["student_ids"]:
            raise HTTPException(403, "이 소그룹에 참여할 수 없습니다.")
    else:
        can_read_group(user, item["group_id"])
    if item.get("ready_until"):
        item.update(resolve_delayed(snap.reference))
    return item


@app.get("/modeling/my")
def my_modeling(user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 참여할 수 있습니다.")
    matches = [get_subgroup(s.id, user) for s in db().collection("modeling_subgroups").where("student_ids", "array_contains", user["id"]).stream()]
    return sorted(matches, key=lambda item: (item.get("created_at", ""), item["id"]))


def chat_id(stage: int, user_id: str):
    return f"{stage}_{'group' if stage < 5 or stage >= 15 else user_id}"


PROBLEM_ALIAS_NAMES = (
    ("철수", "영희", "민수"),
    ("지호", "민지", "성윤"),
    ("서준", "수아", "도윤"),
    ("하준", "지우", "예린"),
)


def aliases(subgroup: dict, stage: int, viewer_id: str):
    problem = stage // 5
    pool = PROBLEM_ALIAS_NAMES[problem]
    offset = int(hashlib.sha256(subgroup["id"].encode()).hexdigest(), 16) % len(pool)
    names = {uid: pool[(index + offset + problem) % len(pool)]
             for index, uid in enumerate(subgroup["student_ids"])}
    if stage < 5 or stage >= 15:
        return names
    own_index = pool.index(names[viewer_id])
    return {viewer_id: names[viewer_id],
            "peer_realistic": pool[(own_index + 1) % len(pool)],
            "peer_mathematical": pool[(own_index + 2) % len(pool)]}


def public_message(subgroup: dict, stage: int, message: dict, viewer_id: str, student_view=False):
    names = aliases(subgroup, stage, viewer_id)
    result = {**message, "sender_name": names.get(message.get("sender_id"), "참여자")}
    if student_view:
        result = {key: value for key, value in result.items() if key not in {"peer_role", "kind", "sender_id"}}
        result["is_mine"] = message.get("sender_id") == viewer_id
    return result


def resolve_delayed(subgroup_ref):
    @cloud_firestore.transactional
    def resolve(tx):
        snap = subgroup_ref.get(transaction=tx)
        item = snap.to_dict() or {}
        positions = dict(item.get("positions", {}))
        ready = dict(item.get("ready", {}))
        deadlines = dict(item.get("ready_until", {}))
        current = time.time()
        changed = False
        for uid in item.get("student_ids", []):
            stage = positions.get(uid, 20)
            if 5 <= stage < 14 and ready.get(uid) and deadlines.get(uid, current + 1) <= current:
                positions[uid], ready[uid] = stage + 1, False
                deadlines.pop(uid, None)
                changed = True
        if all(positions.get(uid) == 14 and ready.get(uid) and deadlines.get(uid, current + 1) <= current
               for uid in item.get("student_ids", [])) and item.get("student_ids"):
            for uid in item["student_ids"]:
                positions[uid], ready[uid] = 15, False
                deadlines.pop(uid, None)
            changed = True
        if changed:
            tx.update(subgroup_ref, {"positions": positions, "ready": ready,
                                     "ready_until": deadlines, "updated_at": now()})
            item.update(positions=positions, ready=ready, ready_until=deadlines)
        return item
    return resolve(db().transaction())


@app.get("/modeling/{subgroup_id}/state")
def modeling_state(subgroup_id: str, user=Depends(principal)):
    subgroup = get_subgroup(subgroup_id, user)
    store = db()
    study_set_snap = store.collection("modeling_sets").document(subgroup["set_id"]).get()
    if not study_set_snap.exists:
        raise HTTPException(404, "실험 세트가 없습니다.")
    study_set = record(study_set_snap)
    if len(study_set.get("problem_ids", [])) != 4:
        raise HTTPException(409, "실험 세트의 모델링 문제를 확인하세요.")
    phases = []
    for problem_id in study_set["problem_ids"]:
        problem = store.collection("modeling_problems").document(problem_id).get()
        if not problem.exists or len(problem.get("phases") or []) != 5:
            raise HTTPException(409, "실험 세트의 모델링 문제를 확인하세요.")
        phases.extend(problem.get("phases"))
    study_set["phases"] = phases
    stage = subgroup["positions"].get(user["id"]) if user["role"] == "student" else None
    messages = []
    if stage is not None and stage < 20:
        ref = store.collection("modeling_subgroups").document(subgroup_id).collection("chats").document(chat_id(stage, user["id"]))
        messages = sorted([public_message(subgroup, stage, record(s), user["id"], student_view=True)
                           for s in ref.collection("messages").stream()], key=lambda m: m["created_at"])
        chat_data = ref.get().to_dict() or {}
        typing = [aliases(subgroup, stage, user["id"]).get(uid, "참여자")
                  for uid, expires in chat_data.get("typing", {}).items()
                  if uid != user["id"] and expires > time.time()]
        selected = (ref.collection("preferences").document(user["id"]).get().to_dict() or {}).get("choice")
        preference = aliases(subgroup, stage, user["id"]).get(selected) if selected else None
    else:
        typing, preference = [], None
    return {"subgroup": subgroup, "study_set": study_set, "stage": stage,
            "ready": subgroup["ready"].get(user["id"], False) if stage is not None else False,
            "messages": messages, "typing": typing, "preference": preference,
            "candidates": {name: name for name in aliases(subgroup, stage, user["id"]).values()}
                          if stage is not None and stage < 20 else {},
            "own_candidate": aliases(subgroup, stage, user["id"]).get(user["id"]) if stage is not None and stage < 20 else None}


@app.get("/modeling/{subgroup_id}/logs")
def modeling_logs(subgroup_id: str, user=Depends(principal)):
    if user["role"] == "student":
        raise HTTPException(403, "교사와 관리자만 대화 로그를 볼 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    logs = []
    for chat in db().collection("modeling_subgroups").document(subgroup_id).collection("chats").stream():
        stage = int(chat.id.split("_")[0])
        audience = chat.id.split("_", 1)[1]
        viewer = audience if audience != "group" else subgroup["student_ids"][0]
        messages = sorted([public_message(subgroup, stage, record(s), viewer)
                           for s in chat.reference.collection("messages").stream()], key=lambda m: m["created_at"])
        names = aliases(subgroup, stage, viewer)
        preferences = []
        for snapshot in chat.reference.collection("preferences").stream():
            preference = record(snapshot)
            voter = preference.get("student_id") or snapshot.id
            preferences.append({**preference, "student_id": voter, "voter_alias": names.get(voter),
                                "choice_alias": names.get(preference.get("choice")) or preference.get("alias")})
        if messages or preferences:
            logs.append({"chat_id": chat.id, "stage": stage, "audience": audience,
                         "messages": messages, "preferences": preferences})
    students = {}
    for uid in subgroup["student_ids"]:
        snap = db().collection("users").document(uid).get()
        students[uid] = snap.get("display_name") if snap.exists else uid
    return {"subgroup": subgroup, "students": students,
            "logs": sorted(logs, key=lambda log: (int(log["chat_id"].split("_")[0]), log["chat_id"]))}


@app.post("/modeling/export")
def export_modeling(body: ExportIn, user=Depends(principal)):
    if user["role"] == "student":
        raise HTTPException(403, "교사와 관리자만 다운로드할 수 있습니다.")
    if len(body.subgroup_ids) > 40 or len(body.problem_numbers) > 4 or len(set(body.subgroup_ids)) != len(body.subgroup_ids):
        raise HTTPException(400, "선택한 소그룹과 문제를 확인하세요.")
    if any(number not in {1, 2, 3, 4} for number in body.problem_numbers):
        raise HTTPException(400, "문제 번호를 확인하세요.")
    from openpyxl import Workbook

    def safe(value):
        value = str(value or "")
        return "'" + value if value.startswith(("=", "+", "-", "@")) else value

    workbook = Workbook()
    workbook.remove(workbook.active)
    for subgroup_id in body.subgroup_ids:
        subgroup = get_subgroup(subgroup_id, user)
        logs = modeling_logs(subgroup_id, user)["logs"]
        for number in sorted(set(body.problem_numbers)):
            sheet = workbook.create_sheet(f"{subgroup['experiment_code'] if subgroup.get('experiment_code') else subgroup_id[:8]}_{number}번")
            sheet.append(["종류", "실험 코드", "소그룹", "문제", "단계", "대화 대상", "순서",
                          "가상 이름", "화자 ID", "내용 / 선호 대상", "입력 시각"])
            for log in logs:
                if log["stage"] // 5 + 1 != number:
                    continue
                audience = log["audience"]
                for turn, message in enumerate(log["messages"], 1):
                    sheet.append(["대화", subgroup.get("experiment_code", subgroup_id[:8]), safe(subgroup["name"]),
                                  number, log["stage"] % 5 + 1, audience, turn, safe(message["sender_name"]),
                                  safe(message.get("sender_id")), safe(message["text"]), message.get("created_at", "")])
                for preference in log["preferences"]:
                    sheet.append(["선호도", subgroup.get("experiment_code", subgroup_id[:8]), safe(subgroup["name"]),
                                  number, log["stage"] % 5 + 1, audience, "", safe(preference.get("alias")),
                                  safe(preference.get("student_id")), safe(preference.get("choice")),
                                  preference.get("created_at", "")])
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
    output = io.BytesIO()
    workbook.save(output)
    return Response(output.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="modeling-results.xlsx"'})


@app.get("/modeling/{subgroup_id}/history")
def modeling_history(subgroup_id: str, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 볼 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    stage = subgroup["positions"][user["id"]]
    first = (min(stage, 19) // 5) * 5
    chats = db().collection("modeling_subgroups").document(subgroup_id).collection("chats")
    history = []
    for prior in range(first, min(stage, 20)):
        messages = sorted([public_message(subgroup, prior, record(s), user["id"], student_view=True)
                           for s in chats.document(chat_id(prior, user["id"])).collection("messages").stream()],
                          key=lambda m: m["created_at"])
        history.append({"stage": prior, "messages": messages})
    return history


@app.post("/modeling/{subgroup_id}/preference")
def save_preference(subgroup_id: str, body: PreferenceIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 선택할 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    check_chat_stage(subgroup, user["id"], body.stage)
    choices = aliases(subgroup, body.stage, user["id"])
    selected = next((key for key, name in choices.items() if name == body.choice), None)
    if selected is None:
        raise HTTPException(400, "대화 참여자 중 한 명을 선택하세요.")
    chat_ref = db().collection("modeling_subgroups").document(subgroup_id).collection("chats").document(chat_id(body.stage, user["id"]))
    chat_ref.set({"stage": body.stage, "audience": user["id"] if 5 <= body.stage < 15 else "group"}, merge=True)
    chat_ref.collection("preferences").document(user["id"]).set(
        {"stage": body.stage, "choice": selected, "alias": choices[selected],
         "student_id": user["id"], "created_at": now()})
    return {"ok": True}


@app.post("/modeling/{subgroup_id}/typing")
def set_typing(subgroup_id: str, body: TypingIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 입력 상태를 보낼 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    check_chat_stage(subgroup, user["id"], body.stage)
    chat_ref = db().collection("modeling_subgroups").document(subgroup_id).collection("chats").document(chat_id(body.stage, user["id"]))
    chat_ref.set({"typing": {user["id"]: time.time() + 6 if body.active else 0}}, merge=True)
    return {"ok": True}


PEER_HISTORY_LIMIT = 12


def check_chat_stage(subgroup: dict | None, uid: str, stage: int):
    if not subgroup or uid not in subgroup["student_ids"]:
        raise HTTPException(403, "이 소그룹에 참여할 수 없습니다.")
    if subgroup["positions"].get(uid) != stage or subgroup["ready"].get(uid):
        raise HTTPException(409, "현재 단계에서 채팅할 수 없습니다.")


def selected_modeling_problem(store, set_id: str, stage: int):
    study_set = store.collection("modeling_sets").document(set_id).get().to_dict() or {}
    problem_ids = study_set.get("problem_ids") or []
    if len(problem_ids) != 4:
        raise HTTPException(409, "실험 세트의 모델링 문제를 확인하세요.")
    problem = store.collection("modeling_problems").document(problem_ids[stage // 5]).get().to_dict() or {}
    if len(problem.get("phases") or []) != 5:
        raise HTTPException(409, "실험 세트의 모델링 문제를 확인하세요.")
    return problem


def peer_history(subgroup_ref, stage: int, uid: str):
    """Read a bounded tail from this student's private chats for this problem."""
    first_stage = stage - stage % 5
    recent = []
    for prior_stage in range(stage, first_stage - 1, -1):
        messages = subgroup_ref.collection("chats").document(chat_id(prior_stage, uid)).collection("messages")
        query = messages.order_by("created_at", direction=cloud_firestore.Query.DESCENDING)
        for snapshot in query.limit(PEER_HISTORY_LIMIT - len(recent)).stream():
            message = snapshot.to_dict()
            if message.get("sender_id") == uid and message.get("kind") == "student":
                speaker = "student"
            elif message.get("kind") == "participant":
                role = message.get("peer_role")
                speaker = role if role in PEER_NAMES else "previous_peer"
            else:
                continue
            recent.append({"phase": prior_stage - first_stage, "speaker": speaker, "text": message["text"][:1000]})
        if len(recent) >= PEER_HISTORY_LIMIT:
            break
    return recent[::-1]


@app.post("/modeling/{subgroup_id}/messages")
def send_message(subgroup_id: str, body: MessageIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 채팅할 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    uid = user["id"]
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "대화 내용을 입력하세요.")
    check_chat_stage(subgroup, uid, body.stage)

    store = db()
    subgroup_ref = store.collection("modeling_subgroups").document(subgroup_id)
    chat_ref = subgroup_ref.collection("chats").document(chat_id(body.stage, uid))
    private = 5 <= body.stage < 15
    student_ref = chat_ref.collection("messages").document()
    last_turn_id = None
    reply = None

    if private:
        last_turn_id = (chat_ref.get().to_dict() or {}).get("last_turn_id")
        phase_index = body.stage % 5
        problem = selected_modeling_problem(store, subgroup["set_id"], body.stage)
        conversation = peer_history(subgroup_ref, body.stage, uid)
        conversation.append({"phase": phase_index, "speaker": "student", "text": text})
        chat_ref.set({"typing": {"peer": time.time() + 25}}, merge=True)
        try:
            reply = generate_peer_reply(problem=problem, phase_index=phase_index, conversation=conversation)
        except PeerUnavailable:
            raise HTTPException(503, "AI 동료가 아직 설정되지 않았습니다. 관리자에게 문의하세요.") from None
        except PeerGenerationError:
            raise HTTPException(502, "AI 동료의 응답을 받지 못했습니다. 잠시 후 다시 보내 주세요.") from None
        finally:
            chat_ref.set({"typing": {"peer": 0}}, merge=True)

    @cloud_firestore.transactional
    def write_message(tx):
        current = subgroup_ref.get(transaction=tx).to_dict()
        check_chat_stage(current, uid, body.stage)
        chat = {"stage": body.stage, "audience": uid if private else "group"}
        if reply is not None:
            previous = (chat_ref.get(transaction=tx).to_dict() or {}).get("last_turn_id")
            if previous != last_turn_id:
                raise HTTPException(409, "대화가 갱신되었습니다. 내용을 확인한 뒤 다시 보내 주세요.")
            chat["last_turn_id"] = student_ref.id

        tx.set(chat_ref, chat, merge=True)
        tx.set(student_ref, {"sender_id": uid, "sender_name": user["display_name"],
                            "text": text, "created_at": now(), "kind": "student"})
        if reply is not None:
            tx.set(chat_ref.collection("messages").document(), {"sender_id": f"peer_{reply.role}",
                "sender_name": PEER_NAMES[reply.role], "text": reply.text, "created_at": now(),
                "kind": "participant", "peer_role": reply.role})

    write_message(store.transaction())
    return {"ok": True}

PEER_STAGE_DELAY_SECONDS = 7


@app.post("/modeling/{subgroup_id}/ready")
def ready(subgroup_id: str, body: ReadyIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 단계를 넘길 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    uid = user["id"]
    ref = db().collection("modeling_subgroups").document(subgroup_id)
    chat_ref = ref.collection("chats").document(chat_id(body.stage, uid))
    if not chat_ref.collection("preferences").document(uid).get().exists:
        raise HTTPException(400, "이번 단계에서 도움이 된 참여자를 선택하세요.")
    transaction = db().transaction()

    @cloud_firestore.transactional
    def mark_ready(tx):
        snap = ref.get(transaction=tx)
        item = snap.to_dict()
        if 5 <= body.stage < 15:
            if item["positions"].get(uid) != body.stage or item["ready"].get(uid):
                raise HTTPException(409, "이미 다음 단계로 이동했습니다. 새로고침하세요.")
            flags = dict(item["ready"])
            flags[uid] = True
            deadlines = dict(item.get("ready_until", {}))
            deadlines[uid] = time.time() + PEER_STAGE_DELAY_SECONDS
            tx.update(ref, {"ready": flags, "ready_until": deadlines, "updated_at": now()})
            return {"advanced": False, "stage": body.stage}
        try:
            positions, flags, advanced = advance_progress(item, uid, body.stage)
        except ValueError:
            raise HTTPException(409, "이미 다음 단계로 이동했습니다. 새로고침하세요.")
        tx.update(ref, {"positions": positions, "ready": flags, "updated_at": now()})
        return {"advanced": advanced, "stage": positions[uid]}

    return mark_ready(transaction)


def affective_factor_fields(body: AffectiveFactorIn):
    name = body.name.strip()
    questions = [question.strip() for question in body.questions]
    if not name or any(not question or len(question) > 1000 for question in questions):
        raise HTTPException(400, "factor 이름과 모든 문항을 입력하세요.")
    return {"name": name, "questions": questions}


def affective_survey_for_editor(survey_id: str, user: dict):
    snap = db().collection("affective_surveys").document(survey_id).get()
    if not snap.exists:
        raise HTTPException(404, "설문이 없습니다.")
    survey = record(snap)
    allowed = readable_groups(user)
    if user["role"] == "student" or (allowed is not None
            and survey.get("created_by") != user["id"]
            and not set(survey.get("group_ids", [])).intersection(allowed)):
        raise HTTPException(403, "이 설문을 볼 권한이 없습니다.")
    return survey


def affective_assigned(survey: dict, user: dict):
    if survey.get("assignment_mode") == "groups":
        return user.get("group_id") in survey.get("group_ids", [])
    return user["id"] in survey.get("student_ids", [])


def affective_question_order(survey: dict, survey_id: str, uid: str, page_index: int):
    keys = [f"{factor['id']}:{index}"
            for factor in survey["pages"][page_index]["factors"]
            for index in range(len(factor["questions"]))]
    original = keys[:]
    seed = int(hashlib.sha256(f"{survey_id}:{uid}:{page_index}".encode()).hexdigest(), 16)
    random.Random(seed).shuffle(keys)
    if len(keys) > 1 and keys == original:
        keys = keys[1:] + keys[:1]
    return keys


@app.get("/affective/editor")
def affective_editor(user=Depends(require_editor)):
    store = db()
    allowed = readable_groups(user)
    groups = [record(s) for s in store.collection("groups").stream()
              if allowed is None or s.id in allowed]
    students = [group_student(s) for s in store.collection("users").stream()
                if s.get("role") == "student" and (allowed is None or s.get("group_id") in allowed)]
    surveys = [record(s) for s in store.collection("affective_surveys").stream()]
    if allowed is not None:
        surveys = [survey for survey in surveys if survey.get("created_by") == user["id"]
                   or set(survey.get("group_ids", [])).intersection(allowed)]
        surveys = [{**survey, "group_ids": [group_id for group_id in survey.get("group_ids", [])
                                            if group_id in allowed]} for survey in surveys]
    visible_students = {student["id"] for student in students}
    surveys = [{**survey, "student_ids": [student["id"] for student in students
                if student["group_id"] in survey.get("group_ids", [])]
                if survey.get("assignment_mode") == "groups"
                else [uid for uid in survey.get("student_ids", []) if uid in visible_students]}
               for survey in surveys]
    return {
        "factors": sorted([{**record(s), "can_edit": user["role"] == "admin" or s.get("created_by") == user["id"]}
                           for s in store.collection("affective_factors").stream()],
                          key=lambda item: item["name"]),
        "surveys": sorted(surveys, key=lambda item: item["title"]),
        "groups": sorted(groups, key=lambda item: item["name"]),
        "students": sorted(students, key=lambda item: item["display_name"]),
    }


@app.post("/affective/factors")
def create_affective_factor(body: AffectiveFactorIn, user=Depends(require_editor)):
    ref = db().collection("affective_factors").document()
    item = {**affective_factor_fields(body), "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.put("/affective/factors/{factor_id}")
def update_affective_factor(factor_id: str, body: AffectiveFactorIn, user=Depends(require_editor)):
    ref = db().collection("affective_factors").document(factor_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(404, "factor가 없습니다.")
    if user["role"] != "admin" and snap.get("created_by") != user["id"]:
        raise HTTPException(403, "자신이 만든 factor만 수정할 수 있습니다.")
    ref.update({**affective_factor_fields(body), "updated_at": now()})
    return record(ref.get())


@app.post("/affective/surveys")
def create_affective_survey(body: AffectiveSurveyIn, user=Depends(require_editor)):
    title = body.title.strip()
    labels = [label.strip() for label in body.likert_labels]
    if not title or any(not label or len(label) > 100 for label in labels):
        raise HTTPException(400, "설문 이름과 척도 문구를 모두 입력하세요.")
    group_ids = list(dict.fromkeys(body.group_ids))
    if len(group_ids) != len(body.group_ids):
        raise HTTPException(400, "그룹이 중복 선택되었습니다.")
    store = db()
    allowed = readable_groups(user)
    for group_id in group_ids:
        snap = store.collection("groups").document(group_id).get()
        if not snap.exists:
            raise HTTPException(400, "선택한 그룹이 없습니다.")
        if allowed is not None and group_id not in allowed:
            raise HTTPException(403, "담당 그룹만 배정할 수 있습니다.")
    used_factors = set()
    pages = []
    question_count = 0
    for page in body.pages:
        if len(set(page.factor_ids)) != len(page.factor_ids):
            raise HTTPException(400, "한 페이지에 같은 factor를 두 번 넣을 수 없습니다.")
        factors = []
        for factor_id in page.factor_ids:
            if factor_id in used_factors:
                raise HTTPException(400, "한 설문에서 같은 factor를 두 번 사용할 수 없습니다.")
            snap = store.collection("affective_factors").document(factor_id).get()
            if not snap.exists:
                raise HTTPException(400, "선택한 factor가 없습니다.")
            factor = snap.to_dict() or {}
            factors.append({"id": factor_id, "name": factor["name"], "questions": factor["questions"]})
            question_count += len(factor["questions"])
            if question_count > 300:
                raise HTTPException(400, "한 설문의 문항은 최대 300개입니다.")
            used_factors.add(factor_id)
        pages.append({"factors": factors})
    ref = store.collection("affective_surveys").document()
    item = {"title": title, "pages": pages, "likert_labels": labels,
            "assignment_mode": "groups", "group_ids": sorted(group_ids),
            "created_by": user["id"], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.get("/affective/my")
def my_affective_surveys(user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 참여할 수 있습니다.")
    store = db()
    candidates = {}
    if user.get("group_id"):
        for snap in store.collection("affective_surveys").where("group_ids", "array_contains", user["group_id"]).stream():
            candidates[snap.id] = snap
    for snap in store.collection("affective_surveys").where("student_ids", "array_contains", user["id"]).stream():
        candidates[snap.id] = snap
    surveys = []
    for snap in candidates.values():
        survey = record(snap)
        if not affective_assigned(survey, user):
            continue
        response = store.collection("affective_responses").document(f"{snap.id}_{user['id']}").get().to_dict() or {}
        surveys.append({"id": snap.id, "title": survey["title"], "page_count": len(survey["pages"]),
                        "page_index": response.get("page_index", 0),
                        "submitted_at": response.get("submitted_at"), "created_at": survey["created_at"]})
    return sorted(surveys, key=lambda survey: (survey["created_at"], survey["title"]), reverse=True)


@app.get("/affective/surveys/{survey_id}")
def student_affective_survey(survey_id: str, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 참여할 수 있습니다.")
    store = db()
    snap = store.collection("affective_surveys").document(survey_id).get()
    if not snap.exists:
        raise HTTPException(404, "설문이 없습니다.")
    survey = snap.to_dict() or {}
    if not affective_assigned(survey, user):
        raise HTTPException(403, "배정된 설문이 아닙니다.")
    response = store.collection("affective_responses").document(f"{survey_id}_{user['id']}").get().to_dict() or {}
    page_index = response.get("page_index", 0)
    return {"id": survey_id, "title": survey["title"], "pages": survey["pages"],
            "likert_labels": survey["likert_labels"],
            "page_index": page_index, "answers": response.get("answers", {}),
            "submitted_at": response.get("submitted_at"),
            "question_order": affective_question_order(survey, survey_id, user["id"], page_index)
            if page_index < len(survey["pages"]) else []}


@app.post("/affective/surveys/{survey_id}/pages/{page_index}")
def submit_affective_page(survey_id: str, page_index: int, body: AffectiveAnswersIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 응답할 수 있습니다.")
    store = db()
    snap = store.collection("affective_surveys").document(survey_id).get()
    if not snap.exists:
        raise HTTPException(404, "설문이 없습니다.")
    survey = snap.to_dict() or {}
    if not affective_assigned(survey, user):
        raise HTTPException(403, "배정된 설문이 아닙니다.")
    if not 0 <= page_index < len(survey["pages"]):
        raise HTTPException(400, "설문 페이지를 확인하세요.")
    expected = {f"{factor['id']}:{index}"
                for factor in survey["pages"][page_index]["factors"]
                for index in range(len(factor["questions"]))}
    if set(body.answers) != expected or any(type(value) is not int or not 1 <= value <= len(survey["likert_labels"])
                                             for value in body.answers.values()):
        raise HTTPException(400, "이 페이지의 모든 문항에 척도 범위 안에서 응답하세요.")
    ref = store.collection("affective_responses").document(f"{survey_id}_{user['id']}")

    @cloud_firestore.transactional
    def write_page(tx):
        current = ref.get(transaction=tx).to_dict() or {}
        if current.get("submitted_at") or current.get("page_index", 0) != page_index:
            raise HTTPException(409, "이미 저장된 페이지입니다. 설문을 새로고침하세요.")
        finished = page_index + 1 == len(survey["pages"])
        item = {"survey_id": survey_id, "student_id": user["id"],
                "answers": {**current.get("answers", {}), **body.answers},
                "page_index": page_index + 1, "updated_at": now()}
        if finished:
            item["submitted_at"] = now()
        tx.set(ref, item)
        return {"page_index": page_index + 1, "submitted_at": item.get("submitted_at")}

    return write_page(store.transaction())


@app.get("/affective/surveys/{survey_id}/results")
def affective_results(survey_id: str, user=Depends(require_editor)):
    survey = affective_survey_for_editor(survey_id, user)
    store = db()
    responses = []
    allowed = readable_groups(user)
    if survey.get("assignment_mode") == "groups":
        student_ids = [snapshot.id for snapshot in store.collection("users").stream()
                       if snapshot.get("role") == "student" and snapshot.get("group_id") in survey.get("group_ids", [])]
        student_ids += [snapshot.get("student_id") for snapshot in store.collection("affective_responses")
                        .where("survey_id", "==", survey_id).stream()]
        student_ids = list(dict.fromkeys(student_ids))
    else:
        student_ids = survey.get("student_ids", [])
    for uid in student_ids:
        snap = store.collection("users").document(uid).get()
        profile = snap.to_dict() or {}
        if allowed is not None and profile.get("group_id") not in allowed:
            continue
        response = store.collection("affective_responses").document(f"{survey_id}_{uid}").get().to_dict() or {}
        responses.append({"student_id": uid, "student_name": profile.get("display_name", uid),
                          "group_id": profile.get("group_id"), "page_index": response.get("page_index", 0),
                          "answers": response.get("answers", {}), "submitted_at": response.get("submitted_at")})
    return {"survey": {"id": survey_id, "title": survey["title"], "pages": survey["pages"],
                       "likert_labels": survey["likert_labels"]}, "responses": responses}


from .geometry import router as geometry_router
from .mccba import router as mccba_router

app.include_router(geometry_router)
app.include_router(mccba_router)
