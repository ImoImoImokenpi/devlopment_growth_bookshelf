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
                {"condition": "no_facets", "batch_id": "B1", "isbn": "c", "same_author": False,
                 "same_ndc": False}]
        d = bibliographic_distance(recs)
        self.assertEqual((d["proposed"]["same_author_ratio"], d["proposed"]["same_ndc_ratio"]), (0.5, 1.0))
        o = condition_overlap(recs)
        self.assertEqual((o["baseline"]["mean_overlap"], o["no_facets"]["mean_overlap"],
                          o["no_content_check"]["mean_overlap"]), (0.5, 0.0, 0.0))
        t = turn_spread([{"session_id": "S", "isbns": ["x", "y"], "turns": 2},
                         {"session_id": "S", "isbns": ["z"], "turns": 0}])
        self.assertEqual((t["books"], t["max"], t["min"]), (3, 2, 0))

    def test_judgement_rows_hide_condition_and_shuffle(self):
        from scripts.export_judgement_csv import build_rows
        recs = [{"id": f"r{i}", "condition": c, "reason_text": f"理由{i}", "utterances": ["u"], "meanings": ["m"]}
                for i, c in enumerate(["proposed", "baseline", "no_facets", "no_content_check"] * 3)]
        judge, key = build_rows(recs, seed=1)
        self.assertEqual(len(judge), 12)
        self.assertTrue(all("condition" not in j for j in judge))
        self.assertNotEqual([k["recommendation_id"] for k in key], [r["id"] for r in recs])   # 順が変わる
        self.assertEqual(build_rows(recs, seed=1)[1], key)                                  # 同じ種なら同じ順
        by_id = {k["row_id"]: k for k in key}
        self.assertTrue(all(by_id[j["row_id"]]["recommendation_id"] for j in judge))


class MatchAndSensitivityTest(unittest.TestCase):
    def test_pass_rates_and_sensitivity(self):
        from scripts.recommendation_metrics import match_pass_rates, sensitivity_summary
        runs = [{"condition": "proposed", "trace": json.dumps({
                    "match": {"meaning_only": 10, "stage1_pass": 4, "stage2_judged": 4, "stage2_pass": 1},
                    "sensitivity": {"legacy": {"jaccard_top": 0.5, "kendall_tau_top": 0.2, "jaccard_picked": 1.0},
                                    "rrf": {"jaccard_top": 0.8, "kendall_tau_top": None, "jaccard_picked": 0.5}}})},
                {"condition": "proposed", "trace": {"match": {"meaning_only": 0, "stage1_pass": 0, "stage2_judged": 0,
                                                               "stage2_pass": 0},
                                                     "sensitivity": {"legacy": {"jaccard_top": 1.0, "kendall_tau_top": 0.6,
                                                                                "jaccard_picked": 1.0}}}},
                {"condition": "no_content_check", "trace": {"match": {"skipped": "no_content_check"}}}]
        m = match_pass_rates(runs)
        self.assertEqual((m["proposed"]["stage1_rate"], m["proposed"]["stage2_rate"]), (0.4, 0.25))
        self.assertNotIn("no_content_check", m)
        sen = sensitivity_summary(runs)
        self.assertEqual((sen["legacy"]["jaccard_top"], sen["legacy"]["kendall_tau_top"]), (0.75, 0.4))
        self.assertEqual(sen["rrf"]["jaccard_top"], 0.8)

    def test_theme_coverage(self):
        from scripts.recommendation_metrics import sensitivity_summary, theme_coverage
        runs = [{"condition": "proposed", "trace": {"theme_keys": ["T1", "T2", "T3", "T4"],
                                                    "chosen": [{"theme_key": "T1"}, {"theme_key": "T2"},
                                                               {"theme_key": "T2"}],
                                                    "sensitivity": {"no_theme_coverage": {"jaccard_picked": 0.5}}}},
                {"condition": "proposed", "trace": {"theme_keys": ["T1", "T2"],
                                                    "chosen": [{"theme_key": "T1"}, {"theme_key": "T2"}]}},
                {"condition": "proposed", "trace": {"theme_keys": ["T1"], "chosen": []}},     # 0冊の回は数えない
                {"condition": "baseline", "trace": {"chosen": [{"theme_key": None}]}}]
        got = theme_coverage(runs)
        self.assertEqual(got["proposed"], {"runs": 2, "themes_used_mean": 2.0, "themes_used_min": 2,
                                           "themes_used_max": 2, "covered_ratio_mean": 0.75})
        self.assertEqual(got["baseline"]["themes_used_mean"], 0.0)
        self.assertEqual(sensitivity_summary(runs)["no_theme_coverage"]["jaccard_picked"], 0.5)
