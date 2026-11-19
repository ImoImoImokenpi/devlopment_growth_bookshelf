"""問いかけの対象（まとまり）を決める（docs/育つ本棚_実装定義_2026-11-19.md 第5部 5.2）。

違和感のあるところから聞く（前の版の「並びのずれ」と同じ考え方）。違和感は次の4種類で、種類を順に1つずつ取る
（同じ種類の中は、棚の上・左から）:
  same_meaning … 同じ意味づけ（確認済み）がついているのに、別の段に分かれている本（cluster_size 冊まで）
  ndc_differs  … 同じ段で隣り合っているのに、分類（NDC の1桁目）が違う2冊
  same_author  … 同じ著者なのに、別の段に分かれている本（cluster_size 冊まで）
  bare_run     … 意味づけのない本が min_bare_run 冊以上続く並び（cluster_size 冊ずつに区切る）。
                 本棚に意味づけが1つもないとき（実験の対話の始まり。実験は1回の対話で、開始より前の意味づけは使わない）は
                 どの段も「続き」になって違和感の意味がなくなるので、探さない
違和感の本がすべて前の違和感のまとまりに入っていれば、そのまとまりは作らない。

違和感のまとまりのあとに、どの違和感にも入らなかった本を、段ごとに左から cluster_size 冊ずつのまとまりにする
（端数が2冊以下なら前のまとまりに足す）。これは書誌で説明できる度合い（隣り合う組の得点の平均。同じ著者×3＋同じ件名×2
＋同じシリーズ×3）の低い順に聞く。全部の本に意味づけを行きわたらせるため、説明できるまとまりも外さない。

推薦で入って未読の本（眠っている本）は入れない（repository.shelf_books が除く）。自分で置いた未読の本は入れる。
"""
from __future__ import annotations

import uuid

from .config import DialogueSettings, load_dialogue_settings

GAP_KINDS = ("same_meaning", "ndc_differs", "same_author", "bare_run")

# LLM に渡す「このまとまりを選んだわけ」（持ち主には言わない）と、最初の問いの例
GAP_NOTES = {
    "same_meaning": ("同じ意味づけ「{label}」がついているのに、別の段に分かれて置かれている",
                     "「『A』と『B』は離れた所にありますが、分けたことに何か理由はありますか？」（3冊以上なら全部の書名を挙げる）"),
    "ndc_differs": ("隣り合っているが、本の分野が大きく違う",
                    "「『A』の隣に『B』を置いているのは、何か理由がありますか？」"),
    "same_author": ("同じ著者（{label}）の本なのに、別の段に分かれて置かれている",
                    "「『A』と『B』と『C』は離れた所にありますが、分けたことに何か理由はありますか？」（冊数に合わせる）"),
    "bare_run": ("まだ意味づけのない本が続いている並び",
                 "「このあたりの『A』『B』は、どんな考えで並べましたか？」"),
    "followup": ("前に聞いたが、まだ意味づけが確かめられていない本",
                 "前と同じことは聞かず、別の角度から短く聞く（例「『A』は、この本棚の中でどんな本ですか？」）"),
}


def split_row(isbns: list[str], size: int) -> list[list[str]]:
    """1つの段の本（左から）を、size 冊ずつのまとまりに分ける。端数が2冊以下なら前のまとまりに足す。"""
    if not isbns:
        return []
    chunks = [isbns[i:i + size] for i in range(0, len(isbns), size)]
    if len(chunks) > 1 and len(chunks[-1]) <= 2:
        tail = chunks.pop()
        chunks[-1] = chunks[-1] + tail
    return chunks


def gap_note(reason: str | None, label: str | None = None) -> str | None:
    if reason not in GAP_NOTES:
        return None
    why, example = GAP_NOTES[reason]
    return f"{why.format(label=label or '')}。最初の問いの例: {example}"


def find_gaps(books: list[dict], material: dict[str, dict], settings: DialogueSettings) -> list[dict]:
    """違和感の一覧（種類を順に1つずつ）: [{reason, isbns, label}]。
    books: 段・位置のある本（shelf_books）。material: isbn → {authors: [{key, name}], ndc, meanings: [{id, label}]}"""
    pos = {b["isbn"]: (b["tier"], b["position"]) for b in books}
    order = sorted(pos, key=lambda i: (pos[i], i))
    found: dict[str, list[tuple]] = {k: [] for k in GAP_KINDS}

    def spread(isbns: list[str]):
        """別の段に分かれている本（cluster_size 冊まで）。段ごとにいちばん上・左の本を先に取り、
        余りがあれば上・左から足す。1つの段にしかなければ None。"""
        g = sorted(set(isbns), key=lambda i: (pos[i], i))
        if len({pos[i][0] for i in g}) < 2:
            return None
        firsts, seen = [], set()
        for i in g:
            if pos[i][0] not in seen:
                seen.add(pos[i][0])
                firsts.append(i)
        picked = firsts[:settings.cluster_size]
        picked += [i for i in g if i not in picked][:settings.cluster_size - len(picked)]
        return sorted(picked, key=lambda i: (pos[i], i))

    by_meaning: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    by_author: dict[str, list[str]] = {}
    names: dict[str, str] = {}
    for i in order:
        m = material.get(i) or {}
        for x in m.get("meanings") or []:
            by_meaning.setdefault(x["id"], []).append(i)
            labels[x["id"]] = x.get("label") or ""
        for a in m.get("authors") or []:
            by_author.setdefault(a["key"], []).append(i)
            names[a["key"]] = a.get("name") or ""
    for mid, isbns in by_meaning.items():
        group = spread(isbns)
        if group:
            found["same_meaning"].append((pos[group[0]], group, labels[mid]))
    for key, isbns in by_author.items():
        group = spread(isbns)
        if group:
            found["same_author"].append((pos[group[0]], group, names[key]))
    rows: dict[int, list[str]] = {}
    for i in order:
        rows.setdefault(pos[i][0], []).append(i)
    any_meaning = any((material.get(i) or {}).get("meanings") for i in order)
    for tier, row in sorted(rows.items()):
        for a, b in zip(row, row[1:]):
            n1 = str((material.get(a) or {}).get("ndc") or "")[:1]
            n2 = str((material.get(b) or {}).get("ndc") or "")[:1]
            if n1.isdigit() and n2.isdigit() and n1 != n2:
                found["ndc_differs"].append((pos[a], [a, b], None))
        run: list[str] = []
        for i in row + [None]:
            if i is not None and not (material.get(i) or {}).get("meanings"):
                run.append(i)
                continue
            if any_meaning and len(run) >= settings.min_bare_run:
                for chunk in split_row(run, settings.cluster_size):
                    found["bare_run"].append((pos[chunk[0]], chunk, None))
            run = []
    for k in found:
        found[k].sort(key=lambda x: (x[0], x[1]))
    picked: list[dict] = []
    covered: set[str] = set()
    while any(found.values()):
        for k in GAP_KINDS:
            while found[k]:
                _, isbns, label = found[k].pop(0)
                if set(isbns) <= covered:      # 前の違和感のまとまりで聞く本だけなら作らない
                    continue
                picked.append({"reason": k, "isbns": isbns, "label": label})
                covered |= set(isbns)
                break
    return picked


def find_target_clusters(repo, user_id: str, settings: DialogueSettings | None = None) -> list[dict]:
    """まとまりの一覧（聞く順）: [{id, isbns, explainability, order, status, kind, reason, note}]。"""
    s = settings or load_dialogue_settings()
    books = [b for b in repo.shelf_books(user_id) if b["tier"] is not None]
    if not books:
        return []
    material = repo.shelf_gap_material(user_id)
    gaps = find_gaps(books, material, s)
    in_gap = {i for g in gaps for i in g["isbns"]}
    by_tier: dict[int, list[dict]] = {}
    for b in books:
        if b["isbn"] not in in_gap:
            by_tier.setdefault(b["tier"], []).append(b)
    rest: list[list[str]] = []
    for tier in sorted(by_tier):
        row = [b["isbn"] for b in sorted(by_tier[tier], key=lambda b: (b["position"], b["isbn"]))]
        rest += split_row(list(dict.fromkeys(row)), s.cluster_size)
    groups = [g["isbns"] for g in gaps] + rest
    pairs = [(g[i], g[i + 1]) for g in groups for i in range(len(g) - 1)]
    scores = iter(repo.pair_explainability(pairs))
    expl = []
    for g in groups:
        ps = [next(scores) for _ in range(len(g) - 1)]
        expl.append(round(sum(ps) / len(ps), 4) if ps else 0.0)
    out = [{"id": str(uuid.uuid4()), "isbns": g["isbns"], "explainability": e, "status": "pending", "kind": "even",
            "reason": g["reason"], "note": gap_note(g["reason"], g["label"])}
           for g, e in zip(gaps, expl)]
    rest_items = sorted(zip(rest, expl[len(gaps):]), key=lambda x: x[1])   # 安定ソート: 同じなら上・左から
    out += [{"id": str(uuid.uuid4()), "isbns": g, "explainability": e, "status": "pending", "kind": "even",
             "reason": None, "note": None} for g, e in rest_items]
    for n, c in enumerate(out):
        c["order"] = n
    return out


def followup_clusters(repo, user_id: str, isbns: list[str], round_no: int,
                      settings: DialogueSettings | None = None) -> list[dict]:
    """聞き終えても答えのない本を、もう1回聞くまとまり（段ごとに左から cluster_size 冊ずつ）。"""
    s = settings or load_dialogue_settings()
    want = set(isbns)
    books = [b for b in repo.shelf_books(user_id) if b["isbn"] in want and b["tier"] is not None]
    by_tier: dict[int, list[str]] = {}
    for b in sorted(books, key=lambda b: (b["tier"], b["position"], b["isbn"])):
        by_tier.setdefault(b["tier"], []).append(b["isbn"])
    groups = [g for t in sorted(by_tier) for g in split_row(by_tier[t], s.cluster_size)]
    return [{"id": str(uuid.uuid4()), "isbns": g, "explainability": 0.0, "status": "pending", "kind": "even",
             "reason": "followup", "note": gap_note("followup"), "followup_round": round_no, "order": None}
            for g in groups]
