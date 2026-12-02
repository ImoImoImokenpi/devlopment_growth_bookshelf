"""本番の設定値（backend/config/meaning.json）で意味づけの反映を動かす（docs/育つ本棚_実装定義.md 3.4）。

ほかのテストとシナリオは仕様の値（graph/kg/scenario.py の scenario_settings）で動くので、ここでは設定ファイルの
閾値そのものが、テーマの統合と拡張の提案で効いていることを確かめる。埋め込みのモデルや閾値を変えたら、
同じ15組で測り直して、このテストの境目の値も合わせ直す。
"""
import math

from graph.kg import scenario as sc
from graph.kg.config import load_meaning_settings
from graph.kg.meaning_service import MeaningService
from graph.kg.models import BookIn, MeaningIn, SubjectIn

from .base import KgTestCase

B = sc.BOOKS


def mix(base: list[float], c: float, axis: int) -> list[float]:
    """base とのコサインがちょうど c になるベクトル（base と直交する axis の方向を足す）。"""
    v = [c * x for x in base]
    v[axis] += math.sqrt(1 - c * c)
    return v


class MeaningConfigTest(KgTestCase):
    def setUp(self):
        super().setUp()
        self.s = load_meaning_settings()   # 本番の設定ファイル
        self.emb = sc.scenario_embedder()
        self.svc = MeaningService(self.repo, sc.ScenarioLLM(), self.emb, settings=self.s)
        self.sid = sc.build(self.repo, self.svc)
        self.repo.upsert_book(BookIn(isbn=B["広辞苑"], title="広辞苑",
                                     subjects=[SubjectIn(label="紀行", ndl_auth_id="ndlsh-kikou")]))
        self.n = 0

    def confirm_label(self, label: str, vec: list[float]):
        self.emb.vectors[label] = vec
        self.n += 1
        u = self.repo.add_utterance(self.sid, "user", f"{label}の本", utterance_id=f"UT-CFG-{self.n}")
        m = self.repo.create_meaning(sc.USER, MeaningIn(kind="evocation", book_isbns=[B["広辞苑"]],
                                                        utterance_ids=[u.id], theme_label=label,
                                                        theme_kind="emotion", reason_text=label))
        self.svc.confirm(m.id, checks={B["広辞苑"]: True})
        return m.id

    def integration(self):
        return self.q("MATCH (e:MeaningEvent {action: 'theme_integration'}) RETURN e.result AS r ORDER BY e.at DESC "
                      "LIMIT 1")[0]["r"]

    def test_theme_merge_threshold(self):
        prior = self.emb.vectors["しんどいときに読む"]
        t = self.s.theme_merge_threshold
        self.confirm_label("しんどい日の本", mix(prior, t + 0.02, 20))
        self.assertEqual(self.integration(), "existing_theme")
        self.confirm_label("つらい日の本", mix(prior, t - 0.02, 21))
        self.assertEqual(self.integration(), "new")

    def test_subject_align_threshold(self):
        kikou = self.emb.vectors["紀行"]
        t = self.s.subject_align_threshold
        mid = self.confirm_label("紀行もの", mix(kikou, min(0.999, t + 0.02), 22))
        self.assertEqual(self.integration(), "subject_embedding")
        rel = self.q("MATCH (:Meaning {id: $id})-[a:ALIGNED_WITH]->(:Subject {ndl_auth_id: 'ndlsh-kikou'}) "
                     "RETURN a.source AS s, a.score AS score", id=mid)[0]
        self.assertEqual(rel["s"], "embedding")
        self.assertGreaterEqual(rel["score"], t)
        self.confirm_label("旅の記録", mix(kikou, t - 0.05, 23))
        self.assertNotIn(self.integration(), ("subject_embedding", "subject_exact"))

    def test_extension_threshold(self):
        x = {c["kind"]: c for c in self.svc.extract(self.sid)}
        mid = x["group"]["meaning_id"]
        self.svc.confirm(mid, checks={b["isbn"]: True for b in x["group"]["books"]})
        r = self.svc.extension(mid)
        self.assertTrue(r and r["books"])
        self.assertTrue(all(b["score"] >= self.s.extension_threshold for b in r["books"]))
        self.assertLessEqual(len(r["books"]), self.s.extension_max_books)
        self.assertEqual(r["books"][0]["isbn"], B["旅をする木"])   # テーマの類似 0.80 ＋ 別の段のボーナス
