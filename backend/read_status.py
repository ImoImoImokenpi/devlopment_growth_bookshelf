"""読了状態（docs/system_definition.md 第4部 改訂版 4.0）。

本棚の1冊（SQLite の shelflayout の行）ごとに持つ:
  read_status    "read"（読んだ）/ "unread"（読んでない）
  read_status_at 最後に変えた日時
  acquired_via   "manual"（自分で置いた）/ "recommendation"（推薦から入れた）

正は本棚（SQLite）。変えたときは次にも写す:
  - 確定スキーマの知識グラフ: (:User)-[:OWNS {read_status, read_status_at, acquired_via}]->(:Book)
    （同じ本が何冊あっても OWNS は1本なので、1冊でも read なら read、1冊でも manual なら manual）
  - 今のアプリのグラフ: OWNS.readStatus（graph/main_kg/reading.py。対話の材料の「まだ読んでいない」に使う）
変えるたびに read_status_log に残す。unread → read に変わったら、次の対話の問いの候補 read_completed を作る。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from models import ReadStatusLog, ShelfLayout
from shelf_period import PRESENT

logger = logging.getLogger(__name__)

READ, UNREAD = "read", "unread"
READ_STATUSES = (READ, UNREAD)
MANUAL, RECOMMENDATION = "manual", "recommendation"


def now() -> datetime:
    return datetime.now(timezone.utc)


def aggregate(rows: list[ShelfLayout]) -> dict | None:
    """同じ本の行（推薦の仮置きを除く）→ 知識グラフの OWNS に写す値。行がなければ None。"""
    rows = [r for r in rows if not r.provisional]
    if not rows:
        return None
    status = READ if any((r.read_status or READ) == READ for r in rows) else UNREAD
    via = MANUAL if any((r.acquired_via or MANUAL) == MANUAL for r in rows) else RECOMMENDATION
    ats = [r.read_status_at for r in rows if r.read_status_at]
    at = max(ats) if ats else None
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return {"read_status": status, "acquired_via": via, "read_status_at": at}


def present_rows(db: Session, participant_id: str, isbn: str | None = None) -> list[ShelfLayout]:
    q = db.query(ShelfLayout).filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
                                     ShelfLayout.provisional.isnot(True))
    if isbn:
        q = q.filter(ShelfLayout.isbn == isbn)
    return q.all()


def ownership_states(db: Session, participant_id: str) -> list[dict]:
    """知識グラフの OWNS に写す値（本ごと）。"""
    by_isbn: dict[str, list[ShelfLayout]] = {}
    for r in present_rows(db, participant_id):
        by_isbn.setdefault(r.isbn, []).append(r)
    out = []
    for isbn, rows in by_isbn.items():
        agg = aggregate(rows)
        if agg:
            out.append({"isbn": isbn, **agg})
    return out


def is_dormant(state: dict | None) -> bool:
    """推薦で入ってまだ読んでいない本（眠っている本）か。読み終えるまで、対話・意味づけ・拡張の提案の
    材料にしない（docs/system_definition.md 第4部 改訂版 4.5）。同じ本を自分でも置いていれば眠っていない。"""
    return bool(state) and state["read_status"] == UNREAD and state["acquired_via"] == RECOMMENDATION


def dormant_isbns(db: Session, participant_id: str) -> set[str]:
    """眠っている本の ISBN。"""
    return {s["isbn"] for s in ownership_states(db, participant_id) if is_dormant(s)}


def _mirror(db: Session, participant_id: str, isbn: str, before: dict | None) -> dict | None:
    """1冊の状態を、両方の知識グラフに写す。unread → read なら問いの候補を作る。"""
    after = aggregate(present_rows(db, participant_id, isbn))
    if after is None:
        return None
    try:
        from graph.main_kg.reading import set_read_status
        set_read_status(participant_id, isbn, after["read_status"])
    except Exception as e:  # noqa: BLE001 - 今のアプリのグラフに写せなくても、本棚は正しい
        logger.warning("今のグラフに読了状態を写せませんでした %s %s: %s", participant_id, isbn, e)
    try:
        from graph.kg.sync import get_repository, kg_sync_enabled
        if kg_sync_enabled():
            repo = get_repository()
            repo.set_ownership_states(participant_id, [{"isbn": isbn, **after}])
            if before and before["read_status"] == UNREAD and after["read_status"] == READ:
                repo.create_question_cue(participant_id, "read_completed", [isbn], at=after["read_status_at"])
    except Exception as e:  # noqa: BLE001
        logger.warning("確定スキーマに読了状態を写せませんでした %s %s: %s", participant_id, isbn, e)
    return after


def set_status(db: Session, participant_id: str, rows: list[ShelfLayout], status: str, *,
               acquired_via: str | None = None, at: datetime | None = None) -> list[ShelfLayout]:
    """本棚の行の読了状態を変え、ログを残し、知識グラフに写す。変わった行を返す。"""
    if status not in READ_STATUSES:
        raise ValueError(f"read_status は read か unread です: {status}")
    at = at or now()
    isbns = sorted({r.isbn for r in rows})
    before = {i: aggregate(present_rows(db, participant_id, i)) for i in isbns}
    changed = []
    for r in rows:
        old = r.read_status or READ
        if acquired_via:
            r.acquired_via = acquired_via
        if old == status:
            continue
        r.read_status, r.read_status_at = status, at
        db.add(ReadStatusLog(participant_id=participant_id, layout_id=r.id, isbn=r.isbn,
                             before=old, after=status, at=at))
        changed.append(r)
    db.commit()
    for i in isbns:
        _mirror(db, participant_id, i, before[i])
    return changed
