"""問いのきっかけ（Cue）の一覧を作る（docs/育つ本棚_実装定義_2026-11-19.md 第5部 5.2）。

卒業研究で見られた7つの並び方の型を、本棚のデータから決まった手順で見つける。型はシステムがどこを聞くかを
決めるためだけに使い、問いの文にも LLM にも出さない（5.5）。同じ本棚からは、何度作っても同じ一覧になる。

隣どうしは、知識グラフに保存してある「隣り合う」（ADJACENT_TO。今の並び）で決める。空きマスを挟んだ本や、
あいだに眠っている本がある本は隣り合わないので、並びはそこで切れる（切れた先は別の並びとして扱う）。

隣どうしの判定（隣り合う2冊）:
  説明できる … 同じ著者×3＋同じ件名×2＋同じシリーズ×3（config/question_weights.json）が explainable_threshold 以上
  同じ分類   … いちばん細かい NDC の上3桁が同じ
  つながる   … 説明できる か 同じ分類
  色が近い   … 表紙の平均色（Lab）の距離 ΔE が color_delta_e 以下（表紙の色がない本は近くない）

7つの型（優先の順）:
  1 outlier    浮いているもの: a・b・c と並び、a と c はつながるが、b は a とも c ともつながらない。焦点 b
  2 transition 変わり目: b で終わる「つながる」並びと c から始まる並びがどちらも transition_min_run 冊以上で、
               b と c はつながらない。焦点 b と c
  3 interest   興味に関する並び: つながらない隣り合いが続く範囲（2冊以上）
  4 density    本の密度: 同じ NDC 上3桁の本が density_min_books 冊以上かつ全体の density_ratio 以上（離れていてよい）。
               示す本は読み順で max_cue_books 冊まで
  5 design     デザインとしての並び: つながらないが色が近い隣り合いが design_min_run 冊以上続く
  6 genre      ジャンルに関する並び: 同じ分類が genre_min_run 冊以上続く
  7 author     著者でそろえる: 同じ著者の本が author_min_run 冊以上続く
（3・5・6・7 の並びは max_cue_books 冊を超えたら均等に分ける）

重なりの整理: 隣り合いの型（density 以外）で、焦点の本が半分以上重なる（焦点の少ないほうの冊数に対して）きっかけは、
型の具体さの順（outlier → transition → design → genre → author → interest）で先に当たった1つを残す。
全部の本に届ける: どの焦点にも入らなかった本は、その本と両隣を合わせた interest として足す（焦点はその本）。
聞く順: 優先（1→7）、同じ型の中は本棚の読み順（上の段から、左から右へ）、同点は ISBN。

推薦で入って未読の本（眠っている本）は入れない（repository.shelf_books が除く）。
"""
from __future__ import annotations

import math
import uuid

from .config import DialogueSettings, load_dialogue_settings
from .models import CUE_PRIORITY

SPECIFICITY = ("outlier", "transition", "design", "genre", "author", "interest")


def delta_e(a, b) -> float | None:
    """Lab の距離（CIE76）。どちらかがなければ None。"""
    if not a or not b:
        return None
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def split_even(isbns: list[str], max_books: int) -> list[list[str]]:
    """max_books 冊を超えたら、なるべく均等に分ける（例 7冊・5冊まで → 4冊と3冊）。"""
    if len(isbns) <= max_books:
        return [isbns]
    k = math.ceil(len(isbns) / max_books)
    size, extra = divmod(len(isbns), k)
    out, i = [], 0
    for n in range(k):
        step = size + (1 if n < extra else 0)
        out.append(isbns[i:i + step])
        i += step
    return out


def _runs(row: list[str], linked) -> list[list[str]]:
    """隣り合いが linked(a, b) で続く範囲（2冊以上）。"""
    out, cur = [], [row[0]] if row else []
    for a, b in zip(row, row[1:]):
        if linked(a, b):
            cur.append(b)
        else:
            if len(cur) >= 2:
                out.append(cur)
            cur = [b]
    if len(cur) >= 2:
        out.append(cur)
    return out


def detect_cues(books: list[dict], material: dict[str, dict], explain, colors: dict[str, list[float]],
                settings: DialogueSettings, adjacent=None) -> list[dict]:
    """きっかけの一覧（聞く順）: [{cue_type, isbns, focal_isbns, priority, reading_order}]。
    books: 段・位置のある本（shelf_books）。material: isbn → {authors, ndc}。
    explain(pairs) → 組ごとの「説明できる」得点の一覧。colors: isbn → Lab。
    adjacent: 隣り合う本の組（repository.shelf_adjacency）。None なら同じ段で位置の続く本を隣とみなす（テスト用）。"""
    s = settings
    order = sorted((b for b in books if b.get("tier") is not None), key=lambda b: (b["tier"], b["position"], b["isbn"]))
    reading = {b["isbn"]: n for n, b in enumerate(order)}
    # 並び: 同じ段で、隣り合う本が続く範囲（空きマス・眠っている本のところで切れる）
    adj = None if adjacent is None else {frozenset(p) for p in adjacent}
    pos = {b["isbn"]: (b["tier"], b["position"]) for b in order}
    rows_list: list[list[str]] = []
    for b in order:
        i = b["isbn"]
        prev = rows_list[-1][-1] if rows_list else None
        joined = prev is not None and pos[prev][0] == pos[i][0] and (
            frozenset((prev, i)) in adj if adj is not None else pos[i][1] == pos[prev][1] + 1)
        if joined:
            rows_list[-1].append(i)
        else:
            rows_list.append([i])

    # 隣どうし（と、浮いているものの判定に使う1冊とばしの組）の「説明できる」得点
    pairs = sorted({(r[i], r[i + 1]) for r in rows_list for i in range(len(r) - 1)}
                   | {(r[i], r[i + 2]) for r in rows_list for i in range(len(r) - 2)})
    score = dict(zip(pairs, explain(pairs))) if pairs else {}

    def ndc3(i):
        code = str((material.get(i) or {}).get("ndc") or "").strip()
        return code[:3] if len(code) >= 3 and code[:3].isdigit() else None

    def explainable(a, b):
        return score.get((a, b), 0.0) >= s.explainable_threshold

    def same_class(a, b):
        return ndc3(a) is not None and ndc3(a) == ndc3(b)

    def linked(a, b):
        return explainable(a, b) or same_class(a, b)

    def close_color(a, b):
        d = delta_e(colors.get(a), colors.get(b))
        return d is not None and d <= s.color_delta_e

    def same_author(a, b):
        return bool(set((material.get(a) or {}).get("authors") or []) & set((material.get(b) or {}).get("authors") or []))

    def cue(t, isbns, focal):
        return {"cue_type": t, "isbns": sorted(isbns, key=lambda i: reading[i]),
                "focal_isbns": sorted(focal, key=lambda i: reading[i]), "priority": CUE_PRIORITY[t],
                "reading_order": min(reading[i] for i in isbns)}

    found: list[dict] = []
    for r in rows_list:
        # 1 浮いているもの
        for a, b, c in zip(r, r[1:], r[2:]):
            if linked(a, c) and not linked(a, b) and not linked(b, c):
                found.append(cue("outlier", [a, b, c], [b]))
        # 2 変わり目
        for k in range(len(r) - 1):
            b, c = r[k], r[k + 1]
            if linked(b, c):
                continue
            left = 1
            while k - left >= 0 and linked(r[k - left], r[k - left + 1]):
                left += 1
            right = 1
            while k + 1 + right < len(r) and linked(r[k + right], r[k + 1 + right]):
                right += 1
            if left >= s.transition_min_run and right >= s.transition_min_run:
                found.append(cue("transition", [b, c], [b, c]))
        # 3 興味・5 デザイン・6 ジャンル・7 著者（範囲）
        for run in _runs(r, lambda a, b: not linked(a, b)):
            for part in split_even(run, s.max_cue_books):
                if len(part) >= 2:
                    found.append(cue("interest", part, part))
        for run in _runs(r, lambda a, b: not linked(a, b) and close_color(a, b)):
            if len(run) >= s.design_min_run:
                for part in split_even(run, s.max_cue_books):
                    found.append(cue("design", part, part))
        for run in _runs(r, same_class):
            if len(run) >= s.genre_min_run:
                for part in split_even(run, s.max_cue_books):
                    found.append(cue("genre", part, part))
        for run in _runs(r, same_author):
            if len(run) >= s.author_min_run:
                for part in split_even(run, s.max_cue_books):
                    found.append(cue("author", part, part))

    # 重なりの整理（density 以外。型の具体さの順に、焦点が半分以上重なるものは先に当たった1つだけ）
    kept: list[dict] = []
    for t in SPECIFICITY:
        for x in sorted((x for x in found if x["cue_type"] == t), key=lambda x: (x["reading_order"], x["isbns"])):
            fx = set(x["focal_isbns"])
            if any(len(fx & set(k["focal_isbns"])) * 2 >= min(len(fx), len(k["focal_isbns"])) for k in kept):
                continue
            kept.append(x)

    # 4 本の密度（並びが離れていてよい。重なりの整理の外）
    total = len(order)
    by_class: dict[str, list[str]] = {}
    for b in order:
        k = ndc3(b["isbn"])
        if k:
            by_class.setdefault(k, []).append(b["isbn"])
    for k, isbns in sorted(by_class.items()):
        if len(isbns) >= s.density_min_books and len(isbns) >= s.density_ratio * total:
            shown = isbns[:s.max_cue_books]
            kept.append(cue("density", shown, shown))

    # 全部の本に届ける: どの焦点にも入らなかった本は、両隣と合わせた interest に
    focal = {i for x in kept for i in x["focal_isbns"]}
    for r in rows_list:
        for n, i in enumerate(r):
            if i not in focal:
                kept.append(cue("interest", r[max(0, n - 1):n + 2], [i]))
                focal.add(i)

    kept.sort(key=lambda x: (x["priority"], x["reading_order"], x["isbns"]))
    return kept


def find_cues(repo, user_id: str, settings: DialogueSettings | None = None,
              colors: dict[str, list[float]] | None = None) -> list[dict]:
    """問いのきっかけの一覧（保存する形。聞く順の order・id・status つき）。
    colors: isbn → 表紙の平均色（Lab。SQLite の registered_books.cover_lab）。なければデザインの型は出ない。"""
    s = settings or load_dialogue_settings()
    books = [b for b in repo.shelf_books(user_id) if b["tier"] is not None]
    if not books:
        return []
    cues = detect_cues(books, repo.shelf_bib_material(user_id), repo.pair_explainability, colors or {}, s,
                       adjacent=repo.shelf_adjacency(user_id))
    for n, c in enumerate(cues):
        c.update({"id": str(uuid.uuid4()), "order": n, "status": "pending"})
    return cues
