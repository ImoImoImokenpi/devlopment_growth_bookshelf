"""おすすめの本を探している途中の進み具合（画面の「本を探し中」の表示に使う）。

本を1冊探して置くまでは1回の呼び出しで、LLM を2回と外部の書誌検索を挟むので十数秒かかる。
画面が呼び出しに progress_id を付けて送り、そのあいだ GET /recommend/progress/{id} で読みに来る。
段階ごとに pct（その段階に入ったときの割合）と next（次の段階の割合）を持たせ、
画面は pct から next の手前まで少しずつ進めて見せる。100% は呼び出しが返ったとき画面が付ける。

サーバーのメモリに置くだけ（再起動で消える。消えても画面は呼び出しの結果で終わるので困らない）。
"""
from __future__ import annotations

import threading
import time

# (pct, 画面に出す言葉)。順に進む
STAGES = {
    "basis":   (5,  "根拠の本を読み返しています"),
    "words":   (18, "探す言葉を考えています"),
    "search":  (40, "本を探しています"),
    "choose":  (62, "候補から1冊を選んでいます"),
    "details": (84, "本の情報を取り寄せています"),
    "place":   (94, "本棚に置いています"),
}
_ORDER = list(STAGES)
_KEEP_SEC = 600

_lock = threading.Lock()
_items: dict[str, dict] = {}


def report(progress_id: str | None, stage: str, **extra) -> None:
    if not progress_id:
        return
    pct, label = STAGES[stage]
    i = _ORDER.index(stage)
    nxt = STAGES[_ORDER[i + 1]][0] if i + 1 < len(_ORDER) else 99
    now = time.time()
    with _lock:
        for k in [k for k, v in _items.items() if now - v["at"] > _KEEP_SEC]:
            del _items[k]
        cur = _items.get(progress_id, {})
        _items[progress_id] = {**cur, **extra, "stage": stage, "pct": pct, "next": nxt, "label": label, "at": now}


def report_pct(progress_id: str | None, pct: float, nxt: float, label: str, **extra) -> None:
    """段階の名前を決めずに、割合と言葉をそのまま残す（確定スキーマの推薦 graph/kg/recommender.py が使う）。"""
    if not progress_id:
        return
    now = time.time()
    with _lock:
        for k in [k for k, v in _items.items() if now - v["at"] > _KEEP_SEC]:
            del _items[k]
        cur = _items.get(progress_id, {})
        _items[progress_id] = {**cur, **extra, "stage": "kg", "pct": round(pct, 1), "next": round(nxt, 1),
                               "label": label, "at": now}


def get(progress_id: str) -> dict | None:
    with _lock:
        item = _items.get(progress_id)
        return {k: v for k, v in item.items() if k != "at"} if item else None
