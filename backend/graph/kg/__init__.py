"""知識グラフ（確定スキーマ）: 書誌層・配置層・意味づけ層・推薦。

  models.py     入出力の型（Pydantic）
  migrate.py    制約とインデックス
  repository.py リポジトリ層（1つの関数で Cypher は1つ）
  config.py     設定ファイル（説明可能度の重み）
  db.py         接続（本番の "neo4j" データベースへの書き込みは明示したときだけ）

スキーマの説明は docs/knowledge_graph_schema.md の「確定スキーマ」。
"""
