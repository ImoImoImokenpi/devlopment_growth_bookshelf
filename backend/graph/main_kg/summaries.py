"""本の概要（BookSummary、LLMが書誌の内容紹介文からまとめたもの。全参加者で共有）の読み出し。
作るのは scripts/summarize_books.py。"""
from __future__ import annotations

from graph.main_kg.neo4j_driver import get_session


def get_book_summary(isbn: str) -> dict | None:
    """戻り値: {summary, keywords, insufficient, source, source_urls, model, created_at}（概要の記録がなければ None）"""
    with get_session() as s:
        row = s.run(
            """
            MATCH (x:BookSummary)-[:SUMMARIZES]->(:Book {isbn: $isbn})
            RETURN x.summary AS summary, x.keywords AS keywords, x.insufficient AS insufficient,
                   x.source AS source, coalesce(x.sourceUrls, []) AS source_urls, x.model AS model, toString(date(x.createdAt)) AS created_at
            ORDER BY x.createdAt DESC
            LIMIT 1
            """,
            isbn=isbn,
        ).single()
        return dict(row) if row else None
