"""観点（graph/kg/facets.py。仕様 第4部 4.1）。LLM と Web NDL Authorities は偽物。"""
from graph.kg.facets import FacetGenerator

from .base import USER, isbn
from .test_recommender import FakeLLM, RecommenderTestBase


def lookup(label):
    return {"id": "s-change", "label": "転職"} if label == "転職" else None


class FacetTest(RecommenderTestBase):
    def gen(self, *outputs):
        self.llm = FakeLLM(*outputs)
        return FacetGenerator(self.repo, self.llm, lookup=lookup)

    def test_ungrounded_facets_and_unknown_subjects_are_dropped(self):
        m = self.evoc(1)
        out = self.gen({"facets": [
            {"label": "転職の迷い", "utterance_ids": ["U1"], "subjects": ["転職", "存在しない件名"],
             "terms": ["転職", "本", "再出発"]},
            {"label": "根拠のない観点", "utterance_ids": ["U9"], "subjects": [], "terms": ["旅"]},   # 入力にない発話
            {"label": "発話なし", "utterance_ids": [], "subjects": ["転職"], "terms": ["仕事"]},
        ]}).generate(m.id)
        self.assertEqual([f["label"] for f in out], ["転職の迷い"])
        facets = self.repo.facets_of(m.id)
        self.assertEqual(len(facets), 1)
        f = facets[0]
        self.assertEqual(f["utterance_ids"], ["UT1"])                       # U1 → 発話の本当の ID
        self.assertEqual([s["id"] for s in f["subjects"]], ["s-change"])   # 典拠にない件名は残らない
        self.assertEqual(sorted(f["terms"]), ["再出発", "転職"])           # 一般語は捨てる
        # LLM に発話を ID つきで渡し、起点の本の件名も渡す
        self.assertIn("[U1] 転職を考えていたときの支えだった", self.llm.calls[0])
        self.assertIn("職業", self.llm.calls[0])
        # 関係は confirmed: false
        row = self.q("MATCH (m:Meaning {id: $id})-[h:HAS_FACET]->(f)-[a:ALIGNED_WITH]->() "
                     "RETURN h.confirmed AS h, a.confirmed AS a", id=m.id)[0]
        self.assertEqual((row["h"], row["a"]), (False, False))
        # 前の版の (Meaning)-[:HAS_TERM] は作らない
        self.assertEqual(self.q("MATCH (:Meaning {id: $id})-[:HAS_TERM]->() RETURN count(*) AS n", id=m.id)[0]["n"], 0)

    def test_regenerate_invalidates_old_facets(self):
        m = self.evoc(1)
        g = self.gen({"facets": [{"label": "一回目", "utterance_ids": ["U1"], "subjects": [], "terms": ["転職"]}]})
        g.generate(m.id)
        g.llm.outputs = [{"facets": [{"label": "二回目", "utterance_ids": ["U1"], "subjects": [], "terms": ["仕事"]}]}]
        g.generate(m.id)
        self.assertEqual([f["label"] for f in self.repo.facets_of(m.id)], ["二回目"])
        self.assertEqual(self.q("MATCH (f:Facet) WHERE f.invalid_at IS NOT NULL RETURN count(f) AS n")[0]["n"], 1)

    def test_not_for_expectation_or_negative(self):
        from graph.kg.models import MeaningIn, ThemeIn
        neg = self.confirmed(MeaningIn(kind="evocation", polarity=-1, utterance_ids=["UT1"], book_isbns=[isbn(1)],
                                       themes=[ThemeIn(id="TN", label="苦手")]))
        g = self.gen({"facets": []})
        self.assertEqual(g.generate(neg.id), [])
        self.assertEqual(self.llm.calls, [])
        self.assertEqual(self.repo.meanings_without_facets(USER), [])     # 観点を作る対象でもない
