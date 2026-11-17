"""読了状態（docs/system_definition.md 第4部 改訂版 4.0。read_status.py）。

- 本棚（SQLite）が正。変えるとログを残し、確定スキーマの OWNS と今のグラフに写す
- 読んでない本についての意味づけは expectation になり、推薦の起点にならない
- 読んでない → 読んだ で、次の対話の問いの候補 read_completed ができ、ほかの候補より先に取り出される
- 推薦から入れた本は unread・recommendation で入る
- 推薦から入れてまだ読んでいない本（眠っている本）は、読み終えるまで対話・意味づけ・拡張の提案の材料にしない（4.5）
"""
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import read_status as rs
from database import Base
from graph.kg.models import MeaningIn, ThemeIn
from models import ReadStatusLog, ShelfLayout
from routers import dialogue

from .base import USER, at, isbn
from .test_recommender import A, FakeSearch, RecommenderTestBase, nb


class ReadStatusTest(RecommenderTestBase):
    def setUp(self):
        super().setUp()   # U1: 本1〜4（本1 は作家A）、対話 S1（UT1〜UT3）
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        for n in (1, 2, 3, 4):
            self.db.add(ShelfLayout(participant_id=USER, period="present", isbn=isbn(n), shelf_index=0,
                                    order_index=n - 1, x_pos=n - 1))
        self.db.add(ShelfLayout(participant_id=USER, period="present", isbn=isbn(2), shelf_index=1,
                                order_index=0, x_pos=0))   # 本2 は2冊ある
        self.db.commit()
        self.patches = [mock.patch("graph.kg.sync.get_repository", return_value=self.repo),
                        mock.patch("graph.main_kg.reading.set_read_status")]
        self.mocks = [p.start() for p in self.patches]

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.db.close()
        super().tearDown()

    def rows(self, n):
        return [r for r in rs.present_rows(self.db, USER, isbn(n))]

    def owns(self, n):
        return self.q("MATCH (:User {id: $u})-[o:OWNS]->(:Book {isbn: $i}) RETURN o.read_status AS s, "
                      "o.acquired_via AS v", u=USER, i=isbn(n))[0]

    def test_set_status_logs_and_mirrors(self):
        changed = rs.set_status(self.db, USER, self.rows(1), rs.UNREAD, at=at(50))
        self.assertEqual(len(changed), 1)
        self.assertEqual(self.owns(1), {"s": "unread", "v": "manual"})
        self.mocks[1].assert_called_with(USER, isbn(1), "unread")      # 今のグラフにも写す
        logs = self.db.query(ReadStatusLog).all()
        self.assertEqual([(l.isbn, l.before, l.after) for l in logs], [(isbn(1), "read", "unread")])
        self.assertEqual(rs.set_status(self.db, USER, self.rows(1), rs.UNREAD), [])   # 同じなら何もしない

    def test_same_book_twice_read_if_any_copy_read(self):
        r1, r2 = self.rows(2)
        rs.set_status(self.db, USER, [r1], rs.UNREAD)
        self.assertEqual(self.owns(2)["s"], "read")
        rs.set_status(self.db, USER, [r2], rs.UNREAD)
        self.assertEqual(self.owns(2)["s"], "unread")

    def test_unread_book_meaning_is_expectation_and_not_a_seed(self):
        rs.set_status(self.db, USER, self.rows(1), rs.UNREAD)
        m = self.evoc(1)
        self.assertEqual(m.basis, "expectation")
        self.assertEqual(self.repo.recommend_meaning_seeds(USER), [])
        # 読んだ本の意味づけは experience で起点になる
        m2 = self.evoc(4, utt="UT2", theme="TH2")
        self.assertEqual(m2.basis, "experience")
        self.assertEqual([r["meaning_id"] for r in self.repo.recommend_meaning_seeds(USER)], [m2.id])
        # 読み終えても、期待の意味づけは起点にならない（経験として確かめ直すまで）
        rs.set_status(self.db, USER, self.rows(1), rs.READ)
        self.assertEqual([r["meaning_id"] for r in self.repo.recommend_meaning_seeds(USER)], [m2.id])

    def test_read_book_with_unread_book_in_connection(self):
        rs.set_status(self.db, USER, self.rows(3), rs.UNREAD)
        m = self.confirmed(MeaningIn(kind="connection", utterance_ids=["UT3"], book_isbns=[isbn(2), isbn(3)]))
        self.assertEqual(m.basis, "expectation")   # 対象の本のどれかが読んでない
        rs.set_status(self.db, USER, self.rows(3), rs.READ)
        self.assertEqual(self.repo.recommend_meaning_seeds(USER), [])

    def test_unread_books_are_not_a_seed_for_existing_experience(self):
        """経験の意味づけでも、本を読んでないに戻したら、その本を起点にしない。"""
        self.evoc(1)
        rs.set_status(self.db, USER, self.rows(1), rs.UNREAD)
        self.assertEqual(self.repo.recommend_meaning_seeds(USER), [])
        cands = self.rec(FakeSearch({("Person", "作家A"): [nb(1, authors=[A])]}))
        with self.assertRaises(Exception):
            cands.generate_candidates(USER)

    def test_baseline_seeds_only_read_books(self):
        self.repo.upsert_user(USER, "baseline")
        rs.set_status(self.db, USER, self.rows(1), rs.UNREAD)
        self.assertNotIn(isbn(1), [r["isbn"] for r in self.repo.recommend_bib_seeds(USER)])

    def test_read_completed_cue_first_with_expectation(self):
        rs.set_status(self.db, USER, self.rows(1), rs.UNREAD)
        self.confirmed(MeaningIn(kind="evocation", utterance_ids=["UT1"], book_isbns=[isbn(1)],
                                 reason_text="転職のヒントになりそう", themes=[ThemeIn(id="TH1", label="転職")]))
        self.repo.create_question_cue(USER, "placement", [isbn(3), isbn(4)], source="accepted", at=at(1))
        rs.set_status(self.db, USER, self.rows(1), rs.READ)                    # 読み終えた
        books = [{"isbn": isbn(n), "title": f"本{n}"} for n in (1, 2, 3, 4)]
        ids = {isbn(n): f"B{n}" for n in (1, 2, 3, 4)}
        with mock.patch("routers.recommendations._repo", return_value=self.repo):
            cue = dialogue._question_cue(USER, books, ids)
            self.assertEqual(cue["kind"], "read_completed")                     # 読み終えた本を先に
            self.assertIn("『本1』を読み終えました", cue["note"])
            self.assertIn("転職のヒントになりそう", cue["note"])                   # 読む前の期待と比べる
            self.assertIsNone(dialogue._question_cue(USER, books, ids))         # 推薦の並びについては問わない
        self.assertEqual([m["text"] for m in self.repo.expectation_meanings(USER, isbn(1))], ["転職のヒントになりそう"])

    def test_sync_writes_states(self):
        from graph.kg.sync import sync_participant
        self.rows(4)[0].read_status = "unread"
        self.db.commit()
        sync_participant(USER, self.db, repo=self.repo, fetcher=lambda i: None)
        self.assertEqual(self.owns(4)["s"], "unread")

    def test_dormant_books_are_not_material_until_read(self):
        """推薦で入って未読の本は、読み終えるまで対話・意味づけ・拡張の提案の材料にしない。"""
        rs.set_status(self.db, USER, self.rows(3), rs.UNREAD, acquired_via=rs.RECOMMENDATION)
        rs.set_status(self.db, USER, self.rows(4), rs.UNREAD)                     # 自分で置いた未読の本
        self.assertEqual(rs.dormant_isbns(self.db, USER), {isbn(3)})
        self.assertEqual(self.repo.dormant_isbns(USER), [isbn(3)])
        shelf = {b["isbn"] for b in self.repo.shelf_books(USER)}                  # 意味づけの抽出が使う本
        self.assertNotIn(isbn(3), shelf)
        self.assertIn(isbn(4), shelf)                                             # 自分で置いた未読の本は材料にする
        m = self.evoc(1)
        owned = {b["isbn"] for b in self.repo.extension_context(m.id)["owned"]}   # 拡張の提案の候補
        self.assertNotIn(isbn(3), owned)
        # 対話の本の一覧と、前回からの変化からも外す
        books = [{"isbn": isbn(n), "title": f"本{n}"} for n in (1, 2, 3, 4)]
        with mock.patch.object(dialogue.store, "get_shelf_books", return_value=books),              mock.patch.object(dialogue, "_dormant", return_value={isbn(3)}):
            self.assertEqual([b["isbn"] for b in dialogue._active_books(USER)], [isbn(1), isbn(2), isbn(4)])
        changes = dialogue._without_dormant({"added_isbns": [isbn(3), isbn(4)], "moved": [{"isbn": isbn(3)}],
                                             "recommended": {isbn(3): "x"}}, {isbn(3)})
        self.assertEqual((changes["added_isbns"], changes["moved"], changes["recommended"]), ([isbn(4)], [], {}))
        # 読み終えたら材料に戻り、読み終えた本の問いが出る
        rs.set_status(self.db, USER, self.rows(3), rs.READ)
        self.assertEqual(rs.dormant_isbns(self.db, USER), set())
        self.assertIn(isbn(3), {b["isbn"] for b in self.repo.shelf_books(USER)})
        self.assertEqual(self.repo.take_question_cue(USER)["isbns"], [isbn(3)])
