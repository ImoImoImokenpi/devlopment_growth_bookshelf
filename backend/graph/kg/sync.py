"""アプリ（SQLite の本棚）を確定スキーマの知識グラフに写す（書誌と配置だけ）。

意味づけ・推薦は、まだ今のアプリの知識グラフ（"neo4j" データベース）で動いていて、ここでは扱わない。
確定スキーマは別のデータベース（既定 "bookshelf"。環境変数 KG_DATABASE）に入れるので、
今のアプリのデータとはぶつからない。KG_SYNC=0 で止められる。

sync_participant は「SQLite の今の本棚（period=present）」を正として、まるごと合わせ直す:
  1. User（id = 本棚のスコープID、condition = bookshelves.condition）と Shelf（id = 同じ、name = 本棚の名前）
  2. 本棚にある本の書誌（まだ入っていない本だけ）: NDL 自身の書誌 → なければアプリの書誌（registered_books）
  3. 所持（OWNS）: 本棚にある本 = 所持。なくなった本は removed_at を付ける
  4. 並び（PLACED_IN・ADJACENT_TO）: update_shelf_state で差分だけ（段 = shelf_index、位置 = order_index）
どの経路で本棚が変わっても（並べ替え・外す・手元から加える・おすすめで置く）、次の同期で正しくなる。
"""
from __future__ import annotations

import logging
import os
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from .db import make_driver
from .migrate import ensure_database, run_migration
from .models import BookIn, ShelfStateIn
from .ndl import fetch_book, from_registered_book
from .repository import KnowledgeGraphRepository, utc_now

logger = logging.getLogger(__name__)

PRESENT = "present"
DEFAULT_SHELF_NAME = "本棚"
DEFAULT_CONDITION = "proposed"


def kg_database() -> str:
    return os.environ.get("KG_DATABASE", "bookshelf")


def kg_sync_enabled() -> bool:
    return os.environ.get("KG_SYNC", "1").strip().lower() not in ("0", "false", "off")


_driver = None
_driver_lock = threading.Lock()
_participant_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def get_repository() -> KnowledgeGraphRepository:
    global _driver
    with _driver_lock:
        if _driver is None:
            _driver = make_driver()
    return KnowledgeGraphRepository(_driver, kg_database())


def ensure_kg_schema() -> None:
    """起動時: データベース（なければ作る）と制約・インデックス。"""
    repo = get_repository()
    ensure_database(_driver, kg_database())
    run_migration(_driver, kg_database())
    logger.info("確定スキーマの知識グラフ: データベース %s を使います", repo._db)


# ============================================================ 書誌
@dataclass
class IngestReport:
    ndl: list[str] = field(default_factory=list)          # NDL 自身の書誌から入れた
    no_ndl_record: list[str] = field(default_factory=list)  # NDL に書誌がなく、アプリの書誌から入れた
    fetch_failed: list[str] = field(default_factory=list)   # NDL を引けず（429 など）、アプリの書誌から入れた
    skipped: list[str] = field(default_factory=list)        # すでに入っていた
    missing_source: list[str] = field(default_factory=list)  # アプリにも書誌がなく、入れられなかった
    linked_by_name: dict[str, str] = field(default_factory=dict)  # 名前で典拠つきの人に寄せた著者


def ingest_books(repo: KnowledgeGraphRepository, db, isbns: list[str], *, refresh: bool = False,
                 fetcher: Callable[[str], BookIn | None] = fetch_book) -> IngestReport:
    """書誌を入れる。NDL の書誌がある本を先に入れ、そのあとでアプリの書誌から作る本の著者を
    名前で典拠つきの人に寄せる（同じ人が典拠つきと仮キーの2人に分かれないように）。"""
    from models import RegisteredBook

    report = IngestReport()
    isbns = list(dict.fromkeys(isbns))
    existing = set() if refresh else set(repo.existing_isbns(isbns))
    report.skipped = [i for i in isbns if i in existing]
    todo = [i for i in isbns if i not in existing]
    registered = {r.isbn: r for r in db.query(RegisteredBook).filter(RegisteredBook.isbn.in_(todo))} if todo else {}

    fallback: list[BookIn] = []
    for isbn in todo:
        try:
            book = fetcher(isbn)
        except Exception as e:  # noqa: BLE001 - NDL が使えなくても本棚の同期は止めない
            logger.warning("NDL の書誌を取れませんでした isbn=%s: %s", isbn, e)
            book, failed = None, True
        else:
            failed = False
        if book is not None:
            repo.upsert_book(book)
            report.ndl.append(isbn)
            continue
        rb = registered.get(isbn)
        if rb is None:
            report.missing_source.append(isbn)
            continue
        fallback.append(from_registered_book(rb))
        (report.fetch_failed if failed else report.no_ndl_record).append(isbn)

    if fallback:
        names = [p.person.name for b in fallback for p in [*b.authors, *b.contributors]]
        keys = repo.find_person_keys_by_name(names) if names else {}
        for b in fallback:
            for p in [*b.authors, *b.contributors]:
                if p.person.ndl_auth_id is None and p.person.name in keys:
                    p.person.ndl_auth_id = keys[p.person.name]
                    report.linked_by_name[p.person.name] = keys[p.person.name]
            repo.upsert_book(b)
    return report


# ============================================================ 本棚
@dataclass
class SyncReport:
    participant_id: str
    books_on_shelf: int
    ingest: IngestReport
    owned_added: list[str]
    owned_ended: list[str]
    shelf: dict


def shelf_tiers(rows) -> list[list[str | None]]:
    """ShelfLayout の行（段 shelf_index・位置 order_index）を、段ごとの並び（空きマスは None）にする。"""
    tiers: dict[int, dict[int, str]] = defaultdict(dict)
    for r in rows:
        tiers[r.shelf_index][r.order_index] = r.isbn
    if not tiers:
        return []
    out = []
    for t in range(max(tiers) + 1):
        row = tiers.get(t, {})
        out.append([row.get(p) for p in range(max(row) + 1)] if row else [])
    return out


def sync_participant(participant_id: str, db, *, at: datetime | None = None,
                     repo: KnowledgeGraphRepository | None = None,
                     fetcher: Callable[[str], BookIn | None] = fetch_book,
                     owned_since: dict[str, datetime] | None = None) -> SyncReport:
    """owned_since: 新しく所持にする本の since（最初の取り込みで、今のアプリの OWNS.addedAt を使うため）。
    なければ at。"""
    from models import Bookshelf, ShelfLayout

    repo = repo or get_repository()
    at = at or utc_now()
    with _participant_locks[participant_id]:
        rows = (db.query(ShelfLayout)
                .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
                        ShelfLayout.provisional.isnot(True)).all())   # 推薦の仮置きは持ち主の本ではない
        shelf = db.query(Bookshelf).filter(Bookshelf.scope_id == participant_id).first()
        repo.upsert_user(participant_id, (shelf.condition if shelf and shelf.condition else DEFAULT_CONDITION))
        repo.upsert_shelf(participant_id, participant_id, shelf.name if shelf else DEFAULT_SHELF_NAME)

        shelf_isbns = list(dict.fromkeys(r.isbn for r in rows))
        ingest = ingest_books(repo, db, shelf_isbns, fetcher=fetcher)
        placeable = set(shelf_isbns) - set(ingest.missing_source)

        owned = set(repo.owned_isbns(participant_id))
        added = sorted(placeable - owned)
        ended = sorted(owned - placeable)
        for isbn in added:
            repo.add_ownership(participant_id, isbn, since=min((owned_since or {}).get(isbn, at), at))
        for isbn in ended:
            repo.end_ownership(participant_id, isbn, at=at)

        # 読了状態（read_status.py）を OWNS に写す
        from read_status import ownership_states
        repo.set_ownership_states(participant_id, [s for s in ownership_states(db, participant_id)
                                                   if s["isbn"] in placeable])

        result = repo.update_shelf_state(ShelfStateIn(
            user_id=participant_id, shelf_id=participant_id, at=at,
            tiers=shelf_tiers([r for r in rows if r.isbn in placeable])))
    return SyncReport(participant_id=participant_id, books_on_shelf=len(rows), ingest=ingest,
                      owned_added=added, owned_ended=ended, shelf=result.model_dump())


def get_book_detail(isbn: str):
    """本の詳細パネル用の書誌を、確定スキーマの知識グラフから読む。まだ入っていなければ None。"""
    if not kg_sync_enabled():
        return None
    return get_repository().get_book_detail(isbn)


def sync_in_background(participant_id: str) -> None:
    """アプリから呼ぶ（BackgroundTasks）。失敗してもアプリの動きには関係させず、記録だけ残す。"""
    if not kg_sync_enabled():
        return
    from database import SessionLocal

    db = SessionLocal()
    try:
        report = sync_participant(participant_id, db)
        logger.info("確定スキーマへ同期しました %s: 所持 +%d -%d / 並び %s / 書誌 NDL %d・アプリ %d",
                    participant_id, len(report.owned_added), len(report.owned_ended), report.shelf,
                    len(report.ingest.ndl), len(report.ingest.no_ndl_record) + len(report.ingest.fetch_failed))
    except Exception as e:  # noqa: BLE001
        logger.warning("確定スキーマへの同期に失敗しました %s: %s", participant_id, e)
    finally:
        db.close()
