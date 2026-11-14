"""対話の前後の状態の記録（評価用。画面には出さない）。

  (:EvaluationSnapshot {
      snapshotId, participantId, sessionId,
      phase: "start" | "end",
      closedBy: "end_button" | "next_start",   phase=end のとき。次の対話の開始で閉じた場合は、
                                                 閉じたときの状態なので、間に別の変更が入っていることがある
      takenAt, schemaVersion,
      state:   JSON文字列（本棚の並び・本・意味づけ。metrics.py の「状態の形」）,
      metrics: JSON文字列（その時点の指標。metrics.snapshot_metrics）
  })-[:SNAPSHOT_OF]->(:DialogueSession)

状態をまるごと残すので、指標の定義をあとで変えても、記録した状態から計算し直せる。
並びは画面の本棚（SQLite の ShelfLayout）を、本と意味づけは知識グラフ（Neo4j）を正として読む。

対話がどう始まったかは DialogueSession に残す（startTrigger / startSelectedIsbn）。
始めたときの LLM のモードも残す（llmMode: live / mock / off）。

試しの対話は評価から外す（is_trial）。試しとみなすのは:
  - 試し用の本棚（SQLite の bookshelves.is_trial）での対話
  - LLM が live でない（mock / off）ときの対話。llmMode を残す前の対話は、返事の頭の「（モック）」で見分ける
"""
from __future__ import annotations

import json
import uuid

from graph.evaluation.metrics import diff_metrics, snapshot_metrics
from graph.main_kg.neo4j_driver import get_session
from graph.main_kg.reading import unread_cond

SCHEMA_VERSION = 1
START_TRIGGERS = ("button", "book", "prompt", "other")


def collect_state(participant_id: str) -> dict:
    from database import SessionLocal
    from models import ShelfLayout
    from shelf_period import PRESENT
    from utils.shelf_utils import ShelfService

    with SessionLocal() as db:
        rows = (
            db.query(ShelfLayout)
            .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
                    ShelfLayout.provisional.isnot(True))   # 推薦の仮置きは除く
            .order_by(ShelfLayout.shelf_index, ShelfLayout.order_index, ShelfLayout.id)
            .all()
        )
        layout = [(r.isbn, r.shelf_index, r.order_index) for r in rows]
        cols = ShelfService().grid_cols(db, participant_id, PRESENT)

    with get_session() as s:
        owned = {r["isbn"]: dict(r) for r in s.run(
            f"""
            MATCH (:Participant {{participantId: $pid}})-[own:OWNS]->(b:Book)
            RETURN b.isbn AS isbn, b.title AS title, own.addedBy AS added_by,
                   {unread_cond('own')} AS unread, toString(own.addedAt) AS added_at
            """,
            pid=participant_id,
        )}
        concepts = [dict(r) for r in s.run(
            """
            MATCH (c:Concept {participantId: $pid})
            OPTIONAL MATCH (b:Book)-[r:CONCEPT {participantId: $pid}]->(c)
            WITH c, collect(CASE WHEN b IS NULL THEN NULL ELSE
                {isbn: b.isbn, origin: r.origin, confidence: r.confidence, strength: r.strength} END) AS links
            RETURN c.conceptId AS concept_id, c.text AS text, links
            ORDER BY c.createdAt, c.text
            """,
            pid=participant_id,
        )]

    books, seen = [], set()
    for isbn, row, col in layout:
        if isbn in seen:  # 同じ本が2冊あるときは最初の位置だけ（知識グラフの本は1冊）
            continue
        seen.add(isbn)
        o = owned.get(isbn, {})
        books.append({
            "isbn": isbn, "title": o.get("title"), "row": row, "col": col,
            "added_by": o.get("added_by"), "unread": bool(o.get("unread")), "added_at": o.get("added_at"),
        })
    return {"grid_cols": cols, "books": books, "concepts": concepts}


def take_snapshot(participant_id: str, session_id: str, phase: str, closed_by: str | None = None) -> str:
    """今の状態を記録する。同じ対話・同じ phase の記録がすでにあれば何もしない（最初の1回だけ残す）。"""
    with get_session() as s:
        exists = s.run(
            "MATCH (x:EvaluationSnapshot {participantId: $pid, sessionId: $sid, phase: $phase}) RETURN x.snapshotId AS id",
            pid=participant_id, sid=session_id, phase=phase,
        ).single()
    if exists:
        return exists["id"]
    state = collect_state(participant_id)
    snapshot_id = str(uuid.uuid4())
    with get_session() as s:
        s.run(
            """
            MATCH (sess:DialogueSession {sessionId: $sid, participantId: $pid})
            CREATE (x:EvaluationSnapshot {
                snapshotId: $id, participantId: $pid, sessionId: $sid, phase: $phase, closedBy: $closed_by,
                takenAt: datetime(), schemaVersion: $ver, state: $state, metrics: $metrics
            })-[:SNAPSHOT_OF]->(sess)
            """,
            pid=participant_id, sid=session_id, id=snapshot_id, phase=phase, closed_by=closed_by,
            ver=SCHEMA_VERSION, state=json.dumps(state, ensure_ascii=False),
            metrics=json.dumps(snapshot_metrics(state), ensure_ascii=False),
        )
    return snapshot_id


def record_start(participant_id: str, session_id: str, trigger: str, selected_isbn: str | None,
                 llm_mode: str | None = None, prompt: str | None = None) -> None:
    """対話がどう始まったか（ボタン・本を選んで・本棚の問いかけから・その他）、そのとき選んでいた本、
    本棚の問いかけから始めたならその問い、LLM のモード。"""
    with get_session() as s:
        s.run(
            """
            MATCH (sess:DialogueSession {sessionId: $sid, participantId: $pid})
            SET sess.startTrigger = $trigger, sess.startSelectedIsbn = $isbn,
                sess.llmMode = $mode, sess.startPrompt = $prompt
            """,
            pid=participant_id, sid=session_id,
            trigger=trigger if trigger in START_TRIGGERS else "other", isbn=selected_isbn,
            mode=llm_mode, prompt=prompt,
        )


def trial_scopes() -> set[str]:
    """試し用の本棚のスコープID。"""
    from database import SessionLocal
    from models import Bookshelf
    with SessionLocal() as db:
        return {r.scope_id for r in db.query(Bookshelf.scope_id).filter(Bookshelf.is_trial.is_(True))}


def count_book_request(participant_id: str, session_id: str) -> None:
    """対話の中で「本を入れて」と頼まれた（LLMが冊数を受け取った）回数を数える。"""
    with get_session() as s:
        s.run(
            """
            MATCH (sess:DialogueSession {sessionId: $sid, participantId: $pid})
            SET sess.bookRequestCount = coalesce(sess.bookRequestCount, 0) + 1
            """,
            pid=participant_id, sid=session_id,
        )


def close_open_sessions(participant_id: str) -> list[str]:
    """終える操作がないまま残った対話（画面を閉じた・再読み込みした）を、終わった状態の記録を付けて閉じる。
    新しい対話を始める直前に呼ぶ（その時点の状態を「終わり」として残す）。"""
    with get_session() as s:
        sids = [r["sid"] for r in s.run(
            "MATCH (sess:DialogueSession {participantId: $pid, status: 'active'}) RETURN sess.sessionId AS sid",
            pid=participant_id,
        )]
    for sid in sids:
        take_snapshot(participant_id, sid, "end", closed_by="next_start")
        with get_session() as s:
            s.run(
                """
                MATCH (sess:DialogueSession {sessionId: $sid, participantId: $pid})
                SET sess.status = 'ended', sess.endedAt = datetime(), sess.closedBy = 'next_start'
                """,
                pid=participant_id, sid=sid,
            )
    return sids


# ============================================================
# 読み出し（書き出しスクリプトと API から使う）
# ============================================================

def session_stats(participant_id: str, session_id: str) -> dict:
    """対話の中で起きたこと（発言・意味づけの候補・おすすめ・移動）の数。"""
    with get_session() as s:
        row = s.run(
            """
            MATCH (sess:DialogueSession {sessionId: $sid, participantId: $pid})
            OPTIONAL MATCH (sess)-[:HAS_TURN]->(t:DialogueTurn)
            WITH sess,
                 sum(CASE WHEN t.role = 'user' THEN 1 ELSE 0 END) AS user_turns,
                 sum(CASE WHEN t.role = 'assistant' THEN 1 ELSE 0 END) AS assistant_turns,
                 sum(CASE WHEN t.role = 'user' THEN size(t.text) ELSE 0 END) AS user_chars,
                 sum(CASE WHEN t.isWrapUp THEN 1 ELSE 0 END) AS wrap_ups
            OPTIONAL MATCH (m:MeaningProposal)-[:PROPOSED_IN]->(sess)
            WITH sess, user_turns, assistant_turns, user_chars, wrap_ups,
                 sum(CASE WHEN m.status = 'accepted' AND coalesce(m.kind, 'new') = 'new' THEN 1 ELSE 0 END) AS meanings_new,
                 sum(CASE WHEN m.status = 'accepted' AND m.kind = 'extend' THEN 1 ELSE 0 END) AS meanings_extended,
                 sum(CASE WHEN m.status = 'rejected' THEN 1 ELSE 0 END) AS proposals_rejected,
                 sum(CASE WHEN m.status = 'ungrounded' THEN 1 ELSE 0 END) AS proposals_ungrounded
            OPTIONAL MATCH (r:Recommendation)-[:DURING_DIALOGUE]->(sess)
            WITH sess, user_turns, assistant_turns, user_chars, wrap_ups, meanings_new, meanings_extended, proposals_rejected,
                 proposals_ungrounded,
                 sum(CASE WHEN r.trigger = 'request' THEN 1 ELSE 0 END) AS books_requested,
                 sum(CASE WHEN r.trigger = 'concept' THEN 1 ELSE 0 END) AS books_auto_recommended,
                 sum(CASE WHEN r.status = 'removed' THEN 1 ELSE 0 END) AS recommendations_removed_later
            OPTIONAL MATCH (e:PlacementEvent)-[:DURING_DIALOGUE]->(sess)
            RETURN sess.sessionId AS session_id, sess.participantId AS participant_id,
                   toString(sess.startedAt) AS started_at, toString(sess.endedAt) AS ended_at,
                   CASE WHEN sess.endedAt IS NULL THEN NULL
                        ELSE duration.inSeconds(sess.startedAt, sess.endedAt).seconds END AS duration_sec,
                   sess.status AS status, coalesce(sess.closedBy, CASE WHEN sess.status = 'ended' THEN 'end_button' END) AS closed_by,
                   coalesce(sess.startTrigger, 'unknown') AS start_trigger, sess.startSelectedIsbn AS start_selected_isbn,
                   coalesce(sess.bookRequestCount, 0) AS book_request_count,
                   sess.startPrompt AS start_prompt,
                   coalesce(sess.llmMode,
                            CASE WHEN EXISTS { (sess)-[:HAS_TURN]->(m:DialogueTurn {role: 'assistant'})
                                               WHERE m.text STARTS WITH '（モック）' }
                                 THEN 'mock' ELSE 'unknown' END) AS llm_mode,
                   user_turns, assistant_turns, user_chars, wrap_ups,
                   meanings_new, meanings_extended, proposals_rejected, proposals_ungrounded,
                   books_requested, books_auto_recommended, recommendations_removed_later,
                   count(DISTINCT e) AS moves_during_dialogue
            """,
            pid=participant_id, sid=session_id,
        ).single()
        return dict(row) if row else {}


def get_snapshots(participant_id: str, session_id: str) -> dict:
    with get_session() as s:
        rows = s.run(
            """
            MATCH (x:EvaluationSnapshot {participantId: $pid, sessionId: $sid})
            RETURN x.phase AS phase, x.state AS state, x.closedBy AS closed_by, toString(x.takenAt) AS taken_at
            """,
            pid=participant_id, sid=session_id,
        )
        return {r["phase"]: {"state": json.loads(r["state"]), "closed_by": r["closed_by"], "taken_at": r["taken_at"]}
                for r in rows}


def session_evaluation(participant_id: str, session_id: str) -> dict:
    """1回の対話の評価: 対話の中の数・前後それぞれの指標・前後の差。記録した状態から計算し直す。"""
    snaps = get_snapshots(participant_id, session_id)
    start, end = snaps.get("start"), snaps.get("end")
    stats = session_stats(participant_id, session_id)
    shelf_trial = participant_id in trial_scopes()
    mode = stats.get("llm_mode")
    reasons = (["試し用の本棚"] if shelf_trial else []) + ([f"LLM が {mode}"] if mode in ("mock", "off") else [])
    return {
        **stats,
        "shelf_is_trial": shelf_trial,
        "is_trial": bool(reasons),
        "trial_reason": "・".join(reasons) or None,
        "has_start_snapshot": bool(start),
        "has_end_snapshot": bool(end),
        "start": snapshot_metrics(start["state"]) if start else None,
        "end": snapshot_metrics(end["state"]) if end else None,
        "change": diff_metrics(start["state"], end["state"]) if start and end else None,
    }


def list_sessions(participant_id: str | None = None) -> list[tuple[str, str]]:
    """(participant_id, session_id) を古い順に。participant_id を省くと全員分。"""
    with get_session() as s:
        return [(r["pid"], r["sid"]) for r in s.run(
            """
            MATCH (sess:DialogueSession)
            WHERE $pid IS NULL OR sess.participantId = $pid
            RETURN sess.participantId AS pid, sess.sessionId AS sid
            ORDER BY sess.startedAt
            """,
            pid=participant_id,
        )]
