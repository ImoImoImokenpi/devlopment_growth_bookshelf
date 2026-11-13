"""配置層: 差分更新（ルール7）、ADJACENT_TO は片方向（ルール6）、時点指定（get_graph_as_of）。"""
from graph.kg.errors import OwnershipError
from graph.kg.models import GroupIn

from .base import KgTestCase, at, book, isbn

ADJ_OPEN = "MATCH (a:Book)-[r:ADJACENT_TO]->(b:Book) WHERE r.valid_to IS NULL RETURN a.isbn AS a, b.isbn AS b ORDER BY a, b"


def pair(x: int, y: int) -> dict:
    a, b = sorted((isbn(x), isbn(y)))
    return {"a": a, "b": b}


class ShelfUpdateTest(KgTestCase):
    def setUp(self):
        super().setUp()
        self.setup_user_with_books([book(n) for n in range(1, 7)], owned=[1, 2, 3, 4, 5])

    def test_reorder_closes_old_adjacency_and_opens_new(self):
        """本を並べ替えると、古い ADJACENT_TO に valid_to が入り、新しい組だけが有効になる。"""
        self.shelf([[1, 2, 3]], 1)
        self.assertEqual(self.q(ADJ_OPEN), [pair(1, 2), pair(2, 3)])
        result = self.shelf([[2, 1, 3]], 5)              # 1 と 2 を入れ替える
        self.assertEqual(self.q(ADJ_OPEN), [pair(1, 2), pair(1, 3)])
        closed = self.q("MATCH (a:Book)-[r:ADJACENT_TO]->(b:Book) WHERE r.valid_to IS NOT NULL "
                        "RETURN a.isbn AS a, b.isbn AS b, r.valid_to AS t")
        self.assertEqual([(c["a"], c["b"]) for c in closed], [(isbn(2), isbn(3))])
        self.assertEqual(closed[0]["t"].to_native(), at(5))
        self.assertEqual((result.adjacent_closed, result.adjacent_created), (1, 1))

    def test_unchanged_relations_untouched(self):
        self.shelf([[1, 2, 3]], 1)
        self.shelf([[2, 1, 3]], 5)
        # 1-2 は向きが変わっても同じ組なので作り直さない（valid_from は最初のまま）
        rows = self.q("MATCH (a:Book)-[r:ADJACENT_TO]-(b:Book) WHERE a.isbn < b.isbn AND r.valid_to IS NULL "
                      "AND a.isbn = $a AND b.isbn = $b RETURN r.valid_from AS f", a=isbn(1), b=isbn(2))
        self.assertEqual([r["f"].to_native() for r in rows], [at(1)])
        # 位置が変わらない 3 の PLACED_IN もそのまま
        rows = self.q("MATCH (:Book {isbn: $i})-[r:PLACED_IN]->() RETURN r.valid_from AS f, r.valid_to AS t",
                      i=isbn(3))
        self.assertEqual([(r["f"].to_native(), r["t"]) for r in rows], [(at(1), None)])
        # 同じ状態をもう一度渡しても何も変わらない
        again = self.shelf([[2, 1, 3]], 9)
        self.assertEqual(again.model_dump(), dict.fromkeys(again.model_dump(), 0))

    def test_adjacent_stored_one_direction_only(self):
        self.shelf([[1, 2]], 1)
        self.shelf([[2, 1]], 2)
        self.shelf([[1, 2]], 3)
        self.assertEqual(self.count("MATCH (:Book {isbn: $b})-[r:ADJACENT_TO]->(:Book {isbn: $a}) RETURN count(r) AS c",
                                    a=isbn(1), b=isbn(2)), 0)
        self.assertEqual(self.count("MATCH ()-[r:ADJACENT_TO]->() RETURN count(r) AS c"), 1)

    def test_gap_breaks_adjacency_and_tiers_are_separate(self):
        self.shelf([[1, None, 2], [3, 4]], 1)
        self.assertEqual(self.q(ADJ_OPEN), [pair(3, 4)])

    def test_placed_in_moves(self):
        self.shelf([[1, 2], [3]], 1)
        res = self.shelf([[1], [3, 2]], 5)
        self.assertEqual((res.placed_closed, res.placed_created), (1, 1))
        rows = self.q("MATCH (b:Book)-[r:PLACED_IN]->(:Shelf) WHERE r.valid_to IS NULL "
                      "RETURN b.isbn AS i, r.tier AS t, r.position AS p ORDER BY t, p")
        self.assertEqual([(r["i"], r["t"], r["p"]) for r in rows], [(isbn(1), 0, 0), (isbn(3), 1, 0), (isbn(2), 1, 1)])

    def test_groups(self):
        self.shelf([[1, 2, 3]], 1, groups=[GroupIn(id="G1", label="旅", isbns=[isbn(1), isbn(2)])])
        res = self.shelf([[1, 2, 3]], 5, groups=[GroupIn(id="G1", label="旅", isbns=[isbn(2), isbn(3)])])
        self.assertEqual((res.group_closed, res.group_created), (1, 1))
        rows = self.q("MATCH (b:Book)-[r:IN_GROUP]->(:Group {id: 'G1'}) WHERE r.valid_to IS NULL "
                      "RETURN b.isbn AS i ORDER BY i")
        self.assertEqual([r["i"] for r in rows], [isbn(2), isbn(3)])

    def test_unowned_book_rejected_without_writing(self):
        self.shelf([[1, 2]], 1)
        with self.assertRaises(OwnershipError):
            self.shelf([[1, 6]], 5)                       # 6 は所持していない
        self.assertEqual(self.q(ADJ_OPEN), [pair(1, 2)])

    def test_graph_as_of_returns_previous_layout(self):
        """get_graph_as_of で並べ替える前の時点を指定すると、前の並びが返る。"""
        self.shelf([[1, 2, 3]], 1)
        self.shelf([[3, 2, 1]], 5)
        before = self.repo.get_graph_as_of("U1", at(3))
        after = self.repo.get_graph_as_of("U1", at(6))
        self.assertEqual([p.isbn for p in before.placements], [isbn(1), isbn(2), isbn(3)])
        self.assertEqual([p.isbn for p in after.placements], [isbn(3), isbn(2), isbn(1)])
        self.assertEqual({(a.isbn_a, a.isbn_b) for a in before.adjacencies},
                         {(isbn(1), isbn(2)), (isbn(2), isbn(3))})
        self.assertEqual(self.repo.get_graph_as_of("U1", at(0.5)).placements, [])
        self.assertEqual(before.owned_isbns, [isbn(n) for n in (1, 2, 3, 4, 5)])
