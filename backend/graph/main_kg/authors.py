"""著者の持ち方と読み方（Neo4j）。

著者は Neo4j では次の形だけで持つ（Book.authors という文字列のプロパティは持たない）:

    (:Book)-[:WRITTEN_BY {role, order}]->(:Author {name})

  - name : 役割の語を外した名前（「村上春樹 [著]」→「村上春樹」。graph/main_kg/book_features.py）
  - role : author / translator / editor / illustrator
  - order: 書誌に載っている順（0から）

書くのは graph/main_kg/neo4j_crud.py の link_book_creators だけ。
読むときは下の式を使い、書誌の順に集める（order のない古い関係は後ろに、名前の順で並ぶ）。
書誌の生の著者文字列（「村上春樹 [著]」のまま）は SQLite の registered_books.authors にある。
"""

# 本 b の著者名のリスト。WITH / RETURN の中で使う。例: "WITH b, " + AUTHOR_NAMES + " AS authors"
AUTHOR_NAMES = (
    "COLLECT { MATCH (b)-[w:WRITTEN_BY]->(a:Author) "
    "RETURN a.name ORDER BY coalesce(w.order, 999), a.name }"
)

# 本 b の著者の [{name, role}]
AUTHOR_LIST = (
    "COLLECT { MATCH (b)-[w:WRITTEN_BY]->(a:Author) "
    "RETURN {name: a.name, role: coalesce(w.role, 'author')} ORDER BY coalesce(w.order, 999), a.name }"
)
