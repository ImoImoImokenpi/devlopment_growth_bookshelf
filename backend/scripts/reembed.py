"""保存してある埋め込み（Subject・Theme のラベル）を、指定したモデルで計算し直す。

モデルごとにプロパティを分けて持つ（embedding_minilm・embedding_ruri130m・embedding_ruri310m。graph/kg/embedding.py）。
指定したモデルのプロパティだけを書き、ほかのモデルの分と前の版の `embedding` は消さない。
埋め込みは手元のモデルで計算する（ラベルを外部に送らない）。テーマの統合の比較なので接頭辞は付けない（purpose = semantic）。

  python scripts/reembed.py --model cl-nagoya/ruri-v3-130m            数えるだけ
  python scripts/reembed.py --model cl-nagoya/ruri-v3-130m --apply    計算して書く
  --database bookshelf   書き込む知識グラフ（既定は環境変数 KG_DATABASE）。本番の neo4j は --production も要る
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BATCH = 64


def reembed(repo, embedder, *, apply: bool = True, log=print) -> dict:
    """件名とテーマのラベルを embedder のモデルで計算し、そのモデルのプロパティに書く。数を返す。"""
    from graph.kg.embedding import embedding_prop, encode

    model = embedder.model_name
    subjects = [s for s in repo.subjects(model) if s["label"]]
    themes = [t for t in repo.all_themes() if t["label"]]
    log(f"モデル {model} → プロパティ {embedding_prop(model)}: 件名 {len(subjects)}・テーマ {len(themes)}")
    if apply:
        for i in range(0, len(subjects), BATCH):
            part = subjects[i:i + BATCH]
            vecs = encode(embedder, [s["label"] for s in part], "semantic")
            repo.set_subject_embeddings([{"key": s["key"], "embedding": v} for s, v in zip(part, vecs)], model)
        for i in range(0, len(themes), BATCH):
            part = themes[i:i + BATCH]
            vecs = encode(embedder, [t["label"] for t in part], "semantic")
            repo.set_theme_embeddings([{"id": t["id"], "embedding": v} for t, v in zip(part, vecs)], model)
    return {"model": model, "subjects": len(subjects), "themes": len(themes), "applied": apply}


def main() -> None:
    from graph.kg.embedding import MODELS, get_embedder
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, choices=list(MODELS))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--database")
    ap.add_argument("--production", action="store_true", help='本番の "neo4j" に書くとき')
    args = ap.parse_args()
    from graph.kg.db import make_driver
    from graph.kg.repository import KnowledgeGraphRepository
    from graph.kg.sync import kg_database

    db = args.database or kg_database()
    repo = KnowledgeGraphRepository(make_driver(), db, production=args.production, embedding_model=args.model)
    print(f"知識グラフ: {db}")
    reembed(repo, get_embedder(args.model), apply=args.apply)
    if not args.apply:
        print("（数えるだけ。書くときは --apply）")


if __name__ == "__main__":
    main()
