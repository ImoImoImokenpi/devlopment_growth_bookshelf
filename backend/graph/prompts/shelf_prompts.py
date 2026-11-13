"""本棚からの問いかけ（試しの機能。画面の本棚の上に小さく出す）。

対話を始める前から、本棚の様子に合わせた短い問いを出し、押すとその問いから対話が始まる。
LLM は使わない（決まりで作るので、mock でも live でも同じに動き、クレジットも使わない）。

問いの種類（本棚の状態から、当てはまるものだけ作る）:
  pair     同じ段で隣り合い、同じ意味づけを持たない2冊 → なぜ隣？
  new      最近加わって、まだ意味づけのない本 → どんな気持ちでそこに置いた？
  unread   まだ読んでいない本 → なぜ手に取った？（読んでいない本には感想を聞かない）
  small    本が1〜2冊しかない意味づけ → ほかに入りそうな本は？
  lonely   意味づけのない本 → この本棚でどんな役わり？

やめるとき: 画面は frontend/src/config/features.js の shelfPrompts を false にする。
サーバーはこのファイルと routers/prompts.py を外し、main.py の登録を消せばよい
（対話の開始で問いを受け取る処理は、問いが来なければ何もしない）。
"""
from __future__ import annotations

import random
from datetime import date

from graph.evaluation.metrics import RECOMMENDATION_ORIGIN
from graph.evaluation.snapshot import collect_state

MAX_PROMPTS = 6


def _short(title: str | None) -> str:
    t = (title or "この本").split(" : ")[0].split(" = ")[0].split("　")[0]
    return t if len(t) <= 18 else t[:17] + "…"


def shelf_prompts(participant_id: str) -> list[dict]:
    state = collect_state(participant_id)
    books = state["books"]
    if not books:
        return []
    on_shelf = {b["isbn"] for b in books}
    meanings: dict[str, set[str]] = {}
    for c in state["concepts"]:
        for l in c["links"]:
            if l["isbn"] in on_shelf and l.get("origin") != RECOMMENDATION_ORIGIN:
                meanings.setdefault(l["isbn"], set()).add(c["concept_id"])
    at = {(b["row"], b["col"]): b for b in books}
    # 日ごとに選び方を変える（開くたびに変わりすぎないように）
    rng = random.Random(f"{participant_id}:{date.today().isoformat()}")

    out: list[dict] = []

    pairs = [(b, at[(b["row"], b["col"] + 1)]) for b in books if (b["row"], b["col"] + 1) in at]
    pairs = [(a, b) for a, b in pairs if not (meanings.get(a["isbn"], set()) & meanings.get(b["isbn"], set()))]
    for a, b in rng.sample(pairs, min(4, len(pairs))):
        out.append({"kind": "pair", "isbns": [a["isbn"], b["isbn"]],
                    "text": f"『{_short(a['title'])}』と『{_short(b['title'])}』が隣にあるのは、なぜですか？"})

    fresh = sorted((b for b in books if not meanings.get(b["isbn"]) and b.get("added_at")),
                   key=lambda b: b["added_at"], reverse=True)
    if fresh:
        b = fresh[0]
        out.append({"kind": "new", "isbns": [b["isbn"]],
                    "text": f"最近入れた『{_short(b['title'])}』は、どんな気持ちでそこに置きましたか？"})

    unread = [b for b in books if b.get("unread")]
    if unread:
        b = rng.choice(unread)
        out.append({"kind": "unread", "isbns": [b["isbn"]],
                    "text": f"まだ読んでいない『{_short(b['title'])}』は、なぜ手に取ったのですか？"})

    small = [c for c in state["concepts"]
             if 1 <= len({l["isbn"] for l in c["links"] if l["isbn"] in on_shelf}) <= 2]
    if small:
        c = rng.choice(small)
        isbns = sorted({l["isbn"] for l in c["links"] if l["isbn"] in on_shelf})
        out.append({"kind": "small", "isbns": isbns,
                    "text": f"「{c['text']}」に入りそうな本は、ほかにありますか？"})

    lonely = [b for b in books if not meanings.get(b["isbn"]) and not b.get("unread")]
    if lonely:
        b = rng.choice(lonely)
        out.append({"kind": "lonely", "isbns": [b["isbn"]],
                    "text": f"『{_short(b['title'])}』は、この本棚でどんな役わりの本ですか？"})

    # 同じ本ばかりにならないよう、1冊は1つの問いにだけ使い、種類を混ぜて並べる
    rng.shuffle(out)
    used, result = set(), []
    for p in out:
        if used & set(p["isbns"]):
            continue
        used |= set(p["isbns"])
        result.append(p)
    return result[:MAX_PROMPTS]
