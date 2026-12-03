"""意味づけの反映（graph/kg/meaning_service.py）。LLM と埋め込みは固定（graph/kg/scenario.py）。

シナリオ（docs/meaning_method.md の8章）の1〜7を確かめる。8・9（推薦）は今回の範囲外。"""
from graph.kg.config import MeaningSettings
from graph.kg.llm_json import LLMOutputError
from graph.kg.meaning_service import MeaningService
from graph.kg.models import BookIn, MeaningIn, SubjectIn
from graph.kg import scenario as sc

from .base import KgTestCase

B = sc.BOOKS


class ScenarioBase(KgTestCase):
    def setUp(self):
        super().setUp()
        self.llm = sc.ScenarioLLM()
        self.svc = MeaningService(self.repo, self.llm, sc.scenario_embedder(), settings=sc.scenario_settings())
        self.sid = sc.build(self.repo, self.svc)

    def extract(self):
        items = self.svc.extract(self.sid)
        return {(x["kind"]): x for x in items}

    def themes_of(self, meaning_id):
        return self.q("MATCH (:Meaning {id: $id})-[:EXPRESSES]->(t:Theme) RETURN t.label AS l", id=meaning_id)

    def events(self, action):
        return [e["e"] for e in self.q("MATCH (e:MeaningEvent {action: $a}) RETURN properties(e) AS e ORDER BY e.at",
                                       a=action)]


class ScenarioTest(ScenarioBase):
    def test_1_extract(self):
        """抽出で M1（group: 深夜特急以外の3冊）、M2（evocation: 深夜特急）、M3（value）ができる。"""
        x = self.extract()
        self.assertEqual(set(x), {"group", "evocation", "value"})
        self.assertEqual({b["isbn"] for b in x["group"]["books"]}, {B["嫌われる勇気"], B["夜と霧"], B["君たちはどう生きるか"]})
        self.assertEqual(x["group"]["label"], sc.M1_THEME)
        self.assertEqual([b["isbn"] for b in x["evocation"]["books"]], [B["深夜特急"]])
        self.assertEqual(x["evocation"]["label"], sc.M2_THEME)
        self.assertEqual(x["value"]["books"], [])
        self.assertTrue(all(x[k]["status"] == "proposed" for k in x))
        self.assertTrue(all(b["status"] == "proposed" for k in x for b in x[k]["books"]))
        self.assertIn("この本たちは『就活で落ち込んだ時期の支え』でまとまっている", x["group"]["text"])
        # 根拠は持ち主の発言だけ
        self.assertEqual(self.q("MATCH (m:Meaning {status: 'proposed'})-[:DERIVED_FROM]->(u:Utterance) "
                                "RETURN DISTINCT u.speaker AS s"), [{"s": "user"}])

    def test_2_rephrase_creates_confirmed_meaning_and_selection_utterance(self):
        """深夜特急のチェックを外して「言葉が少し違う」→ 選んだ文で新しい Meaning が confirmed、
        選んだ文が type=selection の Utterance として残る。"""
        x = self.extract()
        m1 = self.svc.confirm(x["group"]["meaning_id"], checks={b["isbn"]: True for b in x["group"]["books"]})
        self.assertEqual(m1["meaning"]["status"], "confirmed")
        m2 = self.svc.confirm(x["evocation"]["meaning_id"], checks={B["深夜特急"]: False})
        self.assertEqual([b["isbn"] for b in m2["unresolved"]], [B["深夜特急"]])
        options = self.svc.rephrase_options(x["evocation"]["meaning_id"], B["深夜特急"])
        self.assertIn(sc.REPHRASED, options)
        r = self.svc.resolve(x["evocation"]["meaning_id"], B["深夜特急"], "a", text=sc.REPHRASED, source="option")
        new = r["new_meaning"]
        self.assertEqual((new["kind"], new["status"], new["label"]), ("evocation", "confirmed", sc.REPHRASED))
        self.assertEqual([(b["isbn"], b["status"]) for b in new["books"]], [(B["深夜特急"], "confirmed")])
        # 元の M2: その本は rejected、1冊も confirmed がないので無効
        self.assertEqual(r["meaning"]["books"][0]["status"], "rejected")
        self.assertTrue(r["meaning"]["invalid"])
        # SUPERSEDES {isbn}、選んだ文の Utterance（type=selection）
        sup = self.q("MATCH (n:Meaning {id: $n})-[s:SUPERSEDES]->(o:Meaning {id: $o}) RETURN s.isbn AS i",
                     n=new["meaning_id"], o=x["evocation"]["meaning_id"])
        self.assertEqual(sup, [{"i": B["深夜特急"]}])
        utt = self.q("MATCH (:Meaning {id: $n})-[:DERIVED_FROM]->(u:Utterance {type: 'selection'}) "
                     "RETURN u.text AS t, u.speaker AS s", n=new["meaning_id"])
        self.assertEqual(utt, [{"t": sc.REPHRASED, "s": "user"}])
        self.assertEqual([e["result"] for e in self.events("confirm_book") if e.get("isbn") == B["深夜特急"]], ["a"])
        self.assertEqual(self.themes_of(new["meaning_id"]), [{"l": sc.REPHRASED}])

    def test_3_no_meaning_removes_pair_from_question_targets(self):
        """『広辞苑』と『夜と霧』の組で「特に理由はない」→ no_meaning が confirmed、以後この組は問いの対象に出ない。"""
        pair = tuple(sorted((B["広辞苑"], B["夜と霧"])))
        before = [(t.isbn_a, t.isbn_b) for t in self.repo.find_question_targets(sc.USER, limit=20)]
        self.assertIn(pair, before)
        nm = self.svc.no_meaning(self.sid, [B["広辞苑"], B["夜と霧"]])
        self.assertEqual((nm["kind"], nm["status"]), ("no_meaning", "confirmed"))
        after = [(t.isbn_a, t.isbn_b) for t in self.repo.find_question_targets(sc.USER, limit=20)]
        self.assertNotIn(pair, after)
        self.assertEqual(len(after), len(before) - 1)
        self.assertEqual(self.q("MATCH (:Meaning {kind: 'no_meaning'})-[:DERIVED_FROM]->(u:Utterance) "
                                "RETURN u.type AS t, u.text AS x"), [{"t": "selection", "x": "特に理由はない"}])

    def _confirm_m1(self):
        x = self.extract()
        mid = x["group"]["meaning_id"]
        self.svc.confirm(mid, checks={b["isbn"]: True for b in x["group"]["books"]})
        return x, mid

    def test_4_to_6_extension(self):
        """4. M1 の拡張の提案で『旅をする木』が上位に出る（別の段＋テーマの類似）
           5. 『旅をする木』だけ accepted → M1 は4冊。『7つの習慣』『ノルウェイの森』は declined で、2回目に出ない
           6. 2回目の提案を行ったあと、3回目は行われない"""
        x, mid = self._confirm_m1()
        # 深夜特急は「言い直し」で M1 と同じ系統のテーマを持つ（2回目の候補になる）
        self.svc.confirm(x["evocation"]["meaning_id"], checks={B["深夜特急"]: False})
        self.svc.resolve(x["evocation"]["meaning_id"], B["深夜特急"], "a", text=sc.REPHRASED)

        r1 = self.svc.extension(mid)
        self.assertEqual(r1["round"], 1)
        self.assertEqual([b["isbn"] for b in r1["books"]], [B["旅をする木"], B["7つの習慣"], B["ノルウェイの森"]])
        self.assertAlmostEqual(r1["books"][0]["score"], 0.9, places=3)
        self.assertEqual(r1["prompt"], f"『{sc.M1_THEME}』に、ほかにも当てはまる本はありますか？")
        self.assertEqual(self.svc.extension(mid)["books"], r1["books"])      # 答えるまでは同じ提案を出す

        self.svc.decide_extension(mid, accepted=[B["旅をする木"]])
        m1 = self.repo.get_meaning(mid)
        self.assertEqual(len(m1.book_isbns), 4)
        self.assertEqual(m1.book_status[B["旅をする木"]], "confirmed")
        res = {r["i"]: r["r"] for r in self.q(
            "MATCH (:Meaning {id: $id})-[e:EXTENSION_PROPOSED]->(b) RETURN b.isbn AS i, e.result AS r", id=mid)}
        self.assertEqual(res, {B["旅をする木"]: "accepted", B["7つの習慣"]: "declined", B["ノルウェイの森"]: "declined"})
        self.assertEqual(self.q("MATCH (:Meaning {id: $id})-[:DERIVED_FROM]->(u:Utterance {type: 'selection'}) "
                                "RETURN count(u) AS c", id=mid), [{"c": 1}])

        r2 = self.svc.extension(mid)
        self.assertEqual(r2["round"], 2)
        self.assertEqual([b["isbn"] for b in r2["books"]], [B["深夜特急"]])
        self.assertNotIn(B["7つの習慣"], [b["isbn"] for b in r2["books"]])
        self.svc.decide_extension(mid, accepted=[])
        self.assertIsNone(self.svc.extension(mid))                             # 3回目はない
        rounds = [(e["round"], e["shown"]) for e in self.events("extension_round")]
        self.assertEqual(rounds, [(1, 3), (2, 1)])
        ans = [(e["round"], e.get("accepted"), e.get("declined")) for e in self.events("extension_answer")]
        self.assertEqual(ans, [(1, 1, 2), (2, 0, 1)])

    def test_extension_by_book_text_reaches_books_without_meanings(self):
        """3.3 の点数②: 意味づけのない本も、テーマのラベルと書名・件名・内容紹介の類似度で提案に出る。どちらで出たかを残す。"""
        _, mid = self._confirm_m1()
        emb = self.svc.embedder
        emb.vectors["広辞苑"] = emb.vectors[sc.M1_THEME]   # 書名がラベルとそっくり（広辞苑には意味づけがない）
        r1 = self.svc.extension(mid)
        self.assertIn(B["広辞苑"], [b["isbn"] for b in r1["books"]])
        detail = self.events("extension_round")[-1]["detail"]
        self.assertIn(f"{B['広辞苑']}:", detail)
        self.assertTrue(any(x.startswith(B["広辞苑"]) and x.endswith(":text") for x in detail.split(",")))
        self.assertTrue(any(x.startswith(B["旅をする木"]) and x.endswith(":theme") for x in detail.split(",")))

    def test_evocation_extension_makes_a_new_group(self):
        """3.3: evocation は書き換えず、もとの本とチェックした本で新しい group を作って EXTENDS でつなぐ。
        テーマ・理由・根拠の発話は引き継ぎ、次の提案は group に対して行う。"""
        x = self.extract()
        eid = x["evocation"]["meaning_id"]
        self.svc.confirm(eid, checks={B["深夜特急"]: True})
        theme = self.themes_of(eid)
        self.repo.record_extension_proposals(eid, 1, [{"isbn": B["旅をする木"], "score": 0.9},
                                                      {"isbn": B["7つの習慣"], "score": 0.7}])
        r = self.svc.decide_extension(eid, accepted=[B["旅をする木"]])
        gid = r["meaning"]["meaning_id"]
        self.assertNotEqual(gid, eid)
        self.assertEqual(r["extended_from"], eid)
        g, e = self.repo.get_meaning(gid), self.repo.get_meaning(eid)
        self.assertEqual((g.kind, g.status), ("group", "confirmed"))
        self.assertEqual(set(g.book_isbns), {B["深夜特急"], B["旅をする木"]})
        self.assertEqual(e.book_isbns, [B["深夜特急"]])                       # もとの evocation は変えない
        self.assertEqual(self.themes_of(gid), theme)                          # テーマを引き継ぐ
        self.assertEqual(g.reason_text, e.reason_text)
        self.assertTrue(set(e.utterance_ids) <= set(g.utterance_ids))
        self.assertEqual(self.q("MATCH (:Meaning {id: $g})-[:EXTENDS]->(m:Meaning) RETURN m.id AS id", g=gid),
                         [{"id": eid}])
        # 1回目の提案の記録は group に写り、2回目は group について（7つの習慣は declined なので出ない）
        res = {r_["i"]: r_["r"] for r_ in self.q(
            "MATCH (:Meaning {id: $id})-[p:EXTENSION_PROPOSED]->(b) RETURN b.isbn AS i, p.result AS r", id=gid)}
        self.assertEqual(res, {B["旅をする木"]: "accepted", B["7つの習慣"]: "declined"})
        r2 = self.svc.extension(eid)
        if r2 is not None:
            self.assertEqual((r2["meaning_id"], r2["round"]), (gid, 2))
            self.assertNotIn(B["7つの習慣"], [b["isbn"] for b in r2["books"]])

    def test_preference_order_ranks_and_whole_row(self):
        """3.3: 好きな順（arrangement・preference）は、確かめるときの向きと今の並びから順位を付ける。
        同じ段のほかの本を拡張の提案で示し、足したら段全体で付け直す。"""
        u = self.repo.add_utterance(self.sid, "user", "上の段は好きな順に並べています", utterance_id="UT-P")
        row = [B["夜と霧"], B["嫌われる勇気"], B["君たちはどう生きるか"]]        # 1段目の2〜4冊目
        m = self.repo.create_meaning(sc.USER, MeaningIn(kind="arrangement", book_isbns=row, utterance_ids=[u.id],
                                                        reason_text="好きな順に並べている", reason_type="preference"))
        card = self.svc.confirmation(m.id)
        self.assertTrue(card["preference"])
        self.assertIn("好きな順", card["text"])
        self.svc.confirm(m.id, checks={i: True for i in row}, direction="right")   # 右の本ほど好き
        self.assertEqual(self.repo.book_ranks(m.id),
                         {B["君たちはどう生きるか"]: 1, B["嫌われる勇気"]: 2, B["夜と霧"]: 3})
        self.assertEqual(self.repo.get_meaning(m.id).direction, "right")
        # 同じ段のほかの本（広辞苑・深夜特急）をすべて示す。ほかの段の本は出さない
        ext = self.svc.extension(m.id)
        self.assertIn("好きな順", ext["prompt"])
        self.assertEqual({b["isbn"] for b in ext["books"]}, {B["広辞苑"], B["深夜特急"]})
        self.svc.decide_extension(m.id, accepted=[B["広辞苑"], B["深夜特急"]])
        self.assertEqual(self.repo.book_ranks(m.id),
                         {B["深夜特急"]: 1, B["君たちはどう生きるか"]: 2, B["嫌われる勇気"]: 3, B["夜と霧"]: 4,
                          B["広辞苑"]: 5})
        fav = self.repo.favorite_ranks(sc.USER)
        self.assertEqual((fav[B["深夜特急"]]["rank"], fav[B["深夜特急"]]["of"]), (1, 5))
        self.assertEqual(self.events("preference_rank")[-1]["choice"], "right")

    def test_connection_is_not_extended(self):
        u = self.repo.add_utterance(self.sid, "user", "この2冊は同じ頃に読んだ", utterance_id="UT-C")
        m = self.repo.create_meaning(sc.USER, MeaningIn(kind="connection", book_isbns=[B["夜と霧"], B["広辞苑"]],
                                                        utterance_ids=[u.id], reason_text="同じ頃に読んだ",
                                                        status="confirmed"))
        self.assertIsNone(self.svc.extension(m.id))

    def test_second_round_only_after_accepted(self):
        _, mid = self._confirm_m1()
        self.assertIsNotNone(self.svc.extension(mid))
        self.svc.decide_extension(mid, accepted=[])
        self.assertIsNone(self.svc.extension(mid))

    def test_deferred(self):
        _, mid = self._confirm_m1()
        r1 = self.svc.extension(mid)
        self.svc.decide_extension(mid, deferred=True)
        d = self.svc.deferred_extension(sc.USER)
        self.assertEqual((d["meaning_id"], d["books"]), (mid, r1["books"]))
        self.svc.decide_extension(mid, accepted=[B["旅をする木"]])
        self.assertIsNone(self.svc.deferred_extension(sc.USER))
        self.assertEqual(self.q("MATCH (:Meaning {id: $id})-[e:EXTENSION_PROPOSED {result: 'deferred'}]->() "
                                "RETURN count(e) AS c", id=mid), [{"c": 0}])

    def test_7_subject_alignment(self):
        """テーマのラベルが既存の件名と一致 → Theme を作らず ALIGNED_WITH。"""
        self.repo.upsert_book(BookIn(isbn=B["旅をする木"], title="旅をする木",
                                     subjects=[SubjectIn(label="紀行", ndl_auth_id="ndlsh-kikou")]))
        u = self.repo.add_utterance(self.sid, "user", "旅をする木は紀行だね", utterance_id="UT-K")
        m = self.repo.create_meaning(sc.USER, MeaningIn(kind="evocation", book_isbns=[B["旅をする木"]],
                                                        utterance_ids=[u.id], theme_label="紀行",
                                                        theme_kind="taste", reason_text="紀行"))
        themes_before = self.count("MATCH (t:Theme) RETURN count(t) AS c")
        self.svc.confirm(m.id, checks={B["旅をする木"]: True})
        self.assertEqual(self.q("MATCH (:Meaning {id: $id})-[a:ALIGNED_WITH]->(s:Subject) "
                                "RETURN s.ndl_auth_id AS k, a.source AS src, a.score AS score", id=m.id),
                         [{"k": "ndlsh-kikou", "src": "exact", "score": None}])   # 同じ文字なら exact（3.3）
        self.assertEqual(self.themes_of(m.id), [])
        self.assertEqual(self.count("MATCH (t:Theme) RETURN count(t) AS c"), themes_before)
        self.assertEqual(self.events("theme_integration")[-1]["result"], "subject_exact")


class RegroupTest(ScenarioBase):
    """確かめたあとの分け直し（3.3）: 本を足す・もっと細かく分ける（入れ子）。"""

    def _confirm_m1(self):
        x = self.extract()
        mid = x["group"]["meaning_id"]
        self.svc.confirm(mid, checks={b["isbn"]: True for b in x["group"]["books"]})
        return x, mid

    def test_add_any_shelf_book_to_group(self):
        _, mid = self._confirm_m1()
        addable = [b["isbn"] for b in self.svc.addable_books(mid)["books"]]
        self.assertIn(B["広辞苑"], addable)                       # 提案に出ない本も選べる
        self.assertNotIn(B["夜と霧"], addable)                     # もう入っている本は出ない
        r = self.svc.add_books(mid, [B["広辞苑"]])
        m = self.repo.get_meaning(mid)
        self.assertEqual(m.book_status[B["広辞苑"]], "confirmed")
        self.assertEqual(r["added"], [B["広辞苑"]])
        self.assertEqual(self.events("add_books")[-1]["detail"], B["広辞苑"])
        # 選んだ操作は持ち主の発話として残る
        self.assertTrue(self.q("MATCH (:Meaning {id: $id})-[:DERIVED_FROM]->(u:Utterance {type: 'selection'}) "
                               "WHERE u.text STARTS WITH '『広辞苑』も' RETURN u.id AS i", id=mid))
        with self.assertRaises(ValueError):
            self.svc.add_books(mid, [B["夜と霧"]])                 # もう入っている

    def test_add_to_evocation_makes_group(self):
        x = self.extract()
        eid = x["evocation"]["meaning_id"]
        self.svc.confirm(eid, checks={B["深夜特急"]: True})
        r = self.svc.add_books(eid, [B["旅をする木"]])
        self.assertEqual(r["extended_from"], eid)
        g = self.repo.get_meaning(r["meaning"]["meaning_id"])
        self.assertEqual((g.kind, set(g.book_isbns)), ("group", {B["深夜特急"], B["旅をする木"]}))
        # 以後は group に足す
        self.svc.add_books(eid, [B["広辞苑"]])
        self.assertIn(B["広辞苑"], self.repo.get_meaning(g.id).book_isbns)

    def test_refine_keeps_parent(self):
        _, mid = self._confirm_m1()
        r = self.svc.refine(mid, [B["夜と霧"], B["嫌われる勇気"]], "心理学の本")
        cid = r["new_meaning"]["meaning_id"]
        child, parent = self.repo.get_meaning(cid), self.repo.get_meaning(mid)
        self.assertEqual((child.kind, child.status, child.theme_label), ("group", "confirmed", "心理学の本"))
        self.assertEqual(set(child.book_isbns), {B["夜と霧"], B["嫌われる勇気"]})
        self.assertEqual(len([i for i, st in parent.book_status.items() if st == "confirmed"]), 3)   # もとは残る
        self.assertEqual(self.q("MATCH (:Meaning {id: $c})-[:REFINES]->(p:Meaning) RETURN p.id AS p", c=cid),
                         [{"p": mid}])
        # 名前は持ち主の入力（edit の発話）が根拠
        self.assertTrue(self.q("MATCH (:Meaning {id: $c})-[:DERIVED_FROM]->(u:Utterance {type: 'edit', text: '心理学の本'}) "
                               "RETURN u.id AS i", c=cid))
        self.assertEqual(self.themes_of(cid), [{"l": "心理学の本"}])
        # 1冊なら evocation
        one = self.svc.refine(mid, [B["夜と霧"]], "収容所の記録")
        self.assertEqual(self.repo.get_meaning(one["new_meaning"]["meaning_id"]).kind, "evocation")

    def test_rest_after_refine(self):
        """残りの本: 「なんとなく並べている」は arrangement（other）を作ってもとにつなぐ。「このままでよい」は何も作らない。"""
        _, mid = self._confirm_m1()
        self.svc.refine(mid, [B["夜と霧"]], "収容所の記録")
        rest = [B["嫌われる勇気"], B["君たちはどう生きるか"]]
        with self.assertRaises(ValueError):                         # 1冊では選べない
            self.svc.answer_rest(mid, rest[1:], "vague")
        r = self.svc.answer_rest(mid, rest, "vague")
        a = self.repo.get_meaning(r["new_meaning"]["meaning_id"])
        self.assertEqual((a.kind, a.reason_type, a.status, set(a.book_isbns)), ("arrangement", "other", "confirmed", set(rest)))
        self.assertEqual(self.q("MATCH (:Meaning {id: $a})-[:REFINES]->(p) RETURN p.id AS p", a=a.id), [{"p": mid}])
        self.assertIn(B["君たちはどう生きるか"], self.repo.get_meaning(mid).book_isbns)   # もとには入ったまま
        before = self.count("MATCH (m:Meaning) RETURN count(m) AS c")
        self.assertNotIn("new_meaning", self.svc.answer_rest(mid, rest, "keep"))
        self.assertEqual(self.count("MATCH (m:Meaning) RETURN count(m) AS c"), before)
        self.assertEqual([e["result"] for e in self.events("refine_rest")], ["vague", "keep"])
        with self.assertRaises(ValueError):
            self.svc.answer_rest(mid, [B["広辞苑"]], "vague")

    def test_refine_rules(self):
        x, mid = self._confirm_m1()
        all3 = [b["isbn"] for b in x["group"]["books"]]
        for isbns, label in ((all3, "全部"), ([B["広辞苑"]], "外の本"), ([], "空"), ([B["夜と霧"]], " ")):
            with self.assertRaises(ValueError):
                self.svc.refine(mid, isbns, label)
        with self.assertRaises(ValueError):            # 確かめる前は変えられない
            self.svc.refine(x["evocation"]["meaning_id"], [B["深夜特急"]], "旅")
        with self.assertRaises(ValueError):            # value は本がない
            self.svc.add_books(x["value"]["meaning_id"], [B["広辞苑"]])


class ResolveAndRulesTest(ScenarioBase):
    def test_value_confirm_and_reject(self):
        x = self.extract()
        r = self.svc.confirm(x["value"]["meaning_id"], applies=True)
        self.assertEqual(r["meaning"]["status"], "confirmed")
        self.assertEqual(self.themes_of(x["value"]["meaning_id"]), [{"l": sc.M3_THEME}])

    def test_reason_differs_reextracts_for_that_book(self):
        x = self.extract()
        mid = x["group"]["meaning_id"]
        q = self.svc.resolve(mid, B["夜と霧"], "b")
        self.assertIn("夜と霧", q["question"])
        self.llm.calls.clear()
        r = self.svc.resolve(mid, B["夜と霧"], "b", text="夜と霧は大学の授業で読んだ本です")
        self.assertEqual(self.llm.calls, ["extract"])
        self.assertEqual({b["isbn"]: b["status"] for b in r["meaning"]["books"]}[B["夜と霧"]], "rejected")
        # このシナリオの LLM は夜と霧を含む group を返すので、その本についての候補として proposed で残る
        self.assertTrue(all(c["status"] == "proposed" for c in r["created"]))
        self.assertTrue(all(B["夜と霧"] in [b["isbn"] for b in c["books"]] for c in r["created"]))

    def test_no_reason_in_group_creates_no_meaning(self):
        x = self.extract()
        mid = x["group"]["meaning_id"]
        self.svc.confirm(mid, checks={B["嫌われる勇気"]: True, B["夜と霧"]: True, B["君たちはどう生きるか"]: False})
        r = self.svc.resolve(mid, B["君たちはどう生きるか"], "c")
        self.assertEqual({b["isbn"] for b in r["no_meaning"]["books"]},
                         {B["君たちはどう生きるか"], B["嫌われる勇気"], B["夜と霧"]})
        self.assertEqual(r["no_meaning"]["status"], "confirmed")
        self.assertEqual(r["meaning"]["status"], "confirmed")       # ほかの2冊は確かめた

    def test_edit_words_keeps_checks(self):
        """3.3: 確認の画面の「言葉を直す」は、本のチェックはそのままで、ラベルの言い方だけを直す（Utterance（edit）に残す）。"""
        x = self.extract()
        mid = x["group"]["meaning_id"]
        r = self.svc.relabel(mid, "就活のころの支え", confirm=False)
        self.assertEqual(r["meaning"]["status"], "proposed")
        self.assertEqual(r["meaning"]["label"], "就活のころの支え")
        self.assertIn("『就活のころの支え』", r["meaning"]["text"])
        self.assertTrue(all(b["status"] == "proposed" for b in r["meaning"]["books"]))
        self.assertEqual(self.q("MATCH (:Meaning {id: $id})-[:DERIVED_FROM]->(u:Utterance {type: 'edit'}) "
                                "RETURN u.text AS t", id=mid), [{"t": "就活のころの支え"}])
        self.assertEqual(self.events("confirm_book")[-1]["result"], "words_edited")
        # このあと、いつもどおり本ごとにチェックして確かめる
        done = self.svc.confirm(mid, checks={b["isbn"]: True for b in x["group"]["books"]})
        self.assertEqual(done["meaning"]["status"], "confirmed")

    def test_reason_differs_only_once_per_book(self):
        """3.3: b（理由が違う）は1冊につき1回まで。取り出し直した意味づけをまた外したときは、c・d だけを示す。"""
        x = self.extract()
        mid = x["group"]["meaning_id"]
        r = self.svc.resolve(mid, B["夜と霧"], "b", text="夜と霧は大学の授業で読んだ本です")
        again = r["created"][0]
        book = next(b for b in again["books"] if b["isbn"] == B["夜と霧"])
        self.assertEqual(book["options"], ["c", "d"])
        out = self.svc.confirm(again["meaning_id"], checks={B["夜と霧"]: False})
        self.assertEqual(next(u for u in out["unresolved"] if u["isbn"] == B["夜と霧"])["options"], ["c", "d"])
        for opt in ("a", "b"):
            with self.assertRaises(ValueError):
                self.svc.resolve(again["meaning_id"], B["夜と霧"], opt, text="もう一度")
        self.svc.resolve(again["meaning_id"], B["夜と霧"], "d")
        # ほかの本は、これまでどおり a〜d
        self.assertEqual(next(b for b in x["group"]["books"] if b["isbn"] == B["嫌われる勇気"])["options"],
                         ["a", "b", "c", "d"])

    def test_do_not_want_to_answer(self):
        x = self.extract()
        mid = x["evocation"]["meaning_id"]
        self.svc.confirm(mid, checks={B["深夜特急"]: False})
        r = self.svc.resolve(mid, B["深夜特急"], "d")
        self.assertTrue(r["meaning"]["invalid"])
        self.assertEqual(self.count("MATCH (m:Meaning {kind: 'no_meaning'}) RETURN count(m) AS c"), 0)

    def test_resolve_only_unchecked_books(self):
        x = self.extract()
        mid = x["group"]["meaning_id"]
        self.svc.confirm(mid, checks={B["嫌われる勇気"]: True})
        with self.assertRaises(ValueError):
            self.svc.resolve(mid, B["嫌われる勇気"], "d")

    def test_theme_merge_with_existing(self):
        """同じ利用者の既存のテーマと類似度が閾値以上なら、新しいテーマを作らずにつなぐ。"""
        emb = sc.scenario_embedder()
        emb.vectors["しんどい時に読む本"] = emb.vectors["しんどいときに読む"]
        svc = MeaningService(self.repo, self.llm, emb, settings=sc.scenario_settings())
        u = self.repo.add_utterance(self.sid, "user", "これもしんどい時に読む本", utterance_id="UT-M")
        m = self.repo.create_meaning(sc.USER, MeaningIn(kind="evocation", book_isbns=[B["広辞苑"]],
                                                        utterance_ids=[u.id], theme_label="しんどい時に読む本",
                                                        theme_kind="emotion", reason_text="x"))
        svc.confirm(m.id, checks={B["広辞苑"]: True})
        self.assertEqual(self.themes_of(m.id), [{"l": "しんどいときに読む"}])
        e = self.events("theme_integration")[-1]
        self.assertEqual((e["result"], round(e["similarity"], 3)), ("existing_theme", 1.0))

    def test_llm_retry(self):
        self.llm.invalid_first = 2
        self.assertEqual(len(self.svc.extract(self.sid)), 3)
        self.assertEqual(self.llm.calls, ["extract"] * 3)

    def test_llm_gives_up(self):
        self.llm.invalid_first = 3
        with self.assertRaises(LLMOutputError):
            self.svc.extract(self.sid)
        self.assertEqual(self.count("MATCH (m:Meaning {status: 'proposed'}) RETURN count(m) AS c"), 0)

    def test_events_have_timestamps_and_elapsed(self):
        x = self.extract()
        self.svc.confirm(x["value"]["meaning_id"], applies=True, elapsed_ms=1234)
        e = self.events("confirm_book")[-1]
        self.assertEqual((e["result"], e["elapsed_ms"], e["user_id"]), ("confirmed", 1234, sc.USER))
        self.assertIsNotNone(e["at"])

    def test_settings_file(self):
        from graph.kg.config import load_meaning_settings
        s = load_meaning_settings()
        self.assertEqual((s.subject_align_threshold, s.theme_merge_threshold, s.extension_threshold,
                          s.extension_bonus, s.extension_max_rounds), (0.95, 0.80, 0.6, 0.1, 2))
        self.assertIsInstance(MeaningSettings(), MeaningSettings)
