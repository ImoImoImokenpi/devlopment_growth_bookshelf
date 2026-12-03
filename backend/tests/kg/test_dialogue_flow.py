"""2段階の対話の進行（graph/kg/dialogue_flow.py。仕様 第5部）。LLM は決まった出力を返す偽物。"""
from dataclasses import replace
from datetime import timedelta

from graph.kg.config import DialogueSettings
from graph.kg.dialogue_flow import DialogueFlow, DialogueFlowError, check_text, first_question
from graph.kg.models import MeaningIn

from .base import USER, KgTestCase, at, book, isbn, person
from .test_recommender import FakeLLM

# 第1段階と第2段階の流れを見るテストは、自由に選ぶ段階を切る（その段階は FreeSelectionTest で見る）
S = DialogueSettings(max_turns_per_cue=2, phase1_time_limit_min=25, cherished_candidates=3, free_selection=False,
                     system_cues=True)
MORE = {"message": "もう少し教えてください", "move_on": False}
NEXT = {"message": "ありがとうございます", "move_on": True}
FIRST = "『本1』『本2』『本3』『本4』と並んでいますね。この並びについて教えてください。"


class FirstQuestionTest(KgTestCase):
    def test_fixed_forms_without_type_words(self):
        self.assertEqual(first_question("outlier", ["料理の本", "夜と霧", "料理の本2"]),
                         "『料理の本』『夜と霧』『料理の本2』と並んでいますね。この並びについて教えてください。")
        self.assertEqual(first_question("interest", [f"本{n}" for n in range(1, 6)]),
                         "『本1』から『本5』までの並びについて、教えてください。")
        self.assertEqual(first_question("density", ["A", "B", "C", "D", "E"]), "『A』『B』『C』など、5冊の本について、聞かせてください。")
        self.assertTrue(first_question("author", ["A", "B"], unread=["B"]).endswith(
            "まだ読んでいない『B』は、どんな期待から置きましたか？"))
        self.assertEqual(first_question("read_completed", ["A"], hopes=["旅に出たい"]),
                         "『A』を読み終えたんですね。読む前は「旅に出たい」とのことでしたが、読んでみてどうでしたか？")
        for t in ("outlier", "transition", "interest", "design", "genre", "author", "density"):
            self.assertEqual(check_text(first_question(t, ["A", "B", "C"]), allowed_titles=["A", "B", "C"],
                                        banned=S.banned_words, max_chars=200), [])

    def test_check_text(self):
        ok = dict(allowed_titles=["本1", "本2"], banned=S.banned_words, max_chars=80)
        self.assertEqual(check_text("そのとき、どんなことがありましたか？", **ok), [])
        self.assertTrue(check_text("同じ作家の本ですね。どうですか？", **ok)[0].startswith("banned_word:作家"))
        self.assertIn("title_not_in_cue", check_text("『本9』はどうですか？", **ok))
        self.assertIn("multiple_questions", check_text("なぜですか？いつですか？", **ok))
        self.assertIn("suggests_reason", check_text("好きだからですか？", **ok))
        self.assertIn("question_in_bridge", check_text("では次へ。どうですか？", **ok, allow_question=False))

    def test_banned_words_exceptions(self):
        """5.5: allowed_words を除いてから禁止語を調べる。深掘りでは直前の持ち主の発話の語は使ってよい。「多い」は禁止語でない。"""
        ok = dict(allowed_titles=["本1"], banned=S.banned_words, max_chars=80, allowed_words=S.allowed_words)
        self.assertEqual(check_text("色々なことがありましたか？", **ok), [])
        self.assertEqual(check_text("どんな景色が浮かびますか？", **ok), [])   # 「景色」の「色」・「浮かび」は禁止語でない
        self.assertTrue(check_text("色が近いですね。どうですか？", **ok)[0].startswith("banned_word:色"))
        self.assertEqual(check_text("その作家のどんなところが好きですか？", **ok, user_text="同じ作家だから並べました"), [])
        self.assertTrue(check_text("その作家のどんなところが好きですか？", **ok)[0].startswith("banned_word:作家"))
        self.assertEqual(check_text("思い出が多いのですね。どんなことがありましたか？", **ok), [])
        self.assertTrue(check_text("たくさん並べていますね。なぜですか？", **ok)[0].startswith("banned_word:たくさん並"))


class DialogueFlowTest(KgTestCase):
    def setUp(self):
        super().setUp()
        # 1段目: 本1〜4、2段目: 本5〜8（著者はすべて別・分類なし → 段ごとに「興味に関する並び」。1段目が先）
        self.setup_user_with_books([book(n, authors=[person(f"作家{n}", f"p{n}")]) for n in range(1, 9)])
        self.shelf([[1, 2, 3, 4], [5, 6, 7, 8]], 1)
        self.repo.create_session(USER, session_id="S1", started_at=at(10))
        self.clock = [at(10)]
        self.llm = FakeLLM(MORE)
        self.seen = []
        self.flow = DialogueFlow(self.repo, self.llm, settings=S, now=lambda: self.clock[0],
                                 on_utterance=lambda *a: self.seen.append(a))

    def tick(self, minutes):
        self.clock[0] += timedelta(minutes=minutes)

    def say(self, *outputs):
        self.llm.outputs = list(outputs)

    def cues(self):
        return self.repo.cues("S1")

    def events(self, action):
        return [e["e"] for e in self.repo.list_events(USER) if e["e"]["action"] == action]

    def confirm_all(self, isbns, kind="evocation"):
        """その対話の持ち主の発話を根拠に、本に確認済みの意味づけを付ける（答えありにする）。"""
        utt = next(u["id"] for u in self.repo.session_utterances("S1") if u["speaker"] == "user")
        if kind == "arrangement":
            m = self.repo.create_meaning(USER, MeaningIn(kind="arrangement", utterance_ids=[utt], book_isbns=isbns,
                                                         reason_text="同じ作家だから", reason_type="author"),
                                         at=self.clock[0])
            self.repo.confirm_meaning(m.id, at=self.clock[0])
            return
        for i in isbns:
            m = self.repo.create_meaning(USER, MeaningIn(kind="evocation", utterance_ids=[utt], book_isbns=[i],
                                                         theme_label="x"), at=self.clock[0])
            self.repo.confirm_meaning(m.id, at=self.clock[0])

    def test_first_question_is_fixed_and_two_turns_then_next(self):
        first = self.flow.start(USER, "S1")
        self.assertEqual((first["type"], first["message"], first["focus_isbns"]),
                         ("question", FIRST, [isbn(n) for n in (1, 2, 3, 4)]))
        self.assertEqual(self.llm.calls, [])                       # 最初の問いに LLM は使わない
        self.say(MORE)
        self.assertFalse(self.flow.reply("S1", "好きな本です")["cluster_done"])
        self.say(MORE)   # LLM がまだ聞こうとしても、2往復で閉じる
        self.assertTrue(self.flow.reply("S1", "同じ頃に読みました")["cluster_done"])
        c1 = next(c for c in self.cues() if c.isbns[0] == isbn(1))
        self.assertEqual((c1.status, c1.turns, c1.cue_type), ("closed", 2, "cluster"))
        with self.assertRaises(DialogueFlowError):
            self.flow.reply("S1", "まだ話す")             # 閉じたきっかけには答えられない
        self.say({"bridge": "お話ありがとうございます。"})
        nxt = self.flow.advance("S1")
        self.assertEqual(nxt["focus_isbns"], [isbn(n) for n in (5, 6, 7, 8)])
        self.assertEqual(nxt["message"], "お話ありがとうございます。『本5』『本6』『本7』『本8』と並んでいますね。"
                                         "この並びについて教えてください。")
        self.assertEqual(next(c for c in self.cues() if c.id == c1.id).status, "answered")
        utts = self.repo.session_utterances("S1")
        self.assertEqual([u["cluster_id"] for u in utts[:5]], [c1.id] * 5)
        self.assertEqual([a[1] for a in self.seen], [u["id"] for u in utts])
        self.assertEqual([e["kind"] for e in self.events("cue_start")], ["cluster", "cluster"])
        self.assertEqual(self.events("cue_end")[0]["turns"], 2)
        # LLM には今のきっかけの本と残りの往復数だけ（型は渡さない）
        self.assertIn("本1", self.llm.calls[0])
        self.assertNotIn("本5", self.llm.calls[0])
        self.assertNotIn("interest", self.llm.calls[0])

    def test_banned_words_fall_back_to_fixed_followup(self):
        self.flow.start(USER, "S1")
        self.say({"message": "同じ作家の本を集めたのですか？", "move_on": False})
        out = self.flow.reply("S1", "好きな本です")
        self.assertEqual(out["message"], "もう少し聞かせてもらえますか？")
        ev = self.events("question_fallback")
        self.assertEqual(len(ev), 1)
        self.assertIn("banned_word", ev[0]["detail"])
        self.assertEqual(len(self.llm.calls), 2)                   # 1回出し直させてから決まった文

    def test_no_meaning_moves_on(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.assertTrue(self.flow.reply("S1", "特に意味はないです")["cluster_done"])

    def test_cue_with_answered_focal_books_is_skipped(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "全部まとめて旅の本です")
        self.confirm_all([isbn(n) for n in range(1, 9)])
        out = self.flow.advance("S1")
        self.assertEqual(out["type"], "cherish")
        self.assertEqual(self.repo.get_session("S1").end_reason, "all_answered")
        self.assertEqual([e["result"] for e in self.events("cue_skipped")], ["already_answered"])
        self.assertEqual(self.events("phase_end")[0]["unasked_books"], 4)
        # 型ごとの集計の材料（scripts/cue_metrics.py）
        rows = sorted(self.repo.cue_outcomes([USER]), key=lambda r: r["focal_isbns"])
        self.assertEqual([(r["cue_type"], r["status"], r["turns"], len(r["meanings"])) for r in rows],
                         [("cluster", "answered", 1, 8), ("cluster", "skipped", 0, 0)])

    def test_arrangement_counts_as_answered_but_is_not_a_seed(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "同じ作家だから並べました")
        self.confirm_all([isbn(n) for n in (1, 2, 3, 4)], kind="arrangement")
        self.assertEqual(set(self.repo.answered_isbns("S1")), {isbn(n) for n in (1, 2, 3, 4)})
        self.assertEqual(self.repo.recommend_meaning_seeds(USER), [])

    def test_phase1_ends_at_time_limit(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "特にないです")
        self.tick(26)
        out = self.flow.advance("S1")
        self.assertEqual(out["type"], "cherish")
        self.assertEqual(self.repo.get_session("S1").end_reason, "time_limit")
        self.assertEqual([e["result"] for e in self.events("cue_skipped")], ["time_limit"])
        ev = self.events("phase_end")[0]
        self.assertEqual((ev["phase"], ev["end_reason"], ev["unasked_books"]), (1, "time_limit", 4))

    def test_all_asked_without_time_limit(self):
        self.flow.s = replace(S, phase1_time_limit_min=None)
        self.flow.start(USER, "S1")
        self.tick(60)
        self.say(NEXT)
        self.flow.reply("S1", "うーん")
        self.say({"bridge": ""}, NEXT)
        self.flow.advance("S1")
        self.flow.reply("S1", "うーん")
        self.assertEqual(self.flow.advance("S1")["type"], "cherish")
        self.assertEqual(self.repo.get_session("S1").end_reason, "all_asked")

    def test_starts_with_selection(self):
        """system_cues = False: 「対話する」で、最初から本棚で選んで話す（システムのきっかけは作らない）。"""
        from graph.kg.dialogue_flow import FREE_TEXT_START
        self.flow.s = replace(S, system_cues=False)
        out = self.flow.start(USER, "S1")
        self.assertEqual((out["type"], out["message"], self.repo.get_session("S1").phase), ("free", FREE_TEXT_START, 3))
        self.assertEqual(self.cues(), [])
        self.assertEqual(self.llm.calls, [])
        q = self.flow.select("S1", [isbn(1), isbn(2)])
        self.assertEqual(q["message"], "選んだ『本1』『本2』は、どんなまとまりですか？")

    def test_select_dormant_book(self):
        """推薦で入ってまだ読んでいない本（眠っている本）も、持ち主が本棚で選べば話せる（2026-12-03）。
        システムのきっかけ・思い入れの候補には今までどおり入れない。"""
        self.repo.set_ownership_states(USER, [{"isbn": isbn(3), "read_status": "unread", "read_status_at": at(9),
                                               "acquired_via": "recommendation"}])
        self.assertNotIn(isbn(3), {b["isbn"] for b in self.repo.shelf_books(USER)})
        self.flow.s = replace(S, system_cues=False)
        self.flow.start(USER, "S1")
        q = self.flow.select("S1", [isbn(3), isbn(1)])
        self.assertEqual((q["type"], q["focus_isbns"]), ("question", [isbn(1), isbn(3)]))
        self.assertIn("『本3』", q["message"])
        self.say(NEXT)
        self.assertTrue(self.flow.reply("S1", "気になって置いた本です")["cluster_done"])
        cands, others = self.flow._cherish_candidates(USER)
        self.assertNotIn(isbn(3), {b["isbn"] for b in cands + others})

    def test_reselect(self):
        """選んだ本について話している途中で「選び直す」と、そのきっかけを飛ばして選べる状態に戻る。"""
        self.flow.s = replace(S, system_cues=False)
        self.flow.start(USER, "S1")
        with self.assertRaises(DialogueFlowError):
            self.flow.reselect("S1")                                  # まだ選んでいない
        self.flow.select("S1", [isbn(1), isbn(2)])
        out = self.flow.reselect("S1")
        self.assertEqual((out["type"], out["message"]), ("free", None))
        self.assertEqual([c.status for c in self.repo.cues("S1") if c.cue_type == "selected"], ["skipped"])
        self.assertEqual(self.events("free_reselect")[0]["shown"], 2)
        q = self.flow.select("S1", [isbn(1)])                         # すぐ選び直せる
        self.assertEqual(q["message"], "選んだ『本1』は、あなたにとってどんな本ですか？")

    def test_free_selection_after_phase1(self):
        """第1段階のあと、持ち主が本棚で選んだ本（段をまたいでよい）について問い、何度でも選べる。「次へ」で第2段階。"""
        self.flow.s = replace(S, free_selection=True)
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "全部まとめて旅の本です")
        self.confirm_all([isbn(n) for n in range(1, 9)])
        free = self.flow.advance("S1")
        self.assertEqual((free["type"], self.repo.get_session("S1").phase), ("free", 3))
        with self.assertRaises(DialogueFlowError):
            self.flow.select("S1", [])
        with self.assertRaises(DialogueFlowError):
            self.flow.select("S1", ["9999999999999"])               # 本棚にない本
        q = self.flow.select("S1", [isbn(6), isbn(2)])               # 段をまたぐ。読み順に並べる
        self.assertEqual((q["type"], q["focus_isbns"], q["phase"]), ("question", [isbn(2), isbn(6)], 3))
        self.assertEqual(q["message"], "選んだ『本2』『本6』は、どんなまとまりですか？")
        with self.assertRaises(DialogueFlowError):
            self.flow.select("S1", [isbn(3)])                        # 話している途中は選べない
        self.say(NEXT)
        self.assertTrue(self.flow.reply("S1", "旅先で買った本です")["cluster_done"])
        again = self.flow.advance("S1")
        self.assertEqual((again["type"], again["message"]), ("free", None))   # 「ほかにもありますか」とは聞かない
        one = self.flow.select("S1", [isbn(3)])
        self.assertEqual(one["message"], "選んだ『本3』は、あなたにとってどんな本ですか？")
        self.say(NEXT)
        self.flow.reply("S1", "特にないです")
        out = self.flow.end_free("S1")
        self.assertEqual((out["type"], self.repo.get_session("S1").phase), ("cherish", 2))
        self.assertEqual([e["detail"] for e in sorted(self.events("free_select"), key=lambda e: e["round"])],
                         [f"{isbn(2)},{isbn(6)}", isbn(3)])
        self.assertEqual(self.events("free_end")[0]["shown"], 2)
        # 進み具合（第1段階のきっかけ）には、選んだきっかけを数えない
        self.assertEqual(again["progress"]["total"], 1)   # 2つ目のまとまりは答えありで飛ばした

    def to_phase2(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "特にないです")
        self.tick(26)
        return self.flow.advance("S1")

    def test_phase2_several_books_written_then_label_confirmed(self):
        q = self.to_phase2()
        self.assertEqual([c["isbn"] for c in q["candidates"]], [isbn(n) for n in (1, 2, 3)])
        self.assertEqual(q["message"], "上の段に『本1』や『本2』を置いていますね。この中に、特に思い入れのある本はありますか？ "
                                       "ほかの段の本でもかまいません。")
        self.tick(3)
        out = self.flow.cherish("S1", [{"isbn": isbn(2), "text": "就職のときに何度も読んだ支えの本"},
                                       {"isbn": isbn(7), "text": "祖父にもらった本"}])
        self.assertEqual(out["type"], "cherish_review")
        self.assertEqual(len(out["meanings"]), 2)
        rows = self.q("MATCH (:User {id: $u})-[c:CHERISHES]->(b:Book) RETURN b.isbn AS i, c.chosen_from AS f "
                      "ORDER BY i", u=USER)
        self.assertEqual([(r["i"], r["f"]) for r in rows], [(isbn(2), "top_candidates"), (isbn(7), "other")])
        # 書いた文は確認待ちの deep の意味づけ。理由・引用は書いた文のまま。ラベルを確かめるまで confirmed にならない
        ms = {m.book_isbns[0]: m for m in self.repo.list_meanings(user_id=USER) if m.phase == "deep"}
        self.assertEqual(set(ms), {isbn(2), isbn(7)})
        m2 = ms[isbn(2)]
        self.assertEqual((str(getattr(m2.status, "value", m2.status)), m2.reason_text, m2.quote_text),
                         ("proposed", "就職のときに何度も読んだ支えの本", "就職のときに何度も読んだ支えの本"))
        with self.assertRaises(DialogueFlowError):
            self.flow.cherish("S1", [{"isbn": isbn(3), "text": "x"}])      # 2回は選べない
        for m in ms.values():
            self.repo.confirm_meaning(m.id, at=self.clock[0])
        self.assertEqual(self.flow.advance("S1"), {"type": "done", "phase": 0})
        self.assertEqual(self.events("phase_end")[1]["cherished_books"], 2)

    def test_phase2_needs_text_for_each_book_and_none(self):
        self.to_phase2()
        with self.assertRaises(DialogueFlowError):
            self.flow.cherish("S1", [{"isbn": isbn(2), "text": "  "}])
        with self.assertRaises(DialogueFlowError):
            self.flow.cherish("S1", [{"isbn": "9789999999999", "text": "x"}])
        self.assertEqual(self.flow.cherish("S1", []), {"type": "done", "phase": 0})
        self.assertEqual(self.q("MATCH ()-[c:CHERISHES]->() RETURN count(c) AS n")[0]["n"], 0)
        self.assertEqual(len(self.events("cherish_none")), 1)

    def test_progress_counts_cues(self):
        first = self.flow.start(USER, "S1")
        self.assertEqual(first["progress"], {"asked": 1, "total": 2, "answered_books": 0, "total_books": 8})

    def test_read_completed_book_is_asked_first(self):
        self.repo.create_question_cue(USER, "read_completed", [isbn(6)], at=at(5))
        first = self.flow.start(USER, "S1")
        self.assertEqual(first["focus_isbns"], [isbn(6)])
        self.assertEqual(first["message"], "『本6』を読み終えたんですね。読んでみてどうでしたか？")
