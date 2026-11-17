"""実験の開始（研究者用。repository.start_experiment・routers/research.py）。

何も削除せずに、開始時刻から「今の並びだけ・意味づけなし・推薦なし」の状態で始め直せること。
"""
from datetime import timedelta
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import routers.recommendations as rec_api
import routers.research as research_api
from database import Base, get_db
from graph.kg.models import MeaningIn, RecommendationIn, ResponseIn, ThemeIn
from models import ShelfLayout

from .base import USER, at, isbn
from .test_recommender import RecommenderTestBase


class ExperimentStartTest(RecommenderTestBase):
    def setUp(self):
        super().setUp()   # U1: 本1〜4、対話 S1
        self.shelf([[1, 2], [3]], 1)
        self.shelf([[2, 1], [3, 4]], 5)          # 練習で並べ替えた（[[1,2],[3]] は履歴になる）
        self.m = self.evoc(1)                    # 練習の意味づけ（確認済み）
        self.repo.upsert_book(self.nb(7))
        self.repo.upsert_book(self.nb(8))
        r7 = self.repo.save_recommendation(RecommendationIn(user_id=USER, isbn=self.nb(7).isbn, rank=1, score=1,
                                                            reason_text="r", meaning_ids=[self.m.id], created_at=at(30)))
        self.repo.record_response(r7.id, ResponseIn(response="rejected", at=at(31)))   # 練習で「いらない」
        self.r8 = self.repo.save_recommendation(RecommendationIn(user_id=USER, isbn=self.nb(8).isbn, rank=1, score=1,
                                                                 reason_text="r", meaning_ids=[self.m.id],
                                                                 created_at=at(32)))   # 仮置きのまま
        self.repo.create_question_cue(USER, "accepted", [isbn(1), isbn(2)], at=at(33))
        self.start = at(60)

    @staticmethod
    def nb(n):
        from .test_recommender import nb
        return nb(n)

    def placements(self):
        return self.q("""MATCH (b:Book)-[r:PLACED_IN]->(:Shelf) RETURN b.isbn AS isbn, r.tier AS tier,
                         r.position AS pos, r.valid_from AS f, r.valid_to AS t ORDER BY f, tier, pos""")

    def test_start_restamps_current_placement_and_keeps_history(self):
        before = self.placements()
        out = self.repo.start_experiment(USER, at=self.start)
        self.assertEqual((out["placed"], out["meanings"], out["withdrawn"], out["cues"]), (4, 1, 1, 1))
        after = self.placements()
        self.assertEqual(len(after), len(before) + 4)                   # 何も消えていない
        current = [(p["isbn"], p["tier"], p["pos"]) for p in after if p["t"] is None]
        self.assertEqual(sorted(current), sorted([(isbn(2), 0, 0), (isbn(1), 0, 1), (isbn(3), 1, 0), (isbn(4), 1, 1)]))
        self.assertTrue(all(p["f"] == self.start for p in after if p["t"] is None))   # 開始時刻からの最初の配置
        adj = self.q("MATCH ()-[r:ADJACENT_TO]->() WHERE r.valid_to IS NULL RETURN r.valid_from AS f")
        self.assertTrue(adj and all(a["f"] == self.start for a in adj))
        # 開始の直後の時点では、今の並びだけ・有効な意味づけなし
        snap = self.repo.get_graph_as_of(USER, self.start + timedelta(seconds=1))
        self.assertEqual(len(snap.placements), 4)
        self.assertFalse([m for m in snap.meanings if m.invalid_at is None])

    def test_practice_data_does_not_affect_experiment(self):
        self.repo.start_experiment(USER, at=self.start)
        self.assertEqual(self.repo.recommend_meaning_seeds(USER), [])   # 練習の意味づけは起点にならない
        self.assertEqual(self.repo.user_themes(USER), [])               # 練習のテーマに統合しない
        ex = self.repo.recommend_exclusions(USER)
        self.assertEqual((ex["rejected"], ex["pending"]), ([], []))     # 練習の「いらない」・仮置きは除外しない
        self.assertEqual(self.repo.pending_recommendations(USER), [])
        self.assertIsNone(self.repo.take_question_cue(USER, "S2"))
        self.assertEqual(self.repo.get_recommendation(self.r8.id)["withdrawn_at"], self.start)
        # 終えた練習の意味づけも読み出せる（ended_by を型が受け付けないと、第2段階の候補づくりで落ちた）
        ended = [m for m in self.repo.list_meanings(user_id=USER) if m.ended_by == "experiment_start"]
        self.assertTrue(ended)
        self.assertTrue(all(m.invalid_at == self.start for m in ended))
        # 開始後の意味づけは使える
        s = self.repo.create_session(USER, session_id="S2", started_at=self.start + timedelta(minutes=1))
        self.repo.add_utterance(s.id, "user", "実験の発話", utterance_id="UX", created_at=self.start + timedelta(minutes=2))
        m = self.repo.create_meaning(USER, MeaningIn(kind="evocation", utterance_ids=["UX"], book_isbns=[isbn(2)],
                                                     themes=[ThemeIn(id="TX", label="実験のテーマ")]),
                                     at=self.start + timedelta(minutes=3))
        self.repo.confirm_meaning(m.id, at=self.start + timedelta(minutes=4))
        self.assertEqual([r["meaning_id"] for r in self.repo.recommend_meaning_seeds(USER)], [m.id])
        self.assertEqual([t["id"] for t in self.repo.user_themes(USER)], ["TX"])

    def test_runs_listed_after_start_only(self):
        self.repo.save_recommendation_run(USER, "R-old", condition="proposed", status="ok", error=None,
                                          trace_json="{}", recommendation_ids=[], at=at(40))
        self.repo.start_experiment(USER, at=self.start)
        self.repo.save_recommendation_run(USER, "R-new", condition="proposed", status="ok", error=None,
                                          trace_json="{}", recommendation_ids=[], at=self.start + timedelta(minutes=5))
        start = self.repo.experiment_started_at(USER)
        self.assertEqual([r["id"] for r in self.repo.list_recommendation_runs(USER, since=start)], ["R-new"])
        self.assertEqual(len(self.repo.list_recommendation_runs(USER)), 2)
        users = {u["user_id"]: u for u in self.repo.list_users()}
        self.assertEqual((users[USER]["runs"], users[USER]["experiment_started_at"]), (1, self.start))

    def test_api_removes_provisional_rows_and_marks_old_graph(self):
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        db.add(ShelfLayout(participant_id=USER, period="present", isbn=isbn(1), shelf_index=0, order_index=0, x_pos=0))
        db.add(ShelfLayout(participant_id=USER, period="present", isbn=self.nb(8).isbn, shelf_index=0, order_index=1,
                           x_pos=1, provisional=True, recommendation_id=self.r8.id))
        db.commit()
        db.close()
        app = FastAPI()
        app.include_router(research_api.router)
        app.include_router(rec_api.router)

        def db_dep():
            d = Session()
            try:
                yield d
            finally:
                d.close()
        app.dependency_overrides[get_db] = db_dep
        orig = rec_api._recommender
        rec_api._recommender = mock.Mock(repo=self.repo)
        try:
            research = TestClient(app, headers={"X-Research-Key": "k"})   # 研究者用 API は合言葉が要る
            key = mock.patch.dict("os.environ", {"RESEARCH_KEY": "k"})
            key.start()
            self.addCleanup(key.stop)
            with mock.patch("graph.kg.sync.sync_participant") as sync, \
                 mock.patch("graph.dialogue.store.mark_experiment_start") as mark:
                r = research.post("/research/experiment/start", json={"user_id": USER})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["provisional_removed"], 1)
                sync.assert_called_once()
                self.assertEqual(mark.call_args[0][0], USER)          # 今のアプリのグラフにも開始時刻
            d = Session()
            self.assertEqual([x.isbn for x in d.query(ShelfLayout).all()], [isbn(1)])
            d.close()
            users = research.get("/research/users").json()["users"]
            self.assertIsNotNone(next(u for u in users if u["user_id"] == USER)["experiment_started_at"])
            self.assertEqual(self.q("MATCH (e:MeaningEvent {action: 'experiment_start'}) RETURN count(e) AS c")[0]["c"], 1)
        finally:
            rec_api._recommender = orig
