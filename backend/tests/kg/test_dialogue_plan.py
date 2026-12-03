"""問いのきっかけと並び方の型（graph/kg/dialogue_plan.py。仕様 第5部 5.2）。
きっかけは空きで区切ったまとまり。7つの型（解釈用）・重なりの整理・全部の本に届ける・同じ一覧。"""
import unittest

from graph.kg.config import DialogueSettings
from graph.kg.dialogue_plan import (detect_cues, detect_patterns, find_cues, find_patterns, meaning_patterns,
                                    split_even)

from .base import USER, KgTestCase, book, isbn, person

S = DialogueSettings()


def shelf(*rows):
    return [{"isbn": i, "tier": t, "position": p} for t, row in enumerate(rows) for p, i in enumerate(row)]


def run(rows, ndc=None, authors=None, colors=None, explain=None, settings=S):
    ndc, authors = ndc or {}, authors or {}
    isbns = [i for r in rows for i in r]
    material = {i: {"ndc": ndc.get(i), "authors": authors.get(i, [])} for i in isbns}

    def ex(pairs):   # 説明できる得点: 同じ著者なら 3（本物は repository.pair_explainability）
        return [(explain or {}).get(p, 3.0 if set(authors.get(p[0], [])) & set(authors.get(p[1], [])) else 0.0)
                for p in pairs]

    return detect_patterns(shelf(*rows), material, ex, colors or {}, settings)


def brief(cues):
    return [(c["cue_type"], c["isbns"], c["focal_isbns"]) for c in cues]


class DetectCuesTest(unittest.TestCase):
    def test_outlier(self):
        # 料理・夜と霧・料理 → 浮いているもの（焦点は真ん中）。両端は全部の本に届けるため両隣と一緒に
        got = run([["c1", "y", "c2"]], ndc={"c1": "596", "y": "946", "c2": "596"})
        self.assertEqual(brief(got), [("outlier", ["c1", "y", "c2"], ["y"]),
                                      ("interest", ["c1", "y"], ["c1"]), ("interest", ["y", "c2"], ["c2"])])

    def test_transition(self):
        got = run([["a1", "a2", "b1", "b2"]], ndc={"a1": "913", "a2": "913", "b1": "289", "b2": "289"})
        self.assertEqual(brief(got)[0], ("transition", ["a2", "b1"], ["a2", "b1"]))
        self.assertNotIn("genre", [c["cue_type"] for c in got])        # 2冊ずつでは「ジャンル」にならない

    def test_genre_density_author_design(self):
        got = run([["g1", "g2", "g3"]], ndc={"g1": "913.6", "g2": "913.6", "g3": "913.6"},
                  settings=DialogueSettings(density_min_books=5))
        self.assertEqual(brief(got), [("genre", ["g1", "g2", "g3"], ["g1", "g2", "g3"])])
        got = run([["x1", "x2"]], authors={"x1": ["pa"], "x2": ["pa"]})
        self.assertEqual(brief(got), [("author", ["x1", "x2"], ["x1", "x2"])])
        lab = {"d1": [50, 10, 10], "d2": [52, 12, 8], "d3": [49, 9, 11]}
        got = run([["d1", "d2", "d3"]], colors=lab)
        self.assertEqual(brief(got), [("design", ["d1", "d2", "d3"], ["d1", "d2", "d3"])])   # 興味より具体的
        books = [f"n{k}" for k in range(10)]
        got = run([books[:5], books[5:]], ndc={b: ("913" if k % 2 == 0 else str(100 + k)) for k, b in enumerate(books)})
        dens = [c for c in got if c["cue_type"] == "density"]
        self.assertEqual(brief(dens), [("density", ["n0", "n2", "n4", "n6", "n8"], ["n0", "n2", "n4", "n6", "n8"])])

    def test_interest_split_evenly_and_every_book_is_focal(self):
        row = [f"b{k}" for k in range(7)]
        got = run([row, ["z"]])
        self.assertEqual(brief(got)[:2], [("interest", row[:4], row[:4]), ("interest", row[4:], row[4:])])
        self.assertEqual(split_even(list("abcdefghijk"), 5), [list("abcd"), list("efgh"), list("ijk")])
        self.assertEqual({i for c in got for i in c["focal_isbns"]}, set(row) | {"z"})
        self.assertEqual(brief(got)[-1], ("interest", ["z"], ["z"]))   # 1冊だけの段

    def test_overlap_keeps_most_specific(self):
        # 著者でそろえた並び（x1〜x3）と、色の近い並び（x1〜x3）が同じ焦点 → デザインの方が具体的
        lab = {"x1": [50, 0, 0], "x2": [51, 0, 0], "x3": [50, 1, 0]}
        # 説明できる得点を 0 にすると、つながらない＋色が近い → design。著者のきっかけは重なりで外れる
        got = run([["x1", "x2", "x3"]], authors={k: ["pa"] for k in lab}, colors=lab,
                  explain={("x1", "x2"): 0.0, ("x2", "x3"): 0.0, ("x1", "x3"): 0.0})
        self.assertEqual([c["cue_type"] for c in got], ["design"])

    def test_gap_breaks_the_row(self):
        # 同じ段でも、隣り合っていない（空きマスを挟む）ところで並びが切れる。切れた両側は別の並び
        got = run([["a", "b", "c", "d"]], ndc={k: "913" for k in "abcd"})
        self.assertIn(("genre", list("abcd"), list("abcd")), brief(got))   # 続いていれば4冊で1つのジャンル
        got = detect_patterns(shelf(["a", "b", "c", "d"]), {k: {"ndc": "913", "authors": []} for k in "abcd"},
                              lambda pairs: [0.0] * len(pairs), {}, S, adjacent=[["a", "b"], ["c", "d"]])
        self.assertNotIn("genre", [c["cue_type"] for c in got])        # 2冊ずつでは「ジャンル」にならない
        # b と c を1つの並びとして聞かない（本の密度は、離れた本もまとめる型なので別）
        self.assertTrue(all(not ({"b", "c"} <= set(c["isbns"])) for c in got if c["cue_type"] != "density"))

    def test_same_list_every_time_and_order(self):
        rows = [["c1", "y", "c2", "p", "q"], ["a1", "a2", "b1", "b2"]]
        ndc = {"c1": "596", "y": "946", "c2": "596", "a1": "913", "a2": "913", "b1": "289", "b2": "289"}
        first, second = run(rows, ndc=ndc), run(rows, ndc=ndc)
        self.assertEqual(brief(first), brief(second))
        self.assertEqual([c["priority"] for c in first], sorted(c["priority"] for c in first))


class FindCuesTest(KgTestCase):
    def setUp(self):
        super().setUp()
        A = person("作家A", "pa")
        books = [book(n, authors=[A]) for n in (1, 2)] + [book(n, authors=[person(f"作家{n}", f"p{n}")]) for n in (3, 4, 5)]
        self.setup_user_with_books(books)
        self.shelf([[1, 2, 3], [4, 5]], 1)

    def test_empty_cell_from_graph(self):
        # 2段目の本4と本5のあいだに空きマス → 隣り合わない（ADJACENT_TO がない）ので、同じ並びにしない
        self.shelf([[1, 2, 3], [4, None, 5]], 2)
        self.assertNotIn(sorted([isbn(4), isbn(5)]), self.repo.shelf_adjacency(USER))
        got = find_cues(self.repo, USER, S)
        self.assertTrue(all(not ({isbn(4), isbn(5)} <= set(c["isbns"])) for c in got if c["cue_type"] != "density"))
        self.assertEqual({i for c in got for i in c["focal_isbns"]}, {isbn(n) for n in range(1, 6)})

    def test_clusters_are_the_cues(self):
        """きっかけは、空きで区切ったまとまり（なければ段まるごと。冊数で分けない）。"""
        got = find_cues(self.repo, USER, S)
        self.assertEqual(brief(got), [("cluster", [isbn(1), isbn(2), isbn(3)], [isbn(1), isbn(2), isbn(3)]),
                                      ("cluster", [isbn(4), isbn(5)], [isbn(4), isbn(5)])])
        self.shelf([[1, 2, 3], [4, None, 5]], 2)
        self.assertEqual([c["isbns"] for c in find_cues(self.repo, USER, S)],
                         [[isbn(1), isbn(2), isbn(3)], [isbn(4)], [isbn(5)]])
        many = detect_cues(shelf([f"b{n}" for n in range(12)]))
        self.assertEqual(len(many), 1)
        self.assertEqual(len(many[0]["isbns"]), 12)

    def test_meaning_patterns(self):
        pats = [{"cue_type": "author", "focal_isbns": ["a", "b"]}, {"cue_type": "genre", "focal_isbns": ["c", "d", "e"]},
                {"cue_type": "outlier", "focal_isbns": ["x"]}]
        got = meaning_patterns(pats, {"m1": {"a", "b", "c", "d"}, "m2": {"a"}, "m3": {"x", "y"}})
        self.assertEqual(got, {"m1": ["genre", "author"], "m3": ["outlier"]})   # m2 は著者の型の半分しか入らない

    def test_from_graph_and_dormant_books_left_out(self):
        got = find_patterns(self.repo, USER, S)
        self.assertIn(("author", [isbn(1), isbn(2)], [isbn(1), isbn(2)]), brief(got))
        # 2→3 の興味のきっかけは、焦点が著者のきっかけと半分重なるので外れ、本3は両隣と一緒に足される
        self.assertIn(("interest", [isbn(2), isbn(3)], [isbn(3)]), brief(got))
        self.assertEqual({i for c in got for i in c["focal_isbns"]}, {isbn(n) for n in range(1, 6)})
        self.repo.set_ownership_states(USER, [{"isbn": isbn(5), "read_status": "unread", "read_status_at": None,
                                               "acquired_via": "recommendation"}])
        self.assertNotIn(isbn(5), [i for c in find_cues(self.repo, USER, S) for i in c["isbns"]])
