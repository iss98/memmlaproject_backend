import asyncio
import io
import json
import unittest
import zipfile
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app import geometry, geometry_ai
from app.geometry_import import read_bundle
from test_peer_chat import MemoryFirestore, Transaction, transactional
from test_geometry import step_scaffolds


class ScaffoldFlowTests(unittest.TestCase):
    user = {"id": "student", "role": "student", "group_id": "group"}
    teacher = {"id": "teacher", "role": "teacher", "group_ids": ["group"]}

    def setUp(self):
        self.store = MemoryFirestore({
            ("geometry_sets", "set"): {"name": "새 평가", "kind": "formative", "problem_ids": ["p"],
                                      "group_ids": ["group"], "scaffold_scheme_version": 2,
                                      "scaffold_rotation_by_student": {"student": 0}},
            ("geometry_problems", "p"): {"stem": "넓이를 구하시오", "solution": "밑변 곱하기 높이 나누기 2",
                                        "answer": "12", "difficulty": "medium", **step_scaffolds()},
        })
        self.store.batch = lambda: Transaction(self.store)
        self.ref = self.store.collection("geometry_attempts").document("set_student_p")
        self.event = geometry.EventIn(id="11111111-1111-4111-8111-111111111111", type="stroke",
            points=[geometry.PointIn(x=.2, y=.3, t=0), geometry.PointIn(x=.3, y=.4, t=1)],
            started_at="2026-12-16T01:00:00Z", ended_at="2026-12-16T01:00:01Z")
        for mock in (patch.object(geometry, "db", return_value=self.store),
                     patch.object(geometry.cloud_firestore, "transactional", transactional),
                     patch.dict("os.environ", {"OPENAI_API_KEY": "test"})):
            mock.start()
            self.addCleanup(mock.stop)
        geometry.add_event("set", "p", self.event, self.user)

    def help(self, kind, status="incomplete", **values):
        self.store.documents[("geometry_sets", "set")]["scaffold_rotation_by_student"]["student"] = geometry.SCAFFOLD_KINDS.index(kind)
        result = geometry_ai.Assessment(status=status, hint="높이와 밑변의 관계를 점검해 보세요.",
            error_text="", error_chunk_ids=[], current_step_id="S1", selected_hint_id="H1", **values)
        transcripts = [geometry_ai.ChunkTranscript(chunk_id=self.event.id, text="넓이=12", uncertain=False)]
        with patch.object(geometry, "transcribe_chunks", return_value=transcripts), patch.object(geometry, "assess_chunks", return_value=result):
            return geometry.get_assigned_help("set", "p", self.user)

    def test_all_four_types_and_prepared_content(self):
        for kind in geometry.SCAFFOLD_KINDS:
            with self.subTest(kind=kind):
                self.store.documents = {path: data for path, data in self.store.documents.items() if "helps" not in path}
                item = self.help(kind)
                self.assertEqual(item["kind"], kind)
                if kind == "question":
                    self.assertEqual(item["message"], "높이는 어디인가요?")
                if kind == "image":
                    self.assertEqual(item["image_url"], "a" * 32 + ".png")
                    self.assertNotIn("높이는 어디인가요?", item["message"])
                if kind == "feedback":
                    self.assertIn("밑변", item["message"])

    def test_success_is_once_even_after_new_ink(self):
        item = self.help("feedback")
        erase = geometry.EventIn(id="22222222-2222-4222-8222-222222222222", type="erase", stroke_id=self.event.id,
            started_at=self.event.ended_at, ended_at=self.event.ended_at)
        geometry.add_event("set", "p", erase, self.user)
        with patch.object(geometry, "transcribe_chunks") as ocr:
            repeated = geometry.get_assigned_help("set", "p", self.user)
        self.assertEqual(item, repeated)
        ocr.assert_not_called()
        self.assertEqual(len(list(self.ref.collection("helps").stream())), 1)

    def test_correct_boxes_auto_submit_and_require_rating(self):
        item = self.help("box", "correct", answer_chunk_ids=[self.event.id])
        self.assertEqual(item["message"], "정답입니다!")
        self.assertEqual(item["boxes"][0]["tone"], "correct")
        self.assertEqual(item["answer"], "넓이=12")
        self.assertTrue(item["submitted_at"])
        with self.assertRaises(HTTPException):
            geometry.add_event("set", "p", self.event, self.user)
        self.assertEqual(self.store.documents[("geometry_set_progress", "set_student")]["pending_rating_problem_id"], "p")
        geometry.rate_helpfulness("set", "p", geometry.HelpfulnessIn(rating=4), self.user)
        self.assertIsNone(self.store.documents[("geometry_set_progress", "set_student")]["pending_rating_problem_id"])

    def test_correct_question_does_not_reveal_hint(self):
        item = self.help("question", "correct", answer_chunk_ids=[self.event.id])
        self.assertEqual(item["message"], "정답입니다!")
        self.assertEqual(item["selected_hint_id"], "")
        self.assertEqual(item["image_url"], "")

    def test_parallel_help_and_ink_are_blocked_during_analysis(self):
        assessment = geometry_ai.Assessment(status="incomplete", hint="높이를 점검하세요", error_text="", error_chunk_ids=[])
        def while_analyzing(*args):
            with self.assertRaises(HTTPException) as duplicate:
                geometry.get_assigned_help("set", "p", self.user)
            self.assertEqual(duplicate.exception.status_code, 409)
            with self.assertRaises(HTTPException):
                geometry.save_answer("set", "p", geometry.AnswerIn(answer="12"), self.user)
            extra = self.event.model_copy(update={"id": "22222222-2222-4222-8222-222222222222"})
            with self.assertRaises(HTTPException):
                geometry.add_event("set", "p", extra, self.user)
            return assessment
        transcript = geometry_ai.ChunkTranscript(chunk_id=self.event.id, text="6×4", uncertain=False)
        with patch.object(geometry, "transcribe_chunks", return_value=[transcript]), patch.object(geometry, "assess_chunks", side_effect=while_analyzing):
            geometry.get_assigned_help("set", "p", self.user)
        self.assertIsNone(self.ref.get().to_dict()["help_request_token"])

    def test_failed_generation_releases_request_without_consuming_help(self):
        with self.assertLogs(geometry.logger, level="ERROR"), patch.object(geometry, "transcribe_chunks", side_effect=ValueError("offline")):
            with self.assertRaises(HTTPException):
                geometry.get_assigned_help("set", "p", self.user)
        self.assertEqual(list(self.ref.collection("helps").stream()), [])
        self.assertIsNone(self.ref.get().to_dict()["help_request_token"])
        self.assertEqual(self.help("feedback")["kind"], "feedback")

    def test_wrong_hint_for_a_stage_is_not_delivered(self):
        problem = self.store.documents[("geometry_problems", "p")]
        problem["steps"].append({"step_id": "S2", "student_action": "계산한다"})
        problem["hints"].append({"hint_id": "H2", "step_id": "S2", "question": "계산을 점검할까요?", "image": "b" * 32 + ".png"})
        self.store.documents[("geometry_sets", "set")]["scaffold_rotation_by_student"]["student"] = 2
        assessment = geometry_ai.Assessment(status="incomplete", hint="", error_text="", error_chunk_ids=[],
                                            current_step_id="S1", selected_hint_id="H2")
        transcript = geometry_ai.ChunkTranscript(chunk_id=self.event.id, text="풀이", uncertain=False)
        with patch.object(geometry, "transcribe_chunks", return_value=[transcript]), patch.object(geometry, "assess_chunks", return_value=assessment):
            with self.assertRaises(HTTPException) as failure:
                geometry.get_assigned_help("set", "p", self.user)
        self.assertEqual(failure.exception.status_code, 503)
        self.assertEqual(list(self.ref.collection("helps").stream()), [])

    def test_learner_gets_no_other_prepared_scaffolds_or_teacher_solution(self):
        item = geometry.student_set("set", self.user)["problems"][0]
        for key in ("solution", "steps", "hints", "source_metadata"):
            self.assertNotIn(key, item)

    def test_invalid_stage_and_hint_relations_rejected(self):
        problem = self.store.documents[("geometry_problems", "p")]
        draft = geometry.ProblemIn(**problem)
        draft.hints[0].step_id = "unknown"
        with self.assertRaises(HTTPException):
            geometry.problem_fields(draft, self.store)
        draft.hints[0].step_id = "S1"
        draft.steps.append(draft.steps[0])
        with self.assertRaises(HTTPException):
            geometry.problem_fields(draft, self.store)


class AssessmentValidationTests(unittest.TestCase):
    def assess(self, result, problem=None):
        response = SimpleNamespace(parse=lambda **kwargs: SimpleNamespace(output_parsed=result))
        return geometry_ai.assess_chunks(problem or step_scaffolds(),
            [geometry_ai.ChunkTranscript(chunk_id="known", text="12", uncertain=False),
             geometry_ai.ChunkTranscript(chunk_id="unclear", text="?", uncertain=True)],
            "box", client=SimpleNamespace(responses=response))

    def test_correct_requires_readable_answer_chunk(self):
        for ids in ([], ["unknown"], ["unclear"]):
            result = self.assess(geometry_ai.Assessment(status="correct", hint="", error_text="", error_chunk_ids=[], answer_chunk_ids=ids))
            self.assertEqual(result.status, "uncertain")
        result = self.assess(geometry_ai.Assessment(status="correct", hint="", error_text="", error_chunk_ids=[], answer_chunk_ids=["known"]))
        self.assertEqual(result.status, "correct")

    def test_unknown_stage_or_hint_is_never_used(self):
        result = self.assess(geometry_ai.Assessment(status="incomplete", hint="", error_text="", error_chunk_ids=[],
                                                   current_step_id="unknown", selected_hint_id="H1"))
        self.assertEqual(result.selected_hint_id, "")
        result = self.assess(geometry_ai.Assessment(status="incomplete", hint="", error_text="", error_chunk_ids=[],
                                                   current_step_id="S1", selected_hint_id="unknown"))
        self.assertEqual(result.selected_hint_id, "")


class ScaffoldImportTests(unittest.TestCase):
    def payload(self):
        return {"schema_version": 2, "items": [{"id": "source", "course": "M2",
            "student": {"stem": "문제", "hints": [{"hint_id": "H1", "step_id": "S1", "question": "어떻게?",
                  "image": "item/scaffolds/run/hint_H1.png"}]},
            "teacher": {"answer": "12", "solution": "풀이", "steps": step_scaffolds()["steps"],
                        "target_cognitive_element_ids": ["COG_M2_01"]}}]}

    def bundle(self, payload, image=True, name="scaffolding/run/hint_H1.png"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("pilot_scaffolds_4_v2.json", json.dumps(payload))
            if image:
                archive.writestr(name, b"\x89PNG\r\n\x1a\nexample")
        return buffer.getvalue()

    def test_pilot_shape_and_supplied_image_folder_alias(self):
        problems, assets = read_bundle(self.bundle(self.payload()), "pilot.zip", "difficult")
        problem = problems[0]
        self.assertEqual(problem["difficulty"], "difficult")
        self.assertEqual(problem["target_cognitive_element_ids"], ["COG_M2_01"])
        self.assertEqual(problem["source_metadata"]["source_id"], "source")
        self.assertIn(problem["hints"][0]["image"], assets)

    def test_missing_images_and_unsafe_paths_fail(self):
        with self.assertRaises(ValueError):
            read_bundle(self.bundle(self.payload(), image=False), "pilot.zip", "medium")
        with self.assertRaises(ValueError):
            read_bundle(self.bundle(self.payload(), name="../outside.png"), "pilot.zip", "medium")
        with self.assertRaises(ValueError):
            read_bundle(json.dumps(self.payload()).encode(), "pilot.json", "medium")

    def test_original_problem_image_can_have_prefixed_filename(self):
        payload = self.payload()
        payload["items"][0]["student"]["initial_image"] = "source/diagram_attempt_1.png"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("pilot_scaffolds_4_v2.json", json.dumps(payload))
            archive.writestr("scaffolding/run/hint_H1.png", b"\x89PNG\r\n\x1a\nexample")
            archive.writestr("image/source_diagram_attempt_1.png", b"\x89PNG\r\n\x1a\nexample")
        problems, assets = read_bundle(buffer.getvalue(), "pilot.zip", "medium")
        self.assertIn(problems[0]["image_url"], assets)
        self.assertEqual(len(assets), 2)

    def test_successful_import_preserves_metadata_and_uploads_image(self):
        store = MemoryFirestore({})
        store.batch = lambda: Transaction(store)
        upload = SimpleNamespace(filename="pilot.zip", read=AsyncMock(return_value=self.bundle(self.payload())))
        with patch.object(geometry, "db", return_value=store), patch.object(geometry.storage, "Client") as storage, patch.dict("os.environ", {"IMAGE_BUCKET": "test"}):
            result = asyncio.run(geometry.import_scaffolds(upload, "medium", {"id": "teacher"}))
        self.assertEqual(result, {"created": 1})
        problem = next(store.collection("geometry_problems").stream()).to_dict()
        self.assertEqual(problem["source_metadata"]["source_id"], "source")
        self.assertEqual(problem["target_cognitive_element_ids"], ["COG_M2_01"])
        catalog = list(store.collection("geometry_cognitive_attributes").stream())
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0].to_dict()["name"], "COG_M2_01")
        self.assertEqual(problem["cognitive_attribute_ids"], [catalog[0].id])
        storage.return_value.bucket.return_value.blob.return_value.upload_from_string.assert_called_once()

    def import_payload(self, payload, store):
        store.batch = lambda: Transaction(store)
        upload = SimpleNamespace(filename="pilot.zip", read=AsyncMock(return_value=self.bundle(payload)))
        with patch.object(geometry, "db", return_value=store), patch.object(geometry.storage, "Client"), patch.dict("os.environ", {"IMAGE_BUCKET": "test"}):
            return asyncio.run(geometry.import_scaffolds(upload, "medium", {"id": "teacher"}))

    def test_repeated_import_reuses_named_catalog_and_preserves_edits(self):
        payload = self.payload()
        teacher = payload["items"][0]["teacher"]
        teacher["target_cognitive_elements"] = [{"id": "COG_M2_01", "name": "넓이", "description": "넓이의 관계"}]
        teacher["target_misconceptions"] = [{"id": "MC_01", "name": "높이 혼동", "description": "높이를 구분하지 못함"}]
        store = MemoryFirestore({("geometry_cognitive_attributes", "existing"): {"name": "넓이", "description": "교사가 수정한 설명"}})
        self.import_payload(payload, store)
        self.import_payload(payload, store)
        self.assertEqual(len(list(store.collection("geometry_cognitive_attributes").stream())), 1)
        self.assertEqual(store.documents[("geometry_cognitive_attributes", "existing")]["description"], "교사가 수정한 설명")
        misconceptions = list(store.collection("geometry_misconceptions").stream())
        self.assertEqual(len(misconceptions), 1)
        self.assertEqual(misconceptions[0].to_dict()["name"], "높이 혼동")
        for snap in store.collection("geometry_problems").stream():
            self.assertEqual(snap.to_dict()["cognitive_attribute_ids"], ["existing"])
            self.assertEqual(snap.to_dict()["misconception_ids"], [misconceptions[0].id])

    def test_code_placeholder_can_be_enriched_later(self):
        store = MemoryFirestore({})
        self.import_payload(self.payload(), store)
        payload = self.payload()
        payload["items"][0]["teacher"]["target_cognitive_elements"] = [{"id": "COG_M2_01", "name": "넓이", "description": "넓이의 관계"}]
        self.import_payload(payload, store)
        catalog = list(store.collection("geometry_cognitive_attributes").stream())
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0].to_dict()["name"], "넓이")

    def test_missing_targets_create_no_catalog_and_shared_targets_create_once(self):
        payload = self.payload()
        payload["items"][0]["teacher"].pop("target_cognitive_element_ids")
        store = MemoryFirestore({})
        self.import_payload(payload, store)
        self.assertEqual(list(store.collection("geometry_cognitive_attributes").stream()), [])
        payload = self.payload()
        payload["items"].append(deepcopy(payload["items"][0]))
        self.import_payload(payload, store)
        self.assertEqual(len(list(store.collection("geometry_cognitive_attributes").stream())), 1)

    def test_conflicting_definitions_or_image_upload_failure_write_no_catalog(self):
        payload = self.payload()
        payload["items"][0]["teacher"]["target_cognitive_elements"] = [{"id": "COG_M2_01", "name": "넓이"}]
        payload["items"].append(deepcopy(payload["items"][0]))
        payload["items"][1]["teacher"]["target_cognitive_elements"][0]["name"] = "각도"
        store = MemoryFirestore({})
        with self.assertRaises(HTTPException):
            self.import_payload(payload, store)
        self.assertEqual(store.documents, {})
        upload = SimpleNamespace(filename="pilot.zip", read=AsyncMock(return_value=self.bundle(self.payload())))
        with patch.object(geometry, "db", return_value=store), patch.object(geometry.storage, "Client", side_effect=RuntimeError("offline")), patch.dict("os.environ", {"IMAGE_BUCKET": "test"}):
            with self.assertRaises(HTTPException):
                asyncio.run(geometry.import_scaffolds(upload, "medium", {"id": "teacher"}))
        self.assertEqual(store.documents, {})

    def test_invalid_later_item_prevents_any_storage_or_database_write(self):
        payload = self.payload()
        payload["items"].append(deepcopy(payload["items"][0]))
        payload["items"][1]["student"]["hints"][0]["step_id"] = "missing"
        store = MemoryFirestore({})
        upload = SimpleNamespace(filename="pilot.zip", read=AsyncMock(return_value=self.bundle(payload)))
        with patch.object(geometry, "db", return_value=store), patch.object(geometry.storage, "Client") as storage:
            with self.assertRaises(HTTPException) as failure:
                asyncio.run(geometry.import_scaffolds(upload, "medium", {"id": "teacher"}))
        self.assertEqual(failure.exception.status_code, 400)
        storage.assert_not_called()
        self.assertEqual(store.documents, {})


if __name__ == "__main__":
    unittest.main()
