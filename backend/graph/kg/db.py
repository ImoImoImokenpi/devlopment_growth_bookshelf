"""知識グラフへの接続。

接続先は環境変数（NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD）で変えられる。
なければ今のアプリと同じ接続先（graph/main_kg/neo4j_driver.py）を使う。

データベース名は呼び出し側が必ず指定する（既定値を持たせない）。
今のアプリの本番データは "neo4j" データベースにあるので、スクリプトとテストは
production=True を付けない限り "neo4j" に書き込めないようにしてある。
"""
from __future__ import annotations

import os

from neo4j import Driver, GraphDatabase

PRODUCTION_DATABASE = "neo4j"


def make_driver() -> Driver:
    from graph.main_kg.neo4j_driver import Neo4jDriver
    uri = os.environ.get("NEO4J_URI", Neo4jDriver.URI)
    user = os.environ.get("NEO4J_USER", Neo4jDriver.AUTH[0])
    password = os.environ.get("NEO4J_PASSWORD", Neo4jDriver.AUTH[1])
    # Neo4j の「そのプロパティ・関係はまだない」などの知らせ（警告）は出さない。推薦がまだ1件もないときなど、
    # 正常な読み込みでもターミナルが埋まってしまうため。調べるときは KG_NEO4J_NOTIFICATIONS=1 で出す
    if os.environ.get("KG_NEO4J_NOTIFICATIONS", "0").strip().lower() in ("1", "true", "on"):
        return GraphDatabase.driver(uri, auth=(user, password))
    return GraphDatabase.driver(uri, auth=(user, password), notifications_min_severity="OFF")


def check_database(name: str, production: bool = False) -> str:
    if not name:
        raise ValueError("データベース名を指定してください")
    if name == PRODUCTION_DATABASE and not production:
        raise ValueError('本番のデータベース "neo4j" に書き込むときは production=True（--production）を付けてください')
    if name == "system":
        raise ValueError("system データベースには書き込みません")
    return name
