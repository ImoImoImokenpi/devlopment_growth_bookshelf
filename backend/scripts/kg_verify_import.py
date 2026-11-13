"""確定スキーマの知識グラフに、アプリの書誌と配置が正しく入っているかを確かめる（読むだけ）。

期待値は SQLite（今の本棚・登録した書誌）から独立に計算し、知識グラフは Cypher で直接読む
（リポジトリ層の関数を通さない）。食い違いがあれば終了コード 1。

配置（完全一致を求める）:
  - 有効な PLACED_IN（段・位置）が、SQLite の今の本棚（shelf_index・order_index）と同じ
  - 有効な ADJACENT_TO が、同じ段で位置が1つ違う組と同じ（向きを問わない）・同じ組で2本ない・逆向きがない
  - 所持中（removed_at のない OWNS）が、本棚にある本と同じ
書誌（決まりを満たすか ＋ アプリの書誌との違いを一覧にする）:
  - 本棚の本すべてに Book と WRITTEN_BY か CONTRIBUTED_BY がある・order が 0 から抜けなく並ぶ
  - 同じ名前の Person が2人いない・典拠 ID のない Person の一覧
  - NDL の書誌が入った本の数、アプリの書誌と書名・著者・NDC が違う本（違いは誤りとは限らないので一覧だけ）

使い方（backend/ で）:
    venv/Scripts/python scripts/kg_verify_import.py --all
"""
from __future__ import annotations

import argparse
import os
import sys
import unicodedata
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal  # noqa: E402
from graph.kg.db import make_driver  # noqa: E402
from graph.kg.sync import kg_database  # noqa: E402
from graph.main_kg.book_features import split_creators  # noqa: E402
from models import RegisteredBook, ShelfLayout  # noqa: E402


def norm(s: str | None) -> str:
    return "".join(unicodedata.normalize("NFKC", s or "").split()).replace(".", "").replace(":", "")


class Checker:
    def __init__(self):
        self.errors: list[str] = []
        self.notes: list[str] = []

    def must(self, ok: bool, msg: str):
        if not ok:
            self.errors.append(msg)

    def note(self, msg: str):
        self.notes.append(msg)


def check_placement(c: Checker, q, pid: str, rows) -> None:
    exp_place = {(r.isbn, r.shelf_index, r.order_index) for r in rows}
    cells = {(r.shelf_index, r.order_index): r.isbn for r in rows}
    exp_adj = set()
    for (t, p), i in cells.items():
        j = cells.get((t, p + 1))
        if j and j != i:
            exp_adj.add(frozenset((i, j)))
    got_place = {(r["isbn"], r["tier"], r["pos"]) for r in q(
        "MATCH (b:Book)-[r:PLACED_IN]->(:Shelf {id: $s}) WHERE r.valid_to IS NULL "
        "RETURN b.isbn AS isbn, r.tier AS tier, r.position AS pos", s=pid)}
    adj_rows = q("MATCH (a:Book)-[r:ADJACENT_TO {shelf_id: $s}]->(b:Book) WHERE r.valid_to IS NULL "
                 "RETURN a.isbn AS a, b.isbn AS b", s=pid)
    got_adj = [frozenset((r["a"], r["b"])) for r in adj_rows]
    owned = {r["isbn"] for r in q("MATCH (:User {id: $u})-[o:OWNS]->(b:Book) WHERE o.removed_at IS NULL "
                                  "RETURN b.isbn AS isbn", u=pid)}

    c.must(got_place == exp_place, f"{pid} PLACED_IN が違う: 足りない {sorted(exp_place - got_place)} / "
                                   f"余分 {sorted(got_place - exp_place)}")
    c.must(set(got_adj) == exp_adj, f"{pid} ADJACENT_TO が違う: 足りない {[sorted(x) for x in exp_adj - set(got_adj)]} "
                                    f"/ 余分 {[sorted(x) for x in set(got_adj) - exp_adj]}")
    c.must(len(got_adj) == len(set(got_adj)), f"{pid} 同じ組の ADJACENT_TO が2本ある")
    c.must(all(r["a"] < r["b"] for r in adj_rows), f"{pid} ISBN の大きい方から小さい方への ADJACENT_TO がある")
    c.must(owned == {r.isbn for r in rows}, f"{pid} 所持が違う: 足りない {sorted({r.isbn for r in rows} - owned)} / "
                                            f"余分 {sorted(owned - {r.isbn for r in rows})}")
    print(f"  配置: 本 {len(rows)} 冊 / PLACED_IN {len(got_place)} / ADJACENT_TO {len(got_adj)}"
          f"（期待 {len(exp_adj)}） / 所持 {len(owned)}")


def check_books(c: Checker, q, isbns: list[str], registered: dict) -> None:
    books = {r["isbn"]: r for r in q(
        """
        UNWIND $isbns AS i MATCH (b:Book {isbn: i})
        RETURN b.isbn AS isbn, b.title AS title, b.ndl_bib_id AS bib, b.pages AS pages,
               COLLECT { MATCH (b)-[w:WRITTEN_BY|CONTRIBUTED_BY]->(p:Person)
                         RETURN {name: p.name, key: p.ndl_auth_id, role: coalesce(w.role, 'author'), order: w.order}
                         ORDER BY w.order } AS people,
               head(COLLECT { MATCH (b)-[:CLASSIFIED_AS]->(n:NDC) RETURN n.code }) AS ndc,
               COLLECT { MATCH (b)-[:HAS_SUBJECT]->(s:Subject) RETURN s.label } AS subjects,
               head(COLLECT { MATCH (b)-[r:PART_OF_SERIES]->(s:Series) RETURN s.title + ' ' + toString(r.ordinal) }) AS series
        """, isbns=isbns)}
    missing = [i for i in isbns if i not in books]
    c.must(not missing, f"Book がない本: {missing}")
    with_ndl = [b for b in books.values() if b["bib"]]
    print(f"  書誌: Book {len(books)} 冊（NDL の書誌 {len(with_ndl)}・アプリの書誌 {len(books) - len(with_ndl)}）")
    for i, b in sorted(books.items()):
        people = b["people"]
        c.must(bool(people), f"{i} 著者がいない")
        c.must([p["order"] for p in people] == list(range(len(people))), f"{i} 著者の order が 0 から並んでいない: "
                                                                          f"{[p['order'] for p in people]}")
        c.must(bool(b["title"]), f"{i} 書名が空")
        rb = registered.get(i)
        if rb is None:
            continue
        app_names = [n for n, _ in split_creators(rb.authors or "")]
        if [norm(n) for n in app_names] != [norm(p["name"]) for p in people]:
            c.note(f"{i} 著者がアプリと違う: アプリ {app_names} / 知識グラフ {[p['name'] for p in people]}")
        if norm(rb.title) != norm(b["title"]):
            c.note(f"{i} 書名がアプリと違う: アプリ「{rb.title}」/ 知識グラフ「{b['title']}」")
        if rb.ndc and rb.ndc != b["ndc"]:
            c.note(f"{i} NDC がアプリと違う: アプリ {rb.ndc} / 知識グラフ {b['ndc']}")
    filled = [i for i, b in books.items() if b["ndc"] and registered.get(i) and not registered[i].ndc]
    if filled:
        c.note(f"アプリでは NDC が空で、NDL から NDC が入った本: {len(filled)} 冊")
    series = sorted({b["series"] for b in books.values() if b["series"]})
    print(f"  シリーズ: {series}")
    print(f"  件名のある本: {sum(1 for b in books.values() if b['subjects'])} 冊")


def check_people(c: Checker, q) -> None:
    dup = q("MATCH (p:Person) WITH p.name AS n, collect(p.ndl_auth_id) AS keys WHERE size(keys) > 1 "
            "RETURN n, keys")
    c.must(not dup, f"同じ名前の Person が複数: {[(d['n'], d['keys']) for d in dup]}")
    people = q("MATCH (p:Person) RETURN p.name AS n, p.ndl_auth_id AS k, p.yomi AS y")
    no_auth = [p["n"] for p in people if p["k"].startswith("name:")]
    print(f"  Person: {len(people)} 人（典拠 ID あり {len(people) - len(no_auth)}・なし {len(no_auth)}"
          f"{' ' + str(no_auth) if no_auth else ''}）")
    rev = q("MATCH (a:Book)-[r:ADJACENT_TO]->(b:Book), (b)-[r2:ADJACENT_TO]->(a) RETURN count(*) AS c")[0]["c"]
    c.must(rev == 0, f"逆向きの ADJACENT_TO の組がある: {rev}")
    tz = q("MATCH ()-[r:PLACED_IN]->() WHERE r.valid_from.offsetSeconds <> 0 RETURN count(r) AS c")[0]["c"]
    c.must(tz == 0, f"UTC でない日時がある: {tz}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", default=kg_database())
    ap.add_argument("--participant", action="append", default=[])
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()

    db = SessionLocal()
    c = Checker()
    try:
        layout = defaultdict(list)
        for r in db.query(ShelfLayout).filter(ShelfLayout.period == "present"):
            layout[r.participant_id].append(r)
        pids = list(dict.fromkeys(args.participant + (sorted(layout) if args.all else [])))
        registered = {r.isbn: r for r in db.query(RegisteredBook)}
        with make_driver() as driver:
            def q(query, **params):
                records, _, _ = driver.execute_query(query, params, database_=args.database)
                return [dict(r) for r in records]

            for pid in pids:
                print(f"{pid}:")
                check_placement(c, q, pid, layout.get(pid, []))
            all_isbns = sorted({r.isbn for pid in pids for r in layout.get(pid, [])})
            print("全体:")
            check_books(c, q, all_isbns, registered)
            check_people(c, q)
    finally:
        db.close()

    if c.notes:
        print(f"\nアプリの書誌との違い（誤りとは限らない） {len(c.notes)} 件:")
        for n in c.notes:
            print("  -", n)
    if c.errors:
        print(f"\n食い違い {len(c.errors)} 件:")
        for e in c.errors:
            print("  ✗", e)
        sys.exit(1)
    print("\n配置・所持・書誌の決まりは、すべて SQLite と一致しました")


if __name__ == "__main__":
    main()
