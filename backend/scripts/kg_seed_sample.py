"""動作確認用のサンプルデータを入れる（graph/kg の確定スキーマ）。

利用者1人・本10冊（うち8冊を所持して本棚に並べる。2冊は推薦の候補用に所持しない）・本棚1つ・
対話1回分・Meaning 数件・推薦1件。ISBN と書誌はダミー。

先に scripts/kg_migrate.py で制約を作っておくこと。同じ利用者がすでにいれば何もせずに終わる
（削除はしないので、入れ直すときは空のデータベースに入れる）。

使い方（backend/ で）:
    venv/Scripts/python scripts/kg_seed_sample.py --database bookshelftest
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from graph.kg.db import check_database, make_driver  # noqa: E402
from graph.kg.models import (  # noqa: E402
    AskedAboutIn,
    AuthorIn,
    BookIn,
    ContributorIn,
    GroupIn,
    MeaningIn,
    NdcIn,
    PersonIn,
    PublisherIn,
    RecommendationIn,
    ResponseIn,
    SeriesIn,
    ShelfStateIn,
    SubjectIn,
    ThemeIn,
    ViaNode,
)
from graph.kg.repository import KnowledgeGraphRepository  # noqa: E402

USER = "U-SAMPLE"
SHELF = "SH-SAMPLE"
T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)


def isbn(n: int) -> str:
    return f"9780000000{n:03d}"


AUTHOR_A = PersonIn(name="山田 太郎", ndl_auth_id="dummy-auth-0001", yomi="ヤマダ, タロウ")
AUTHOR_B = PersonIn(name="鈴木花子", ndl_auth_id="dummy-auth-0002", yomi="スズキ, ハナコ")
AUTHOR_C = PersonIn(name="佐藤一郎")                       # 典拠 ID なし → "name:佐藤一郎"
TRANSLATOR = PersonIn(name="田中訳子", ndl_auth_id="dummy-auth-0004")
SUBJ_TRAVEL = SubjectIn(label="紀行", ndl_auth_id="dummy-ndlsh-0001")
SUBJ_WORK = SubjectIn(label="職業", ndl_auth_id="dummy-ndlsh-0002")
SUBJ_MYSTERY = SubjectIn(label="推理小説")                 # 典拠 ID なし → "label:推理小説"
PUB = PublisherIn(name="サンプル書房")
SERIES = SeriesIn(title="旅の記録", id="dummy-series-0001")

BOOKS = [
    BookIn(isbn=isbn(1), title="旅の記録 1", pub_date="2010.4", pages=320, authors=[AuthorIn(person=AUTHOR_A, order=0)],
           subjects=[SUBJ_TRAVEL], ndc=NdcIn(code="915.6", label="日記・書簡・紀行"), publisher=PUB,
           series=SERIES.model_copy(update={"ordinal": 1})),
    BookIn(isbn=isbn(2), title="旅の記録 2", pub_date="2011.4", pages=300, authors=[AuthorIn(person=AUTHOR_A, order=0)],
           subjects=[SUBJ_TRAVEL], ndc=NdcIn(code="915.6"), publisher=PUB,
           series=SERIES.model_copy(update={"ordinal": 2})),
    BookIn(isbn=isbn(3), title="働くということ", pub_date="2018-06-01", pages=240,
           authors=[AuthorIn(person=AUTHOR_B, order=0)], subjects=[SUBJ_WORK], ndc=NdcIn(code="366.29"), publisher=PUB),
    BookIn(isbn=isbn(4), title="転職の地図", pub_date="2020.1", pages=210, authors=[AuthorIn(person=AUTHOR_B, order=0)],
           subjects=[SUBJ_WORK], ndc=NdcIn(code="366.29"), publisher=PUB),
    BookIn(isbn=isbn(5), title="霧の館", pub_date="2015.10", pages=400, authors=[AuthorIn(person=AUTHOR_C, order=0)],
           subjects=[SUBJ_MYSTERY], ndc=NdcIn(code="913.6", label="小説"), publisher=PUB),
    BookIn(isbn=isbn(6), title="遠い海の話", pub_date="2009.3", pages=280,
           authors=[AuthorIn(person=PersonIn(name="Jane Doe", ndl_auth_id="dummy-auth-0005"), order=0)],
           contributors=[ContributorIn(person=TRANSLATOR, role="translator", order=1)],
           subjects=[SUBJ_TRAVEL], ndc=NdcIn(code="935.7"), publisher=PUB),
    BookIn(isbn=isbn(7), title="小さな台所", pub_date="2021.5", pages=180,
           authors=[AuthorIn(person=PersonIn(name="高橋みどり"), order=0)], ndc=NdcIn(code="596"), publisher=PUB),
    BookIn(isbn=isbn(8), title="星を数える", pub_date="2012.8", pages=260,
           authors=[AuthorIn(person=PersonIn(name="伊藤星"), order=0)], ndc=NdcIn(code="440"), publisher=PUB),
    # ここから所持しない本（推薦の候補）
    BookIn(isbn=isbn(9), title="旅の記録 3", pub_date="2012.4", pages=310, authors=[AuthorIn(person=AUTHOR_A, order=0)],
           subjects=[SUBJ_TRAVEL], ndc=NdcIn(code="915.6"), publisher=PUB,
           series=SERIES.model_copy(update={"ordinal": 3})),
    BookIn(isbn=isbn(10), title="仕事と人生", pub_date="2022.2", pages=230, authors=[AuthorIn(person=AUTHOR_B, order=0)],
           subjects=[SUBJ_WORK], ndc=NdcIn(code="366.29"), publisher=PUB),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", required=True)
    ap.add_argument("--production", action="store_true")
    args = ap.parse_args()
    db = check_database(args.database, args.production)

    with make_driver() as driver:
        records, _, _ = driver.execute_query("MATCH (u:User {id: $id}) RETURN count(u) AS c", id=USER, database_=db)
        if records[0]["c"]:
            print(f"{db}: 利用者 {USER} はもういるので何もしません（入れ直すときは空のデータベースに）")
            return
        repo = KnowledgeGraphRepository(driver, db, production=args.production)
        t = lambda minutes: T0 + timedelta(minutes=minutes)  # noqa: E731

        # 書誌
        for b in BOOKS:
            repo.upsert_book(b)
        # 利用者・本棚・所持
        repo.upsert_user(USER, "proposed")
        repo.upsert_shelf(USER, SHELF, "サンプルの本棚")
        for b in BOOKS[:8]:
            repo.add_ownership(USER, b.isbn, since=t(0))
        # 並べる（1段目: 旅の本と働く本、2段目: その他）→ あとで並べ替える
        repo.update_shelf_state(ShelfStateIn(
            user_id=USER, shelf_id=SHELF, at=t(1),
            tiers=[[isbn(1), isbn(2), isbn(6), isbn(3)], [isbn(4), isbn(5), None, isbn(7), isbn(8)]],
            groups=[GroupIn(id="G-travel", label="旅", isbns=[isbn(1), isbn(2), isbn(6)])]))
        moved = repo.update_shelf_state(ShelfStateIn(
            user_id=USER, shelf_id=SHELF, at=t(5),
            tiers=[[isbn(1), isbn(2), isbn(6)], [isbn(3), isbn(4), isbn(5), isbn(7), isbn(8)]],
            groups=[GroupIn(id="G-travel", label="旅", isbns=[isbn(1), isbn(2), isbn(6)]),
                    GroupIn(id="G-work", label=None, isbns=[isbn(3), isbn(4)])]))

        # 対話
        targets = repo.find_question_targets(USER)
        session = repo.create_session(USER, session_id="S-SAMPLE-1", started_at=t(10), asked_about=[
            AskedAboutIn(isbn=x, explainability=q.explainability)
            for q in targets[:1] for x in (q.isbn_a, q.isbn_b)])
        u = [
            repo.add_utterance(session.id, "system", "『働くということ』と『転職の地図』を隣に置いたのはなぜですか？",
                               utterance_id="UT-1", created_at=t(10)),
            repo.add_utterance(session.id, "user", "転職を考えていた時期にまとめて読んだからです。",
                               utterance_id="UT-2", created_at=t(11)),
            repo.add_utterance(session.id, "system", "『遠い海の話』は何を思い出させますか？",
                               utterance_id="UT-3", created_at=t(12)),
            repo.add_utterance(session.id, "user", "学生のころの一人旅です。知らない場所に行くのが好きでした。",
                               utterance_id="UT-4", created_at=t(13)),
        ]
        repo.end_session(session.id, ended_at=t(20))

        # 意味づけ
        conn = repo.create_meaning(USER, MeaningIn(
            kind="connection", utterance_ids=[u[1].id], book_isbns=[isbn(3), isbn(4)],
            reason_text="転職を考えていた時期にまとめて読んだ", confidence=0.8), at=t(15))
        repo.confirm_meaning(conn.id, at=t(16))
        evo = repo.create_meaning(USER, MeaningIn(
            kind="evocation", utterance_ids=[u[3].id], book_isbns=[isbn(6)],
            themes=[ThemeIn(id="TH-solo-trip", label="学生のころの一人旅", kind="period")],
            reason_text="学生のころの一人旅を思い出す", confidence=0.7), at=t(15))
        value = repo.create_meaning(USER, MeaningIn(
            kind="value", utterance_ids=[u[3].id],
            themes=[ThemeIn(id="TH-unknown-place", label="知らない場所に行くこと", kind="value")],
            reason_text="知らない場所に行くのが好き", confidence=0.6), at=t(15))
        repo.confirm_meaning(value.id, at=t(16))
        revised = repo.revise_meaning(evo.id, MeaningIn(
            kind="evocation", utterance_ids=[u[3].id], book_isbns=[isbn(6)],
            themes=[ThemeIn(id="TH-solo-trip", label="学生のころの一人旅", kind="period")],
            reason_text="一人旅に出たくなる", confidence=0.9), at=t(17))

        # 推薦
        candidates = repo.find_candidates(USER)
        rec = None
        # 「転職の時期」のつながり（connection）から、同じ件名を経由して見つかった候補を推薦する
        picked = [c for c in candidates if c.meaning_id == conn.id and c.via_rel == "HAS_SUBJECT"]
        if picked:
            c = picked[0]
            rec = repo.save_recommendation(RecommendationIn(
                user_id=USER, isbn=c.isbn, rank=1, score=0.9, anchor_isbn=c.source_isbn,
                reason_text="転職を考えていた時期に読んだ本と同じ件名の本です",
                quoted_text=u[1].text, meaning_ids=[c.meaning_id], via=[ViaNode(**c.via.model_dump())],
                created_at=t(21)))
            repo.record_response(rec.id, ResponseIn(response="accepted", rating_interest=4,
                                                    rating_convincing=5, at=t(22)))

        before = repo.get_graph_as_of(USER, t(3))
        after = repo.get_graph_as_of(USER, t(30))
        counts, _, _ = driver.execute_query(
            "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS c ORDER BY label", database_=db)

    print(f"{db}: サンプルデータを入れました")
    print("  ノード:", ", ".join(f"{r['label']} {r['c']}" for r in counts))
    print(f"  並べ替え: {moved.model_dump()}")
    print(f"  問いの対象: {[(q.isbn_a[-3:], q.isbn_b[-3:], q.explainability) for q in targets]}")
    print(f"  意味づけ: connection(確認済み) / evocation → 修正 {revised.id[:8]}（古い方 {evo.id[:8]} は無効）"
          f" / value(確認済み)")
    print(f"  候補: {len(candidates)} 件  推薦: {rec.isbn if rec else 'なし'}")
    print(f"  時点指定: 並べ替え前 段1={[p.isbn[-3:] for p in before.placements if p.tier == 0]}"
          f" / 後 段1={[p.isbn[-3:] for p in after.placements if p.tier == 0]}")


if __name__ == "__main__":
    main()
