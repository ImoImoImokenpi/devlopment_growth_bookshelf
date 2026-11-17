"""推薦の評価で追加して見るもの（docs/system_definition.md 第4部 改訂版 4.8）を集計する。

  python scripts/recommendation_metrics.py                 実験を始めた利用者は開始より後の記録だけ
  python scripts/recommendation_metrics.py --practice      練習の記録も含める
  python scripts/recommendation_metrics.py --json out.json 結果を JSON にも書き出す

条件（proposed / baseline）ごとに:
  推薦の件数       1回あたりの推薦数（0件の回も数える。RecommendationRun）
  落ちた理由の内訳 段階C の検証で捨てた推薦の、落ちた検証ごとの数（RecommendationRejection）
  経路の種類       通った推薦のうち、意味の経路（件名・検索語）を含むものの割合（Recommendation.paths）
  link_type の内訳 content と bibliographic の数
  読了             推薦から入れた本（acquired_via = recommendation）のうち、実験期間中に read になったもの（read_status_log）
読むだけで、何も書き換えない。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _utc(x) -> datetime | None:
    if x is None:
        return None
    if hasattr(x, "to_native"):
        x = x.to_native()
    return x if x.tzinfo else x.replace(tzinfo=timezone.utc)


def summarize(runs: list[dict], recs: list[dict], rejections: list[dict], acquired: list[dict],
              read_logs: list[dict], starts: dict[str, datetime | None]) -> dict:
    """行の一覧 → 条件ごとの指標。

    runs:       [{user_id, condition, created_at, recommendations（その回の推薦の数）}]
    recs:       [{user_id, condition, created_at, link_type, paths（JSON）}]
    rejections: [{user_id, condition, created_at, check}]
    acquired:   [{user_id, isbn}]（本棚で acquired_via = recommendation の本）
    read_logs:  [{user_id, isbn, after, at}]
    starts:     {user_id: 実験を始めた日時（なければ None = すべて数える）}
    """
    def in_period(uid, at):
        s = starts.get(uid)
        return s is None or (at is not None and _utc(at) >= _utc(s))

    out: dict[str, dict] = defaultdict(lambda: {
        "runs": 0, "recommendations": 0, "recommendations_per_run": None, "runs_with_zero": 0,
        "rejections": Counter(), "with_meaning_path": 0, "meaning_path_ratio": None,
        "link_type": Counter(), "acquired": 0, "read_in_period": 0, "read_ratio": None})
    cond_of: dict[str, str] = {}
    for r in runs:
        if not in_period(r["user_id"], r["created_at"]):
            continue
        c = out[r["condition"] or "unknown"]
        c["runs"] += 1
        c["recommendations"] += r["recommendations"]
        c["runs_with_zero"] += r["recommendations"] == 0
        cond_of[r["user_id"]] = r["condition"] or "unknown"
    for x in rejections:
        if in_period(x["user_id"], x["created_at"]):
            out[x["condition"] or "unknown"]["rejections"][x["check"]] += 1
    passed = Counter()
    for r in recs:
        if not in_period(r["user_id"], r["created_at"]):
            continue
        c = out[r["condition"] or "unknown"]
        cond_of.setdefault(r["user_id"], r["condition"] or "unknown")
        passed[r["condition"] or "unknown"] += 1
        try:
            paths = json.loads(r.get("paths") or "[]")
        except ValueError:
            paths = []
        if any(p.get("kind") == "meaning" for p in paths):
            c["with_meaning_path"] += 1
        c["link_type"][r.get("link_type") or "unknown"] += 1
    read = {(x["user_id"], x["isbn"]) for x in read_logs
            if x["after"] == "read" and in_period(x["user_id"], x["at"])}
    for a in acquired:
        c = out[cond_of.get(a["user_id"], "unknown")]
        c["acquired"] += 1
        c["read_in_period"] += (a["user_id"], a["isbn"]) in read
    for cond, c in out.items():
        if c["runs"]:
            c["recommendations_per_run"] = round(c["recommendations"] / c["runs"], 3)
        if passed[cond]:
            c["meaning_path_ratio"] = round(c["with_meaning_path"] / passed[cond], 3)
        if c["acquired"]:
            c["read_ratio"] = round(c["read_in_period"] / c["acquired"], 3)
        c["rejections"] = dict(c["rejections"].most_common())
        c["link_type"] = dict(c["link_type"])
    return dict(out)


def collect(include_practice: bool = False) -> tuple:
    from database import SessionLocal
    from graph.kg.sync import get_repository
    from models import ReadStatusLog, ShelfLayout
    from shelf_period import PRESENT

    repo = get_repository()
    users = repo._run("MATCH (u:User) RETURN u.id AS id, u.experiment_started_at AS start", read=True)
    starts = {u["id"]: (None if include_practice else u["start"]) for u in users}
    runs = repo._run(
        """
        MATCH (u:User)<-[:FOR_USER]-(x:RecommendationRun)
        RETURN u.id AS user_id, x.condition AS condition, x.created_at AS created_at,
               COUNT { (:Recommendation)-[:IN_RUN]->(x) } AS recommendations
        """, read=True)
    recs = repo._run(
        """
        MATCH (u:User)<-[:FOR_USER]-(r:Recommendation)
        RETURN u.id AS user_id, r.condition AS condition, r.created_at AS created_at,
               r.link_type AS link_type, r.paths AS paths
        """, read=True)
    rejections = repo.recommendation_rejections()
    db = SessionLocal()
    try:
        acquired = [{"user_id": r.participant_id, "isbn": r.isbn} for r in db.query(ShelfLayout).filter(
            ShelfLayout.period == PRESENT, ShelfLayout.acquired_via == "recommendation",
            ShelfLayout.provisional.isnot(True))]
        logs = [{"user_id": x.participant_id, "isbn": x.isbn, "after": x.after, "at": x.at}
                for x in db.query(ReadStatusLog)]
    finally:
        db.close()
    return runs, recs, rejections, acquired, logs, starts


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--practice", action="store_true", help="練習の記録（実験開始より前）も含める")
    ap.add_argument("--json", help="結果を書き出す JSON のパス")
    args = ap.parse_args()
    result = summarize(*collect(args.practice))
    for cond, c in sorted(result.items()):
        print(f"== {cond}")
        print(f"  推薦の件数: {c['runs']}回 / {c['recommendations']}冊（1回あたり {c['recommendations_per_run']}、"
              f"0件の回 {c['runs_with_zero']}）")
        print(f"  落ちた理由: {c['rejections'] or 'なし'}")
        print(f"  意味の経路を含む推薦: {c['with_meaning_path']}冊（割合 {c['meaning_path_ratio']}）")
        print(f"  link_type: {c['link_type'] or 'なし'}")
        print(f"  読了: 推薦から入れた {c['acquired']}冊のうち {c['read_in_period']}冊（割合 {c['read_ratio']}）")
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"書き出しました: {args.json}")


if __name__ == "__main__":
    main()
