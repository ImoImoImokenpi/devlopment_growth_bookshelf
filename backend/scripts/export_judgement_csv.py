"""第三者判定用の CSV を書き出す（docs/育つ本棚_実装定義.md 第4部 4.8・第6部 6.5）。

推薦1件を1行にし、理由・引用・もとの発話・意味づけ・起点の本・推薦本・内容紹介を並べる。
判定する人に条件が分からないよう、条件名は伏せ、ランダムな順にする。行と条件の対応は別のファイル（キー）に出す。

  python scripts/export_judgement_csv.py --out evaluation_exports/judgement.csv
      → judgement.csv（判定する人に渡す）と judgement_key.csv（研究者だけが持つ）
  --practice  練習の記録（実験開始より前）も含める
  --seed N    並べ替えの乱数の種（同じ種なら同じ順になる）

読むだけで、何も書き換えない。
"""
from __future__ import annotations

import argparse
import csv
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

JUDGE_COLUMNS = ["row_id", "推薦理由", "引用", "もとの発話", "意味づけ", "起点の本", "推薦本", "推薦本の内容紹介",
                 "Q1 引用は本人の話した意味を変えずに使われているか（はい／いいえ）",
                 "Q2 推薦本はその意味づけと本当に関係があるか（はい／いいえ）",
                 "Q3 理由に書かれた本の内容は内容紹介で裏づけられるか（はい／いいえ／内容に触れていない）"]
KEY_COLUMNS = ["row_id", "recommendation_id", "user_id", "condition", "shown", "batch_id", "link_type",
               "reason_source"]


def build_rows(recs: list[dict], seed: int = 0) -> tuple[list[dict], list[dict]]:
    """推薦 → (判定用の行, キーの行)。条件名は判定用の行に入れず、ランダムな順にする。
    recs: [{id, user_id, condition, shown, batch_id, link_type, reason_text, quoted_text, utterances（list）,
            meanings（list）, anchor_title, title, description}]"""
    order = list(recs)
    random.Random(seed).shuffle(order)
    judge, key = [], []
    for n, r in enumerate(order, start=1):
        row_id = f"R{n:04d}"
        judge.append({
            "row_id": row_id, "推薦理由": r.get("reason_text") or "", "引用": r.get("quoted_text") or "",
            "もとの発話": " / ".join(r.get("utterances") or []), "意味づけ": " / ".join(r.get("meanings") or []),
            "起点の本": r.get("anchor_title") or "", "推薦本": r.get("title") or "",
            "推薦本の内容紹介": r.get("description") or "（なし）",
        })
        key.append({"row_id": row_id, "recommendation_id": r["id"], "user_id": r.get("user_id"),
                    "condition": r.get("condition"), "shown": r.get("shown"), "batch_id": r.get("batch_id"),
                    "link_type": r.get("link_type"), "reason_source": r.get("reason_source")})
    return judge, key


def collect(include_practice: bool = False) -> list[dict]:
    from graph.kg.sync import get_repository
    return get_repository()._run(
        """
        MATCH (u:User)<-[:FOR_USER]-(r:Recommendation)-[:RECOMMENDS]->(b:Book)
        WHERE $all OR u.experiment_started_at IS NULL OR r.created_at >= u.experiment_started_at
        OPTIONAL MATCH (r)-[:ANCHORED_AT]->(a:Book)
        RETURN r.id AS id, u.id AS user_id, r.condition AS condition, coalesce(r.shown, true) AS shown,
               r.batch_id AS batch_id, r.link_type AS link_type, r.reason_source AS reason_source,
               r.reason_text AS reason_text,
               r.quoted_text AS quoted_text, a.title AS anchor_title, b.title AS title,
               coalesce(b.description,
                        head(COLLECT { MATCH (d:BookDescription {isbn: b.isbn}) RETURN d.text })) AS description,
               COLLECT { MATCH (r)-[:GROUNDED_IN]->(m:Meaning)
                         RETURN coalesce(m.theme_label, m.reason_text) } AS meanings,
               COLLECT { MATCH (r)-[:GROUNDED_IN]->(:Meaning)-[:DERIVED_FROM]->(x:Utterance)
                         RETURN DISTINCT x.text } AS utterances
        ORDER BY r.created_at
        """,
        {"all": include_practice}, read=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="evaluation_exports/judgement.csv")
    ap.add_argument("--practice", action="store_true")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    judge, key = build_rows(collect(args.practice), args.seed)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    key_path = out.with_name(out.stem + "_key" + out.suffix)
    for path, rows, cols in ((out, judge, JUDGE_COLUMNS), (key_path, key, KEY_COLUMNS)):
        with path.open("w", encoding="utf-8-sig", newline="") as f:   # Excel で開けるよう BOM つき
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
    print(f"{len(judge)}件を書き出しました: {out}（判定用）・{key_path}（条件との対応。研究者だけが持つ）")


if __name__ == "__main__":
    main()
