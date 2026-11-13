"""本の概要（BookSummary）をまとめて作る。作り方は graph/main_kg/summarize.py（本棚に本が加わったときと同じ）。

  - 概要がまだない本について、紹介文（足りなければ openBD → Google Books で補う）からまとめ、
    それでも内容が分からなければウェブ検索で紹介ページを探してまとめる。
  - すでに概要がある本は飛ばす（--redo で作り直す）。

使い方（backend/ で。LLM_MODE=live のときだけLLMを呼ぶ）:
    venv/Scripts/python scripts/summarize_books.py --dry-run    # 保存もLLMの呼び出しもせず、対象を見る
    venv/Scripts/python scripts/summarize_books.py
    venv/Scripts/python scripts/summarize_books.py --web        # 情報なしの本だけ、ウェブを検索してまとめ直す
    venv/Scripts/python scripts/summarize_books.py --no-web     # ウェブ検索はしない（紹介文からだけ）
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from graph.main_kg import summarize as sm  # noqa: E402
from graph.main_kg.neo4j_driver import get_session  # noqa: E402


def _insufficient_isbns() -> set[str]:
    with get_session() as s:
        return {r["i"] for r in s.run(
            "MATCH (x:BookSummary {insufficient: true})-[:SUMMARIZES]->(b:Book) RETURN b.isbn AS i")}


async def run(books: list[dict], use_web: bool) -> None:
    from main import app
    from routers.search import lifespan

    async with lifespan(app):  # 書誌APIの共有クライアント
        counts: dict[str, int] = {}
        for b in books:
            result = await sm.summarize_book(b["isbn"], use_web=use_web)
            counts[result] = counts.get(result, 0) + 1
            print(f"  {result:12} {b['title'][:28]}")
    print("結果:", counts)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--redo", action="store_true", help="すでに概要がある本も作り直す")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--web", action="store_true", help="情報なしの本だけ、ウェブを検索してまとめ直す")
    ap.add_argument("--no-web", action="store_true", help="ウェブ検索はしない")
    args = ap.parse_args()

    books = sm.load_books()
    if args.web:
        isbns = _insufficient_isbns()
        books = [b for b in books if b["isbn"] in isbns]
    elif not args.redo:
        books = [b for b in books if not b["has_summary"]]
    if args.limit:
        books = books[:args.limit]

    print(f"対象 {len(books)} 冊")
    if args.dry_run:
        for b in books:
            print(f"  {b['title'][:30]}（紹介文 {len(b['description'])}字）")
        return

    from utils.llm_provider import get_llm_mode
    if get_llm_mode() != "live":
        sys.exit("LLM_MODE=live のときだけ概要を作れます（mock / off では作りません）")
    if args.redo or args.web:
        # 作り直すときは、いまの概要を外してから作る（summarize_book は概要がある本を飛ばすため）
        with get_session() as s:
            s.run("MATCH (x:BookSummary)-[:SUMMARIZES]->(b:Book) WHERE b.isbn IN $isbns DETACH DELETE x",
                  isbns=[b["isbn"] for b in books])
    asyncio.run(run(books, use_web=not args.no_web))


if __name__ == "__main__":
    main()
