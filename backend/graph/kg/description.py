"""候補の本の内容紹介（docs/system_definition.md 第4部 改訂版 4.3）。

得点づけの前に、候補ごとに内容紹介を取る:
  1. openBD（ISBN で引く。版元が登録した内容紹介。まとめて1回で引ける）
  2. なければ Google Books API の description（1冊ずつ）
  3. どちらにもなければ description = null
取った内容紹介は知識グラフに残し（BookDescription。Book があれば Book.description にも）、
取れなかったことも残して description_retry_days のあいだは取りに行かない。
外部 API の問い合わせは間隔を空ける（openBD・Google Books とも1秒）。テストでは fetcher を偽物に差し替える。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

logger = logging.getLogger(__name__)

OPENBD_URL = "https://api.openbd.jp/v1/get"
GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"
INTERVAL_SECONDS = 1.0
OPENBD_BATCH = 100

_last = {"openbd": 0.0, "google": 0.0}
_lock = threading.Lock()


def _wait(api: str) -> None:
    with _lock:
        wait = INTERVAL_SECONDS - (time.time() - _last[api])
        if wait > 0:
            time.sleep(wait)
        _last[api] = time.time()


def _clean(text: str | None) -> str | None:
    if not text:
        return None
    t = re.sub(r"<[^>]+>", "", text)          # Google Books は HTML のタグを含むことがある
    t = re.sub(r"\s+", " ", t).strip()
    return t or None


def openbd_descriptions(isbns: list[str]) -> dict[str, str]:
    """openBD → {isbn: 内容紹介}。ONIX の TextContent のうち、内容紹介（03）→ 短い説明（02）の順に使う。"""
    import httpx
    out: dict[str, str] = {}
    for i in range(0, len(isbns), OPENBD_BATCH):
        chunk = isbns[i:i + OPENBD_BATCH]
        _wait("openbd")
        r = httpx.get(OPENBD_URL, params={"isbn": ",".join(chunk)}, timeout=30)
        r.raise_for_status()
        for isbn, item in zip(chunk, r.json()):
            if not item:
                continue
            texts = (((item.get("onix") or {}).get("CollateralDetail") or {}).get("TextContent") or [])
            by_type = {t.get("TextType"): t.get("Text") for t in texts if t.get("Text")}
            text = _clean(by_type.get("03") or by_type.get("02"))
            if text:
                out[isbn] = text
    return out


def google_books_description(isbn: str) -> str | None:
    """Google Books API の description（API キーは環境変数 GOOGLE_BOOKS_API_KEY があれば使う）。"""
    import httpx
    params = {"q": f"isbn:{isbn}", "maxResults": 1, "fields": "items(volumeInfo/description)"}
    key = os.environ.get("GOOGLE_BOOKS_API_KEY")
    if key:
        params["key"] = key
    _wait("google")
    r = httpx.get(GOOGLE_BOOKS_URL, params=params, timeout=30)
    r.raise_for_status()
    items = r.json().get("items") or []
    return _clean(((items[0].get("volumeInfo") or {}).get("description")) if items else None)


def fetch_descriptions(isbns: list[str]) -> dict[str, tuple[str | None, str | None]]:
    """内容紹介を外部 API から取る → {isbn: (text, source)}。取れなかった本は (None, None)。
    API が落ちていても例外にせず、取れなかったことにする（推薦は書誌の経路で続けられる）。"""
    out: dict[str, tuple[str | None, str | None]] = {i: (None, None) for i in isbns}
    try:
        for isbn, text in openbd_descriptions(list(isbns)).items():
            out[isbn] = (text, "openbd")
    except Exception as e:  # noqa: BLE001
        logger.warning("openBD から内容紹介を取れませんでした: %s", e)
    for isbn in [i for i, (t, _) in out.items() if not t]:
        try:
            text = google_books_description(isbn)
        except Exception as e:  # noqa: BLE001
            logger.info("Google Books から内容紹介を取れませんでした %s: %s", isbn, e)
            continue
        if text:
            out[isbn] = (text, "google_books")
    return out


class DescriptionStore:
    """知識グラフに残した内容紹介を使い、足りない分（まだ取りに行っていない・取れずに retry_days 過ぎた）だけ取りに行く。"""

    def __init__(self, repo, fetcher: Callable[[list[str]], dict] | None = None, retry_days: float = 7,
                 now: Callable[[], datetime] | None = None):
        self.repo = repo
        self.fetch = fetcher or fetch_descriptions
        self.retry_days = retry_days
        self.now = now or (lambda: datetime.now(timezone.utc))

    def get(self, isbns: list[str]) -> dict[str, str | None]:
        """→ {isbn: 内容紹介 or None}。"""
        isbns = list(dict.fromkeys(isbns))
        known = self.repo.get_descriptions(isbns)
        out: dict[str, str | None] = {}
        missing = []
        for i in isbns:
            k = known.get(i)
            if k and k.get("text"):
                out[i] = k["text"]
                continue
            at = k.get("checked_at") if k else None
            if at is not None:
                at = at.to_native() if hasattr(at, "to_native") else at
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                if self.now() - at < timedelta(days=self.retry_days):
                    out[i] = None   # 取れなかったばかり
                    continue
            missing.append(i)
        if missing:
            got = self.fetch(missing)
            items = []
            for i in missing:
                text, source = got.get(i, (None, None))
                out[i] = text
                items.append({"isbn": i, "text": text, "source": source})
            try:
                self.repo.save_descriptions(items, at=self.now())
            except Exception as e:  # noqa: BLE001 - 残せなくても推薦は続ける
                logger.warning("内容紹介を残せませんでした: %s", e)
        return out
