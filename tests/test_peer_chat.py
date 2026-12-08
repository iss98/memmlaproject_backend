from copy import deepcopy
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import main
from app import modeling_peer
from app.modeling_peer import PeerGenerationError, PeerReply, PeerUnavailable
from app.peer_catalog import public_catalog


class Snapshot:
    def __init__(self, reference, data):
        self.id = reference.id
        self.reference = reference
        self.exists = data is not None
        self.data = deepcopy(data)

    def to_dict(self):
        return deepcopy(self.data)

    def get(self, field):
        return self.data[field]


class Document:
    def __init__(self, store, path):
        self.store = store
        self.path = path
        self.id = path[-1]

    def collection(self, name):
        return Collection(self.store, (*self.path, name))

    def get(self, **kwargs):
        return Snapshot(self, self.store.documents.get(self.path))

    def set(self, data, merge=False):
        if merge:
            self.store.documents.setdefault(self.path, {}).update(deepcopy(data))
        else:
            self.store.documents[self.path] = deepcopy(data)


class Collection:
    def __init__(self, store, path, order=None, descending=False, maximum=None, filters=None):
        self.store = store
        self.path = path
        self.order = order
        self.descending = descending
        self.maximum = maximum
        self.filters = filters or []

    def document(self, document_id=None):
        if document_id is None:
            self.store.next_id += 1
            document_id = f"new-{self.store.next_id}"
        return Document(self.store, (*self.path, document_id))

    def order_by(self, field, direction="ASCENDING"):
        return Collection(self.store, self.path, field, direction == "DESCENDING", self.maximum, self.filters)

    def limit(self, count):
        return Collection(self.store, self.path, self.order, self.descending, count, self.filters)

    def where(self, field, operation, value):
        return Collection(self.store, self.path, self.order, self.descending, self.maximum,
                          [*self.filters, (field, operation, value)])

    def stream(self, **kwargs):
        matching = [Snapshot(Document(self.store, path), data) for path, data in self.store.documents.items()
                    if path[:-1] == self.path]
        for field, operation, value in self.filters:
            if operation == "array_contains":
                matching = [item for item in matching if value in (item.data.get(field) or [])]
            elif operation == "==":
                matching = [item for item in matching if item.data.get(field) == value]
        if self.order:
            matching.sort(key=lambda snapshot: snapshot.get(self.order), reverse=self.descending)
        return iter(matching[:self.maximum])


class Transaction:
    def __init__(self, store):
        self.store = store
        self.pending = []

    def set(self, reference, data, merge=False):
        self.pending.append((reference.path, data, merge))

    def update(self, reference, data):
        self.set(reference, data, merge=True)

    def get(self, query):
        return query.stream(transaction=self)

    def commit(self):
        for path, data, merge in self.pending:
            if merge:
                self.store.documents.setdefault(path, {}).update(deepcopy(data))
            else:
                self.store.documents[path] = deepcopy(data)


class MemoryFirestore:
    def __init__(self, documents):
        self.documents = documents
        self.next_id = 0

    def collection(self, name):
        return Collection(self, (name,))

    def transaction(self):
        return Transaction(self)


def transactional(callback):
    def run(transaction):
        result = callback(transaction)
        transaction.commit()
        return result

    return run


class PeerChatTests(unittest.TestCase):
    subgroup_path = ("modeling_subgroups", "team")
    user = {"id": "student", "role": "student", "display_name": "참가자 이름"}

    def setUp(self):
        self.chat_path = (*self.subgroup_path, "chats", "6_student")
        self.problem = {"name": "이동 거리", "phases": [{"stem": f"지문 {i}"} for i in range(5)]}
        self.store = MemoryFirestore({
            self.subgroup_path: {"set_id": "set", "student_ids": ["student", "other"],
                                 "positions": {"student": 6, "other": 6}, "ready": {}},
            self.chat_path: {"last_turn_id": "previous-turn"},
            ("modeling_sets", "set"): {"problem_ids": ["p1", "p2", "p3", "p4"]},
            ("modeling_problems", "p2"): self.problem,
        })
        for stage, audience, identifier, message in (
            (4, "group", "outside-task", "공동 대화"),
            (5, "student", "older-phase", "이 학생의 앞 단계"),
            (6, "other", "other-student", "다른 학생의 개인 대화"),
            (6, "student", "same-phase", "이 학생의 현재 단계"),
            (10, "student", "next-task", "다른 문제의 개인 대화"),
        ):
            path = (*self.subgroup_path, "chats", f"{stage}_{audience}", "messages", identifier)
            self.store.documents[path] = {"sender_id": audience, "sender_name": "개인정보",
                                          "kind": "student", "text": message, "created_at": f"{stage:02}"}

        patchers = [patch.object(main, "db", return_value=self.store),
                    patch.object(main.cloud_firestore, "transactional", transactional),
                    patch.object(main, "generate_peer_reply")]
        for patcher in patchers:
            self.addCleanup(patcher.stop)
        for patcher in patchers[:-1]:
            patcher.start()
        self.generate = patchers[-1].start()

    def send(self, stage=6):
        return main.send_message("team", main.MessageIn(stage=stage, text="거리식을 정해 볼까?"), self.user)

    def written_messages(self, chat):
        prefix = (*self.subgroup_path, "chats", chat, "messages")
        return [item for path, item in self.store.documents.items()
                if path[:-1] == prefix and path[-1].startswith("new-")]

    def test_private_chat_uses_only_same_student_and_problem_and_writes_one_peer(self):
        self.generate.return_value = PeerReply(role="mathematical", text="시간이 같으니까 거리끼리 비교하면 돼.")

        self.assertEqual(self.send(), {"ok": True})

        call = self.generate.call_args.kwargs
        self.assertEqual(call["problem"]["name"], "이동 거리")
        self.assertEqual(call["phase_index"], 1)
        self.assertEqual([(entry["phase"], entry["speaker"], entry["text"]) for entry in call["conversation"]], [
            (0, "student", "이 학생의 앞 단계"), (1, "student", "이 학생의 현재 단계"),
            (1, "student", "거리식을 정해 볼까?"),
        ])
        self.assertTrue(all(set(entry) == {"phase", "speaker", "text"} for entry in call["conversation"]))
        messages = self.written_messages("6_student")
        self.assertEqual([message["text"] for message in messages],
                         ["거리식을 정해 볼까?", "시간이 같으니까 거리끼리 비교하면 돼."])
        self.assertEqual(messages[0]["sender_id"], "student")
        self.assertEqual(messages[1]["sender_id"], "peer_mathematical")
        self.assertEqual(messages[1]["sender_name"], "수학 관점 AI 동료")
        self.assertEqual(messages[1]["peer_role"], "mathematical")

    def test_shared_chat_writes_only_student_message(self):
        for stage in (0, 15):
            with self.subTest(stage=stage):
                self.store.documents[self.subgroup_path]["positions"]["student"] = stage
                self.assertEqual(self.send(stage=stage), {"ok": True})
                self.assertEqual([message["sender_id"] for message in self.written_messages(f"{stage}_group")],
                                 ["student"])
        self.generate.assert_not_called()

    def test_provider_errors_leave_message_history_intact(self):
        for error_type, status in ((PeerUnavailable, 503), (PeerGenerationError, 502)):
            with self.subTest(error_type=error_type):
                original = deepcopy(self.store.documents)
                self.generate.side_effect = error_type("provider details")
                with self.assertRaises(HTTPException) as raised:
                    self.send()
                self.assertEqual(raised.exception.status_code, status)
                self.assertEqual(self.written_messages("6_student"), [])
                self.assertEqual(self.store.documents[self.chat_path]["last_turn_id"], original[self.chat_path]["last_turn_id"])

    def test_stage_changed_during_generation_writes_no_messages(self):
        def advance_stage(**kwargs):
            self.store.documents[self.subgroup_path]["positions"]["student"] = 7
            return PeerReply(role="realistic", text="실제로 갈 수 있는 길인지도 보자.")

        self.generate.side_effect = advance_stage
        with self.assertRaises(HTTPException) as raised:
            self.send()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.written_messages("6_student"), [])

    def test_new_turn_during_generation_writes_no_outdated_reply(self):
        def concurrent_turn(**kwargs):
            self.store.documents[self.chat_path]["last_turn_id"] = "newer-turn"
            return PeerReply(role="realistic", text="실제로 갈 수 있는 길인지도 보자.")

        self.generate.side_effect = concurrent_turn
        with self.assertRaises(HTTPException) as raised:
            self.send()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.store.documents[self.chat_path]["last_turn_id"], "newer-turn")
        self.assertEqual(self.written_messages("6_student"), [])


class PeerGraphTests(unittest.TestCase):
    def test_model_sees_released_phases_and_only_the_selected_peers_notes(self):
        class Model:
            def __init__(self):
                self.calls = []

            def with_structured_output(self, schema, **kwargs):
                def invoke(messages):
                    self.calls.append((schema, messages))
                    if schema is modeling_peer.Selection:
                        return schema(role="mathematical")
                    return schema(content="거리부터 변수로 놓으면 비교하기 쉽겠어.")

                return SimpleNamespace(invoke=invoke)

        model = Model()
        problem = next(task for task in public_catalog() if task["id"] == "ST")
        problem["phases"][0]["image_url"] = "INTERNAL_IMAGE_ID"
        problem["phases"][2]["stem"] = "UNRELEASED_QUESTION"
        conversation = [{"phase": 1, "speaker": "student", "text": "거리부터 변수로 놓을까?"}]

        with (patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
              patch.object(modeling_peer, "configured_graph", return_value=modeling_peer.build_peer_graph(model))):
            result = modeling_peer.generate_peer_reply(problem=problem, phase_index=1, conversation=conversation)

        self.assertEqual(result, PeerReply("mathematical", "거리부터 변수로 놓으면 비교하기 쉽겠어."))
        self.assertEqual([schema for schema, _ in model.calls], [modeling_peer.Selection, modeling_peer.Utterance])
        select, reply = [messages for _, messages in model.calls]
        for messages in (select, reply):
            self.assertNotIn("UNRELEASED_QUESTION", repr(messages))
            self.assertNotIn("INTERNAL_IMAGE_ID", repr(messages))
            payload = json.loads(messages[1][1])
            self.assertEqual([phase["phase"] for phase in payload["problem"]["phases"]], [0, 1])
            self.assertEqual(payload["conversation"], conversation)
        self.assertNotIn("role_references", json.loads(select[1][1]))
        self.assertIn("수학 관점 AI 동료", reply[0][1])
        self.assertIn("변수 후보: X=밧줄 위치", reply[1][1])
        self.assertNotIn("가능한 해석(선택): 잠수 위험과 소요 시간 고려", reply[1][1])


if __name__ == "__main__":
    unittest.main()
