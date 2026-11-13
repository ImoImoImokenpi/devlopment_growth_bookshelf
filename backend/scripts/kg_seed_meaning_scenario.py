"""意味づけの反映のシナリオを手で再現する（docs/meaning_method.md の8章「テストのシナリオ」の1〜7）。

LLM と埋め込みは固定（graph/kg/scenario.py）。シナリオ専用のデータベースを作り直して流し、結果を表示する。
本番の "neo4j"・"bookshelf" には書かない。

使い方（backend/ で）:
    venv/Scripts/python scripts/kg_seed_meaning_scenario.py                 # データベース bookshelfscenario
    venv/Scripts/python scripts/kg_seed_meaning_scenario.py --database xxx
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from graph.kg import scenario as sc  # noqa: E402
from graph.kg.db import check_database, make_driver  # noqa: E402
from graph.kg.meaning_service import MeaningService  # noqa: E402
from graph.kg.migrate import run_migration  # noqa: E402
from graph.kg.models import BookIn, MeaningIn, SubjectIn  # noqa: E402
from graph.kg.repository import KnowledgeGraphRepository  # noqa: E402

PROTECTED = {"neo4j", "system", "bookshelf"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", default="bookshelfscenario")
    args = ap.parse_args()
    db = check_database(args.database)
    if db in PROTECTED:
        ap.error(f"{db} には流せません（シナリオ専用のデータベースを指定してください）")
    B = sc.BOOKS
    name = {v: k for k, v in B.items()}

    with make_driver() as driver:
        driver.execute_query(f"CREATE OR REPLACE DATABASE `{db}` WAIT", database_="system")
        run_migration(driver, db)
        repo = KnowledgeGraphRepository(driver, db)
        svc = MeaningService(repo, sc.ScenarioLLM(), sc.scenario_embedder(), settings=sc.scenario_settings())
        sid = sc.build(repo, svc)
        print(f"{db}: 本棚と既存のテーマ・対話を入れました\n")

        # 1. 抽出
        x = {m["kind"]: m for m in svc.extract(sid)}
        print("1. 抽出")
        for k in ("group", "evocation", "value"):
            print(f"   {k:10} {x[k]['label']} 本={[name[b['isbn']] for b in x[k]['books']]}")
            print(f"              確認の文: {x[k]['text']}")

        # 2. 確認と言い直し
        m1, m2, m3 = x["group"]["meaning_id"], x["evocation"]["meaning_id"], x["value"]["meaning_id"]
        svc.confirm(m1, checks={b["isbn"]: True for b in x["group"]["books"]})
        svc.confirm(m2, checks={B["深夜特急"]: False})
        options = svc.rephrase_options(m2, B["深夜特急"])
        r = svc.resolve(m2, B["深夜特急"], "a", text=sc.REPHRASED, source="option")
        svc.confirm(m3, applies=True)
        utt = driver.execute_query("MATCH (:Meaning {id: $id})-[:DERIVED_FROM]->(u:Utterance {type: 'selection'}) "
                                   "RETURN u.text AS t", id=r["new_meaning"]["meaning_id"], database_=db)[0]
        print("\n2. 確認: M1 は3冊とも当てはまる。M2（深夜特急）のチェックを外して「言葉が少し違う」")
        print(f"   言い直しの候補: {options}")
        print(f"   → 新しい意味づけ「{r['new_meaning']['label']}」{r['new_meaning']['status']}"
              f" / 選んだ文の発話（selection）: {[u['t'] for u in utt]}")
        print(f"   → 元の M2: 深夜特急は {r['meaning']['books'][0]['status']}、無効={r['meaning']['invalid']}")

        # 3. 特に理由はない
        pair = tuple(sorted((B["広辞苑"], B["夜と霧"])))
        before = pair in [(t.isbn_a, t.isbn_b) for t in repo.find_question_targets(sc.USER, limit=20)]
        nm = svc.no_meaning(sid, [B["広辞苑"], B["夜と霧"]])
        after = pair in [(t.isbn_a, t.isbn_b) for t in repo.find_question_targets(sc.USER, limit=20)]
        print(f"\n3. 『広辞苑』と『夜と霧』で「特に理由はない」→ {nm['kind']} {nm['status']}"
              f" / 問いの対象に 前={before} 後={after}")

        # 4〜6. 拡張の提案
        e1 = svc.extension(m1)
        print(f"\n4. M1 の拡張の提案（1回目）: {e1['prompt']}")
        for b in e1["books"]:
            print(f"   {name[b['isbn']]:10} 点数 {b['score']}")
        svc.decide_extension(m1, accepted=[B["旅をする木"]])
        res = {name[r['i']]: r['r'] for r in driver.execute_query(
            "MATCH (:Meaning {id: $id})-[e:EXTENSION_PROPOSED]->(b) RETURN b.isbn AS i, e.result AS r",
            id=m1, database_=db)[0]}
        print(f"\n5. 『旅をする木』だけ選ぶ → M1 の本 {len(repo.get_meaning(m1).book_isbns)} 冊 / 提案の結果 {res}")
        e2 = svc.extension(m1)
        print(f"\n6. 2回目の提案: {[name[b['isbn']] for b in e2['books']]}"
              f"（7つの習慣・ノルウェイの森は出ない）")
        svc.decide_extension(m1, accepted=[])
        print(f"   3回目の提案: {svc.extension(m1)}")

        # 7. 件名と一致するテーマ
        repo.upsert_book(BookIn(isbn=B["旅をする木"], title="旅をする木",
                                subjects=[SubjectIn(label="紀行", ndl_auth_id="ndlsh-kikou")]))
        u = repo.add_utterance(sid, "user", "旅をする木は紀行だね", utterance_id="UT-K")
        m7 = repo.create_meaning(sc.USER, MeaningIn(kind="evocation", book_isbns=[B["旅をする木"]], utterance_ids=[u.id],
                                                    theme_label="紀行", theme_kind="taste", reason_text="紀行"))
        svc.confirm(m7.id, checks={B["旅をする木"]: True})
        m7 = repo.get_meaning(m7.id)
        print(f"\n7. テーマ「紀行」（件名と同じ）→ ALIGNED_WITH {m7.aligned_subjects} / Theme {m7.theme_ids}")

        events = repo.list_events(sc.USER)
        print(f"\n評価のログ: {len(events)} 件（scripts/export_meaning_events.py --database {db} で CSV に）")


if __name__ == "__main__":
    main()
