"""全体の決まり: 削除の関数がない（ルール1）、日時は UTC の datetime（ルール9）、制約、本番に書き込まない。"""
import inspect
import re
import unittest
from pathlib import Path

import graph.kg as kg_pkg
from graph.kg.db import check_database
from graph.kg.migrate import UNIQUE
from graph.kg.models import ShelfStateIn
from graph.kg.repository import KnowledgeGraphRepository

from .base import TEST_DATABASE, USER, KgTestCase, book


class NoDeleteTest(unittest.TestCase):
    def test_no_delete_functions(self):
        names = [n for n, _ in inspect.getmembers(KnowledgeGraphRepository, inspect.isfunction)]
        self.assertEqual([n for n in names if re.search(r"delete|remove|drop|purge|detach|erase", n, re.I)], [])

    def test_no_delete_in_cypher(self):
        for path in Path(kg_pkg.__file__).parent.glob("*.py"):
            with self.subTest(file=path.name):
                self.assertIsNone(re.search(r"\b(DELETE|DETACH|REMOVE|DROP)\b", path.read_text(encoding="utf-8")))

    def test_production_database_guarded(self):
        with self.assertRaises(ValueError):
            check_database("neo4j")
        with self.assertRaises(ValueError):
            check_database("system", production=True)
        self.assertEqual(check_database("neo4j", production=True), "neo4j")


class StorageRulesTest(KgTestCase):
    def test_datetimes_are_utc_zoned_datetime(self):
        from datetime import datetime, timedelta, timezone
        jst = timezone(timedelta(hours=9))
        self.setup_user_with_books([book(1), book(2)])
        self.repo.update_shelf_state(ShelfStateIn(
            user_id=USER, shelf_id="SH1", tiers=[["9780000000001", "9780000000002"]],
            at=datetime(2026, 11, 1, 19, 0, tzinfo=jst)))
        rows = self.q("MATCH ()-[r:ADJACENT_TO]->() RETURN valueType(r.valid_from) AS t, "
                      "r.valid_from.offsetSeconds AS off, toString(r.valid_from) AS s")
        self.assertEqual(rows[0]["t"], "ZONED DATETIME NOT NULL")
        self.assertEqual(rows[0]["off"], 0)
        self.assertTrue(rows[0]["s"].startswith("2026-11-01T10:00"))
        with self.assertRaises(ValueError):
            self.repo.end_session("x", ended_at=datetime(2026, 11, 1))   # タイムゾーンなし

    def test_unique_constraints_exist(self):
        rows = self.q("SHOW CONSTRAINTS YIELD labelsOrTypes, properties, type "
                      "WHERE type = 'NODE_PROPERTY_UNIQUENESS' RETURN labelsOrTypes[0] AS l, properties[0] AS p")
        self.assertTrue(set(UNIQUE) <= {(r["l"], r["p"]) for r in rows})

    def test_indexes_exist(self):
        rows = self.q("SHOW INDEXES YIELD labelsOrTypes, properties, entityType "
                      "RETURN labelsOrTypes[0] AS l, properties[0] AS p, entityType AS e")
        got = {(r["l"], r["p"], r["e"]) for r in rows if r["l"]}
        for need in [("Meaning", "status", "NODE"), ("Meaning", "kind", "NODE"),
                     ("ADJACENT_TO", "valid_to", "RELATIONSHIP"), ("PLACED_IN", "valid_to", "RELATIONSHIP")]:
            self.assertIn(need, got)

    def test_test_database_is_not_production(self):
        self.assertNotEqual(TEST_DATABASE, "neo4j")
