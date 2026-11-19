"""【前の版】意味づけの中身から、件名と検索語を作る（docs/system_definition.md 第4部 改訂版 4.1）。
2026-11-19 の改訂で観点（graph/kg/facets.py）に置き換えた。アプリからは呼ばない（clean_terms・lookup_subject は観点が使う）。


意味づけが確かめられた直後に、裏で1回だけ実行する（推薦のときには作らない）:
  1. LLM（設計書 5.6）に、理由の文・テーマのラベル・根拠の発話を渡し、NDLSH の件名の候補（最大3）と検索語（最大5）を作らせる
  2. 件名は Web NDL Authorities で見出し語が完全に一致したものだけ残す
     → (:Meaning)-[:ALIGNED_WITH {source:'llm', confirmed:false}]->(:Subject)
  3. 検索語は2文字以上で、どの意味づけにも出てくる語（本・話など）でないものだけ残す
     → (:Meaning)-[:HAS_TERM {source:'llm', confirmed:false}]->(:Term {text})
  4. システムが推し量った関係なので confirmed = false。推薦の経路には使うが、理由の「」の根拠にはしない
作らないもの: 否定（polarity -1）・no_meaning・期待（basis = expectation）の意味づけ。
意味づけが改められたり取り下げられたりしたら（invalid_at）、その件名と検索語も使わない（推薦の起点は有効な意味づけだけ）。
改めた新しい意味づけは、確かめられたときに作り直す。
"""
from __future__ import annotations

import logging
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel

from .llm_json import call_json

logger = logging.getLogger(__name__)

# 検索語にしない語（どの意味づけにも出てくる・本を探す手がかりにならない）
TERM_STOP = {"本", "話", "作品", "小説", "物語", "一冊", "内容", "感じ", "雰囲気", "印象", "自分", "気持ち", "時期",
             "時代", "テーマ", "ジャンル", "シリーズ", "読書", "好き", "大事", "大切"}

# 設計書 5.6
TERMS_RULES = """あなたは、本棚の持ち主が語った意味づけから、図書館で本を探すための言葉を作る係です。JSON だけを出力します。

# 入力
- 意味づけの理由の文、テーマのラベル、根拠になった持ち主の発話

# 出力
- subjects: 国立国会図書館件名標目表（NDLSH）の件名の候補。見出し語そのものの形で、最大{subjects}個
  （例:「転職」「推理小説」「青年期」「家族」）。当てはまるものがなければ空にする
- terms: 書名・件名・内容紹介で本を探すための検索語。名詞を中心に2文字以上で、最大{terms}個
  （例:「転職」「友情」「旅」「再出発」）

# ルール
- 持ち主の言葉に書かれている中身だけから作る。本の題名や著者名は入れない
- 「本」「話」「作品」のような、どの本にも当てはまる語は入れない

# 出力（JSONのみ）
{{"subjects": ["..."], "terms": ["..."]}}"""

TERMS_SCHEMA = {
    "type": "object",
    "properties": {"subjects": {"type": "array", "items": {"type": "string"}},
                   "terms": {"type": "array", "items": {"type": "string"}}},
    "required": ["subjects", "terms"],
    "additionalProperties": False,
}


class TermsOut(BaseModel):
    subjects: list[str] = []
    terms: list[str] = []


def clean_terms(terms: list[str], limit: int) -> list[str]:
    out = []
    for t in terms:
        w = unicodedata.normalize("NFKC", t or "").strip().strip("「」『』\"'")
        if len(w) < 2 or w in TERM_STOP or w in out:
            continue
        out.append(w)
    return out[:limit]


# ------------------------------------------------------------ Web NDL Authorities
NDLA_SPARQL = "https://id.ndl.go.jp/auth/ndla/sparql"
_ndla_cache: dict[str, dict | None] = {}
_ndla_lock = threading.Lock()
_ndla_last = [0.0]


def lookup_subject(label: str) -> dict | None:
    """NDLSH の見出し語が label と完全に一致する件名 → {id, label}。なければ None。結果は使い回す。"""
    label = unicodedata.normalize("NFKC", label or "").strip()
    if not label or any(c in label for c in '<>"{}|\\^`'):
        return None
    if label in _ndla_cache:
        return _ndla_cache[label]
    import httpx
    with _ndla_lock:   # 問い合わせは1秒以上あける
        wait = 1.0 - (time.time() - _ndla_last[0])
        if wait > 0:
            time.sleep(wait)
        _ndla_last[0] = time.time()
    query = ("SELECT ?s ?l WHERE { ?s <http://www.w3.org/2002/07/owl#sameAs> "
             f"<http://id.ndl.go.jp/auth/ndlsh/{label}> . ?s <http://www.w3.org/2000/01/rdf-schema#label> ?l }} LIMIT 1")
    r = httpx.get(NDLA_SPARQL, params={"query": query, "output": "json"}, timeout=60)
    r.raise_for_status()
    rows = r.json().get("results", {}).get("bindings", [])
    hit = None
    if rows:
        uri, found = rows[0]["s"]["value"], rows[0]["l"]["value"]
        if unicodedata.normalize("NFKC", found).strip() == label:
            hit = {"id": uri.rsplit("/", 1)[-1], "label": found}
    _ndla_cache[label] = hit
    return hit


# ------------------------------------------------------------ 本体
class MeaningTermEnricher:
    def __init__(self, repo, llm, lookup=lookup_subject, settings=None):
        from .config import load_recommend_settings
        self.repo = repo
        self.llm = llm
        self.lookup = lookup
        self.settings = settings or load_recommend_settings()

    @staticmethod
    def wanted(m) -> bool:
        kind = m.kind.value if hasattr(m.kind, "value") else m.kind
        return m.polarity == 1 and kind != "no_meaning" and getattr(m, "basis", "experience") == "experience"

    def enrich(self, meaning_id: str) -> dict:
        """件名と検索語を作って意味づけにつなぐ。戻り値は {subjects: [...], terms: [...]}（つないだもの）。"""
        m = self.repo.get_meaning(meaning_id)
        if not self.wanted(m) or m.invalid_at is not None:
            return {"subjects": [], "terms": []}
        said = [u["text"] for u in self.repo.meaning_utterances(meaning_id)]
        content = "\n".join([
            f"# 理由の文\n{m.reason_text or '（なし）'}",
            f"# テーマのラベル\n{m.theme_label or '（なし）'}",
            "# 根拠になった持ち主の発話\n" + ("\n".join(f"- {t}" for t in said) or "（なし）"),
        ])
        s = self.settings
        # 前の版の設定（2026-11-19 の改訂で観点に置き換え、config から外した）。このモジュールはもうアプリから呼ばない
        n_subjects, n_terms = getattr(s, "subjects_per_meaning", 3), getattr(s, "terms_per_meaning", 5)
        out = call_json(self.llm, [TERMS_RULES.format(subjects=n_subjects, terms=n_terms)],
                        [{"role": "user", "content": content}], TermsOut, json_schema=TERMS_SCHEMA,
                        max_tokens=400, retries=1)
        subjects = []
        for cand in clean_terms(out.subjects, n_subjects):
            try:
                hit = self.lookup(cand)
            except Exception as e:  # noqa: BLE001 - 件名が引けなくても検索語は残す
                logger.info("NDL の件名を引けませんでした %s: %s", cand, e)
                hit = None
            if hit and hit["id"] not in {x["id"] for x in subjects}:
                subjects.append(hit)
        terms = clean_terms(out.terms, n_terms)
        self.repo.attach_inferred_links(meaning_id, subjects, terms)
        return {"subjects": subjects, "terms": terms}


_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="meaning-terms")


def enrich_in_background(enricher: MeaningTermEnricher, meaning_id: str, after=None) -> None:
    """裏で1つずつ作る（LLM と NDL の問い合わせで数秒かかるため、確認の操作を待たせない）。
    after を渡せば、作り終えたあとに呼ぶ（推薦の段階A の先回りの検索。graph/kg/recommender.py の prefetch）。"""
    def run():
        try:
            enricher.enrich(meaning_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("意味づけの件名・検索語を作れませんでした %s: %s", meaning_id, e)
        if after is not None:
            try:
                after()
            except Exception as e:  # noqa: BLE001
                logger.info("先回りの検索ができませんでした %s: %s", meaning_id, e)
    _executor.submit(run)
