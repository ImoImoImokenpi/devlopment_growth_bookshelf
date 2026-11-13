"""書誌層: 一意キーで MERGE して重複を作らない（ルール8）。"""
from graph.kg.models import AuthorIn, BookIn, ContributorIn, PersonIn, PublisherIn, SeriesIn, SubjectIn

from .base import KgTestCase, book, isbn, person


class UpsertBookTest(KgTestCase):
    def test_same_author_and_subject_make_one_node_each(self):
        """同じ著者・件名を持つ本を2冊入れても、Person と Subject のノードが1つずつになる。"""
        a = person("村上春樹", "00104237")
        s = SubjectIn(label="小説", ndl_auth_id="ndlsh-001")
        self.repo.upsert_book(book(1, authors=[a], subjects=[s]))
        self.repo.upsert_book(book(2, authors=[a], subjects=[s]))
        self.assertEqual(self.count("MATCH (p:Person) RETURN count(p) AS c"), 1)
        self.assertEqual(self.count("MATCH (s:Subject) RETURN count(s) AS c"), 1)
        self.assertEqual(self.count("MATCH (:Book)-[r:WRITTEN_BY]->(:Person) RETURN count(r) AS c"), 2)
        self.assertEqual(self.count("MATCH (:Book)-[r:HAS_SUBJECT]->(:Subject) RETURN count(r) AS c"), 2)

    def test_without_authority_id_name_variants_merge(self):
        # 典拠 ID がなければ "name:名前"。表記ゆれ（日本語の字の間の空白）はそろえてから使う
        self.repo.upsert_book(book(1, authors=[person("大石　哲之")]))
        self.repo.upsert_book(book(2, authors=[person("大石哲之")]))
        rows = self.q("MATCH (p:Person) RETURN p.ndl_auth_id AS k, p.name AS n")
        self.assertEqual([r["k"] for r in rows], ["name:大石哲之"])

    def test_upsert_twice_is_idempotent(self):
        b = book(1, authors=[person("A", "a1")], subjects=[SubjectIn(label="S", ndl_auth_id="s1")],
                 series=SeriesIn(title="シリーズ", id="se1", ordinal=1), ndc="913.6")
        self.repo.upsert_book(b)
        self.repo.upsert_book(b)
        self.assertEqual(self.count("MATCH ()-[r]->() RETURN count(r) AS c"),
                         1 + 1 + 1 + 1 + 3)  # WRITTEN_BY・HAS_SUBJECT・PART_OF_SERIES・CLASSIFIED_AS・BROADER×3

    def test_ndc_chain_and_classification(self):
        self.repo.upsert_book(book(1, ndc="913.6"))
        self.repo.upsert_book(book(2, ndc="913.6"))
        chain = self.q("MATCH p=(:NDC {code: '913.6'})-[:BROADER*]->(top:NDC) WHERE NOT (top)-[:BROADER]->() "
                       "RETURN [n IN nodes(p) | n.code] AS codes, [n IN nodes(p) | n.level] AS levels")
        self.assertEqual(chain, [{"codes": ["913.6", "913", "91", "9"], "levels": [4, 3, 2, 1]}])
        self.assertEqual(self.count("MATCH (n:NDC) RETURN count(n) AS c"), 4)
        self.assertEqual(self.count("MATCH (:Book)-[:CLASSIFIED_AS]->(:NDC {code: '913.6'}) RETURN count(*) AS c"), 2)

    def test_contributor_publisher_series_and_order(self):
        self.repo.upsert_book(BookIn(
            isbn=isbn(1), title="訳書", pub_date="2013.12", pages=294,
            authors=[AuthorIn(person=PersonIn(name="A", ndl_auth_id="a1"), order=0),
                     AuthorIn(person=PersonIn(name="B", ndl_auth_id="a2"), order=1)],
            contributors=[ContributorIn(person=PersonIn(name="T", ndl_auth_id="t1"), role="translator", order=2)],
            publisher=PublisherIn(name="出版社"), series=SeriesIn(title="文庫", ordinal=3)))
        rows = self.q("MATCH (b:Book)-[w:WRITTEN_BY]->(p) RETURN p.name AS n, w.order AS o ORDER BY o")
        self.assertEqual([(r["n"], r["o"]) for r in rows], [("A", 0), ("B", 1)])
        self.assertEqual(self.q("MATCH (:Book)-[c:CONTRIBUTED_BY]->(p) RETURN c.role AS r, p.name AS n"),
                         [{"r": "translator", "n": "T"}])
        pub = self.q("MATCH (b:Book)-[r:PUBLISHED_BY]->(p:Publisher) "
                     "RETURN p.ndl_auth_id AS k, toString(r.pub_date) AS d, toString(b.pub_date) AS bd")
        self.assertEqual(pub, [{"k": "name:出版社", "d": "2013-12-01", "bd": "2013-12-01"}])
        ser = self.q("MATCH (:Book)-[r:PART_OF_SERIES]->(s:Series) RETURN s.id AS id, r.ordinal AS o")
        self.assertEqual(ser, [{"id": "title:文庫", "o": 3}])

    def test_unparseable_pub_date_kept_as_string(self):
        self.repo.upsert_book(BookIn(isbn=isbn(1), title="t", pub_date="昭和50"))
        self.assertEqual(self.q("MATCH (b:Book) RETURN b.pub_date AS d"), [{"d": "昭和50"}])


class BookDetailTest(KgTestCase):
    def test_detail_for_panel(self):
        self.repo.upsert_book(BookIn(
            isbn=isbn(1), title="訳書", pub_date="2013.12", pages=294, edition="新版",
            authors=[AuthorIn(person=PersonIn(name="B", ndl_auth_id="a2"), order=1),
                     AuthorIn(person=PersonIn(name="A", ndl_auth_id="a1", yomi="エー"), order=0)],
            contributors=[ContributorIn(person=PersonIn(name="T"), role="translator", order=2)],
            subjects=[SubjectIn(label="件名", ndl_auth_id="s1")], ndc={"code": "913.6"},
            publisher=PublisherIn(name="出版社"), series=SeriesIn(title="シリーズ", ordinal=2)))
        d = self.repo.get_book_detail(isbn(1))
        self.assertEqual([(c.name, c.role, c.order) for c in d.creators],
                         [("A", "author", 0), ("B", "author", 1), ("T", "translator", 2)])
        self.assertEqual(d.creators[0].yomi, "エー")
        self.assertFalse(d.creators[2].has_authority)
        self.assertEqual((d.publisher, d.ndc, d.edition, d.pages, str(d.pub_date)),
                         ("出版社", "913.6", "新版", 294, "2013-12-01"))
        self.assertEqual([s.label for s in d.subjects], ["件名"])
        self.assertEqual((d.series_title, d.series_ordinal), ("シリーズ", 2))
        self.assertIsNone(self.repo.get_book_detail(isbn(9)))
