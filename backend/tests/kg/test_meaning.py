"""意味づけ層: 発話IDが必須（ルール2）、kind ごとの本数・テーマ数（ルール3）、修正（ルール4）。"""
from graph.kg.errors import (
    ForeignUtteranceError,
    InvalidStateError,
    MeaningShapeError,
    MissingUtteranceError,
    OwnershipError,
)
from graph.kg.models import MeaningIn, ThemeIn

from .base import USER, KgTestCase, at, book, isbn


class MeaningTestBase(KgTestCase):
    def setUp(self):
        super().setUp()
        self.setup_user_with_books([book(n) for n in (1, 2, 3)], owned=[1, 2])
        self.utts = self.session_with_utterances(2)

    def meanings(self) -> int:
        return self.count("MATCH (m:Meaning) RETURN count(m) AS c")


class RequiresUtteranceTest(MeaningTestBase):
    def test_no_utterance_raises(self):
        """発話IDなしで Meaning を作ると例外になる。"""
        for bad in ([], [""], ["  "]):
            with self.subTest(ids=bad), self.assertRaises(MissingUtteranceError):
                self.repo.create_meaning(USER, self.connection(1, 2, utt=bad))
        self.assertEqual(self.meanings(), 0)

    def test_unknown_or_foreign_utterance_raises(self):
        with self.assertRaises(ForeignUtteranceError):
            self.repo.create_meaning(USER, self.connection(1, 2, utt=("UT1", "NOPE")))
        # ほかの利用者の対話の発話
        self.repo.upsert_user("U2", "baseline")
        s2 = self.repo.create_session("U2", session_id="S2")
        self.repo.add_utterance(s2.id, "user", "他人の発話", utterance_id="UT-OTHER")
        with self.assertRaises(ForeignUtteranceError):
            self.repo.create_meaning(USER, self.connection(1, 2, utt=("UT-OTHER",)))
        self.assertEqual(self.meanings(), 0)

    def test_derived_from_created(self):
        m = self.repo.create_meaning(USER, self.connection(1, 2, utt=("UT1", "UT2")))
        self.assertEqual(m.utterance_ids, ["UT1", "UT2"])
        self.assertEqual(self.count("MATCH (:Meaning)-[r:DERIVED_FROM]->(:Utterance) RETURN count(r) AS c"), 2)


class ShapeTest(MeaningTestBase):
    def test_wrong_counts_raise(self):
        """kind ごとの本数・テーマ数が違うと例外になる。"""
        theme = ThemeIn(id="TH1", label="t", kind="period")
        cases = [
            ("connection", [isbn(1)], []),                    # 本が1冊
            ("connection", [isbn(1), isbn(2)], [theme]),      # テーマがある
            ("connection", [isbn(1), isbn(1)], []),           # 同じ本2回
            ("evocation", [isbn(1)], []),                     # テーマがない
            ("evocation", [isbn(1), isbn(2)], [theme]),       # 本が2冊
            ("evocation", [], [theme]),                       # 本がない
            ("value", [isbn(1)], [theme]),                    # 本がある
            ("value", [], []),                                # テーマがない
            ("value", [], [theme, ThemeIn(id="TH2", label="u", kind="value")]),  # テーマが2つ
        ]
        for kind, books, themes in cases:
            with self.subTest(kind=kind, books=len(books), themes=len(themes)):
                with self.assertRaises(MeaningShapeError):
                    self.repo.create_meaning(USER, MeaningIn(kind=kind, utterance_ids=["UT1"],
                                                             book_isbns=books, themes=themes))
        self.assertEqual(self.meanings(), 0)

    def test_correct_counts_pass(self):
        c = self.repo.create_meaning(USER, self.connection(1, 2))
        e = self.repo.create_meaning(USER, self.evocation(1))
        v = self.repo.create_meaning(USER, MeaningIn(kind="value", utterance_ids=["UT2"],
                                                     themes=[ThemeIn(id="TH9", label="自由", kind="value")]))
        self.assertEqual((c.book_isbns, c.theme_ids), ([isbn(1), isbn(2)], []))
        self.assertEqual((e.book_isbns, e.theme_ids), ([isbn(1)], ["TH1"]))
        self.assertEqual((v.book_isbns, v.theme_ids), ([], ["TH9"]))
        self.assertEqual(self.meanings(), 3)
        self.assertEqual(c.status, "proposed")
        self.assertIsNone(c.invalid_at)

    def test_book_not_owned_raises(self):
        with self.assertRaises(OwnershipError):
            self.repo.create_meaning(USER, self.connection(1, 3))   # 3 は所持していない
        self.assertEqual(self.meanings(), 0)

    def test_theme_reused_by_id(self):
        self.repo.create_meaning(USER, self.evocation(1, theme_id="TH1"))
        self.repo.create_meaning(USER, self.evocation(2, theme_id="TH1"))
        self.assertEqual(self.count("MATCH (t:Theme) RETURN count(t) AS c"), 1)


class ConfirmRejectTest(MeaningTestBase):
    def test_confirm_and_reject(self):
        a = self.repo.create_meaning(USER, self.connection(1, 2))
        b = self.repo.create_meaning(USER, self.evocation(1))
        self.assertEqual(self.repo.confirm_meaning(a.id, at=at(30)).status, "confirmed")
        self.assertEqual(self.repo.reject_meaning(b.id, at=at(30)).status, "rejected")
        with self.assertRaises(InvalidStateError):
            self.repo.confirm_meaning(a.id)
        with self.assertRaises(InvalidStateError):
            self.repo.confirm_meaning(b.id)


class ReviseTest(MeaningTestBase):
    def test_revise_sets_invalid_at_and_supersedes(self):
        """revise_meaning のあと、古い Meaning に invalid_at が入り、SUPERSEDES がつながる。"""
        old = self.repo.create_meaning(USER, self.connection(1, 2), at=at(20))
        self.repo.confirm_meaning(old.id, at=at(21))
        new = self.repo.revise_meaning(old.id, self.connection(1, 2, utt=("UT2",)).model_copy(
            update={"reason_text": "直した理由"}), at=at(30))

        rows = self.q("MATCH (n:Meaning {id: $new})-[s:SUPERSEDES]->(o:Meaning {id: $old}) "
                      "RETURN o.invalid_at AS inv, s.at AS sat", new=new.id, old=old.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["inv"].to_native(), at(30))
        self.assertEqual(rows[0]["sat"].to_native(), at(30))
        self.assertEqual(new.supersedes, old.id)
        self.assertEqual(new.status, "confirmed")    # 本人が直したものは確認済み
        self.assertEqual(new.reason_text, "直した理由")
        self.assertIsNone(new.invalid_at)
        self.assertEqual(self.meanings(), 2)         # 古い方も消えずに残る

    def test_revise_twice_from_old_raises(self):
        old = self.repo.create_meaning(USER, self.connection(1, 2))
        self.repo.revise_meaning(old.id, self.connection(1, 2))
        with self.assertRaises(InvalidStateError):
            self.repo.revise_meaning(old.id, self.connection(1, 2))

    def test_revise_validates_new_content(self):
        old = self.repo.create_meaning(USER, self.connection(1, 2))
        with self.assertRaises(MissingUtteranceError):
            self.repo.revise_meaning(old.id, self.connection(1, 2, utt=()))
        with self.assertRaises(MeaningShapeError):
            self.repo.revise_meaning(old.id, self.evocation(1).model_copy(update={"themes": []}))
        self.assertEqual(self.q("MATCH (m:Meaning {id: $id}) RETURN m.invalid_at AS i", id=old.id), [{"i": None}])
