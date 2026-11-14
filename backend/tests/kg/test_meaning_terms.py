"""意味づけの中身からの件名・検索語（graph/kg/meaning_terms.py。改訂版 4.1）。NDL と LLM は偽物。"""
from unittest import mock

from graph.kg.meaning_service import MeaningService
from graph.kg.meaning_terms import MeaningTermEnricher
from graph.kg.models import MeaningIn, SubjectIn, ThemeIn

from .base import USER, isbn
from .test_recommender import SETTINGS, FakeLLM, RecommenderTestBase

NDLSH = {"転職": {"id": "01059266", "label": "転職"}}


class MeaningTermsTest(RecommenderTestBase):
    def enricher(self, out):
        self.llm = FakeLLM(out)
        return MeaningTermEnricher(self.repo, self.llm, lookup=lambda w: NDLSH.get(w), settings=SETTINGS)

    def test_subjects_exact_match_and_terms_filtered(self):
        m = self.evoc(1)
        got = self.enricher({"subjects": ["転職", "青春ドラマ", "転職"],
                             "terms": ["本", "転職", "再出発", "x", "「友情」", "a", "b", "c", "d"]}).enrich(m.id)
        self.assertEqual([s["id"] for s in got["subjects"]], ["01059266"])       # 見出し語が完全一致したものだけ
        self.assertEqual(got["terms"], ["転職", "再出発", "友情"])               # 1文字・どの本にもある語は捨てる
        links = self.repo.inferred_links(m.id)
        self.assertEqual(links["subjects"], [{"id": "01059266", "label": "転職", "source": "llm", "confirmed": False}])
        self.assertEqual(sorted(links["terms"]), ["再出発", "友情", "転職"])
        rel = self.q("MATCH (:Meaning {id: $id})-[h:HAS_TERM]->() RETURN DISTINCT h.confirmed AS c", id=m.id)
        self.assertEqual(rel, [{"c": False}])
        # LLM には理由の文・テーマ・発話を渡す
        self.assertIn("転職の時期を思い出す", self.llm.calls[0])
        self.assertIn("転職を考えていたときの支えだった", self.llm.calls[0])

    def test_not_for_negative_or_expectation(self):
        neg = self.confirmed(MeaningIn(kind="evocation", utterance_ids=["UT1"], book_isbns=[isbn(2)], polarity=-1,
                                       themes=[ThemeIn(id="TN", label="苦手")]))
        e = self.enricher({"subjects": ["転職"], "terms": ["転職"]})
        self.assertEqual(e.enrich(neg.id), {"subjects": [], "terms": []})
        self.assertEqual(self.llm.calls, [])   # LLM を呼ばない

    def test_embedding_alignment_is_confirmed(self):
        self.repo.upsert_book(self.book_with_subject())
        m = self.evoc(1)
        self.repo.attach_theme(m.id, "subject", key="s-work")
        self.assertEqual(self.repo.inferred_links(m.id)["subjects"][0]["source"], "embedding")
        self.assertTrue(self.repo.inferred_links(m.id)["subjects"][0]["confirmed"])

    @staticmethod
    def book_with_subject():
        from .base import book
        return book(9, subjects=[SubjectIn(label="職業", ndl_auth_id="s-work")])

    def test_service_calls_enricher_after_confirm(self):
        seen = []
        svc = MeaningService(self.repo, FakeLLM({}), embedder=mock.Mock(), term_enricher=seen.append)
        m = self.evoc(1)
        svc._on_confirmed(self.repo.get_meaning(m.id))
        self.assertEqual([x.id for x in seen], [m.id])
