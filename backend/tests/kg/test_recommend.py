"""問いの対象・候補生成・推薦（ルール5）・時点指定の意味づけ。"""
from graph.kg.config import QuestionWeights
from graph.kg.errors import GroundingError
from graph.kg.models import RecommendationIn, ResponseIn, SeriesIn, SubjectIn, ViaNode

from .base import USER, KgTestCase, at, book, isbn, person

SERIES = SeriesIn(title="シリーズ", id="se1")
WORK = SubjectIn(label="職業", ndl_auth_id="s-work")
TRAVEL = SubjectIn(label="紀行", ndl_auth_id="s-travel")


class QuestionTargetTest(KgTestCase):
    def setUp(self):
        super().setUp()
        self.setup_user_with_books([
            book(1, series=SERIES), book(2, series=SERIES),            # 同じシリーズ
            book(3, authors=[person("A", "a")]), book(4, authors=[person("B", "b")]),  # 著者も件名も違う
            book(5, authors=[person("C", "c")], subjects=[WORK]),
            book(6, authors=[person("C", "c")], subjects=[WORK]),      # 同じ著者・同じ件名
        ])
        self.shelf([[1, 2], [3, 4], [5, 6]], 1)

    def test_unrelated_pair_comes_before_series_pair(self):
        """同じシリーズが並んだ組より、著者も件名も違う組が先に返る。"""
        targets = self.repo.find_question_targets(USER, limit=3)
        self.assertEqual([(t.isbn_a, t.isbn_b) for t in targets],
                         [(isbn(3), isbn(4)), (isbn(1), isbn(2)), (isbn(5), isbn(6))])
        self.assertEqual([t.explainability for t in targets], [0, 3, 5])
        self.assertEqual((targets[2].shared_authors, targets[2].shared_subjects, targets[2].shared_series), (1, 1, 0))

    def test_limit_and_weights(self):
        self.assertEqual(len(self.repo.find_question_targets(USER, limit=1)), 1)
        # シリーズの重みを0にすると、シリーズの組も説明可能度0になる
        t = self.repo.find_question_targets(USER, weights=QuestionWeights(author=3, subject=2, series=0))
        self.assertEqual([(x.isbn_a, x.explainability) for x in t][:2], [(isbn(1), 0), (isbn(3), 0)])

    def test_pair_with_confirmed_connection_excluded(self):
        self.session_with_utterances(1)
        m = self.repo.create_meaning(USER, self.connection(3, 4))
        self.assertIn((isbn(3), isbn(4)), [(t.isbn_a, t.isbn_b) for t in self.repo.find_question_targets(USER)])
        self.repo.confirm_meaning(m.id)
        self.assertNotIn((isbn(3), isbn(4)), [(t.isbn_a, t.isbn_b) for t in self.repo.find_question_targets(USER)])

    def test_closed_adjacency_not_returned(self):
        self.shelf([[1], [2], [3, 4], [5, 6]], 5)
        self.assertNotIn((isbn(1), isbn(2)),
                         [(t.isbn_a, t.isbn_b) for t in self.repo.find_question_targets(USER, limit=10)])


class CandidateTest(KgTestCase):
    def setUp(self):
        super().setUp()
        b = person("B", "b")
        self.setup_user_with_books([
            book(1, authors=[b], subjects=[WORK]), book(2, subjects=[TRAVEL]),
            book(3, authors=[b]),                      # 所持していない（同じ著者）
            book(4, subjects=[WORK]),                  # 所持していない（同じ件名）
            book(5, subjects=[TRAVEL]),                # 所持していない（evocation の本の件名）
        ], owned=[1, 2])
        self.shelf([[1, 2]], 1)
        self.session_with_utterances(2)

    def test_unconfirmed_meaning_gives_no_candidates(self):
        """未確認の Meaning からは候補が生成されない。"""
        self.repo.create_meaning(USER, self.connection(1, 2))
        self.repo.create_meaning(USER, self.evocation(2))
        self.assertEqual(self.repo.find_candidates(USER), [])

    def test_confirmed_meaning_paths(self):
        m = self.repo.create_meaning(USER, self.evocation(1))
        self.repo.confirm_meaning(m.id)
        got = {(c.isbn, c.source_isbn, c.meaning_id, c.via_rel, c.via.label, c.via.key)
               for c in self.repo.find_candidates(USER)}
        self.assertEqual(got, {
            (isbn(3), isbn(1), m.id, "WRITTEN_BY", "Person", "b"),
            (isbn(4), isbn(1), m.id, "HAS_SUBJECT", "Subject", "s-work"),
        })

    def test_rejected_and_superseded_meanings_not_used(self):
        r = self.repo.create_meaning(USER, self.evocation(2))
        self.repo.reject_meaning(r.id)
        old = self.repo.create_meaning(USER, self.evocation(1))
        self.repo.confirm_meaning(old.id)
        new = self.repo.revise_meaning(old.id, self.evocation(2, utt=("UT2",)))
        cands = self.repo.find_candidates(USER)
        self.assertEqual({c.meaning_id for c in cands}, {new.id})
        self.assertEqual({c.isbn for c in cands}, {isbn(5)})

    def test_save_recommendation_requires_confirmed_meaning(self):
        proposed = self.repo.create_meaning(USER, self.evocation(1))
        rec = RecommendationIn(user_id=USER, isbn=isbn(4), rank=1, score=0.8, reason_text="理由",
                               quoted_text="発話1", anchor_isbn=isbn(1), meaning_ids=[proposed.id],
                               via=[ViaNode(label="Subject", key="s-work")], created_at=at(30))
        with self.assertRaises(GroundingError):
            self.repo.save_recommendation(rec)
        self.assertEqual(self.count("MATCH (r:Recommendation) RETURN count(r) AS c"), 0)

        self.repo.confirm_meaning(proposed.id)
        saved = self.repo.save_recommendation(rec)
        self.assertEqual(saved.condition, "proposed")              # 利用者の condition を写す
        rels = self.q("MATCH (r:Recommendation {id: $id})-[x]->(n) RETURN type(x) AS t, "
                      "coalesce(n.isbn, n.id, n.ndl_auth_id) AS k ORDER BY t", id=saved.id)
        self.assertEqual([(r["t"], r["k"]) for r in rels], [
            ("ANCHORED_AT", isbn(1)), ("FOR_USER", USER), ("GROUNDED_IN", proposed.id),
            ("RECOMMENDS", isbn(4)), ("VIA", "s-work")])

        resp = self.repo.record_response(saved.id, ResponseIn(response="moved", rating_interest=4,
                                                              rating_convincing=2, at=at(40)))
        self.assertEqual((resp.response, resp.rating_interest, resp.rating_convincing), ("moved", 4, 2))
        self.assertEqual(resp.responded_at, at(40))

    def test_invalidated_meaning_cannot_ground(self):
        old = self.repo.create_meaning(USER, self.evocation(1))
        self.repo.confirm_meaning(old.id)
        self.repo.revise_meaning(old.id, self.evocation(1, utt=("UT2",)))
        with self.assertRaises(GroundingError):
            self.repo.save_recommendation(RecommendationIn(
                user_id=USER, isbn=isbn(4), rank=1, score=1, reason_text="r", meaning_ids=[old.id]))


class MeaningAsOfTest(KgTestCase):
    def test_meanings_and_status_as_of(self):
        self.setup_user_with_books([book(1), book(2)])
        self.session_with_utterances(2)
        old = self.repo.create_meaning(USER, self.connection(1, 2), at=at(20))
        self.repo.confirm_meaning(old.id, at=at(25))
        new = self.repo.revise_meaning(old.id, self.connection(1, 2, utt=("UT2",)), at=at(30))

        def state(minutes):
            return [(m.id, m.status) for m in self.repo.get_graph_as_of(USER, at(minutes)).meanings]

        self.assertEqual(state(19), [])
        self.assertEqual(state(22), [(old.id, "proposed")])      # 確認する前の時点
        self.assertEqual(state(27), [(old.id, "confirmed")])
        self.assertEqual(state(31), [(new.id, "confirmed")])     # 古い方は無効
