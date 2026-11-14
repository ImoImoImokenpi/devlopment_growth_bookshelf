"""今のアプリのグラフの「未読」の印（OWNS.readStatus / おすすめで加わった本）を、本棚の read_status に写す（1回だけ）。

  python scripts/backfill_read_status.py          何が変わるかを見るだけ
  python scripts/backfill_read_status.py --apply  写す（read_status.py で、ログと確定スキーマへの写しも行う）

read_status_log に残すので、写した記録もあとで見られる。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import SessionLocal  # noqa: E402
from graph.main_kg.neo4j_driver import get_session  # noqa: E402
from graph.main_kg.reading import unread_cond  # noqa: E402
from models import ShelfLayout  # noqa: E402
from shelf_period import PRESENT  # noqa: E402
import read_status as rs  # noqa: E402


def old_states(participant_id: str) -> dict[str, dict]:
    with get_session() as s:
        rows = s.run(
            f"""
            MATCH (:Participant {{participantId: $pid}})-[own:OWNS]->(b:Book)
            RETURN b.isbn AS isbn, {unread_cond('own')} AS unread, own.addedBy AS added_by
            """,
            pid=participant_id,
        )
        return {r["isbn"]: {"unread": r["unread"], "via": "recommendation" if r["added_by"] == "recommendation"
                            else "manual"} for r in rows}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    db = SessionLocal()
    try:
        pids = [p for (p,) in db.query(ShelfLayout.participant_id).filter(ShelfLayout.period == PRESENT).distinct()]
        for pid in pids:
            old = old_states(pid)
            rows = rs.present_rows(db, pid)
            to_unread = [r for r in rows if old.get(r.isbn, {}).get("unread") and (r.read_status or "read") != "unread"]
            to_rec = [r for r in rows if old.get(r.isbn, {}).get("via") == "recommendation" and r.acquired_via != "recommendation"]
            print(f"{pid}: 本棚 {len(rows)}冊 / 読んでないにする {len(to_unread)}冊 / 推薦から入れた本にする {len(to_rec)}冊")
            for r in to_unread:
                print(f"   未読: {r.isbn}")
            if args.apply:
                for r in to_rec:
                    r.acquired_via = "recommendation"
                db.commit()
                if to_unread:
                    rs.set_status(db, pid, to_unread, rs.UNREAD)
        if not args.apply:
            print("（見るだけ。写すときは --apply）")
    finally:
        db.close()


if __name__ == "__main__":
    main()
