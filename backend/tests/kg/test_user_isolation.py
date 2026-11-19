"""利用者をまたがない: 同じ本・同じ書誌ノードを持っていても、ほかの人の意味づけ・テーマ・並びはたどらない。

本と書誌ノード（著者・件名・分類）は全員で共有する。意味づけとテーマは、その対話をした人のもの。
推薦の経路・強さ・根拠、拡張の提案の隣の本に、ほかの人のものが混ざらないことを確かめる。
"""
from graph.kg.errors import ForeignThemeError, GroundingError
from graph.kg.models import MeaningIn, RecommendationIn, ShelfStateIn, ThemeIn
from graph.kg.recommender import RecommendError

from .base import SHELF, USER, at, book, isbn
from .test_recommender import SETTINGS, A, B, FakeLLM, FakeSearch, RecommenderTestBase, nb

OTHER, OTHER_SHELF = "U2", "SH2"


class UserIsolationTest(RecommenderTestBase):
    def setUp(self):
        super().setUp()   # U1: 本1〜4 を所持、対話 S1（UT1〜UT3）
        # U2 も同じ本1・本2 と、本5 を持ち、自分の対話をしている
        self.repo.upsert_book(book(5, authors=[B]))
        self.repo.upsert_user(OTHER, "proposed")
        self.repo.upsert_shelf(OTHER, OTHER_SHELF, "本棚")
        for n in (1, 2, 5):
            self.repo.add_ownership(OTHER, isbn(n), since=at(0))
        s = self.repo.create_session(OTHER, session_id="S9", started_at=at(10))
        self.repo.add_utterance(s.id, "user", "ほかの人の話", utterance_id="OT1", created_at=at(11))

    def other_meaning(self, m: MeaningIn):
        out = self.repo.create_meaning(OTHER, m, at=at(20))
        return self.repo.confirm_meaning(out.id, at=at(21))

    def other_has_strong_meanings(self):
        """U2 が、共有の本1 に強い意味づけ・本1 と本2 のつながり・価値観を持っている。"""
        self.other_meaning(MeaningIn(kind="evocation", utterance_ids=["OT1"], book_isbns=[isbn(1)], confidence=0.99,
                                     themes=[ThemeIn(id="TH9", label="ほかの人のテーマ")]))
        self.other_meaning(MeaningIn(kind="value", utterance_ids=["OT1"], confidence=0.99,
                                     themes=[ThemeIn(id="TH9", label="ほかの人のテーマ")]))
        self.other_meaning(MeaningIn(kind="connection", utterance_ids=["OT1"], book_isbns=[isbn(1), isbn(2)],
                                     confidence=0.99, reason_text="ほかの人のつながり"))

    def test_no_own_meaning_means_no_seeds_even_if_others_have(self):
        self.other_has_strong_meanings()
        with self.assertRaises(RecommendError):
            self.rec(FakeSearch({})).generate_candidates(USER)
        self.assertEqual(self.repo.recommend_meaning_seeds(USER), [])

    def test_paths_and_strength_use_only_own_meanings(self):
        own = self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])], ("Person", "作家B"): [nb(2, authors=[B])]})
        before = self.rec(search).generate_candidates(USER)
        strength_before = before[0].paths[0].strength

        self.other_has_strong_meanings()
        mine = {m.id for m in self.repo.list_meanings(user_id=USER)}
        seeds = self.repo.recommend_meaning_seeds(USER)
        self.assertEqual({r["meaning_id"] for r in seeds}, {own.id})
        self.assertTrue(all(m["id"] in mine for r in seeds for m in r["theme_meanings"]))

        trace: dict = {}
        after = self.rec(search).generate_candidates(USER, trace=trace)
        self.assertEqual([c.isbn for c in after], [nb(1).isbn])          # ほかの人のつながり（本1-本2）からは探さない
        self.assertEqual(after[0].paths[0].strength, strength_before)    # ほかの人の確信度・価値観は強さに入らない
        for c in after:
            for p in c.paths:
                self.assertTrue(set(p.meaning_ids) <= mine)
                self.assertFalse(any(n == "Theme:TH9" or n.startswith(f"User:{OTHER}") for n in p.nodes))
        self.assertNotIn("Theme:TH9", trace["labels"])

    def test_llm_sees_and_saves_only_own_meanings(self):
        own = self.evoc(1)
        self.other_has_strong_meanings()
        other_ids = {m.id for m in self.repo.list_meanings(user_id=OTHER)}
        llm = FakeLLM({"link_type": "bibliographic", "grounding_relation_ids": sorted(other_ids)[:1],
                       "quote_id": "x", "reason": "『本1』を{quote}と話していました。"})
        got = self.rec(FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]}), llm).recommend(USER)
        self.assertEqual(got, [])   # ほかの人の意味づけを根拠にした推薦は捨てる
        sent = {r["relation_id"] for call in llm.calls if isinstance(call, dict) for r in call.get("relations", [])}
        self.assertIn(own.id, sent)
        self.assertFalse(sent & other_ids)   # LLM にもほかの人の意味づけを渡さない
        quotes = {q["id"] for call in llm.calls if isinstance(call, dict) for q in call.get("quotes", [])}
        self.assertTrue(all(q.startswith("UT") for q in quotes))   # 引用の候補も本人の発話だけ
        with self.assertRaises(GroundingError):
            self.repo.save_recommendation(RecommendationIn(user_id=USER, isbn=isbn(2), rank=1, score=1,
                                                           reason_text="r", meaning_ids=sorted(other_ids)[:1]))

    def test_theme_cannot_be_shared_between_users(self):
        self.evoc(1)   # U1 のテーマ TH1
        with self.assertRaises(ForeignThemeError):
            self.repo.create_meaning(OTHER, MeaningIn(kind="evocation", utterance_ids=["OT1"], book_isbns=[isbn(1)],
                                                      themes=[ThemeIn(id="TH1", label="転職の時期")]))
        m = self.repo.create_meaning(OTHER, MeaningIn(kind="evocation", utterance_ids=["OT1"], book_isbns=[isbn(1)],
                                                      themes=[ThemeIn(id="TH9", label="x")]))
        with self.assertRaises(ForeignThemeError):
            self.repo.attach_theme(m.id, "existing", key="TH1")
        self.assertEqual(self.count("MATCH (:Theme {id: 'TH1'})<-[:EXPRESSES]-(m:Meaning) RETURN count(m) AS c"), 1)

    def test_extension_neighbors_only_from_own_shelf(self):
        self.shelf([[1, 2]], 1)   # U1 の本棚: 本1 の隣は本2
        self.repo.update_shelf_state(ShelfStateIn(user_id=OTHER, shelf_id=OTHER_SHELF, tiers=[[isbn(1), isbn(5)]],
                                                  at=at(1)))   # U2 の本棚: 本1 の隣は本5
        m = self.evoc(1)
        self.assertEqual(self.repo.extension_context(m.id)["neighbors"], [isbn(2)])


__all__ = ["UserIsolationTest", "SETTINGS", "SHELF"]
