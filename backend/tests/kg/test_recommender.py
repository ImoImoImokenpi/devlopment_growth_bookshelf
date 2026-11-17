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


def nb(n: int, title: str | None = None, authors=(), subjects=(), ndc=None, pub=None) -> BookIn:
    """NDL から見つかる本（まだ知識グラフにない）。"""
    return BookIn(isbn=f"9784000000{n:03d}", title=title or f"候補{n}",
                  authors=[AuthorIn(person=p, order=i) for i, p in enumerate(authors)],
                  subjects=list(subjects), ndc={"code": ndc} if ndc else None, pub_date=pub)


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


class FakeDescriber:
    """内容紹介の偽物（isbn → 文。ないものは None）。"""
    def __init__(self, table: dict):
        self.table = table
        self.asked = []

    def get(self, isbns):
        self.asked.append(list(isbns))
        return {i: self.table.get(i) for i in isbns}


class KeywordEmbedder:
    """言葉を含むかどうかで決まる埋め込み（同じ言葉を含む文どうしは似る）。"""
    WORDS = ("転職", "仕事", "旅", "料理", "宇宙")

    def embed(self, texts):
        return [[1.0 if w in t else 0.0 for w in self.WORDS] + [0.01] for t in texts]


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

    def test_connection_either_book_node(self):
        """つながりは2冊に共通する書誌ノードを条件にしない。どちらか一方の書誌ノードから候補を探す（4.1）。"""
        mid = self.confirmed(MeaningIn(kind="connection", utterance_ids=["UT3"], book_isbns=[isbn(2), isbn(4)],
                                       reason_text="どちらも静かな話")).id
        search = FakeSearch({("Person", "作家B"): [nb(5, authors=[B])], ("Person", "作家C"): [nb(6, authors=[C])]})
        cands = {c.isbn: c for c in self.rec(search).generate_candidates(USER)}
        self.assertEqual(set(cands), {nb(5).isbn, nb(6).isbn})
        self.assertEqual({c[1] for c in search.calls}, {"作家B", "作家C"})
        p5, p6 = cands[nb(5).isbn].paths[0], cands[nb(6).isbn].paths[0]
        # 起点（anchor）はその書誌ノードを持つ本。経路はもう1冊から connection を通って始まる
        self.assertEqual(p5.nodes, [f"Book:{isbn(4)}", f"Book:{isbn(2)}", "Person:pb", f"Book:{nb(5).isbn}"])
        self.assertEqual((p5.anchor_isbn, p5.relations[0], p5.bib_length), (isbn(2), mid, 2))
        self.assertEqual(p6.anchor_isbn, isbn(4))

    def test_connection_term_route_without_common_node(self):
        """書誌で説明できないつながり（共通の書誌ノードなし）の2冊から、つながりの検索語の経路で候補が出る。"""
        mid = self.confirmed(MeaningIn(kind="connection", utterance_ids=["UT3"], book_isbns=[isbn(2), isbn(4)],
                                       reason_text="どちらも旅の話")).id
        self.repo.attach_inferred_links(mid, [], ["旅"])
        search = FakeSearch({
            ("Title", "旅"): [nb(40, title="旅の終わり", authors=[person("作家D", "pd")]),
                              nb(41, title="ある朝", authors=[person("作家E", "pe")])],   # 書名・件名に語がない
            ("Subject", "旅"): [nb(42, title="遠い場所", authors=[person("作家F", "pf")],
                                  subjects=[SubjectIn(label="旅行", ndl_auth_id="s-trip")])],
        })
        trace: dict = {}
        cands = {c.isbn: c for c in self.rec(search).generate_candidates(USER, trace=trace)}
        self.assertIn(("Title", "旅"), search.calls)
        self.assertIn(("Subject", "旅"), search.calls)                      # 検索語は書名と件名の両方で探す
        self.assertNotIn(nb(41).isbn, cands)
        p = next(p for p in cands[nb(40).isbn].paths if p.anchor_isbn == isbn(2))
        self.assertEqual(p.kind, "meaning")
        self.assertEqual(p.nodes, [f"Book:{isbn(4)}", f"Book:{isbn(2)}", "Term:旅", f"Book:{nb(40).isbn}"])
        self.assertEqual(p.relations, [mid, f"HAS_TERM:{mid}:旅", f"MATCHES:{nb(40).isbn}:旅:title"])
        self.assertEqual(cands[nb(42).isbn].paths[0].relations[-1], f"MATCHES:{nb(42).isbn}:旅:subject")
        node = next(n for n in trace["seed_nodes"] if n["node"] == "Term:旅")
        self.assertEqual((node["kind"], node["searched"]), ("meaning", True))

    def test_aligned_subject_route(self):
        """テーマ（件名）: 意味づけ -ALIGNED_WITH-> 件名 <-HAS_SUBJECT- 候補（意味の経路）。"""
        m = self.evoc(4)   # 本4: 作家C だけ（件名なし）
        self.repo.attach_inferred_links(m.id, [{"id": "s-change", "label": "転職"}], [])
        change = SubjectIn(label="転職", ndl_auth_id="s-change")
        search = FakeSearch({("Subject", "転職"): [nb(50, authors=[person("作家G", "pg")], subjects=[change]),
                                                   nb(51, authors=[person("作家H", "ph")])]})   # 件名を持たない
        cands = self.rec(search).generate_candidates(USER)
        self.assertNotIn(nb(51).isbn, [c.isbn for c in cands])
        c50 = next(c for c in cands if c.isbn == nb(50).isbn)
        self.assertEqual(c50.paths[0].relations[-2:],
                         [f"ALIGNED_WITH:{m.id}:s-change", bib_rel_id("HAS_SUBJECT", nb(50).isbn, "s-change")])
        self.assertEqual(c50.paths[0].kind, "meaning")

    def test_search_order_alternates_bib_and_meaning(self):
        m = self.evoc(1)   # 本1: 作家A・件名「職業」・NDC 913.6
        self.repo.attach_inferred_links(m.id, [], ["転職", "仕事"])
        search = FakeSearch({})
        self.rec(search).generate_candidates(USER)
        kinds = [label for label, _ in search.calls]
        # 書誌（著者）→ 意味（検索語: 書名・件名）→ 書誌（件名）→ 意味（検索語）→ … → 分類は最後
        self.assertEqual(kinds[:4], ["Person", "Title", "Subject", "Subject"])
        self.assertEqual(search.calls[-1], ("NDC", "913.6"))

    def test_newest_first_and_keep_per_node(self):
        self.evoc(1)
        books = [nb(60 + i, authors=[A], pub=y) for i, y in enumerate(("1990", "2020", "2005"))]
        search = FakeSearch({("Person", "作家A"): books})
        trace: dict = {}
        cands = self.rec(search, settings=replace(SETTINGS, keep_per_node=2)).generate_candidates(USER, trace=trace)
        self.assertEqual([c.isbn for c in cands], [nb(61).isbn, nb(62).isbn])   # 2020年・2005年
        self.assertEqual(trace["dropped"]["over_keep_per_node"], 1)

    def test_cache_reuses_search_results(self):
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]})
        r = self.rec(search)
        self.assertGreater(r.prefetch(USER), 0)
        n = len(search.calls)
        self.assertNotIn("NDC", [c[0] for c in search.calls])     # 先回りでは分類を探さない
        r.generate_candidates(USER)
        self.assertEqual(len(search.calls), n + 1)                 # 分類だけ新しく探す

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

    def test_strength_counts_books_not_meanings(self):
        """同じ本について意味づけが3件あっても1件でも、テーマの強さは同じ（話した量に左右されない）。日数で減らない。"""
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]})
        one = self.rec(search).generate_candidates(USER)[0].paths[0].strength
        self.evoc(1, utt="UT2")
        self.evoc(1, utt="UT3", conf=0.2)
        three = self.rec(search).generate_candidates(USER)[0].paths[0].strength
        self.assertAlmostEqual(one, 1 / 3)
        self.assertAlmostEqual(three, one)
        later = self.rec(search, now=NOW + timedelta(days=300)).generate_candidates(USER)[0].paths[0].strength
        self.assertAlmostEqual(later, one)
        # 同じテーマを2冊目の本が支えると強くなる。思い入れの本を含めば cherished_bonus を足す
        self.evoc(4)
        self.assertAlmostEqual(self.rec(search).generate_candidates(USER)[0].paths[0].strength, 2 / 3)
        self.repo.add_cherish(USER, isbn(4), session_id="S1", chosen_from="top_candidates", at=at(30))
        cands = self.rec(search).generate_candidates(USER)
        self.assertAlmostEqual(cands[0].paths[0].strength, 2 / 3 + SETTINGS.cherished_bonus)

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


    def test_meaning_only_candidate_needs_description_and_fit(self):
        """書名に検索語が含まれるが内容紹介が合わない本は min_fit で落ちる。書誌の経路のある本は内容紹介がなくても残る。"""
        m = self.evoc(1)   # 意味づけの文に「転職」を含む
        self.repo.attach_inferred_links(m.id, [], ["転職"])
        other = person("作家D", "pd")
        search = FakeSearch({
            ("Title", "転職"): [nb(30, title="転職の朝", authors=[other]),       # 内容紹介は料理の話
                                nb(31, title="転職のすすめ", authors=[person("作家E", "pe")]),   # 内容紹介が転職の話
                                nb(32, title="転職ノート", authors=[person("作家F", "pf")])],   # 内容紹介がない
            ("Person", "作家A"): [nb(33, authors=[A])],                                          # 書誌の経路・内容紹介なし
        })
        desc = FakeDescriber({nb(30).isbn: "季節の料理をていねいに作る日々のエッセイ。",
                              nb(31).isbn: "会社を辞めて転職するまでの迷いと、新しい仕事で見つけたもの。"})
        r = Recommender(self.repo, FakeLLM({"recommendations": []}), searcher=search, settings=SETTINGS,
                        now=lambda: NOW, describer=desc, embedder=KeywordEmbedder())
        trace: dict = {}
        ranked = r.score_candidates(r.generate_candidates(USER, trace=trace), trace=trace)
        got = {c.isbn: c for c in ranked}
        self.assertEqual(set(got), {nb(31).isbn, nb(33).isbn})
        self.assertEqual(set(trace["dropped_low_fit"]), {nb(30).isbn, nb(32).isbn})
        self.assertGreaterEqual(got[nb(31).isbn].fit, SETTINGS.min_fit)
        self.assertEqual(got[nb(31).isbn].closeness, 0.0)                     # 意味の経路は書誌的な近さ 0
        self.assertEqual((got[nb(33).isbn].fit, got[nb(33).isbn].description), (0.0, None))
        c = got[nb(31).isbn]
        self.assertAlmostEqual(c.base, SETTINGS.w1 * c.strength + SETTINGS.w4 * c.fit)

    def test_closeness_uses_bibliographic_part_only(self):
        m = self.evoc(1)
        v = self.confirmed(MeaningIn(kind="value", utterance_ids=["UT2"], confidence=0.9,
                                     themes=[ThemeIn(id="TH1", label="転職の時期")]))
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]})
        p = self.rec(search).generate_candidates(USER)[0].paths[0]
        self.assertEqual(p.nodes[0], f"User:{USER}")
        self.assertEqual((p.length, p.bib_length), (4, 2))                     # User・Theme の段は数えない
        r = self.rec(search)
        self.assertAlmostEqual(r._closeness(p), 0.5 * 1.0 + 0.5 * (1 / 3))

    def test_rejected_path_is_penalized(self):
        m = self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A]), nb(2, authors=[A])]})
        r = self.rec(search)
        before = {c.isbn: c for c in r.score_candidates(r.generate_candidates(USER))}
        # 候補1を「作家A」の経路で推薦し、「いらない」と答えた
        c1 = before[nb(1).isbn]
        self.repo.upsert_book(c1.book)
        out = self.repo.save_recommendation(RecommendationIn(
            user_id=USER, isbn=nb(1).isbn, rank=1, score=1, reason_text="r", meaning_ids=[m.id],
            anchor_isbn=isbn(1), paths_json=json.dumps([p.as_dict() for p in c1.paths])))
        self.repo.record_response(out.id, ResponseIn(response="rejected"))
        self.assertEqual(self.repo.recommend_exclusions(USER)["rejected_paths"], [f"{isbn(1)}|Person:pa"])
        after = {c.isbn: c for c in r.score_candidates(r.generate_candidates(USER))}
        self.assertNotIn(nb(1).isbn, after)                                    # 断った本は出ない
        self.assertAlmostEqual(after[nb(2).isbn].base, before[nb(2).isbn].base * SETTINGS.rejected_path_penalty)


class ChooseTest(RecommenderTestBase):
    """段階C。わざと壊した LLM の出力は、保存も表示もされない。

    起点は2冊: 本1（作家A・件名「職業」）と本4（作家C）。候補1〜4 は件名「職業」で本1 から、候補5 は作家C で本4 から。
    候補の著者はすべて異なる。"""

    def setUp(self):
        super().setUp()
        self.m = self.evoc(1)
        self.m4 = self.evoc(4)
        self.proposed = self.repo.create_meaning(USER, MeaningIn(
            kind="evocation", utterance_ids=["UT2"], book_isbns=[isbn(2)], themes=[ThemeIn(id="TH2", label="x")]))
        self.cands = [nb(i, authors=[person(f"作家{i}", f"a{i}")], subjects=[WORK]) for i in range(1, 5)]
        self.search = FakeSearch({("Subject", "職業"): self.cands, ("Person", "作家C"): [nb(5, authors=[C])]})
        self.ws = bib_rel_id("HAS_SUBJECT", isbn(1), "s-work")
        self.wc = bib_rel_id("WRITTEN_BY", isbn(4), "pc")
        self.describer = None

    def good(self, i, **kw):
        if i == 5:
            out = {"book_id": nb(5).isbn, "anchor_book_id": isbn(4),
                   "reason": "『本4』を「転職を考えていたときの支え」と話していました。この本も同じ作家です。",
                   "grounding_relation_ids": [self.m4.id, self.wc]}
        else:
            out = {"book_id": nb(i).isbn, "anchor_book_id": isbn(1),
                   "reason": "『本1』を「転職を考えていたときの支え」と話していました。この本も同じ件名です。",
                   "grounding_relation_ids": [self.m.id, self.ws]}
        out.update({"quoted_text": "転職を考えていたときの支え", "link_type": "bibliographic", "evidence_text": ""})
        out.update(kw)
        return out

    def run_llm(self, *outputs, settings=SETTINGS):
        llm = FakeLLM(*outputs)
        r = Recommender(self.repo, llm, searcher=self.search, settings=settings, now=lambda: NOW,
                        describer=self.describer, embedder=KeywordEmbedder())
        return r.recommend(USER), llm

    def saved(self):
        return self.q("MATCH (r:Recommendation)-[:RECOMMENDS]->(b) RETURN b.isbn AS isbn, r.reason_text AS reason "
                      "ORDER BY r.rank")

    def checks(self):
        return [x["check"] for x in self.repo.recommendation_rejections(USER)]

    def test_valid_output_is_saved_with_grounding(self):
        got, llm = self.run_llm({"recommendations": [self.good(1), self.good(2), self.good(5)]})
        self.assertEqual([g["isbn"] for g in got], [nb(i).isbn for i in (1, 2, 5)])
        self.assertEqual(len(llm.calls), 1)
        # LLM に渡した部分グラフに、意味づけの関係（発話つき・confirmed・experience）と書誌の関係がある
        rels = {r["relation_id"]: r for r in llm.calls[0]["subgraphs"][nb(1).isbn]["relations"]}
        self.assertTrue(rels[self.m.id]["confirmed"])
        self.assertEqual(rels[self.m.id]["basis"], "experience")
        self.assertEqual(rels[self.m.id]["utterances"][0]["text"], "転職を考えていたときの支えだった")
        self.assertIsNone(rels[self.ws]["confirmed"])
        self.assertIn("description", llm.calls[0]["candidates"][0])
        rows = self.q("MATCH (r:Recommendation {rank: 1}) OPTIONAL MATCH (r)-[:GROUNDED_IN]->(m) "
                      "OPTIONAL MATCH (r)-[:ANCHORED_AT]->(a) RETURN m.id AS m, a.isbn AS a, "
                      "r.grounding_relation_ids AS g, r.paths AS paths, r.link_type AS lt, r.evidence_text AS ev")
        self.assertEqual((rows[0]["m"], rows[0]["a"], rows[0]["g"]), (self.m.id, isbn(1), [self.m.id, self.ws]))
        self.assertEqual((rows[0]["lt"], rows[0]["ev"]), ("bibliographic", None))
        self.assertEqual(json.loads(rows[0]["paths"])[0]["relations"][0], self.m.id)

    def test_broken_outputs_are_discarded_and_refilled(self):
        broken = [
            self.good(1, grounding_relation_ids=["ないID"]),                       # 部分グラフにない関係
            self.good(2, grounding_relation_ids=[self.ws]),                        # 書誌の関係だけ（意味づけなし）
            self.good(3, grounding_relation_ids=[self.proposed.id, self.ws]),      # 未確認の意味づけ
            self.good(4, reason="『本1』を「転職したかったんです」と話していました。"),   # 発話にない引用
            self.good(5, anchor_book_id=isbn(1)),                                  # 経路の起点でない本の隣
        ]
        # 1回目はすべて壊れている → 捨てた候補を除いた残りから選び直す（候補はもうない）
        got, llm = self.run_llm({"recommendations": broken}, {"recommendations": [self.good(1)]})
        self.assertEqual(got, [])
        self.assertEqual(self.saved(), [])
        self.assertEqual(len(llm.calls), 1)   # 残りの候補がないので出し直させない
        self.assertCountEqual(self.checks(), ["relation_not_in_subgraph", "no_confirmed_meaning",
                                              "relation_not_in_subgraph", "quote_not_in_utterance", "anchor_not_origin"])

    def test_refill_from_next_candidates(self):
        first = [self.good(1), self.good(2, reason="『本1』を「転職したかったんです」と話していました。"),
                 self.good(3, reason="『本1』を「転職を考えていたときの支え」と話していました。きっと気に入ります。")]
        got, llm = self.run_llm({"recommendations": first},
                                {"recommendations": [self.good(2), self.good(4), self.good(5)]})
        self.assertEqual([g["isbn"] for g in got], [nb(1).isbn, nb(4).isbn, nb(5).isbn])
        # 2回目には、選んだ本も捨てた本も候補に入っていない
        self.assertEqual({c["book_id"] for c in llm.calls[1]["candidates"]}, {nb(4).isbn, nb(5).isbn})
        self.assertEqual(llm.calls[1]["pick"], 2)

    def test_other_rule_violations(self):
        cases = [
            (self.good(1, reason="この本も同じ件名です。"), "reason_no_title"),                      # 引用も書名もない
            (self.good(1, reason="『本1』と同じ件名です。"), "quote_missing"),                         # 引用がない
            (self.good(1, reason="「転職を考えていたときの支え」と話していました。"), "reason_no_title"),  # 書名がない
            (self.good(1, reason="『本1』を「転職を考えていたときの支え」と" + "あ" * 80), "reason_too_long"),
            (self.good(1, quoted_text="発話にない言葉です"), "quote_not_in_utterance"),           # quoted_text が発話にない
            (self.good(1, reason="『本1』を「転職を」と話していました。", quoted_text="転職を"), "quote_too_short"),
            (self.good(1, grounding_relation_ids=[]), "no_grounding"),                             # 根拠がない
            (self.good(1, book_id="9789999999999"), "not_candidate"),                               # 候補にない本
            (self.good(1, grounding_relation_ids=[self.m.id]), "bibliographic_without_bib_relation"),
            (self.good(1, link_type="content", evidence_text="職業"), "content_without_description"),  # 内容紹介が null
        ]
        for case, check in cases:
            with self.subTest(check=check):
                self.q("MATCH (x:RecommendationRejection) DETACH DELETE x")
                got, _ = self.run_llm({"recommendations": [case]}, {"recommendations": []},
                                      settings=replace(SETTINGS, llm_retries=0))
                self.assertEqual(got, [])
                self.assertEqual(self.saved(), [])
                self.assertEqual(self.checks(), [check])

    def test_three_books_must_have_different_authors_and_anchor_at_most_twice(self):
        # 候補6 は候補1 と同じ著者（作家1）
        self.cands.append(nb(6, authors=[person("作家1", "a1")], subjects=[WORK]))
        out = [self.good(1), self.good(6), self.good(2), self.good(3)]
        got, _ = self.run_llm({"recommendations": out}, {"recommendations": []})
        self.assertEqual([g["isbn"] for g in got], [nb(1).isbn, nb(2).isbn])
        self.assertCountEqual(self.checks(), ["author_overlap", "anchor_over_limit"])   # 6 は著者、3 は本1 の3冊目

    def test_cherished_anchor_at_most_once(self):
        """思い入れの本を起点にした推薦が2冊ある出力は、2冊目が検証で落ちる。"""
        self.repo.add_cherish(USER, isbn(1), session_id="S1", chosen_from="top_candidates", at=at(30))
        got, llm = self.run_llm({"recommendations": [self.good(1), self.good(2), self.good(5)]},
                                {"recommendations": []})
        self.assertEqual([g["isbn"] for g in got], [nb(1).isbn, nb(5).isbn])
        self.assertEqual(self.checks(), ["cherished_over_limit"])
        path = llm.calls[0]["subgraphs"][nb(1).isbn]["paths"][0]
        self.assertTrue(path["anchor_cherished"])

    def test_content_link_needs_evidence_from_description(self):
        text = "会社を辞めて　転職するまでの迷いと、新しい仕事で見つけたものを描く長編。"
        self.describer = FakeDescriber({nb(1).isbn: text, nb(2).isbn: text})
        ok = self.good(1, link_type="content", evidence_text="会社を辞めて 転職するまでの迷いと",   # 空白はそろえて比べる
                       reason="『本1』を「転職を考えていたときの支え」と話していました。転職までの迷いを描く本です。",
                       grounding_relation_ids=[self.m.id, f"DESCRIPTION:{nb(1).isbn}"])
        bad = self.good(2, link_type="content", evidence_text="転職して成功するまでの実話",       # 内容紹介にない文
                        grounding_relation_ids=[self.m.id])
        got, llm = self.run_llm({"recommendations": [ok, bad]}, {"recommendations": []},
                                settings=replace(SETTINGS, llm_retries=0))
        self.assertEqual([(g["isbn"], g["link_type"]) for g in got], [(nb(1).isbn, "content")])
        self.assertEqual(self.checks(), ["evidence_not_in_description"])
        self.assertEqual(llm.calls[0]["candidates"][0]["description"], text)
        row = self.q("MATCH (r:Recommendation)-[:RECOMMENDS]->(b:Book) "
                     "RETURN r.link_type AS lt, r.evidence_text AS ev, b.description AS d")[0]
        self.assertEqual((row["lt"], row["ev"], row["d"]), ("content", ok["evidence_text"], text))

    def test_content_link_needs_fit(self):
        self.describer = FakeDescriber({nb(1).isbn: "宇宙を旅する少年の冒険をえがいた長いお話です。"})
        rec = self.good(1, link_type="content", evidence_text="宇宙を旅する少年の冒険")
        got, _ = self.run_llm({"recommendations": [rec]}, {"recommendations": []},
                              settings=replace(SETTINGS, llm_retries=0))
        self.assertEqual(got, [])
        self.assertEqual(self.checks(), ["content_low_fit"])

    def test_unparseable_output_saves_nothing(self):
        with self.assertRaises(LLMOutputError):
            self.run_llm("推薦はこちらです", "{\"recs\": 1}")
        self.assertEqual(self.saved(), [])

    def test_progress_reported_in_order(self):
        seen = []
        Recommender(self.repo, FakeLLM({"recommendations": [self.good(1)]}, {"recommendations": []}),
                    searcher=self.search, settings=SETTINGS, now=lambda: NOW).recommend(
            USER, progress=lambda pct, nxt, label, **kw: seen.append((pct, nxt, kw.get("basis_isbns"))))
        pcts = [p for p, _, _ in seen]
        self.assertEqual(pcts, sorted(pcts))
        self.assertLess(max(pcts), 100)
        self.assertEqual(seen[0][2], [isbn(1), isbn(4)])   # 最初に根拠の本を知らせる（本棚で緑に光らせる）

    def test_mock_client_end_to_end(self):
        mock = MockClient()
        mock.DELAY_SECONDS = 0
        got = self.rec(self.search, mock).recommend(USER)
        self.assertEqual(len(got), 3)
        self.assertEqual(len({g["isbn"] for g in got}), 3)
        for g in got:
            self.assertIn(g["quoted_text"], "転職を考えていたときの支えだった")
            self.assertEqual(g["link_type"], "bibliographic")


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

    def test_baseline_never_uses_meaning_paths(self):
        """baseline の利用者では、意味づけ由来の経路（件名・検索語・テーマ）を一切使わない。"""
        m = self.evoc(1)
        self.repo.attach_inferred_links(m.id, [{"id": "s-change", "label": "転職"}], ["転職"])
        search = FakeSearch({("Title", "転職"): [nb(30, title="転職の朝")]})
        cands = self.rec(search).generate_candidates(USER)
        self.assertNotIn("Title", [c[0] for c in search.calls])
        self.assertNotIn(("Subject", "転職"), search.calls)
        self.assertTrue(all(p.kind == "bib" and not p.meaning_ids for c in cands for p in c.paths))

    def test_baseline_strength_is_count_over_three(self):
        cands = {c.isbn: c for c in self.rec(self.search).generate_candidates(USER)}
        self.assertAlmostEqual(cands[nb(1).isbn].paths[0].strength, 2 / 3)   # 作家B は手持ちの2冊が持つ
