"""Exercise the first/last probe split and the actual structured LLM call path."""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app import mccba
from app.mccba_core.agents import followup, model as agents_model
from app.mccba_core.agents.llm import get_chat_model
from app.mccba_core.config import get_settings
from app.mccba_core.models import StudySession, InterviewQuestion, Factor, TranscriptSegment
import test_mccba as mccba_test_support


class FinalFollowupTests(unittest.TestCase):
    def setUp(self):
        self.settings = replace(get_settings(), llm_provider="openai", openai_chat_model="configured-test-model")
        self.question = InterviewQuestion(id="q1", order=1, factor=Factor.PLANNING, text="어떤 계획이었나요?", intent="판단의 이유")
        self.session = StudySession(id="session", participant_code="test", problem_id="p",
            problem_schema={"stem": "경우의 수를 구하시오", "answer": {"expression": "SECRET_REFERENCE_ANSWER"}},
            transcript_segments=[TranscriptSegment(id="actual-segment", order=1, text="순서가 달라지는 경우는 따로 곱해야겠다.")])

    def generate(self, result):
        self.calls = []
        def invoke(messages):
            self.calls.append(messages)
            return result
        chat = SimpleNamespace(with_structured_output=lambda schema: SimpleNamespace(invoke=invoke))
        with patch.object(followup, "get_settings", return_value=self.settings), patch.object(followup, "get_chat_model", return_value=chat):
            return followup.make_final_followup(self.session, self.question, ["그냥 했어요", "생각났어요"])

    def test_passes_real_solve_speech_to_llm_without_reference_answer(self):
        result = self.generate(followup.FinalFollowup(question="풀이에서 ‘따로 곱해야겠다’고 말했는데, 그렇게 판단한 이유는 무엇인가요?",
            evidence_segment_id="actual-segment", evidence_quote="따로 곱해야겠다", grounded=True))
        self.assertTrue(result.grounded)
        self.assertEqual(self.calls[0][0], ("system", followup.FINAL_FOLLOWUP_PROMPT))
        payload = json.loads(self.calls[0][1][1])
        self.assertEqual(payload["solve_transcript"][0]["id"], "actual-segment")
        self.assertEqual(payload["previous_answers"], ["그냥 했어요", "생각났어요"])
        self.assertNotIn("SECRET_REFERENCE_ANSWER", json.dumps(payload))

    def test_unknown_source_or_invented_quote_is_not_used(self):
        for identifier, quote in (("invented-id", "따로 곱해야겠다"), ("actual-segment", "마지막에 검산했어")):
            with self.subTest(identifier=identifier, quote=quote):
                result = self.generate(followup.FinalFollowup(question=f"풀이에서 ‘{quote}’라고 말했는데, 왜인가요?",
                    evidence_segment_id=identifier, evidence_quote=quote, grounded=True))
                self.assertFalse(result.grounded)
                self.assertTrue(result.question.startswith("답변에서"))
                self.assertNotIn("풀이에서", result.question)

    def test_multiple_questions_and_no_evidence_use_interview_fallback(self):
        for text, grounded in (("‘따로 곱해야겠다’고 했나요? 왜인가요?", True), ("더 구체적으로 말해 줄래?", False)):
            result = self.generate(followup.FinalFollowup(question=text, grounded=grounded,
                evidence_segment_id="actual-segment", evidence_quote="따로 곱해야겠다"))
            self.assertFalse(result.grounded)
            self.assertEqual(result.question.count("?"), 1)

    def test_demo_does_not_invoke_llm_and_uses_literal_solve_speech(self):
        with patch.object(followup, "get_settings", return_value=replace(self.settings, llm_provider="mock")), patch.object(followup, "get_chat_model") as chat:
            result = followup.make_final_followup(self.session, self.question, ["모르겠어요"])
        chat.assert_not_called()
        self.assertTrue(result.grounded)
        self.assertIn(result.evidence_quote, self.session.transcript_segments[0].text)


class InterviewRoutingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = mccba_test_support.MccbaTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.user = self.fixture.student
        self.store = self.fixture.store
        self.settings = replace(get_settings(), llm_provider="mock", max_followups_per_question=2)
        patches = [patch.object(mccba, "get_settings", return_value=self.settings),
                   patch.object(followup, "get_settings", return_value=self.settings),
                   patch("app.mccba_core.agents.graphs.get_settings", return_value=self.settings)]
        for item in patches:
            item.start(); self.addCleanup(item.stop)
        schema = json.loads(mccba.EXAMPLE.read_text(encoding="utf-8"))
        self.problem_id = schema["problem_id"]
        self.fixture.upload(schema)
        self.fixture.assign_problems(self.problem_id)
        self.fixture.check_voice(self.problem_id)
        mccba.start_recording(self.problem_id, self.user)
        mccba.add_transcript(self.problem_id, [mccba.SegmentIn(id="seg1", text="먼저 조합을 세고 순서가 달라지면 곱해야겠다.")], self.user)
        mccba.complete_recording(self.problem_id, self.user)
        mccba.prepare_interview(self.problem_id, self.user)
        self.session = mccba.start_interview(self.problem_id, self.user)
        self.question_id = self.session["questions"][0]["id"]

    def answer(self, text="네"):
        return mccba.submit_interview_answer(self.problem_id, mccba.AnswerIn(question_id=self.question_id, text=text), self.user)

    def test_first_probe_unchanged_last_probe_grounded_then_moves_on(self):
        first = self.answer()
        self.assertEqual(first["interview_turns"][-1]["text"], mccba.make_followup(None))
        last = self.answer()
        self.assertIn("먼저 조합을 세고", last["interview_turns"][-1]["text"])
        self.assertNotEqual(first["interview_turns"][-1]["text"], last["interview_turns"][-1]["text"])
        after = self.answer()
        self.assertEqual(after["current_question_index"], 1)
        self.assertEqual(after["questions"][0]["followup_count"], 2)
        stored = self.store.documents[(mccba.SESSIONS, after["id"])]
        record = next(item for item in stored["metadata"]["interview_generation_history"] if item["step"] == "final_followup")
        self.assertFalse(record["llm_called"])
        self.assertEqual(record["evidence_segment_id"], "seg1")
        self.assertNotIn("metadata", after)

    def test_real_provider_invokes_model_for_sufficiency_and_final_probe(self):
        settings = replace(self.settings, llm_provider="openai", openai_chat_model="configured-test-model")
        calls = []
        def structured(schema):
            def invoke(messages):
                calls.append((schema, messages))
                if schema is agents_model.SufficiencyDecision:
                    return agents_model.SufficiencyDecision(sufficient=False, followup="그 판단의 근거를 설명해 줄 수 있나요?")
                return followup.FinalFollowup(question="풀이에서 ‘순서가 달라지면 곱해야겠다’고 말했는데, 그 판단의 이유는 무엇인가요?",
                    evidence_segment_id="seg1", evidence_quote="순서가 달라지면 곱해야겠다", grounded=True)
            return SimpleNamespace(invoke=invoke)
        chat = SimpleNamespace(with_structured_output=structured)
        with patch.object(mccba, "get_settings", return_value=settings), patch.object(followup, "get_settings", return_value=settings), patch.object(agents_model, "get_chat_model", return_value=chat), patch.object(followup, "get_chat_model", return_value=chat):
            self.answer(); last = self.answer()
        self.assertEqual([schema for schema, _ in calls], [agents_model.SufficiencyDecision, agents_model.SufficiencyDecision, followup.FinalFollowup])
        self.assertIn("순서가 달라지면 곱해야겠다", last["interview_turns"][-1]["text"])
        stored = self.store.documents[(mccba.SESSIONS, last["id"])]["metadata"]["interview_generation_history"][-1]
        self.assertEqual(stored["provider"], "openai")
        self.assertTrue(stored["llm_called"])
        self.assertTrue(stored["grounded"])

    def test_model_failure_does_not_silently_serve_demo_or_save_answer_twice(self):
        self.answer()
        before = len(self.store.documents[(mccba.SESSIONS, self.session["id"])]["interview_turns"])
        with patch.object(mccba, "make_final_followup", side_effect=RuntimeError("unavailable")), self.assertLogs(mccba.logger, level="WARNING"):
            with self.assertRaises(HTTPException) as failure:
                self.answer()
        self.assertEqual(failure.exception.status_code, 503)
        self.assertEqual(len(self.store.documents[(mccba.SESSIONS, self.session["id"])]["interview_turns"]), before)


class ModelConfigurationTests(unittest.TestCase):
    def tearDown(self):
        get_chat_model.cache_clear()

    def test_unknown_provider_cannot_masquerade_as_configured_model(self):
        with patch("app.mccba_core.agents.llm.get_settings", return_value=replace(get_settings(), llm_provider="typo")):
            get_chat_model.cache_clear()
            with self.assertRaisesRegex(RuntimeError, "MCCBA_LLM_PROVIDER"):
                get_chat_model()


if __name__ == "__main__":
    unittest.main()
