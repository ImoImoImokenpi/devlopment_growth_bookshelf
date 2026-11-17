"""評価用の集計（scripts/recommendation_metrics.py。第4部 改訂版 4.8）。データベースは使わない。"""
import json
import unittest
from datetime import datetime, timezone

from scripts.recommendation_metrics import summarize

T = lambda d: datetime(2026, 11, d, tzinfo=timezone.utc)  # noqa: E731


class SummarizeTest(unittest.TestCase):
    def test_metrics_by_condition_within_period(self):
        runs = [
            {"user_id": "P", "condition": "proposed", "created_at": T(1), "recommendations": 3},   # 練習（開始前）
            {"user_id": "P", "condition": "proposed", "created_at": T(5), "recommendations": 3},
            {"user_id": "P", "condition": "proposed", "created_at": T(6), "recommendations": 0},
            {"user_id": "B", "condition": "baseline", "created_at": T(5), "recommendations": 2},
        ]
        meaning = json.dumps([{"kind": "meaning"}, {"kind": "bib"}])
        bib = json.dumps([{"kind": "bib"}])
        recs = [
            {"user_id": "P", "condition": "proposed", "created_at": T(5), "link_type": "content", "paths": meaning},
            {"user_id": "P", "condition": "proposed", "created_at": T(5), "link_type": "bibliographic", "paths": bib},
            {"user_id": "P", "condition": "proposed", "created_at": T(5), "link_type": "bibliographic", "paths": bib},
            {"user_id": "B", "condition": "baseline", "created_at": T(5), "link_type": "bibliographic", "paths": bib},
            {"user_id": "B", "condition": "baseline", "created_at": T(5), "link_type": "bibliographic", "paths": bib},
        ]
        rejections = [{"user_id": "P", "condition": "proposed", "created_at": T(5), "check": c}
                      for c in ("quote_not_in_utterance", "quote_not_in_utterance", "author_overlap")]
        acquired = [{"user_id": "P", "isbn": "x"}, {"user_id": "P", "isbn": "y"}, {"user_id": "B", "isbn": "z"}]
        logs = [{"user_id": "P", "isbn": "x", "after": "read", "at": T(8)},
                {"user_id": "P", "isbn": "y", "after": "read", "at": T(1)},     # 開始前に読んだ
                {"user_id": "B", "isbn": "z", "after": "unread", "at": T(8)}]
        got = summarize(runs, recs, rejections, acquired, logs, {"P": T(3), "B": None})
        p, b = got["proposed"], got["baseline"]
        self.assertEqual((p["runs"], p["recommendations"], p["recommendations_per_run"], p["runs_with_zero"]),
                         (2, 3, 1.5, 1))
        self.assertEqual(p["rejections"], {"quote_not_in_utterance": 2, "author_overlap": 1})
        self.assertEqual((p["with_meaning_path"], p["meaning_path_ratio"]), (1, 0.333))
        self.assertEqual(p["link_type"], {"content": 1, "bibliographic": 2})
        self.assertEqual((p["acquired"], p["read_in_period"], p["read_ratio"]), (2, 1, 0.5))
        self.assertEqual((b["meaning_path_ratio"], b["read_ratio"]), (0.0, 0.0))


if __name__ == "__main__":
    unittest.main()


class ExtraMetricsTest(unittest.TestCase):
    def test_distance_overlap_and_turns(self):
        from scripts.recommendation_metrics import bibliographic_distance, condition_overlap, turn_spread
        recs = [{"condition": "proposed", "batch_id": "B1", "isbn": "a", "same_author": True, "same_ndc": True},
                {"condition": "proposed", "batch_id": "B1", "isbn": "b", "same_author": False, "same_ndc": True},
                {"condition": "baseline", "batch_id": "B1", "isbn": "a", "same_author": True, "same_ndc": False},
                {"condition": "no_meaning_paths", "batch_id": "B1", "isbn": "c", "same_author": False,
                 "same_ndc": False}]
        d = bibliographic_distance(recs)
        self.assertEqual((d["proposed"]["same_author_ratio"], d["proposed"]["same_ndc_ratio"]), (0.5, 1.0))
        o = condition_overlap(recs)
        self.assertEqual((o["baseline"]["mean_overlap"], o["no_meaning_paths"]["mean_overlap"],
                          o["no_content_check"]["mean_overlap"]), (0.5, 0.0, 0.0))
        t = turn_spread([{"session_id": "S", "isbns": ["x", "y"], "turns": 2},
                         {"session_id": "S", "isbns": ["z"], "turns": 0}])
        self.assertEqual((t["books"], t["max"], t["min"]), (3, 2, 0))

    def test_judgement_rows_hide_condition_and_shuffle(self):
        from scripts.export_judgement_csv import build_rows
        recs = [{"id": f"r{i}", "condition": c, "reason_text": f"理由{i}", "utterances": ["u"], "meanings": ["m"]}
                for i, c in enumerate(["proposed", "baseline", "no_meaning_paths", "no_content_check"] * 3)]
        judge, key = build_rows(recs, seed=1)
        self.assertEqual(len(judge), 12)
        self.assertTrue(all("condition" not in j for j in judge))
        self.assertNotEqual([k["recommendation_id"] for k in key], [r["id"] for r in recs])   # 順が変わる
        self.assertEqual(build_rows(recs, seed=1)[1], key)                                  # 同じ種なら同じ順
        by_id = {k["row_id"]: k for k in key}
        self.assertTrue(all(by_id[j["row_id"]]["recommendation_id"] for j in judge))
