"""本どうしの関係を、保存せずにそのつどクエリで求める（設計: 「保存せず、必要なときにクエリで求めるもの」）。

  - 同じ著者の本（役割が「著」の著者が同じ。訳者・編者だけが同じ本は含めない）
  - 同じ分類の本（NDC の3桁が同じ。なければ2桁 → 1桁で比べる）
  - 年代が近い本（最初に出版された年、なければその版の発行年の差が years 年以内。years 年ちょうどを含む）
  - 隣り合う本（今の本棚で隣の位置。グリッドでは同じ行の隣のマス）
  - 同じ意味づけの本（持ち主が付けた意味づけごと）
  - 概要のキーワードが重なる本（BookSummary の keywords が1つ以上同じ）

どれもその参加者の本棚にある本の中で求める。
"""
from __future__ import annotations

from graph.main_kg.neo4j_driver import get_session

DEFAULT_YEARS = 5

# 年は "2004" "2004.3" "2004-03-01" などで入っているので、先頭の4桁を年とみなす
_YEAR = "toInteger(left(coalesce(toString({b}.firstPublishedYear), toString({b}.published_year), ''), 4))"


def related_books(participant_id: str, isbn: str, years: int = DEFAULT_YEARS) -> dict | None:
    """本1冊について、本棚の中の関係する本を返す。本が本棚に無ければ None。
    戻り値: {isbn, title, year, same_author, same_ndc, close_year, neighbors}
      各リストは [{isbn, title, ...}]"""
    with get_session() as s:
        head = s.run(
            f"""
            MATCH (:Participant {{participantId: $pid}})-[:OWNS]->(b:Book {{isbn: $isbn}})
            RETURN b.title AS title, {_YEAR.format(b="b")} AS year
            """,
            pid=participant_id, isbn=isbn,
        ).single()
        if not head:
            return None

        same_author = [dict(r) for r in s.run(
            """
            MATCH (:Participant {participantId: $pid})-[:OWNS]->(b:Book {isbn: $isbn})
                  -[w:WRITTEN_BY]->(a:Author)<-[w2:WRITTEN_BY]-(o:Book)<-[:OWNS]-(:Participant {participantId: $pid})
            WHERE o.isbn <> $isbn AND coalesce(w.role, 'author') = 'author' AND coalesce(w2.role, 'author') = 'author'
            RETURN o.isbn AS isbn, o.title AS title, collect(DISTINCT a.name) AS authors
            ORDER BY o.title
            """,
            pid=participant_id, isbn=isbn,
        )]

        same_ndc = [dict(r) for r in s.run(
            """
            MATCH (:Participant {participantId: $pid})-[:OWNS]->(b:Book {isbn: $isbn})-[:CLASSIFIED_AS]->(n:NDC)
            WITH n.code AS code
            MATCH (:Participant {participantId: $pid})-[:OWNS]->(o:Book)-[:CLASSIFIED_AS]->(m:NDC)
            WHERE o.isbn <> $isbn
            WITH o, code, m.code AS other,
                 CASE WHEN left(m.code, 3) = left(code, 3) THEN 3
                      WHEN left(m.code, 2) = left(code, 2) THEN 2
                      WHEN left(m.code, 1) = left(code, 1) THEN 1 ELSE 0 END AS level
            WHERE level > 0
            RETURN o.isbn AS isbn, o.title AS title, other AS ndc, level
            ORDER BY level DESC, o.title
            """,
            pid=participant_id, isbn=isbn,
        )]

        close_year = [dict(r) for r in s.run(
            f"""
            MATCH (:Participant {{participantId: $pid}})-[:OWNS]->(o:Book)
            WHERE o.isbn <> $isbn AND $year IS NOT NULL
            WITH o, {_YEAR.format(b="o")} AS y
            WHERE y IS NOT NULL AND abs(y - $year) <= $years
            RETURN o.isbn AS isbn, o.title AS title, y AS year, abs(y - $year) AS diff
            ORDER BY diff, o.title
            """,
            pid=participant_id, isbn=isbn, year=head["year"], years=years,
        )]

        neighbors = [dict(r) for r in s.run(
            """
            MATCH (pos:ShelfPosition {participantId: $pid})-[:LOCATES]->(:Book {isbn: $isbn})
            MATCH (other:ShelfPosition {participantId: $pid})-[:LOCATES]->(o:Book)
            WHERE other.shelfIndex = pos.shelfIndex AND abs(other.columnIndex - pos.columnIndex) = 1
            RETURN o.isbn AS isbn, o.title AS title,
                   CASE WHEN other.columnIndex < pos.columnIndex THEN 'left' ELSE 'right' END AS side
            ORDER BY side
            """,
            pid=participant_id, isbn=isbn,
        )]

        # この本に付いている持ち主の意味づけと、同じ意味づけを持つほかの本
        concepts = [dict(r) for r in s.run(
            """
            MATCH (:Participant {participantId: $pid})-[:OWNS]->(b:Book {isbn: $isbn})
                  -[:CONCEPT {participantId: $pid}]->(c:Concept {participantId: $pid})
            OPTIONAL MATCH (c)<-[:CONCEPT {participantId: $pid}]-(o:Book)<-[:OWNS]-(:Participant {participantId: $pid})
            WHERE o.isbn <> $isbn
            WITH c, [x IN collect(DISTINCT {isbn: o.isbn, title: o.title}) WHERE x.isbn IS NOT NULL] AS books
            RETURN c.conceptId AS concept_id, c.text AS text, books
            ORDER BY c.createdAt, c.text
            """,
            pid=participant_id, isbn=isbn,
        )]

        # 概要（BookSummary）のキーワードが重なる本（共有の層。持ち主の意味づけとは別）
        shared_keywords = [dict(r) for r in s.run(
            """
            MATCH (x:BookSummary)-[:SUMMARIZES]->(:Book {isbn: $isbn})
            WITH coalesce(x.keywords, []) AS mine
            WHERE size(mine) > 0
            MATCH (:Participant {participantId: $pid})-[:OWNS]->(o:Book)<-[:SUMMARIZES]-(y:BookSummary)
            WHERE o.isbn <> $isbn
            WITH o, [k IN coalesce(y.keywords, []) WHERE k IN mine] AS common
            WHERE size(common) > 0
            RETURN o.isbn AS isbn, o.title AS title, common AS keywords
            ORDER BY size(common) DESC, o.title
            """,
            pid=participant_id, isbn=isbn,
        )]

    return {
        "isbn": isbn, "title": head["title"], "year": head["year"], "years": years,
        "concepts": concepts, "shared_keywords": shared_keywords,
        "same_author": same_author, "same_ndc": same_ndc, "close_year": close_year, "neighbors": neighbors,
    }
