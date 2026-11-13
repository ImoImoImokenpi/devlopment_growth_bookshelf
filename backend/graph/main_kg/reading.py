"""本を読んだかどうか（持ち主ごと・本棚ごと）。

  (:Participant)-[:OWNS {readStatus: "read" | "unread"}]->(:Book)

持ち主が本の詳細パネルで切り替える。まだ切り替えていない本は、
  - おすすめで加わった本（OWNS.addedBy = "recommendation"）→ まだ読んでいない
  - それ以外（持ち主が自分で並べた本）                       → 読んだ
とみなす。

まだ読んでいない本は、おすすめの根拠にしない（読んでいない本の印象から次の本を選ぶと、
持ち主の読書から離れていくため）。routers/recommend.py と graph/recommendation/store.py が使う。
"""
from __future__ import annotations

from graph.main_kg.neo4j_driver import get_session

READ_STATUSES = ("read", "unread")


def unread_cond(own: str = "own") -> str:
    """Cypher の条件式: OWNS の関係 `own` の本がまだ読んでいない本なら真。"""
    return (
        f"coalesce({own}.readStatus, CASE WHEN {own}.addedBy = 'recommendation' "
        f"THEN 'unread' ELSE 'read' END) = 'unread'"
    )


def get_read_status(participant_id: str, isbn: str) -> str | None:
    """'read' / 'unread'（本棚にその本がなければ None）。"""
    with get_session() as s:
        row = s.run(
            f"""
            MATCH (:Participant {{participantId: $pid}})-[own:OWNS]->(:Book {{isbn: $isbn}})
            RETURN CASE WHEN {unread_cond()} THEN 'unread' ELSE 'read' END AS status
            """,
            pid=participant_id, isbn=isbn,
        ).single()
        return row["status"] if row else None


def set_read_status(participant_id: str, isbn: str, status: str) -> bool:
    """読んだ・まだ読んでいないを記録する。本棚にその本がなければ False。"""
    if status not in READ_STATUSES:
        raise ValueError(status)
    with get_session() as s:
        row = s.run(
            """
            MATCH (:Participant {participantId: $pid})-[own:OWNS]->(:Book {isbn: $isbn})
            SET own.readStatus = $status, own.readStatusAt = datetime()
            RETURN count(own) AS n
            """,
            pid=participant_id, isbn=isbn, status=status,
        ).single()
        return bool(row and row["n"])
