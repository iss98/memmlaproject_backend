"""Experiment API. Firestore is the source of truth for roles, groups and progress."""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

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


def db():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    return firestore.client()


def now():
    return datetime.now(timezone.utc).isoformat()


def record(snapshot):
    return {"id": snapshot.id, **(snapshot.to_dict() or {})}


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
        token = auth.verify_id_token(authorization[7:])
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
    try:
        decoded = auth.verify_id_token(tokens["idToken"])
    except Exception:
        raise HTTPException(502, "인증 결과를 확인할 수 없습니다.") from None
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
    try:
        decoded = auth.verify_id_token(tokens["id_token"])
    except Exception:
        raise HTTPException(502, "인증 결과를 확인할 수 없습니다.") from None
    if decoded["uid"] != tokens["user_id"]:
        raise HTTPException(502, "인증 결과가 일치하지 않습니다.")
    auth_profile(decoded["uid"])
    return {"id_token": tokens["id_token"], "refresh_token": tokens["refresh_token"],
            "expires_in": int(tokens["expires_in"])}


@app.get("/me")
def me(user=Depends(principal)):
    return user


@app.get("/home")
def home(user=Depends(principal)):
    groups = [record(s) for s in db().collection("groups").stream()]
    allowed = readable_groups(user)
    groups = [g for g in groups if allowed is None or g["id"] in allowed]
    experiment_ids = set()
    for group in groups:
        experiment_ids.update(group.get("experiment_ids", []))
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
    students = [record(s) for s in db().collection("users").where("group_id", "==", group_id).stream()]
    subgroups = [record(s) for s in db().collection("modeling_subgroups").where("group_id", "==", group_id).stream()]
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
def modeling_catalog(_user=Depends(require_admin)):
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
def create_modeling_problem(body: ModelingProblemIn, _user=Depends(require_admin)):
    ref = db().collection("modeling_problems").document()
    item = {**modeling_problem_fields(body), "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.put("/admin/modeling/problems/{problem_id}")
def update_modeling_problem(problem_id: str, body: ModelingProblemIn, _user=Depends(require_admin)):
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
def create_modeling_set(body: ModelingSetIn, _user=Depends(require_admin)):
    store = db()
    validate_modeling_problem_ids(store, body.problem_ids)
    ref = store.collection("modeling_sets").document()
    item = {"name": body.name.strip(), "problem_ids": body.problem_ids, "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


@app.put("/admin/modeling/sets/{set_id}")
def update_modeling_set(set_id: str, body: ModelingSetIn, _user=Depends(require_admin)):
    store = db()
    ref = store.collection("modeling_sets").document(set_id)
    if not ref.get().exists:
        raise HTTPException(404, "실험 세트가 없습니다.")
    validate_modeling_problem_ids(store, body.problem_ids)
    ref.update({"name": body.name.strip(), "problem_ids": body.problem_ids, "updated_at": now()})
    return record(ref.get())


@app.post("/admin/uploads")
async def upload_image(file: UploadFile = File(...), _user=Depends(require_admin)):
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
        existing = store.collection("modeling_subgroups").where("student_ids", "array_contains", uid).limit(1).stream()
        if any(existing):
            raise HTTPException(400, "이미 소그룹에 배정된 학생이 있습니다.")
    ref = store.collection("modeling_subgroups").document()
    item = {"name": body.name.strip(), "group_id": body.group_id, "set_id": body.set_id,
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
    return item


@app.get("/modeling/my")
def my_modeling(user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 참여할 수 있습니다.")
    matches = [record(s) for s in db().collection("modeling_subgroups").where("student_ids", "array_contains", user["id"]).stream()]
    return matches[0] if matches else None


def chat_id(stage: int, user_id: str):
    return f"{stage}_{'group' if stage < 5 or stage >= 15 else user_id}"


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
        messages = sorted([record(s) for s in ref.collection("messages").stream()], key=lambda m: m["created_at"])
    return {"subgroup": subgroup, "study_set": study_set, "stage": stage,
            "ready": subgroup["ready"].get(user["id"], False) if stage is not None else False,
            "messages": messages}


@app.get("/modeling/{subgroup_id}/logs")
def modeling_logs(subgroup_id: str, user=Depends(principal)):
    if user["role"] == "student":
        raise HTTPException(403, "교사와 관리자만 대화 로그를 볼 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    logs = []
    for chat in db().collection("modeling_subgroups").document(subgroup_id).collection("chats").stream():
        messages = sorted([record(s) for s in chat.reference.collection("messages").stream()], key=lambda m: m["created_at"])
        if messages:
            logs.append({"chat_id": chat.id, "messages": messages})
    return {"subgroup": subgroup, "logs": sorted(logs, key=lambda log: (int(log["chat_id"].split("_")[0]), log["chat_id"]))}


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
        try:
            reply = generate_peer_reply(problem=problem, phase_index=phase_index, conversation=conversation)
        except PeerUnavailable:
            raise HTTPException(503, "AI 동료가 아직 설정되지 않았습니다. 관리자에게 문의하세요.") from None
        except PeerGenerationError:
            raise HTTPException(502, "AI 동료의 응답을 받지 못했습니다. 잠시 후 다시 보내 주세요.") from None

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

@app.post("/modeling/{subgroup_id}/ready")
def ready(subgroup_id: str, body: ReadyIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 단계를 넘길 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    uid = user["id"]
    ref = db().collection("modeling_subgroups").document(subgroup_id)
    transaction = db().transaction()

    @cloud_firestore.transactional
    def mark_ready(tx):
        snap = ref.get(transaction=tx)
        item = snap.to_dict()
        try:
            positions, flags, advanced = advance_progress(item, uid, body.stage)
        except ValueError:
            raise HTTPException(409, "이미 다음 단계로 이동했습니다. 새로고침하세요.")
        tx.update(ref, {"positions": positions, "ready": flags, "updated_at": now()})
        return {"advanced": advanced, "stage": positions[uid]}

    return mark_ready(transaction)
