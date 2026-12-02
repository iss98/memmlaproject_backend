"""Experiment API. Firestore is the source of truth for roles, groups and progress."""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from typing import Literal

import firebase_admin
from fastapi import Depends, FastAPI, File, Header, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth, firestore
from google.cloud import firestore as cloud_firestore, storage
from pydantic import BaseModel, Field

from .progress import advance_progress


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
        raise HTTPException(403, "이 GROUP을 볼 권한이 없습니다.")


app = FastAPI(title="Experiments API")
origins = [x.strip() for x in os.getenv("FRONTEND_ORIGINS", "http://localhost:5173").split(",") if x.strip()]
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


class SetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phases: list[PhaseIn] = Field(min_length=20, max_length=20)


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


@app.get("/health")
def health():
    return {"ok": True}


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
        raise HTTPException(404, "GROUP이 없습니다.")
    students = [record(s) for s in db().collection("users").where("group_id", "==", group_id).stream()]
    subgroups = [record(s) for s in db().collection("subgroups").where("group_id", "==", group_id).stream()]
    return {"group": record(group), "students": students, "subgroups": subgroups}


@app.get("/admin/roster")
def roster(_user=Depends(require_admin)):
    store = db()
    return {
        "groups": [record(s) for s in store.collection("groups").stream()],
        "users": [record(s) for s in store.collection("users").stream()],
        "sets": [record(s) for s in store.collection("modeling_sets").stream()],
        "subgroups": [record(s) for s in store.collection("subgroups").stream()],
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
        raise HTTPException(400, "학생의 GROUP을 선택하세요.")
    if body.role == "teacher" and not group_ids:
        raise HTTPException(400, "교사에게 연결할 GROUP을 선택하세요.")
    for group_id in group_ids:
        if not store.collection("groups").document(group_id).get().exists:
            raise HTTPException(400, "선택한 GROUP이 없습니다.")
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


@app.post("/admin/sets")
def create_set(body: SetIn, _user=Depends(require_admin)):
    ref = db().collection("modeling_sets").document()
    item = {"name": body.name.strip(), "phases": [p.model_dump() for p in body.phases], "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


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
    if not group.exists or not study_set.exists:
        raise HTTPException(400, "GROUP 또는 실험 세트가 없습니다.")
    for uid in body.student_ids:
        snap = store.collection("users").document(uid).get()
        if not snap.exists or snap.get("role") != "student" or snap.get("group_id") != body.group_id:
            raise HTTPException(400, "같은 GROUP의 학생 3명을 선택하세요.")
        existing = store.collection("subgroups").where("student_ids", "array_contains", uid).limit(1).stream()
        if any(existing):
            raise HTTPException(400, "이미 소그룹에 배정된 학생이 있습니다.")
    ref = store.collection("subgroups").document()
    item = {"name": body.name.strip(), "group_id": body.group_id, "set_id": body.set_id,
            "student_ids": body.student_ids, "positions": {uid: 0 for uid in body.student_ids},
            "ready": {uid: False for uid in body.student_ids}, "created_at": now()}
    ref.set(item)
    return {"id": ref.id, **item}


def get_subgroup(subgroup_id: str, user):
    snap = db().collection("subgroups").document(subgroup_id).get()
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
    matches = [record(s) for s in db().collection("subgroups").where("student_ids", "array_contains", user["id"]).stream()]
    return matches[0] if matches else None


def chat_id(stage: int, user_id: str):
    return f"{stage}_{'group' if stage < 5 or stage >= 15 else user_id}"


@app.get("/modeling/{subgroup_id}/state")
def modeling_state(subgroup_id: str, user=Depends(principal)):
    subgroup = get_subgroup(subgroup_id, user)
    study_set = db().collection("modeling_sets").document(subgroup["set_id"]).get()
    if not study_set.exists:
        raise HTTPException(404, "실험 세트가 없습니다.")
    stage = subgroup["positions"].get(user["id"]) if user["role"] == "student" else None
    messages = []
    if stage is not None and stage < 20:
        ref = db().collection("subgroups").document(subgroup_id).collection("chats").document(chat_id(stage, user["id"]))
        messages = sorted([record(s) for s in ref.collection("messages").stream()], key=lambda m: m["created_at"])
    return {"subgroup": subgroup, "study_set": record(study_set), "stage": stage,
            "ready": subgroup["ready"].get(user["id"], False) if stage is not None else False,
            "messages": messages}


@app.get("/modeling/{subgroup_id}/logs")
def modeling_logs(subgroup_id: str, user=Depends(principal)):
    if user["role"] == "student":
        raise HTTPException(403, "교사와 관리자만 대화 로그를 볼 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    logs = []
    for chat in db().collection("subgroups").document(subgroup_id).collection("chats").stream():
        messages = sorted([record(s) for s in chat.reference.collection("messages").stream()], key=lambda m: m["created_at"])
        if messages:
            logs.append({"chat_id": chat.id, "messages": messages})
    return {"subgroup": subgroup, "logs": sorted(logs, key=lambda log: (int(log["chat_id"].split("_")[0]), log["chat_id"]))}


def rule_replies(text: str):
    """Temporary deterministic participants; replace with the LangChain/LangGraph flow later."""
    if "왜" in text or "이유" in text:
        return ["그 이유를 수식이나 그림으로 설명해 볼 수 있을까?", "조건을 다시 읽고 근거를 함께 찾아보자."]
    if any(word in text for word in ("식", "계산", "변수")):
        return ["그 식에서 각 값이 무엇을 뜻하는지 정리해 보자.", "다른 경우에도 같은 식이 성립할까?"]
    return ["문제에서 먼저 확인할 정보가 무엇인지 이야기해 보자.", "좋아. 그 생각을 구체적인 예로 시험해 보면 어떨까?"]


@app.post("/modeling/{subgroup_id}/messages")
def send_message(subgroup_id: str, body: MessageIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 채팅할 수 있습니다.")
    get_subgroup(subgroup_id, user)
    uid = user["id"]
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "대화 내용을 입력하세요.")
    store = db()
    subgroup_ref = store.collection("subgroups").document(subgroup_id)
    chat_ref = subgroup_ref.collection("chats").document(chat_id(body.stage, uid))

    @cloud_firestore.transactional
    def write_message(tx):
        subgroup = subgroup_ref.get(transaction=tx).to_dict()
        if subgroup["positions"].get(uid) != body.stage or subgroup["ready"].get(uid):
            raise HTTPException(409, "현재 단계에서 채팅할 수 없습니다.")
        tx.set(chat_ref, {"stage": body.stage, "audience": "group" if body.stage < 5 or body.stage >= 15 else uid}, merge=True)
        tx.set(chat_ref.collection("messages").document(), {"sender_id": uid, "sender_name": user["display_name"],
            "text": text, "created_at": now(), "kind": "student"})
        if 5 <= body.stage < 15:
            for index, reply in enumerate(rule_replies(text), start=1):
                tx.set(chat_ref.collection("messages").document(), {"sender_id": f"participant_{index}",
                    "sender_name": f"참여자 {index}", "text": reply, "created_at": now(), "kind": "participant"})

    write_message(store.transaction())
    return {"ok": True}


@app.post("/modeling/{subgroup_id}/ready")
def ready(subgroup_id: str, body: ReadyIn, user=Depends(principal)):
    if user["role"] != "student":
        raise HTTPException(403, "학생만 단계를 넘길 수 있습니다.")
    subgroup = get_subgroup(subgroup_id, user)
    uid = user["id"]
    ref = db().collection("subgroups").document(subgroup_id)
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
