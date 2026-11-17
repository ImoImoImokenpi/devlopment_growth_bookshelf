"""候補の本の内容紹介（graph/kg/description.py）。外部 API（openBD・Google Books）は偽物に差し替える。"""
from datetime import timedelta
from unittest import mock

from graph.kg import description as d
from graph.kg.description import DescriptionStore

from .base import KgTestCase, at, book, isbn


class FakeFetch:
    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, isbns):
        self.calls.append(list(isbns))
        return {i: self.table.get(i, (None, None)) for i in isbns}


class DescriptionStoreTest(KgTestCase):
    def test_saved_and_not_fetched_again(self):
        self.repo.upsert_book(book(1))
        fetch = FakeFetch({isbn(1): ("職場を去った人たちの話。", "openbd")})
        store = DescriptionStore(self.repo, fetch, retry_days=7, now=lambda: at(0))
        self.assertEqual(store.get([isbn(1), isbn(2)]), {isbn(1): "職場を去った人たちの話。", isbn(2): None})
        self.assertEqual(store.get([isbn(1), isbn(2)]), {isbn(1): "職場を去った人たちの話。", isbn(2): None})
        self.assertEqual(fetch.calls, [[isbn(1), isbn(2)]])            # 2回目は取りに行かない（取れなかった本も）
        row = self.q("MATCH (b:Book {isbn: $i}) RETURN b.description AS t, b.description_source AS s", i=isbn(1))[0]
        self.assertEqual((row["t"], row["s"]), ("職場を去った人たちの話。", "openbd"))

    def test_retry_after_retry_days(self):
        fetch = FakeFetch({})
        DescriptionStore(self.repo, fetch, retry_days=7, now=lambda: at(0)).get([isbn(2)])
        DescriptionStore(self.repo, fetch, retry_days=7, now=lambda: at(0) + timedelta(days=6)).get([isbn(2)])
        self.assertEqual(len(fetch.calls), 1)
        DescriptionStore(self.repo, fetch, retry_days=7, now=lambda: at(0) + timedelta(days=8)).get([isbn(2)])
        self.assertEqual(len(fetch.calls), 2)


class FetchTest(KgTestCase):
    def test_openbd_then_google_books(self):
        with mock.patch.object(d, "openbd_descriptions", return_value={"a": "openBD の紹介"}), \
             mock.patch.object(d, "google_books_description", side_effect=lambda i: "Google の紹介" if i == "b" else None):
            got = d.fetch_descriptions(["a", "b", "c"])
        self.assertEqual(got, {"a": ("openBD の紹介", "openbd"), "b": ("Google の紹介", "google_books"),
                               "c": (None, None)})

    def test_api_failure_means_no_description(self):
        with mock.patch.object(d, "openbd_descriptions", side_effect=RuntimeError("down")), \
             mock.patch.object(d, "google_books_description", side_effect=RuntimeError("down")):
            self.assertEqual(d.fetch_descriptions(["a"]), {"a": (None, None)})

    def test_clean_html(self):
        self.assertEqual(d._clean("<p>転職の<b>話</b></p>\n  です"), "転職の話 です")
