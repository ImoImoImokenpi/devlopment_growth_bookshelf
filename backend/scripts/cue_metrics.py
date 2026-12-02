"""問いのきっかけの型ごとの集計（docs/育つ本棚_実装定義.md 第5部 5.6）。

型（outlier・transition・interest・density・design・genre・author・read_completed）ごとに:
  cues          きっかけの数
  asked         聞いた数（skipped 以外で、pending のまま残っていないもの）
  skipped       飛ばした数（焦点の本がすでに答えあり・時間切れ）
  mean_turns    聞いたきっかけ1つあたりの往復数
  meaning_rate  聞いたきっかけのうち、確かめた意味づけ（no_meaning を除く）が1つ以上得られた割合
  arrangement_rate  得られた意味づけのうち arrangement（並べ方そのもの）の割合
  recommended_rate  得られた意味づけのうち、見せた推薦の根拠になった割合
  arrangement_only_books  聞いたきっかけの焦点の本のうち、並べ方の説明（arrangement）だけで閉じた本の数
                          （そのきっかけで、ほかの意味づけが確かめられなかった本。5.3 の 6・5.6）
  arrangement_only_rate   その割合（聞いたきっかけの焦点の本に対して）
どの型の並びが語られやすいかを見る。読むだけで、何も書き換えない。

  python scripts/cue_metrics.py [--practice] [--json 出力]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def summarize(rows: list[dict]) -> dict:
    """rows: repository.cue_outcomes の行 → 型ごとの集計。"""
    acc: dict[str, dict] = defaultdict(lambda: {"cues": 0, "asked": 0, "skipped": 0, "turns": 0, "with_meaning": 0,
                                                "meanings": 0, "arrangement": 0, "recommended": 0,
                                                "focal_books": 0, "arrangement_only": 0})
    for r in rows:
        a = acc[r["cue_type"] or "unknown"]
        a["cues"] += 1
        if r["status"] == "skipped":
            a["skipped"] += 1
            continue
        if r["status"] == "pending":
            continue
        a["asked"] += 1
        a["turns"] += r["turns"] or 0
        ms = [m for m in r["meanings"] or [] if m["kind"] != "no_meaning"]
        a["with_meaning"] += 1 if ms else 0
        a["meanings"] += len(ms)
        a["arrangement"] += sum(1 for m in ms if m["kind"] == "arrangement")
        a["recommended"] += sum(1 for m in ms if (m.get("recommended") or 0) > 0)
        # 並べ方の説明だけで閉じた本: arrangement の本で、ほかの種類の意味づけ（no_meaning を除く）に入らなかった本
        focal = set(r.get("focal_isbns") or [])
        arranged = {i for m in ms if m["kind"] == "arrangement" for i in (m.get("books") or [])}
        other = {i for m in ms if m["kind"] != "arrangement" for i in (m.get("books") or [])}
        a["focal_books"] += len(focal)
        a["arrangement_only"] += len((arranged - other) & focal)

    def rate(x, n):
        return round(x / n, 3) if n else None

    return {t: {"cues": a["cues"], "asked": a["asked"], "skipped": a["skipped"],
                "mean_turns": rate(a["turns"], a["asked"]), "meaning_rate": rate(a["with_meaning"], a["asked"]),
                "meanings": a["meanings"], "arrangement_rate": rate(a["arrangement"], a["meanings"]),
                "recommended_rate": rate(a["recommended"], a["meanings"]),
                "arrangement_only_books": a["arrangement_only"],
                "arrangement_only_rate": rate(a["arrangement_only"], a["focal_books"])}
            for t, a in sorted(acc.items())}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--practice", action="store_true", help="練習の対話（実験開始より前）も含める")
    ap.add_argument("--json")
    args = ap.parse_args()
    from graph.kg.sync import get_repository
    repo = get_repository()
    starts = {u["id"]: u["start"] for u in repo._run(
        "MATCH (u:User) RETURN u.id AS id, u.experiment_started_at AS start", read=True)}

    def utc(d):
        return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)

    rows = [r for r in repo.cue_outcomes()
            if args.practice or starts.get(r["user_id"]) is None or utc(r["started_at"]) >= utc(starts[r["user_id"]])]
    out = summarize(rows)
    for t, v in out.items():
        print(t, v)
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
