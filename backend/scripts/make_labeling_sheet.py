"""照合の判定データを作るための表を書き出す（scripts/compare_embeddings.py の入力1）。

予備実験の推薦の記録（RecommendationRun の trace）から、意味の道だけで来た候補の（意味づけ・本）の組をランダムに取り出し、
本人の言葉と内容紹介を並べた CSV を出す。label は空欄（研究者が 1 = 関係あり / 0 = なし を埋める）。
第2段の LLM の判定（FitJudgment.relation）は llm_relation の列に入れておく（あとで研究者の label との一致度、
カッパ係数を出すため。判定していない組は空欄）。

組は trace.match.pairs（意味の道だけの候補のすべて。第1段で落ちたものも入る）から取る。
pairs のない記録（2026-11-19 の実装の直後まで）は trace.judgments（第1段を通ったものだけ）から取る。
前の版（観点より前）の記録は trace.ranked（上位の候補）の経路から取り、意味づけの件名・検索語を通る経路なら意味の道、
そうでなければ書誌の道とする（path の列）。--fill を付けると、意味の道の組が足りない分を書誌の道の組で埋める。
内容紹介がない組は判定できないので入れない。

  python scripts/make_labeling_sheet.py --out evaluation_exports/fit_labels.csv
  --n 50       取り出す組の数
  --seed 0     乱数の種（同じ種なら同じ組・同じ順）
  --condition proposed   この条件の記録だけ（既定は照合をする proposed と no_facets）
  --practice   練習の記録（実験開始より前）も含める

読むだけで、何も書き換えない。発話・内容紹介は外部に送らない。
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

COLUMNS = ["meaning_id", "isbn", "user_id", "run_id", "path", "stage1", "本人の言葉", "書名", "内容紹介", "llm_relation", "label"]


def pairs_from_runs(runs: list[dict], conditions: tuple[str, ...]) -> list[dict]:
    """runs: [{id, user_id, condition, trace（JSON の文字列か dict）}] → 重複のない（意味づけ・本）の組。
    同じ組が何回も出たら、最初の記録を使う（runs は古い順に渡す）。"""
    seen: dict[tuple[str, str], dict] = {}
    for r in runs:
        if r.get("condition") not in conditions:
            continue
        t = r.get("trace")
        t = json.loads(t) if isinstance(t, str) else (t or {})
        m = t.get("match") or {}
        items = m.get("pairs")
        if items is None:
            items = t.get("judgments") or []
        items = [{**p, "path": "meaning"} for p in items]
        if not items and "match" not in t:
            items = _legacy_pairs(t)
        for p in items:
            key = (p["meaning_id"], p["isbn"])
            old = seen.get(key)
            if old is None:
                seen[key] = {"meaning_id": p["meaning_id"], "isbn": p["isbn"], "user_id": r.get("user_id"),
                             "run_id": r.get("id"), "stage1": p.get("stage1"), "path": p["path"]}
            elif p["path"] == "meaning":
                old["path"] = "meaning"
    return list(seen.values())


_MEANING_RELS = ("ALIGNED_WITH", "HAS_TERM", "MATCHES", "HAS_FACET")


def _legacy_pairs(t: dict) -> list[dict]:
    """前の版の trace.ranked の経路から（意味づけ・本）の組。"""
    out = []
    for c in t.get("ranked") or []:
        for p in c.get("paths") or []:
            meaning = p.get("kind") == "meaning" or any(str(x).startswith(_MEANING_RELS) for x in p.get("relations") or [])
            for mid in p.get("meaning_ids") or []:
                out.append({"meaning_id": mid, "isbn": c["isbn"], "stage1": None,
                            "path": "meaning" if meaning else "bib"})
    return out


def sample(pairs: list[dict], n: int, seed: int, fill: bool = False) -> list[dict]:
    """ランダムな順に並べる。意味の道の組を先にし、fill なら書誌の道の組を後ろに続ける。"""
    order = sorted(pairs, key=lambda p: (p["meaning_id"], p["isbn"]))
    random.Random(seed).shuffle(order)
    meaning = [p for p in order if p.get("path", "meaning") == "meaning"]
    rest = [p for p in order if p.get("path", "meaning") != "meaning"] if fill else []
    return (meaning + rest)[:n]


def build_rows(picked: list[dict], words: dict[str, list[str]], desc: dict[str, dict],
               relations: dict[tuple[str, str], str | None]) -> list[dict]:
    """取り出した組 → CSV の行。内容紹介のない組・本人の言葉のない組は入れない。"""
    rows = []
    for p in picked:
        d = desc.get(p["isbn"]) or {}
        if not d.get("text") or not words.get(p["meaning_id"]):
            continue
        rows.append({"meaning_id": p["meaning_id"], "isbn": p["isbn"], "user_id": p.get("user_id") or "",
                     "run_id": p.get("run_id") or "", "path": p.get("path") or "meaning", "stage1": "" if p.get("stage1") is None else p["stage1"],
                     "本人の言葉": "\n".join(words[p["meaning_id"]]), "書名": d.get("title") or "",
                     "内容紹介": d["text"], "llm_relation": relations.get((p["meaning_id"], p["isbn"])) or "",
                     "label": ""})
    return rows


def collect(repo, conditions: tuple[str, ...], include_practice: bool) -> list[dict]:
    return repo._run(
        """
        MATCH (u:User)<-[:FOR_USER]-(x:RecommendationRun)
        WHERE x.condition IN $conds AND ($practice OR u.experiment_started_at IS NULL
                                         OR x.created_at >= u.experiment_started_at)
        RETURN x.id AS id, u.id AS user_id, x.condition AS condition, x.trace AS trace
        ORDER BY x.created_at
        """, {"conds": list(conditions), "practice": include_practice}, read=True)


def load_material(repo, picked: list[dict], quote_max_chars: int) -> tuple[dict, dict, dict]:
    from graph.kg.recommender import split_units
    mids = sorted({p["meaning_id"] for p in picked})
    rows = repo._run(
        """
        UNWIND $ids AS id MATCH (m:Meaning {id: id})
        RETURN m.id AS id, m.reason_text AS reason,
               COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance) RETURN x.text ORDER BY x.id } AS utterances
        """, {"ids": mids}, read=True)
    words = {}
    for r in rows:
        ws = [r["reason"]] if r["reason"] else []
        for u in r["utterances"]:
            ws += split_units(u, quote_max_chars)
        words[r["id"]] = ws
    isbns = sorted({p["isbn"] for p in picked})
    desc = repo.get_descriptions(isbns)
    titles = repo._run("UNWIND $i AS i MATCH (b:Book {isbn: i}) RETURN b.isbn AS isbn, b.title AS title",
                       {"i": isbns}, read=True)
    for t in titles:
        desc.setdefault(t["isbn"], {})["title"] = t["title"]
    rel = repo._run(
        """
        UNWIND $pairs AS pr
        MATCH (x:FitJudgment {meaning_id: pr[0], isbn: pr[1]})
        WITH pr, x ORDER BY x.created_at DESC
        RETURN pr[0] AS meaning_id, pr[1] AS isbn, head(collect(x.relation)) AS relation
        """, {"pairs": [[p["meaning_id"], p["isbn"]] for p in picked]}, read=True)
    relations = {(r["meaning_id"], r["isbn"]): r["relation"] for r in rel}
    return words, desc, relations


def write_csv(rows: list[dict], out: str) -> Path:
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return p


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="evaluation_exports/fit_labels.csv")
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--condition", nargs="+", default=["proposed", "no_facets"])
    ap.add_argument("--practice", action="store_true")
    ap.add_argument("--fill", action="store_true", help="意味の道の組が足りない分を書誌の道の組で埋める")
    ap.add_argument("--database")
    args = ap.parse_args()
    from graph.kg.config import load_recommend_settings
    from graph.kg.db import make_driver
    from graph.kg.repository import KnowledgeGraphRepository
    from graph.kg.sync import kg_database

    repo = KnowledgeGraphRepository(make_driver(), args.database or kg_database(), production=True)   # 読むだけ
    conds = tuple(args.condition)
    pairs = pairs_from_runs(collect(repo, conds, args.practice), conds)
    # 内容紹介のない組を除いてから n 組を取りたいので、多めに取り出してから詰める
    picked = sample(pairs, len(pairs), args.seed, fill=args.fill)
    words, desc, rel = load_material(repo, picked, load_recommend_settings().quote_max_chars)
    rows = build_rows(picked, words, desc, rel)[: args.n]
    p = write_csv(rows, args.out)
    n_meaning = sum(1 for r in rows if r["path"] == "meaning")
    print(f"組 {len(pairs)} 組（うち意味の道 {sum(1 for x in pairs if x.get('path') == 'meaning')}）から "
          f"{len(rows)} 組を書き出した（意味の道 {n_meaning}・書誌の道 {len(rows) - n_meaning}）: {p}")
    if len(rows) < args.n:
        print(f"（内容紹介のある組が {len(rows)} 組しかありません）")


if __name__ == "__main__":
    main()
