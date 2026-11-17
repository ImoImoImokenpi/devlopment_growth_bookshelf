"""推薦 API（routers/recommendations.py）: 仮置き（段階D）と反応（段階E）。

本棚は SQLite（メモリ）、知識グラフはテスト用データベース。今のアプリのグラフ（"neo4j"）に書く関数と、
NDL・表紙の取得は差し替えて、本番のデータには触れない。
"""
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import routers.recommendations as api
from database import Base, get_db
from graph.kg.models import MeaningIn, ThemeIn
from graph.kg.recommender import Recommender
from models import RegisteredBook, ShelfLayout
from participant import resolve_participant_id

from .base import USER, KgTestCase, at, book, isbn
from graph.kg.recommender import bib_rel_id

from .base import person
from .test_recommender import SETTINGS, WORK, A, B, FakeLLM, FakeSearch, nb


class RecommendationsApiTest(KgTestCase):
    def setUp(self):
        super().setUp()
        # 知識グラフ: 手持ち 1〜4（1 は作家A・件名「職業」、2 は作家B）、本1・本2 に確認済みの意味づけ
        self.setup_user_with_books([book(1, authors=[A], subjects=[WORK]), book(2, authors=[B]), book(3), book(4)])
        s = self.repo.create_session(USER, session_id="S1", started_at=at(10))
        self.repo.add_utterance(s.id, "user", "転職を考えていたときの支えだった", utterance_id="UT1", created_at=at(11))
        self.m, self.m2 = (self.repo.confirm_meaning(self.repo.create_meaning(USER, MeaningIn(
            kind="evocation", utterance_ids=["UT1"], book_isbns=[isbn(n)],
            themes=[ThemeIn(id="TH1", label="転職の時期")])).id) for n in (1, 2))

        # 本棚（SQLite）: 1行目に 1・2、2行目に 3・4
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        db = self.Session()
        for n, (row, col) in zip((1, 2, 3, 4), ((0, 0), (0, 1), (1, 0), (1, 1))):
            db.add(RegisteredBook(isbn=isbn(n), title=f"本{n}", authors="", pages=200, height_mm=180))
            db.add(ShelfLayout(participant_id=USER, period="present", isbn=isbn(n), shelf_index=row,
                               order_index=col, x_pos=col))
        db.commit()
        db.close()

        # 候補1〜4: 件名「職業」で本1 から（著者はそれぞれ別）。候補5: 作家B で本2 から
        self.llm = FakeLLM({"recommendations": [self.good(i) for i in (1, 2, 5)]})
        self.search = FakeSearch({
            ("Subject", "職業"): [nb(i, authors=[person(f"作家{i}", f"a{i}")], subjects=[WORK]) for i in (1, 2, 3, 4)],
            ("Person", "作家B"): [nb(5, authors=[B])]})
        self._orig = api._recommender
        api._recommender = Recommender(self.repo, self.llm, searcher=self.search, settings=SETTINGS,
                                       now=lambda: at(60))
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[resolve_participant_id] = lambda: USER

        def db_dep():
            d = self.Session()
            try:
                yield d
            finally:
                d.close()
        app.dependency_overrides[get_db] = db_dep
        self.c = TestClient(app)
        self.patches = [
            mock.patch.object(api, "_sync_kg", lambda db, pid: None),
            mock.patch("routers.search.fetch_cover", mock.AsyncMock(return_value=None)),
            mock.patch("graph.main_kg.neo4j_crud.add_book_with_meaning"),
            mock.patch("graph.main_kg.summarize.schedule_summaries"),
            mock.patch("routers.bookshelf._sync_chain_from_db"),
            mock.patch("graph.kg.sync.sync_in_background"),
            # 読了状態（read_status.py）の写し先をテストのデータベースに
            mock.patch("graph.kg.sync.get_repository", return_value=self.repo),
            mock.patch("graph.main_kg.reading.set_read_status"),
        ]
        self.mocks = [p.start() for p in self.patches]

    def tearDown(self):
        for p in self.patches:
            p.stop()
        api._recommender = self._orig
        super().tearDown()

    def good(self, i):
        n = 2 if i == 5 else 1
        bib = bib_rel_id("WRITTEN_BY", isbn(2), "pb") if i == 5 else bib_rel_id("HAS_SUBJECT", isbn(1), "s-work")
        return {"book_id": nb(i).isbn, "anchor_book_id": isbn(n),
                "reason": f"『本{n}』を「転職を考えていたときの支え」と話していました。この本も近い本です。",
                "grounding_relation_ids": [(self.m2 if i == 5 else self.m).id, bib],
                "quoted_text": "転職を考えていたときの支え", "link_type": "bibliographic", "evidence_text": ""}

    def post(self, path, status=200):
        r = self.c.post(path)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def rows(self):
        db = self.Session()
        try:
            return {(r.shelf_index, r.order_index): (r.isbn, r.provisional, r.recommendation_id)
                    for r in db.query(ShelfLayout).all()}
        finally:
            db.close()

    def response(self, rid):
        return self.repo.get_recommendation(rid)["response"]

    def test_generate_places_provisional_right_of_anchor(self):
        recs = self.post("/recommendations/generate")["recommendations"]
        self.assertEqual([r["isbn"] for r in recs], [nb(i).isbn for i in (1, 2, 5)])
        rows = self.rows()
        # 本1（起点）の右隣から仮置きが並び、本2 は押し出される。候補5 は本2 の右隣。行のほかのグループ（2行目）は動かない
        self.assertEqual([rows[(0, c)][:2] for c in range(5)],
                         [(isbn(1), False), (nb(1).isbn, True), (nb(2).isbn, True), (isbn(2), False), (nb(5).isbn, True)])
        self.assertEqual(rows[(1, 0)][:2], (isbn(3), False))
        self.assertEqual(recs[0]["basis_isbns"], [isbn(1)])               # ツタを伸ばす元の本
        prog = self.c.get("/recommendations/progress/none").json()
        self.assertEqual(prog, {})
        pending = self.c.get("/recommendations/pending").json()["recommendations"]
        self.assertEqual({p["id"] for p in pending}, {r["id"] for r in recs})
        self.assertTrue(all(p["reason_text"] and p["link_type"] == "bibliographic" for p in pending))
        self.assertEqual({p["anchor_isbn"] for p in pending}, {isbn(1), isbn(2)})

    def test_accept_reject_and_exclusion(self):
        recs = self.post("/recommendations/generate")["recommendations"]
        r1, r2, r3 = (r["id"] for r in recs)

        self.post(f"/recommendations/{r1}/accept")
        self.assertEqual(self.response(r1), "accepted")
        prov = {v[0]: v[1] for v in self.rows().values()}
        self.assertFalse(prov[nb(1).isbn])                       # 所持扱い（仮置きの印が外れる）
        db = self.Session()
        row = db.query(ShelfLayout).filter(ShelfLayout.isbn == nb(1).isbn).one()
        self.assertEqual((row.read_status, row.acquired_via), ("unread", "recommendation"))   # 推薦から入れた本は読んでない
        db.close()
        self.mocks[2].assert_called_once()                       # 今のアプリのグラフにも加える
        cue = self.q("MATCH (q:QuestionCue) RETURN q.kind AS kind, q.source AS source, q.isbns AS isbns")[0]
        self.assertEqual((cue["kind"], cue["source"], cue["isbns"]), ("placement", "accepted", [isbn(1), nb(1).isbn]))
        self.post(f"/recommendations/{r1}/accept", status=409)  # 2回は答えられない

        self.post(f"/recommendations/{r2}/reject")
        self.assertEqual(self.response(r2), "rejected")
        self.assertNotIn(nb(2).isbn, [v[0] for v in self.rows().values()])

        # 断った推薦の経路（本1 → 件名「職業」）は、次から得点が下がる
        self.assertEqual(self.repo.recommend_exclusions(USER)["rejected_paths"], [f"{isbn(1)}|Subject:s-work"])

        # 次の推薦: 断った本（2）・仮置き中の本（5）は出ない。所持にした本（1）も出ない
        self.repo.add_ownership(USER, nb(1).isbn, since=at(70))
        self.llm.outputs = [{"recommendations": [self.good(i) for i in (1, 2, 3, 4, 5)]}]
        again = self.post("/recommendations/generate")["recommendations"]
        self.assertEqual([r["isbn"] for r in again], [nb(3).isbn, nb(4).isbn])
        offered = {c["book_id"] for c in self.llm.calls[-1]["candidates"]}
        self.assertEqual(offered, {nb(3).isbn, nb(4).isbn})
        self.assertEqual(self.response(r3), None)

    def test_moved_provisional_is_not_owned_until_accepted(self):
        """ドラッグしただけの仮置きの本は本棚の本にならない。置いた場所を記録し、棚に加えたら新しい並びを問いにする。"""
        recs = self.post("/recommendations/generate")["recommendations"]
        r2 = recs[1]   # 列2 に置かれた候補2
        db = self.Session()
        try:
            layout = [mock.Mock(id=r.id, shelf_index=r.shelf_index, order_index=r.order_index)
                      for r in db.query(ShelfLayout).all()]
            moving = next(p for p in layout if p.id == r2["layout_id"])
            moving.shelf_index, moving.order_index = 1, 2      # 2行目の 本3・本4 の右へ
            # ドラッグしていない本は動いても「別の場所に置いた」にはならない
            self.assertEqual(api.record_moved_provisional(db, USER, layout, []), [])
            got = api.record_moved_provisional(db, USER, layout, [nb(2).isbn])
            # 並べ替えの保存（sync-layout）と同じに、位置を書き換える
            row = db.query(ShelfLayout).filter(ShelfLayout.id == r2["layout_id"]).one()
            row.shelf_index, row.order_index = 1, 2
            db.commit()
        finally:
            db.close()
        self.assertEqual(got, [r2["id"]])
        rec = self.repo.get_recommendation(r2["id"])
        self.assertIsNone(rec["response"])                         # まだ答えていない
        self.assertEqual(rec["moved_neighbors"], [isbn(4)])         # 左隣は 本4、右隣はない
        self.assertTrue(self.rows()[(1, 2)][1])                     # 仮置きのまま
        self.assertEqual(self.q("MATCH (q:QuestionCue) RETURN count(q) AS n")[0]["n"], 0)
        self.mocks[2].assert_not_called()                           # 今のアプリのグラフにも加えない
        pending = {p["id"]: p for p in self.c.get("/recommendations/pending").json()["recommendations"]}
        self.assertIsNotNone(pending[r2["id"]]["moved_at"])         # 画面はもう一度カードを出す

        self.post(f"/recommendations/{r2['id']}/accept")
        self.assertEqual(self.response(r2["id"]), "accepted")
        self.assertFalse(self.rows()[(1, 2)][1])
        cue = self.q("MATCH (q:QuestionCue) RETURN q.kind AS kind, q.source AS source, q.isbns AS isbns")[0]
        self.assertEqual((cue["kind"], cue["source"], cue["isbns"]), ("placement", "moved", [isbn(4), nb(2).isbn]))

    def test_take_question_cue_oldest_first_and_once(self):
        self.repo.create_question_cue(USER, "placement", [isbn(1), isbn(2)], source="accepted", at=at(1))
        self.repo.create_question_cue(USER, "placement", [isbn(3), isbn(5)], source="moved", at=at(2))   # 本5 は所持していない
        self.repo.create_question_cue(USER, "moved", [isbn(3), isbn(4)], at=at(3))   # 古い形の記録
        first = self.repo.take_question_cue(USER, "S2")
        self.assertEqual((first["kind"], first["source"], first["isbns"]), ("placement", "accepted", [isbn(1), isbn(2)]))
        old = self.repo.take_question_cue(USER, "S3")
        self.assertEqual((old["kind"], old["source"], old["isbns"]), ("placement", "moved", [isbn(3), isbn(4)]))
        self.assertIsNone(self.repo.take_question_cue(USER, "S4"))

    def test_errors(self):
        self.post("/recommendations/no-such-id/accept", status=404)
        # 根拠のある推薦がひとつもなければ、何も置かない
        self.llm.outputs = [{"recommendations": [dict(self.good(1), grounding_relation_ids=["x"])]}]
        self.assertEqual(self.post("/recommendations/generate")["recommendations"], [])
        self.assertTrue(all(not v[1] for v in self.rows().values()))

    # ---- 研究者用: 推薦の記録
    def get(self, path, status=200):
        r = self.c.get(path)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_run_trace_records_every_stage(self):
        recs = self.post("/recommendations/generate")["recommendations"]
        runs = self.get("/recommendations/runs")["runs"]
        self.assertEqual([(r["status"], r["recommendations"]) for r in runs], [("ok", 3)])
        run = self.get(f"/recommendations/runs/{runs[0]['id']}")
        t = run["trace"]
        # 段階A: 起点の書誌ノード（件名「職業」）を探し、4冊を残した
        node = next(n for n in t["seed_nodes"] if n["node"] == "Subject:s-work")
        self.assertEqual((node["searched"], node["hits"], node["kept"], node["meaning_ids"], node["kind"]),
                         (True, 4, 4, [self.m.id], "bib"))
        self.assertEqual(t["labels"]["Theme:TH1"], "転職の時期")
        # 段階B: 得点の内訳と経路
        top = t["ranked"][0]
        self.assertAlmostEqual(top["score"], top["terms"]["w1_strength"] + top["terms"]["w2_closeness"]
                               + top["terms"]["w4_fit"] - top["terms"]["w3_penalty"], places=3)
        self.assertEqual(top["paths"][0]["relations"][0], self.m.id)
        # 段階C: LLM の提案と検証の結果、根拠の発話
        self.assertEqual([p["result"] for p in t["rounds"][0]["proposals"]], ["accepted"] * 3)
        self.assertEqual(t["meanings"][self.m.id]["utterances"][0]["text"], "転職を考えていたときの支えだった")
        self.assertEqual([r["id"] for r in run["recommendations"]], [r["id"] for r in recs])
        self.assertEqual(self.get(f"/recommendations/{recs[0]['id']}/run")["run_id"], runs[0]["id"])
        self.assertEqual([u["user_id"] for u in self.get("/recommendations/runs/users")["users"]], [USER])

    def test_failed_runs_are_recorded(self):
        self.llm.outputs = [{"recommendations": [dict(self.good(1), reason="『本1』を「転職したかった」と話していました。")]}]
        self.post("/recommendations/generate")
        run = self.get(f"/recommendations/runs/{self.get('/recommendations/runs')['runs'][0]['id']}")
        self.assertEqual(run["status"], "none_valid")
        p = run["trace"]["rounds"][0]["proposals"][0]
        self.assertEqual((p["result"], p["check"]), ("discarded", "quote_not_in_utterance"))
        self.assertIn("引用が根拠の発話にありません", p["problem"])
        # 出し直し（偽物の LLM は同じ出力をくり返す）で、もう候補にない本を選んだ分も記録される
        self.assertIn("quote_not_in_utterance", [x["check"] for x in self.repo.recommendation_rejections(USER)])

        self.repo.upsert_user("U2", "proposed")
        self.repo.add_ownership("U2", isbn(1))
        self.c.app.dependency_overrides[resolve_participant_id] = lambda: "U2"
        self.post("/recommendations/generate", status=404)
        self.assertEqual(self.get("/recommendations/runs")["runs"][0]["status"], "no_seeds")
