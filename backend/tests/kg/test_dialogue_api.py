"""2段階の対話を API で通しで動かす（画面と同じ順に呼ぶ）。

開始 → 答え（2往復でまとまりを閉じる）→ まとまりの意味づけの取り出し → 確認 → 次へ → … → 思い入れの本（何冊でも・
本ごとに書く）→ 終わり → 推薦を作る → 1冊ずつ配置して見せる。
LLM はモック（utils/llm_modes.MockClient）、NDL は偽物、知識グラフはテスト用データベース、本棚は SQLite（メモリ）。
今のアプリのグラフ（"neo4j"）に書く関数と評価の記録は差し替えて、本番のデータには触れない。
"""
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import routers.dialogue as dialogue_api
import routers.meanings as meanings_api
import routers.recommendations as rec_api
from database import Base, get_db
from graph.kg.embedding import FixedEmbedder
from graph.kg.meaning_service import MeaningService
from graph.kg.recommender import Recommender
from models import RegisteredBook, ShelfLayout
from participant import resolve_participant_id
from utils.llm_modes import MockClient

from .base import USER, KgTestCase, book, isbn, person
from .test_recommender import SETTINGS, FakeSearch, nb

P1 = person("作家1", "p1")


class DialogueApiTest(KgTestCase):
    def setUp(self):
        super().setUp()
        # 1段目: 本1〜4、2段目: 本5〜8（著者はすべて別）
        self.setup_user_with_books([book(n, authors=[P1 if n == 1 else person(f"作家{n}", f"p{n}")])
                                    for n in range(1, 9)])
        self.shelf([[1, 2, 3, 4], [5, 6, 7, 8]], 1)

        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        db = self.Session()
        for n in range(1, 9):
            db.add(RegisteredBook(isbn=isbn(n), title=f"本{n}", authors="", pages=200, height_mm=180))
            db.add(ShelfLayout(participant_id=USER, period="present", isbn=isbn(n), shelf_index=(n - 1) // 4,
                               order_index=(n - 1) % 4, x_pos=(n - 1) % 4))
        db.commit()
        db.close()

        llm = MockClient()
        llm.DELAY_SECONDS = 0
        self.turns = []
        search = FakeSearch({("Person", "作家1"): [nb(i, authors=[P1]) for i in (1, 2, 3)]})
        self._orig = (rec_api._recommender, meanings_api._service)
        rec_api._recommender = Recommender(self.repo, llm, searcher=search, settings=SETTINGS)
        meanings_api._service = MeaningService(self.repo, llm, FixedEmbedder())
        self.patches = [
            mock.patch.object(dialogue_api, "_LLM_MODE", "mock"),
            mock.patch.object(dialogue_api, "kg_sync_enabled", lambda: True),
            mock.patch.object(dialogue_api, "get_llm_client", lambda: llm),
            mock.patch.object(dialogue_api, "_with_db", lambda fn, *a: fn(*a, None)),
            mock.patch.object(dialogue_api.kg_meaning, "start_session",
                              lambda pid, sid, db: self.repo.create_session(pid, session_id=sid)),
            mock.patch.object(dialogue_api.kg_meaning, "end_session",
                              lambda sid: self.repo.end_session(sid)),
            mock.patch.object(dialogue_api.store, "create_session"),
            mock.patch.object(dialogue_api.store, "add_turn",
                              lambda pid, sid, tid, role, text, **kw: self.turns.append((role, text))),
            mock.patch.object(dialogue_api.store, "get_session_info", return_value={"status": "active"}),
            mock.patch.object(dialogue_api.store, "end_session"),
            mock.patch.object(dialogue_api.evaluation, "close_open_sessions"),
            mock.patch.object(dialogue_api.evaluation, "record_start"),
            mock.patch.object(dialogue_api.evaluation, "take_snapshot"),
            mock.patch("graph.kg.sync.get_repository", return_value=self.repo),
            mock.patch.object(rec_api, "_sync_kg", lambda db, pid: None),
            mock.patch("routers.search.fetch_cover", mock.AsyncMock(return_value=None)),
            mock.patch("graph.main_kg.neo4j_crud.add_book_with_meaning"),
            mock.patch("routers.bookshelf._sync_chain_from_db"),
            mock.patch("graph.main_kg.reading.set_read_status"),
        ]
        for p in self.patches:
            p.start()

        app = FastAPI()
        for r in (dialogue_api.router, meanings_api.router, rec_api.router):
            app.include_router(r)
        app.dependency_overrides[resolve_participant_id] = lambda: USER

        def db_dep():
            d = self.Session()
            try:
                yield d
            finally:
                d.close()
        app.dependency_overrides[get_db] = db_dep
        self.c = TestClient(app)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        rec_api._recommender, meanings_api._service = self._orig
        super().tearDown()

    def post(self, path, body=None, status=200):
        r = self.c.post(path, json=body or {})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def review_and_next(self, sid, step):
        """まとまりを閉じた答え → 取り出し → 全部「当てはまる」で確認 → 次へ（画面と同じ順）。"""
        self.assertTrue(step["cluster_done"])
        cards = self.post("/meanings/extract", {"session_id": sid, "cluster_id": step["cluster_id"]})["meanings"]
        for card in cards:
            body = ({"checks": {b["isbn"]: True for b in card["books"]}} if card["books"] else {"applies": True})
            self.post(f"/meanings/{card['meaning_id']}/confirm", body)
        return self.post(f"/dialogue/{sid}/next"), cards

    def test_starts_with_selection(self):
        """標準の設定: 「対話する」で、最初から本棚で選んで話す。"""
        first = self.post("/dialogue/start")
        self.assertEqual(first["type"], "free")
        self.assertIn("意味づけをしたい本を選んでください", first["message"])
        q = self.post(f"/dialogue/{first['session_id']}/select", {"isbns": [isbn(3)]})
        self.assertEqual(q["message"], "選んだ『本3』は、あなたにとってどんな本ですか？")

    def test_whole_flow(self):
        # システムがまとまりを順に聞く第1段階を入れた設定（system_cues = True）で、通しの流れを見る
        from dataclasses import replace
        from graph.kg.config import load_dialogue_settings
        p = mock.patch("graph.kg.dialogue_flow.load_dialogue_settings",
                       lambda: replace(load_dialogue_settings(), system_cues=True))
        p.start()
        self.addCleanup(p.stop)
        first = self.post("/dialogue/start")
        sid = first["session_id"]
        self.assertEqual((first["type"], first["progress"]), ("question", {"asked": 1, "total": 2, "answered_books": 0, "total_books": 8}))
        self.assertEqual(first["focus_isbns"], [isbn(n) for n in (1, 2, 3, 4)])

        self.assertEqual(first["message"], "『本1』『本2』『本3』『本4』と並んでいますね。この並びについて教えてください。")
        # 1つ目のきっかけ: 2往復で閉じる。作家でまとめた答えは明確な分類なので group（テーマの種類 category）
        step = self.post(f"/dialogue/{sid}/message", {"text": "好きな作家の本を並べています"})
        self.assertFalse(step["cluster_done"])
        step = self.post(f"/dialogue/{sid}/message", {"text": "就職した年に続けて読みました"})
        nxt, cards = self.review_and_next(sid, step)
        self.assertTrue(cards)                                         # きっかけの発話と本から取り出した
        self.assertIn(("group", None), [(c["kind"], c["reason_type"]) for c in cards])
        self.assertNotIn("arrangement", [c["kind"] for c in cards])
        self.assertIn("category", [r["k"] for r in self.q("MATCH (m:Meaning {kind: 'group'}) RETURN m.theme_kind AS k")])
        self.assertTrue(all(set(b["isbn"] for b in c["books"]) <= {isbn(n) for n in (1, 2, 3, 4)} for c in cards))
        self.assertEqual((nxt["type"], nxt["focus_isbns"]), ("question", [isbn(n) for n in (5, 6, 7, 8)]))
        self.assertEqual((nxt["progress"]["asked"], nxt["progress"]["total"]), (2, 2))

        # 2つ目のまとまり: 「特に意味はない」で次へ → 本棚で選んで話す段階
        step = self.post(f"/dialogue/{sid}/message", {"text": "特に意味はないです"})
        free, _ = self.review_and_next(sid, step)
        self.assertEqual(free["type"], "free")
        q = self.post(f"/dialogue/{sid}/select", {"isbns": [isbn(1), isbn(5)]})
        self.assertEqual((q["type"], q["focus_isbns"]), ("question", [isbn(1), isbn(5)]))
        self.post(f"/dialogue/{sid}/free-end", status=409)                      # 話している途中は終われない
        step = self.post(f"/dialogue/{sid}/message", {"text": "特に意味はないです"})
        step = step if step["cluster_done"] else self.post(f"/dialogue/{sid}/message", {"text": "ないです"})
        again, _ = self.review_and_next(sid, step)
        self.assertEqual(again["type"], "free")
        cherish = self.post(f"/dialogue/{sid}/free-end")
        self.assertEqual(cherish["type"], "cherish")
        self.assertEqual([c["isbn"] for c in cherish["candidates"]][:1], [isbn(1)])

        # 書かずに終えることはできない
        self.post(f"/dialogue/{sid}/cherish", {"items": [{"isbn": isbn(1), "text": " "}]}, status=409)
        review = self.post(f"/dialogue/{sid}/cherish", {"items": [
            {"isbn": isbn(1), "text": "転職を考えていたときの支えだった本"},
            {"isbn": isbn(6), "text": "祖父にもらった本"}]})
        self.assertEqual(review["type"], "cherish_review")
        by = {c["books"][0]["isbn"]: c for c in review["meanings"]}
        self.assertEqual((by[isbn(1)]["reason"], by[isbn(1)]["quote"], by[isbn(1)]["status"]),
                         ("転職を考えていたときの支えだった本",) * 2 + ("proposed",))
        # ラベルを1回だけ確かめる: 1冊は「合っている」、もう1冊は「直す」
        self.post(f"/meanings/{by[isbn(1)]['meaning_id']}/confirm", {"checks": {isbn(1): True}})
        fixed = self.post(f"/meanings/{by[isbn(6)]['meaning_id']}/relabel", {"label": "祖父の思い出"})
        self.assertEqual((fixed["meaning"]["label"], fixed["meaning"]["status"], fixed["meaning"]["reason"]),
                         ("祖父の思い出", "confirmed", "祖父にもらった本"))
        done = self.post(f"/dialogue/{sid}/next")
        self.assertEqual(done["type"], "done")
        self.post(f"/dialogue/{sid}/end")
        rows = self.q("MATCH (:User {id: $u})-[c:CHERISHES]->(b) RETURN b.isbn AS i ORDER BY i", u=USER)
        self.assertEqual([r["i"] for r in rows], [isbn(1), isbn(6)])

        # 推薦を作り、1冊ずつ配置して見せる
        recs = self.post(f"/recommendations/generate?session_id={sid}")["recommendations"]
        self.assertTrue(recs)
        for k, r in enumerate(recs, start=1):
            placed = self.post(f"/recommendations/{r['id']}/present")
            self.post(f"/recommendations/{r['id']}/reason_shown")    # 本 → 理由の順に見せる（4.5）
            self.assertTrue(placed["layout_id"])
            got = self.q("MATCH (x:Recommendation {id: $id}) RETURN x.display_order AS o, x.reason_shown_at AS t",
                         id=r["id"])[0]
            self.assertEqual(got["o"], k)
            self.assertIsNotNone(got["t"])
        # 同じ対話でもう一度呼んでも作り直さない（画面の二重の呼び出しに備える）
        again = self.post(f"/recommendations/generate?session_id={sid}")
        self.assertTrue(again["reused"])
        # 発話は今のグラフにも残る（評価の記録用）
        self.assertIn(("user", "転職を考えていたときの支えだった本"), self.turns)
