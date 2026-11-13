"""本棚の育ちの振り返り（画面の「育ちを見る」）。

対話の前後に残した記録（EvaluationSnapshot の state）を古い順に並べ、最後に「いま」を足す。
1コマごとに、本の位置・意味づけと、1つ前のコマから何が変わったか（加わった本・動いた本・
外した本・できた意味づけ・広がった意味づけ）を返す。新しい記録は足さず、評価用の記録をそのまま使う。

記録を残す前の対話（記録がない対話）はコマにならない。同じ中身が続くコマ（対話の終わりと
次の対話の始まりなど）は1つにまとめる。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from graph.evaluation.metrics import RECOMMENDATION_ORIGIN, snapshot_metrics
from graph.evaluation.snapshot import collect_state
from graph.main_kg.neo4j_driver import get_session


def _frame_view(state: dict) -> dict:
    on_shelf = {b["isbn"] for b in state["books"]}
    concepts = []
    for c in state["concepts"]:
        isbns = [l["isbn"] for l in c["links"] if l["isbn"] in on_shelf and l.get("origin") != RECOMMENDATION_ORIGIN]
        if isbns:
            concepts.append({"concept_id": c["concept_id"], "text": c["text"], "isbns": isbns})
    books = [{
        "isbn": b["isbn"], "title": b.get("title"), "row": b["row"], "col": b["col"],
        "recommended": b.get("added_by") == RECOMMENDATION_ORIGIN, "unread": bool(b.get("unread")),
    } for b in state["books"]]
    m = snapshot_metrics(state)
    return {
        "grid_cols": state.get("grid_cols") or 8,
        "books": books,
        "concepts": concepts,
        "stats": {"books": m["books"], "concepts": len(concepts), "links": m["owner_links"]},
    }


def _signature(view: dict) -> tuple:
    return (
        view["grid_cols"],
        tuple(sorted((b["isbn"], b["row"], b["col"]) for b in view["books"])),
        tuple(sorted((c["concept_id"], tuple(sorted(c["isbns"]))) for c in view["concepts"])),
    )


def _changes(prev: dict | None, cur: dict) -> dict:
    if prev is None:
        return {"added": [], "moved": [], "removed": [], "new_concepts": [], "extended_concepts": [], "cols_changed": None}
    pb = {b["isbn"]: b for b in prev["books"]}
    cb = {b["isbn"]: b for b in cur["books"]}
    pc = {c["concept_id"]: set(c["isbns"]) for c in prev["concepts"]}
    return {
        "added": [i for i in cb if i not in pb],
        "moved": [i for i in cb if i in pb and (pb[i]["row"], pb[i]["col"]) != (cb[i]["row"], cb[i]["col"])],
        "removed": [{"isbn": i, "title": pb[i]["title"]} for i in pb if i not in cb],
        "new_concepts": [c["concept_id"] for c in cur["concepts"] if c["concept_id"] not in pc],
        "extended_concepts": [c["concept_id"] for c in cur["concepts"]
                              if c["concept_id"] in pc and set(c["isbns"]) - pc[c["concept_id"]]],
        "cols_changed": [prev["grid_cols"], cur["grid_cols"]] if prev["grid_cols"] != cur["grid_cols"] else None,
    }


def growth_timeline(participant_id: str) -> dict:
    with get_session() as s:
        order = {r["sid"]: i + 1 for i, r in enumerate(s.run(
            """
            MATCH (sess:DialogueSession {participantId: $pid})
            RETURN sess.sessionId AS sid ORDER BY sess.startedAt
            """,
            pid=participant_id,
        ))}
        rows = [dict(r) for r in s.run(
            """
            MATCH (x:EvaluationSnapshot {participantId: $pid})-[:SNAPSHOT_OF]->(sess:DialogueSession)
            RETURN x.phase AS phase, x.state AS state, toString(x.takenAt) AS at, sess.sessionId AS sid,
                   coalesce(sess.llmMode,
                            CASE WHEN EXISTS { (sess)-[:HAS_TURN]->(m:DialogueTurn {role: 'assistant'})
                                               WHERE m.text STARTS WITH '（モック）' }
                                 THEN 'mock' ELSE 'unknown' END) AS llm_mode
            ORDER BY x.takenAt
            """,
            pid=participant_id,
        )]

    raw = []
    for r in rows:
        n = order.get(r["sid"])
        label = f"{n}回目の対話の{'前' if r['phase'] == 'start' else 'あと'}" if n else "対話"
        raw.append({"label": label, "at": r["at"], "trial": r["llm_mode"] in ("mock", "off"),
                    "view": _frame_view(json.loads(r["state"]))})
    raw.append({"label": "いま", "at": datetime.now(timezone.utc).isoformat(), "trial": False,
                "view": _frame_view(collect_state(participant_id)), "now": True})

    frames, prev, prev_sig = [], None, None
    for f in raw:
        sig = _signature(f["view"])
        if sig == prev_sig:
            if f.get("now"):  # 最後のコマは「いま」と分かるようにする
                frames[-1]["label"] += "（いまと同じ）"
            continue
        frames.append({
            "label": f["label"], "at": f["at"], "trial": f["trial"], "now": bool(f.get("now")),
            **f["view"], "changes": _changes(prev, f["view"]),
        })
        prev, prev_sig = f["view"], sig
    return {"frames": frames, "sessions_without_record": max(0, len(order) - len({r["sid"] for r in rows}))}
