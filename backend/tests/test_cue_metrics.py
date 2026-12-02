"""きっかけの型ごとの集計（scripts/cue_metrics.py。仕様 第5部 5.6）。"""
import unittest

from scripts.cue_metrics import summarize


class CueMetricsTest(unittest.TestCase):
    def test_rates_by_type(self):
        rows = [
            {"cue_type": "outlier", "status": "answered", "turns": 2, "meanings": [
                {"kind": "evocation", "recommended": 1}, {"kind": "no_meaning", "recommended": 0}]},
            {"cue_type": "outlier", "status": "answered", "turns": 1, "meanings": []},
            {"cue_type": "author", "status": "answered", "turns": 1, "meanings": [
                {"kind": "arrangement", "recommended": 0}, {"kind": "group", "recommended": 0}]},
            {"cue_type": "author", "status": "skipped", "turns": 0, "meanings": []},
            {"cue_type": "genre", "status": "pending", "turns": 0, "meanings": []},
        ]
        out = summarize(rows)
        self.assertEqual((out["outlier"]["asked"], out["outlier"]["mean_turns"], out["outlier"]["meaning_rate"],
                          out["outlier"]["recommended_rate"]), (2, 1.5, 0.5, 1.0))
        self.assertEqual((out["author"]["skipped"], out["author"]["arrangement_rate"]), (1, 0.5))
        self.assertEqual((out["genre"]["cues"], out["genre"]["asked"], out["genre"]["meaning_rate"]), (1, 0, None))

    def test_books_closed_by_arrangement_only(self):
        """5.3 の 6・5.6: 並べ方の説明だけで閉じた本（arrangement の本で、ほかの意味づけに入らなかった本）を型ごとに数える。"""
        rows = [
            {"cue_type": "author", "status": "answered", "turns": 2, "focal_isbns": ["a", "b", "c"], "meanings": [
                {"kind": "arrangement", "books": ["a", "b", "c"], "recommended": 0},
                {"kind": "evocation", "books": ["b"], "recommended": 0}]},
            {"cue_type": "author", "status": "answered", "turns": 1, "focal_isbns": ["d"], "meanings": []},
        ]
        out = summarize(rows)["author"]
        self.assertEqual((out["arrangement_only_books"], out["arrangement_only_rate"]), (2, 0.5))
