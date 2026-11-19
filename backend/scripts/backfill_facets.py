"""すでに確かめた意味づけに、観点（Facet）を作る（docs/育つ本棚_実装定義_2026-11-19.md 第4部 4.1）。

2026-11-19 の改訂で、推薦の意味の道は観点だけを使うようにした（前の版の意味づけからの件名・検索語は使わない）。
改訂より前に確かめた意味づけには観点がないので、このスクリプトで作る。

  python scripts/backfill_facets.py                 観点のない意味づけを数えるだけ
  python scripts/backfill_facets.py --apply         作る（LLM と Web NDL Authorities を呼ぶ）
  python scripts/backfill_facets.py --user P00-S3   その本棚の意味づけだけ

LLM は環境変数 LLM_MODE に従う（live なら実際の Claude を呼ぶので、件数を確かめてから --apply する）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--user")
    args = ap.parse_args()
    from graph.kg.facets import FacetGenerator
    from graph.kg.sync import get_repository
    from utils.llm_provider import get_llm_client, get_llm_mode

    repo = get_repository()
    ids = repo.meanings_without_facets(args.user)
    print(f"観点のない意味づけ: {len(ids)}件（LLM_MODE={get_llm_mode()}）")
    if not args.apply:
        print("（数えるだけ。作るときは --apply）")
        return
    gen = FacetGenerator(repo, get_llm_client())
    for i, mid in enumerate(ids, start=1):
        try:
            facets = gen.generate(mid)
            print(f"{i}/{len(ids)} {mid}: 観点 {len(facets)}個 {[f['label'] for f in facets]}")
        except Exception as e:  # noqa: BLE001
            print(f"{i}/{len(ids)} {mid}: 作れませんでした（{e}）")


if __name__ == "__main__":
    main()
