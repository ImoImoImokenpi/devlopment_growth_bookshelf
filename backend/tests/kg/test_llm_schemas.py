"""LLM に渡す JSON スキーマが、Claude の構造化出力の決まりに合っているか。

決まり: object にはすべて additionalProperties: false を書き、properties はすべて required に入れる。
モックの LLM はスキーマを見ないので、ここで検査しないと実際の Claude で初めて 400 エラーになる
（2026-11-13 に推薦の段階C で起きた）。
"""
import unittest

from graph.kg.meaning_service import EXTRACTION_SCHEMA, LABEL_SCHEMA, REPHRASE_SCHEMA
from graph.kg.meaning_terms import TERMS_SCHEMA
from graph.kg.facets import FACET_SCHEMA
from graph.kg.recommender import FIT_SCHEMA, REASON_SCHEMA
from graph.kg.dialogue_flow import BRIDGE_SCHEMA, TURN_SCHEMA as DIALOGUE_SCHEMA


def problems(schema, path="$"):
    out = []
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            if schema.get("additionalProperties") is not False:
                out.append(f"{path}: additionalProperties: false がない")
            missing = set(schema.get("properties", {})) - set(schema.get("required", []))
            if missing:
                out.append(f"{path}: required にない項目 {sorted(missing)}")
        for k, v in schema.items():
            out += problems(v, f"{path}.{k}")
    elif isinstance(schema, list):
        for i, v in enumerate(schema):
            out += problems(v, f"{path}[{i}]")
    return out


class LlmSchemaTest(unittest.TestCase):
    def test_schemas_follow_structured_output_rules(self):
        for name, schema in [("つなぎの一言", BRIDGE_SCHEMA), ("思い入れのラベル", LABEL_SCHEMA), ("推薦の理由", REASON_SCHEMA), ("照合の判定", FIT_SCHEMA), ("観点", FACET_SCHEMA), ("意味づけの取り出し", EXTRACTION_SCHEMA),
                             ("言い直し", REPHRASE_SCHEMA), ("対話", DIALOGUE_SCHEMA), ("件名・検索語", TERMS_SCHEMA)]:
            with self.subTest(name):
                self.assertEqual(problems(schema), [])
