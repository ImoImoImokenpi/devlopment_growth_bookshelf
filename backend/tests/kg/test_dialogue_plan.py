"""問いかけの対象（まとまり。graph/kg/dialogue_plan.py。仕様 第5部 5.2）。違和感のあるところから聞く。"""
from graph.kg.config import DialogueSettings
from graph.kg.dialogue_plan import find_gaps, find_target_clusters, split_row
from graph.kg.models import MeaningIn

from .base import USER, KgTestCase, at, book, isbn, person

A, B = person("作家A", "pa"), person("作家B", "pb")
S = DialogueSettings(cluster_size=4, min_bare_run=3, max_turns_per_cluster=2, phase1_time_limit_min=None,
                     cherished_candidates=3, max_turns_phase2=3)


def pos(rows):
    return [{"isbn": i, "tier": t, "position": p} for t, row in enumerate(rows) for p, i in enumerate(row)]


class SplitRowTest(KgTestCase):
    def test_split_with_small_tail_merged(self):
        self.assertEqual(split_row(list("abcdef"), 4), [list("abcdef")])        # 端数2冊 → 前に足す
        self.assertEqual(split_row(list("abcdefg"), 4), [list("abcd"), list("efg")])
        self.assertEqual(split_row(list("ab"), 4), [list("ab")])
        self.assertEqual(split_row([], 4), [])


class FindGapsTest(KgTestCase):
    def test_kinds_in_turn_and_top_left_first(self):
        books = pos([["a", "b", "c"], ["d", "e", "f"]])
        mat = {
            "a": {"authors": [{"key": "pa", "name": "作家A"}], "ndc": "913", "meanings": [{"id": "M1", "label": "旅"}]},
            "b": {"authors": [], "ndc": "289", "meanings": [{"id": "M2", "label": "x"}]},
            "c": {"authors": [], "ndc": "289", "meanings": [{"id": "M2", "label": "x"}]},
            "d": {"authors": [], "ndc": None, "meanings": []},
            "e": {"authors": [{"key": "pa", "name": "作家A"}], "ndc": None, "meanings": [{"id": "M1", "label": "旅"}]},
            "f": {"authors": [], "ndc": None, "meanings": []},
        }
        got = find_gaps(books, mat, S)
        self.assertEqual([(g["reason"], g["isbns"]) for g in got],
                         [("same_meaning", ["a", "e"]), ("ndc_differs", ["a", "b"])])
        # 同じ著者（a・e）は、同じ意味づけのまとまりで聞く本だけなので作らない。M2 は同じ段なので違和感にならない
        self.assertEqual(got[0]["label"], "旅")

    def test_same_author_takes_all_spread_books_up_to_cluster_size(self):
        books = pos([["a", "b", "c"], ["d", "e"], ["f", "g", "h"]])
        au = {"authors": [{"key": "pa", "name": "作家A"}], "ndc": None, "meanings": []}
        none = {"authors": [], "ndc": None, "meanings": []}
        mat = {i: (au if i in "acdf" else none) for i in "abcdefgh"}
        got = find_gaps(books, mat, S)
        self.assertEqual([(g["reason"], g["isbns"]) for g in got], [("same_author", ["a", "c", "d", "f"])])
        for i in "bgh":
            mat[i] = au                                   # 7冊 → 各段の先頭を先に、4冊まで
        got = find_gaps(books, mat, S)
        self.assertEqual(got[0]["isbns"], ["a", "b", "d", "f"])

    def test_bare_run_split_by_cluster_size(self):
        books = pos([["a", "b", "c", "d", "e", "f", "g"], ["h", "i"]])
        mat = {i: {"authors": [], "ndc": None, "meanings": []} for i in "abcdefghi"}
        self.assertEqual(find_gaps(books, mat, S), [])     # 意味づけが1つもない本棚（実験の始まり）では探さない
        mat["h"]["meanings"] = [{"id": "M1", "label": "x"}]
        got = find_gaps(books, mat, S)
        self.assertEqual([g["isbns"] for g in got], [list("abcd"), list("efg")])   # 2冊の段は続きにならない


class TargetClusterTest(KgTestCase):
    def setUp(self):
        super().setUp()
        # 1段目: 本1〜4（作家A）、2段目: 本5〜7（ばらばら）と本8（作家A）
        books = [book(n, authors=[A]) for n in (1, 2, 3, 4)] + \
                [book(n, authors=[person(f"作家{n}", f"p{n}")]) for n in (5, 6, 7)] + [book(8, authors=[A])]
        self.setup_user_with_books(books)
        self.shelf([[1, 2, 3, 4], [5, 6, 7, 8]], 1)

    def test_gaps_first_then_rest_without_skipping(self):
        got = find_target_clusters(self.repo, USER, S)
        # 意味づけのない本棚（実験の対話の始まり）: 同じ著者なのに別の段 → 残りを段ごとに、説明できる度合いの低い順
        self.assertEqual([(c["reason"], c["isbns"]) for c in got],
                         [("same_author", [isbn(1), isbn(2), isbn(3), isbn(8)]),   # 別の段に分かれた作家A（4冊まで）
                          (None, [isbn(4)]),                     # 残りは段ごと（1冊でも）
                          (None, [isbn(n) for n in (5, 6, 7)])])
        self.assertIn("同じ著者（作家A）", got[0]["note"])
        # すべての本がどれかのまとまりに入り、書誌で説明できるまとまりも外さない
        self.assertEqual({i for c in got for i in c["isbns"]}, {isbn(n) for n in range(1, 9)})
        self.assertTrue(all(c["status"] == "pending" for c in got))
        self.assertEqual([c["order"] for c in got], list(range(len(got))))

    def test_meaning_gap_and_reason_saved(self):
        s = self.repo.create_session(USER, session_id="S1", started_at=at(2))
        u = self.repo.add_utterance(s.id, "user", "旅の本です", created_at=at(3))
        m = self.repo.create_meaning(USER, MeaningIn(kind="group", utterance_ids=[u.id], book_isbns=[isbn(2), isbn(6)],
                                                     theme_label="旅"), at=at(3))
        self.repo.confirm_meaning(m.id, at=at(3))
        got = find_target_clusters(self.repo, USER, S)
        self.assertEqual((got[0]["reason"], got[0]["isbns"]), ("same_meaning", [isbn(2), isbn(6)]))
        self.repo.create_target_clusters(s.id, got)
        saved = self.repo.target_clusters(s.id)[0]
        self.assertEqual((saved.reason, saved.isbns), ("same_meaning", [isbn(2), isbn(6)]))
        self.assertIn("旅", saved.note)

    def test_dormant_books_are_not_in_clusters(self):
        self.repo.set_ownership_states(USER, [{"isbn": isbn(8), "read_status": "unread", "read_status_at": None,
                                               "acquired_via": "recommendation"}])
        got = find_target_clusters(self.repo, USER, S)
        self.assertNotIn(isbn(8), [i for c in got for i in c["isbns"]])
