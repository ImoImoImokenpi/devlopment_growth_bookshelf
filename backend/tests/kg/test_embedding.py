"""埋め込みモデルの切り替え（graph/kg/embedding.py）・計算し直し（scripts/reembed.py）・比べる道具
（scripts/compare_embeddings.py）・判定データの表（scripts/make_labeling_sheet.py）。モデルの読み込みは偽物。"""
import json
import tempfile
import unittest
from pathlib import Path

from graph.kg.config import load_meaning_settings, load_recommend_settings
from graph.kg.embedding import (DEFAULT_MODEL, FixedEmbedder, LocalEmbedder, embedding_prop, get_embedder)
from scripts.compare_embeddings import auc, compare, keep_threshold, quartiles, write_outputs
from scripts.make_labeling_sheet import build_rows, pairs_from_runs, sample
from scripts.reembed import reembed

from .base import KgTestCase

RURI = "cl-nagoya/ruri-v3-130m"


class FakeModel:
    """SentenceTransformer の代わり。渡された文を残し、文の長さで決まるベクトルを返す。"""

    def __init__(self):
        self.seen: list[list[str]] = []

    def encode(self, texts, normalize_embeddings=True, convert_to_numpy=True):
        self.seen.append(list(texts))
        return [[float(len(t)), 1.0] for t in texts]


def local(model_name):
    fake = FakeModel()
    return LocalEmbedder(model_name, loader=lambda name: fake), fake


class PrefixTest(unittest.TestCase):
    def test_ruri_prefix_per_purpose(self):
        emb, fake = local(RURI)
        emb.encode(["転職の迷い"], "semantic")
        emb.encode(["転職の迷い"], "query")
        emb.encode(["会社を辞める話"], "document")
        self.assertEqual(fake.seen, [["転職の迷い"], ["検索クエリ: 転職の迷い"], ["検索文書: 会社を辞める話"]])

    def test_minilm_has_no_prefix(self):
        emb, fake = local(DEFAULT_MODEL)
        for p in ("semantic", "query", "document"):
            emb.encode(["転職の迷い"], p)
        self.assertEqual(fake.seen, [["転職の迷い"]] * 3)

    def test_unknown_model_and_purpose_are_refused(self):
        with self.assertRaises(ValueError):
            LocalEmbedder("some/other-model")
        emb, _ = local(RURI)
        with self.assertRaises(ValueError):
            emb.encode(["x"], "passage")

    def test_settings_switch_model_and_prefix(self):
        """config の embedding_model を変えると、使うモデル・接頭辞・保存するプロパティが変わる。既定は MiniLM のまま。"""
        self.assertEqual(load_meaning_settings().embedding_model, DEFAULT_MODEL)
        self.assertEqual(load_recommend_settings().embedding_model, DEFAULT_MODEL)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "meaning.json"
            p.write_text(json.dumps({"embedding_model": RURI}), encoding="utf-8")
            r = Path(d) / "recommend.json"
            r.write_text(json.dumps({"embedding_model": "cl-nagoya/ruri-v3-310m"}), encoding="utf-8")
            m, rec = load_meaning_settings(p), load_recommend_settings(r)
        self.assertEqual(get_embedder(m.embedding_model).model_name, RURI)
        self.assertIs(get_embedder(m.embedding_model), get_embedder(RURI))   # モデルごとに1つ
        emb, fake = local(rec.embedding_model)
        emb.encode(["a"], "query")
        self.assertEqual(fake.seen, [["検索クエリ: a"]])
        self.assertEqual((embedding_prop(DEFAULT_MODEL), embedding_prop(RURI), embedding_prop(rec.embedding_model)),
                         ("embedding_minilm", "embedding_ruri130m", "embedding_ruri310m"))

    def test_stage1_uses_query_for_words_and_document_for_descriptions(self):
        from graph.kg.recommender import Candidate, CandidatePath, Recommender

        from .test_recommender import SETTINGS, nb

        class Recording(FixedEmbedder):
            def __init__(self):
                super().__init__()
                self.calls = []

            def encode(self, texts, purpose="semantic"):
                self.calls.append((purpose, list(texts)))
                return super().encode(texts, purpose)

        emb = Recording()
        r = Recommender(None, None, searcher=lambda *a: [], settings=SETTINGS, embedder=emb)
        path = CandidatePath(nodes=["Book:x", "Facet:F1", "Book:y"], relations=["M1", "r"], anchor_isbn="x",
                             anchor_title="x", meaning_ids=["M1"], strength=1.0, via=("Facet", "F1"), kind="meaning")
        c = Candidate(book=nb(1), paths=[path])
        c.desc_units = [("DESCRIPTION:x#1", "会社を辞める話")]
        r.stage1([c], {"M1": [("R:M1", "転職の迷い")]}, "proposed")
        self.assertEqual(sorted(emb.calls), [("document", ["会社を辞める話"]), ("query", ["転職の迷い"])])


class CompareTest(unittest.TestCase):
    def test_auc_quartiles_threshold(self):
        self.assertEqual(auc([0.9, 0.8], [0.1, 0.8]), (1 + 1 + 1 + 0.5) / 4)
        self.assertIsNone(auc([0.5], []))
        q = quartiles([0.0, 0.25, 0.5, 0.75, 1.0])
        self.assertEqual((q["min"], q["q1"], q["median"], q["q3"], q["max"]), (0.0, 0.25, 0.5, 0.75, 1.0))
        pos = [i / 10 for i in range(1, 11)]          # 0.1〜1.0 の10件
        self.assertEqual(keep_threshold(pos, 0.9), 0.2)   # 0.2 以上なら9件が残る
        self.assertEqual(keep_threshold(pos, 0.95), 0.1)  # 10件すべて

    def test_compare_small_sample(self):
        vec = {"転職の迷い": [1, 0], "会社を辞める": [1, 0.1], "料理の記録": [0, 1],
               "旅": [1, 0], "旅行": [0.9, 0.1], "猫": [0, 1]}
        emb = FixedEmbedder(vec, dim=2)
        fit = [{"words": ["転職の迷い"], "desc": ["料理の記録", "会社を辞める"], "label": 1},
               {"words": ["転職の迷い"], "desc": ["料理の記録"], "label": 0}]
        theme = [{"text_a": "旅", "text_b": "旅行", "label": 1}, {"text_a": "旅", "text_b": "猫", "label": 0}]
        ticks = iter(range(100))
        rows = compare({"m": emb}, fit, theme, clock=lambda: next(ticks))
        by = {r["dataset"]: r for r in rows}
        self.assertEqual(by["fit"]["auc"], 1.0)
        self.assertAlmostEqual(by["fit"]["pos_max"], 0.995, places=3)   # 文の組の最大値
        self.assertEqual(by["fit"]["neg_max"], 0.0)                     # max(0, cos)
        self.assertEqual((by["theme"]["n_pos"], by["theme"]["n_neg"], by["theme"]["auc"]), (1, 1, 1.0))
        self.assertEqual(by["fit"]["sec_per_item"], 0.5)                # 1秒で2件
        with tempfile.TemporaryDirectory() as d:
            c, m = write_outputs(rows, str(Path(d) / "emb"))
            self.assertIn("auc", c.read_text(encoding="utf-8-sig").splitlines()[0])
            text = m.read_text(encoding="utf-8")
        self.assertIn("## 照合", text)
        self.assertIn("## テーマの統合", text)


class LabelingSheetTest(unittest.TestCase):
    def test_pairs_and_rows(self):
        runs = [
            {"id": "R1", "user_id": "U1", "condition": "proposed", "trace": json.dumps({"match": {"pairs": [
                {"meaning_id": "M1", "isbn": "a", "stage1": 0.1}, {"meaning_id": "M1", "isbn": "b", "stage1": None}]}})},
            {"id": "R2", "user_id": "U1", "condition": "proposed", "trace": {"judgments": [
                {"meaning_id": "M1", "isbn": "a", "stage1": 0.5}, {"meaning_id": "M2", "isbn": "c", "stage1": 0.4}]}},
            {"id": "R3", "user_id": "U1", "condition": "baseline", "trace": {"judgments": [
                {"meaning_id": "M9", "isbn": "z", "stage1": 0.4}]}},
        ]
        pairs = pairs_from_runs(runs, ("proposed",))
        self.assertEqual(sorted((p["meaning_id"], p["isbn"], p["run_id"]) for p in pairs),
                         [("M1", "a", "R1"), ("M1", "b", "R1"), ("M2", "c", "R2")])   # 同じ組は最初の記録
        self.assertEqual(sample(pairs, 3, 7), sample(list(reversed(pairs)), 3, 7))     # 種が同じなら同じ
        rows = build_rows(sample(pairs, 3, 0), {"M1": ["理由", "発話"], "M2": ["x"]},
                          {"a": {"text": "内容a", "title": "本a"}, "c": {"text": "内容c"}},
                          {("M1", "a"): "あり"})
        got = {(r["meaning_id"], r["isbn"]): r for r in rows}
        self.assertEqual(set(got), {("M1", "a"), ("M2", "c")})                        # 内容紹介のない b は入れない
        self.assertEqual((got[("M1", "a")]["本人の言葉"], got[("M1", "a")]["llm_relation"], got[("M1", "a")]["label"]),
                         ("理由\n発話", "あり", ""))
        self.assertEqual(got[("M2", "c")]["llm_relation"], "")

    def test_legacy_trace_and_fill(self):
        runs = [{"id": "R0", "user_id": "U1", "condition": "proposed", "trace": {"ranked": [
            {"isbn": "a", "paths": [{"meaning_ids": ["M1"], "relations": ["M1", "HAS_TERM:x", "MATCHES:y"]}]},
            {"isbn": "b", "paths": [{"meaning_ids": ["M1"], "relations": ["M1", "WRITTEN_BY:x"]}]}]}}]
        pairs = pairs_from_runs(runs, ("proposed",))
        self.assertEqual({(p["isbn"], p["path"]) for p in pairs}, {("a", "meaning"), ("b", "bib")})
        self.assertEqual([p["isbn"] for p in sample(pairs, 5, 0)], ["a"])
        self.assertEqual([p["isbn"] for p in sample(pairs, 5, 0, fill=True)], ["a", "b"])


class ReembedTest(KgTestCase):
    def test_reembed_keeps_existing_embeddings(self):
        self.q("CREATE (:Subject {ndl_auth_id: 's1', label: '転職', embedding: [1.0, 0.0]})")      # 前の版（MiniLM）
        self.q("CREATE (:Theme {id: 't1', label: '迷い', embedding_minilm: [0.5, 0.5]})")
        emb = FixedEmbedder({"転職": [0.0, 1.0], "迷い": [1.0, 1.0]}, dim=2)
        emb.model_name = RURI
        n = reembed(self.repo, emb, apply=False, log=lambda *_: None)
        self.assertEqual((n["subjects"], n["themes"], n["applied"]), (1, 1, False))
        self.assertEqual(self.q("MATCH (s:Subject) RETURN s.embedding_ruri130m AS v")[0]["v"], None)
        reembed(self.repo, emb, log=lambda *_: None)
        s = self.q("MATCH (s:Subject) RETURN s.embedding AS old, s.embedding_ruri130m AS new")[0]
        t = self.q("MATCH (t:Theme) RETURN t.embedding_minilm AS old, t.embedding_ruri130m AS new")[0]
        self.assertEqual((s["old"], s["new"]), ([1.0, 0.0], [0.0, 1.0]))
        self.assertEqual((t["old"], t["new"]), ([0.5, 0.5], [1.0, 1.0]))
        # 読むときはモデルごと。MiniLM は前の版の `embedding` も代わりに読む
        self.assertEqual(self.repo.subjects(RURI)[0]["embedding"], [0.0, 1.0])
        self.assertEqual(self.repo.subjects(DEFAULT_MODEL)[0]["embedding"], [1.0, 0.0])
        self.assertIsNone(self.repo.subjects("cl-nagoya/ruri-v3-310m")[0]["embedding"])
