"""照合（graph/kg/recommender.py の 4.3）。本人の言葉と内容紹介を、埋め込み（第1段）→ LLM の判定（第2段）で照らし合わせる。"""
import re
from dataclasses import replace

from .base import USER
from .test_recommender import (SETTINGS, FakeDescriber, FakeSearch, RecommenderTestBase, SchemaLLM, good_reason,
                               nb, person)


def fit_by_word(content):
    """「転職」を含む本人の言葉の文と内容紹介の文があれば「あり」（ID は入力の W・E）。"""
    w = re.search(r"\[(W\d+)\] [^\n]*転職", content)
    e = re.search(r"\[(E\d+)\] [^\n]*転職", content)
    if w and e:
        return {"relation": "あり", "utterance_id": w.group(1), "evidence_id": e.group(1), "why": "転職"}
    return {"relation": "なし", "utterance_id": "", "evidence_id": "", "why": "x"}


class FitJudgmentBase(RecommenderTestBase):
    def setUp(self):
        super().setUp()
        self.m = self.evoc(4)            # 本4（作家C）。意味の道だけで候補を探す
        self.facet(self.m, terms=("転職",))
        self.search = FakeSearch({("Title", "転職"): [
            nb(30, title="転職の朝", authors=[person("作家D", "d")]),            # 書名に語があるだけ
            nb(31, title="転職のすすめ", authors=[person("作家E", "e")]),
            nb(32, title="転職ノート", authors=[person("作家F", "f")]),          # 内容紹介がない
        ]})
        self.desc = FakeDescriber({
            nb(30).isbn: "季節の料理を作る日々。台所の記録。",
            nb(31).isbn: "会社を辞めて転職するまでの迷い。新しい仕事で見つけたもの。",
        })

    def matched(self, fit=fit_by_word, settings=SETTINGS):
        self.llm = SchemaLLM(fit, good_reason)
        r = self.rec(self.search, self.llm, settings=settings, describer=self.desc)
        cands = r.generate_candidates(USER)
        words = r.words({x["meaning_id"]: x for x in r.seed_rows(USER)})
        r.describe(cands)
        r.stage1(cands, words, "proposed")
        trace: dict = {}
        kept = r.match(USER, cands, words, "proposed", trace)
        return {c.isbn: c for c in kept}, trace


class FitJudgmentTest(FitJudgmentBase):
    def test_title_match_alone_is_dropped(self):
        kept, trace = self.matched()
        self.assertEqual(set(kept), {nb(31).isbn})
        j = kept[nb(31).isbn].judgment[self.m.id]
        # 本人の言葉は、理由の文（R:意味づけ）と発話の文（UT1#1）。どちらも「転職」を含み、先に並ぶ理由の文が対応した
        self.assertEqual((j["relation"], j["utterance_id"], j["evidence_id"]),
                         ("あり", f"R:{self.m.id}", f"DESCRIPTION:{nb(31).isbn}#1"))
        self.assertEqual(trace["match"]["stage2_pass"], 1)
        # 判定は残して、次からは使い回す（LLM を呼ばない）
        saved = self.q("MATCH (x:FitJudgment) RETURN x.isbn AS i, x.relation AS r ORDER BY i")
        self.assertIn({"i": nb(31).isbn, "r": "あり"}, saved)
        _, trace2 = self.matched()
        self.assertEqual(self.llm.calls["fit"], [])
        self.assertTrue(all(j["reused"] for j in trace2["judgments"]))

    def test_temperature_is_recorded(self):
        """4.3: 温度は指定できる LLM なら 0 を送り、できない LLM なら送らずに null で残す。"""
        self.matched()   # SchemaLLM は温度を指定できない（supports_temperature がない）
        self.assertEqual({r["t"] for r in self.q("MATCH (x:FitJudgment) RETURN x.temperature AS t")}, {None})
        self.q("MATCH (x:FitJudgment) DETACH DELETE x")
        sent = []

        class TempLLM(SchemaLLM):
            supports_temperature = True

            def chat(self, system_blocks, messages, max_tokens=1000, json_schema=None, temperature=None):
                sent.append(temperature)
                return super().chat(system_blocks, messages, max_tokens, json_schema)

        self.llm = TempLLM(fit_by_word, good_reason)
        r = self.rec(self.search, self.llm, settings=SETTINGS, describer=self.desc)
        cands = r.generate_candidates(USER)
        words = r.words({x["meaning_id"]: x for x in r.seed_rows(USER)})
        r.describe(cands)
        r.stage1(cands, words, "proposed")
        r.match(USER, cands, words, "proposed", {})
        self.assertTrue(sent and set(sent) == {0.0})
        self.assertEqual({r["t"] for r in self.q("MATCH (x:FitJudgment) RETURN x.temperature AS t")}, {0.0})

    def test_ids_not_in_input_mean_no_relation(self):
        kept, _ = self.matched(fit=lambda c: {"relation": "あり", "utterance_id": "W9", "evidence_id": "E1", "why": "x"})
        self.assertEqual(kept, {})
        rows = self.q("MATCH (x:FitJudgment) RETURN DISTINCT x.relation AS r")
        self.assertEqual([r["r"] for r in rows], ["なし"])

    def test_stage1_floor_and_budget(self):
        kept, trace = self.matched(settings=replace(SETTINGS, stage1_floor=1.01))
        self.assertEqual(kept, {})                         # 第1段の下限に届かない
        self.assertEqual(self.llm.calls["fit"], [])
        kept, trace = self.matched(settings=replace(SETTINGS, stage2_max_per_run=0))
        self.assertEqual(kept, {})                         # 判定の上限 0 → 判定できない候補は残さない
        self.assertTrue(all(j["relation"] is None for j in trace["judgments"]))


class MeaningPathPriorityTest(FitJudgmentBase):
    """4.4.2: 意味の道（観点から探して照合を通った）候補を、書誌の道だけの候補より必ず先に選ぶ（meaning_path_priority）。"""

    @staticmethod
    def reason(p, n=1):
        rels = p["relations"]
        if any(r["type"] in ("WRITTEN_BY", "HAS_SUBJECT", "CLASSIFIED_AS") for r in rels):
            return good_reason(p, n)
        meaning = next(r["relation_id"] for r in rels if r["confirmed"] is True)
        return {"link_type": "content", "grounding_relation_ids": [meaning], "quote_id": p["quotes"][0]["id"],
                "reason": f"『{p['anchor']['title']}』について{{quote}}と話していました。{{evidence}}"}

    def run_rec(self, settings):
        # 作家C の本（本4 と同じ著者。書誌的な近さは高いが、意味の道ではない）も候補にする
        self.search.table[("Person", "作家C")] = [nb(40, title="作家Cの新刊", authors=[person("作家C", "pc")])]
        llm = SchemaLLM(fit_by_word, self.reason)
        return self.rec(self.search, llm, settings=settings, describer=self.desc).recommend(USER, batch_id="B1")

    def test_meaning_path_first(self):
        got = self.run_rec(replace(SETTINGS, max_same_anchor=3))
        self.assertEqual([g["isbn"] for g in got][:2], [nb(31).isbn, nb(40).isbn])
        self.assertIn("という言葉で探しました", got[0]["search_note"])
        import json
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(run["sensitivity"]["no_meaning_priority"]["picked"][0], nb(40).isbn)

    def test_priority_off(self):
        got = self.run_rec(replace(SETTINGS, max_same_anchor=3, meaning_path_priority=0.0))
        self.assertEqual(got[0]["isbn"], nb(40).isbn)   # 優先しなければ、同じ著者の本が先（書誌的な近さが高い）
