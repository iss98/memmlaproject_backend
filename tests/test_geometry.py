import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from openpyxl import Workbook
from pydantic import ValidationError

from app import geometry, main
from app.geometry_ai import chunk_strokes
from test_peer_chat import MemoryFirestore, Transaction


class GeometryTests(unittest.TestCase):
    student = {"id": "student-a", "role": "student", "group_id": "group-a"}
    teacher = {"id": "teacher", "role": "teacher", "group_ids": ["group-a"]}

    def setUp(self):
        self.store = MemoryFirestore({
            ("groups", "group-a"): {"name": "A"},
            ("groups", "group-b"): {"name": "B"},
            ("users", "student-a"): {"role": "student", "group_id": "group-a", "display_name": "가"},
            ("geometry_problems", "p1"): {"stem": "삼각형의 넓이를 구하라", "solution": "밑변 곱하기 높이 나누기 2",
                                           "answer": "12", "scaffolding": "높이를 찾아보세요.", "image_url": "",
                                           "created_at": "2026-01-01", "created_by": "teacher"},
            ("geometry_sets", "s1"): {"name": "형성 1", "kind": "formative", "problem_ids": ["p1"], "group_ids": ["group-a"]},
        })
        self.store.batch = lambda: Transaction(self.store)
        patcher = patch.object(geometry, "db", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_student_sees_question_and_own_answer_without_solution(self):
        result = geometry.student_set("s1", self.student)
        self.assertEqual(result["problems"][0]["stem"], "삼각형의 넓이를 구하라")
        self.assertNotIn("solution", result["problems"][0])
        self.assertNotIn("scaffolding", result["problems"][0])
        geometry.save_answer("s1", "p1", geometry.AnswerIn(answer="12"), self.student)
        self.assertEqual(geometry.student_set("s1", self.student)["problems"][0]["answer"], "12")
        with self.assertRaises(HTTPException) as denied:
            geometry.student_set("s1", {"id": "student-b", "role": "student", "group_id": "group-b"})
        self.assertEqual(denied.exception.status_code, 403)

    def test_assigned_set_appears_on_student_home_without_group_toggle(self):
        self.store.documents[("groups", "group-a")]["experiment_ids"] = []
        with patch.object(main, "db", return_value=self.store):
            self.assertIn("geometry", main.home(self.student)["experiment_ids"])

    def test_strokes_erases_and_help_are_time_stamped_and_visible_to_teacher(self):
        stroke_id = "11111111-1111-4111-8111-111111111111"
        erase_id = "22222222-2222-4222-8222-222222222222"
        point = geometry.PointIn(x=.25, y=.4, t=123)
        stroke = geometry.EventIn(id=stroke_id, type="stroke", points=[point],
                                  started_at="2026-12-08T01:00:00Z", ended_at="2026-12-08T01:00:01Z")
        geometry.add_event("s1", "p1", stroke, self.student)
        geometry.add_event("s1", "p1", stroke, self.student)
        geometry.add_event("s1", "p1", geometry.EventIn(id=erase_id, type="erase", stroke_id=stroke_id,
                           started_at="2026-12-08T01:00:02Z", ended_at="2026-12-08T01:00:02Z"), self.student)
        result = geometry.get_help("s1", "p1", "fixed", self.student)
        self.assertEqual(result["message"], "높이를 찾아보세요.")
        detail = geometry.attempt_detail("group-a", "s1_student-a_p1", self.teacher)
        self.assertEqual([event["type"] for event in detail["events"]], ["stroke", "erase"])
        self.assertEqual(len(detail["helps"]), 1)
        self.assertEqual(detail["problem"]["stem"], "삼각형의 넓이를 구하라")

    def test_ink_style_is_saved_for_replay_and_highlighter_is_not_transcribed(self):
        point = geometry.PointIn(x=.25, y=.4, t=123)
        pen = geometry.EventIn(id="11111111-1111-4111-8111-111111111111", type="stroke", points=[point],
                               brush="pen", color="#123456", stroke_width=5,
                               started_at="2026-12-08T01:00:00Z", ended_at="2026-12-08T01:00:01Z")
        highlighter = geometry.EventIn(id="22222222-2222-4222-8222-222222222222", type="stroke", points=[point],
                                       brush="highlighter", color="#ffcc00", stroke_width=22,
                                       started_at="2026-12-08T01:00:02Z", ended_at="2026-12-08T01:00:03Z")
        geometry.add_event("s1", "p1", pen, self.student)
        geometry.add_event("s1", "p1", highlighter, self.student)
        detail = geometry.attempt_detail("group-a", "s1_student-a_p1", self.teacher)
        self.assertEqual(detail["events"][1]["color"], "#ffcc00")
        self.assertEqual(detail["events"][1]["stroke_width"], 22)
        self.assertEqual([chunk["id"] for chunk in chunk_strokes(detail["events"])], [pen.id])
        with self.assertRaises(ValidationError):
            geometry.EventIn(id=pen.id, type="stroke", points=[point], color="red",
                             started_at=pen.started_at, ended_at=pen.ended_at)

    def test_summative_disallows_help_and_teacher_cannot_assign_other_group(self):
        self.store.documents[("geometry_sets", "s1")]["kind"] = "summative"
        with self.assertRaises(HTTPException) as denied:
            geometry.get_help("s1", "p1", "fixed", self.student)
        self.assertEqual(denied.exception.status_code, 403)
        with self.assertRaises(HTTPException) as denied:
            geometry.create_set(geometry.SetIn(name="B", kind="formative", problem_ids=["p1"], group_ids=["group-b"]), self.teacher)
        self.assertEqual(denied.exception.status_code, 403)

    def test_excel_import_is_validated_before_any_write(self):
        workbook = Workbook()
        sheet = workbook.active
        headers = ["stem", "solution", "answer", "scaffolding", "cognitive_attribute", "misconception", "difficulty", "image_url"]
        sheet.append(headers)
        sheet.append(["삼각형", "계산", "12", "힌트", "넓이", "높이 오류", "medium", ""])
        sheet.append(["", "계산", "13", "힌트", "넓이", "높이 오류", "medium", ""])
        stream = io.BytesIO(); workbook.save(stream)
        upload = SimpleNamespace(filename="problems.xlsx", read=AsyncMock(return_value=stream.getvalue()))
        with self.assertRaises(HTTPException) as invalid:
            geometry.import_problems(upload, self.teacher).send(None)
        self.assertEqual(invalid.exception.status_code, 400)
        self.assertEqual(len(list(self.store.collection("geometry_problems").stream())), 1)

        attribute = geometry.create_catalog_item("attributes", geometry.CatalogIn(name="넓이"), self.teacher)
        misconception = geometry.create_catalog_item("misconceptions", geometry.CatalogIn(name="높이 오류"), self.teacher)
        workbook = Workbook(); sheet = workbook.active; sheet.append(headers)
        sheet.append(["삼각형", "계산", "12", "힌트", "넓이", "높이 오류", "medium", ""])
        stream = io.BytesIO(); workbook.save(stream)
        upload = SimpleNamespace(filename="problems.xlsx", read=AsyncMock(return_value=stream.getvalue()))
        with self.assertRaises(StopIteration) as completed:
            geometry.import_problems(upload, self.teacher).send(None)
        self.assertEqual(completed.exception.value["created"], 1)
        self.assertEqual(len(list(self.store.collection("geometry_problems").stream())), 2)
        imported = next(item for item in self.store.collection("geometry_problems").stream() if item.id != "p1").to_dict()
        self.assertEqual(imported["cognitive_attribute_ids"], [attribute["id"]])
        self.assertEqual(imported["misconception_ids"], [misconception["id"]])

    def test_catalog_and_existing_problem_can_be_updated(self):
        attribute = geometry.create_catalog_item("attributes", geometry.CatalogIn(name="도형의 넓이", description="넓이 구하기"), self.teacher)
        misconception = geometry.create_catalog_item("misconceptions", geometry.CatalogIn(name="높이 혼동"), self.teacher)
        with self.assertRaises(HTTPException) as duplicate:
            geometry.create_catalog_item("attributes", geometry.CatalogIn(name="도형의 넓이"), self.teacher)
        self.assertEqual(duplicate.exception.status_code, 409)
        geometry.update_catalog_item("attributes", attribute["id"], geometry.CatalogIn(name="삼각형 넓이"), self.teacher)
        body = geometry.ProblemIn(stem="수정된 문제", solution="수정된 풀이", answer="24", scaffolding="높이를 구해보세요",
                                  cognitive_attribute_ids=[attribute["id"]], misconception_ids=[misconception["id"]],
                                  difficulty="difficult", image_url="")
        updated = geometry.update_problem("p1", body, self.teacher)
        self.assertEqual(updated["difficulty"], "difficult")
        self.assertEqual(updated["cognitive_attribute_ids"], [attribute["id"]])
        self.assertEqual(updated["created_at"], "2026-01-01")
        context = geometry.problem_ai_context(updated, self.store)
        self.assertEqual(context["cognitive_attributes"], "삼각형 넓이")
        self.assertEqual(context["misconception"], "높이 혼동")
        with self.assertRaises(ValidationError):
            geometry.ProblemIn(stem="문제", solution="풀이", answer="1", difficulty="hard")
        with self.assertRaises(HTTPException) as missing:
            geometry.update_problem("missing", body, self.teacher)
        self.assertEqual(missing.exception.status_code, 404)

    def test_started_attempt_keeps_problem_layout_after_edit(self):
        saved = geometry.save_answer("s1", "p1", geometry.AnswerIn(answer=""), self.student)
        self.assertNotIn("problem_snapshot", saved)
        body = geometry.ProblemIn(stem="새로운 문제 글", solution="새 풀이", answer="13",
                                  scaffolding="새 도움", difficulty="easy")
        geometry.update_problem("p1", body, self.teacher)
        self.assertEqual(geometry.student_set("s1", self.student)["problems"][0]["stem"], "삼각형의 넓이를 구하라")
        self.assertEqual(geometry.get_help("s1", "p1", "fixed", self.student)["message"], "높이를 찾아보세요.")
        detail = geometry.attempt_detail("group-a", "s1_student-a_p1", self.teacher)
        self.assertEqual(detail["problem"]["stem"], "삼각형의 넓이를 구하라")


if __name__ == "__main__":
    unittest.main()
