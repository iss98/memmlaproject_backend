import io
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from app import main
from test_peer_chat import MemoryFirestore, transactional


class ModelingFlowTests(unittest.TestCase):
    def setUp(self):
        self.path = ("modeling_subgroups", "team")
        self.item = {"student_ids": ["a", "b", "c"], "group_id": "group", "name": "실험 A",
                     "experiment_code": "CODE1234", "positions": {"a": 6, "b": 6, "c": 6},
                     "ready": {"a": False, "b": False, "c": False}}
        self.store = MemoryFirestore({self.path: self.item,
            (*self.path, "chats", "6_a", "preferences", "a"): {"choice": "a"}})

    def test_private_ready_waits_then_advances_after_deadline(self):
        with patch.object(main, "db", return_value=self.store), \
             patch.object(main.cloud_firestore, "transactional", transactional), \
             patch.object(main.time, "time", return_value=1000), \
             patch.object(main.random, "uniform", return_value=17):
            result = main.ready("team", main.ReadyIn(stage=6), {"id": "a", "role": "student"})
            self.assertFalse(result["advanced"])
            self.assertEqual(self.item["positions"]["a"], 6)
            self.assertEqual(self.item["ready_until"]["a"], 1017)
            main.resolve_delayed(self.store.collection("modeling_subgroups").document("team"))
            self.assertEqual(self.item["positions"]["a"], 6)
        with patch.object(main, "db", return_value=self.store), \
             patch.object(main.cloud_firestore, "transactional", transactional), \
             patch.object(main.time, "time", return_value=1017):
            main.resolve_delayed(self.store.collection("modeling_subgroups").document("team"))
            self.assertEqual(self.item["positions"]["a"], 7)
            self.assertFalse(self.item["ready"]["a"])

    def test_question_three_waits_for_all_deadlines(self):
        self.item["positions"] = {key: 14 for key in "abc"}
        self.item["ready"] = {key: True for key in "abc"}
        self.item["ready_until"] = {"a": 1015, "b": 1018, "c": 1020}
        with patch.object(main, "db", return_value=self.store), \
             patch.object(main.cloud_firestore, "transactional", transactional), \
             patch.object(main.time, "time", return_value=1019):
            main.resolve_delayed(self.store.collection("modeling_subgroups").document("team"))
            self.assertEqual(self.item["positions"]["a"], 14)
        with patch.object(main, "db", return_value=self.store), \
             patch.object(main.cloud_firestore, "transactional", transactional), \
             patch.object(main.time, "time", return_value=1020):
            main.resolve_delayed(self.store.collection("modeling_subgroups").document("team"))
            self.assertEqual(self.item["positions"], {key: 15 for key in "abc"})

    def test_aliases_change_by_problem_and_student_messages_hide_role(self):
        subgroup = {"id": "team", **self.item}
        self.assertNotEqual(main.aliases(subgroup, 0, "a")["a"], main.aliases(subgroup, 5, "a")["a"])
        message = main.public_message(subgroup, 6, {"sender_id": "peer_realistic", "peer_role": "realistic",
                             "kind": "participant", "text": "생각해 볼까?"}, "a", student_view=True)
        self.assertNotIn("peer_role", message)
        self.assertNotIn("kind", message)
        self.assertNotIn("sender_id", message)

    def test_export_creates_one_sheet_per_selected_pair(self):
        subgroup = {"id": "team", **self.item}
        with patch.object(main, "get_subgroup", return_value=subgroup), \
             patch.object(main, "modeling_logs", return_value={"logs": []}):
            response = main.export_modeling(main.ExportIn(subgroup_ids=["team"], problem_numbers=[1, 3]),
                                            {"id": "teacher", "role": "teacher", "group_ids": ["group"]})
        workbook = load_workbook(io.BytesIO(response.body))
        self.assertEqual(workbook.sheetnames, ["CODE1234_1번", "CODE1234_3번"])


if __name__ == "__main__":
    unittest.main()
