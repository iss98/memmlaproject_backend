import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from openpyxl import Workbook
from pydantic import ValidationError

from app import geometry, main
from app.geometry_ai import chunk_strokes, render_chunk
from test_peer_chat import Document, MemoryFirestore, Transaction, transactional


def step_scaffolds():
    return {"steps": [{"step_id": "S1", "student_action": "밑변과 높이를 확인한다", "justification": "넓이 공식"}],
            "hints": [{"hint_id": "H1", "step_id": "S1", "question": "높이는 어디인가요?", "image": "a" * 32 + ".png"}]}


class GeometryTests(unittest.TestCase):
    student = {"id": "student-a", "role": "student", "group_id": "group-a"}
    teacher = {"id": "teacher", "role": "teacher", "group_ids": ["group-a"]}

    def test_large_group_reads_existing_attempts_and_preserves_legacy_help_history(self):
        study_set = self.store.documents[("geometry_sets", "s1")]
        study_set["problem_ids"] = [f"p{i}" for i in range(1, 21)]
        for number in range(175):
            self.store.documents[("users", f"s{number}")] = {
                "role": "student", "group_id": "group-a", "display_name": f"학생 {number}"}
        base = {"set_id": "s1", "student_id": "s5", "problem_id": "p1", "group_id": "group-a"}
        old_id = "s1_s5_p1"
        self.store.documents[("geometry_attempts", old_id)] = {**base, "answer": "12", "problem_snapshot": {"solution": "교사용 풀이"}}
        for identifier, kind in (("old-one", "hint"), ("old-two", "box")):
            self.store.documents[("geometry_attempts", old_id, "helps", identifier)] = {"kind": kind}
        layout = {"version": 3, "width": 1000, "height": 1600, "solution_top": 600}
        self.store.documents[("geometry_attempts", "s1_s5_p2")] = {**base, "problem_id": "p2", "worksheet_layout": layout}
        # Other groups, removed students, unassigned sets and removed problems do not appear.
        for identifier, changes in (("other-group", {"group_id": "group-b"}),
                                    ("removed-student", {"student_id": "gone"}),
                                    ("other-set", {"set_id": "unassigned"}),
                                    ("removed-problem", {"problem_id": "removed"})):
            self.store.documents[("geometry_attempts", identifier)] = {**base, **changes}
        reads = []
        original_get = Document.get
        def tracked_get(ref, **kwargs):
            reads.append(ref.path)
            return original_get(ref, **kwargs)
        with patch.object(Document, "get", tracked_get):
            result = geometry.group_results("group-a", self.teacher)
        self.assertEqual(len(result["allocations"]), 176 * 20)
        self.assertEqual([item["id"] for item in result["attempts"]], [old_id, "s1_s5_p2"])
        self.assertEqual(result["attempts"][0]["help_count"], 2)
        self.assertEqual(result["attempts"][0]["help_kind"], "hint")
        self.assertEqual(result["attempts"][1]["worksheet_layout"], layout)
        self.assertNotIn("problem_snapshot", result["attempts"][0])
        self.assertFalse(any(path[0] == "geometry_attempts" for path in reads))
        with self.assertRaises(HTTPException) as denied:
            geometry.group_results("group-b", self.teacher)
        self.assertEqual(denied.exception.status_code, 403)

    def test_problem_notes_are_saved_and_replayed_but_only_solution_reaches_help(self):
        from app.geometry_ai import Assessment, ChunkTranscript
        layout = {"version": 3, "width": 1000, "height": 1600, "solution_top": 600}
        def make_event(identifier, area, y):
            return geometry.EventIn(id=identifier, type="stroke", area=area,
                points=[geometry.PointIn(x=.25, y=y, t=1)], worksheet_layout=layout,
                started_at="2026-12-18T01:00:00Z", ended_at="2026-12-18T01:00:01Z")
        note = make_event("11111111-1111-4111-8111-111111111111", "problem", .1)
        solution = make_event("22222222-2222-4222-8222-222222222222", "solution", .6)
        geometry.add_event("s1", "p1", note, self.student)
        self.store.documents[("geometry_sets", "s1")]["scaffold_scheme_version"] = 2
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}), patch.object(geometry, "transcribe_chunks") as transcribe:
            with self.assertRaises(HTTPException) as caught:
                geometry.get_help("s1", "p1", "feedback", self.student)
            self.assertEqual(caught.exception.status_code, 409)
            transcribe.assert_not_called()
        geometry.add_event("s1", "p1", solution, self.student)
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}), \
             patch.object(geometry, "transcribe_chunks", return_value=[ChunkTranscript(chunk_id=solution.id, text="AB=3", uncertain=False)]) as transcribe, \
             patch.object(geometry, "assess_chunks", return_value=Assessment(status="incomplete", hint="확인하세요", error_text="", error_chunk_ids=[])) as assess:
            result = geometry.get_help("s1", "p1", "feedback", self.student)
        self.assertEqual([chunk["stroke_ids"] for chunk in transcribe.call_args.args[0]], [[solution.id]])
        self.assertEqual([item.chunk_id for item in assess.call_args.args[1]], [solution.id])
        self.assertEqual([item["chunk_id"] for item in result["transcriptions"]], [solution.id])
        detail = geometry.attempt_detail("group-a", "s1_student-a_p1", self.teacher)
        self.assertEqual(detail["worksheet_layout"], layout)
        self.assertEqual({event["area"] for event in detail["events"]}, {"problem", "solution"})
        self.assertEqual(len(geometry.student_events("s1", "p1", self.student)), 2)
        self.assertEqual([chunk["id"] for chunk in detail["chunks"]], [solution.id])
        erase = geometry.EventIn(id="33333333-3333-4333-8333-333333333333", type="erase", area="problem",
            stroke_id=note.id, worksheet_layout=layout, started_at=note.ended_at, ended_at=note.ended_at)
        geometry.add_event("s1", "p1", erase, self.student)
        self.assertEqual(len(geometry.student_events("s1", "p1", self.student)), 3)
        self.assertEqual([chunk["id"] for chunk in chunk_strokes(geometry.student_events("s1", "p1", self.student))], [solution.id])

    def test_separated_regions_reject_missing_or_mislabelled_coordinates(self):
        base = dict(id="11111111-1111-4111-8111-111111111111", type="stroke", area="solution",
            points=[{"x": .25, "y": .1, "t": 1}], started_at="now", ended_at="now",
            worksheet_layout={"version": 3, "width": 1000, "height": 1600, "solution_top": 600})
        for change in ({}, {"area": "worksheet"}, {"area": "problem", "points": [{"x": .2, "y": .8, "t": 1}]},
                       {"area": "problem", "points": [{"x": .2, "y": .32, "t": 1}]},
                       {"worksheet_layout": {"version": 3, "width": 1000, "height": 1600}}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                geometry.EventIn(**{**base, **change})

    def test_new_worksheet_layout_is_preserved_for_student_teacher_and_later_events(self):
        layout = {"version": 2, "width": 1000, "height": 1400}
        event = geometry.EventIn(id="11111111-1111-4111-8111-111111111111", type="stroke",
            points=[geometry.PointIn(x=.25, y=.5, t=1)], started_at="2026-12-17T01:00:00Z", ended_at="2026-12-17T01:00:01Z", worksheet_layout=layout)
        geometry.add_event("s1", "p1", event, self.student)
        visible = geometry.student_set("s1", self.student)["problems"][0]
        self.assertEqual(visible["worksheet_layout"], layout)
        self.assertFalse(visible["legacy_worksheet"])
        detail = geometry.attempt_detail("group-a", "s1_student-a_p1", self.teacher)
        self.assertEqual(detail["worksheet_layout"], layout)
        self.assertEqual(detail["events"][0]["worksheet_layout"], layout)
        # A retry is idempotent, and a later client cannot silently change coordinates.
        geometry.add_event("s1", "p1", event, self.student)
        changed = event.model_copy(deep=True)
        changed.id = "22222222-2222-4222-8222-222222222222"
        changed.worksheet_layout.height = 1800
        with self.assertRaises(HTTPException) as caught:
            geometry.add_event("s1", "p1", changed, self.student)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(len(detail["events"]), 1)

    def test_legacy_layout_remains_legacy_and_cannot_be_mixed_with_new_layout(self):
        event = geometry.EventIn(id="11111111-1111-4111-8111-111111111111", type="stroke",
            points=[geometry.PointIn(x=.25, y=.5, t=1)], started_at="2026-12-17T01:00:00Z", ended_at="2026-12-17T01:00:01Z")
        geometry.add_event("s1", "p1", event, self.student)
        self.store.documents[("geometry_attempts", "s1_student-a_p1")].pop("ink_revision")
        self.assertTrue(geometry.student_set("s1", self.student)["problems"][0]["legacy_worksheet"])
        changed = event.model_copy(update={"id": "22222222-2222-4222-8222-222222222222", "worksheet_layout": geometry.WorksheetLayout(width=1000, height=1400)})
        with self.assertRaises(HTTPException):
            geometry.add_event("s1", "p1", changed, self.student)

    def test_ocr_image_preserves_new_worksheet_aspect_ratio(self):
        import struct
        event = {"id": "stroke", "type": "stroke", "points": [{"x": .2, "y": .2}, {"x": .4, "y": .4}],
                 "started_at": "2026-12-17T01:00:00Z", "ended_at": "2026-12-17T01:00:01Z"}
        legacy = render_chunk(chunk_strokes([event])[0])
        event["worksheet_layout"] = {"version": 2, "width": 1000, "height": 1400}
        fixed = render_chunk(chunk_strokes([event])[0])
        self.assertEqual(struct.unpack(">II", legacy[16:24]), (768, 768))
        self.assertEqual(struct.unpack(">II", fixed[16:24]), (549, 768))

    def setUp(self):
        tx_patch = patch.object(geometry.cloud_firestore, "transactional", transactional)
        tx_patch.start()
        self.addCleanup(tx_patch.stop)
        self.store = MemoryFirestore({
            ("groups", "group-a"): {"name": "A"},
            ("groups", "group-b"): {"name": "B"},
            ("users", "student-a"): {"role": "student", "group_id": "group-a", "display_name": "가"},
            ("geometry_problems", "p1"): {"stem": "삼각형의 넓이를 구하라", "solution": "밑변 곱하기 높이 나누기 2",
                                           "answer": "12", "scaffolding": "높이를 찾아보세요.", "image_url": "",
                                           "created_at": "2026-01-01", "created_by": "teacher", **step_scaffolds()},
            ("geometry_sets", "s1"): {"name": "형성 1", "kind": "formative", "problem_ids": ["p1"], "group_ids": ["group-a"], "scaffold_scheme_version": 1, "scaffold_rotation_by_student": {"student-a": 0}},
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
        self.assertNotIn("scaffold_rotation_by_student", geometry.my_sets(self.student)[0])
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
        self.assertEqual(detail["chunks"], [])
        self.assertEqual(detail["chunk_rules"], {"idle_ms": 2500, "box_gap": .08})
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
        self.assertEqual(len(detail["chunks"]), 1)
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

    def test_four_way_assignment_balances_each_problem_and_never_repeats(self):
        for number in range(2, 9):
            self.store.documents[("geometry_problems", f"p{number}")] = {
                "stem": f"문제 {number}", "solution": "풀이", "answer": "1", "scaffolding": "고정 도움", **step_scaffolds()}
        for letter in "bcd":
            self.store.documents[("users", f"student-{letter}")] = {
                "role": "student", "group_id": "group-a", "display_name": letter}
        with self.assertRaises(HTTPException) as invalid:
            geometry.create_set(geometry.SetIn(name="셋", kind="formative",
                                              problem_ids=["p1", "p2", "p3"], group_ids=["group-a"]), self.teacher)
        self.assertEqual(invalid.exception.status_code, 400)
        study_set = geometry.create_set(geometry.SetIn(name="셋", kind="formative",
                                                      problem_ids=[f"p{n}" for n in range(1, 9)],
                                                      group_ids=["group-a"]), self.teacher)
        self.assertEqual(set(study_set["scaffold_rotation_by_student"].values()), {0, 1, 2, 3})
        ordered_student_ids = [student["id"] for student in geometry.group_results("group-a", self.teacher)["students"]]
        for position, student_id in enumerate(ordered_student_ids):
            self.assertEqual(
                [geometry.scaffold_kind(study_set, problem_id, student_id) for problem_id in study_set["problem_ids"][:4]],
                [geometry.SCAFFOLD_KINDS[(index + position) % 4] for index in range(4)])
            self.assertEqual([item["id"] for item in geometry.student_set(study_set["id"],
                             {"id": student_id, "role": "student", "group_id": "group-a"})["problems"]],
                             study_set["problem_ids"])
        for student_id in study_set["scaffold_rotation_by_student"]:
            kinds = [geometry.scaffold_kind(study_set, problem_id, student_id) for problem_id in study_set["problem_ids"]]
            self.assertEqual(set(kinds[:4]), set(geometry.SCAFFOLD_KINDS))
            self.assertEqual(set(kinds[4:]), set(geometry.SCAFFOLD_KINDS))
            self.assertTrue(all(left != right for left, right in zip(kinds, kinds[1:])))
        for problem_id in study_set["problem_ids"]:
            self.assertEqual({geometry.scaffold_kind(study_set, problem_id, student_id)
                              for student_id in study_set["scaffold_rotation_by_student"]}, set(geometry.SCAFFOLD_KINDS))
        self.store.documents[("geometry_problems", "p2")]["hints"] = []
        with self.assertRaises(HTTPException):
            geometry.create_set(geometry.SetIn(name="셋", kind="formative",
                                              problem_ids=["p1", "p2", "p3", "p4"], group_ids=["group-a"]), self.teacher)

    def test_formative_requires_assigned_help_then_submission_and_rating(self):
        with self.assertRaises(HTTPException) as missing_help:
            geometry.submit_problem("s1", "p1", geometry.AnswerIn(answer="12"), self.student)
        self.assertEqual(missing_help.exception.status_code, 409)
        with self.assertRaises(HTTPException) as early_rating:
            geometry.rate_helpfulness("s1", "p1", geometry.HelpfulnessIn(rating=3), self.student)
        self.assertEqual(early_rating.exception.status_code, 409)
        with self.assertRaises(HTTPException) as wrong_kind:
            geometry.get_help("s1", "p1", "hint", self.student)
        self.assertEqual(wrong_kind.exception.status_code, 403)
        help_item = geometry.get_assigned_help("s1", "p1", self.student)
        self.assertEqual(help_item["kind"], "fixed")
        self.assertEqual(geometry.get_assigned_help("s1", "p1", self.student)["id"], help_item["id"])
        submitted = geometry.submit_problem("s1", "p1", geometry.AnswerIn(answer=" 12 "), self.student)
        self.assertEqual(submitted["answer"], "12")
        self.assertEqual(geometry.submit_problem("s1", "p1", geometry.AnswerIn(answer="12"), self.student), submitted)
        visible = geometry.student_set("s1", self.student)["problems"][0]
        self.assertEqual(visible["submitted_at"], submitted["submitted_at"])
        self.assertEqual(visible["help"]["kind"], "fixed")
        self.store.documents[("geometry_problems", "p2")] = {"stem": "두 번째 문제", "solution": "풀이", "answer": "1"}
        self.store.documents[("geometry_sets", "s1")]["problem_ids"].append("p2")
        with self.assertRaises(HTTPException) as rating_required:
            geometry.student_events("s1", "p2", self.student)
        self.assertEqual(rating_required.exception.status_code, 409)
        with self.assertRaises(HTTPException):
            geometry.save_answer("s1", "p1", geometry.AnswerIn(answer="13"), self.student)
        self.assertEqual(geometry.get_assigned_help("s1", "p1", self.student)["id"], help_item["id"])
        rated = geometry.rate_helpfulness("s1", "p1", geometry.HelpfulnessIn(rating=3), self.student)
        self.assertEqual(rated["rating"], 3)
        self.assertEqual(geometry.student_events("s1", "p2", self.student), [])
        with self.assertRaises(HTTPException):
            geometry.rate_helpfulness("s1", "p1", geometry.HelpfulnessIn(rating=4), self.student)
        results = geometry.group_results("group-a", self.teacher)
        self.assertEqual(results["allocations"][0]["kind"], "fixed")
        self.assertEqual(results["attempts"][0]["helpfulness_rating"], 3)

    def test_handwriting_continues_after_help_is_received(self):
        stroke_id = "11111111-1111-4111-8111-111111111111"
        stroke = geometry.EventIn(id=stroke_id, type="stroke", points=[geometry.PointIn(x=.2, y=.3, t=1)],
                                  started_at="2026-12-08T01:00:00Z", ended_at="2026-12-08T01:00:01Z")
        geometry.add_event("s1", "p1", stroke, self.student)
        geometry.get_assigned_help("s1", "p1", self.student)
        next_stroke = geometry.EventIn(id="22222222-2222-4222-8222-222222222222", type="stroke",
                                       points=[geometry.PointIn(x=.4, y=.5, t=2)],
                                       started_at="2026-12-08T01:00:02Z", ended_at="2026-12-08T01:00:03Z")
        erase = geometry.EventIn(id="33333333-3333-4333-8333-333333333333", type="erase", stroke_id=stroke_id,
                                 started_at="2026-12-08T01:00:04Z", ended_at="2026-12-08T01:00:04Z")
        for event in (next_stroke, erase):
            geometry.add_event("s1", "p1", event, self.student)
        self.assertEqual(len(geometry.student_events("s1", "p1", self.student)), 3)
        self.assertEqual(len(geometry.attempt_detail("group-a", "s1_student-a_p1", self.teacher)["helps"]), 1)

    def test_assigned_formative_problem_cannot_lose_fixed_scaffold(self):
        body = geometry.ProblemIn(stem="문제", solution="풀이", answer="1", difficulty="easy", scaffolding="")
        with self.assertRaises(HTTPException) as denied:
            geometry.update_problem("p1", body, self.teacher)
        self.assertEqual(denied.exception.status_code, 409)

    def test_summative_submission_does_not_require_help(self):
        self.store.documents[("geometry_sets", "s1")]["kind"] = "summative"
        result = geometry.submit_problem("s1", "p1", geometry.AnswerIn(answer="12"), self.student)
        self.assertTrue(result["submitted_at"])
        with self.assertRaises(HTTPException) as denied:
            geometry.rate_helpfulness("s1", "p1", geometry.HelpfulnessIn(rating=2), self.student)
        self.assertEqual(denied.exception.status_code, 403)

    def test_set_can_be_edited_before_activity_and_only_renamed_after(self):
        for number in range(2, 6):
            self.store.documents[("geometry_problems", f"p{number}")] = {
                "stem": f"문제 {number}", "solution": "풀이", "answer": "1", "scaffolding": "도움", **step_scaffolds()}
        body = geometry.SetIn(name="원래 이름", kind="formative", problem_ids=["p1", "p2", "p3", "p4"],
                              group_ids=["group-a"])
        created = geometry.create_set(body, self.teacher)
        changed = geometry.SetIn(name="바뀐 이름", kind="summative", problem_ids=["p4", "p3", "p2", "p1"],
                                 group_ids=["group-a"])
        updated = geometry.update_set(created["id"], changed, self.teacher)
        self.assertEqual(updated["problem_ids"], ["p4", "p3", "p2", "p1"])
        self.assertEqual(updated["kind"], "summative")
        self.assertEqual(updated["created_at"], created["created_at"])
        self.assertFalse(next(item for item in geometry.editor(self.teacher)["sets"] if item["id"] == created["id"])["has_attempts"])
        geometry.save_answer(created["id"], "p4", geometry.AnswerIn(answer="1"), self.student)
        self.assertTrue(next(item for item in geometry.editor(self.teacher)["sets"] if item["id"] == created["id"])["has_attempts"])
        renamed = geometry.SetIn(name="최종 이름", kind="summative", problem_ids=["p4", "p3", "p2", "p1"],
                                 group_ids=["group-a"])
        self.assertEqual(geometry.update_set(created["id"], renamed, self.teacher)["name"], "최종 이름")
        with self.assertRaises(HTTPException) as locked:
            geometry.update_set(created["id"], body, self.teacher)
        self.assertEqual(locked.exception.status_code, 409)
        with self.assertRaises(HTTPException) as missing:
            geometry.update_set("missing", body, self.teacher)
        self.assertEqual(missing.exception.status_code, 404)

    def test_legacy_set_name_can_be_edited_without_rebalancing(self):
        body = geometry.SetIn(name="새 이름", kind="formative", problem_ids=["p1"], group_ids=["group-a"])
        updated = geometry.update_set("s1", body, self.teacher)
        self.assertEqual(updated["name"], "새 이름")
        self.assertEqual(updated["scaffold_rotation_by_student"], {"student-a": 0})

    def test_unstarted_set_can_change_groups_and_rebuild_student_rotations(self):
        for number in range(2, 5):
            self.store.documents[("geometry_problems", f"p{number}")] = {
                "stem": f"문제 {number}", "solution": "풀이", "answer": "1", "scaffolding": "도움", **step_scaffolds()}
        self.store.documents[("users", "student-b")] = {"role": "student", "group_id": "group-b"}
        admin = {"id": "admin", "role": "admin"}
        original = geometry.SetIn(name="이동 전", kind="formative", problem_ids=["p1", "p2", "p3", "p4"],
                                  group_ids=["group-a"])
        created = geometry.create_set(original, admin)
        moved = geometry.SetIn(name="이동 후", kind="formative", problem_ids=original.problem_ids,
                               group_ids=["group-b"])
        with self.assertRaises(HTTPException) as denied:
            geometry.update_set(created["id"], moved, self.teacher)
        self.assertEqual(denied.exception.status_code, 403)
        updated = geometry.update_set(created["id"], moved, admin)
        self.assertEqual(updated["scaffold_rotation_by_student"], {"student-b": 0})
        self.assertEqual([item["id"] for item in geometry.student_set(created["id"],
                         {"id": "student-b", "role": "student", "group_id": "group-b"})["problems"]],
                         original.problem_ids)
        with self.assertRaises(HTTPException):
            geometry.student_set(created["id"], self.student)

    def test_students_are_ordered_naturally_for_dashboard_and_scaffold_rotation(self):
        names = {"geo10": "학생 2", "geo02": "학생 10", "geo01": "학생 1"}
        self.store.documents[("users", "student-a")]["display_name"] = "학생 3"
        for student_id, name in names.items():
            self.store.documents[("users", student_id)] = {
                "role": "student", "group_id": "group-a", "display_name": name}
        for number in range(2, 5):
            self.store.documents[("geometry_problems", f"p{number}")] = {
                "stem": f"문제 {number}", "solution": "풀이", "answer": "1", "scaffolding": "도움", **step_scaffolds()}
        study_set = geometry.create_set(geometry.SetIn(name="평가", kind="formative",
                                                       problem_ids=["p1", "p2", "p3", "p4"],
                                                       group_ids=["group-a"]), self.teacher)
        self.assertEqual([item["id"] for item in geometry.group_results("group-a", self.teacher)["students"]],
                         ["geo01", "geo10", "student-a", "geo02"])
        self.assertEqual([study_set["scaffold_rotation_by_student"][student_id]
                          for student_id in ("geo01", "geo10", "student-a", "geo02")], [0, 1, 2, 3])


if __name__ == "__main__":
    unittest.main()
