"""推薦（graph/kg/recommender.py）の段階A〜C。NDL の検索は偽物、LLM は決まった出力を返す偽物を使う。

完了条件:
  - すべての候補が意味づけ層から始まる経路を持つ（proposed）
  - 上位10件に同じ著者が3冊以上並ばない
  - 根拠のない理由は一度も保存・表示されない（わざと壊した LLM の出力で確かめる）
"""
import json
from dataclasses import replace
from datetime import timedelta

from graph.kg.config import RecommendSettings
from graph.kg.llm_json import LLMOutputError
from graph.kg.models import AuthorIn, BookIn, MeaningIn, PersonIn, RecommendationIn, ResponseIn, SubjectIn, ThemeIn
from graph.kg.recommender import Recommender, RecommendError, bib_rel_id
from utils.llm_modes import MockClient

from .base import USER, KgTestCase, at, book, isbn, person

A, B, C = person("作家A", "pa"), person("作家B", "pb"), person("作家C", "pc")
WORK = SubjectIn(label="職業", ndl_auth_id="s-work")
SETTINGS = RecommendSettings(w1=1.0, w2=0.6, w3=0.3, half_life_days=30, value_bonus=0.2, max_seed_nodes=8,
                             search_per_node=20, top_n=20, max_same_author_top10=2, pick=3, llm_retries=2,
                             reason_max_chars=80, max_per_author=20)
NOW = at(60)


def nb(n: int, title: str | None = None, authors=(), subjects=(), ndc=None) -> BookIn:
    """NDL から見つかる本（まだ知識グラフにない）。"""
    return BookIn(isbn=f"9784000000{n:03d}", title=title or f"候補{n}",
                  authors=[AuthorIn(person=p, order=i) for i, p in enumerate(authors)],
                  subjects=list(subjects), ndc={"code": ndc} if ndc else None)


class FakeSearch:
    def __init__(self, table: dict):
        self.table = table
        self.calls = []

    def __call__(self, label, value, limit, ndc=None, **kw):
        self.calls.append((label, value))
        self.ndc = getattr(self, "ndc", {})
        self.ndc[(label, value)] = ndc
        return list(self.table.get((label, value), []))[:limit]


class FakeLLM:
    """決まった出力を順に返す（尽きたら最後のものをくり返す）。"""
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def chat(self, system_blocks, messages, max_tokens=1000, json_schema=None):
        try:
            self.calls.append(json.loads(messages[0]["content"]))
        except json.JSONDecodeError:
            self.calls.append(messages[0]["content"])   # JSON でない入力（件名・検索語など）
        out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)


class RecommenderTestBase(KgTestCase):
    def setUp(self):
        super().setUp()
        # 手持ち: 1（作家A・職業・913.6）、2（作家B）、3（作家B）、4（作家C）
        self.setup_user_with_books([
            book(1, authors=[A], subjects=[WORK], ndc="913.6"), book(2, authors=[B]),
            book(3, authors=[B]), book(4, authors=[C]),
        ])
        s = self.repo.create_session(USER, session_id="S1", started_at=at(10))
        self.repo.add_utterance(s.id, "user", "転職を考えていたときの支えだった", utterance_id="UT1", created_at=at(11))
        self.repo.add_utterance(s.id, "user", "仕事のことをずっと考えていた", utterance_id="UT2", created_at=at(12))
        self.repo.add_utterance(s.id, "user", "どちらも同じ作家で、静かな話", utterance_id="UT3", created_at=at(13))

    def confirmed(self, m: MeaningIn):
        out = self.repo.create_meaning(USER, m, at=at(20))
        self.repo.confirm_meaning(out.id, at=at(21))
        return out

    def evoc(self, n: int, utt="UT1", theme="TH1", conf=0.8):
        return self.confirmed(MeaningIn(kind="evocation", utterance_ids=[utt], book_isbns=[isbn(n)], confidence=conf,
                                        themes=[ThemeIn(id=theme, label="転職の時期", kind="period")],
                                        reason_text="転職の時期を思い出す"))

    def rec(self, search, llm=None, settings=SETTINGS, now=NOW):
        return Recommender(self.repo, llm or FakeLLM({"recommendations": []}), searcher=search,
                           settings=settings, now=lambda: now)


class CandidateGenerationTest(RecommenderTestBase):
    def test_no_confirmed_meaning_no_seeds(self):
        self.repo.create_meaning(USER, MeaningIn(kind="evocation", utterance_ids=["UT1"], book_isbns=[isbn(1)],
                                                 themes=[ThemeIn(id="TH1", label="x")]))
        with self.assertRaises(RecommendError):
            self.rec(FakeSearch({})).generate_candidates(USER)

    def test_every_path_starts_from_meaning_layer(self):
        m = self.evoc(1)
        search = FakeSearch({
            ("Person", "作家A"): [nb(1, authors=[A]), nb(2, authors=[A], subjects=[WORK])],
            ("Subject", "職業"): [nb(3, authors=[C], subjects=[WORK]), nb(2, authors=[A], subjects=[WORK])],
            ("NDC", "913.6"): [nb(4, authors=[B], ndc="913.6")],
        })
        cands = self.rec(search).generate_candidates(USER)
        self.assertEqual({c.isbn for c in cands}, {nb(i).isbn for i in (1, 2, 3, 4)})
        for c in cands:
            for p in c.paths:
                self.assertEqual(p.relations[0], m.id)               # 最初の関係は意味づけ
                self.assertEqual(p.nodes[0], "Theme:TH1")
                self.assertEqual(p.nodes[-1], f"Book:{c.isbn}")
                self.assertEqual(len(p.nodes), len(p.relations) + 1)
        # 候補2は作家Aと職業の両方の経路を持つ
        c2 = next(c for c in cands if c.isbn == nb(2).isbn)
        self.assertEqual({p.via for p in c2.paths}, {("Person", "pa"), ("Subject", "s-work")})
        self.assertIn(bib_rel_id("WRITTEN_BY", isbn(1), "pa"), c2.paths[0].relations + c2.paths[1].relations)

    def test_value_meaning_on_same_theme_starts_path_from_user(self):
        m = self.evoc(1)
        v = self.confirmed(MeaningIn(kind="value", utterance_ids=["UT2"], confidence=0.9,
                                     themes=[ThemeIn(id="TH1", label="転職の時期")]))
        cands = self.rec(FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]})).generate_candidates(USER)
        p = cands[0].paths[0]
        self.assertEqual(p.nodes[:3], [f"User:{USER}", "Theme:TH1", f"Book:{isbn(1)}"])
        self.assertEqual(p.relations[:2], [v.id, m.id])

    def test_connection_pair_common_node(self):
        mid = self.confirmed(MeaningIn(kind="connection", utterance_ids=["UT3"], book_isbns=[isbn(2), isbn(3)],
                                       reason_text="同じ作家")).id
        search = FakeSearch({("Person", "作家B"): [nb(5, authors=[B])]})
        cands = self.rec(search).generate_candidates(USER)
        self.assertEqual([c.isbn for c in cands], [nb(5).isbn])
        p = cands[0].paths[0]
        self.assertEqual(p.nodes, [f"Book:{isbn(2)}", f"Book:{isbn(3)}", "Person:pb", f"Book:{nb(5).isbn}"])
        self.assertEqual(p.relations[0], mid)
        self.assertEqual(search.calls, [("Person", "作家B")])   # 共通でない書誌ノードは探さない

    def test_exclusions(self):
        self.evoc(1)
        # 所持中の本・手持ちと同じ書名・「いらない」と答えた本・仮置き中の本・訳者として当たった本
        self.repo.upsert_book(nb(7, authors=[A]))
        self.repo.upsert_book(nb(8, authors=[A]))
        m = self.repo.list_meanings(user_id=USER)[0]
        for i, resp in ((7, "rejected"), (8, None)):
            r = self.repo.save_recommendation(RecommendationIn(user_id=USER, isbn=nb(i).isbn, rank=1, score=1,
                                                               reason_text="r", meaning_ids=[m.id]))
            if resp:
                self.repo.record_response(r.id, ResponseIn(response=resp))
        translator = nb(9, authors=[C])
        search = FakeSearch({("Person", "作家A"): [
            BookIn(isbn=isbn(4), title="本4", authors=[AuthorIn(person=A, order=0)]),
            nb(6, title="本1 : 新装版", authors=[A]), nb(7, authors=[A]), nb(8, authors=[A]), translator,
            nb(10, authors=[A]), nb(11, title="候補10", authors=[A]),
        ]})
        cands = self.rec(search).generate_candidates(USER)
        self.assertEqual([c.isbn for c in cands], [nb(10).isbn])   # 同じ書名の候補11は1冊にまとまる

    def test_decay_by_days_since_last_said(self):
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]})
        fresh = self.rec(search).generate_candidates(USER)[0].paths[0].strength
        old = self.rec(search, now=NOW + timedelta(days=30)).generate_candidates(USER)[0].paths[0].strength
        self.assertAlmostEqual(old / fresh, 0.5, places=3)

    def test_ndc_searched_only_when_candidates_are_few(self):
        self.evoc(1)   # 本1: 作家A・件名「職業」・NDC 913.6
        many = {("Person", "作家A"): [nb(i, authors=[A]) for i in range(1, 6)],
                ("Subject", "職業"): [nb(i, authors=[C], subjects=[WORK]) for i in range(6, 10)],
                ("NDC", "913.6"): [nb(20, authors=[B], ndc="913.6")]}
        # 著者・件名で9冊 → 閾値10なら分類でも探す、閾値9なら探さない
        search = FakeSearch(many)
        trace: dict = {}
        self.rec(search, settings=replace(SETTINGS, ndc_only_when_fewer_than=10)).generate_candidates(USER, trace=trace)
        self.assertEqual(search.calls[-1], ("NDC", "913.6"))           # 分類は最後に探す
        search = FakeSearch(many)
        trace = {}
        cands = self.rec(search, settings=replace(SETTINGS, ndc_only_when_fewer_than=9)).generate_candidates(
            USER, trace=trace)
        self.assertNotIn(("NDC", "913.6"), search.calls)
        self.assertNotIn(nb(20).isbn, [c.isbn for c in cands])
        ndc = next(n for n in trace["seed_nodes"] if n["label"] == "NDC")
        self.assertEqual((ndc["searched"], ndc["skipped"]), (False, "enough_without_ndc"))

    def test_theme_word_route(self):
        """テーマ「転職の時期」の言葉「転職」を書名に含む本を、起点の本と同じ分類（913）の中で探す。"""
        m = self.evoc(1)
        search = FakeSearch({("Word", "転職"): [
            nb(30, title="転職の朝", authors=[C], ndc="913.6"),
            nb(31, title="ある朝", authors=[C], ndc="913.6"),       # 書名に言葉がない → 経路にしない
        ]})
        trace: dict = {}
        cands = self.rec(search).generate_candidates(USER, trace=trace)
        self.assertEqual(search.ndc[("Word", "転職")], "913")
        self.assertEqual([c.isbn for c in cands], [nb(30).isbn])
        p = cands[0].paths[0]
        self.assertEqual(p.nodes, [f"Book:{isbn(1)}", "Theme:TH1", "Word:転職@913", f"Book:{nb(30).isbn}"])
        self.assertEqual(p.relations, [m.id, "HAS_WORD:TH1:転職", f"TITLE_HAS:{nb(30).isbn}:転職"])
        self.assertEqual(trace["dropped"]["lacks_node"], 1)
        # 探す順は種類を交互に（言葉 → 著者 → 件名 → … → 分類は最後）
        self.assertEqual([c[0] for c in search.calls][:3], ["Word", "Person", "Subject"])

    def test_author_cap(self):
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(i, authors=[A]) for i in range(1, 9)]})
        trace: dict = {}
        cands = self.rec(search, settings=replace(SETTINGS, max_per_author=3)).generate_candidates(USER, trace=trace)
        self.assertEqual(len(cands), 3)
        self.assertEqual(trace["dropped"]["author_cap"], 5)

    def test_only_strongest_nodes_are_searched(self):
        self.evoc(1)
        search = FakeSearch({})
        self.rec(search, settings=replace(SETTINGS, max_seed_nodes=2)).generate_candidates(USER)
        self.assertEqual(len(search.calls), 2)


class ScoringTest(RecommenderTestBase):
    def test_top10_has_at_most_two_books_by_same_author(self):
        self.evoc(1)
        many_a = [nb(i, authors=[A], subjects=[WORK], ndc="913.6") for i in range(1, 13)]
        others = [nb(20 + i, authors=[person(f"別の作家{i}", f"o{i}")], ndc="913.6") for i in range(10)]
        search = FakeSearch({("Person", "作家A"): many_a, ("Subject", "職業"): many_a, ("NDC", "913.6"): others})
        r = self.rec(search)
        ranked = r.score_candidates(r.generate_candidates(USER))
        self.assertEqual(len(ranked), 20)
        top10 = ranked[:10]
        self.assertLessEqual(sum(1 for c in top10 if "pa" in c.author_keys), 2)
        # 作家Aの本は近さ（経路が多く重なりが大きい）が高いので先頭に来る
        self.assertIn("pa", ranked[0].author_keys)

    def test_weights_change_order(self):
        self.evoc(1)
        search = FakeSearch({
            ("Person", "作家A"): [nb(1, authors=[A], subjects=[WORK], ndc="913.6")],
            ("NDC", "913.6"): [nb(2, authors=[C], ndc="913.6")],
        })
        r = self.rec(search)
        ranked = r.score_candidates(r.generate_candidates(USER))
        self.assertEqual(ranked[0].isbn, nb(1).isbn)        # 重なる書誌ノードが多い
        self.assertGreater(ranked[0].closeness, ranked[1].closeness)
        flat = self.rec(search, settings=replace(SETTINGS, w2=0.0))
        ranked = flat.score_candidates(flat.generate_candidates(USER))
        self.assertAlmostEqual(ranked[0].base, ranked[1].base)   # 近さを使わなければ強さだけ


class ChooseTest(RecommenderTestBase):
    """段階C。わざと壊した LLM の出力は、保存も表示もされない。"""

    def setUp(self):
        super().setUp()
        self.m = self.evoc(1)
        self.proposed = self.repo.create_meaning(USER, MeaningIn(
            kind="evocation", utterance_ids=["UT2"], book_isbns=[isbn(4)], themes=[ThemeIn(id="TH2", label="x")]))
        self.cands = [nb(i, authors=[A]) for i in range(1, 6)]
        self.search = FakeSearch({("Person", "作家A"): self.cands})
        self.wa = bib_rel_id("WRITTEN_BY", isbn(1), "pa")

    def good(self, i, **kw):
        out = {"book_id": nb(i).isbn, "anchor_book_id": isbn(1),
               "reason": "『本1』を「転職を考えていたときの支え」と話していました。この本も同じ作家です。",
               "grounding_relation_ids": [self.m.id], "quoted_text": "転職を考えていたときの支え"}
        out.update(kw)
        return out

    def run_llm(self, *outputs, settings=SETTINGS):
        llm = FakeLLM(*outputs)
        return self.rec(self.search, llm, settings=settings).recommend(USER), llm

    def saved(self):
        return self.q("MATCH (r:Recommendation)-[:RECOMMENDS]->(b) RETURN b.isbn AS isbn, r.reason_text AS reason "
                      "ORDER BY r.rank")

    def test_valid_output_is_saved_with_grounding(self):
        got, llm = self.run_llm({"recommendations": [self.good(1), self.good(2), self.good(3)]})
        self.assertEqual([g["isbn"] for g in got], [nb(i).isbn for i in (1, 2, 3)])
        self.assertEqual(len(llm.calls), 1)
        # LLM に渡した部分グラフに、意味づけの関係（発話つき・confirmed）と書誌の関係がある
        rels = {r["relation_id"]: r for r in llm.calls[0]["subgraphs"][nb(1).isbn]["relations"]}
        self.assertTrue(rels[self.m.id]["confirmed"])
        self.assertEqual(rels[self.m.id]["utterances"][0]["text"], "転職を考えていたときの支えだった")
        self.assertIsNone(rels[self.wa]["confirmed"])
        rows = self.q("MATCH (r:Recommendation {rank: 1}) OPTIONAL MATCH (r)-[:GROUNDED_IN]->(m) "
                      "OPTIONAL MATCH (r)-[:ANCHORED_AT]->(a) RETURN m.id AS m, a.isbn AS a, "
                      "r.grounding_relation_ids AS g, r.paths AS paths")
        self.assertEqual((rows[0]["m"], rows[0]["a"], rows[0]["g"]), (self.m.id, isbn(1), [self.m.id]))
        self.assertEqual(json.loads(rows[0]["paths"])[0]["relations"][0], self.m.id)

    def test_broken_outputs_are_discarded_and_refilled(self):
        broken = [
            self.good(1, grounding_relation_ids=["ないID"]),                       # 部分グラフにない関係
            self.good(2, grounding_relation_ids=[self.wa]),                        # 書誌の関係（confirmed でない）
            self.good(3, grounding_relation_ids=[self.proposed.id]),               # 未確認の意味づけ
            self.good(4, reason="『本1』を「転職したかった」と話していました。"),     # 発話にない引用
            self.good(5, anchor_book_id=isbn(4)),                                  # 経路の起点でない本の隣
        ]
        # 1回目はすべて壊れている → 捨てた候補を除いた残りから選び直す（候補はもうない）
        got, llm = self.run_llm({"recommendations": broken}, {"recommendations": [self.good(1)]})
        self.assertEqual(got, [])
        self.assertEqual(self.saved(), [])
        self.assertEqual(len(llm.calls), 1)   # 残りの候補がないので出し直させない

    def test_refill_from_next_candidates(self):
        first = [self.good(1), self.good(2, reason="『本1』を「転職したかった」と話していました。"),
                 self.good(3, reason="『本1』を「転職を考えていたときの支え」と話していました。きっと気に入ります。")]
        got, llm = self.run_llm({"recommendations": first}, {"recommendations": [self.good(2), self.good(4), self.good(5)]})
        self.assertEqual([g["isbn"] for g in got], [nb(1).isbn, nb(4).isbn, nb(5).isbn])
        # 2回目には、選んだ本も捨てた本も候補に入っていない
        self.assertEqual({c["book_id"] for c in llm.calls[1]["candidates"]}, {nb(4).isbn, nb(5).isbn})
        self.assertEqual(llm.calls[1]["pick"], 2)

    def test_other_rule_violations(self):
        cases = [
            self.good(1, reason="この本も同じ作家です。"),                                        # 引用も書名もない
            self.good(1, reason="『本1』と同じ作家です。"),                                        # 引用がない
            self.good(1, reason="「転職を考えていたときの支え」と話していました。"),                # 書名がない
            self.good(1, reason="『本1』を「転職を考えていたときの支え」と" + "あ" * 80),          # 80字を超える
            self.good(1, quoted_text="発話にない言葉"),                                          # quoted_text が発話にない
            self.good(1, grounding_relation_ids=[]),                                             # 根拠がない
            self.good(1, book_id="9789999999999"),                                               # 候補にない本
        ]
        for case in cases:
            with self.subTest(reason=case["reason"], g=case["grounding_relation_ids"]):
                got, _ = self.run_llm({"recommendations": [case]}, {"recommendations": []},
                                      settings=replace(SETTINGS, llm_retries=0))
                self.assertEqual(got, [])
                self.assertEqual(self.saved(), [])

    def test_unparseable_output_saves_nothing(self):
        with self.assertRaises(LLMOutputError):
            self.run_llm("推薦はこちらです", "{\"recs\": 1}")
        self.assertEqual(self.saved(), [])

    def test_progress_reported_in_order(self):
        seen = []
        self.rec(self.search, FakeLLM({"recommendations": [self.good(1)]}, {"recommendations": []})).recommend(
            USER, progress=lambda pct, nxt, label, **kw: seen.append((pct, nxt, kw.get("basis_isbns"))))
        pcts = [p for p, _, _ in seen]
        self.assertEqual(pcts, sorted(pcts))
        self.assertLess(max(pcts), 100)
        self.assertEqual(seen[0][2], [isbn(1)])   # 最初に根拠の本を知らせる（本棚で緑に光らせる）

    def test_mock_client_end_to_end(self):
        mock = MockClient()
        mock.DELAY_SECONDS = 0
        got = self.rec(self.search, mock).recommend(USER)
        self.assertEqual(len(got), 3)
        for g in got:
            self.assertIn(g["quoted_text"], "転職を考えていたときの支えだった")
            self.assertEqual(g["anchor_isbn"], isbn(1))
            self.assertEqual(g["grounding"], [self.m.id])


class BaselineTest(RecommenderTestBase):
    def setUp(self):
        super().setUp()
        self.repo.upsert_user(USER, "baseline")
        self.search = FakeSearch({("Person", "作家B"): [nb(1, authors=[B]), nb(2, authors=[B])]})

    def test_baseline_uses_bibliography_only(self):
        r = self.rec(self.search)
        cands = r.generate_candidates(USER)
        self.assertTrue(cands)
        for c in cands:
            for p in c.paths:
                self.assertTrue(p.nodes[0].startswith("Book:"))
                self.assertEqual(p.meaning_ids, [])
        # 作家Bは手持ちの2冊が持つので、ほかより強い
        self.assertEqual(self.search.calls[0], ("Person", "作家B"))

    def test_baseline_reason_without_quote_is_saved(self):
        rid = bib_rel_id("WRITTEN_BY", isbn(2), "pb")
        ok = {"book_id": nb(1).isbn, "anchor_book_id": isbn(2), "reason": "『本2』と同じ著者の本です。",
              "grounding_relation_ids": [rid]}
        quoted = dict(ok, book_id=nb(2).isbn, reason="『本2』を「静かな話」と話していました。")
        got = self.rec(self.search, FakeLLM({"recommendations": [ok, quoted]}, {"recommendations": []})).recommend(USER)
        self.assertEqual([g["isbn"] for g in got], [nb(1).isbn])
        row = self.q("MATCH (r:Recommendation) RETURN r.condition AS c, COUNT { (r)-[:GROUNDED_IN]->() } AS g")[0]
        self.assertEqual((row["c"], row["g"]), ("baseline", 0))
