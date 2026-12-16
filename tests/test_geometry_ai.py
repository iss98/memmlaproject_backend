import base64
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import geometry, geometry_ai
from test_peer_chat import MemoryFirestore, transactional


def stroke(identifier, x, y, start, end):
    return {"id": identifier, "type": "stroke", "points": [{"x": x, "y": y, "t": 0},
            {"x": min(x + .02, 1), "y": min(y + .02, 1), "t": 1}],
            "started_at": f"2026-12-08T00:00:{start:02}Z", "ended_at": f"2026-12-08T00:00:{end:02}Z"}


class GeometryAITests(unittest.TestCase):
    def test_time_and_box_distance_both_split_chunks(self):
        events = [stroke("a", .1, .1, 0, 1), stroke("b", .8, .8, 1, 2),
                  stroke("c", .82, .82, 7, 8), stroke("d", .2, .2, 12, 13)]
        chunks = geometry_ai.chunk_strokes(events)
        self.assertEqual([chunk["stroke_ids"] for chunk in chunks], [["a", "b", "c"], ["d"]])
        self.assertIsNone(chunks[0]["gap_ms"])
        self.assertEqual(chunks[1]["gap_ms"], 4000)
        self.assertGreater(chunks[1]["box_distance"], geometry_ai.BOX_GAP)
        events.append({"id": "erase", "type": "erase", "stroke_id": "b"})
        self.assertEqual([chunk["stroke_ids"] for chunk in geometry_ai.chunk_strokes(events)], [["a"], ["c"], ["d"]])

    def test_chunk_png_has_valid_dimensions(self):
        png = geometry_ai.render_chunk(geometry_ai.chunk_strokes([stroke("a", .1, .2, 0, 1)])[0])
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = struct.unpack(">2I", png[16:24])
        self.assertGreaterEqual(width, 96)
        self.assertGreaterEqual(height, 96)

    def test_transcription_sends_labeled_images_and_keeps_order(self):
        chunks = geometry_ai.chunk_strokes([stroke("a", .1, .1, 0, 1), stroke("b", .8, .8, 7, 8)])
        class FakeResponses:
            def __init__(self): self.calls = []
            def parse(self, **kwargs):
                self.calls.append(kwargs)
                return SimpleNamespace(output_parsed=geometry_ai.TranscriptBatch(chunks=[
                    geometry_ai.ChunkTranscript(chunk_id="b", text="x=2", uncertain=False),
                    geometry_ai.ChunkTranscript(chunk_id="a", text="AB=3", uncertain=False)]))
        responses = FakeResponses()
        result = geometry_ai.transcribe_chunks(chunks, SimpleNamespace(responses=responses))
        self.assertEqual([(item.chunk_id, item.text) for item in result], [("a", "AB=3"), ("b", "x=2")])
        images = [item for item in responses.calls[0]["input"][1]["content"] if item["type"] == "input_image"]
        self.assertEqual(len(images), 2)
        self.assertTrue(base64.b64decode(images[0]["image_url"].split(",", 1)[1]).startswith(b"\x89PNG"))
        self.assertFalse(responses.calls[0]["store"])

    def test_model_cannot_point_to_unknown_or_uncertain_chunk(self):
        parsed = geometry_ai.Assessment(status="incorrect", hint="확인", error_text="계산 틀림",
                                         error_chunk_ids=["a", "unknown", "b", "a"])
        responses = SimpleNamespace(parse=lambda **kwargs: SimpleNamespace(output_parsed=parsed))
        transcripts = [geometry_ai.ChunkTranscript(chunk_id="a", text="3+2=6", uncertain=False),
                       geometry_ai.ChunkTranscript(chunk_id="b", text="?", uncertain=True)]
        result = geometry_ai.assess_chunks({"stem": "문제"}, transcripts, "box", client=SimpleNamespace(responses=responses))
        self.assertEqual(result.error_chunk_ids, ["a"])
        parsed.error_chunk_ids = ["unknown", "b"]
        self.assertEqual(geometry_ai.assess_chunks({"stem": "문제"}, transcripts, "error", client=SimpleNamespace(responses=responses)).status, "uncertain")

    def test_help_box_uses_server_chunk_coordinates(self):
        store = MemoryFirestore({
            ("geometry_sets", "set"): {"kind": "formative", "problem_ids": ["problem"], "group_ids": ["group"], "scaffold_scheme_version": 1, "scaffold_rotation_by_student": {"student": 2}},
            ("geometry_problems", "problem"): {"stem": "문제", "solution": "풀이", "answer": "1", "image_url": ""},
        })
        user = {"id": "student", "role": "student", "group_id": "group"}
        path = ("geometry_attempts", "set_student_problem", "events", "a")
        store.documents[path] = {**stroke("a", .2, .3, 0, 1), "received_at": "2026-12-08T00:00:01Z"}
        transcripts = [geometry_ai.ChunkTranscript(chunk_id="a", text="2+2=5", uncertain=False)]
        assessment = geometry_ai.Assessment(status="incorrect", hint="다시 계산", error_text="덧셈 틀림", error_chunk_ids=["a"])
        with patch.object(geometry.cloud_firestore, "transactional", transactional), patch.object(geometry, "db", return_value=store), patch.dict("os.environ", {"OPENAI_API_KEY": "test"}), \
             patch.object(geometry, "transcribe_chunks", return_value=transcripts) as transcribe, \
             patch.object(geometry, "assess_chunks", return_value=assessment):
            result = geometry.get_help("set", "problem", "box", user)
            repeated = geometry.get_help("set", "problem", "box", user)
        self.assertEqual(result["boxes"][0]["bbox"], [.2, .3, .22, .32])
        self.assertEqual(result["error_chunk_ids"], ["a"])
        self.assertEqual(result["transcriptions"][0]["text"], "2+2=5")
        self.assertEqual(repeated["id"], result["id"])
        self.assertEqual(transcribe.call_count, 1)


if __name__ == "__main__":
    unittest.main()
