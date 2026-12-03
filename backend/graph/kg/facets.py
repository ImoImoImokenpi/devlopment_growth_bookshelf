"""観点（Facet）を作る（docs/育つ本棚_実装定義.md 第4部 4.1）。

意味づけが confirmed になった直後に、裏で1回だけ作る（推薦のときには作らない）。
  材料: 意味づけの理由の文・テーマのラベル・DERIVED_FROM でつながる発話の原文（U1… の ID つき）・
        起点の本の内容紹介（取ってあるものだけ）と件名
  出力（LLM）: 観点を最大 facets_per_meaning 個。label・utterance_ids（必須）・subjects（最大 subjects_per_facet）・
        terms（最大 terms_per_facet）
  捨てる決まり: 本人の発話に根ざさない観点（utterance_ids が空か、入力にない ID だけ）は捨てる。
        件名は Web NDL Authorities で見出し語が完全に一致したものだけ残す。検索語は2文字以上で一般語を除く
  保存: (Meaning)-[:HAS_FACET]->(Facet)-[:ALIGNED_WITH]->(Subject)・-[:HAS_TERM]->(Term)（どれも confirmed: false）。
        作り直すときは前の観点に invalid_at を付ける（repository.attach_facets）
観点は候補探しにだけ使い、理由の根拠と得点には使わない（4 の決まり2）。
前の版の (Meaning)-[:ALIGNED_WITH {source:'llm'}]・(Meaning)-[:HAS_TERM] は作らない（graph/kg/meaning_terms.py は使わない）。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel

from .llm_json import call_json
from .meaning_terms import clean_terms, lookup_subject

logger = logging.getLogger(__name__)

FACET_RULES = """あなたは、本棚の持ち主が語った意味づけから、図書館で本を探すための「観点」を作る係です。JSON だけを出力します。

# 入力
- 意味づけの理由の文、テーマのラベル
- 根拠になった持ち主の発話（U1 などの ID つき）
- 起点の本の内容紹介と件名（持ち主の言葉の意味を補うためだけに使う）

# 出力
- facets: 観点を最大{facets}個。観点ごとに
  - label: 短い言葉（例「生き方を問い直す」「転職の迷い」）
  - utterance_ids: その観点が根ざしている持ち主の発話の ID（必ず1つ以上。入力にある ID だけ）
  - subjects: 国立国会図書館件名標目表（NDLSH）の件名の候補。見出し語そのものの形で、最大{subjects}個（なければ空）
  - terms: 書名・件名で本を探すための検索語。名詞を中心に2文字以上で、最大{terms}個

# ルール
- 観点は、持ち主の発話に書かれている中身に根ざすこと。観点どうしは、なるべく違う側面にする
- 内容紹介は持ち主の言葉の意味を補うためだけに使う。「名作」「話題」「ベストセラー」のような宣伝の言葉を観点にしない
- 本の題名や著者名は入れない。「本」「話」「作品」のような、どの本にも当てはまる語は入れない

# 出力（JSONのみ）
{{"facets": [{{"label": "...", "utterance_ids": ["U1"], "subjects": ["..."], "terms": ["..."]}}]}}"""

FACET_SCHEMA = {
    "type": "object",
    "properties": {"facets": {"type": "array", "items": {
        "type": "object",
        "properties": {"label": {"type": "string"},
                       "utterance_ids": {"type": "array", "items": {"type": "string"}},
                       "subjects": {"type": "array", "items": {"type": "string"}},
                       "terms": {"type": "array", "items": {"type": "string"}}},
        "required": ["label", "utterance_ids", "subjects", "terms"],
        "additionalProperties": False,
    }}},
    "required": ["facets"],
    "additionalProperties": False,
}


class FacetOut(BaseModel):
    label: str
    utterance_ids: list[str] = []
    subjects: list[str] = []
    terms: list[str] = []


class FacetsOut(BaseModel):
    facets: list[FacetOut] = []


class FacetGenerator:
    def __init__(self, repo, llm, lookup=lookup_subject, settings=None):
        from .config import load_recommend_settings
        self.repo = repo
        self.llm = llm
        self.lookup = lookup
        self.s = settings or load_recommend_settings()

    @staticmethod
    def wanted(m) -> bool:
        """観点を作る意味づけ: 肯定で、no_meaning・value でなく、読んだ本を含むもの（推薦の起点になりうるもの。
        basis が mixed でも、experience の本の部分が起点になる。4.0）。"""
        kind = m.kind.value if hasattr(m.kind, "value") else m.kind
        return m.polarity == 1 and kind in ("evocation", "group", "connection") \
            and (getattr(m, "basis", None) or "experience") != "expectation"

    def generate(self, meaning_id: str) -> list[dict]:
        """観点を作って意味づけにつなぐ（前の観点は無効にする）。つないだ観点を返す。"""
        m = self.repo.get_meaning(meaning_id)
        if not self.wanted(m) or m.invalid_at is not None:
            return []
        utts = self.repo.meaning_utterances(meaning_id)
        local = {f"U{i}": u["id"] for i, u in enumerate(utts, start=1)}
        books = self.repo.get_descriptions(list(m.book_isbns)) if m.book_isbns else {}
        book_lines = []
        for isbn in m.book_isbns:
            d = (books.get(isbn) or {}).get("text")
            subjects = [x["label"] for x in self._subjects(isbn)]
            book_lines.append(f"- 件名: {'、'.join(subjects) or '（なし）'}\n  内容紹介: {d or '（なし）'}")
        content = "\n".join([
            f"# 理由の文\n{m.reason_text or '（なし）'}",
            f"# テーマのラベル\n{m.theme_label or '（なし）'}",
            "# 根拠になった持ち主の発話\n" + ("\n".join(f"[{k}] {u['text']}" for k, u in zip(local, utts)) or "（なし）"),
            "# 起点の本\n" + ("\n".join(book_lines) or "（なし）"),
        ])
        s = self.s
        out = call_json(self.llm, [FACET_RULES.format(facets=s.facets_per_meaning, subjects=s.subjects_per_facet,
                                                      terms=s.terms_per_facet)],
                        [{"role": "user", "content": content}], FacetsOut, json_schema=FACET_SCHEMA,
                        max_tokens=900, retries=1)
        facets = []
        for f in out.facets[:s.facets_per_meaning]:
            ids = [local[u] for u in dict.fromkeys(f.utterance_ids) if u in local]
            label = (f.label or "").strip()[:30]
            if not ids or not label:
                logger.info("本人の発話に根ざさない観点を捨てました: %s", f.label)
                continue
            subjects = []
            for cand in clean_terms(f.subjects, s.subjects_per_facet):
                try:
                    hit = self.lookup(cand)
                except Exception as e:  # noqa: BLE001 - 件名が引けなくても検索語は残す
                    logger.info("NDL の件名を引けませんでした %s: %s", cand, e)
                    hit = None
                if hit and hit["id"] not in {x["id"] for x in subjects}:
                    subjects.append(hit)
            terms = clean_terms(f.terms, s.terms_per_facet)
            if not subjects and not terms:
                continue
            facets.append({"label": label, "utterance_ids": ids, "subjects": subjects, "terms": terms})
        self.repo.attach_facets(meaning_id, facets)
        return facets

    def _subjects(self, isbn: str) -> list[dict]:
        try:
            detail = self.repo.get_book_detail(isbn)
        except Exception:  # noqa: BLE001
            return []
        return [{"label": getattr(x, "label", None) or x.get("label")} for x in (getattr(detail, "subjects", None) or [])]


# 観点を作る裏の処理と、推薦の先回り（Recommender.prefetch）の裏の処理は分ける。以前は1つの裏の処理で
# 「観点 → 先回り（数分）→ 次の観点 → …」と動いていたので、あとに確かめた意味づけの観点が推薦に間に合わず、
# 推薦の生成も先回りと同じ NDL の問い合わせを二重に投げていた（4.9 の「先回りの検索」）。
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="facets")
_after_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="prefetch")
_cond = threading.Condition()
_pending: dict[str, int] = {}       # 利用者ごとの、作り終えていない観点の数
_after_state: dict[str, str] = {}   # 利用者ごとの先回り: queued / running / rerun（動いている間に新しい観点ができた）


def generate_in_background(gen: FacetGenerator, meaning_id: str, after=None, user_id: str | None = None) -> None:
    """裏で1つずつ作る（LLM と NDL の問い合わせで数秒かかるため、確認の操作を待たせない）。
    after を渡せば、その利用者の観点をすべて作り終えたあとに1回だけ、別の裏の処理で呼ぶ（推薦の段階A の先回り。
    Recommender.prefetch）。先回りが動いている間に新しい観点ができたら、終わったあとにもう1回呼ぶ。"""
    key = user_id or ""
    with _cond:
        _pending[key] = _pending.get(key, 0) + 1

    def run():
        try:
            gen.generate(meaning_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("観点を作れませんでした %s: %s", meaning_id, e)
        finally:
            with _cond:
                _pending[key] -= 1
                last = _pending[key] <= 0
                if last:
                    _pending.pop(key, None)
                _cond.notify_all()
        if after is not None and last:
            _schedule_after(key, after)
    _executor.submit(run)


def _schedule_after(key: str, after) -> None:
    with _cond:
        state = _after_state.get(key)
        if state in ("queued", "rerun"):
            return                       # これから動く先回りが、新しい観点も読む
        if state == "running":
            _after_state[key] = "rerun"
            return
        _after_state[key] = "queued"
    _after_executor.submit(_run_after, key, after)


def _run_after(key: str, after) -> None:
    while True:
        with _cond:
            _after_state[key] = "running"
        try:
            after()
        except Exception as e:  # noqa: BLE001
            logger.info("先回りの検索ができませんでした %s: %s", key, e)
        with _cond:
            if _after_state.get(key) == "rerun":
                continue
            _after_state.pop(key, None)
            _cond.notify_all()
            return


def busy(user_id: str) -> bool:
    """その利用者の観点の生成か先回りが、まだ終わっていないか。"""
    with _cond:
        return _pending.get(user_id, 0) > 0 or user_id in _after_state


def wait_idle(user_id: str, timeout: float) -> dict:
    """その利用者の観点の生成と先回りが終わるまで待つ（最大 timeout 秒）。推薦の生成の前に呼ぶ:
    最後に確かめた意味づけの観点も推薦に入れ、先回りと同じ問い合わせを二重に投げないため。
    戻り値: {waited: 待った秒数, timed_out: 待ちきれなかったか}。"""
    start = time.monotonic()
    with _cond:
        done = _cond.wait_for(lambda: _pending.get(user_id, 0) <= 0 and user_id not in _after_state,
                              timeout=max(0.0, timeout))
    return {"waited": round(time.monotonic() - start, 2), "timed_out": not done}
