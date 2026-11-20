from neo4j import GraphDatabase


class Neo4jDriver:
    URI  = "neo4j://127.0.0.1:7687"
    AUTH = ("neo4j", "yukito1218")

    _instance: "Neo4jDriver | None" = None

    def __init__(self):
        # Neo4j の「そのプロパティ・関係はまだない」などの知らせ（警告）は出さない（graph/kg/db.py と同じ）。
        # 調べるときは KG_NEO4J_NOTIFICATIONS=1
        import os
        if os.environ.get("KG_NEO4J_NOTIFICATIONS", "0").strip().lower() in ("1", "true", "on"):
            self._driver = GraphDatabase.driver(self.URI, auth=self.AUTH)
        else:
            self._driver = GraphDatabase.driver(self.URI, auth=self.AUTH, notifications_min_severity="OFF")

    @classmethod
    def get_instance(cls) -> "Neo4jDriver":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def session(self, database: str | None = None):
        # 試し用の環境では環境変数 APP_NEO4J_DATABASE で別のデータベースに向けられる（既定は "neo4j"）
        import os
        return self._driver.session(database=database or os.environ.get("APP_NEO4J_DATABASE", "neo4j"))


# モジュールレベル互換（既存の呼び出し元を変更なしで動作させる）
def get_session():
    return Neo4jDriver.get_instance().session()
