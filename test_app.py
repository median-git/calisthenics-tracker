import unittest
from app import calculate_skill_progress, compute_effective_score


class TestCalisthenicsLogic(unittest.TestCase):
    def test_mastered_always_100(self):
        self.assertEqual(calculate_skill_progress("Mastered", 1, 10, 1, 5), 100)

    def test_progression_only(self):
        # 3 of 5 completed = 60%
        self.assertEqual(calculate_skill_progress("Training", 0, None, 3, 5), 60)

    def test_pr_only(self):
        # 4 of 8 target = 50%
        self.assertEqual(calculate_skill_progress("Training", 4, 8, 0, 0), 50)

    def test_combined_progress_and_pr(self):
        # Stage ratio: 3/5 = 0.6 (weighted 60% = 0.36)
        # PR ratio: 4/8 = 0.5 (weighted 40% = 0.20)
        # Total = 56%
        self.assertEqual(calculate_skill_progress("Training", 4, 8, 3, 5), 56)

    def test_effective_score_weighted(self):
        self.assertEqual(compute_effective_score("weighted", 5, 20), 20.0)
        self.assertEqual(compute_effective_score("reps", 12, 0), 12.0)
        self.assertEqual(compute_effective_score("seconds", 45, 0), 45.0)


if __name__ == "__main__":
    unittest.main()
