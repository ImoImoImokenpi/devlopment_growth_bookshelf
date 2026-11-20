"""表紙の平均色（Lab）を計算して SQLite の registered_books.cover_lab に入れる（第5部 5.2 の「デザインとしての並び」）。

書影の URL（registered_books.cover）から画像を取り、graph/kg/cover_color.py で平均色を出す。表紙がなければ空のまま。

  python scripts/compute_cover_lab.py            まだ色のない本を数えるだけ
  python scripts/compute_cover_lab.py --apply    計算して書く（--redo で、色のある本も計算し直す）
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--redo", action="store_true")
    args = ap.parse_args()
    import requests

    from database import SessionLocal, engine
    from graph.kg.cover_color import average_lab, format_lab
    from migrations import run_migrations
    from models import RegisteredBook
    from routers.search import _ndl_service
    headers = _ndl_service.COVER_HEADERS   # 書影の取り方はアプリと同じ（NDL のサムネイルは Referer がないと 403）

    run_migrations(engine)
    db = SessionLocal()
    try:
        q = db.query(RegisteredBook).filter(RegisteredBook.cover.isnot(None), RegisteredBook.cover != "")
        if not args.redo:
            q = q.filter((RegisteredBook.cover_lab.is_(None)) | (RegisteredBook.cover_lab == ""))
        books = q.all()
        print(f"色を計算する本: {len(books)}冊")
        if not args.apply:
            print("（数えるだけ。書くときは --apply）")
            return
        done = 0
        for b in books:
            try:
                r = requests.get(b.cover, timeout=8, headers=headers)
                data = r.content if r.ok and "image" in r.headers.get("content-type", "") else None
            except Exception as e:  # noqa: BLE001
                print(f"{b.isbn}: 取れませんでした（{e}）")
                data = None
            lab = average_lab(data) if data else None
            if lab is not None:
                b.cover_lab = format_lab(lab)
                done += 1
            time.sleep(0.5)
        db.commit()
        print(f"書いた: {done}冊")
    finally:
        db.close()


if __name__ == "__main__":
    main()
