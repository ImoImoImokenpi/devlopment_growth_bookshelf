"""問いかけの対象（まとまり）を決める（docs/育つ本棚_実装定義_改訂.md 第5部 5.2）。

1. 今の本棚を、同じ段で隣り合う本のまとまり（3〜5冊）に分ける。段ごとに左から cluster_size 冊ずつ区切り、
   端数が2冊以下なら前のまとまりに足す（段に2冊以下しかなければ、その冊数のまとまりにする）
2. まとまりの「書誌情報で説明できる度合い」= まとまりの中の隣り合う組の得点の平均
   （同じ著者×3＋同じ件名×2＋同じシリーズ×3。config/question_weights.json。repository.pair_explainability）
3. 説明できる度合いが explainable_threshold 以上のまとまりは、問いかけの対象から外す（status = skipped）
4. 残りを、説明できる度合いの低い順に並べる（order）
5. 推薦で入って未読の本（眠っている本）は入れない（repository.shelf_books が除く）。自分で置いた未読の本は入れる
"""
from __future__ import annotations

import uuid

from .config import DialogueSettings, load_dialogue_settings


def split_row(isbns: list[str], size: int) -> list[list[str]]:
    """1つの段の本（左から）を、size 冊ずつのまとまりに分ける。端数が2冊以下なら前のまとまりに足す。"""
    if not isbns:
        return []
    chunks = [isbns[i:i + size] for i in range(0, len(isbns), size)]
    if len(chunks) > 1 and len(chunks[-1]) <= 2:
        tail = chunks.pop()
        chunks[-1] = chunks[-1] + tail
    return chunks


def find_target_clusters(repo, user_id: str, settings: DialogueSettings | None = None) -> list[dict]:
    """まとまりの一覧: [{id, isbns, explainability, order, status, kind}]。order は問う順（skipped は None）。"""
    s = settings or load_dialogue_settings()
    books = [b for b in repo.shelf_books(user_id) if b["tier"] is not None]
    by_tier: dict[int, list[dict]] = {}
    for b in books:
        by_tier.setdefault(b["tier"], []).append(b)
    groups: list[list[str]] = []
    for tier in sorted(by_tier):
        row = [b["isbn"] for b in sorted(by_tier[tier], key=lambda b: (b["position"], b["isbn"]))]
        groups += split_row(list(dict.fromkeys(row)), s.cluster_size)
    pairs = [(g[i], g[i + 1]) for g in groups for i in range(len(g) - 1)]
    scores = iter(repo.pair_explainability(pairs))
    out = []
    for g in groups:
        pair_scores = [next(scores) for _ in range(len(g) - 1)]
        expl = sum(pair_scores) / len(pair_scores) if pair_scores else 0.0
        out.append({"id": str(uuid.uuid4()), "isbns": g, "explainability": round(expl, 4),
                    "status": "skipped" if expl >= s.explainable_threshold else "pending", "kind": "even"})
    asked = sorted((c for c in out if c["status"] == "pending"), key=lambda c: c["explainability"])
    for i, c in enumerate(asked):
        c["order"] = i
    for c in out:
        c.setdefault("order", None)
    return sorted(out, key=lambda c: (c["order"] is None, c["order"] if c["order"] is not None else 0))
