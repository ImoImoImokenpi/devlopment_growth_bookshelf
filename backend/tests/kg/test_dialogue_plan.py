"""問いかけの対象（まとまり。graph/kg/dialogue_plan.py。仕様 第5部 5.2）。"""
from dataclasses import replace

from graph.kg.config import DialogueSettings
from graph.kg.dialogue_plan import find_target_clusters, split_row

from .base import USER, KgTestCase, book, isbn, person

A, B = person("作家A", "pa"), person("作家B", "pb")
S = DialogueSettings(cluster_size=4, explainable_threshold=3, max_turns_per_cluster=2, phase1_time_limit_min=25,
                     cherished_candidates=3, max_turns_phase2=3)


class SplitRowTest(KgTestCase):
    def test_split_with_small_tail_merged(self):
        self.assertEqual(split_row(list("abcdef"), 4), [list("abcdef")])        # 端数2冊 → 前に足す
        self.assertEqual(split_row(list("abcdefg"), 4), [list("abcd"), list("efg")])
        self.assertEqual(split_row(list("ab"), 4), [list("ab")])
        self.assertEqual(split_row([], 4), [])


class TargetClusterTest(KgTestCase):
    def setUp(self):
        super().setUp()
        # 1段目: 本1〜4（すべて作家A = 書誌で説明できる）、2段目: 本5〜8（作家ばらばら）
        books = [book(n, authors=[A]) for n in (1, 2, 3, 4)] + \
                [book(n, authors=[person(f"作家{n}", f"p{n}")]) for n in (5, 6, 7, 8)]
        self.setup_user_with_books(books)
        self.shelf([[1, 2, 3, 4], [5, 6, 7, 8]], 1)

    def test_explainable_cluster_is_skipped(self):
        got = find_target_clusters(self.repo, USER, S)
        by_first = {c["isbns"][0]: c for c in got}
        same_author = by_first[isbn(1)]
        self.assertEqual(same_author["isbns"], [isbn(n) for n in (1, 2, 3, 4)])
        self.assertEqual((same_author["explainability"], same_author["status"], same_author["order"]),
                         (3.0, "skipped", None))
        other = by_first[isbn(5)]
        self.assertEqual((other["explainability"], other["status"], other["order"]), (0.0, "pending", 0))
        # しきい値を上げれば、作家A のまとまりも問う（説明できる度合いの低い順）
        got = find_target_clusters(self.repo, USER, replace(S, explainable_threshold=10))
        self.assertEqual([c["isbns"][0] for c in got], [isbn(5), isbn(1)])

    def test_dormant_books_are_not_in_clusters(self):
        self.repo.set_ownership_states(USER, [{"isbn": isbn(8), "read_status": "unread", "read_status_at": None,
                                               "acquired_via": "recommendation"}])
        got = find_target_clusters(self.repo, USER, S)
        self.assertNotIn(isbn(8), [i for c in got for i in c["isbns"]])
