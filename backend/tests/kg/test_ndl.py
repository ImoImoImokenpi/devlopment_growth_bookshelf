"""NDL の書誌（dcndl）→ BookIn の変換（graph/kg/ndl.py）。

fixtures/ndl/ は NDL サーチ SRU の実際の応答（2026-11-13 に取得）。ネットワークは使わない。"""
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from lxml import etree

from graph.kg.ndl import (
    NdlAgent,
    NdlRecord,
    agent_display_name,
    book_from_record,
    creators_from_record,
    from_registered_book,
    parse_pages,
    parse_record,
    pick_ndl_record,
    series_from,
    split_records,
)

FIX = Path(__file__).parent / "fixtures" / "ndl"


def load(isbn: str):
    records = split_records((FIX / f"{isbn}.xml").read_bytes())
    return records, pick_ndl_record(records)


class PickRecordTest(unittest.TestCase):
    def test_picks_ndl_record_not_nii(self):
        records, rec = load("9784478025819")
        self.assertGreater(len(records), 1)       # NII（R100000136）の書誌も一緒に返ってくる
        about = next(rec.iter("{http://ndl.go.jp/dcndl/terms/}BibAdminResource")).get(
            "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about")
        self.assertIn("R100000002", about)

    def test_no_ndl_record(self):
        rec = etree.fromstring(b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
                               b'xmlns:dcndl="http://ndl.go.jp/dcndl/terms/"><dcndl:BibAdminResource '
                               b'rdf:about="https://ndlsearch.ndl.go.jp/books/R100000136-I1"/></rdf:RDF>')
        self.assertIsNone(pick_ndl_record([rec]))


class ParseRecordTest(unittest.TestCase):
    def test_two_authors_with_authority_and_subject(self):
        _, rec = load("9784478025819")
        b = book_from_record("9784478025819", parse_record(rec))
        self.assertEqual(b.title, "嫌われる勇気 : 自己啓発の源流「アドラー」の教え")
        self.assertEqual((b.ndl_bib_id, b.pages, b.pub_date), ("025056492", 294, date(2013, 12, 1)))
        self.assertEqual([(a.person.name, a.person.ndl_auth_id, a.person.yomi, a.order) for a in b.authors],
                         [("岸見一郎", "00419960", "キシミ, イチロウ", 0), ("古賀史健", "001099554", "コガ, フミタケ", 1)])
        self.assertEqual(b.contributors, [])
        self.assertEqual([(s.label, s.ndl_auth_id) for s in b.subjects], [("Adler, Alfred, 1870-1937", "00431014")])
        self.assertEqual(b.ndc.code, "146.1")
        self.assertEqual(b.publisher.name, "ダイヤモンド社")
        self.assertIsNone(b.series)

    def test_volume_becomes_work_series_not_bunko(self):
        _, rec = load("9784062748681")
        r = parse_record(rec)
        self.assertEqual(r.series_title, "講談社文庫")           # 叢書名は Series にしない
        b = book_from_record("9784062748681", r)
        self.assertEqual((b.series.title, b.series.ordinal), ("ノルウェイの森", 1))
        self.assertEqual([(a.person.name, a.person.ndl_auth_id) for a in b.authors], [("村上春樹", "00104237")])

    def test_edition_and_numbered_volume(self):
        _, rec = load("9784101235288")
        b = book_from_record("9784101235288", parse_record(rec))
        self.assertEqual(b.edition, "新版")
        self.assertEqual((b.series.title, b.series.ordinal), ("深夜特急", 1))
        self.assertEqual(b.ndc.code, "915.6")

    def test_corporate_author(self):
        _, rec = load("9784295405115")
        b = book_from_record("9784295405115", parse_record(rec))
        self.assertEqual([(a.person.name, a.person.ndl_auth_id) for a in b.authors],
                         [("ストラテジーテック・コンサルティング", "031326103")])
        self.assertEqual([s.label for s in b.subjects], ["コンサルタント (経営)"])


class CreatorMatchTest(unittest.TestCase):
    def rec(self, creator_texts, agents):
        return NdlRecord(title="t", ndl_bib_id=None, pub_date=None, edition=None, pages=None,
                         agents=agents, creator_texts=creator_texts)

    def test_translator_and_western_author(self):
        rec = self.rec(["ドナルド・A・ノーマン 著", "岡本明, 安村通晃 訳"], [
            NdlAgent("00001", "Norman, Donald A.", "ノーマン, ドナルド A."),
            NdlAgent("00002", "岡本, 明, 1950-", "オカモト, アキラ, 1950-"),
            NdlAgent("00003", "安村, 通晃, 1951-", "ヤスムラ, ミチアキ, 1951-"),
        ])
        authors, contributors = creators_from_record(rec)
        self.assertEqual([(a.person.name, a.person.ndl_auth_id, a.order) for a in authors],
                         [("ドナルド・A・ノーマン", "00001", 0)])
        self.assertEqual([(c.person.name, c.person.ndl_auth_id, c.role, c.order) for c in contributors],
                         [("岡本明", "00002", "translator", 1), ("安村通晃", "00003", "translator", 2)])
        self.assertEqual(contributors[0].person.yomi, "オカモト, アキラ")

    def test_unmatched_agent_appended_and_unlisted_name_kept(self):
        rec = self.rec(["山田太郎 編"], [NdlAgent("00009", "鈴木, 花子", "スズキ, ハナコ")])
        authors, contributors = creators_from_record(rec)
        self.assertEqual([(c.person.name, c.person.ndl_auth_id, c.role) for c in contributors],
                         [("山田太郎", None, "editor")])      # 典拠のない人は仮キーになる
        self.assertEqual([(a.person.name, a.person.ndl_auth_id, a.order) for a in authors],
                         [("鈴木花子", "00009", 1)])           # dc:creator にない典拠の人は後ろに

    def test_display_name(self):
        self.assertEqual(agent_display_name(NdlAgent(None, "岸見, 一郎, 1956-", None)), "岸見一郎")
        self.assertEqual(agent_display_name(NdlAgent(None, "Norman, Donald A.", None)), "Donald A. Norman")


class HelpersTest(unittest.TestCase):
    def test_pages(self):
        self.assertEqual(parse_pages("294p ; 19cm"), 294)
        self.assertEqual(parse_pages("xii, 294p ; 19cm"), 294)
        self.assertIsNone(parse_pages("19cm"))
        self.assertIsNone(parse_pages(None))

    def test_series_from_title(self):
        s = series_from("深夜特急 5")
        self.assertEqual((s.title, s.ordinal), ("深夜特急", 5))
        self.assertEqual((series_from("ノルウェイの森. 下", "ノルウェイの森", "下").ordinal), 3)
        self.assertIsNone(series_from("博士の愛した数式"))

    def test_from_registered_book(self):
        rb = SimpleNamespace(isbn="9784000000001", title="深夜特急 １ 香港・マカオ", authors="沢木耕太郎 著, 山田 花子 訳",
                             publisher="新潮社", published_year="2020", pages=270, ndc=None)
        b = from_registered_book(rb)
        self.assertEqual([(a.person.name, a.order) for a in b.authors], [("沢木耕太郎", 0)])
        self.assertEqual([(c.person.name, c.role, c.order) for c in b.contributors], [("山田花子", "translator", 1)])
        self.assertEqual((b.series.title, b.series.ordinal), ("深夜特急", 1))
        self.assertEqual(b.pub_date, date(2020, 1, 1))
        self.assertIsNone(b.ndl_bib_id)
