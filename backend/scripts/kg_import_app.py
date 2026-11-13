"""今のアプリの本棚（SQLite）を、確定スキーマの知識グラフに取り込む（書誌と配置だけ）。

アプリの同期（graph/kg/sync.py の sync_participant）と同じ処理を、本棚ごとに流す。
何度流してもよい（変わったところだけが入る）。所持の since は、今のアプリの知識グラフ
（"neo4j" データベース）の OWNS.addedAt を読んで使う（読むだけで書き換えない）。

使い方（backend/ で）:
    venv/Scripts/python scripts/kg_import_app.py --all
    venv/Scripts/python scripts/kg_import_app.py --participant P00-S3 --database bookshelf
    venv/Scripts/python scripts/kg_import_app.py --all --ndl-cache 保存したNDLの応答のフォルダ
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal  # noqa: E402
from graph.kg.db import check_database, make_driver  # noqa: E402
from graph.kg.migrate import ensure_database, run_migration  # noqa: E402
from graph.kg.ndl import book_from_record, fetch_book, fetch_sru, parse_record, pick_ndl_record, split_records  # noqa: E402
from graph.kg.repository import KnowledgeGraphRepository  # noqa: E402
from graph.kg.sync import kg_database, sync_participant  # noqa: E402
from models import ShelfLayout  # noqa: E402


def cached_fetcher(cache: Path):
    """保存した NDL の応答（<isbn>.xml）があればそれを使い、なければ NDL を引いて保存する。"""
    def fetch(isbn: str):
        p = cache / f"{isbn}.xml"
        if not p.exists():
            p.write_bytes(fetch_sru(isbn))
        rec = pick_ndl_record(split_records(p.read_bytes()))
        return book_from_record(isbn, parse_record(rec)) if rec is not None else None
    return fetch


def old_owned_since(participant_id: str) -> dict:
    """今のアプリの知識グラフの OWNS.addedAt（読むだけ）。"""
    from graph.main_kg.neo4j_driver import get_session
    with get_session() as s:
        rows = s.run("MATCH (:Participant {participantId: $pid})-[o:OWNS]->(b:Book) "
                     "WHERE o.addedAt IS NOT NULL RETURN b.isbn AS isbn, o.addedAt AS at", pid=participant_id)
        return {r["isbn"]: r["at"].to_native() for r in rows}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", default=kg_database())
    ap.add_argument("--participant", action="append", default=[], help="本棚のスコープID（何度でも）")
    ap.add_argument("--all", action="store_true", help="今の本棚に本があるすべての本棚")
    ap.add_argument("--ndl-cache", help="NDL の応答を保存・再利用するフォルダ")
    ap.add_argument("--production", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    db_name = check_database(args.database, args.production)
    db = SessionLocal()
    try:
        pids = list(args.participant)
        if args.all:
            pids += [r[0] for r in db.query(ShelfLayout.participant_id)
                     .filter(ShelfLayout.period == "present").distinct().order_by(ShelfLayout.participant_id)]
        pids = list(dict.fromkeys(pids))
        if not pids:
            ap.error("--participant か --all を指定してください")
        fetcher = fetch_book
        if args.ndl_cache:
            Path(args.ndl_cache).mkdir(parents=True, exist_ok=True)
            fetcher = cached_fetcher(Path(args.ndl_cache))

        with make_driver() as driver:
            ensure_database(driver, db_name)
            run_migration(driver, db_name)
            repo = KnowledgeGraphRepository(driver, db_name, production=args.production)
            for pid in pids:
                rep = sync_participant(pid, db, repo=repo, fetcher=fetcher, owned_since=old_owned_since(pid))
                ing = rep.ingest
                print(f"{pid}: 本棚 {rep.books_on_shelf} 冊 / 書誌 NDL {len(ing.ndl)}・NDL なし {len(ing.no_ndl_record)}"
                      f"・NDL 失敗 {len(ing.fetch_failed)}・既存 {len(ing.skipped)}・書誌なし {len(ing.missing_source)}"
                      f" / 所持 +{len(rep.owned_added)} -{len(rep.owned_ended)} / 並び {rep.shelf}")
                for label, items in (("NDL なし", ing.no_ndl_record), ("NDL 失敗", ing.fetch_failed),
                                     ("書誌なし", ing.missing_source)):
                    if items:
                        print(f"    {label}: {items}")
                if ing.linked_by_name:
                    print(f"    名前で典拠つきの人に寄せた著者: {ing.linked_by_name}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
