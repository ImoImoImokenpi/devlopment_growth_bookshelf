"""知識グラフ（確定スキーマ）の制約とインデックスを作る（graph/kg/migrate.py）。

何度流してもよい（IF NOT EXISTS）。データベース名は必ず指定する。
本番のデータベース "neo4j" に流すときは --production を付ける。

使い方（backend/ で）:
    venv/Scripts/python scripts/kg_migrate.py --database bookshelftest --create
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from graph.kg.db import check_database, make_driver  # noqa: E402
from graph.kg.migrate import ensure_database, run_migration  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", required=True)
    ap.add_argument("--create", action="store_true", help="データベースがなければ作る（Enterprise 版）")
    ap.add_argument("--production", action="store_true", help='本番の "neo4j" データベースに流すとき')
    args = ap.parse_args()

    db = check_database(args.database, args.production)
    with make_driver() as driver:
        if args.create:
            ensure_database(driver, db)
        stmts = run_migration(driver, db)
        records, _, _ = driver.execute_query(
            "SHOW CONSTRAINTS YIELD name WHERE name STARTS WITH 'kg_' RETURN count(*) AS c", database_=db)
        constraints = records[0]["c"]
        records, _, _ = driver.execute_query(
            "SHOW INDEXES YIELD name, type, state WHERE name STARTS WITH 'kg_' AND type <> 'LOOKUP' "
            "RETURN count(*) AS c, collect(DISTINCT state) AS states", database_=db)
    print(f"{db}: {len(stmts)} 文を実行 / kg_ の制約 {constraints} 件 / "
          f"kg_ のインデックス {records[0]['c']} 件（状態 {records[0]['states']}）")


if __name__ == "__main__":
    main()
