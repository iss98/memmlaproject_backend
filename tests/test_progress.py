import unittest

from app.progress import advance_progress


def group(stage):
    members = ["a", "b", "c"]
    return {"student_ids": members, "positions": {member: stage for member in members},
            "ready": {member: False for member in members}}


class ProgressTests(unittest.TestCase):
    def test_joint_phase_waits_for_all_three(self):
        item = group(0)
        for member in ("a", "b"):
            positions, ready, advanced = advance_progress(item, member, 0)
            self.assertFalse(advanced)
            self.assertEqual(positions, {"a": 0, "b": 0, "c": 0})
            item.update(positions=positions, ready=ready)
        positions, ready, advanced = advance_progress(item, "c", 0)
        self.assertTrue(advanced)
        self.assertEqual(positions, {"a": 1, "b": 1, "c": 1})
        self.assertFalse(any(ready.values()))

    def test_individual_phase_advances_only_that_student(self):
        positions, ready, advanced = advance_progress(group(5), "a", 5)
        self.assertTrue(advanced)
        self.assertEqual(positions, {"a": 6, "b": 5, "c": 5})
        self.assertFalse(ready["a"])

    def test_question_three_last_phase_regroups_students(self):
        item = group(14)
        for member in ("a", "b", "c"):
            positions, ready, advanced = advance_progress(item, member, 14)
            item.update(positions=positions, ready=ready)
        self.assertTrue(advanced)
        self.assertEqual(positions, {"a": 15, "b": 15, "c": 15})

    def test_final_joint_phase_finishes(self):
        item = group(19)
        for member in ("a", "b", "c"):
            positions, ready, _ = advance_progress(item, member, 19)
            item.update(positions=positions, ready=ready)
        self.assertEqual(positions, {"a": 20, "b": 20, "c": 20})

    def test_stale_stage_is_rejected(self):
        with self.assertRaises(ValueError):
            advance_progress(group(8), "a", 7)


if __name__ == "__main__":
    unittest.main()
