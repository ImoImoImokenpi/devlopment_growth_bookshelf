"""評価用の記録を書き出す（対話1回につき1行）。

  - CSV: 対話の中の数（発言・意味づけ・おすすめ・移動・始まり方）、始まり（start_*）と終わり（end_*）の指標、
         前後の差（change_*）。表計算・統計ソフトでそのまま読める
  - JSON: CSV の中身に加えて、何が変わったか（加わった本・動いた本・できた意味づけ）の明細

指標は記録した状態（EvaluationSnapshot.state）から毎回計算し直すので、
graph/evaluation/metrics.py の定義を変えたら、書き出し直すだけで全部の対話に反映される。

試しの対話（試し用の本棚での対話・LLM が mock / off のときの対話）は外す。入れるときは --include-trial
（そのときは is_trial・trial_reason の列で見分けられる）。

使い方（backend/ で）:
    venv/Scripts/python scripts/export_evaluation.py                 # 全員分
    venv/Scripts/python scripts/export_evaluation.py --participant P00-S3
    venv/Scripts/python scripts/export_evaluation.py --include-trial # 試しの対話も入れる
出力: backend/evaluation_exports/evaluation_<日時>.csv / .json
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from graph.evaluation.snapshot import list_sessions, session_evaluation  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evaluation_exports")


def flatten(ev: dict) -> dict:
    row = {k: v for k, v in ev.items() if k not in ("start", "end", "change")}
    for phase in ("start", "end"):
        for k, v in (ev.get(phase) or {}).items():
            row[f"{phase}_{k}"] = v
    for k, v in (ev.get("change") or {}).items():
        if k != "detail":
            row[f"change_{k}"] = v
    return row


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--participant", help="本棚のID（例: P00-S3）。省くと全員分")
    ap.add_argument("--include-trial", action="store_true", help="試しの対話（試し用の本棚・mock / off）も入れる")
    args = ap.parse_args()

    all_evals = [session_evaluation(pid, sid) for pid, sid in list_sessions(args.participant)]
    evals = all_evals if args.include_trial else [e for e in all_evals if not e["is_trial"]]
    skipped = len(all_evals) - len(evals)
    if skipped:
        print(f"試しの対話 {skipped} 回を外しました（入れるときは --include-trial）")
    if not evals:
        print("対話の記録がありません")
        return
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = os.path.join(OUT_DIR, f"evaluation_{stamp}")

    rows = [flatten(e) for e in evals]
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(base + ".csv", "w", newline="", encoding="utf-8-sig") as f:  # Excel で文字化けしないよう BOM 付き
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(evals, f, ensure_ascii=False, indent=1, default=str)

    complete = sum(1 for e in evals if e["has_start_snapshot"] and e["has_end_snapshot"])
    print(f"対話 {len(evals)} 回（前後の記録がそろっているのは {complete} 回）")
    print(f"  {base}.csv\n  {base}.json")


if __name__ == "__main__":
    main()
