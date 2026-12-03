"""推薦の評価で追加して見るもの（docs/system_definition.md 第4部 改訂版 4.8）を集計する。

  python scripts/recommendation_metrics.py                 実験を始めた利用者は開始より後の記録だけ
  python scripts/recommendation_metrics.py --practice      練習の記録も含める
  python scripts/recommendation_metrics.py --json out.json 結果を JSON にも書き出す

条件（proposed / baseline）ごとに:
  推薦の件数       1回あたりの推薦数（0件の回も数える。RecommendationRun）
  落ちた理由の内訳 段階C の検証で捨てた推薦の、落ちた検証ごとの数（RecommendationRejection）
  経路の種類       通った推薦のうち、意味の経路（件名・検索語）を含むものの割合（Recommendation.paths）
  link_type の内訳 content と bibliographic の数
  理由の出どころ   reason_source（llm: LLM のつなぎ / template: テンプレート）の数。link_type との組み合わせも
  読了             推薦から入れた本（acquired_via = recommendation）のうち、実験期間中に read になったもの（read_status_log）
条件をまたいで:
  書誌的な距離     推薦本が起点の本と同じ著者・同じ NDC である割合
  条件間の重なり   同じ batch（同じ時点の4条件）で proposed と同じ本を出した割合
  照合の通過率     意味の道だけで来た候補のうち、第1段・第2段を通った割合（条件ごと）
  重みの感度分析   ②以前の手で決めた重み・③RRF の上位と選ばれた3冊の、①等しい重みとの Jaccard・Kendall τ の平均
                   （テーマの網羅を外したときの3冊との Jaccard も）
  テーマの網羅     1回の推薦で使われたテーマの数と、確かめた意味づけのテーマのうち推薦に出た割合（条件ごと）
  本1冊あたりの往復数 最大・最小・平均・ばらつき（第5部 5.6）
読むだけで、何も書き換えない。第三者判定用の CSV は scripts/export_judgement_csv.py。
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
        "link_type": Counter(), "reason_source": Counter(), "source_by_link": Counter(), "acquired": 0, "read_in_period": 0, "read_ratio": None})
    cond_of: dict[str, str] = {}
    for r in runs:
        if not in_period(r["user_id"], r["created_at"]):
            continue
        c = out[r["condition"] or "unknown"]
        c["runs"] += 1
        c["recommendations"] += r["recommendations"]
        c["runs_with_zero"] += r["recommendations"] == 0
        if r.get("shown", True):   # 推薦から入れた本は見せた推薦だけ（裏の条件は本棚に置かない）
            cond_of[r["user_id"]] = r["condition"] or "unknown"
    for x in rejections:
        if in_period(x["user_id"], x["created_at"]):
            out[x["condition"] or "unknown"]["rejections"][x["check"]] += 1
    passed = Counter()
    for r in recs:
        if not in_period(r["user_id"], r["created_at"]):
            continue
        c = out[r["condition"] or "unknown"]
        if r.get("shown", True):
            cond_of.setdefault(r["user_id"], r["condition"] or "unknown")
        passed[r["condition"] or "unknown"] += 1
        try:
            paths = json.loads(r.get("paths") or "[]")
        except ValueError:
            paths = []
        if any(p.get("kind") == "meaning" for p in paths):
            c["with_meaning_path"] += 1
        c["link_type"][r.get("link_type") or "unknown"] += 1
        src = r.get("reason_source") or "unknown"   # 2026-12-02 より前の推薦は unknown（すべて LLM が書いた）
        c["reason_source"][src] += 1
        c["source_by_link"][f"{r.get('link_type') or 'unknown'}/{src}"] += 1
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
        c["reason_source"] = dict(c["reason_source"])
        c["source_by_link"] = dict(c["source_by_link"])
    return dict(out)


def bibliographic_distance(recs: list[dict]) -> dict:
    """条件ごとの書誌的な距離: 推薦本が起点の本と同じ著者・同じ NDC である割合（4.8）。
    recs: [{condition, same_author, same_ndc}]"""
    by: dict[str, list[dict]] = defaultdict(list)
    for r in recs:
        by[r["condition"] or "unknown"].append(r)
    return {c: {"n": len(rs),
                "same_author_ratio": round(sum(1 for r in rs if r["same_author"]) / len(rs), 3),
                "same_ndc_ratio": round(sum(1 for r in rs if r["same_ndc"]) / len(rs), 3)}
            for c, rs in by.items() if rs}


def condition_overlap(recs: list[dict]) -> dict:
    """条件間の重なり: 同じ batch（同じ時点の4条件）で、proposed の推薦と同じ本を出した割合（4.8）。
    recs: [{condition, batch_id, isbn}]。batch ごとに |proposed ∩ その条件| / |proposed| を出し、平均する。"""
    batches: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for r in recs:
        if r.get("batch_id"):
            batches[r["batch_id"]][r["condition"]].add(r["isbn"])
    ratios: dict[str, list[float]] = defaultdict(list)
    for conds in batches.values():
        prop = conds.get("proposed")
        if not prop:
            continue
        for c, isbns in conds.items():
            if c != "proposed":
                ratios[c].append(len(prop & isbns) / len(prop))
        for c in ("baseline", "no_facets", "no_content_check"):
            if c not in conds:
                ratios[c].append(0.0)
    return {c: {"batches": len(v), "mean_overlap": round(sum(v) / len(v), 3)} for c, v in ratios.items() if v}


def turn_spread(clusters: list[dict]) -> dict:
    """本1冊あたりの往復数の最大・最小・ばらつき（第5部 5.6・第6部 6.4）。
    clusters: [{session_id, isbns, turns}]（skipped を除いたまとまり）。本の往復数は、その本を含むまとまりの往復数の和。"""
    import statistics
    per_book: dict[tuple, int] = defaultdict(int)
    for c in clusters:
        for i in c["isbns"]:
            per_book[(c["session_id"], i)] += c["turns"] or 0
    v = list(per_book.values())
    if not v:
        return {"books": 0}
    return {"books": len(v), "max": max(v), "min": min(v), "mean": round(sum(v) / len(v), 3),
            "stdev": round(statistics.pstdev(v), 3)}


def match_pass_rates(runs: list[dict]) -> dict:
    """照合の通過率（4.8）: 条件ごとに、意味の道だけで来た候補のうち第1段・第2段を通った割合。
    runs: [{condition, trace（JSON の文字列か dict）}]。trace の match（graph/kg/recommender.py の match）を足し合わせる。"""
    acc: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        t = r.get("trace")
        t = json.loads(t) if isinstance(t, str) else (t or {})
        m = t.get("match") or {}
        if "meaning_only" not in m:
            continue
        c = acc[r["condition"] or "unknown"]
        for k in ("meaning_only", "stage1_pass", "stage2_judged", "stage2_pass"):
            c[k] += m.get(k, 0)
    out = {}
    for cond, c in acc.items():
        n = c["meaning_only"]
        out[cond] = {**dict(c), "stage1_rate": round(c["stage1_pass"] / n, 3) if n else None,
                     "stage2_rate": round(c["stage2_pass"] / c["stage1_pass"], 3) if c["stage1_pass"] else None}
    return out


def sensitivity_summary(runs: list[dict]) -> dict:
    """重みの感度分析（4.8）: 推薦の回ごとの trace.sensitivity から、①等しい重みとの Jaccard・Kendall τ の平均
    （②legacy・③rrf・④missing_dropped（欠損を平均から除く）・網羅を外したとき）。"""
    acc: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for r in runs:
        t = r.get("trace")
        t = json.loads(t) if isinstance(t, str) else (t or {})
        for name in ("legacy", "rrf", "missing_dropped", "no_theme_coverage", "no_meaning_priority"):
            v = (t.get("sensitivity") or {}).get(name)
            if not v:
                continue
            for k in ("jaccard_top", "kendall_tau_top", "jaccard_picked"):
                if v.get(k) is not None:
                    acc[name][k].append(v[k])
    return {name: {k: round(sum(v) / len(v), 3) for k, v in d.items() if v} | {"runs": max(len(v) for v in d.values())}
            for name, d in acc.items() if d}


def theme_coverage(runs: list[dict]) -> dict:
    """テーマの網羅（4.4.2）: 条件ごとに、1回の推薦で使われたテーマの数（平均・最小・最大）と、
    確かめた意味づけのテーマ（trace.theme_keys）のうち推薦に出た割合の平均。推薦が0冊の回は数えない。
    runs: [{condition, trace}]。使われたテーマは trace.chosen の theme_key。"""
    acc: dict[str, dict[str, list]] = defaultdict(lambda: {"used": [], "ratio": []})
    for r in runs:
        t = r.get("trace")
        t = json.loads(t) if isinstance(t, str) else (t or {})
        chosen = t.get("chosen") or []
        if not chosen:
            continue
        used = {c.get("theme_key") for c in chosen if c.get("theme_key")}
        a = acc[r["condition"] or "unknown"]
        a["used"].append(len(used))
        total = set(t.get("theme_keys") or [])
        if total:
            a["ratio"].append(len(used & total) / len(total))
    return {c: {"runs": len(a["used"]), "themes_used_mean": round(sum(a["used"]) / len(a["used"]), 3),
                "themes_used_min": min(a["used"]), "themes_used_max": max(a["used"]),
                "covered_ratio_mean": round(sum(a["ratio"]) / len(a["ratio"]), 3) if a["ratio"] else None}
            for c, a in acc.items() if a["used"]}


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
               coalesce(x.shown, true) AS shown, x.trace AS trace,
               COUNT { (:Recommendation)-[:IN_RUN]->(x) } AS recommendations
        """, read=True)
    recs = repo._run(
        """
        MATCH (u:User)<-[:FOR_USER]-(r:Recommendation)-[:RECOMMENDS]->(b:Book)
        OPTIONAL MATCH (r)-[:ANCHORED_AT]->(a:Book)
        RETURN u.id AS user_id, r.condition AS condition, r.created_at AS created_at,
               r.link_type AS link_type, r.reason_source AS reason_source, r.paths AS paths,
               coalesce(r.shown, true) AS shown,
               r.batch_id AS batch_id, b.isbn AS isbn,
               a IS NOT NULL AND EXISTS { (a)-[:WRITTEN_BY]->(:Person)<-[:WRITTEN_BY]-(b) } AS same_author,
               a IS NOT NULL AND EXISTS { (a)-[:CLASSIFIED_AS]->(:NDC)<-[:CLASSIFIED_AS]-(b) } AS same_ndc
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


def collect_clusters(starts: dict) -> list[dict]:
    """問いかけたまとまり（skipped を除く）。実験を始めた利用者は、開始より後の対話だけ。"""
    from graph.kg.sync import get_repository
    rows = get_repository()._run(
        """
        MATCH (u:User)<-[:HELD_BY]-(s:Session)-[:TARGETS]->(t:Cue) WHERE t.status <> 'skipped'
        RETURN u.id AS user_id, s.id AS session_id, s.started_at AS started_at, t.isbns AS isbns, t.turns AS turns
        """, read=True)
    out = []
    for r in rows:
        st = starts.get(r["user_id"])
        if st is None or _utc(r["started_at"]) >= _utc(st):
            out.append(r)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--practice", action="store_true", help="練習の記録（実験開始より前）も含める")
    ap.add_argument("--json", help="結果を書き出す JSON のパス")
    args = ap.parse_args()
    runs, recs, rejections, acquired, logs, starts = collect(args.practice)
    result = summarize(runs, recs, rejections, acquired, logs, starts)

    def in_period(r):
        st = starts.get(r["user_id"])
        return st is None or (r["created_at"] is not None and _utc(r["created_at"]) >= _utc(st))

    period_recs = [r for r in recs if in_period(r)]
    extra = {"bibliographic_distance": bibliographic_distance(period_recs),
             "condition_overlap": condition_overlap(period_recs),
             "turns_per_book": turn_spread(collect_clusters(starts)),
             "match_pass_rates": match_pass_rates([r for r in runs if in_period(r)]),
             "sensitivity": sensitivity_summary([r for r in runs if in_period(r)]),
             "theme_coverage": theme_coverage([r for r in runs if in_period(r)])}
    for cond, c in sorted(result.items()):
        print(f"== {cond}")
        print(f"  推薦の件数: {c['runs']}回 / {c['recommendations']}冊（1回あたり {c['recommendations_per_run']}、"
              f"0件の回 {c['runs_with_zero']}）")
        print(f"  落ちた理由: {c['rejections'] or 'なし'}")
        print(f"  意味の経路を含む推薦: {c['with_meaning_path']}冊（割合 {c['meaning_path_ratio']}）")
        print(f"  link_type: {c['link_type'] or 'なし'}")
        print(f"  理由の出どころ: {c['reason_source'] or 'なし'}（link_type/出どころ: {c['source_by_link'] or 'なし'}）")
        print(f"  読了: 推薦から入れた {c['acquired']}冊のうち {c['read_in_period']}冊（割合 {c['read_ratio']}）")
    print(f"== 書誌的な距離（同じ著者・同じ NDC の割合）: {extra['bibliographic_distance']}")
    print(f"== 条件間の重なり（proposed と同じ本の割合）: {extra['condition_overlap']}")
    print(f"== 本1冊あたりの往復数: {extra['turns_per_book']}")
    print(f"== 照合の通過率: {extra['match_pass_rates']}")
    print(f"== 重みの感度分析（①等しい重みとの一致）: {extra['sensitivity']}")
    print(f"== テーマの網羅（使われたテーマの数・推薦に出たテーマの割合）: {extra['theme_coverage']}")
    if args.json:
        Path(args.json).write_text(json.dumps({"by_condition": result, **extra}, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"書き出しました: {args.json}")


if __name__ == "__main__":
    main()
