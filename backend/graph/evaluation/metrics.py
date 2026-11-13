"""評価指標の計算。入力は snapshot.py が残した状態（dict）だけで、データベースは読まない。
（記録した状態から、あとでいつでも同じ値を計算し直せるように）

状態の形（snapshot.collect_state の戻り値）:
  {
    "grid_cols": 8,
    "books":    [{"isbn", "title", "row", "col", "added_by", "unread", "added_at"}],   棚にある本（同じ本が2冊なら最初の位置）
    "concepts": [{"concept_id", "text", "links": [{"isbn", "origin", "confidence", "strength"}]}],
  }
"""
from __future__ import annotations

from collections import Counter
from itertools import combinations

RECOMMENDATION_ORIGIN = "recommendation"


# ============================================================
# 1つの状態から
# ============================================================

def _owner_links(concept: dict, on_shelf: set[str]) -> list[dict]:
    """持ち主の意味づけのつながり（おすすめが付けたものは除く）で、今棚にある本のもの。"""
    return [l for l in concept["links"] if l["isbn"] in on_shelf and l.get("origin") != RECOMMENDATION_ORIGIN]


def _adjacent_pairs(books: list[dict]) -> set[tuple[str, str]]:
    """同じ行で隣り合うマスの本の組（グリッドの「隣」と同じ）。"""
    at = {(b["row"], b["col"]): b["isbn"] for b in books}
    pairs = set()
    for (r, c), isbn in at.items():
        right = at.get((r, c + 1))
        if right:
            pairs.add((isbn, right))
    return pairs


def _book_concepts(state: dict) -> dict[str, set[str]]:
    on_shelf = {b["isbn"] for b in state["books"]}
    m: dict[str, set[str]] = {}
    for c in state["concepts"]:
        for l in _owner_links(c, on_shelf):
            m.setdefault(l["isbn"], set()).add(c["concept_id"])
    return m


def snapshot_metrics(state: dict) -> dict:
    books = state["books"]
    on_shelf = {b["isbn"] for b in books}
    n = len(books)
    book_concepts = _book_concepts(state)
    concepts = [c for c in state["concepts"] if _owner_links(c, on_shelf)]
    owner_links = sum(len(_owner_links(c, on_shelf)) for c in state["concepts"])
    rec_links = sum(1 for c in state["concepts"] for l in c["links"]
                    if l["isbn"] in on_shelf and l.get("origin") == RECOMMENDATION_ORIGIN)
    with_meaning = sum(1 for b in books if book_concepts.get(b["isbn"]))
    multi = sum(1 for b in books if len(book_concepts.get(b["isbn"], ())) >= 2)

    # 並びと意味づけの重なり
    pairs = _adjacent_pairs(books)
    same_concept_pairs = sum(1 for a, b in pairs if book_concepts.get(a, set()) & book_concepts.get(b, set()))
    pos = {b["isbn"]: (b["row"], b["col"]) for b in books}
    cohesion, contiguity = [], []
    for c in concepts:
        members = [l["isbn"] for l in _owner_links(c, on_shelf)]
        if len(members) < 2:
            continue
        rows = Counter(pos[i][0] for i in members)
        cohesion.append(rows.most_common(1)[0][1] / len(members))
        mset = set(members)
        touching = {i for a, b in pairs if a in mset and b in mset for i in (a, b)}
        contiguity.append(len(touching) / len(members))

    # 行の中の空きマス（本と本の間の空き。グループの区切りとして使われる）
    by_row: dict[int, list[int]] = {}
    for b in books:
        by_row.setdefault(b["row"], []).append(b["col"])
    gaps = sum((max(cols) - min(cols) + 1) - len(set(cols)) for cols in by_row.values())

    def ratio(a, b):
        return round(a / b, 4) if b else None

    def mean(xs):
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "books": n,
        "grid_cols": state.get("grid_cols"),
        "rows_used": len(by_row),
        "gaps_in_rows": gaps,
        "unread_books": sum(1 for b in books if b.get("unread")),
        "recommended_books": sum(1 for b in books if b.get("added_by") == RECOMMENDATION_ORIGIN),
        "concepts": len(concepts),
        "owner_links": owner_links,
        "recommendation_links": rec_links,
        "books_with_meaning": with_meaning,
        "meaning_coverage": ratio(with_meaning, n),
        "books_in_2plus_meanings": multi,
        "multi_meaning_ratio": ratio(multi, n),
        "mean_books_per_concept": mean([len(_owner_links(c, on_shelf)) for c in concepts]),
        "adjacent_pairs": len(pairs),
        "adjacent_same_meaning_pairs": same_concept_pairs,
        "adjacent_same_meaning_ratio": ratio(same_concept_pairs, len(pairs)),
        "meaning_row_cohesion": mean(cohesion),
        "meaning_contiguity": mean(contiguity),
    }


# ============================================================
# 2つの状態（対話の前→後）の比較
# ============================================================

def _reading_index(books: list[dict], cols: int) -> dict[str, int]:
    return {b["isbn"]: b["row"] * max(cols or 1, 1) + b["col"] for b in books}


def _kendall_tau(order_a: list[str], order_b: list[str]) -> float | None:
    """2つの並び順（共通の本だけ）の一致度。1=同じ順、-1=逆順。"""
    rank_b = {isbn: i for i, isbn in enumerate(order_b)}
    items = [i for i in order_a if i in rank_b]
    if len(items) < 2:
        return None
    concordant = discordant = 0
    for x, y in combinations(range(len(items)), 2):
        if rank_b[items[x]] < rank_b[items[y]]:
            concordant += 1
        else:
            discordant += 1
    return round((concordant - discordant) / (concordant + discordant), 4)


def diff_metrics(before: dict, after: dict) -> dict:
    b_books = {b["isbn"]: b for b in before["books"]}
    a_books = {b["isbn"]: b for b in after["books"]}
    common = set(b_books) & set(a_books)
    added = [a_books[i] for i in a_books if i not in b_books]
    removed = [b_books[i] for i in b_books if i not in a_books]

    moved = [i for i in common
             if (b_books[i]["row"], b_books[i]["col"]) != (a_books[i]["row"], a_books[i]["col"])]
    disp = [abs(b_books[i]["row"] - a_books[i]["row"]) + abs(b_books[i]["col"] - a_books[i]["col"]) for i in common]
    ri_b = _reading_index(before["books"], before.get("grid_cols"))
    ri_a = _reading_index(after["books"], after.get("grid_cols"))
    tau = _kendall_tau(sorted(common, key=ri_b.get), sorted(common, key=ri_a.get))

    pairs_b, pairs_a = _adjacent_pairs(before["books"]), _adjacent_pairs(after["books"])

    on_b, on_a = set(b_books), set(a_books)
    cb = {c["concept_id"]: c for c in before["concepts"] if _owner_links(c, on_b)}
    ca = {c["concept_id"]: c for c in after["concepts"] if _owner_links(c, on_a)}
    links_b = {(c["concept_id"], l["isbn"]) for c in cb.values() for l in _owner_links(c, on_b)}
    links_a = {(c["concept_id"], l["isbn"]) for c in ca.values() for l in _owner_links(c, on_a)}
    new_links = links_a - links_b
    extended = {cid for cid, _ in new_links if cid in cb}
    renamed = [cid for cid in set(cb) & set(ca) if cb[cid]["text"] != ca[cid]["text"]]

    mb, ma = snapshot_metrics(before), snapshot_metrics(after)
    deltas = {f"delta_{k}": (round(ma[k] - mb[k], 4) if isinstance(ma[k], (int, float)) and isinstance(mb[k], (int, float)) else None)
              for k in ma if k != "grid_cols"}

    return {
        "books_added": len(added),
        "books_added_by_recommendation": sum(1 for b in added if b.get("added_by") == RECOMMENDATION_ORIGIN),
        "books_removed": len(removed),
        "books_moved": len(moved),
        "moved_ratio": round(len(moved) / len(common), 4) if common else None,
        "mean_displacement_cells": round(sum(disp) / len(disp), 4) if disp else None,
        "reading_order_kendall_tau": tau,
        "adjacencies_formed": len(pairs_a - pairs_b),
        "adjacencies_broken": len(pairs_b - pairs_a),
        "grid_cols_changed": before.get("grid_cols") != after.get("grid_cols"),
        "concepts_created": len(set(ca) - set(cb)),
        "concepts_lost": len(set(cb) - set(ca)),
        "concepts_extended": len(extended),
        "concepts_renamed": len(renamed),
        "owner_links_added": len(new_links),
        "owner_links_removed": len(links_b - links_a),
        **deltas,
        # 何が変わったかを本の単位で残す（あとで中身を確かめられるように）
        "detail": {
            "added_isbns": [b["isbn"] for b in added],
            "removed_isbns": [b["isbn"] for b in removed],
            "moved_isbns": sorted(moved),
            "created_concepts": [ca[c]["text"] for c in set(ca) - set(cb)],
            "extended_concepts": [ca[c]["text"] for c in extended],
            "new_links": sorted(f"{ca[c]['text']} ← {i}" for c, i in new_links),
        },
    }
