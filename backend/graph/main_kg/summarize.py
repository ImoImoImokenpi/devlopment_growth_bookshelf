"""本の概要（BookSummary）を作る。全参加者で共有する層で、LLMが作ったものとして持ち主の意味づけとは分けて持つ。

  (:BookSummary {isbn, summary, keywords, insufficient, model, createdAt, source, sourceUrls})-[:SUMMARIZES]->(:Book)

作り方（1冊ずつ）:
  1. 内容紹介文（RegisteredBook / Book の description）を使う。短ければ書誌API（openBD → Google Books）で補う
     （見つかったら RegisteredBook.description と Book.description にも保存する）
  2. 紹介文が MIN_DESCRIPTION 字以上あれば、LLMに紹介文だけからまとめさせる（約80字＋キーワード3〜5個）
  3. 紹介文が足りない・宣伝だけなら、ウェブ検索（Claude の web search）で出版社・書店の紹介ページを探してまとめる
     （source="web_search"、読んだページの URL を sourceUrls に残す）
  4. それでも内容が確かめられなければ insufficient=true（情報なし）として残す

本棚に本が加わったとき（おすすめ・手もとから並べたとき・別の本棚から移したとき）に、
schedule_summaries でバックグラウンドで作る。すでに概要がある本は作り直さない。
LLM_MODE=live のときだけ作る（mock / off では何もしない）。
まとめて作る・作り直すときは scripts/summarize_books.py。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from graph.main_kg.book_features import ndc_label
from graph.main_kg.neo4j_driver import get_session

logger = logging.getLogger(__name__)

MIN_DESCRIPTION = 20   # これより短い紹介文では、紹介文からは概要を作らない
WEB_MAX_SEARCHES = 3

RULES = """あなたは図書館の司書です。渡された本の書誌情報だけを使って、本の概要とキーワードを作ります。

きまり:
- summary: 本の内容を、日本語80字程度で1〜2文にまとめる。渡された内容紹介文に書かれていることだけを使う。
  書かれていないこと（あらすじの先・結末・評価・あなたが知っている情報）は足さない。
  宣伝の言葉（「話題の」「待望の」「必読」など）は使わない。
- keywords: 内容を表す言葉を3〜5個（ジャンル・テーマ・題材・舞台・読み味など。2〜12字程度の名詞）。
  著者名・書名・出版社名は入れない。
- insufficient: 内容紹介文が短すぎる・宣伝だけ・内容が読み取れない場合は true にし、summary は空文字、
  keywords は空の配列にする。まとめられたら false。

出力のきまり:
- 次の形のJSONだけを出力する。 {"summary": "概要", "keywords": ["言葉"], "insufficient": false}"""

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "keywords": {"type": "array", "items": {"type": "string"}},
        "insufficient": {"type": "boolean"},
    },
    "required": ["summary", "keywords", "insufficient"],
    "additionalProperties": False,
}

WEB_RULES = """あなたは図書館の司書です。指定された本（ISBNで特定）について、ウェブ検索で
出版社・書店・図書館などの紹介ページを探し、その本の内容紹介を確かめてから、概要とキーワードを作ります。

きまり:
- 必ずウェブ検索で、ISBN か書名＋著者名でその本のページを探す。別の本・別の版のページと取り違えない。
- summary: 読んだページに書かれている内容だけを使い、日本語80字程度で1〜2文にまとめる。
  あなたが覚えている知識・推測・結末は足さない。受賞歴や宣伝の言葉は入れない。
- keywords: 内容を表す言葉を3〜5個（ジャンル・テーマ・題材・舞台・読み味など）。著者名・書名・出版社名は入れない。
- sources: まとめに使ったページのURL（1〜3件）。
- insufficient: その本の内容が書かれたページが見つからなければ true にし、summary は空文字、keywords と sources は空にする。

出力のきまり:
- 最後に次の形のJSONだけを出力する。 {"summary": "概要", "keywords": ["言葉"], "sources": ["URL"], "insufficient": false}"""


# ============================================================
# 読み込み・保存
# ============================================================

_BOOK_QUERY = """
MATCH (b:Book) {where}
OPTIONAL MATCH (b)<-[:SUMMARIZES]-(x:BookSummary)
OPTIONAL MATCH (b)-[:CLASSIFIED_AS]->(n:NDC)
WITH b, head(collect(n.code)) AS ndc, count(x) > 0 AS has_summary
RETURN b.isbn AS isbn, b.title AS title, b.description AS description,
       COLLECT {{ MATCH (b)-[w:WRITTEN_BY]->(a:Author)
                 RETURN a.name + CASE coalesce(w.role, 'author')
                     WHEN 'translator' THEN '（訳）' WHEN 'editor' THEN '（編）' ELSE '' END
                 ORDER BY coalesce(w.order, 999), a.name }} AS authors,
       ndc, has_summary
ORDER BY b.title
"""


def load_books(isbns: list[str] | None = None) -> list[dict]:
    """概要づくりの材料（書名・著者・分類・紹介文）。isbns を省くと知識グラフの全部の本。"""
    from database import SessionLocal
    from models import RegisteredBook

    where = "WHERE b.isbn IN $isbns" if isbns is not None else ""
    with get_session() as s:
        rows = [dict(r) for r in s.run(_BOOK_QUERY.format(where=where), isbns=isbns or [])]
    with SessionLocal() as db:
        q = db.query(RegisteredBook)
        if isbns is not None:
            q = q.filter(RegisteredBook.isbn.in_(isbns))
        reg = {r.isbn: r.description for r in q}
    for r in rows:
        r["description"] = (r["description"] or reg.get(r["isbn"]) or "").strip()
        r["description_source"] = "bibliographic" if r["description"] else None
    return rows


async def fill_descriptions(books: list[dict]) -> int:
    """内容紹介文が短い本を、openBD → Google Books で探して補う（すでに使っている書誌API）。
    共有の HTTP クライアント（routers/search.py の lifespan）が動いている前提。"""
    from routers.search import fetch_google_description, fetch_openbd_descriptions

    missing = [b for b in books if len(b["description"]) < MIN_DESCRIPTION]
    if not missing:
        return 0
    found = 0
    openbd = await fetch_openbd_descriptions([b["isbn"] for b in missing])
    for b in missing:
        text = (openbd.get(b["isbn"]) or "").strip()
        source = "openbd"
        if len(text) < MIN_DESCRIPTION:
            text = ((await fetch_google_description(b["isbn"])) or "").strip()
            source = "google_books"
        if len(text) >= MIN_DESCRIPTION:
            b["description"], b["description_source"] = text, source
            found += 1
    return found


def save_description(b: dict) -> None:
    """書誌APIで見つけた紹介文を、紹介文のない登録データと Book に残す。"""
    from database import SessionLocal
    from models import RegisteredBook

    with SessionLocal() as db:
        rb = db.query(RegisteredBook).filter(RegisteredBook.isbn == b["isbn"]).first()
        if rb and not (rb.description or "").strip():
            rb.description = b["description"]
            db.commit()
    with get_session() as s:
        s.run("MATCH (b:Book {isbn: $isbn}) WHERE coalesce(b.description, '') = '' SET b.description = $d",
              isbn=b["isbn"], d=b["description"])


def save_summary(isbn: str, data: dict, model: str | None, source: str, urls: list[str] | None = None) -> bool:
    """概要を保存する（前の概要は置き換える）。まとめられたら True。"""
    keywords = [str(k).strip() for k in data.get("keywords") or [] if str(k).strip()][:5]
    ok = not data.get("insufficient") and bool((data.get("summary") or "").strip())
    with get_session() as s:
        s.run(
            """
            MATCH (b:Book {isbn: $isbn})
            OPTIONAL MATCH (b)<-[:SUMMARIZES]-(old:BookSummary)
            DETACH DELETE old
            WITH DISTINCT b
            CREATE (x:BookSummary {
                isbn: $isbn, summary: $summary, keywords: $keywords, insufficient: $insufficient,
                model: $model, createdAt: datetime(), source: $source, sourceUrls: $urls
            })-[:SUMMARIZES]->(b)
            """,
            isbn=isbn, summary=data["summary"].strip() if ok else "",
            keywords=keywords if ok else [], insufficient=not ok,
            model=model, source=source if ok else "none", urls=(urls or []) if ok else [],
        )
    return ok


# ============================================================
# LLM
# ============================================================

def prompt(b: dict) -> str:
    lines = [f"# 書名\n{b['title']}"]
    if b["authors"]:
        lines.append("# 著者\n" + "、".join(b["authors"]))
    if ndc_label(b["ndc"]):
        lines.append(f"# 分類\n{ndc_label(b['ndc'])}（NDC {b['ndc']}）")
    lines.append(f"# 内容紹介文\n{b['description'][:600]}")
    return "\n\n".join(lines) + "\n\nこの本の概要とキーワードを作ってください。"


def web_prompt(b: dict) -> str:
    lines = [f"# ISBN\n{b['isbn']}", f"# 書名\n{b['title']}"]
    if b["authors"]:
        lines.append("# 著者\n" + "、".join(b["authors"]))
    if b["description"]:
        lines.append(f"# 書誌APIにあった紹介文（宣伝の言葉だけで、内容が分からなかった）\n{b['description'][:200]}")
    return "\n\n".join(lines) + "\n\nこの本の内容をウェブで確かめて、概要とキーワードを作ってください。"


def _parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", flags=re.S)
    try:
        return json.loads(m.group(0)) if m else {"insufficient": True}
    except json.JSONDecodeError:
        return {"insufficient": True}


def summary_from_description(b: dict) -> tuple[dict, str | None]:
    """紹介文からまとめる。戻り値は (結果のJSON, モデル名)。"""
    from utils.llm_provider import get_llm_client
    llm = get_llm_client()
    raw = llm.chat([RULES], [{"role": "user", "content": prompt(b)}], max_tokens=400, json_schema=SCHEMA)
    return _parse_json(raw), getattr(llm, "MODEL", None)


def summary_from_web(b: dict) -> tuple[dict, list[str], str]:
    """ウェブ検索で紹介ページを探してまとめる。戻り値は (結果のJSON, 使ったページのURL, モデル名)。"""
    from utils.claude_client import FALLBACK_BETA, THINKING_HEADROOM_TOKENS, ClaudeClient
    cc = ClaudeClient.get_instance()
    client, model = cc._get_client(), cc.MODEL
    messages = [{"role": "user", "content": web_prompt(b)}]
    for _ in range(4):  # pause_turn（検索の途中で止まった）なら続きを頼む
        response = client.beta.messages.create(
            model=model,
            max_tokens=1000 + THINKING_HEADROOM_TOKENS,
            system=WEB_RULES,
            output_config={"effort": "low"},
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": WEB_MAX_SEARCHES}],
            betas=[FALLBACK_BETA],
            fallbacks="default",
            messages=messages,
        )
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})
    if response.stop_reason == "refusal":
        return {"insufficient": True}, [], model
    data = _parse_json("".join(blk.text for blk in response.content if blk.type == "text"))
    urls = [u for u in data.get("sources") or [] if isinstance(u, str) and u.startswith("http")][:3]
    if not urls:  # 確かめたページを示せないまとめは使わない
        data = {"insufficient": True}
    return data, urls, model


# ============================================================
# 本棚に本が加わったとき
# ============================================================

_in_progress: set[str] = set()


async def summarize_book(isbn: str, use_web: bool = True) -> str:
    """1冊の概要を作る（すでにあれば何もしない）。
    戻り値: exists / skipped（LLM_MODE が live でない）/ description / web_search / insufficient / error"""
    from utils.llm_provider import get_llm_mode

    if get_llm_mode() != "live":
        return "skipped"
    if isbn in _in_progress:
        return "exists"
    _in_progress.add(isbn)
    try:
        books = await asyncio.to_thread(load_books, [isbn])
        if not books:
            return "error"
        b = books[0]
        if b["has_summary"]:
            return "exists"
        await fill_descriptions([b])
        if b["description_source"] in ("openbd", "google_books"):
            await asyncio.to_thread(save_description, b)
        if len(b["description"]) >= MIN_DESCRIPTION:
            data, model = await asyncio.to_thread(summary_from_description, b)
            if await asyncio.to_thread(save_summary, isbn, data, model, b["description_source"]):
                return "description"
        if use_web:
            data, urls, model = await asyncio.to_thread(summary_from_web, b)
            if await asyncio.to_thread(save_summary, isbn, data, model, "web_search", urls):
                return "web_search"
        await asyncio.to_thread(save_summary, isbn, {"insufficient": True}, None, "none")
        return "insufficient"
    except Exception as e:
        logger.warning("本の概要を作れませんでした isbn=%s: %s", isbn, e)
        return "error"
    finally:
        _in_progress.discard(isbn)


async def summarize_books(isbns: list[str]) -> None:
    for isbn in isbns:
        result = await summarize_book(isbn)
        logger.info("本の概要 isbn=%s: %s", isbn, result)


def schedule_summaries(background_tasks, isbns: list[str]) -> None:
    """本棚に加わった本の概要を、応答を返したあとに作る（FastAPI の BackgroundTasks）。"""
    isbns = [i for i in dict.fromkeys(isbns) if i]
    if isbns:
        background_tasks.add_task(summarize_books, isbns)
