"""2段階の対話の進行（graph/kg/dialogue_flow.py。仕様 第5部）。LLM は決まった出力を返す偽物。"""
from dataclasses import replace
from datetime import timedelta

from graph.kg.config import DialogueSettings
from graph.kg.dialogue_flow import DialogueFlow, DialogueFlowError
from graph.kg.models import MeaningIn, ThemeIn

from .base import USER, KgTestCase, at, book, isbn, person
from .test_recommender import FakeLLM

S = DialogueSettings(cluster_size=4, max_turns_per_cluster=2, phase1_time_limit_min=None, followup_rounds=1,
                     cherished_candidates=3, max_turns_phase2=3)
ASK = {"message": "並べているのはなぜですか？", "move_on": False}
MORE = {"message": "もう少し教えてください", "move_on": False}
NEXT = {"message": "ありがとうございます", "move_on": True}


class DialogueFlowTest(KgTestCase):
    def setUp(self):
        super().setUp()
        # 1段目: 本1〜4、2段目: 本5〜8（著者はすべて別・意味づけなし → 段ごとに「意味づけのない本の続き」。1段目が先）
        self.setup_user_with_books([book(n, authors=[person(f"作家{n}", f"p{n}")]) for n in range(1, 9)])
        self.shelf([[1, 2, 3, 4], [5, 6, 7, 8]], 1)
        self.repo.create_session(USER, session_id="S1", started_at=at(10))
        self.clock = [at(10)]
        self.llm = FakeLLM(ASK)
        self.seen = []
        self.flow = DialogueFlow(self.repo, self.llm, settings=S, now=lambda: self.clock[0],
                                 on_utterance=lambda *a: self.seen.append(a))

    def tick(self, minutes):
        self.clock[0] += timedelta(minutes=minutes)

    def say(self, *outputs):
        self.llm.outputs = list(outputs)

    def clusters(self):
        return self.repo.target_clusters("S1")

    def events(self, action):
        return [e["e"] for e in self.repo.list_events(USER) if e["e"]["action"] == action]

    def confirm_all(self, isbns):
        """その対話の持ち主の発話を根拠に、本に確認済みの意味づけを付ける（答えありにする）。"""
        utt = next(u["id"] for u in self.repo.session_utterances("S1") if u["speaker"] == "user")
        for i in isbns:
            m = self.repo.create_meaning(USER, MeaningIn(kind="evocation", utterance_ids=[utt], book_isbns=[i],
                                                         themes=[ThemeIn(label="x")]), at=self.clock[0])
            self.repo.confirm_meaning(m.id, at=self.clock[0])

    def test_two_turns_then_next_cluster(self):
        first = self.flow.start(USER, "S1")
        self.assertEqual((first["type"], first["focus_isbns"]), ("question", [isbn(n) for n in (1, 2, 3, 4)]))
        self.say(MORE)
        self.assertFalse(self.flow.reply("S1", "好きな本です")["cluster_done"])
        self.say(MORE)   # LLM がまだ聞こうとしても、2往復で閉じる
        self.assertTrue(self.flow.reply("S1", "同じ頃に読みました")["cluster_done"])
        c1 = next(c for c in self.clusters() if c.isbns[0] == isbn(1))
        self.assertEqual((c1.status, c1.turns), ("closed", 2))
        with self.assertRaises(DialogueFlowError):
            self.flow.reply("S1", "まだ話す")             # 閉じたまとまりには答えられない
        self.say(ASK)
        nxt = self.flow.advance("S1")
        self.assertEqual(nxt["focus_isbns"], [isbn(n) for n in (5, 6, 7, 8)])
        self.assertEqual(next(c for c in self.clusters() if c.id == c1.id).status, "answered")
        # 発話は確定スキーマにまとまりの id つきで残り、今のグラフにも同じ ID で渡す
        utts = self.repo.session_utterances("S1")
        self.assertEqual([u["cluster_id"] for u in utts[:5]], [c1.id] * 5)
        self.assertEqual([a[1] for a in self.seen], [u["id"] for u in utts])
        self.assertEqual(len(self.events("cluster_start")), 2)
        self.assertEqual(self.events("cluster_end")[0]["turns"], 2)
        # LLM には今のまとまりの本と残りの往復数だけを渡す
        self.assertIn("本1", self.llm.calls[0])
        self.assertNotIn("本5", self.llm.calls[0])
        self.assertIn("# 残りの往復\n2", self.llm.calls[0])

    def test_no_meaning_moves_on(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.assertTrue(self.flow.reply("S1", "特に意味はないです")["cluster_done"])

    def test_phase1_ends_when_all_answered(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "どれも旅の本です")
        self.confirm_all([isbn(n) for n in range(1, 9)])
        out = self.flow.advance("S1")
        self.assertEqual(out["type"], "cherish")
        s = self.repo.get_session("S1")
        self.assertEqual((s.phase, s.end_reason), (2, "all_answered"))
        self.assertEqual(self.events("phase_end")[0]["unasked_books"], 4)

    def test_phase1_ends_at_time_limit_when_set(self):
        self.flow.s = replace(S, phase1_time_limit_min=25)
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "特にないです")
        self.tick(26)
        out = self.flow.advance("S1")
        self.assertEqual(out["type"], "cherish")
        self.assertEqual(self.repo.get_session("S1").end_reason, "time_limit")
        ev = self.events("phase_end")[0]
        self.assertEqual((ev["phase"], ev["end_reason"], ev["unasked_books"]), (1, "time_limit", 4))

    def test_no_time_limit_and_unanswered_books_are_asked_again_once(self):
        self.flow.start(USER, "S1")
        self.tick(60)                                   # 上限なし: 時間がたっても第1段階のまま
        self.say(NEXT)
        self.flow.reply("S1", "うーん")
        self.say(ASK)
        self.assertEqual(self.flow.advance("S1")["focus_isbns"], [isbn(n) for n in (5, 6, 7, 8)])
        self.say(NEXT)
        self.flow.reply("S1", "うーん")
        self.confirm_all([isbn(5), isbn(6), isbn(7), isbn(8)])
        self.say(ASK)
        again = self.flow.advance("S1")                 # 答えのない本1〜4を聞き直す
        self.assertEqual((again["type"], again["focus_isbns"]), ("question", [isbn(n) for n in (1, 2, 3, 4)]))
        self.assertIn("まだ意味づけが確かめられていない", self.llm.calls[-1])
        self.assertEqual(again["progress"]["answered_books"], 4)
        self.say(NEXT)
        self.flow.reply("S1", "うーん")
        out = self.flow.advance("S1")                   # 聞き直しは1回まで
        self.assertEqual(out["type"], "cherish")
        self.assertEqual(self.repo.get_session("S1").end_reason, "all_asked")

    def test_cluster_whose_books_are_all_answered_is_skipped(self):
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "全部まとめて旅の本です")
        self.confirm_all([isbn(n) for n in (1, 2, 3, 4, 5, 6)])
        self.say(ASK)
        nxt = self.flow.advance("S1")
        self.assertEqual(nxt["focus_isbns"], [isbn(n) for n in (5, 6, 7, 8)])   # 7・8 に答えがないので聞く
        self.confirm_all([isbn(7), isbn(8)])
        self.say(NEXT)
        self.flow.reply("S1", "はい")
        self.assertEqual(self.flow.advance("S1")["type"], "cherish")

    def to_phase2(self):
        self.flow.s = replace(S, phase1_time_limit_min=25)
        self.flow.start(USER, "S1")
        self.say(NEXT)
        self.flow.reply("S1", "特にないです")
        self.tick(26)
        return self.flow.advance("S1")

    def test_phase2_fixed_question_and_several_books_with_written_text(self):
        q = self.to_phase2()
        # 上の段の読んだ本から3冊（決まった文。LLM は使わない）
        self.assertEqual([c["isbn"] for c in q["candidates"]], [isbn(n) for n in (1, 2, 3)])
        self.assertEqual(q["message"], "上の段に『本1』や『本2』を置いていますね。この中に、特に思い入れのある本はありますか？ "
                                       "ほかの段の本でもかまいません。")
        self.assertIn(isbn(6), [b["isbn"] for b in q["others"]])
        n_calls = len(self.llm.calls)
        self.tick(3)
        done = self.flow.cherish("S1", [{"isbn": isbn(2), "text": "就職のときに何度も読んだ支えの本"},
                                        {"isbn": isbn(7), "text": "祖父にもらった本"}])
        self.assertEqual(done, {"type": "done", "phase": 0})
        self.assertEqual(len(self.llm.calls), n_calls)                  # LLM は使わない
        rows = self.q("MATCH (:User {id: $u})-[c:CHERISHES]->(b:Book) RETURN b.isbn AS i, c.chosen_from AS f "
                      "ORDER BY i", u=USER)
        self.assertEqual([(r["i"], r["f"]) for r in rows], [(isbn(2), "top_candidates"), (isbn(7), "other")])
        self.assertEqual(sorted(e["choice"] for e in self.events("cherish_choice")), ["other", "top_candidates"])
        # 書いた文は、その本の確定の意味づけ（phase = deep）。根拠はその文の発話
        ms = {m.book_isbns[0]: m for m in self.repo.list_meanings(user_id=USER) if m.phase == "deep"}
        self.assertEqual(set(ms), {isbn(2), isbn(7)})
        m2 = ms[isbn(2)]
        self.assertEqual((m2.status.value if hasattr(m2.status, "value") else m2.status, m2.quote_text),
                         ("confirmed", "就職のときに何度も読んだ支えの本"))
        said = {u["id"]: u["text"] for u in self.repo.session_utterances("S1")}
        self.assertEqual(said[m2.utterance_ids[0]], "就職のときに何度も読んだ支えの本")
        self.assertEqual([e["phase"] for e in self.events("phase_end")], [1, 2])
        self.assertEqual(self.events("phase_end")[1]["cherished_books"], 2)

    def test_phase2_needs_text_for_each_book(self):
        self.to_phase2()
        with self.assertRaises(DialogueFlowError):
            self.flow.cherish("S1", [{"isbn": isbn(2), "text": "  "}])
        with self.assertRaises(DialogueFlowError):
            self.flow.cherish("S1", [{"isbn": "9789999999999", "text": "x"}])
        self.assertEqual(self.q("MATCH ()-[c:CHERISHES]->() RETURN count(c) AS n")[0]["n"], 0)

    def test_phase2_none(self):
        self.to_phase2()
        self.assertEqual(self.flow.cherish("S1", []), {"type": "done", "phase": 0})
        self.assertEqual(self.q("MATCH ()-[c:CHERISHES]->() RETURN count(c) AS n")[0]["n"], 0)
        self.assertEqual(len(self.events("cherish_none")), 1)
        with self.assertRaises(DialogueFlowError):
            self.flow.cherish("S1", [{"isbn": isbn(1), "text": "x"}])

    def test_progress_counts_asked_clusters(self):
        first = self.flow.start(USER, "S1")
        self.assertEqual(first["progress"], {"asked": 1, "total": 2, "answered_books": 0, "total_books": 8})

    def test_read_completed_book_is_asked_first(self):
        self.repo.create_question_cue(USER, "read_completed", [isbn(6)], at=at(5))
        first = self.flow.start(USER, "S1")
        self.assertEqual(first["focus_isbns"], [isbn(6)])
        self.assertIn("読み終えました", self.llm.calls[0])
        rest = [c for c in self.clusters() if c.kind == "even"]
        self.assertNotIn(isbn(6), [i for c in rest for i in c.isbns])     # 同じ本を2回聞かない
