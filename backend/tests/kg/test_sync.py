"""アプリ（SQLite の本棚）→ 確定スキーマの同期（graph/kg/sync.py）。

メモリ上の SQLite に本棚を作り、NDL の代わりに決まった書誌を返す関数を渡して確かめる。"""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from graph.kg.models import AuthorIn, BookIn, PersonIn
from graph.kg.sync import shelf_tiers, sync_participant
from models import Bookshelf, RegisteredBook, ShelfLayout

from .base import KgTestCase, at, isbn

PID = "P99-S1"


def ndl_book(n: int, author: str, auth: str) -> BookIn:
    return BookIn(isbn=isbn(n), title=f"NDLの本{n}", ndl_bib_id=f"bib{n}", pages=100 + n,
                  authors=[AuthorIn(person=PersonIn(name=author, ndl_auth_id=auth), order=0)])


class SyncTest(KgTestCase):
    def setUp(self):
        super().setUp()
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.db.add(Bookshelf(participant_id="P99", scope_id=PID, name="テストの本棚", condition="baseline"))
        for n in range(1, 7):
            self.db.add(RegisteredBook(isbn=isbn(n), title=f"アプリの本{n}", authors="沢木耕太郎 著",
                                       publisher="出版社", published_year="2001", pages=200, ndc="915.6"))
        self.db.commit()
        # NDL に書誌があるのは 1〜3（沢木耕太郎は典拠つき）、4〜6 は NDL にない
        self.ndl = {isbn(n): ndl_book(n, "沢木耕太郎", "00123456") for n in (1, 2, 3)}
        self.fetched = []

    def tearDown(self):
        self.db.close()

    def fetcher(self, i):
        self.fetched.append(i)
        return self.ndl.get(i)

    def place(self, cells):
        """cells: [(番号, 段, 位置)]。SQLite の今の本棚をこの並びにする。"""
        self.db.query(ShelfLayout).filter(ShelfLayout.participant_id == PID).delete()
        for n, tier, pos in cells:
            self.db.add(ShelfLayout(participant_id=PID, period="present", isbn=isbn(n), shelf_index=tier,
                                    order_index=pos, x_pos=pos))
        self.db.commit()

    def sync(self, minutes):
        return sync_participant(PID, self.db, at=at(minutes), repo=self.repo, fetcher=self.fetcher)

    def test_initial_import(self):
        self.place([(1, 0, 0), (2, 0, 1), (4, 0, 3), (3, 1, 0), (5, 1, 1)])
        rep = self.sync(1)
        self.assertEqual(sorted(rep.ingest.ndl), [isbn(1), isbn(2), isbn(3)])
        self.assertEqual(sorted(rep.ingest.no_ndl_record), [isbn(4), isbn(5)])
        # User・Shelf
        self.assertEqual(self.q("MATCH (u:User)-[:HAS_SHELF]->(s:Shelf) RETURN u.id AS u, u.condition AS c, "
                                "s.id AS s, s.name AS n"),
                         [{"u": PID, "c": "baseline", "s": PID, "n": "テストの本棚"}])
        # 書誌: NDL の本は NDL の値、NDL にない本はアプリの値
        titles = {r["i"]: (r["t"], r["b"]) for r in self.q("MATCH (b:Book) RETURN b.isbn AS i, b.title AS t, "
                                                           "b.ndl_bib_id AS b")}
        self.assertEqual(titles[isbn(1)], ("NDLの本1", "bib1"))
        self.assertEqual(titles[isbn(4)], ("アプリの本4", None))
        # NDL にない本の著者も、名前で典拠つきの同じ人に寄せる（Person は1人）
        self.assertEqual(self.q("MATCH (p:Person) RETURN p.ndl_auth_id AS k"), [{"k": "00123456"}])
        self.assertEqual(rep.ingest.linked_by_name, {"沢木耕太郎": "00123456"})
        # 配置: 段・位置がそのまま入り、空きマス（位置2）で隣どうしが切れる
        snap = self.repo.get_graph_as_of(PID, at(2))
        self.assertEqual([(p.isbn, p.tier, p.position) for p in snap.placements],
                         [(isbn(1), 0, 0), (isbn(2), 0, 1), (isbn(4), 0, 3), (isbn(3), 1, 0), (isbn(5), 1, 1)])
        self.assertEqual({(a.isbn_a, a.isbn_b) for a in snap.adjacencies},
                         {(isbn(1), isbn(2)), (isbn(3), isbn(5))})
        self.assertEqual(snap.owned_isbns, sorted([isbn(n) for n in (1, 2, 3, 4, 5)]))

    def test_reorder_add_remove(self):
        self.place([(1, 0, 0), (2, 0, 1), (3, 0, 2)])
        self.sync(1)
        self.fetched.clear()
        # 並べ替え（2 と 3 を入れ替え）・6 を加える・1 を外す
        self.place([(3, 0, 1), (2, 0, 2), (6, 0, 3)])
        rep = self.sync(5)
        self.assertEqual(self.fetched, [isbn(6)])                 # すでにある本の書誌は取り直さない
        self.assertEqual((rep.owned_added, rep.owned_ended), ([isbn(6)], [isbn(1)]))
        now = self.repo.get_graph_as_of(PID, at(6))
        self.assertEqual([(p.isbn, p.position) for p in now.placements],
                         [(isbn(3), 1), (isbn(2), 2), (isbn(6), 3)])
        self.assertEqual({(a.isbn_a, a.isbn_b) for a in now.adjacencies},
                         {(isbn(2), isbn(3)), (isbn(2), isbn(6))})
        self.assertNotIn(isbn(1), now.owned_isbns)
        before = self.repo.get_graph_as_of(PID, at(3))
        self.assertEqual([(p.isbn, p.position) for p in before.placements],
                         [(isbn(1), 0), (isbn(2), 1), (isbn(3), 2)])
        self.assertIn(isbn(1), before.owned_isbns)
        # 外した本の OWNS は消えずに removed_at が付く
        self.assertEqual(self.q("MATCH (:User)-[o:OWNS]->(:Book {isbn: $i}) RETURN o.removed_at IS NOT NULL AS r",
                                i=isbn(1)), [{"r": True}])

    def test_same_state_changes_nothing(self):
        self.place([(1, 0, 0), (2, 0, 1)])
        self.sync(1)
        rep = self.sync(2)
        self.assertEqual(rep.shelf, dict.fromkeys(rep.shelf, 0))
        self.assertEqual((rep.owned_added, rep.owned_ended), ([], []))

    def test_ndl_failure_falls_back_to_app_data(self):
        def broken(i):
            raise TimeoutError("NDL が応答しない")
        self.place([(1, 0, 0)])
        rep = sync_participant(PID, self.db, at=at(1), repo=self.repo, fetcher=broken)
        self.assertEqual(rep.ingest.fetch_failed, [isbn(1)])
        self.assertEqual(self.q("MATCH (b:Book) RETURN b.title AS t"), [{"t": "アプリの本1"}])

    def test_shelf_tiers(self):
        class R:
            def __init__(self, i, t, p):
                self.isbn, self.shelf_index, self.order_index = i, t, p
        self.assertEqual(shelf_tiers([R("a", 0, 0), R("b", 0, 2), R("c", 2, 1)]),
                         [["a", None, "b"], [], [None, "c"]])
        self.assertEqual(shelf_tiers([]), [])
