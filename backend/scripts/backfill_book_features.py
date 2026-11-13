"""既存の Book ノードに「機械的に決まる特徴」を付け、著者を役割つきでつなぎ直す（共有の層）。

  - 著者: 「村上春樹 [著]」のような名前の Author ノードを、名前「村上春樹」＋ WRITTEN_BY.role="author" に直す。
    つながる本がなくなった古い Author ノードは消す。
  - 特徴: 判型・厚さ・背の色の名前・翻訳書かどうか・分類の名前・シリーズ名・巻数（graph/main_kg/book_features.py）

書き換える前に、今の著者のつながりを JSON に書き出す（--backup で場所を変えられる）。

使い方（backend/ で）:
    venv/Scripts/python scripts/backfill_book_features.py
    venv/Scripts/python scripts/backfill_book_features.py --dry-run   # 書き換えずに結果だけ見る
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
from graph.main_kg.book_features import derive_features, split_creators  # noqa: E402
from graph.main_kg.neo4j_crud import link_book_creators  # noqa: E402
from graph.main_kg.neo4j_driver import get_session  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backup", default=f"neo4j_backup_authors_{datetime.now():%Y%m%d_%H%M%S}.json")
    args = ap.parse_args()

    with get_session() as s:
        books = [dict(r) for r in s.run(
            """
            MATCH (b:Book)
            OPTIONAL MATCH (b)-[:CLASSIFIED_AS]->(n:NDC)
            WITH b, head(collect(n.code)) AS ndc
            RETURN b.isbn AS isbn, b.title AS title,
                   b.height_mm AS height_mm, b.pages AS pages, b.spine_color AS spine_color,
                   """ + AUTHOR_LIST + """ AS author_nodes, ndc
            """
        )]
    # 書誌の生の著者文字列（「村上春樹 [著]」のまま）は SQLite にある（Neo4j の Book には持たない）
    from models import RegisteredBook
    db = SessionLocal()
    try:
        raw_authors = {r.isbn: r.authors for r in db.query(RegisteredBook.isbn, RegisteredBook.authors)}
    finally:
        db.close()

    if not args.dry_run:
        json.dump([{"isbn": b["isbn"], "authors": b["author_nodes"]} for b in books],
                  open(args.backup, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"著者のつながりを書き出しました: {args.backup}")

    changed = 0
    with get_session() as s:
        for b in books:
            # 書誌の著者文字列（SQLite）があればそれを、なければ今の著者のつながり（順番・役割つき）を元にする
            raw = raw_authors.get(b["isbn"])
            if raw and raw != "不明":
                creators = split_creators(raw)
            else:
                creators = [(a["name"], a["role"]) for a in b["author_nodes"]]
            features = derive_features(
                title=b["title"], height_mm=b["height_mm"], pages=b["pages"],
                spine_color=b["spine_color"], ndc=b["ndc"], creators=creators,
            )
            if args.dry_run:
                print(f"{b['isbn']} {str(b['title'])[:20]} | {b['author_nodes']} → {creators} | {features}")
                continue
            link_book_creators(s, b["isbn"], creators)
            s.run("MATCH (b:Book {isbn: $isbn}) SET b += $features", isbn=b["isbn"], features=features)
            changed += 1
        if not args.dry_run:
            orphans = s.run(
                "MATCH (a:Author) WHERE NOT (a)<-[:WRITTEN_BY]-() DELETE a RETURN count(a) AS c"
            ).single()["c"]
            print(f"本 {changed} 冊を更新し、つながる本のない著者ノード {orphans} 件を消しました")


if __name__ == "__main__":
    main()
