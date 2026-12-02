import unittest
from unittest.mock import Mock, patch

from app.main import modeling_state


class ModelingSetTests(unittest.TestCase):
    @patch("app.main.get_subgroup")
    @patch("app.main.db")
    def test_student_receives_phases_in_selected_problem_order(self, db, get_subgroup):
        get_subgroup.return_value = {
            "set_id": "set-1", "positions": {"student-1": 20}, "ready": {"student-1": False}
        }
        study_set = Mock(exists=True, id="set-1")
        study_set.to_dict.return_value = {
            "name": "세트 A", "problem_ids": ["problem-b", "problem-a", "problem-c", "problem-d"]
        }
        set_collection = Mock()
        set_collection.document.return_value.get.return_value = study_set

        problem_refs = {}
        for name in ("a", "b", "c", "d"):
            problem = Mock(exists=True)
            problem.get.return_value = [{"stem": f"{name}-{phase}", "image_url": ""} for phase in range(5)]
            problem_refs[f"problem-{name}"] = Mock()
            problem_refs[f"problem-{name}"].get.return_value = problem
        problem_collection = Mock()
        problem_collection.document.side_effect = lambda problem_id: problem_refs[problem_id]
        db.return_value.collection.side_effect = lambda name: {
            "modeling_sets": set_collection, "modeling_problems": problem_collection
        }[name]

        result = modeling_state("subgroup-1", {"id": "student-1", "role": "student"})

        self.assertEqual(len(result["study_set"]["phases"]), 20)
        self.assertEqual([phase["stem"] for phase in result["study_set"]["phases"][::5]],
                         ["b-0", "a-0", "c-0", "d-0"])


if __name__ == "__main__":
    unittest.main()
