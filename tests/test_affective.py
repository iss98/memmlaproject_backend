import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import main
from test_peer_chat import MemoryFirestore, transactional


class AffectiveTests(unittest.TestCase):
    teacher = {"id": "teacher", "role": "teacher", "group_ids": ["group-a"]}
    student = {"id": "student-a", "role": "student", "group_id": "group-a"}

    def setUp(self):
        self.store = MemoryFirestore({
            ("groups", "group-a"): {"name": "A"},
            ("groups", "group-b"): {"name": "B"},
            ("users", "student-a"): {"role": "student", "display_name": "가", "group_id": "group-a"},
            ("users", "student-b"): {"role": "student", "display_name": "나", "group_id": "group-b"},
            ("affective_factors", "confidence"): {"name": "자신감", "questions": ["나는 수학에 자신이 있다."], "created_by": "teacher"},
            ("affective_factors", "interest"): {"name": "흥미", "questions": ["수학이 재미있다.", "수학을 더 배우고 싶다."], "created_by": "teacher"},
        })
        self.patchers = [patch.object(main, "db", return_value=self.store),
                         patch.object(main.cloud_firestore, "transactional", transactional)]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)

    def survey_body(self, groups=None):
        return main.AffectiveSurveyIn(title="학습 경험", pages=[main.AffectivePageIn(factor_ids=["confidence"])],
                                      likert_labels=["아니다", "보통", "그렇다"], group_ids=groups or ["group-a"])

    def test_survey_snapshots_factor_and_limits_teacher_group_assignment(self):
        with self.assertRaises(HTTPException) as error:
            main.create_affective_survey(self.survey_body(["group-a", "group-b"]), self.teacher)
        self.assertEqual(error.exception.status_code, 403)

        survey = main.create_affective_survey(self.survey_body(), self.teacher)
        self.store.documents[("affective_factors", "confidence")]["questions"][0] = "수정된 문항"
        self.assertEqual(survey["pages"][0]["factors"][0]["questions"], ["나는 수학에 자신이 있다."])
        self.assertEqual(survey["group_ids"], ["group-a"])
        self.assertEqual(survey["assignment_mode"], "groups")

    def test_student_saves_complete_page_once(self):
        survey = main.create_affective_survey(self.survey_body(), self.teacher)
        result = main.submit_affective_page(survey["id"], 0,
                    main.AffectiveAnswersIn(answers={"confidence:0": 3}), self.student)
        self.assertEqual(result["page_index"], 1)
        self.assertIsNotNone(result["submitted_at"])
        saved = self.store.documents[("affective_responses", f"{survey['id']}_student-a")]
        self.assertEqual(saved["answers"], {"confidence:0": 3})
        with self.assertRaises(HTTPException) as error:
            main.submit_affective_page(survey["id"], 0,
                main.AffectiveAnswersIn(answers={"confidence:0": 2}), self.student)
        self.assertEqual(error.exception.status_code, 409)

    def test_student_cannot_submit_missing_or_unassigned_answers(self):
        survey = main.create_affective_survey(self.survey_body(), self.teacher)
        with self.assertRaises(HTTPException) as missing:
            main.submit_affective_page(survey["id"], 0, main.AffectiveAnswersIn(answers={}), self.student)
        self.assertEqual(missing.exception.status_code, 400)
        with self.assertRaises(HTTPException) as unassigned:
            main.student_affective_survey(survey["id"], {"id": "student-b", "role": "student"})
        self.assertEqual(unassigned.exception.status_code, 403)

    def test_new_group_member_is_automatically_assigned(self):
        survey = main.create_affective_survey(self.survey_body(), self.teacher)
        self.store.documents[("users", "student-c")] = {
            "role": "student", "display_name": "다", "group_id": "group-a"}
        student_c = {"id": "student-c", "role": "student", "group_id": "group-a"}
        self.assertEqual(main.student_affective_survey(survey["id"], student_c)["title"], "학습 경험")
        self.assertEqual([item["id"] for item in main.my_affective_surveys(student_c)], [survey["id"]])
        self.assertEqual(len(main.affective_results(survey["id"], self.teacher)["responses"]), 2)

    def test_existing_individual_assignment_stays_individual(self):
        self.store.documents[("affective_surveys", "old-survey")] = {
            "title": "기존 설문", "pages": [{"factors": []}], "likert_labels": ["아니다", "그렇다"],
            "student_ids": ["student-a"], "group_ids": ["group-a"], "created_at": "2026-01-01", "created_by": "teacher"}
        self.store.documents[("users", "student-c")] = {
            "role": "student", "display_name": "다", "group_id": "group-a"}
        student_c = {"id": "student-c", "role": "student", "group_id": "group-a"}
        self.assertEqual(main.my_affective_surveys(student_c), [])
        self.assertEqual([item["id"] for item in main.my_affective_surveys(self.student)], ["old-survey"])

    def test_question_order_is_stable_and_shuffled_across_factors(self):
        body = self.survey_body()
        body.pages = [main.AffectivePageIn(factor_ids=["confidence", "interest"])]
        survey = main.create_affective_survey(body, self.teacher)
        first = main.student_affective_survey(survey["id"], self.student)["question_order"]
        second = main.student_affective_survey(survey["id"], self.student)["question_order"]
        original = ["confidence:0", "interest:0", "interest:1"]
        self.assertEqual(first, second)
        self.assertCountEqual(first, original)
        self.assertNotEqual(first, original)

    def test_teacher_results_only_include_own_group(self):
        admin = {"id": "admin", "role": "admin"}
        survey = main.create_affective_survey(self.survey_body(["group-a", "group-b"]), admin)
        result = main.affective_results(survey["id"], self.teacher)
        self.assertEqual([response["student_id"] for response in result["responses"]], ["student-a"])

    def test_admin_keeps_submitted_result_after_group_change(self):
        admin = {"id": "admin", "role": "admin"}
        survey = main.create_affective_survey(self.survey_body(), admin)
        main.submit_affective_page(survey["id"], 0,
            main.AffectiveAnswersIn(answers={"confidence:0": 2}), self.student)
        self.store.documents[("users", "student-a")]["group_id"] = "group-b"
        results = main.affective_results(survey["id"], admin)
        self.assertEqual([item["student_id"] for item in results["responses"]], ["student-a"])


if __name__ == "__main__":
    unittest.main()
