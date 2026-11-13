"""知識グラフのテストの土台。

テスト用のデータベース（既定は "bookshelftest"、環境変数 KG_TEST_DATABASE で変更可）を
ローカルの Neo4j（Enterprise 版）に作り、テストごとに中身を空にしてから使う。
本番の "neo4j" データベースには触れない。Neo4j につながらなければテストは飛ばす。
"""
from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone

from graph.kg.db import PRODUCTION_DATABASE, make_driver
from graph.kg.migrate import ensure_database, run_migration
from graph.kg.models import (
    AuthorIn,
    BookIn,
    MeaningIn,
    PersonIn,
    SeriesIn,
    ShelfStateIn,
    SubjectIn,
    ThemeIn,
)
from graph.kg.repository import KnowledgeGraphRepository

TEST_DATABASE = os.environ.get("KG_TEST_DATABASE", "bookshelftest")
T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
USER, SHELF = "U1", "SH1"


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def isbn(n: int) -> str:
    return f"9780000000{n:03d}"


def person(name: str, auth: str | None = None) -> PersonIn:
    return PersonIn(name=name, ndl_auth_id=auth)


def book(n: int, *, authors=(), subjects=(), series: SeriesIn | None = None, ndc: str | None = None) -> BookIn:
    return BookIn(isbn=isbn(n), title=f"本{n}", authors=[AuthorIn(person=p, order=i) for i, p in enumerate(authors)],
                  subjects=list(subjects), series=series, ndc={"code": ndc} if ndc else None)


class KgTestCase(unittest.TestCase):
    driver = None

    @classmethod
    def setUpClass(cls):
        if TEST_DATABASE == PRODUCTION_DATABASE:
            raise RuntimeError("テストを本番のデータベースで動かすことはできません")
        driver = make_driver()
        try:
            driver.verify_connectivity()
        except Exception as e:  # noqa: BLE001
            driver.close()
            raise unittest.SkipTest(f"Neo4j につながりません: {e}")
        ensure_database(driver, TEST_DATABASE)
        run_migration(driver, TEST_DATABASE)
        cls.driver = driver

    @classmethod
    def tearDownClass(cls):
        if cls.driver:
            cls.driver.close()

    def setUp(self):
        # テスト用データベースを空にする（リポジトリには削除の関数がないので、ここで直接）
        self.driver.execute_query("MATCH (n) DETACH DELETE n", database_=TEST_DATABASE)
        self.repo = KnowledgeGraphRepository(self.driver, TEST_DATABASE)

    # ---- 便利な関数
    def q(self, query: str, **params):
        records, _, _ = self.driver.execute_query(query, params, database_=TEST_DATABASE)
        return [dict(r) for r in records]

    def count(self, query: str, **params) -> int:
        return self.q(query, **params)[0]["c"]

    def setup_user_with_books(self, books: list[BookIn], *, owned: list[int] | None = None):
        """利用者 U1・本棚 SH1 を作り、本を登録して所持させる（owned を渡せばその番号だけ）。"""
        for b in books:
            self.repo.upsert_book(b)
        self.repo.upsert_user(USER, "proposed")
        self.repo.upsert_shelf(USER, SHELF, "本棚")
        for b in books:
            if owned is None or int(b.isbn[-3:]) in owned:
                self.repo.add_ownership(USER, b.isbn, since=at(0))

    def shelf(self, tiers, minutes: float, groups=()):
        return self.repo.update_shelf_state(ShelfStateIn(
            user_id=USER, shelf_id=SHELF, tiers=[[isbn(n) if n else None for n in row] for row in tiers],
            groups=list(groups), at=at(minutes)))

    def session_with_utterances(self, n: int = 2, minutes: float = 10):
        s = self.repo.create_session(USER, session_id="S1", started_at=at(minutes))
        return [self.repo.add_utterance(s.id, "user", f"発話{i}", utterance_id=f"UT{i}", created_at=at(minutes + i))
                for i in range(1, n + 1)]

    @staticmethod
    def connection(a: int, b: int, utt=("UT1",), **kw) -> MeaningIn:
        return MeaningIn(kind="connection", utterance_ids=list(utt), book_isbns=[isbn(a), isbn(b)],
                         reason_text="理由", **kw)

    @staticmethod
    def evocation(a: int, theme_id="TH1", utt=("UT1",), **kw) -> MeaningIn:
        return MeaningIn(kind="evocation", utterance_ids=list(utt), book_isbns=[isbn(a)],
                         themes=[ThemeIn(id=theme_id, label="ある時期", kind="period")], **kw)


__all__ = ["KgTestCase", "SubjectIn", "SeriesIn", "at", "isbn", "person", "book", "USER", "SHELF", "T0"]
