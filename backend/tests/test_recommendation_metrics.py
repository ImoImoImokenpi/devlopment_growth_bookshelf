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
