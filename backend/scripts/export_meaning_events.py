"""意味づけの反映の操作のログ（MeaningEvent）を CSV に書き出す（評価用）。

記録している操作（action）:
  extract             抽出（shown = 取り出した数、detail = 種類）
  extract_ungrounded  根拠の抜き出しが持ち主の発言に見つからず外した候補
  confirm_book        本ごとの確認の結果（result = confirmed / rejected / a / b / c / d、choice = a のとき selection か edit）
  no_meaning          組について「特に理由はない」
  theme_integration   テーマの統合判定（result = subject_exact / subject_embedding / existing_theme / new、similarity）
  extension_round     拡張の提案を出した（round、shown = 提示した冊数、detail = 本と点数）
  extension_answer    拡張の提案への答え（round、shown、accepted / declined / deferred の冊数）
どれも at（UTC）と、画面から送られた elapsed_ms（出してから答えるまでの時間）を持つ。

使い方（backend/ で）:
    venv/Scripts/python scripts/export_meaning_events.py                         # データベース bookshelf
    venv/Scripts/python scripts/export_meaning_events.py --user P00-S3 --out events.csv
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from graph.kg.db import make_driver  # noqa: E402
from graph.kg.repository import KnowledgeGraphRepository  # noqa: E402
from graph.kg.sync import kg_database  # noqa: E402

COLUMNS = ["at", "user_id", "session_id", "action", "meaning_id", "kind", "isbn", "result", "choice", "similarity",
           "round", "shown", "accepted", "declined", "deferred", "elapsed_ms", "detail", "id"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", default=kg_database())
    ap.add_argument("--user")
    ap.add_argument("--out")
    args = ap.parse_args()
    out = args.out or os.path.join("evaluation_exports", f"meaning_events_{datetime.now():%Y%m%d_%H%M%S}.csv")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with make_driver() as driver:
        # 読むだけなので、本番のデータベースでも production の指定は要らない（書き込まない）
        repo = KnowledgeGraphRepository(driver, args.database, production=True)
        rows = [r["e"] for r in repo.list_events(args.user)]
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for e in rows:
            e = dict(e)
            if hasattr(e.get("at"), "isoformat"):
                e["at"] = e["at"].isoformat()
            w.writerow(e)
    print(f"{out}: {len(rows)} 件")


if __name__ == "__main__":
    main()
