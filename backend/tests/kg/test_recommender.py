"""推薦（graph/kg/recommender.py。docs/育つ本棚_実装定義.md 第4部）の段階A〜C。
NDL の検索・内容紹介・埋め込み・LLM は偽物を使う。"""
import json
from dataclasses import replace

from graph.kg.config import RecommendSettings
from graph.kg.models import AuthorIn, BookIn, MeaningIn, PersonIn, SeriesIn, SubjectIn, ThemeIn
from graph.kg.recommender import (Candidate, CandidatePath, Problem, Recommender, RecommendError, ThemeCoverage,
                                   allocate, bib_rel_id, description_units, later_volume, split_units)
from utils.llm_modes import MockClient

from .base import USER, KgTestCase, at, book, isbn, person

A, B, C = person("作家A", "pa"), person("作家B", "pb"), person("作家C", "pc")
WORK = SubjectIn(label="職業", ndl_auth_id="s-work")
CHANGE = SubjectIn(label="転職", ndl_auth_id="s-change")
SETTINGS = RecommendSettings(max_per_author=20, llm_retries=0, max_replacements=5)
NOW = at(60)


def nb(n: int, title: str | None = None, authors=(), subjects=(), ndc=None, pub=None) -> BookIn:
    """NDL から見つかる本（まだ知識グラフにない）。"""
    return BookIn(isbn=f"9784000000{n:03d}", title=title or f"候補{n}号",
                  authors=[AuthorIn(person=p, order=i) for i, p in enumerate(authors)],
                  subjects=list(subjects), ndc={"code": ndc} if ndc else None, pub_date=pub)


class FakeSearch:
    """NDL の偽物。table: {(label, value): [BookIn]}、totals: {(label, value): 総件数}。"""
    def __init__(self, table: dict, totals: dict | None = None):
        self.table = table
        self.totals = totals or {}
        self.calls = []

    def __call__(self, label, value, limit, **kw):
        self.calls.append((label, value))
        return list(self.table.get((label, value), []))[:limit]

    def total(self, label, value):
        return self.totals.get((label, value))


class FakeLLM:
    """決まった出力を順に返す（尽きたら最後のものをくり返す）。"""
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def chat(self, system_blocks, messages, max_tokens=1000, json_schema=None):
        try:
            self.calls.append(json.loads(messages[0]["content"]))
        except json.JSONDecodeError:
            self.calls.append(messages[0]["content"])
        out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)


class SchemaLLM:
    """出力の形（json_schema）ごとに関数で答える LLM の偽物。fit(content) と reason(payload) を渡す。"""
    def __init__(self, fit=None, reason=None):
        self.fit, self.reason = fit, reason
        self.calls = {"fit": [], "reason": []}

    def chat(self, system_blocks, messages, max_tokens=1000, json_schema=None):
        props = (json_schema or {}).get("properties", {})
        if "reason_frame" in props:
            payload = json.loads(messages[0]["content"])
            self.calls["reason"].append(payload)
            return json.dumps(self.reason(payload, len(self.calls["reason"])), ensure_ascii=False)
        self.calls["fit"].append(messages[0]["content"])
        return json.dumps(self.fit(messages[0]["content"]), ensure_ascii=False)


def good_reason(payload, n=1):
    """検証を通るつなぎ（①の引用のあとに②。部品はサーバーが入れる）。"""
    if "quote" not in payload:
        return {"reason_frame": "{book}は、{anchor}と{bib}です。"}
    if payload["second"]["kind"] == "evidence":
        return {"reason_frame": "{anchor}について{quote}と話していました。{book}は、{evidence}。"}
    return {"reason_frame": "{anchor}について{quote}と話していました。{book}は、{bib}です。"}


def frame(text):
    return lambda p, n: {"reason_frame": text}


NOT_FIT = {"relation": "なし", "utterance_id": "", "evidence_id": "", "why": "x"}


class FakeDescriber:
    """内容紹介の偽物（isbn → 文。ないものは None）。"""
    def __init__(self, table: dict):
        self.table = table

    def get(self, isbns):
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

    def rec(self, search, llm=None, settings=SETTINGS, now=NOW, describer=None):
        return Recommender(self.repo, llm or SchemaLLM(lambda c: NOT_FIT, good_reason), searcher=search,
                           settings=settings, now=lambda: now, describer=describer, embedder=KeywordEmbedder())

    def facet(self, m, terms=("転職",), subjects=()):
        self.repo.attach_facets(m.id, [{"label": "転職の迷い", "utterance_ids": ["UT1"],
                                        "subjects": [{"id": s.ndl_auth_id, "label": s.label} for s in subjects],
                                        "terms": list(terms)}])
        return self.repo.facets_of(m.id)[0]


class CandidateGenerationTest(RecommenderTestBase):
    def test_no_confirmed_meaning_no_seeds(self):
        self.repo.create_meaning(USER, MeaningIn(kind="evocation", utterance_ids=["UT1"], book_isbns=[isbn(1)],
                                                 themes=[ThemeIn(id="TH1", label="x")]))
        with self.assertRaises(RecommendError):
            self.rec(FakeSearch({})).generate_candidates(USER)

    def test_paths_start_from_meaning_layer(self):
        m = self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])],
                             ("Subject", "職業"): [nb(3, authors=[C], subjects=[WORK])]})
        cands = {c.isbn: c for c in self.rec(search).generate_candidates(USER)}
        self.assertEqual(set(cands), {nb(1).isbn, nb(3).isbn})
        for c in cands.values():
            for p in c.paths:
                self.assertEqual((p.relations[0], p.nodes[0], p.nodes[-1]), (m.id, "Theme:TH1", f"Book:{c.isbn}"))

    def test_facet_paths_and_per_facet_k(self):
        """観点 → 検索語 → 候補（書名・件名に語がそのまま含まれる本だけ）。1つの観点からは per_facet_k 冊まで。"""
        m = self.evoc(4)
        f = self.facet(m, terms=("転職",))
        books = [nb(10 + i, title=f"転職の話その{i}号", authors=[person(f"作家{i}", f"x{i}")], pub=str(2000 + i))
                 for i in range(12)] + [nb(40, title="ある朝", authors=[person("作家Z", "z")])]
        search = FakeSearch({("Title", "転職"): books})
        trace: dict = {}
        cands = self.rec(search, settings=replace(SETTINGS, per_facet_k=8)).generate_candidates(USER, trace=trace)
        meaning = [c for c in cands if not c.has_bib_path]
        self.assertEqual(len(meaning), 8)
        self.assertNotIn(nb(40).isbn, [c.isbn for c in cands])
        self.assertEqual({c.isbn for c in meaning}, {nb(10 + i).isbn for i in range(4, 12)})   # 新しい順に8冊
        p = meaning[0].paths[0]
        self.assertEqual(p.relations[1:], [f"HAS_FACET:{m.id}:{f['id']}", f"HAS_TERM:{f['id']}:転職",
                                           f"MATCHES:{meaning[0].isbn}:転職:title"])
        self.assertEqual(trace["facets"][0]["kept"], 8)
        self.assertIn(("Subject", "転職"), search.calls)                  # 検索語は件名でも探す

    def test_no_facets_condition_uses_bibliographic_paths_only(self):
        m = self.evoc(1)
        self.facet(m, terms=("転職",))
        search = FakeSearch({("Title", "転職"): [nb(30, title="転職の朝", authors=[C])]})
        self.rec(search).generate_candidates(USER, condition="no_facets")
        self.assertNotIn(("Title", "転職"), search.calls)

    def test_connection_either_book_node(self):
        mid = self.confirmed(MeaningIn(kind="connection", utterance_ids=["UT3"], book_isbns=[isbn(2), isbn(4)],
                                       reason_text="どちらも静かな話")).id
        search = FakeSearch({("Person", "作家B"): [nb(5, authors=[B])], ("Person", "作家C"): [nb(6, authors=[C])]})
        cands = {c.isbn: c for c in self.rec(search).generate_candidates(USER)}
        self.assertEqual(set(cands), {nb(5).isbn, nb(6).isbn})
        p5 = cands[nb(5).isbn].paths[0]
        self.assertEqual((p5.anchor_isbn, p5.relations[0], p5.strength), (isbn(2), mid, 1.0))

    def test_exclusions_and_author_cap(self):
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [
            BookIn(isbn=isbn(4), title="本4", authors=[AuthorIn(person=A, order=0)]),
            nb(6, title="本1 : 新装版", authors=[A]), nb(9, authors=[C]),
            nb(10, authors=[A]), nb(11, title="候補10号", authors=[A]), nb(12, authors=[A]), nb(13, authors=[A])]})
        trace: dict = {}
        cands = self.rec(search, settings=replace(SETTINGS, max_per_author=3)).generate_candidates(USER, trace=trace)
        self.assertEqual([c.isbn for c in cands], [nb(10).isbn, nb(12).isbn])   # 同じ書名の候補11は1冊にまとまる
        self.assertEqual(trace["candidates"]["dropped"]["author_cap"], 1)

    def test_ndc_searched_only_when_candidates_are_few(self):
        self.evoc(1)
        many = {("Person", "作家A"): [nb(i, authors=[A]) for i in range(1, 6)],
                ("NDC", "913.6"): [nb(20, authors=[B], ndc="913.6")]}
        search = FakeSearch(many)
        self.rec(search, settings=replace(SETTINGS, ndc_only_when_fewer_than=10)).generate_candidates(USER)
        self.assertEqual(search.calls[-1], ("NDC", "913.6"))
        search = FakeSearch(many)
        self.rec(search, settings=replace(SETTINGS, ndc_only_when_fewer_than=5)).generate_candidates(USER)
        self.assertNotIn(("NDC", "913.6"), search.calls)


class ScoringTest(RecommenderTestBase):
    def scored(self, search, describer=None, settings=SETTINGS):
        r = self.rec(search, settings=settings, describer=describer)
        cands = r.generate_candidates(USER)
        rows = r.seed_rows(USER)
        words = r.words({x["meaning_id"]: x for x in rows})
        r.describe(cands)
        r.stage1(cands, words, "proposed")
        return r, r.score(r.match(USER, cands, words, "proposed"), "proposed")

    def test_strength_counts_books_not_meanings(self):
        """同じ本についての意味づけが1件でも3件でも、テーマの強さは同じ。"""
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]})
        one = self.rec(search).generate_candidates(USER)[0].paths[0].strength
        self.evoc(1, utt="UT2")
        self.evoc(1, utt="UT3", conf=0.2)
        three = self.rec(search).generate_candidates(USER)[0].paths[0].strength
        self.assertAlmostEqual(one, 1 / 3)
        self.assertAlmostEqual(three, one)

    def test_author_shared_closer_than_ndc_only(self):
        """「913.6」だけを共有する候補より、同じ著者を共有する候補の書誌的な近さが高い（idf）。"""
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A], ndc="914")],
                             ("NDC", "913.6"): [nb(2, authors=[C], ndc="913.6")]},
                            totals={("Person", "作家A"): 12, ("NDC", "913.6"): 400000})
        _, ranked = self.scored(search)
        got = {c.isbn: c.best.terms["closeness"] for c in ranked}
        self.assertGreater(got[nb(1).isbn], got[nb(2).isbn])
        self.assertGreater(got[nb(2).isbn], 0)

    def test_flat_range_and_missing_fit(self):
        """差が flat_range 未満の項は全候補で 0.5。内容紹介のない候補の内容の合い方は、その回の正規化した値の
        中央値で補う（4.4.1）。欠損を平均から除いた値（以前のやり方）は relevance_dropped に残す。"""
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A]), nb(2, authors=[A])]},
                            totals={("Person", "作家A"): 12})
        desc = FakeDescriber({nb(1).isbn: "転職の話。"})
        _, ranked = self.scored(search, describer=desc)
        got = {c.isbn: c.best for c in ranked}
        self.assertEqual(got[nb(1).isbn].normalized["strength"], 0.5)     # 同じ意味づけ → 差がない
        self.assertEqual(got[nb(1).isbn].normalized["closeness"], 0.5)
        self.assertIsNone(got[nb(2).isbn].terms["fit"])                     # 欠損
        self.assertEqual(got[nb(2).isbn].imputed, ["fit"])
        self.assertEqual(got[nb(2).isbn].normalized["fit"], got[nb(1).isbn].normalized["fit"])   # 値があるのは1冊なので、その値が中央値
        self.assertEqual(got[nb(1).isbn].imputed, [])
        self.assertAlmostEqual(got[nb(2).isbn].relevance_dropped, 0.5)     # 2項の平均（以前のやり方）

    def test_mmr_similarity_ndc_and_subject(self):
        """4.4.2: 似かた = 同じいちばん細かい NDC 0.5 ＋ 共有する件名 0.5（上限1）。著者は数えない（制約で除く）。"""
        def cand(n, **kw):
            return Candidate(book=nb(n, **kw), paths=[])
        sim = Recommender._sim
        self.assertEqual(sim(cand(1, ndc="913.6"), cand(2, ndc="913.6")), 0.5)
        self.assertEqual(sim(cand(1, subjects=[WORK]), cand(2, subjects=[WORK, CHANGE])), 0.5)
        self.assertEqual(sim(cand(1, ndc="913.6", subjects=[WORK]), cand(2, ndc="913.6", subjects=[WORK])), 1.0)
        self.assertEqual(sim(cand(1, authors=[A]), cand(2, authors=[A])), 0.0)
        self.assertEqual(sim(cand(1, ndc="913.6"), cand(2, ndc="913.68")), 0.0)

    def test_imputed_median_does_not_favor_missing(self):
        """欠損の本は、合い方の低い本より有利にも不利にもならない（中央値）。"""
        self.evoc(1)
        search = FakeSearch({("Person", "作家A"): [nb(i, authors=[A]) for i in (1, 2, 3, 4)]},
                            totals={("Person", "作家A"): 12})
        desc = FakeDescriber({nb(1).isbn: "転職の話。", nb(2).isbn: "転職と仕事の話。", nb(3).isbn: "料理の話。"})
        _, ranked = self.scored(search, describer=desc)
        got = {c.isbn: c.best for c in ranked}
        fits = sorted(got[nb(i).isbn].normalized["fit"] for i in (1, 2, 3))
        self.assertEqual(got[nb(4).isbn].imputed, ["fit"])
        self.assertEqual(got[nb(4).isbn].normalized["fit"], fits[1])         # 3冊の中央値
        self.assertLess(got[nb(4).isbn].relevance, max(got[nb(i).isbn].relevance for i in (1, 2, 3)))


class LaterVolumeTest(RecommenderTestBase):
    def test_later_volume_needs_an_earlier_one(self):
        lower = BookIn(isbn="9784000000901", title="風の谷 下")
        self.assertTrue(later_volume(lower, [], []))                         # 上巻を持っていない
        self.assertFalse(later_volume(lower, [], ["風の谷 上"]))              # 上巻を持っている
        self.assertFalse(later_volume(BookIn(isbn="9784000000902", title="風の谷 上"), [], []))
        v3 = BookIn(isbn="9784000000903", title="旅の記録", series=SeriesIn(title="旅の記録", ordinal=3))
        self.assertTrue(later_volume(v3, [{"id": "title:別", "title": "別", "ordinal": 1}], []))
        self.assertFalse(later_volume(v3, [{"id": v3.series.key, "title": "旅の記録", "ordinal": 1}], []))
        self.assertFalse(later_volume(BookIn(isbn="9784000000904", title="単発の本"), [], []))

    def test_later_volume_is_not_recommended(self):
        self.evoc(1)
        lower = nb(1, title="職業の話 下", authors=[person("作家X", "ax")], subjects=[WORK])
        upper = nb(2, title="職業の話 上", authors=[person("作家Y", "ay")], subjects=[WORK])
        found = self.rec(FakeSearch({("Subject", "職業"): [lower, upper]})).generate_candidates(USER)
        self.assertEqual([c.isbn for c in found], [upper.isbn])


class ThemeCoverageTest(RecommenderTestBase):
    """テーマの網羅（4.4.2）: 上位のテーマに1冊ずつ。テーマが少なければサント・ラグ式で配る。"""

    def cand(self, n, theme, weight, rel, author=None, anchor=None, cherished=False):
        author = author or person(f"作家{n}", f"t{n}")
        c = Candidate(book=nb(n, authors=[author]), paths=[CandidatePath(
            nodes=[f"Book:{anchor or n}", f"Book:{nb(n).isbn}"], relations=["x"], anchor_isbn=anchor or f"A{n}",
            anchor_title="", meaning_ids=["m"], strength=1.0, via=("Person", "k"), theme_key=theme,
            theme_label=theme, theme_weight=weight, theme_cherished=cherished)])
        c.best = c.paths[0]
        c.best.terms = {"closeness": 0.0}
        c.relevance = rel
        return c

    def cov(self, cands, record=True):
        r = self.rec(FakeSearch({}))
        return ThemeCoverage(cands, 3, r._blocked, r._sim, lam=SETTINGS.mmr_lambda, record=record)

    @staticmethod
    def run_loop(cov, fails=()):
        """recommend と同じ回し方（理由が落ちた本は飛ばす）。"""
        chosen, dropped = [], set()
        while len(chosen) < 3:
            c = cov.next(chosen, dropped)
            if c is None:
                break
            if c.isbn in fails:
                dropped.add(c.isbn)
                continue
            chosen.append(c)
        return [c.isbn for c in chosen]

    def test_top_three_themes_one_each(self):
        cands = [self.cand(1, "A", 5, 0.9), self.cand(2, "A", 5, 0.85), self.cand(3, "A", 5, 0.8),
                 self.cand(4, "B", 3, 0.5), self.cand(5, "C", 2, 0.3), self.cand(6, "D", 1, 0.45)]
        self.assertEqual([c.isbn for c in self.cov(cands).plan()], [nb(1).isbn, nb(4).isbn, nb(5).isbn])
        # 網羅を使わなければ、最も強いテーマから続けて出る
        order, _ = self.rec(FakeSearch({})).select(cands)
        self.assertEqual([c.isbn for c in order[:2]], [nb(1).isbn, nb(2).isbn])

    def test_two_themes_sainte_lague(self):
        self.assertEqual(allocate(["A", "B"], {"A": 5, "B": 1}, 3, {}, {"A", "B"}), {"A": 2, "B": 1})
        self.assertEqual(allocate(["A", "B"], {"A": 1, "B": 1}, 3, {}, {"A", "B"}), {"A": 2, "B": 1})   # 同点は並べる順
        cands = [self.cand(1, "A", 5, 0.9), self.cand(2, "A", 5, 0.8), self.cand(3, "A", 5, 0.7),
                 self.cand(4, "B", 1, 0.2), self.cand(5, "B", 1, 0.1)]
        cov = self.cov(cands)
        picked = cov.plan()
        self.assertEqual(sorted(c.isbn for c in picked), [nb(1).isbn, nb(2).isbn, nb(4).isbn])
        self.assertEqual({t["theme_key"]: t["seats_initial"] for t in cov.summary(picked)["themes"]}, {"A": 2, "B": 1})

    def test_one_theme_gives_all_three(self):
        cands = [self.cand(n, "A", 4, 1 - n / 10) for n in range(1, 5)]
        self.assertEqual([c.isbn for c in self.cov(cands).plan()], [nb(1).isbn, nb(2).isbn, nb(3).isbn])

    def test_theme_blocked_by_author_gives_seat_back(self):
        shared = person("同じ作家", "same")
        cands = [self.cand(1, "A", 5, 0.9, author=shared), self.cand(2, "B", 4, 0.5),
                 self.cand(3, "C", 3, 0.4, author=shared), self.cand(4, "D", 1, 0.1)]
        cov = self.cov(cands)
        picked = self.run_loop(cov)
        self.assertEqual(picked, [nb(1).isbn, nb(2).isbn, nb(4).isbn])         # C の枠は D へ
        self.assertIn({"theme_key": "C", "seats": 1, "after_chosen": 1, "reason": "constraints"}, cov.returned)

    def test_failed_reason_is_replaced_within_the_theme(self):
        cands = [self.cand(1, "A", 5, 0.9), self.cand(2, "A", 5, 0.6), self.cand(3, "B", 4, 0.5),
                 self.cand(4, "C", 3, 0.4), self.cand(5, "D", 1, 0.8)]
        self.assertEqual(sorted(self.run_loop(self.cov(cands), fails={nb(1).isbn})),
                         [nb(2).isbn, nb(3).isbn, nb(4).isbn])                # A の次の候補。D（関連度は高い）ではない
        # A に候補が残っていなければ、枠を返して配り直す
        cov = self.cov(cands[:1] + cands[2:])
        self.assertEqual(sorted(self.run_loop(cov, fails={nb(1).isbn})), [nb(3).isbn, nb(4).isbn, nb(5).isbn])
        self.assertEqual([x["reason"] for x in cov.returned if x["theme_key"] == "A"], ["no_candidates"])

    def test_same_input_same_three(self):
        cands = [self.cand(n, "AB"[n % 2], 3 + n % 2, 0.5 + n / 100) for n in range(1, 8)]
        first = [c.isbn for c in self.cov(cands).plan()]
        self.assertEqual(first, [c.isbn for c in self.cov(list(reversed(cands))).plan()])

    def test_cherished_theme_first_on_tie(self):
        cands = [self.cand(1, "A", 2, 0.5), self.cand(2, "B", 2, 0.5, cherished=True),
                 self.cand(3, "C", 2, 0.5), self.cand(4, "D", 2, 0.5)]
        self.assertEqual(self.cov(cands).order, ["B", "A", "C", "D"])

    def test_theme_key_from_graph(self):
        """テーマは選んだ経路の意味づけから: Theme の id・件名に統合したテーマ・テーマのない connection。"""
        self.evoc(1)                                        # テーマ TH1（本1）
        conn = self.confirmed(MeaningIn(kind="connection", utterance_ids=["UT3"], book_isbns=[isbn(2), isbn(4)],
                                        reason_text="どちらも静かな話")).id
        search = FakeSearch({("Person", "作家A"): [nb(1, authors=[A])], ("Person", "作家B"): [nb(5, authors=[B])]})
        cands = {c.isbn: c for c in self.rec(search).generate_candidates(USER)}
        p1, p5 = cands[nb(1).isbn].paths[0], cands[nb(5).isbn].paths[0]
        self.assertEqual((p1.theme_key, p1.theme_weight), ("TH1", 1.0))
        self.assertEqual((p5.theme_key, p5.theme_weight), (f"connection:{conn}", 2.0))
        # テーマの統合で件名（職業）につないだ意味づけ
        m = self.confirmed(MeaningIn(kind="evocation", utterance_ids=["UT2"], book_isbns=[isbn(3)],
                                     theme_label="仕事", reason_text="仕事のこと"))
        self.repo.attach_theme(m.id, "subject", key=WORK.ndl_auth_id)
        search = FakeSearch({("Person", "作家B"): [nb(6, authors=[B])]})
        cands = self.rec(search).generate_candidates(USER)
        keys = {p.theme_key for c in cands for p in c.paths if p.anchor_isbn == isbn(3)}
        self.assertEqual(keys, {f"subject:{WORK.ndl_auth_id}"})

    def test_subject_theme_sources_and_books(self):
        """B1・B5: 件名のテーマは source が exact か embedding のものだけ（llm は数えない）。強さと網羅の重みは、
        どちらもそのテーマの冊数（theme_books）から出す。"""
        ms = []
        for n, src in ((1, "exact"), (3, "embedding")):
            m = self.confirmed(MeaningIn(kind="evocation", utterance_ids=["UT2"], book_isbns=[isbn(n)],
                                         theme_label="仕事", reason_text="仕事のこと"))
            self.repo.attach_theme(m.id, "subject", key=WORK.ndl_auth_id, source=src)
            ms.append(m)
        m3 = self.confirmed(MeaningIn(kind="evocation", utterance_ids=["UT3"], book_isbns=[isbn(4)],
                                      theme_label="職業", reason_text="職業のこと"))
        self.repo.attach_inferred_links(m3.id, [{"id": WORK.ndl_auth_id, "label": "職業"}], [])   # source = llm
        self.assertEqual({r["s"] for r in self.q("MATCH (:Meaning)-[a:ALIGNED_WITH]->(:Subject) RETURN a.source AS s")},
                         {"exact", "embedding", "llm"})
        search = FakeSearch({("Person", "作家A"): [nb(5, authors=[A])], ("Person", "作家B"): [nb(6, authors=[B])],
                             ("Person", "作家C"): [nb(7, authors=[C])]})
        cands = self.rec(search).generate_candidates(USER)
        by_anchor = {p.anchor_isbn: p for c in cands for p in c.paths}
        for n in (1, 3):   # exact と embedding は同じ件名のテーマ（2冊）
            p = by_anchor[isbn(n)]
            self.assertEqual((p.theme_key, p.theme_weight), (f"subject:{WORK.ndl_auth_id}", 2.0))
            self.assertAlmostEqual(p.strength, 2 / 3)
        p4 = by_anchor[isbn(4)]   # llm の件名はテーマに数えず、その意味づけだけのテーマ
        self.assertEqual((p4.theme_key, p4.theme_weight), (f"meaning:{m3.id}", 1.0))
        self.assertAlmostEqual(p4.strength, 1 / 3)
        with self.assertRaises(ValueError):
            self.repo.attach_theme(ms[0].id, "subject", key=WORK.ndl_auth_id, source="llm")

    def test_off_matches_mmr_and_records(self):
        self.evoc(1)
        search = FakeSearch({("Subject", "職業"): [nb(i, authors=[person(f"作家{i}", f"a{i}")], subjects=[WORK])
                                                 for i in range(1, 5)]})
        got = self.rec(search, settings=replace(SETTINGS, theme_coverage=False)).recommend(USER, batch_id="B1")
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(run["theme_coverage"], "off")
        self.assertEqual([g["isbn"] for g in got], run["mmr_order"][:len(got)])
        self.q("MATCH (x:RecommendationRun) DETACH DELETE x")
        on = self.rec(search).recommend(USER, batch_id="B1")
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(run["theme_coverage"], "on")
        self.assertEqual(run["theme_keys"], ["TH1"])
        self.assertEqual(run["allocation"]["themes"][0]["theme_key"], "TH1")
        self.assertIn("no_theme_coverage", run["sensitivity"])
        self.assertEqual({g["theme_key"] for g in on}, {"TH1"})
        self.assertEqual({r["k"] for r in self.q("MATCH (r:Recommendation) WHERE r.theme_key IS NOT NULL "
                                                 "RETURN DISTINCT r.theme_key AS k")}, {"TH1"})


class SelectionTest(RecommenderTestBase):
    def cand(self, n, author, anchor, rel, ndc=None, cherished=False):
        c = Candidate(book=nb(n, authors=[author], ndc=ndc), paths=[CandidatePath(
            nodes=[f"Book:{anchor}", f"Book:{nb(n).isbn}"], relations=["x"], anchor_isbn=anchor, anchor_title="",
            meaning_ids=["m"], strength=1.0, via=("Person", "k"), anchor_cherished=cherished)])
        c.best = c.paths[0]
        c.best.terms = {"closeness": 0.0}
        c.relevance = rel
        return c

    def test_constraints_and_determinism(self):
        r = self.rec(FakeSearch({}))
        cands = [self.cand(1, A, isbn(1), 0.9), self.cand(2, A, isbn(1), 0.85),        # 著者が重なる
                 self.cand(3, B, isbn(1), 0.8), self.cand(4, C, isbn(1), 0.75),        # 同じ起点の3冊目
                 self.cand(5, person("D", "d"), isbn(2), 0.7, cherished=True),
                 self.cand(6, person("E", "e"), isbn(3), 0.65, cherished=True)]        # 思い入れの起点の2冊目
        order, skipped = r.select(cands)
        self.assertEqual([c.isbn for c in order[:3]], [nb(1).isbn, nb(3).isbn, nb(5).isbn])
        self.assertEqual((skipped[nb(2).isbn], skipped[nb(4).isbn], skipped[nb(6).isbn]),
                         ("author_overlap", "same_anchor", "cherished_anchor"))
        self.assertEqual([c.isbn for c in r.select(list(reversed(cands)))[0]], [c.isbn for c in order])

    def test_split_units(self):
        self.assertEqual(split_units("短い文。もう一つ", 40), ["短い文。", "もう一つ"])
        long = "あ" * 30 + "、" + "い" * 30 + "。"
        self.assertEqual(split_units(long, 40), ["あ" * 30 + "、", "い" * 30 + "。"])


class ReasonTest(RecommenderTestBase):
    """理由（4.4.3〜4.4.5）。本は機械的に選び、LLM は理由だけを書く。"""

    def setUp(self):
        super().setUp()
        self.m = self.evoc(1)
        self.cands = [nb(i, authors=[person(f"作家{i}", f"a{i}")], subjects=[WORK]) for i in range(1, 6)]
        self.search = FakeSearch({("Subject", "職業"): self.cands})

    def run_rec(self, reason, fit=lambda c: NOT_FIT, describer=None, settings=SETTINGS, batch_id=None):
        llm = SchemaLLM(fit, reason)
        got = self.rec(self.search, llm, settings=settings, describer=describer).recommend(USER, batch_id=batch_id)
        return got, llm

    def checks(self):
        return [x["check"] for x in self.repo.recommendation_rejections(USER)]

    def test_valid_reason_is_assembled_from_ids(self):
        """2部構成: ①本人の言葉（起点の意味づけの最初の単位）②共有する書誌（選んだ経路の件名）。LLM はつなぎだけ。"""
        got, llm = self.run_rec(good_reason)
        self.assertEqual(len(got), 2)                      # 同じ起点は2冊まで（起点は本1だけ）
        g = got[0]
        self.assertEqual((g["quote_id"], g["link_type"], g["reason_source"]), ("UT1#1", "bibliographic", "llm"))
        self.assertEqual(g["reason_text"], f"『本1』について「転職を考えていたときの支えだった」と話していました。"
                                           f"『{g['title']}』は、同じ件名「職業」が付いた本です。")
        self.assertEqual(g["quoted_text"], "転職を考えていたときの支えだった")
        self.assertEqual(g["grounding"], [self.m.id, bib_rel_id("HAS_SUBJECT", g["isbn"], "s-work")])
        row = self.q("MATCH (r:Recommendation {rank: 1}) RETURN r.quote_id AS q, r.relevance AS rel, "
                     "r.term_values AS tv, r.mmr_score AS mmr, r.reason_source AS src, r.reason_frame AS f")[0]
        self.assertEqual((row["q"], row["src"]), ("UT1#1", "llm"))
        self.assertIn("{quote}", row["f"])
        self.assertIn("closeness", json.loads(row["tv"])["terms"])
        self.assertIsNotNone(row["mmr"])
        sent = llm.calls["reason"][0]
        self.assertEqual(sent["quote"], "転職を考えていたときの支えだった")   # 引用は LLM に選ばせない（1つだけ渡す）
        self.assertEqual(sent["second"], {"kind": "bib", "text": "同じ件名「職業」が付いた本"})
        self.assertNotIn("relations", sent)

    def test_bibliographic_quote_follows_meaning_quote(self):
        """同じ発話から複数の意味づけが出るので、①は意味づけの quote_text と重なる単位を先に選ぶ（なければ最初の単位）。"""
        self.q("MATCH (u:Utterance {id: 'UT1'}) SET u.text = 'ミステリーとホラーが好きで並べています。左にミステリー、右にホラーです。'")
        self.q("MATCH (m:Meaning {id: $id}) SET m.quote_text = '左にミステリー'", id=self.m.id)
        got, _ = self.run_rec(good_reason)
        self.assertEqual((got[0]["quote_id"], got[0]["quoted_text"]), ("UT1#2", "左にミステリー、右にホラーです"))
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(next(x for x in run["rounds"] if x.get("quote_source"))["quote_source"], "meaning_quote")
        self.q("MATCH (x:Recommendation) DETACH DELETE x")
        self.q("MATCH (x:RecommendationRun) DETACH DELETE x")
        self.q("MATCH (m:Meaning {id: $id}) SET m.quote_text = null", id=self.m.id)
        got, _ = self.run_rec(good_reason)
        self.assertEqual(got[0]["quote_id"], "UT1#1")

    def test_facet_path_quotes_the_facet_words(self):
        """観点から探した本の①は、意味づけの抜き出し（「お気に入り」など）ではなく、観点の言葉を含む単位を引用する。
        探し方の説明にも観点を出す。"""
        self.q("MATCH (u:Utterance {id: 'UT1'}) SET u.text = 'ミステリーとホラーが好きで並べています。宇宙の怪談は特に好き。お気に入りです。'")
        self.q("MATCH (m:Meaning {id: $id}) SET m.quote_text = 'お気に入りです'", id=self.m.id)
        self.repo.attach_facets(self.m.id, [{"label": "ホラーの怖さ", "utterance_ids": ["UT1"], "subjects": [],
                                             "terms": ["宇宙"]}])
        search = FakeSearch({("Title", "宇宙"): [nb(20, title="宇宙の夜", authors=[person("作家X", "x")])]})
        # 判定は理由の文（W1 = R:）と対応したので、判定の発話は引用に使えない（観点の言葉で選ぶ）
        fit = lambda c: {"relation": "あり", "utterance_id": "W1", "evidence_id": "E1", "why": "宇宙"}
        llm = SchemaLLM(fit, good_reason)
        got = self.rec(search, llm, describer=FakeDescriber({nb(20).isbn: "宇宙の話。"})).recommend(USER)
        g = next((x for x in got if x["isbn"] == nb(20).isbn), None)
        self.assertIsNotNone(g, self.checks())
        self.assertEqual(g["quoted_text"], "宇宙の怪談は特に好き")
        # 観点のラベル（LLM が作った言葉）は参加者に見せない。探した言葉だけ
        self.assertEqual(g["search_note"], "あなたの『転職の時期を思い出す』という意味づけから、『宇宙』という言葉で探しました。")
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(next(x for x in run["rounds"] if x["isbn"] == nb(20).isbn)["quote_source"], "facet")

    def test_second_part_for_meaning_path_without_content(self):
        """内容紹介を使えない（no_content_check）意味の道の候補も、②を書誌の事実で作れる: 観点の件名で見つけた本は
        その件名（起点の本と共通しないので「同じ」を付けない）、検索語で見つけた本は「書名に「〜」が入った本」。"""
        self.repo.upsert_user(USER, "proposed")
        self.facet(self.m, terms=("宇宙",), subjects=(CHANGE,))
        search = FakeSearch({("Title", "宇宙"): [nb(20, title="宇宙の夜", authors=[person("作家X", "x")])],
                             ("Subject", "転職"): [nb(21, authors=[person("作家Y", "y")], subjects=[CHANGE])]})
        llm = SchemaLLM(lambda c: NOT_FIT, good_reason)
        got = self.rec(search, llm, settings=replace(SETTINGS, theme_coverage=False)).recommend(
            USER, condition="no_content_check", shown=False)
        by = {g["isbn"]: g for g in got}
        self.assertEqual(set(by), {nb(20).isbn, nb(21).isbn})
        self.assertTrue(by[nb(20).isbn]["reason_text"].endswith("『宇宙の夜』は、書名に「宇宙」が入った本です。"))
        self.assertTrue(by[nb(21).isbn]["reason_text"].endswith("『候補21号』は、件名「転職」が付いた本です。"))
        self.assertTrue(by[nb(20).isbn]["grounding"][-1].startswith("MATCHES:"))

    def test_no_double_period_after_marks(self):
        from graph.kg.recommender import REASON_TEMPLATES, ReasonPlan
        p = ReasonPlan(link_type="content", grounding=[], anchor_title="残穢", book_title="営繕かるかや怪異譚",
                       quote={"id": "q", "text": "ホラーが好きなので、並べています。", "meaning_id": "m"},
                       evidence={"id": "e", "text": "ホラー短編を全六話収録!"})
        self.assertEqual(p.fill(REASON_TEMPLATES["content"]),
                         "『残穢』について「ホラーが好きなので、並べています」と話していましたね。『営繕かるかや怪異譚』は、ホラー短編を全六話収録!")

    def test_content_reason_uses_judged_utterance_and_unit(self):
        """第2段の判定が「あり」なら、②は判定の evidence_id の単位（読点で40字以内に区切ったもの）、
        ①は判定の utterance_id（W2 = UT1#1）。"""
        desc = FakeDescriber({nb(1).isbn: "会社を辞めるまでの日々。転職を考えた主人公が、迷いながらも新しい職場で"
                                          "少しずつ自分を取り戻していく、長い長い長い物語です。"})

        def fit(content):
            if "[E2]" in content and "転職を考えた主人公" in content:
                return {"relation": "あり", "utterance_id": "W2", "evidence_id": "E2", "why": "転職"}
            return NOT_FIT
        got, llm = self.run_rec(good_reason, fit=fit, describer=desc)
        g = next(x for x in got if x["isbn"] == nb(1).isbn)
        self.assertEqual((g["link_type"], g["quote_id"], g["evidence_id"]),
                         ("content", "UT1#1", f"DESCRIPTION:{nb(1).isbn}#2-1"))
        self.assertEqual(g["evidence_text"], "転職を考えた主人公が、迷いながらも新しい職場で少しずつ自分を取り戻していく")
        self.assertTrue(g["reason_text"].endswith(f"『候補1号』は、{g['evidence_text']}。"))
        self.assertEqual(g["grounding"], [self.m.id])
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        r = next(x for x in run["rounds"] if x["isbn"] == nb(1).isbn)
        self.assertEqual(r["quote_source"], "judgment")

    def test_judged_reason_sentence_falls_back_to_first_unit(self):
        """判定の utterance_id が理由の文（R:。本人の発話そのものではない）なら、起点の意味づけの最初の単位を引用する。"""
        desc = FakeDescriber({nb(1).isbn: "転職の迷いを描く。"})
        fit = lambda c: {"relation": "あり", "utterance_id": "W1", "evidence_id": "E1", "why": "転職"} \
            if "転職の迷い" in c else NOT_FIT
        got, _ = self.run_rec(good_reason, fit=fit, describer=desc)
        g = next(x for x in got if x["isbn"] == nb(1).isbn)
        self.assertEqual((g["link_type"], g["quote_id"]), ("content", "UT1#1"))
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(next(x for x in run["rounds"] if x["isbn"] == nb(1).isbn)["quote_source"], "first_unit")

    def test_old_sentence_judgment_is_judged_again(self):
        """単位の分け方を変える前の判定（DESCRIPTION:ISBN#n）は、今の単位にない ID なので判定し直す。"""
        desc = FakeDescriber({nb(1).isbn: "転職の迷いを描く。"})
        self.repo.save_fit_judgment(USER, {"meaning_id": self.m.id, "isbn": nb(1).isbn, "relation": "あり",
                                           "utterance_id": "UT1#1", "evidence_id": f"DESCRIPTION:{nb(1).isbn}#1",
                                           "why": "old", "model": "old"}, at=at(50))
        fit = lambda c: {"relation": "あり", "utterance_id": "W2", "evidence_id": "E1", "why": "new"} \
            if "転職の迷い" in c else NOT_FIT
        got, llm = self.run_rec(good_reason, fit=fit, describer=desc)
        self.assertTrue(any("転職の迷い" in c for c in llm.calls["fit"]))
        g = next(x for x in got if x["isbn"] == nb(1).isbn)
        self.assertEqual(g["evidence_id"], f"DESCRIPTION:{nb(1).isbn}#1-1")

    def test_description_units(self):
        text = "短い文。" + "あ" * 30 + "、" + "い" * 20 + "。"
        self.assertEqual(description_units("X", text, 40),
                         [("DESCRIPTION:X#1-1", "短い文。"), ("DESCRIPTION:X#2-1", "あ" * 30 + "、"),
                          ("DESCRIPTION:X#2-2", "い" * 20 + "。")])

    def test_words_in_the_quote_are_not_checked(self):
        """4.4.4: 言葉の検証は LLM が書いたつなぎだけ。本人の言葉の原文に「きっと」や別の書名があっても落とさない。
        つなぎに売り込みの言葉があれば、その理由は捨て、テンプレートの理由で出す。"""
        self.q("MATCH (u:Utterance {id: 'UT1'}) SET u.text = 'きっと『夜と霧』みたいに支えになると思った'")
        got, _ = self.run_rec(good_reason)
        self.assertEqual(len(got), 2)
        self.assertIn("「きっと『夜と霧』みたいに支えになると思った」", got[0]["reason_text"])
        self.assertEqual(got[0]["reason_source"], "llm")
        self.q("MATCH (x:RecommendationRejection) DETACH DELETE x")
        self.q("MATCH (x:Recommendation) DETACH DELETE x")
        got, _ = self.run_rec(frame("{anchor}の{quote}。きっと合う{book}も{bib}です。"))
        self.assertEqual([g["reason_source"] for g in got], ["template", "template"])
        self.assertEqual(self.checks()[0], "pushy")

    def test_same_input_same_books(self):
        """同じ入力で2回推薦すると同じ本になる（LLM の書く文が変わっても）。"""
        first, _ = self.run_rec(good_reason, batch_id="B1")
        second, _ = self.run_rec(frame("{anchor}を{quote}と。{book}も{bib}です。"), batch_id="B1")
        self.assertEqual([g["isbn"] for g in first], [g["isbn"] for g in second])

    def test_broken_frames_fall_back_to_template(self):
        """4.4.4・4.4.5: つなぎが決まりに合わなければ（書き直しても）、テンプレートに原文を差し込んだ理由で出す。本は外さない。"""
        cases = [
            ("{anchor}について話しました。{book}も、{bib}です。", "slot_missing"),
            ("『別の本』と{anchor}について{quote}と。{book}も{bib}です。", "unknown_title_or_name"),
            ("{anchor}について{quote}と。{book}は{evidence}。", "slot_invalid"),
            ("{anchor}は{bib}です。{quote}と話していました。", "slot_order"),
            ("{anchor}について{quote}と。{book}も{bib}です。手に取ってみてください", "not_ending_with_basis"),
            ("{anchor}について" + "あ" * 50 + "{quote}と。{book}も{bib}です。", "connector_too_long"),
            ("{anchor}について{quote}と。{book}も{bib}です。おすすめ", "pushy"),
            ("{anchor}{quote}{book}{bib}", "reason_empty"),
        ]
        for text, check in cases:
            with self.subTest(check=check):
                self.q("MATCH (x:RecommendationRejection) DETACH DELETE x")
                self.q("MATCH (x:Recommendation) DETACH DELETE x")
                got, _ = self.run_rec(frame(text))
                self.assertEqual(len(got), 2)
                self.assertEqual(self.checks()[0], check)
                g = got[0]
                self.assertEqual(g["reason_source"], "template")
                self.assertEqual(g["reason_text"], f"『本1』について「転職を考えていたときの支えだった」と話していましたね。"
                                                   f"『{g['title']}』は、同じ件名「職業」が付いた本です。")

    def test_retry_then_accept(self):
        """書き直しで通れば LLM のつなぎを使う。"""
        def reason(p, n):
            return {"reason_frame": "{anchor}について話しました。"} if n == 1 else good_reason(p)
        got, llm = self.run_rec(reason, settings=replace(SETTINGS, llm_retries=1, parallel_llm=1))
        self.assertEqual(got[0]["reason_source"], "llm")
        self.assertIn("slot_missing", self.checks())

    def test_book_without_quote_is_replaced(self):
        """①（引用できる本人の言葉）が作れない本は、理由を出せないので入れ替える（0冊もありうる）。"""
        self.q("MATCH (u:Utterance {id: 'UT1'}) SET u.text = '支え'")
        got, llm = self.run_rec(good_reason)
        self.assertEqual(got, [])
        self.assertEqual(set(self.checks()), {"no_quote"})
        self.assertEqual(llm.calls["reason"], [])          # 部品が作れないときは LLM を呼ばない

    def test_failed_book_is_replaced_in_mmr_order(self):
        r = self.rec(self.search, SchemaLLM(lambda c: NOT_FIT, good_reason),
                     settings=replace(SETTINGS, theme_coverage=False))   # MMR だけのとき
        orig = r.plan
        r.plan = lambda uid, c, *a: Problem("no_second_part", "x") if c.isbn == nb(1).isbn else orig(uid, c, *a)
        got = r.recommend(USER)
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        order = run["mmr_order"]
        self.assertEqual(order[0], nb(1).isbn)
        self.assertEqual([g["isbn"] for g in got], [i for i in order if i != nb(1).isbn][:2])
        self.assertIn({"isbn": nb(1).isbn, "result": "replaced"}, run["rounds"])

    def test_parallel_gives_same_result(self):
        """NDL の検索・理由を同時に動かしても、順番に動かしたときと同じ本・同じ理由・同じ記録の順になる。"""
        def reason(p, n):
            return {"reason_frame": "x"} if p["book"] == "候補1号" else good_reason(p)

        def rounds():
            runs = self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t ORDER BY x.at DESC, x.id")
            return [{k: r.get(k) for k in ("isbn", "attempt", "result")} for r in json.loads(runs[0]["t"])["rounds"]]

        seq, _ = self.run_rec(reason, batch_id="B1")
        seq_rounds = rounds()
        self.q("MATCH (x:RecommendationRun) DETACH DELETE x")
        par, _ = self.run_rec(reason, batch_id="B1", settings=replace(SETTINGS, parallel_llm=4, parallel_search=3))
        self.assertEqual([(g["isbn"], g["reason_text"]) for g in seq], [(g["isbn"], g["reason_text"]) for g in par])
        self.assertEqual(seq_rounds, rounds())
        self.assertIn("template", [r["result"] for r in seq_rounds])
        self.assertIn("timings", json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"]))

    def test_long_reason_is_kept(self):
        """組み立てた理由が80字を超えても捨てない（字数はプロンプトで頼むだけ）。"""
        got, _ = self.run_rec(frame("{anchor}について{quote}と話していました。" + "あ" * 60 + "{book}も{bib}です。"),
                              settings=replace(SETTINGS, connector_max_chars=100))
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["reason_source"], "llm")
        self.assertGreater(len(got[0]["reason_text"]), 80)

    def test_book_without_cover_is_replaced(self):
        """表紙を取れない本は推薦せず、MMR の順で次の本にする。"""
        r = self.rec(self.search, SchemaLLM(lambda c: NOT_FIT, good_reason),
                     settings=replace(SETTINGS, theme_coverage=False))
        r.cover = lambda i: None if i == nb(1).isbn else f"https://example/{i}.jpg"
        got = r.recommend(USER)
        self.assertEqual([g["isbn"] for g in got], [nb(2).isbn])   # 起点が1冊なので MMR の順は2冊まで
        self.assertEqual(got[0]["cover"], f"https://example/{nb(2).isbn}.jpg")
        run = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertIn({"isbn": nb(1).isbn, "result": "no_cover"}, run["rounds"])

    def test_bibliographic_candidate_with_negative_judgment_uses_bibliography(self):
        """書誌の道の候補は照合で落ちないが、判定が「なし」なら②は内容紹介ではなく共有する書誌になる。"""
        desc = FakeDescriber({nb(1).isbn: "転職の迷いを描く。"})
        got, llm = self.run_rec(good_reason, describer=desc)
        g = next(x for x in got if x["isbn"] == nb(1).isbn)
        self.assertEqual((g["link_type"], g["evidence_text"]), ("bibliographic", None))
        self.assertTrue(llm.calls["fit"])                  # 選ばれた書誌の道の候補を、その時点で判定した

    def test_mock_client_end_to_end(self):
        mock = MockClient()
        mock.DELAY_SECONDS = 0
        got = self.rec(self.search, mock).recommend(USER)
        self.assertTrue(got)
        for g in got:
            self.assertIn(g["quoted_text"], "転職を考えていたときの支えだった")
            self.assertEqual(g["reason_source"], "llm")


class BaselineTest(RecommenderTestBase):
    def setUp(self):
        super().setUp()
        self.repo.upsert_user(USER, "baseline")
        self.search = FakeSearch({("Person", "作家B"): [nb(1, authors=[B]), nb(2, authors=[B])]})

    def test_baseline_uses_bibliography_only(self):
        m = self.evoc(1)
        self.facet(m)
        cands = self.rec(self.search).generate_candidates(USER)
        self.assertTrue(cands)
        for c in cands:
            for p in c.paths:
                self.assertEqual((p.meaning_ids, p.kind, p.strength), ([], "bib", None))

    def test_baseline_reason_without_quote(self):
        llm = SchemaLLM(lambda c: NOT_FIT, frame("{book}は、{anchor}と{bib}です。"))
        got = self.rec(self.search, llm).recommend(USER)
        self.assertEqual(len(got), 1)                      # 2冊は同じ著者なので1冊
        self.assertNotIn("quote", llm.calls["reason"][0])  # baseline には本人の言葉を渡さない
        self.assertRegex(got[0]["reason_text"], rf"^『{got[0]['title']}』は、『本\d』と同じ著者「作家B」の本です。$")
        self.assertEqual((got[0]["quoted_text"], got[0]["reason_source"]), (None, "llm"))
        row = self.q("MATCH (r:Recommendation) RETURN r.condition AS c, COUNT { (r)-[:GROUNDED_IN]->() } AS g")[0]
        self.assertEqual((row["c"], row["g"]), ("baseline", 0))
        trace = json.loads(self.q("MATCH (x:RecommendationRun) RETURN x.trace AS t")[0]["t"])
        self.assertEqual(trace["theme_coverage"], "not_applicable")   # 意味づけがないので網羅は使わない
        self.assertNotIn("allocation", trace)


class FavoriteOrderTest(RecommenderTestBase):
    """好きな順（arrangement・preference）: 順位の高い本を起点にした経路の強さに足し、理由のそばに一文を出す（4.4.1・4.4.3）。"""

    def setUp(self):
        super().setUp()
        self.shelf([[1, 2, 3, 4]], 5)
        self.evoc(1)                                    # テーマ TH1（本1）
        self.evoc(4, utt="UT2", theme="TH2")            # テーマ TH2（本4）
        fav = self.confirmed(MeaningIn(kind="arrangement", utterance_ids=["UT3"],
                                       book_isbns=[isbn(n) for n in (1, 2, 3, 4)],
                                       reason_text="好きな順に並べている", reason_type="preference"))
        self.fav_id = fav.id
        self.repo.set_preference_ranks(fav.id, "right")   # 右の本ほど好き: 本4 が1位、本1 が4位
        self.search = FakeSearch({("Person", "作家A"): [nb(10, authors=[person("作家A", "pa")])],
                                  ("Person", "作家C"): [nb(11, authors=[person("作家C", "pc")])]})

    def test_strength_bonus_by_rank(self):
        cands = self.rec(self.search).generate_candidates(USER)
        by_anchor = {p.anchor_isbn: p for c in cands for p in c.paths}
        b = SETTINGS.preference_bonus
        self.assertAlmostEqual(by_anchor[isbn(4)].strength, 1 / 3 + b * 1.0)        # 1位: 満額
        self.assertAlmostEqual(by_anchor[isbn(1)].strength, 1 / 3 + b * (1 / 4))    # 4位: 4分の1
        self.assertEqual(by_anchor[isbn(4)].anchor_favorite, {"rank": 1, "of": 4, "meaning_id": self.fav_id})

    def test_note_next_to_reason(self):
        got = self.rec(self.search).recommend(USER, batch_id="B1")
        notes = {g["anchor_isbn"]: g["favorite_note"] for g in got}
        self.assertEqual(notes[isbn(4)], "あなたがいちばん好きな本として並べている『本4』をもとに選びました。")
        self.assertEqual(notes[isbn(1)], "あなたが好きな順に並べている本の4番目、『本1』をもとに選びました。")
        row = self.q("MATCH (r:Recommendation)-[:ANCHORED_AT]->(:Book {isbn: $i}) "
                     "RETURN r.favorite_rank AS rank, r.favorite_of AS of, "
                     "EXISTS { (r)-[:GROUNDED_IN]->(:Meaning {id: $m}) } AS grounded", i=isbn(4), m=self.fav_id)[0]
        self.assertEqual((row["rank"], row["of"], row["grounded"]), (1, 4, True))

    def test_no_note_after_the_order_is_withdrawn(self):
        self.q("MATCH (m:Meaning {id: $id}) SET m.invalid_at = datetime()", id=self.fav_id)   # 改められた・取り下げた
        got = self.rec(self.search).recommend(USER, batch_id="B1")
        self.assertTrue(got and all(g["favorite_note"] is None for g in got))


class PatternRouteTest(RecommenderTestBase):
    """型による探し方（4.4.1）: 意味づけの本が当たる並び方の型に合う道の経路を強める。型は Meaning.patterns にも残す。"""

    def setUp(self):
        super().setUp()
        self.shelf([[1, 2]], 5)
        self.m1 = self.evoc(1)
        self.search = FakeSearch({("Person", "作家A"): [nb(10, authors=[person("作家A", "pa")])]})

    def strength(self, patterns):
        r = self.rec(self.search)
        r.patterns = lambda user_id: patterns
        trace = {}
        cands = r.generate_candidates(USER, trace=trace)
        path = next(p for c in cands for p in c.paths if p.anchor_isbn == isbn(1) and p.relations[-1].startswith("WRITTEN_BY"))
        return path, trace

    def test_author_pattern_strengthens_author_route(self):
        base, _ = self.strength([])
        got, trace = self.strength([{"cue_type": "author", "focal_isbns": [isbn(1)]}])
        self.assertAlmostEqual(got.strength, base.strength + SETTINGS.pattern_route_bonus["author"]["WRITTEN_BY"])
        self.assertEqual(trace["meaning_patterns"], {self.m1.id: ["author"]})
        self.assertEqual(self.q("MATCH (m:Meaning {id: $id}) RETURN m.patterns AS p", id=self.m1.id)[0]["p"], ["author"])
        self.assertEqual(self.repo.get_meaning(self.m1.id).patterns, ["author"])   # 型を書いたあとも読み込める

    def test_unexplained_pattern_does_not_touch_bib_route(self):
        base, _ = self.strength([])
        got, _ = self.strength([{"cue_type": "interest", "focal_isbns": [isbn(1), isbn(2)]}])   # 本2は意味づけにない
        self.assertAlmostEqual(got.strength, base.strength)
        got, _ = self.strength([{"cue_type": "design", "focal_isbns": [isbn(1)]}])                # 意味の道だけ強める
        self.assertAlmostEqual(got.strength, base.strength)


class NotesBesideReasonTest(RecommenderTestBase):
    """理由とは別の欄（4.4.6）: 探し方の説明と、本の位置づけ（入門・ステップアップ・続き）。どちらもサーバーが作る。"""

    @staticmethod
    def path(kind, via, value, anchor_title="本1"):
        return CandidatePath(nodes=[], relations=[], anchor_isbn=isbn(1), anchor_title=anchor_title, meaning_ids=["M"],
                             strength=0.5, via=via, kind=kind, via_value=value)

    def test_search_note_forms(self):
        from graph.kg.recommender import search_note
        self.assertEqual(search_note(self.path("meaning", ("Term", "転職"), "転職"), "転職を考えていた時期"),
                         "あなたの『転職を考えていた時期』という意味づけから、『転職』という言葉で探しました。")
        self.assertEqual(search_note(self.path("meaning", ("Subject", "s-work"), "職業"), "転職を考えていた時期"),
                         "あなたの『転職を考えていた時期』という意味づけから、件名『職業』で探しました。")
        self.assertEqual(search_note(self.path("bib", ("Person", "pa"), "作家A"), "転職を考えていた時期"),
                         "あなたの『転職を考えていた時期』という意味づけの本『本1』と、同じ著者（作家A）の本として探しました。")
        self.assertEqual(search_note(self.path("bib", ("NDC", "913.6"), "913.6"), None),
                         "読んだ本『本1』と、同じ分類（913.6）の本として探しました。")

    def test_book_role_kinds(self):
        from graph.kg.recommender import book_role
        intro = Candidate(book=nb(20, title="Python超入門"), paths=[])
        self.assertEqual(book_role(intro, [], [], []), {"type": "intro", "text": "書名に「超入門」とある、入門向けの本です。"})
        intro2 = Candidate(book=nb(21, title="データの話"), paths=[],
                           desc_units=[("DESCRIPTION:x#1", "統計を初めて学ぶ人のための一冊。")])
        r = book_role(intro2, [], [], [])
        self.assertEqual((r["type"], r["evidence_id"]), ("intro", "DESCRIPTION:x#1"))
        self.assertIn("「統計を初めて学ぶ人のための一冊」", r["text"])
        # ステップアップ: 読んだ入門の本と同じ件名で、内容紹介に「実践」
        step = Candidate(book=nb(22, title="仕事の設計", subjects=[WORK]), paths=[],
                         desc_units=[("DESCRIPTION:y#1", "現場で使える実践的な手法をまとめた。")])
        owned = [{"isbn": isbn(1), "title": "はじめての職業論", "description": None,
                  "subject_keys": [WORK.ndl_auth_id], "ndc": None}]
        r = book_role(step, owned, [], [])
        self.assertEqual((r["type"], r["evidence_id"]), ("step_up", "DESCRIPTION:y#1"))
        self.assertEqual(r["text"], "読んだ入門の本『はじめての職業論』と同じ分野（件名『職業』）で、"
                                    "内容紹介に「現場で使える実践的な手法をまとめた」とある本です。")
        self.assertIsNone(book_role(step, [{**owned[0], "title": "職業論"}], [], []))   # 読んだ本が入門でなければ出さない
        # 続き: 持っている巻の次の巻
        seq = Candidate(book=nb(23, title="深夜特急 2"), paths=[])
        self.assertEqual(book_role(seq, [], [], ["深夜特急 1"]),
                         {"type": "sequel", "text": "持っている『深夜特急 1』の次の巻です。"})
        self.assertIsNone(book_role(Candidate(book=nb(24, title="静かな話"), paths=[]), [], [], []))

    def test_notes_are_saved_and_listed(self):
        self.evoc(1)
        search = FakeSearch({("Subject", "職業"): [nb(30, title="職業入門", authors=[person("作家X", "x")],
                                                     subjects=[WORK])]})
        got = self.rec(search).recommend(USER, batch_id="B1")
        self.assertEqual(len(got), 1)
        g = got[0]
        self.assertEqual(g["search_note"], "あなたの『転職の時期を思い出す』という意味づけの本『本1』と、"
                                           "同じ件名『職業』の本として探しました。")
        self.assertEqual((g["role_type"], g["role_note"]), ("intro", "書名に「入門」とある、入門向けの本です。"))
        row = self.q("MATCH (r:Recommendation) RETURN r.search_note AS s, r.role_type AS t, r.role_note AS n")[0]
        self.assertEqual((row["s"], row["t"], row["n"]), (g["search_note"], "intro", g["role_note"]))
        # LLM の書く理由の本文には入れない（別の欄）
        self.assertNotIn("探しました", g["reason_text"])
