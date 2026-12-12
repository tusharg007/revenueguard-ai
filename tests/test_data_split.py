import unittest

from data.split_check import count_overlap, load_eval_batch, training_split


class DataSplitTests(unittest.TestCase):
    def test_no_evaluation_event_is_used_for_training_or_model_selection(self) -> None:
        fit_events, selection_events = training_split()
        self.assertEqual(count_overlap(fit_events + selection_events, load_eval_batch()), 0)

    def test_check_catches_the_shared_seed_that_caused_the_leak(self) -> None:
        fit_events, selection_events = training_split(seed=42)
        self.assertGreater(count_overlap(fit_events + selection_events, load_eval_batch()), 0)


if __name__ == "__main__":
    unittest.main()
