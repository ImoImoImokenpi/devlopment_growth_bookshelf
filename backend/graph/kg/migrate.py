"""知識グラフの制約とインデックス（すべて IF NOT EXISTS なので何度流してもよい）。

使うのは scripts/kg_migrate.py とテスト。制約名・インデックス名は kg_ で始める
（今のアプリの制約: 接頭辞なし・dl_・rc_・pa_ とぶつからないように）。
"""
from __future__ import annotations

import time

# 「一意」とされたものすべて
UNIQUE = [
    ("Book", "isbn"),
    ("Person", "ndl_auth_id"),
    ("Subject", "ndl_auth_id"),
    ("NDC", "code"),
    ("Series", "id"),
    ("User", "id"),
    ("Shelf", "id"),
    ("Group", "id"),
    ("Session", "id"),
    ("Utterance", "id"),
    ("Meaning", "id"),
    ("Theme", "id"),
    ("Recommendation", "id"),
    ("Term", "text"),
    ("BookDescription", "isbn"),
    ("RecommendationRejection", "id"),
    ("TargetCluster", "id"),
    ("Facet", "id"),
]

NODE_INDEXES = [
    ("Meaning", "status"),
    ("Meaning", "kind"),
    ("Publisher", "ndl_auth_id"),   # 一意ではないが MERGE のキーにする
    ("FitJudgment", "meaning_id"),  # 照合の第2段の判定を（意味づけ・本）で引く
]

REL_INDEXES = [
    ("ADJACENT_TO", "valid_to"),
    ("PLACED_IN", "valid_to"),
    ("IN_GROUP", "valid_to"),
]


def statements() -> list[str]:
    out = [
        f"CREATE CONSTRAINT kg_{label.lower()}_{prop} IF NOT EXISTS "
        f"FOR (n:{label}) REQUIRE n.{prop} IS UNIQUE"
        for label, prop in UNIQUE
    ]
    out += [
        f"CREATE INDEX kg_{label.lower()}_{prop} IF NOT EXISTS FOR (n:{label}) ON (n.{prop})"
        for label, prop in NODE_INDEXES
    ]
    out += [
        f"CREATE INDEX kg_rel_{rel.lower()}_{prop} IF NOT EXISTS FOR ()-[r:{rel}]-() ON (r.{prop})"
        for rel, prop in REL_INDEXES
    ]
    return out


def run_migration(driver, database: str) -> list[str]:
    """制約とインデックスを作り、オンラインになるまで待つ。実行した文を返す。"""
    stmts = statements()
    for stmt in stmts:
        driver.execute_query(stmt, database_=database)
    driver.execute_query("CALL db.awaitIndexes(60)", database_=database)
    return stmts


def ensure_database(driver, name: str, timeout: float = 60.0) -> None:
    """データベースがなければ作り、使えるようになるまで待つ（Enterprise 版の機能）。"""
    if name in ("neo4j", "system"):
        raise ValueError(f"{name} はここでは作りません")
    driver.execute_query(f"CREATE DATABASE `{name}` IF NOT EXISTS", database_="system")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        records, _, _ = driver.execute_query(
            "SHOW DATABASE $name YIELD currentStatus RETURN currentStatus", name=name, database_="system")
        if records and all(r["currentStatus"] == "online" for r in records):
            return
        time.sleep(0.5)
    raise TimeoutError(f"データベース {name} がオンラインになりません")
