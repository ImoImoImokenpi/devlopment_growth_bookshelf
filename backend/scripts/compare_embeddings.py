"""埋め込みモデルを比べる（MiniLM と Ruri v3）。しきい値は変えない。結果を見て人が決める。

入力1（照合用）: CSV  meaning_id, isbn, label（1 = 関係あり / 0 = なし。空欄の行は使わない）
  本人の言葉 = 意味づけの理由の文と、DERIVED_FROM の発話を文に分けたもの（照合の第1段と同じ分け方。
               graph/kg/recommender.py の words: 句点などで分け、40字を超える文は読点で区切り直す）
  内容紹介   = BookDescription（なければ Book.description）を文に分けたもの
  類似度     = 文の組ごとの max(0, cos) の最大値（4.3 の第1段と同じ。本人の言葉は purpose=query、内容紹介は document）
  scripts/make_labeling_sheet.py が出す CSV（列が多くてもよい）をそのまま渡せる
入力2（テーマの統合用）: CSV  text_a, text_b, label（1 = 同じテーマ / 0 = 別）。purpose=semantic

出力（モデルごと・データごと）: AUC、label=1 と label=0 の類似度の分布（件数・最小・四分位・最大）、
  label=1 の 90%・95% が残るしきい値（label=0 のうちそのしきい値以上の割合も）、1件あたりの計算時間（CPU、秒）

  python scripts/compare_embeddings.py --fit labels.csv --theme theme_pairs.csv --out evaluation_exports/embeddings
      → embeddings.csv と embeddings.md
  --models  比べるモデル（既定は3つすべて）

埋め込みは手元で計算する（発話・内容紹介を外部に送らない）。知識グラフは読むだけ。
"""
from __future__ import annotations

import argparse
import csv
import math
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

METRIC_COLUMNS = ["dataset", "model", "n", "n_pos", "n_neg", "auc",
                  "pos_min", "pos_q1", "pos_median", "pos_q3", "pos_max",
                  "neg_min", "neg_q1", "neg_median", "neg_q3", "neg_max",
                  "thr_keep90", "neg_above_thr90", "thr_keep95", "neg_above_thr95", "sec_per_item"]


# ------------------------------------------------------------ 計算
def auc(pos: list[float], neg: list[float]) -> float | None:
    """ROC AUC（Mann–Whitney。同点は 0.5）。どちらかが空なら None。"""
    if not pos or not neg:
        return None
    wins = 0.0
    for p in pos:
        for n in neg:
            wins += 1.0 if p > n else 0.5 if p == n else 0.0
    return wins / (len(pos) * len(neg))


def quartiles(xs: list[float]) -> dict:
    if not xs:
        return {"min": None, "q1": None, "median": None, "q3": None, "max": None}
    s = sorted(xs)
    if len(s) == 1:
        q1 = med = q3 = s[0]
    else:
        q1, med, q3 = statistics.quantiles(s, n=4, method="inclusive")
    return {"min": s[0], "q1": q1, "median": med, "q3": q3, "max": s[-1]}


def keep_threshold(pos: list[float], keep: float) -> float | None:
    """label=1 のうち keep の割合以上が残る（類似度 >= しきい値）いちばん高いしきい値。"""
    if not pos:
        return None
    s = sorted(pos, reverse=True)
    k = max(1, math.ceil(keep * len(s) - 1e-9))   # 上から k 件目の値をしきい値にすれば k 件が残る
    return s[k - 1]


def max_pair_sim(embedder, left: list[str], right: list[str], lp: str, rp: str) -> float:
    """文の組ごとの max(0, cos) の最大値（どちらかが空なら 0）。"""
    from graph.kg.embedding import cosine, encode
    if not left or not right:
        return 0.0
    lv = encode(embedder, left, lp)
    rv = encode(embedder, right, rp)
    return max(max(0.0, cosine(a, b)) for a in lv for b in rv)


def summarize(dataset: str, model: str, scored: list[tuple[float, int]], seconds: float) -> dict:
    pos = [v for v, y in scored if y == 1]
    neg = [v for v, y in scored if y == 0]
    a = auc(pos, neg)
    qp, qn = quartiles(pos), quartiles(neg)
    t90, t95 = keep_threshold(pos, 0.90), keep_threshold(pos, 0.95)
    above = (lambda t: (sum(1 for v in neg if v >= t) / len(neg)) if (t is not None and neg) else None)
    row = {"dataset": dataset, "model": model, "n": len(scored), "n_pos": len(pos), "n_neg": len(neg), "auc": a,
           **{f"pos_{k}": v for k, v in qp.items()}, **{f"neg_{k}": v for k, v in qn.items()},
           "thr_keep90": t90, "neg_above_thr90": above(t90), "thr_keep95": t95, "neg_above_thr95": above(t95),
           "sec_per_item": seconds / len(scored) if scored else None}
    return row


def score_fit(embedder, items: list[dict]) -> list[tuple[float, int]]:
    """items: [{words: [文], desc: [文], label}] → [(類似度, label)]"""
    return [(max_pair_sim(embedder, it["words"], it["desc"], "query", "document"), it["label"]) for it in items]


def score_theme(embedder, items: list[dict]) -> list[tuple[float, int]]:
    """items: [{text_a, text_b, label}] → [(類似度, label)]"""
    return [(max_pair_sim(embedder, [it["text_a"]], [it["text_b"]], "semantic", "semantic"), it["label"])
            for it in items]


def compare(embedders: dict, fit_items: list[dict] | None, theme_items: list[dict] | None,
            clock=time.perf_counter) -> list[dict]:
    """embedders: {モデル名: 埋め込み}。モデルごと・データごとの指標の行。時間には読み込みを含めない（先に1回温める）。"""
    rows = []
    for name, emb in embedders.items():
        from graph.kg.embedding import encode
        encode(emb, ["準備"], "semantic")   # モデルの読み込みを時間に入れない
        for dataset, items, fn in (("fit", fit_items, score_fit), ("theme", theme_items, score_theme)):
            if not items:
                continue
            t0 = clock()
            scored = fn(emb, items)
            rows.append(summarize(dataset, name, scored, clock() - t0))
    return rows


# ------------------------------------------------------------ 入力
def read_labeled(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        lab = (r.get("label") or "").strip()
        if lab in ("0", "1"):
            out.append({**r, "label": int(lab)})
    return out


def load_fit_items(repo, rows: list[dict], quote_max_chars: int = 40) -> list[dict]:
    """(meaning_id, isbn) → 本人の言葉の文と内容紹介の文（知識グラフから読む）。"""
    from graph.kg.recommender import split_sentences, split_units
    mids = sorted({r["meaning_id"] for r in rows})
    found = repo._run(
        """
        UNWIND $ids AS id MATCH (m:Meaning {id: id})
        RETURN m.id AS id, m.reason_text AS reason,
               COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance) RETURN x.text ORDER BY x.id } AS utterances
        """, {"ids": mids}, read=True)
    words = {}
    for f in found:
        ws = [f["reason"]] if f["reason"] else []
        for u in f["utterances"]:
            ws += split_units(u, quote_max_chars)
        words[f["id"]] = ws
    desc = repo.get_descriptions(sorted({r["isbn"] for r in rows}))
    items = []
    for r in rows:
        d = (desc.get(r["isbn"]) or {}).get("text")
        if r["meaning_id"] not in words or not d:
            print(f"飛ばした: {r['meaning_id']} × {r['isbn']}（意味づけか内容紹介がない）")
            continue
        items.append({"meaning_id": r["meaning_id"], "isbn": r["isbn"], "words": words[r["meaning_id"]],
                      "desc": split_sentences(d), "label": r["label"]})
    return items


# ------------------------------------------------------------ 出力
def _fmt(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.4f}" if abs(v) >= 0.001 or v == 0 else f"{v:.2e}"
    return str(v)


def write_outputs(rows: list[dict], out: str) -> tuple[Path, Path]:
    base = Path(out)
    base.parent.mkdir(parents=True, exist_ok=True)
    csv_path, md_path = base.with_suffix(".csv"), base.with_suffix(".md")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=METRIC_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in METRIC_COLUMNS})
    title = {"fit": "照合（本人の言葉 × 内容紹介。第1段）", "theme": "テーマの統合（テーマ × テーマ・件名）"}
    lines = ["# 埋め込みモデルの比較", "",
             "しきい値は変えていない。90%・95% は label=1 のうちそれだけが残る（類似度 ≥ しきい値）いちばん高い値。"
             "「0 の超過」は、そのしきい値以上になる label=0 の割合。時間は1件あたり（CPU、読み込みを除く）。", ""]
    for ds in ("fit", "theme"):
        part = [r for r in rows if r["dataset"] == ds]
        if not part:
            continue
        lines += [f"## {title[ds]}", "",
                  "| モデル | 件数（1/0） | AUC | label=1 最小・Q1・中央・Q3・最大 | label=0 最小・Q1・中央・Q3・最大 "
                  "| 90% が残る（0 の超過） | 95% が残る（0 の超過） | 秒/件 |",
                  "|---|---|---|---|---|---|---|---|"]
        for r in part:
            pos = " / ".join(_fmt(r[f"pos_{k}"]) for k in ("min", "q1", "median", "q3", "max"))
            neg = " / ".join(_fmt(r[f"neg_{k}"]) for k in ("min", "q1", "median", "q3", "max"))
            lines.append(f"| {r['model']} | {r['n']}（{r['n_pos']}/{r['n_neg']}） | {_fmt(r['auc'])} | {pos} | {neg} "
                         f"| {_fmt(r['thr_keep90'])}（{_fmt(r['neg_above_thr90'])}） "
                         f"| {_fmt(r['thr_keep95'])}（{_fmt(r['neg_above_thr95'])}） | {_fmt(r['sec_per_item'])} |")
        lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return csv_path, md_path


def main() -> None:
    from graph.kg.embedding import MODELS, get_embedder
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit", help="照合用の判定データ CSV（meaning_id, isbn, label）")
    ap.add_argument("--theme", help="テーマの統合用の CSV（text_a, text_b, label）")
    ap.add_argument("--out", default="evaluation_exports/embeddings")
    ap.add_argument("--models", nargs="+", default=list(MODELS), choices=list(MODELS))
    ap.add_argument("--database", help="照合用の材料を読む知識グラフ（既定は環境変数 KG_DATABASE）")
    args = ap.parse_args()
    if not args.fit and not args.theme:
        ap.error("--fit か --theme のどちらかを渡してください")
    fit_items = theme_items = None
    if args.fit:
        from graph.kg.config import load_recommend_settings
        from graph.kg.db import make_driver
        from graph.kg.repository import KnowledgeGraphRepository
        from graph.kg.sync import kg_database
        repo = KnowledgeGraphRepository(make_driver(), args.database or kg_database(), production=True)  # 読むだけ
        fit_items = load_fit_items(repo, read_labeled(args.fit), load_recommend_settings().quote_max_chars)
    if args.theme:
        theme_items = read_labeled(args.theme)
    rows = compare({m: get_embedder(m) for m in args.models}, fit_items, theme_items)
    c, m = write_outputs(rows, args.out)
    print(Path(m).read_text(encoding="utf-8"))
    print(f"書き出した: {c} / {m}")


if __name__ == "__main__":
    main()
