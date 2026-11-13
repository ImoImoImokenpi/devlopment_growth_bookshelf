"""Neo4j の著者を WRITTEN_BY だけにそろえる（Book.authors という文字列のプロパティをなくす）。

そろえたあとの形（graph/main_kg/authors.py）:
    (:Book)-[:WRITTEN_BY {role, order}]->(:Author {name})

本ごとに次のことをする:
  1. 書誌の著者文字列を決める: SQLite の registered_books.authors → なければ Neo4j の Book.authors
  2. 文字列があれば、名前・役割・順番に分けて WRITTEN_BY をつなぎ直す（neo4j_crud.link_book_creators）
     文字列がなければ、今の WRITTEN_BY を残し、order のないものに名前の順で order を付ける
  3. Book.authors を外す

既定では何も書き換えず、どう変わるかを表示するだけ。--apply を付けたときだけ書き換える。
書き換える前に、すべての本の Book.authors と WRITTEN_BY を JSON に書き出す（--backup で場所を変えられる）。

使い方（backend/ で）:
    venv/Scripts/python scripts/migrate_authors_to_written_by.py            # 見るだけ
    venv/Scripts/python scripts/migrate_authors_to_written_by.py --apply    # 書き換える
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal  # noqa: E402
from graph.main_kg.authors import AUTHOR_LIST  # noqa: E402
from graph.main_kg.book_features import split_creators  # noqa: E402
from graph.main_kg.neo4j_crud import link_book_creators  # noqa: E402
from graph.main_kg.neo4j_driver import get_session  # noqa: E402
from models import RegisteredBook  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="実際に書き換える（付けなければ見るだけ）")
    ap.add_argument("--backup", default=f"neo4j_backup_authors_before_unify_{datetime.now():%Y%m%d_%H%M%S}.json")
    args = ap.parse_args()

    with get_session() as s:
        books = [dict(r) for r in s.run(
            """
            MATCH (b:Book)
            RETURN b.isbn AS isbn, b.title AS title, b.authors AS authors_prop,
                   COLLECT { MATCH (b)-[w:WRITTEN_BY]->(a:Author)
                             RETURN {name: a.name, role: w.role, order: w.order}
                             ORDER BY coalesce(w.order, 999), a.name } AS written_by,
                   """ + AUTHOR_LIST + """ AS ordered
            ORDER BY b.isbn
            """
        )]
    db = SessionLocal()
    try:
        raw_sqlite = {r.isbn: r.authors for r in db.query(RegisteredBook.isbn, RegisteredBook.authors)}
    finally:
        db.close()

    plan = []
    for b in books:
        raw = raw_sqlite.get(b["isbn"]) or b["authors_prop"]
        if raw and raw.strip() and raw.strip() != "不明":
            creators = split_creators(raw)
            source = "sqlite" if raw_sqlite.get(b["isbn"]) else "book.authors"
        else:
            creators = [(a["name"], a["role"]) for a in b["ordered"]]
            source = "written_by"
        plan.append({**b, "creators": creators, "source": source})

    with_prop = sum(1 for p in plan if p["authors_prop"] is not None)
    changed = [p for p in plan
               if [(a["name"], a["role"]) for a in p["written_by"]] != p["creators"]
               or any(a["order"] is None for a in p["written_by"])]
    print(f"本 {len(plan)} 冊 / Book.authors を持つ本 {with_prop} 冊 / WRITTEN_BY が変わる本 {len(changed)} 冊")
    for p in changed:
        before = [(a["name"], a["role"], a["order"]) for a in p["written_by"]]
        print(f"  {p['isbn']} {str(p['title'])[:24]} [{p['source']}]\n    前: {before}\n    後: {p['creators']}")

    if not args.apply:
        print("見るだけで終わりました（書き換えるには --apply）")
        return

    json.dump([{"isbn": p["isbn"], "authors": p["authors_prop"], "written_by": p["written_by"]} for p in plan],
              open(args.backup, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"今の著者を書き出しました: {args.backup}")

    with get_session() as s:
        for p in plan:
            if p["source"] == "written_by":
                # 書誌の文字列がない本は、今のつながりを残して順番だけ付ける
                s.run(
                    """
                    MATCH (b:Book {isbn: $isbn})
                    WITH b, COLLECT { MATCH (b)-[w:WRITTEN_BY]->(a:Author)
                                      RETURN w ORDER BY coalesce(w.order, 999), a.name } AS ws
                    UNWIND range(0, size(ws) - 1) AS i
                    WITH ws[i] AS w, i
                    SET w.order = i
                    """,
                    isbn=p["isbn"],
                )
            else:
                link_book_creators(s, p["isbn"], p["creators"])
        removed = s.run(
            "MATCH (b:Book) WHERE b.authors IS NOT NULL REMOVE b.authors RETURN count(b) AS c"
        ).single()["c"]
    print(f"WRITTEN_BY をそろえ、Book.authors を {removed} 冊から外しました")


if __name__ == "__main__":
    main()
