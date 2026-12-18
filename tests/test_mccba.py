"""MCCBA problem isolation and student progression without a live Firestore project."""

import json
import unittest
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from google.api_core.exceptions import Conflict

from app import main, mccba
from test_peer_chat import Document, MemoryFirestore


class MccbaTests(unittest.TestCase):
    student = {"id": "student-a", "username": "student-a", "role": "student", "group_id": "group-a"}
    other = {"id": "student-b", "username": "student-b", "role": "student", "group_id": "group-b"}
    teacher = {"id": "teacher-a", "role": "teacher", "group_ids": ["group-a"]}
    admin = {"id": "admin-a", "role": "admin"}

    def setUp(self):
        self.store = MemoryFirestore({
            ("groups", "group-a"): {"name": "A", "experiment_ids": ["mccba"]},
            ("groups", "group-b"): {"name": "B", "experiment_ids": []},
            ("users", "student-a"): {"role": "student", "group_id": "group-a", "display_name": "학생 A"},
        })
        db_patch = patch.object(mccba, "db", return_value=self.store)
        db_patch.start(); self.addCleanup(db_patch.stop)

        def create(document, value):
            if document.path in document.store.documents:
                raise Conflict("exists")
            document.store.documents[document.path] = deepcopy(value)

        def update(document, value):
            document.store.documents[document.path].update(deepcopy(value))

        for name, function in (("create", create), ("update", update)):
            monkey = patch.object(Document, name, function, create=True)
            monkey.start(); self.addCleanup(monkey.stop)

    def upload(self, schema):
        file = SimpleNamespace(filename=f"{schema['problem_id']}.json", read=AsyncMock(return_value=json.dumps(schema, ensure_ascii=False).encode()))
        with self.assertRaises(StopIteration) as result:
            mccba.import_problem(file, self.teacher).send(None)
        return result.exception.value

    def check_voice(self, problem_id):
        file = SimpleNamespace(filename="test.webm", read=AsyncMock(return_value=b"voice"))
        with patch.object(mccba, "transcribe_audio", return_value=mccba.VOICE_CHECK_TEXT):
            with self.assertRaises(StopIteration) as result:
                mccba.audio_check(problem_id, file, self.student).send(None)
        return result.exception.value

    def assign_problems(self, *problem_ids):
        return mccba.update_problem_assignment("group-a", mccba.ProblemAssignmentIn(problem_ids=list(problem_ids)), self.teacher)

    def test_multiple_problems_use_separate_catalog_and_sessions(self):
        first = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        second = deepcopy(first)
        second.update(problem_id="second_problem", title="두 번째 문제", stem="두 번째 지문")
        self.upload(first); self.upload(second)
        self.assertEqual(mccba.my_problems(self.student), [])
        self.assign_problems(first["problem_id"], "second_problem")
        self.assertEqual({item["id"] for item in mccba.my_problems(self.student)}, {first["problem_id"], "second_problem"})
        with self.assertRaises(HTTPException) as duplicate:
            self.upload(first)
        self.assertEqual(duplicate.exception.status_code, 409)

        with self.assertRaises(HTTPException) as unchecked:
            mccba.start_recording(first["problem_id"], self.student)
        self.assertEqual(unchecked.exception.status_code, 409)
        check = self.check_voice(first["problem_id"])
        self.check_voice("second_problem")
        self.assertEqual(check["state"], "audio_check")
        self.assertNotIn("deadline_at", check)
        self.assertNotIn("problem", check)
        self.assertTrue(check["audio_check"]["normalized_match"])
        a = mccba.start_recording(first["problem_id"], self.student)
        b = mccba.start_recording("second_problem", self.student)
        self.assertEqual((datetime.fromisoformat(a["deadline_at"]) - datetime.fromisoformat(a["started_at"])).total_seconds(), 900)
        self.assertEqual(a["problem"]["stem"], first["stem"])
        self.assertEqual(b["problem"]["stem"], "두 번째 지문")
        self.assertNotIn("hints", json.dumps(a, ensure_ascii=False))
        self.assertEqual(a["deadline_at"], mccba.start_recording(first["problem_id"], self.student)["deadline_at"])
        self.assertTrue(all(key.startswith("mccba_") for key, _ in self.store.documents if key.startswith("mccba_")))

        hint = mccba.reveal_hint(first["problem_id"], 2, self.student)
        self.assertEqual(hint["text"], first["hints"][1])
        self.assertGreaterEqual(hint["seconds_from_start"], 0)
        self.assertEqual(mccba.core_session(self.store.documents[(mccba.SESSIONS, a["id"])]).hint_events[0].number, 2)
        mccba.reveal_hint(first["problem_id"], 2, self.student)
        self.assertEqual(len(list(self.store.collection(mccba.HINT_EVENTS).stream())), 2)
        self.store.documents[(mccba.SESSIONS, a["id"])]["deadline_at"] = (datetime.fromisoformat(a["started_at"]) - timedelta(seconds=1)).isoformat()
        with self.assertRaises(HTTPException) as timed_out:
            mccba.reveal_hint(first["problem_id"], 3, self.student)
        self.assertEqual(timed_out.exception.status_code, 409)
        self.assertEqual(len(list(self.store.collection(mccba.HINT_EVENTS).stream())), 2)
        with self.assertRaises(HTTPException) as denied:
            mccba.require_student(self.other)
        self.assertEqual(denied.exception.status_code, 403)

    def test_invalid_schema_does_not_create_problem(self):
        schema = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        schema["hints"] = ["하나만"]
        file = SimpleNamespace(filename="bad.json", read=AsyncMock(return_value=json.dumps(schema).encode()))
        with self.assertRaises(HTTPException) as invalid:
            mccba.import_problem(file, self.teacher).send(None)
        self.assertEqual(invalid.exception.status_code, 400)
        self.assertEqual(list(self.store.collection(mccba.PROBLEMS).stream()), [])
        with self.assertRaises(HTTPException) as denied:
            mccba.group_results("group-b", self.teacher)
        self.assertEqual(denied.exception.status_code, 403)

    def test_problem_image_and_recorded_audio_are_authenticated(self):
        schema = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        self.upload(schema)
        problem_id = schema["problem_id"]
        self.assign_problems(problem_id)
        with self.assertRaises(HTTPException) as early:
            mccba.problem_image(problem_id, self.student)
        self.assertEqual(early.exception.status_code, 404)

        blob = MagicMock()
        blob.exists.return_value = True
        blob.content_type = "audio/webm"
        blob.download_as_bytes.return_value = b"saved media"
        storage = MagicMock()
        storage.bucket.return_value.blob.return_value = blob
        image = SimpleNamespace(content_type="image/png", read=AsyncMock(return_value=b"png bytes"))
        with patch("google.cloud.storage.Client", return_value=storage), patch.dict("os.environ", {"IMAGE_BUCKET": "test-bucket"}):
            with self.assertRaises(StopIteration):
                mccba.upload_problem_image(problem_id, image, self.teacher).send(None)
            self.assertEqual(mccba.problem_image(problem_id, self.teacher).body, b"saved media")
            self.check_voice(problem_id)
            self.assertEqual(mccba.problem_image(problem_id, self.student).body, b"saved media")
            session = mccba.start_recording(problem_id, self.student)
            self.store.documents[(mccba.SESSIONS, session["id"])]["audio_path"] = "gs://test-bucket/mccba-v2/audio.webm"
            self.assertEqual(mccba.recorded_audio(session["id"], self.student).body, b"saved media")
            self.assertEqual(mccba.recorded_audio(session["id"], self.teacher).body, b"saved media")
            with self.assertRaises(HTTPException) as denied:
                mccba.recorded_audio(session["id"], self.other)
            self.assertEqual(denied.exception.status_code, 403)
            self.assertTrue(mccba.get_student_session(problem_id, self.student)["audio_available"])

    def test_admin_can_assign_existing_group_without_changing_other_experiments(self):
        self.store.documents[("groups", "group-b")]["experiment_ids"] = ["modeling", "affective"]
        self.assertFalse(next(item for item in mccba.assignment_groups(self.admin) if item["id"] == "group-b")["enabled"])
        with self.assertRaises(HTTPException):
            mccba.require_admin(self.teacher)
        mccba.update_group_assignment("group-b", mccba.GroupAssignmentIn(enabled=True), self.admin)
        self.assertEqual(self.store.documents[("groups", "group-b")]["experiment_ids"], ["modeling", "affective", "mccba"])
        mccba.update_group_assignment("group-b", mccba.GroupAssignmentIn(enabled=False), self.admin)
        self.assertEqual(self.store.documents[("groups", "group-b")]["experiment_ids"], ["modeling", "affective"])

    def test_interview_and_rating_follow_recorded_problem(self):
        schema = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        self.upload(schema)
        problem_id = schema["problem_id"]
        self.assign_problems(problem_id)
        self.check_voice(problem_id)
        mccba.start_recording(problem_id, self.student)
        hint = mccba.reveal_hint(problem_id, 1, self.student)
        mccba.add_transcript(problem_id, [mccba.SegmentIn(id="seg-1", text="먼저 조합으로 풀어 보겠습니다. 조건을 확인해 보겠습니다.")], self.student)
        mccba.complete_recording(problem_id, self.student)
        prepared = mccba.prepare_interview(problem_id, self.student)
        self.assertEqual(len(prepared["questions"]), 7)
        self.assertEqual(prepared["state"], "questions_ready")
        self.assertEqual(prepared["student_schema"]["hint_events"][0]["number"], 1)
        self.assertEqual(prepared["student_schema"]["hint_events"][0]["seconds_from_start"], hint["seconds_from_start"])
        session = mccba.start_interview(problem_id, self.student)
        for _ in range(7):
            question = session["questions"][session["current_question_index"]]
            session = mccba.submit_interview_answer(problem_id, mccba.AnswerIn(
                question_id=question["id"], text="먼저 계획을 세우고 조건에 맞는지 확인한 뒤 계산 결과를 다시 검토했습니다."), self.student)
        self.assertEqual(session["state"], "interview_done")
        rated = mccba.rate_interview(problem_id, self.student)
        self.assertEqual(rated["state"], "results_ready")
        self.assertEqual(len(rated["factor_ratings"]), 7)
        result = mccba.group_results("group-a", self.teacher)
        self.assertEqual(len(result["sessions"]), 1)
        self.assertNotIn("audio_path", result["sessions"][0])
        self.assertFalse(result["sessions"][0]["audio_available"])

    def test_groups_see_only_their_assigned_problems_and_assignments_are_independent(self):
        first = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        second = {**deepcopy(first), "problem_id": "second_problem", "title": "두 번째 문제"}
        self.upload(first); self.upload(second)
        self.store.documents[("groups", "group-b")]["experiment_ids"] = ["mccba", "modeling"]
        self.assertEqual(mccba.my_problems(self.student), [])
        self.assign_problems(first["problem_id"])
        mccba.update_problem_assignment("group-b", mccba.ProblemAssignmentIn(problem_ids=["second_problem"]), self.admin)
        self.assertEqual([item["id"] for item in mccba.my_problems(self.student)], [first["problem_id"]])
        self.assertEqual([item["id"] for item in mccba.my_problems(self.other)], ["second_problem"])
        self.assign_problems()
        self.assertEqual(mccba.my_problems(self.student), [])
        self.assertEqual([item["id"] for item in mccba.my_problems(self.other)], ["second_problem"])
        self.assertEqual(self.store.documents[("groups", "group-b")]["experiment_ids"], ["mccba", "modeling"])
        self.assertEqual([item["id"] for item in mccba.assignment_groups(self.teacher)], ["group-a"])
        self.assertEqual(len(mccba.assignment_groups(self.admin)), 2)

    def test_assignment_validation_rejects_missing_duplicate_and_invalid_problems_without_writes(self):
        schema = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        self.upload(schema)
        self.assign_problems(schema["problem_id"])
        original = deepcopy(self.store.documents)
        for ids in (["missing"], [schema["problem_id"], schema["problem_id"]], [""], ["bad/id"]):
            with self.subTest(ids=ids), self.assertRaises(HTTPException) as invalid:
                mccba.update_problem_assignment("group-a", mccba.ProblemAssignmentIn(problem_ids=ids), self.teacher)
            self.assertEqual(invalid.exception.status_code, 400)
            self.assertEqual(self.store.documents, original)
        with self.assertRaises(HTTPException) as missing_group:
            mccba.update_problem_assignment("missing", mccba.ProblemAssignmentIn(problem_ids=[]), self.admin)
        self.assertEqual(missing_group.exception.status_code, 404)

    def test_assignment_api_enforces_teacher_scope_and_admin_only_participation(self):
        main.app.dependency_overrides[mccba.principal] = lambda: self.teacher
        self.addCleanup(main.app.dependency_overrides.pop, mccba.principal, None)
        client = TestClient(main.app)
        self.assertEqual([item["id"] for item in client.get("/mccba/groups").json()], ["group-a"])
        self.assertEqual(client.put("/mccba/groups/group-b/problems", json={"problem_ids": []}).status_code, 403)
        self.assertEqual(client.put("/mccba/groups/group-a/assignment", json={"enabled": False}).status_code, 403)
        self.assertEqual(client.put("/mccba/groups/group-a/problems", json={"problem_ids": []}).status_code, 200)
        main.app.dependency_overrides[mccba.principal] = lambda: self.student
        self.assertEqual(client.get("/mccba/groups").status_code, 403)
        self.assertEqual(client.put("/mccba/groups/group-a/problems", json={"problem_ids": []}).status_code, 403)

    def test_revocation_blocks_all_student_problem_routes_and_reassignment_keeps_history(self):
        schema = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        self.upload(schema)
        problem_id = schema["problem_id"]
        base = f"/mccba/problems/{problem_id}"
        main.app.dependency_overrides[mccba.principal] = lambda: self.student
        self.addCleanup(main.app.dependency_overrides.pop, mccba.principal, None)
        client = TestClient(main.app)
        self.assertEqual(client.post(base + "/audio-check", files={"file": ("test.webm", b"voice", "audio/webm")}).status_code, 403)
        self.assertEqual(client.post(base + "/recording/start").status_code, 403)
        self.assertEqual(list(self.store.collection(mccba.SESSIONS).stream()), [])
        self.assign_problems(problem_id)
        self.check_voice(problem_id)
        session = mccba.start_recording(problem_id, self.student)
        mccba.reveal_hint(problem_id, 1, self.student)
        session_key = (mccba.SESSIONS, session["id"])
        self.store.documents[session_key]["audio_path"] = "gs://test-bucket/original.webm"
        saved = deepcopy(self.store.documents[session_key])
        saved_hints = [snap.to_dict() for snap in self.store.collection(mccba.HINT_EVENTS).stream()]
        self.assign_problems()
        requests = [
            ("GET", base + "/session", {}), ("GET", base + "/image", {}),
            ("POST", base + "/audio-check", {"files": {"file": ("test.webm", b"voice", "audio/webm")}}),
            ("POST", base + "/recording/start", {}), ("POST", base + "/hints/1", {}),
            ("POST", base + "/transcript", {"json": [{"id": "seg", "text": "풀이"}]}),
            ("POST", base + "/audio", {"files": {"file": ("test.webm", b"voice", "audio/webm")}}),
            ("POST", base + "/transcription/recover", {}), ("POST", base + "/recording/complete", {}),
            ("POST", base + "/transcription-token", {}), ("POST", base + "/interview/prepare", {}),
            ("POST", base + "/interview/start", {}),
            ("POST", base + "/interview/answers", {"json": {"question_id": "q", "text": "답변"}}),
            ("POST", base + "/interview/rate", {}), ("GET", f"/mccba/sessions/{session['id']}/audio", {}),
        ]
        with patch.object(mccba, "transcribe_audio") as transcribe:
            for method, url, kwargs in requests:
                with self.subTest(url=url):
                    self.assertEqual(client.request(method, url, **kwargs).status_code, 403)
            transcribe.assert_not_called()
        self.assertEqual(client.get("/mccba/my").json(), [])
        self.assertEqual(self.store.documents[session_key], saved)
        self.assertEqual([snap.to_dict() for snap in self.store.collection(mccba.HINT_EVENTS).stream()], saved_hints)
        self.assertEqual(len(mccba.group_results("group-a", self.teacher)["sessions"]), 1)
        self.assign_problems(problem_id)
        resumed = client.get(base + "/session").json()
        self.assertEqual(resumed["id"], session["id"])
        self.assertEqual(resumed["deadline_at"], session["deadline_at"])
        self.assertEqual(client.get("/mccba/my").json()[0]["status"], "recording")


if __name__ == "__main__":
    unittest.main()
