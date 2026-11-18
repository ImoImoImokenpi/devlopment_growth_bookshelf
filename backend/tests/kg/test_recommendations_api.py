"""推薦 API（routers/recommendations.py）: 配置（段階D）と、研究者用の推薦の記録。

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
        self.c = TestClient(app, headers={"X-Research-Key": "test-key"})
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
            mock.patch.dict("os.environ", {"RESEARCH_KEY": "test-key"}),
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

    def layout(self, isbn_):
        db = self.Session()
        try:
            return db.query(ShelfLayout).filter(ShelfLayout.isbn == isbn_).one()
        finally:
            db.close()

    def present_all(self, recs):
        return [self.post(f"/recommendations/{r['id']}/present") for r in recs]

    def runs(self):
        return self.q("MATCH (x:RecommendationRun) RETURN x.condition AS c, x.shown AS shown, x.batch_id AS b, "
                      "COUNT { (:Recommendation)-[:IN_RUN]->(x) } AS n ORDER BY c")

    def test_generate_makes_four_conditions_and_places_only_presented_proposed(self):
        """推薦で4条件の RecommendationRun ができ、proposed だけが shown=true。作った時点では置かず、
        見せるときに1冊ずつ起点の右隣に、未読・推薦から入れた本として置き、知識グラフにすぐ写す。"""
        recs = self.post("/recommendations/generate")["recommendations"]
        self.assertEqual([r["isbn"] for r in recs], [nb(i).isbn for i in (1, 2, 5)])
        self.assertTrue(all(r["layout_id"] is None for r in recs))
        self.assertEqual(len(self.rows()), 4)                       # まだ置いていない
        runs = self.runs()
        self.assertEqual([(r["c"], r["shown"]) for r in runs],
                         [("baseline", False), ("no_content_check", False), ("no_meaning_paths", False),
                          ("proposed", True)])
        self.assertEqual(len({r["b"] for r in runs}), 1)          # 同じ batch
        hidden = self.q("MATCH (r:Recommendation) WHERE r.shown = false RETURN count(r) AS n")[0]["n"]
        self.assertGreater(hidden, 0)
        # 1冊ずつ見せる
        placed = self.present_all(recs)
        rows = self.rows()
        # 見せた順に起点のすぐ右へ差し込むので、あとに見せた本が起点に近い。候補5 は本2 の右隣。2行目は動かない
        self.assertEqual([rows[(0, c)][0] for c in range(5)],
                         [isbn(1), nb(2).isbn, nb(1).isbn, isbn(2), nb(5).isbn])
        self.assertEqual([rows[(1, c)][0] for c in range(2)], [isbn(3), isbn(4)])
        self.assertEqual(len(rows), 7)                              # 見せない推薦は置かない
        for i in (1, 2, 5):
            row = self.layout(nb(i).isbn)
            self.assertEqual((row.read_status, row.acquired_via, row.provisional), ("unread", "recommendation", False))
        orders = self.q("MATCH (r:Recommendation) WHERE r.shown RETURN r.rank AS rank, r.display_order AS o, "
                        "r.presented_at IS NOT NULL AS p ORDER BY rank")
        self.assertEqual([(o["rank"], o["o"], o["p"]) for o in orders], [(1, 1, True), (2, 2, True), (3, 3, True)])
        self.assertEqual(self.mocks[2].call_count, 3)            # 今のアプリのグラフに写す
        self.mocks[4].assert_called()                            # 並びをすぐ写す（_sync_chain_from_db）
        self.assertEqual(placed[0]["layout_id"], self.layout(nb(1).isbn).id)
        self.assertEqual(self.post(f"/recommendations/{recs[0]['id']}/present")["layout_id"], placed[0]["layout_id"])
        # 見せない推薦は置けない
        hid = self.q("MATCH (r:Recommendation) WHERE r.shown = false RETURN r.id AS id LIMIT 1")[0]["id"]
        self.post(f"/recommendations/{hid}/present", status=400)
        # 理由のカード用: 本棚にある推薦の本の理由
        shelf = self.c.get("/recommendations/pending").json()["recommendations"]
        self.assertEqual({p["id"] for p in shelf}, {r["id"] for r in recs})
        self.assertEqual(self.c.get("/recommendations/progress/none").json(), {})
        # 反応の API・推薦の並びについての次の問いはない
        self.post(f"/recommendations/{recs[0]['id']}/accept", status=404)
        self.assertEqual(self.q("MATCH (q:QuestionCue) RETURN count(q) AS n")[0]["n"], 0)

    def test_full_row_gets_one_more_slot(self):
        """行に空きがなければ1行の冊数を1つ増やす。ほかの段の本は動かない。"""
        from utils.shelf_utils import ShelfService
        db = self.Session()
        ShelfService().set_grid_cols(db, USER, "present", 2)   # 1行2冊: 1行目 本1・本2 で満杯
        db.commit()
        db.close()
        self.present_all(self.post("/recommendations/generate")["recommendations"])
        rows = self.rows()
        self.assertEqual([rows[(0, c)][0] for c in range(5)],
                         [isbn(1), nb(2).isbn, nb(1).isbn, isbn(2), nb(5).isbn])
        self.assertEqual(sorted(k for k in rows if k[0] == 1), [(1, 0), (1, 1)])
        db = self.Session()
        self.assertEqual(ShelfService().grid_cols(db, USER, "present"), 5)
        db.close()

    def test_next_recommendation_skips_shown_books_only(self):
        self.present_all(self.post("/recommendations/generate")["recommendations"])
        self.llm.outputs = [{"recommendations": [self.good(i) for i in (1, 2, 3, 4)]}]
        n = len(self.llm.calls)
        again = self.post("/recommendations/generate")["recommendations"]
        self.assertEqual([r["isbn"] for r in again], [nb(3).isbn, nb(4).isbn])
        # 見せた本は除くが、裏の条件の推薦（見せていない本）は除外に使わない
        offered = {c["book_id"] for c in self.llm.calls[n]["candidates"]}
        self.assertEqual(offered, {nb(3).isbn, nb(4).isbn})

    def test_same_session_does_not_regenerate_and_zero_is_ok(self):
        s = self.repo.create_session(USER, session_id="SS1", started_at=at(50))
        first = self.post(f"/recommendations/generate?session_id={s.id}")
        again = self.post(f"/recommendations/generate?session_id={s.id}")
        self.assertTrue(again["reused"])
        self.assertEqual([r["id"] for r in again["recommendations"]], [r["id"] for r in first["recommendations"]])
        self.assertEqual(sum(1 for r in self.runs() if r["c"] == "proposed"), 1)
        # experience の意味づけがない本棚では 0冊（エラーにしない。画面は UI の評価の案内に進む）
        self.repo.upsert_user("U2", "proposed")
        self.repo.add_ownership("U2", isbn(1))
        self.c.app.dependency_overrides[resolve_participant_id] = lambda: "U2"
        self.assertEqual(self.post("/recommendations/generate")["recommendations"], [])
        self.assertEqual(self.q("MATCH (x:RecommendationRun {condition: 'proposed'})-[:FOR_USER]->(:User {id: 'U2'}) "
                                "RETURN x.status AS s")[0]["s"], "no_seeds")

    def test_take_question_cue_only_read_completed(self):
        self.repo.create_question_cue(USER, "placement", [isbn(1), isbn(2)], source="accepted", at=at(1))
        self.repo.create_question_cue(USER, "moved", [isbn(3), isbn(4)], at=at(2))   # 前の版の記録
        self.repo.create_question_cue(USER, "read_completed", [isbn(5)], at=at(3))    # 本5 は所持していない
        self.repo.create_question_cue(USER, "read_completed", [isbn(3)], at=at(4))
        got = self.repo.take_question_cue(USER, "S2")
        self.assertEqual((got["kind"], got["isbns"]), ("read_completed", [isbn(3)]))
        self.assertIsNone(self.repo.take_question_cue(USER, "S3"))

    def test_errors(self):
        # 根拠のある推薦がひとつもなければ、何も置かない
        self.llm.outputs = [{"recommendations": [dict(self.good(1), grounding_relation_ids=["x"])]}]
        self.assertEqual(self.post("/recommendations/generate")["recommendations"], [])
        self.assertEqual(len(self.rows()), 4)

    # ---- 研究者用: 推薦の記録
    def get(self, path, status=200):
        r = self.c.get(path)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_run_trace_records_every_stage(self):
        recs = self.post("/recommendations/generate")["recommendations"]
        runs = [r for r in self.get("/recommendations/runs")["runs"] if r["condition"] == "proposed"]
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
        rid = next(r["id"] for r in self.get("/recommendations/runs")["runs"] if r["condition"] == "proposed")
        run = self.get(f"/recommendations/runs/{rid}")
        self.assertEqual(run["status"], "none_valid")
        p = run["trace"]["rounds"][0]["proposals"][0]
        self.assertEqual((p["result"], p["check"]), ("discarded", "quote_not_in_utterance"))
        self.assertIn("引用が根拠の発話にありません", p["problem"])
        # 出し直し（偽物の LLM は同じ出力をくり返す）で、もう候補にない本を選んだ分も記録される
        self.assertIn("quote_not_in_utterance", [x["check"] for x in self.repo.recommendation_rejections(USER)])

        self.repo.upsert_user("U2", "proposed")
        self.repo.add_ownership("U2", isbn(1))
        self.c.app.dependency_overrides[resolve_participant_id] = lambda: "U2"
        self.assertEqual(self.post("/recommendations/generate")["recommendations"], [])
        self.assertEqual([r["status"] for r in self.get("/recommendations/runs")["runs"]
                          if r["condition"] == "proposed"], ["no_seeds"])

    def test_research_api_needs_key(self):
        """研究者用の API は合言葉（X-Research-Key）がないと使えない。参加者の API は合言葉なしで使える。"""
        self.post("/recommendations/generate")
        bare = TestClient(self.c.app)
        self.assertEqual(bare.get("/recommendations/runs").status_code, 403)
        self.assertEqual(bare.get("/recommendations/runs", headers={"X-Research-Key": "x"}).status_code, 403)
        self.assertEqual(bare.get("/recommendations/pending").status_code, 200)
        self.assertEqual(self.c.get("/recommendations/runs").status_code, 200)
        with mock.patch.dict("os.environ", {"RESEARCH_KEY": ""}):
            self.assertEqual(self.c.get("/recommendations/runs").status_code, 503)   # 未設定なら閉じる
        # 日本語の合言葉も、URL エンコードして送れば通る（ヘッダには ISO-8859-1 の文字しか入らない）
        from urllib.parse import quote
        with mock.patch.dict("os.environ", {"RESEARCH_KEY": "本棚の合言葉"}):
            self.assertEqual(bare.get("/recommendations/runs",
                                      headers={"X-Research-Key": quote("本棚の合言葉")}).status_code, 200)
            self.assertEqual(bare.get("/recommendations/runs",
                                      headers={"X-Research-Key": quote("ちがう")}).status_code, 403)
