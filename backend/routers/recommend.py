"""おすすめ API。知識グラフのノードを根拠に、本棚へ本を加える。

1冊を加える流れ（_recommend_one）:
  1. キーワードを集める: 根拠（意味づけ・内容テーマ・本棚の本）の言葉と、
     知識グラフでつながっているノード（本の内容テーマ・著者・ほかの意味づけ）
  2. 外部APIで検索する: Google Books と国立国会図書館（NDL）。持っている本は除く
  3. LLMが候補から最適な1冊を選び、理由と置き場所（どの本の左か右か）を決める
  4. 本棚（SQLite）と知識グラフ（Neo4j）に書き込む

きっかけは2つ。
  - /recommend/concept/{concept_id}: 対話の締めくくりで加わった意味づけから自動で1冊
  - /recommend/request/plan → /recommend/request/item: 対話の中で「本を入れて」と頼まれたとき。
    LLMが知識グラフを見て、1冊ごとの根拠とねらいを決めて（計画）、1冊ずつ加える

選ばれた本は「おすすめで加わった本」として印を付けて残す（graph/recommendation/store.py）。
"""
import asyncio
import logging
import re
import unicodedata

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from graph.dialogue.store import get_shelf_books
from graph.main_kg.neo4j_crud import add_book_with_meaning, save_concept, update_shelf_layout_chain
from graph.recommendation import progress, store
from models import RegisteredBook, ShelfLayout
from participant import resolve_participant_id
from routers.bookshelf import _get_or_create_design, _run_placement_analysis_sync
from routers.dialogue import _book_ids, _label, _llm, _neo4j_guard, _parse_json, _shelf_text
from routers.register import _registration_service, _seed_genre_tag_from_ndc
from routers.search import GOOGLE_BOOKS_API_KEY, GOOGLE_BOOKS_URL, fetch_cover, get_http_client, search_ndl_sru
from shelf_period import PRESENT
from utils.llm_modes import LLMDisabledError
from utils.shelf_geometry import GRID_MAX_COLS, INNER_X, SHELF_MODE, grid_x, spine_x
from utils.shelf_utils import ShelfService
from graph.main_kg.book_features import series_name, volume_number
from graph.main_kg.summarize import schedule_summaries

router = APIRouter(prefix="/recommend", tags=["recommend"])
logger = logging.getLogger(__name__)

MAX_QUERIES = 6
MAX_QUERY_LEN = 25  # これより長い言葉（文のような意味づけなど）は検索に使わない
GOOGLE_PER_QUERY = 8
NDL_PER_QUERY = 5
MAX_CANDIDATES = 20
MAX_REQUEST_BOOKS = 5
SEARCH_TIMEOUT = httpx.Timeout(connect=5.0, read=12.0, write=5.0, pool=5.0)

# ============================================================
# 1. キーワードを集める
# ============================================================

# 並べ方・置き場所の言葉（「好きな順に左から並べる」「内容ごとに段を分けた」など）。
# 持ち主にとって大事な意味づけだが、書誌検索の言葉にすると関係のない本しか見つからない。
ARRANGEMENT_WORDS = re.compile(r"(段|左|右|並べ|並び|隣|順に|順番|分け|まとめ|端|棚|位置|配置|置く|置い|置き)")


def _is_arrangement(text: str) -> bool:
    return bool(ARRANGEMENT_WORDS.search(text or ""))


AUTHOR_SUFFIX = re.compile(r"\s*[\[(（]?(著|訳|編|監修|作|文|絵|共著|編著)[\])）]?$")
MAX_AUTHOR_ONLY_CANDIDATES = 3  # 著者名だけで見つかった候補は、ここまでしか候補に入れない
AUTHOR_FALLBACK_MIN = 8         # 内容の言葉で見つかった候補がこれより少ないときだけ、著者名でも探す


def _author_name(name: str) -> str:
    """「又吉直樹 著」→「又吉直樹」。空白も外して比べやすくする。"""
    return re.sub(r"\s+", "", AUTHOR_SUFFIX.sub("", (name or "").strip()))


def _basis_authors(context: dict) -> set[str]:
    """根拠につながる本の著者（おすすめが同じ著者の本に偏らないよう、見分けるのに使う）。"""
    return {n for b in context["books"] for a in b.get("authors") or [] if (n := _author_name(a))}


def _same_author(candidate: dict, authors: set[str]) -> bool:
    names = {_author_name(a) for a in candidate.get("authors") or []}
    return any(n and (n in authors or any(n in a or a in n for a in authors)) for n in names)


def _collect_queries(context: dict, extra: list[str] | None = None) -> list[str]:
    """（計画で決めた言葉 →）根拠の言葉 → 内容テーマ → ほかの意味づけ の順に、
    つながる本に多く出てくるものから集める。根拠が本のときは、書名で探すと同じ本の
    別版ばかり見つかるので、書名は使わずテーマ・意味づけから探す。

    著者名は最後に1つだけ足す。同じ著者の本を選んでもよいが、著者名を先に・何度も使うと
    候補が同じ著者の本で埋まり、「同じ作者だから」というおすすめに偏るため。
    戻り値は (探す言葉, そのうち著者名の言葉)。"""
    def ranked(key: str) -> list[str]:
        counts: dict[str, int] = {}
        for b in context["books"]:
            for v in b.get(key) or []:
                v = (v or "").strip()
                if v:
                    counts[v] = counts.get(v, 0) + 1
        return sorted(counts, key=lambda v: -counts[v])

    authors = _basis_authors(context)
    queries = [q.strip() for q in (extra or []) if q and q.strip()]
    if context["kind"] == "book":
        queries += ranked("themes")[:2] + ranked("other_concepts")[:2]
    else:
        text = context["text"].strip()
        pieces = [p for p in re.split(r"[、。・／/「」『』\s]+", text) if len(p) >= 2]
        queries += [text] + [p for p in pieces if p != text][:2]
        queries += ranked("themes")[:2]
        queries += ranked("other_concepts")[:1]

    out = []
    for q in queries:
        # 文のように長い言葉・並べ方の言葉は検索に向かないので使わない。
        # 著者名（計画が選んだものも）はいったん外し、最後に1つだけ足す
        q = AUTHOR_SUFFIX.sub("", q.strip())
        if (q and len(q) <= MAX_QUERY_LEN and q not in out and _author_name(q) not in authors
                and not _is_arrangement(q)):
            out.append(q)
    out = out[:MAX_QUERIES - 1]
    author_queries = []
    for a in ranked("authors")[:1]:
        name = AUTHOR_SUFFIX.sub("", a.strip())
        if name and name not in out:
            out.append(name)
            author_queries.append(name)
    return out, author_queries


# ============================================================
# 2. 外部APIで検索する
# ============================================================

def _isbn13(raw: str | None) -> str | None:
    clean = re.sub(r"[^0-9X]", "", (raw or "").upper())
    if len(clean) == 13:
        return clean
    if len(clean) == 10:
        digits = "978" + clean[:9]
        check = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits)) % 10) % 10
        return digits + str(check)
    return None


async def _search_google(query: str, limit: int = GOOGLE_PER_QUERY) -> list[dict]:
    params = {"q": query, "langRestrict": "ja", "printType": "books", "maxResults": limit}
    if GOOGLE_BOOKS_API_KEY:
        params["key"] = GOOGLE_BOOKS_API_KEY
    try:
        r = await get_http_client().get(GOOGLE_BOOKS_URL, params=params, timeout=SEARCH_TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        logger.warning("[recommend] Google Books 検索に失敗 query=%r: %s", query, e)
        return []
    books = []
    for item in r.json().get("items") or []:
        info = item.get("volumeInfo", {})
        ids = {i.get("type"): i.get("identifier") for i in info.get("industryIdentifiers") or []}
        isbn = _isbn13(ids.get("ISBN_13") or ids.get("ISBN_10"))
        if not isbn or not info.get("title"):
            continue
        title = info["title"] + (f" : {info['subtitle']}" if info.get("subtitle") else "")
        books.append({
            "isbn": isbn,
            "title": title,
            "authors": info.get("authors") or [],
            "publisher": info.get("publisher"),
            "published_year": info.get("publishedDate"),
            "pages": info.get("pageCount"),
            "description": (info.get("description") or "")[:160],
        })
    return books


async def _search_ndl(query: str, limit: int = NDL_PER_QUERY, all_words: bool = False) -> list[dict]:
    """all_words=True なら、空白で区切った言葉をすべて含む本を探す（本を探す画面用）。
    False（おすすめ）は、言葉をひと続きのまま探す。"""
    words = [w.replace('"', "") for w in query.split()] if all_words else [query.replace('"', "")]
    # 本だけに絞る。以前の mediatype=1 は今の国会図書館サーチでは0件になるので、"books" を使う
    cql = " AND ".join(f'anywhere="{w}"' for w in words if w) + ' AND mediatype="books"'
    try:
        books, _, _ = await search_ndl_sru(query, start=1, max_records=limit, cql=cql)
    except Exception as e:
        logger.warning("[recommend] NDL 検索に失敗 query=%r: %s", query, e)
        return []
    out = []
    for b in books:
        isbn = _isbn13(b.get("isbn"))
        if not isbn or not b.get("title"):
            continue
        out.append({
            "isbn": isbn,
            "title": b["title"],
            "authors": b.get("authors") or [],
            "publisher": b.get("publisher"),
            "published_year": b.get("published_year"),
            "pages": b.get("pages"),
            "height_mm": b.get("height_mm"),
            "ndc": (b.get("ndc") or {}).get("ndc_full"),
            "description": "",
        })
    return out


# ── シリーズの途中の巻を見分ける（書名からの巻数は graph/main_kg/book_features.py）──
# おすすめはシリーズの1巻目か、1冊で完結する本だけにする（途中の巻から入っても読めないため）。
_volume_number = volume_number


def _is_later_volume(title: str | None) -> bool:
    n = _volume_number(title)
    return n is not None and n > 1


MAX_SERIES_LOOKUPS = 4  # 途中の巻から1巻目を探し直すシリーズの数（検索の回数を増やしすぎないように）


async def _first_volumes(later: list[dict], exclude13: set[str]) -> list[dict]:
    """シリーズの途中の巻の代わりに、そのシリーズの1巻目を探す。
    シリーズ名で探し直し、巻数が1（上巻・第1巻・season1 など）の本を選ぶ。なければ巻数の付いていない
    最初の本（シリーズ名で始まる書名）を選ぶ。見つからないシリーズは何も返さない。"""
    by_series: dict[str, dict] = {}
    for c in later:
        name = series_name(c.get("title"))
        if name and len(name) >= 2 and name not in by_series:
            by_series[name] = c
    picked = []
    names = list(by_series)[:MAX_SERIES_LOOKUPS]
    found_lists = await asyncio.gather(*[
        asyncio.gather(_search_ndl(n, 10, all_words=True), _search_google(n, 10)) for n in names
    ])
    for name, (ndl, google) in zip(names, found_lists):
        best = None
        for b in ndl + google:
            title = unicodedata.normalize("NFKC", b.get("title") or "").strip()
            # 書名がシリーズ名で始まる本だけ（「愛と獣-捜査一課の相棒-」のような別の本を拾わない）
            if (b["isbn"] in exclude13 or not b["isbn"].startswith("9784")
                    or not title.startswith(name) or series_name(title) not in (name, None)):
                continue
            vol = volume_number(title)
            rank = 0 if vol == 1 else 1 if vol is None else None
            if rank is None:
                continue
            if best is None or rank < best[0]:
                best = (rank, b)
        if best:
            orig = by_series[name]
            picked.append({**best[1], "hit_by": list(orig["hit_by"]), "first_of_series": name,
                           "replaced_title": orig.get("title")})
    return picked


async def _search_candidates(queries: list[str], exclude_isbns: set[str]) -> list[dict]:
    """全部のキーワードで並行して検索し、ISBNでまとめる。
    多くのキーワードで見つかった本ほど前に並べる。"""
    tasks = [fn(q) for q in queries for fn in (_search_google, _search_ndl)]
    results = await asyncio.gather(*tasks)
    exclude13 = {_isbn13(i) or i for i in exclude_isbns}

    merged: dict[str, dict] = {}
    later: dict[str, dict] = {}
    for idx, books in enumerate(results):
        query = queries[idx // 2]
        for b in books:
            # 日本の出版物（978-4）に絞る。Google Books は langRestrict=ja でも中国語の本が混ざる
            if b["isbn"] in exclude13 or not b["isbn"].startswith("9784"):
                continue
            # シリーズの途中の巻（2巻目以降・中巻・下巻）は、あとでそのシリーズの1巻目に差し替える
            if _is_later_volume(b.get("title")):
                cur_later = later.get(b["isbn"])
                if cur_later is None:
                    later[b["isbn"]] = {**b, "hit_by": [query]}
                elif query not in cur_later["hit_by"]:
                    cur_later["hit_by"].append(query)
                continue
            cur = merged.get(b["isbn"])
            if cur is None:
                merged[b["isbn"]] = {**b, "hit_by": [query]}
                continue
            if query not in cur["hit_by"]:
                cur["hit_by"].append(query)
            for k, v in b.items():  # 片方にしかない書誌項目を補う
                if v and not cur.get(k):
                    cur[k] = v

    # 途中の巻は、見つかった言葉の多いシリーズから1巻目を探して候補に入れる
    if later:
        ordered = sorted(later.values(), key=lambda b: -len(b["hit_by"]))
        for first in await _first_volumes(ordered, exclude13 | set(merged)):
            if first["isbn"] not in merged:
                merged[first["isbn"]] = first

    ranked = sorted(merged.values(), key=lambda b: -len(b["hit_by"]))
    return ranked[:MAX_CANDIDATES]


# ============================================================
# 3. LLMが選ぶ
# ============================================================

SYSTEM_RULES = """あなたは、本棚の持ち主の知識グラフを根拠に本を1冊選び、本棚のどこに置くかを決める司書です。

根拠は、持ち主の知識グラフにあるノード（意味づけ・内容テーマ・本棚の本）です。
意味づけとは、持ち主が自分の言葉で本どうしのつながりや並べた理由を名付けたものです。
外部の書誌検索で見つかった候補の中から、根拠とそれにつながる本に加えるのに最もふさわしい1冊を選びます。
持ち主のお願いやこの1冊のねらいが書かれていれば、それにも沿うものを選びます。

選び方のきまり:
- 必ず候補のリストにある本から選ぶ。リストにない本を作らない。
- 根拠の言葉と、根拠につながる本の内容（内容テーマ・意味づけ）の両方に照らして選ぶ。
- 根拠の本と同じ著者の本を選んでもよい。ただし、著者が同じというだけで選ばない。
  内容でも根拠とつながる本を選ぶ。
- 検索の言葉がたまたま書名に含まれるだけの本や、雑誌・問題集・図録など根拠と関係の薄い本は避ける。
- 本棚にある本と同じ本の別版・翻訳・シリーズの同じ巻は選ばない。
- シリーズものは1巻目（上巻・第1巻・season1 など）か、1冊で完結している本だけを選ぶ。途中の巻は選ばない。
- 「持ち主が外したおすすめ」があれば、持ち主の本棚に合わなかった手がかりとして読む。
  外した本と同じ方向の本（同じ分野・同じ読み味・同じ理由づけ）は避け、根拠への別の切り口を探す。
  外した本と似ていても選ぶときは、外した本と何が違うのかを reason に書く。
- ふさわしい本がなければ pick を空文字にする。

置き場所のきまり:
- 本棚のリストにある本を1冊基準にして、その左（left）か右（right）に置く。
- 基本は根拠につながる本の隣にする。その本たちの並びの流れ（年代・難しさ・テーマの移り方など）が
  読み取れるときは、その流れに合う位置を選ぶ。
- 本棚の一覧に「□ 空きマス」があれば、それは持ち主が空けたまとまりの区切り。
  根拠につながる本と同じまとまりの側に置く。

理由のきまり:
- reason: なぜこの根拠にこの本なのかを、根拠の言葉とつながりのある本の書名を挙げて1〜2文、80字程度で。
  つながりは内容（扱うテーマ・問い・場面・読み味など）で書く。著者には触れない
  （「同じ著者」「別の作者で」などと書かない。根拠の意味づけが著者についてのものなら触れてよい）。
- placement_reason: なぜその位置なのかを1文、40字程度で。
- 本は書名で呼び、B1 や C1 のようなIDは理由に出さない。
- 持ち主の意図を決めつけず、「〜とつながりそうです」のように控えめに書く。

出力のきまり:
- 次の形のJSONだけを出力する。
  {"pick": "C1", "reason": "理由", "anchor": "B1", "side": "right", "placement_reason": "位置の理由"}"""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "pick": {"type": "string"},
        "reason": {"type": "string"},
        "anchor": {"type": "string"},
        "side": {"type": "string", "enum": ["left", "right"]},
        "placement_reason": {"type": "string"},
    },
    "required": ["pick", "reason", "anchor", "side", "placement_reason"],
    "additionalProperties": False,
}


def _book_line(b: dict, isbn_to_id: dict[str, str]) -> str:
    details = []
    if b.get("authors"):
        details.append("著者: " + "、".join(b["authors"]))
    m = re.search(r"(1[5-9]\d\d|20\d\d)", str(b.get("published_year") or ""))
    if m:
        details.append(f"発行年: {m.group(1)}年")
    if b.get("themes"):
        details.append("内容テーマ: " + "、".join(b["themes"]))
    if b.get("other_concepts"):
        details.append("意味づけ: " + "、".join(b["other_concepts"]))
    suffix = f"（{' / '.join(details)}）" if details else ""
    head = _label(b, isbn_to_id) if b["isbn"] in isbn_to_id else f"「{b.get('title') or '（書名不明）'}」"
    return f"- {head}{suffix}"


def _basis_text(context: dict, isbn_to_id: dict[str, str], wish: str | None, aim: str | None) -> str:
    lines = []
    if wish:
        lines += [f"# 持ち主のお願い\n「{wish}」\n"]
    if aim:
        lines += [f"# この1冊のねらい\n{aim}\n"]
    lines += [f"# 根拠（知識グラフ）\n{context['label']}\n", "# 根拠につながる本"]
    lines += [_book_line(b, isbn_to_id) for b in context["books"]] or ["（なし）"]
    return "\n".join(lines)


def _candidates_text(candidates: list[dict]) -> str:
    lines = []
    for i, c in enumerate(candidates):
        details = []
        if c.get("authors"):
            details.append("著者: " + "、".join(c["authors"][:3]))
        if c.get("publisher"):
            details.append(f"出版社: {c['publisher']}")
        if c.get("published_year"):
            details.append(f"刊行: {c['published_year']}")
        details.append("見つかった言葉: " + "、".join(c["hit_by"]))
        if c.get("same_author"):
            details.append("根拠の本と同じ著者")
        if c.get("first_of_series"):
            details.append(f"シリーズ「{c['first_of_series']}」の1巻目（途中の巻の代わりに探した本）")
        line = f"- C{i + 1}「{c['title']}」（{' / '.join(details)}）"
        if c.get("description"):
            line += f"\n  内容: {c['description']}"
        lines.append(line)
    return "\n".join(lines)


def _call_llm(system_blocks: list[str], content: str, schema: dict, max_tokens: int) -> dict:
    try:
        raw = _llm.chat(system_blocks, [{"role": "user", "content": content}],
                        max_tokens=max_tokens, json_schema=schema)
    except LLMDisabledError:
        raise HTTPException(status_code=503, detail="おすすめは停止中です（LLM_MODE=off）")
    except Exception as e:
        logger.exception("おすすめのLLM呼び出しに失敗しました")
        raise HTTPException(status_code=502, detail=f"LLMの応答を取得できませんでした: {e}")
    return _parse_json(raw)


# ── 内容で探す言葉を作る ─────────────────────────────
# 意味づけには並べ方の言葉が多く、テーマ（Theme）もまだ無い本棚があるため、知識グラフの言葉だけでは
# 内容で探せないことが多い。そのとき作者名の検索だけが当たり、同じ作者の本ばかりになっていた。
# そこで、根拠につながる本（書名・分類・内容紹介・テーマ）から、内容を表す検索語をLLMに作らせる。
KEYWORD_RULES = """あなたは司書です。本棚の持ち主の知識グラフにある「根拠」と、それにつながる本を読み、
その根拠に合う本を外部の書誌検索（国会図書館・Google Books）で探すための言葉を作ります。

言葉のきまり:
- 3〜5個。ジャンル・テーマ・題材・モチーフ・読み味を表す、2〜12字程度の名詞にする
  （例: 「叙述トリック」「家族小説」「青春ミステリー」「思考法」「食エッセイ」）。
- 根拠につながる本に共通する内容から作る。根拠が内容を表す言葉なら、それも活かす。
- 著者名・書名・シリーズ名・出版社名は使わない（同じ著者・同じ本の別版ばかり見つかるため）。
- 並べ方・置き場所の言葉（段・左右・順番・隣など）は使わない。
- 広すぎる言葉（「本」「小説」「日本」）だけにしない。

出力のきまり:
- 次の形のJSONだけを出力する。 {"keywords": ["言葉"]}"""

KEYWORD_SCHEMA = {
    "type": "object",
    "properties": {"keywords": {"type": "array", "items": {"type": "string"}}},
    "required": ["keywords"],
    "additionalProperties": False,
}
MAX_KEYWORDS = 5


def _keyword_book_line(b: dict) -> str:
    details = []
    ndc = str(b.get("ndc") or "")
    if ndc[:1] and ndc[:1] in NDC_L1_LABELS:
        details.append(f"分類: {NDC_L1_LABELS[ndc[:1]]}")
    if b.get("themes"):
        details.append("内容テーマ: " + "、".join(b["themes"]))
    concepts = [c for c in b.get("other_concepts") or [] if not _is_arrangement(c)]
    if concepts:
        details.append("意味づけ: " + "、".join(concepts))
    desc = re.sub(r"\s+", " ", b.get("description") or "").strip()
    if desc:
        details.append(f"内容: {desc[:100]}")
    return f"- 『{b.get('title') or '（書名不明）'}』" + (f"（{' / '.join(details)}）" if details else "")


def _content_keywords(context: dict, wish: str | None = None, aim: str | None = None) -> list[str]:
    """根拠につながる本から、内容で探す言葉を作る（失敗したら空。検索はほかの言葉で続ける）。"""
    lines = [f"# 根拠\n{context['label']}"]
    if wish:
        lines.append(f"# 持ち主のお願い\n「{wish}」")
    if aim:
        lines.append(f"# この1冊のねらい\n{aim}")
    lines.append("# 根拠につながる本\n" + ("\n".join(_keyword_book_line(b) for b in context["books"][:12]) or "（なし）"))
    try:
        data = _call_llm([KEYWORD_RULES], "\n\n".join(lines) + "\n\n検索に使う言葉を作ってください。",
                         KEYWORD_SCHEMA, max_tokens=200)
    except HTTPException as e:
        logger.warning("検索の言葉を作れませんでした（知識グラフの言葉だけで探します）: %s", e.detail)
        return []
    titles = {(b.get("title") or "").split(" : ")[0] for b in context["books"]}
    authors = _basis_authors(context)
    out = []
    for k in data.get("keywords") or []:
        k = str(k).strip()
        if (k and len(k) <= MAX_QUERY_LEN and k not in out and k not in titles
                and _author_name(k) not in authors and not _is_arrangement(k)):
            out.append(k)
    return out[:MAX_KEYWORDS]


REMOVED_FOR_LLM = 6  # 本を選ぶLLMに見せる「外したおすすめ」の数（新しい順）


def _removed_text(removed: list[dict]) -> str:
    """持ち主が外したおすすめ（合わなかった本）を文にする。"""
    lines = []
    for r in removed:
        details = [f"根拠: {r['basis']}"] if r.get("basis") else []
        if r.get("authors"):
            details.append("著者: " + "、".join(r["authors"][:2]))
        if r.get("reason"):
            details.append(f"そのときのおすすめの理由: {r['reason'][:80]}")
        lines.append(f"- 『{r.get('title') or '（書名不明）'}』（{' / '.join(details)}）")
    return "\n".join(lines)


def _choose(context: dict, books: list[dict], isbn_to_id: dict[str, str], candidates: list[dict],
            wish: str | None = None, aim: str | None = None, removed: list[dict] | None = None) -> dict:
    system_blocks = [SYSTEM_RULES, f"# 持ち主の本棚（知識グラフより）\n{_shelf_text(books, isbn_to_id)}"]
    removed_block = (
        f"# 持ち主が外したおすすめ（本棚に合わなかった本。新しい順）\n{_removed_text(removed)}\n\n" if removed else ""
    )
    content = (
        f"{_basis_text(context, isbn_to_id, wish, aim)}\n\n"
        f"{removed_block}"
        f"# 候補（外部の書誌検索で見つかった、持ち主がまだ持っていない本）\n{_candidates_text(candidates)}\n\n"
        "この根拠に最もふさわしい1冊を選び、置き場所と理由を決めてください。"
    )
    return _call_llm(system_blocks, content, RESPONSE_SCHEMA, max_tokens=600)


# ============================================================
# 4. 本棚に置く
# ============================================================

def _ensure_registered(db: Session, picked: dict, detail: dict | None, participant_id: str) -> RegisteredBook:
    """書誌を登録する（国会図書館の詳しい書誌があればそちらを優先する）。"""
    book = db.query(RegisteredBook).filter(RegisteredBook.isbn == picked["isbn"]).first()
    if book:
        return book
    d = detail or {}
    authors = d.get("authors") or ",".join(picked.get("authors") or [])
    book = RegisteredBook(
        isbn=picked["isbn"],
        title=d.get("title") or picked["title"],
        authors=authors,
        publisher=d.get("publisher") or picked.get("publisher"),
        published_year=d.get("published_year") or picked.get("published_year"),
        ndc=d.get("ndc_full") or picked.get("ndc"),
        height_mm=d.get("height_mm") or picked.get("height_mm") or 180,
        pages=d.get("pages") or picked.get("pages") or 200,
        cover=d.get("cover") if detail else picked.get("cover"),
        description=d.get("description") or picked.get("description"),
    )
    db.add(book)
    _seed_genre_tag_from_ndc(db, book.isbn, book.ndc, participant_id)
    db.flush()
    return book


def _lay_out(seq: list[ShelfLayout], w) -> None:
    """1段の並び（左から順）の位置を決める。左からぶつかる本だけ右へ押し、
    右端を越えたら右から詰める（離れた右側の本はなるべく動かさない）。"""
    cursor = 0.0
    for r in seq:
        r.x_pos = max(r.x_pos, cursor)
        cursor = r.x_pos + w(r)
    limit = INNER_X
    for r in reversed(seq):
        if r.x_pos + w(r) > limit:
            r.x_pos = limit - w(r)
        limit = r.x_pos
    for i, r in enumerate(seq):
        r.x_pos = round(max(0.0, r.x_pos), 2)
        r.order_index = i


def _plan_row_insert(slots: list, anchor, side: str, new) -> list | None:
    """1行（slots: 列ごとの本か None）に、基準の本の左右へ new を入れた並びを返す。入らなければ None。

    行の中の「グループ」（空きマスを挟まずに並んだ本のひと続き）を崩さないように入れる:
      - new は基準の本のグループに加わる（ほかのグループの本は1冊も入れ替わらない）
      - 場所は、行の中の余った空きマスを1つ使って作る。使えるのは、行の端の空きマスか、
        グループの間で2マス以上ある空き（グループの間には必ず1マス以上の空きを残す）
      - いちばん近い余りを使うので、動く本はできるだけ少ない
    """
    cols = len(slots)
    items: list[list] = []  # ["gap", n] / ["group", [本…]]
    c = 0
    while c < cols:
        if slots[c] is None:
            n = 0
            while c < cols and slots[c] is None:
                n += 1
                c += 1
            items.append(["gap", n])
        else:
            run = []
            while c < cols and slots[c] is not None:
                run.append(slots[c])
                c += 1
            items.append(["group", run])
    if items[0][0] != "gap":
        items.insert(0, ["gap", 0])
    if items[-1][0] != "gap":
        items.append(["gap", 0])

    gi = next(i for i, it in enumerate(items) if it[0] == "group" and any(b is anchor for b in it[1]))
    group = items[gi][1]
    pos = next(i for i, b in enumerate(group) if b is anchor)
    group.insert(pos if side == "left" else pos + 1, new)

    best = None
    for i, it in enumerate(items):
        if it[0] != "gap":
            continue
        edge = i in (0, len(items) - 1)
        if it[1] >= (1 if edge else 2):
            cand = (abs(i - gi), 0 if i > gi else 1, i)  # 近い順・同じなら右側を先に
            best = cand if best is None or cand < best else best
    if best is None:
        return None
    items[best[2]][1] -= 1

    out: list = []
    for kind, v in items:
        out += [None] * v if kind == "gap" else v
    return out


def _insert_into_grid(
    db: Session, participant_id: str, book: RegisteredBook, anchor_isbn: str | None, side: str,
    _widened: bool = False, widen_first: bool = False,
) -> tuple[ShelfLayout, bool]:
    """グリッド版。基準の本の左か右に置き、本棚の「グループ」（空きマスで区切られた本のひと続き）を崩さない。

      1. 同じ行で並べ直す: 新しい本は基準の本のグループに加わり、行の余った空きマスを1つ使って場所を作る
         （_plan_row_insert）。ほかのグループの本は入れ替わらず、グループの間の空きも残る
      2. 行に余りがなければ、基準の本のグループを新しい本ごと、すぐ下に足した行へ移す
      3. グループが1行いっぱいなら、1行の冊数を1つ増やしてから 1 をやり直す
    widen_first=True（推薦の配置。docs/system_definition.md 第4部 改訂版 4.5）のときは 2 をとばし、
    行に空きがなければ1行の冊数を1つ増やして（1枠足して）1 をやり直す。ほかの段の本は動かない。
    戻り値は (置いた行, 基準の本の隣に置けたか)。"""
    service = ShelfService()
    service.normalize_grid(db, participant_id, PRESENT)
    cols = service.grid_cols(db, participant_id, PRESENT)
    rows = (
        db.query(ShelfLayout)
        .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT)
        .all()
    )
    cell = {(r.shelf_index, r.order_index): r for r in rows}
    anchor = next((r for r in rows if r.isbn == anchor_isbn), None)

    new_row = ShelfLayout(
        participant_id=participant_id, period=PRESENT, isbn=book.isbn,
        shelf_index=0, order_index=0, x_pos=0.0,
        height_mm=book.height_mm, pages=book.pages, size_label=book.size_label,
    )

    def place(r: ShelfLayout, row: int, col: int) -> None:
        r.shelf_index, r.order_index, r.x_pos = row, col, grid_x(col, cols)

    def finish(exact: bool) -> tuple[ShelfLayout, bool]:
        db.add(new_row)
        db.flush()
        design = _get_or_create_design(db, participant_id, PRESENT)
        design.total_shelves = max([design.total_shelves or 1] + [r.shelf_index + 1 for r in rows + [new_row]])
        return new_row, exact

    if anchor is None:
        # 基準が無ければ、最後の本の後ろに、1マス空けて置く（最後のグループに混ざらないように）
        last = max(rows, key=lambda r: (r.shelf_index, r.order_index), default=None)
        if last is None:
            place(new_row, 0, 0)
        elif last.order_index + 2 < cols:
            place(new_row, last.shelf_index, last.order_index + 2)
        else:
            place(new_row, last.shelf_index + 1, 0)
        return finish(False)

    row = anchor.shelf_index
    slots = [cell.get((row, c)) for c in range(cols)]

    # 1. 同じ行で並べ直す
    planned = _plan_row_insert(slots, anchor, side, new_row)
    if planned is not None:
        for c, r in enumerate(planned):
            if r is not None:
                place(r, row, c)
        return finish(True)

    # 推薦の配置: 行に空きがなければ1枠足す（ほかの段に影響を与えない）
    if widen_first and cols < GRID_MAX_COLS:
        service.set_grid_cols(db, participant_id, PRESENT, cols + 1)
        db.flush()
        return _insert_into_grid(db, participant_id, book, anchor_isbn, side, widen_first=True)

    # 基準の本のグループ（空きマスを挟まずに並んだひと続き）
    a = anchor.order_index
    start = a
    while start > 0 and slots[start - 1] is not None:
        start -= 1
    end = a
    while end < cols - 1 and slots[end + 1] is not None:
        end += 1
    group = slots[start:end + 1]

    # 2. グループを新しい本ごと、すぐ下に足した行へ移す（元の行のほかのグループはそのまま）
    if len(group) + 1 <= cols:
        pos = group.index(anchor)
        group.insert(pos if side == "left" else pos + 1, new_row)
        for r in rows:
            if r.shelf_index > row:
                r.shelf_index += 1
        left = min(start, cols - len(group))
        for i, r in enumerate(group):
            place(r, row + 1, left + i)
        return finish(True)

    # 3. グループが1行いっぱい: 1行の冊数を1つ増やして（右端に空きができる）やり直す
    if not _widened and cols < GRID_MAX_COLS:
        service.set_grid_cols(db, participant_id, PRESENT, cols + 1)
        db.flush()
        return _insert_into_grid(db, participant_id, book, anchor_isbn, side, _widened=True)

    # これ以上広げられない: 基準の本の真下に行を足して置く（グループからは外れる）
    for r in rows:
        if r.shelf_index > row:
            r.shelf_index += 1
    place(new_row, row + 1, a)
    return finish(False)


def _insert_into_shelf(
    db: Session, participant_id: str, book: RegisteredBook, anchor_isbn: str | None, side: str,
    widen_first: bool = False,
) -> tuple[ShelfLayout, bool]:
    """基準の本の左か右に差し込む。本棚の幅は固定なので、段に収まらなくなったら
    右端からあふれた本を、すぐ下の段の左端へ移す（収まらなければすぐ下に段を足す）。
    戻り値は (置いた行, 基準の本と同じ段に置けたか)。"""
    if SHELF_MODE == "grid":
        return _insert_into_grid(db, participant_id, book, anchor_isbn, side, widen_first=widen_first)
    rows = (
        db.query(ShelfLayout)
        .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT)
        .order_by(ShelfLayout.shelf_index, ShelfLayout.x_pos)
        .all()
    )
    by_shelf: dict[int, list[ShelfLayout]] = {}
    for r in rows:
        by_shelf.setdefault(r.shelf_index, []).append(r)

    def w(r) -> float:
        return spine_x(r.pages, r.height_mm)

    anchor = next((r for r in rows if r.isbn == anchor_isbn), None)
    if anchor:
        shelf_idx = anchor.shelf_index
        new_x = anchor.x_pos if side == "left" else anchor.x_pos + w(anchor)
    else:
        # 基準が無ければ、いちばん下の段の左端から続く並びの終わりに置く
        shelf_idx = max(by_shelf, default=0)
        new_x = 0.0
        for r in by_shelf.get(shelf_idx, []):
            if r.x_pos > new_x + 0.5:
                break
            new_x = r.x_pos + w(r)

    new_row = ShelfLayout(
        participant_id=participant_id, period=PRESENT, isbn=book.isbn,
        shelf_index=shelf_idx, x_pos=new_x, order_index=0,
        height_mm=book.height_mm, pages=book.pages, size_label=book.size_label,
    )
    db.add(new_row)
    db.flush()

    # この段の並び順: 差し込む位置より左の本 → 新しい本 → 右の本
    shelf_rows = by_shelf.get(shelf_idx, [])
    seq = [r for r in shelf_rows if r.x_pos < new_x - 0.01] + [new_row] + \
          [r for r in shelf_rows if r.x_pos >= new_x - 0.01]

    # 段に収まらない分は、右端の本から下の段へ
    overflow: list[ShelfLayout] = []
    while len(seq) > 1 and sum(w(r) for r in seq) > INNER_X + 0.01:
        overflow.insert(0, seq.pop())

    _lay_out(seq, w)

    if overflow:
        below = by_shelf.get(shelf_idx + 1, [])
        if below and sum(w(r) for r in overflow + below) <= INNER_X + 0.01:
            # すぐ下の段に収まるなら、その段の左端に続ける（読む順につながる）
            for r in overflow:
                r.shelf_index = shelf_idx + 1
                r.x_pos = 0.0
            _lay_out(overflow + below, w)
        else:
            # 収まらなければすぐ下に段を足す: それより下の段を1つずつ下げてから、左から並べる
            for r in rows:
                if r.shelf_index > shelf_idx and r not in overflow:
                    r.shelf_index += 1
            for r in overflow:
                r.shelf_index = shelf_idx + 1
                r.x_pos = 0.0
            _lay_out(overflow, w)

    design = _get_or_create_design(db, participant_id, PRESENT)
    last = max([r.shelf_index for r in rows] + [new_row.shelf_index])
    design.total_shelves = max(design.total_shelves or 1, last + 1)

    exact = anchor is not None and new_row.shelf_index == anchor.shelf_index
    return new_row, exact


# ============================================================
# 1冊を加える（共通）
# ============================================================

async def _recommend_one(
    db: Session, participant_id: str, context: dict, background_tasks: BackgroundTasks, *,
    trigger: str, extra_queries: list[str] | None = None, wish: str | None = None,
    aim: str | None = None, dialogue_session_id: str | None = None, progress_id: str | None = None,
) -> dict:
    # 0. まだ読んでいない本は根拠にしない（get_basis_context で外してある）。読んだ本が1冊もなければ探さない
    if not context["books"]:
        why = (f"つながる本{context.get('unread_count', 0)}冊がどれもまだ読んでいない本なので"
               if context.get("unread_count") else "つながる本がないので")
        raise HTTPException(status_code=404, detail=f"{context['label']}は、{why}おすすめの根拠にできません")
    # 画面の「本を探し中」に、どの本から探しているかを渡す（その本から芽が出る演出に使う）
    basis_all = [b["isbn"] for b in context["books"]]
    progress.report(progress_id, "basis", basis_isbns=basis_all, basis=context["label"])
    progress.report(progress_id, "words")
    # 1. キーワード（内容で探す言葉をLLMに作らせ、知識グラフの言葉と合わせる）
    keywords = await asyncio.to_thread(_content_keywords, context, wish, aim)
    queries, author_queries = _collect_queries(context, keywords + list(extra_queries or []))
    content_queries = [q for q in queries if q not in author_queries]
    # 2. 検索（持っている本・棚にある本は除く）
    owned = _neo4j_guard(store.get_owned_isbns, participant_id)
    on_shelf = {r.isbn for r in db.query(ShelfLayout.isbn).filter(ShelfLayout.participant_id == participant_id)}
    # 外したおすすめは、合わなかった本なので二度とおすすめしない（次の本選びの手がかりにも使う）
    removed = _neo4j_guard(store.get_removed_recommendations, participant_id, REMOVED_FOR_LLM)
    removed_isbns = set(_neo4j_guard(store.get_removed_isbns, participant_id))
    exclude = owned | on_shelf | removed_isbns
    progress.report(progress_id, "search")
    candidates = await _search_candidates(content_queries, exclude) if content_queries else []
    # 作者名で探すのは、内容の言葉で見つかった候補が少ないときだけ（同じ作者の本に偏らないように）
    if len(candidates) < AUTHOR_FALLBACK_MIN and author_queries:
        found = {c["isbn"] for c in candidates}
        candidates += await _search_candidates(author_queries, exclude | found)
    else:
        author_queries = []
    queries = content_queries + author_queries
    if not candidates:
        raise HTTPException(status_code=404, detail="外部の書誌検索で候補が見つかりませんでした")
    # 著者名だけで見つかった候補は少しだけにする（同じ著者の本で候補が埋まらないように）。
    # 内容の言葉でも見つかった本は、同じ著者でもそのまま残す。
    author_only = [c for c in candidates if set(c["hit_by"]) <= set(author_queries)]
    drop = {id(c) for c in author_only[MAX_AUTHOR_ONLY_CANDIDATES:]}
    candidates = [c for c in candidates if id(c) not in drop]
    authors = _basis_authors(context)
    for c in candidates:
        c["same_author"] = _same_author(c, authors)

    # 3. LLMが選ぶ
    progress.report(progress_id, "choose")
    books = _neo4j_guard(get_shelf_books, participant_id)
    isbn_to_id, id_to_isbn = _book_ids(books)
    data = await asyncio.to_thread(_choose, context, books, isbn_to_id, candidates, wish, aim, removed)
    pick = str(data.get("pick") or "").strip()
    m = re.fullmatch(r"C(\d+)", pick)
    if not m or not (1 <= int(m.group(1)) <= len(candidates)):
        if pick:
            logger.warning("おすすめのLLM応答を解釈できませんでした: %s", data)
        raise HTTPException(status_code=404, detail=f"{context['label']}にふさわしい本が候補の中にありませんでした")
    picked = candidates[int(m.group(1)) - 1]

    basis_isbns = [b["isbn"] for b in context["books"] if b["isbn"] in isbn_to_id]
    anchor_isbn = id_to_isbn.get(str(data.get("anchor") or "").strip())
    if anchor_isbn is None and basis_isbns:
        anchor_isbn = basis_isbns[-1]
    side = data.get("side") if data.get("side") in ("left", "right") else "right"

    # 4. 本棚（SQLite）に置く
    progress.report(progress_id, "details")
    try:
        detail = await _registration_service.fetch_ndl_by_isbn(picked["isbn"])
    except Exception:
        detail = None
    if not detail:
        # 国会図書館に詳しい書誌がなくても、書影は共通の取り方で探す
        picked["cover"] = await fetch_cover(picked["isbn"])
    progress.report(progress_id, "place")
    try:
        book = _ensure_registered(db, picked, detail, participant_id)
        row, exact = _insert_into_shelf(db, participant_id, book, anchor_isbn, side)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.exception("おすすめの本を棚に置けませんでした")
        raise HTTPException(status_code=500, detail=f"本棚に置けませんでした: {e}")

    # 知識グラフ: 所有・位置・隣り合わせ・（根拠が意味づけなら）意味づけ・おすすめの記録
    layout = (
        db.query(ShelfLayout)
        .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT)
        .all()
    )
    payload = [
        {"id": r.id, "isbn": r.isbn, "shelf_index": r.shelf_index, "x_pos": r.x_pos,
         "order_index": r.order_index, "pages": r.pages or 200}
        for r in layout
    ]
    reason = str(data.get("reason") or "").strip()
    placement_reason = str(data.get("placement_reason") or "").strip() if exact else ""

    def write_graph():
        add_book_with_meaning(book, participant_id=participant_id)
        store.mark_recommended_ownership(participant_id, book.isbn, context["label"])
        update_shelf_layout_chain(payload, participant_id=participant_id, moved_isbns=[])
        if context["kind"] == "concept":
            save_concept(
                [book.isbn], context["text"], participant_id=participant_id,
                origin="recommendation", confidence="suggested", strength=0.5,
            )
        return store.save_recommendation(
            participant_id, context["kind"], context["key"], book.isbn,
            reason=reason, placement_reason=placement_reason,
            anchor_isbn=anchor_isbn if exact else None, side=side if exact else None,
            queries=queries, candidate_count=len(candidates),
            trigger=trigger, wish=wish, aim=aim, dialogue_session_id=dialogue_session_id,
        )

    recommendation_id = _neo4j_guard(write_graph)
    background_tasks.add_task(_run_placement_analysis_sync, participant_id)
    schedule_summaries(background_tasks, [book.isbn])  # 本の概要（まだなければ）

    anchor_title = next((b.get("title") for b in books if b["isbn"] == anchor_isbn), None)
    if exact and anchor_title:
        where = f"『{anchor_title}』の{'左' if side == 'left' else '右'}"
    elif anchor_title and SHELF_MODE == "grid":
        where = f"上から{row.shelf_index + 1}行目（『{anchor_title}』の行に空きがなく、下の行に置きました）"
    elif anchor_title:
        where = f"上から{row.shelf_index + 1}段目（『{anchor_title}』の段に収まらず、下の段に置きました）"
    elif SHELF_MODE == "grid":
        where = f"上から{row.shelf_index + 1}行目"
    else:
        where = f"上から{row.shelf_index + 1}段目"
    return {
        "recommendation_id": recommendation_id,
        "basis": context["label"],
        "basis_isbns": basis_all,
        "concept": context["text"] if context["kind"] == "concept" else None,
        "layout_id": row.id,
        "book": {
            "isbn": book.isbn, "title": book.title,
            "authors": [a for a in (book.authors or "").split(",") if a],
            "publisher": book.publisher, "cover": book.cover,
        },
        "reason": reason,
        "placement": {
            "shelf_index": row.shelf_index, "anchor_isbn": anchor_isbn if exact else None,
            "side": side if exact else None, "text": where, "reason": placement_reason,
        },
        "queries": queries,
        "candidate_count": len(candidates),
    }


# ============================================================
# お願いされたときの計画
# ============================================================

NDC_L1_LABELS = {
    "0": "総記", "1": "哲学・宗教・心理", "2": "歴史・地理", "3": "社会科学", "4": "自然科学",
    "5": "技術・工学", "6": "産業", "7": "芸術・スポーツ", "8": "言語", "9": "文学", "": "分類なし",
}

PLAN_RULES = """あなたは、本棚の持ち主の知識グラフを読んで、持ち主のお願いどおりに本を加える計画を立てる司書です。

持ち主から「本を加えてほしい」と頼まれました。加える1冊ごとに、知識グラフのどのノードを根拠に探すかと、
その1冊のねらいを決めてください。実際の本は、あとで根拠のノードとそのつながりから外部検索して選びます。

計画のきまり:
- 根拠は必ず、下のリストにあるノードのIDから選ぶ（K: 意味づけ、T: 内容テーマ、B: 本棚の本）。
  リストにないものを根拠にしない。
- 持ち主のお願い（例: バランスよく、小説を、仕事に役立つ）に沿うように根拠を選ぶ。
  「バランスよく」なら、同じ根拠や似た根拠に偏らせず、意味づけ・テーマ・分野が散らばるようにする。
  冊数の少ない分野や、まだ本の少ない意味づけを優先してもよい。
- 同じ根拠は、お願いがその根拠に絞られている場合を除いて2回使わない。
- keywords: 外部検索に使う言葉を1〜3個。根拠のノードとそのつながり（テーマ・意味づけ）にある、
  内容を表す言葉から選ぶ。著者名や書名は使わない（著者名はあとで1つだけ自動で足すので、
  ここで使うと同じ著者・同じ本の別版ばかり見つかる）。
  お願いに分野の指定があれば、その分野を表す言葉を1つ足してよい。
- aim: その1冊のねらいを1文、30字程度で（例: 「旅の本に、写真で見る一冊を足す」）。
- plans の数は、頼まれた冊数にする。

出力のきまり:
- 次の形のJSONだけを出力する。
  {"plans": [{"basis": "K1", "keywords": ["言葉"], "aim": "ねらい"}]}"""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "plans": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "basis": {"type": "string"},
                    "keywords": {"type": "array", "items": {"type": "string"}},
                    "aim": {"type": "string"},
                },
                "required": ["basis", "keywords", "aim"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["plans"],
    "additionalProperties": False,
}


def _overview_text(overview: dict, books: list[dict], isbn_to_id: dict[str, str]) -> tuple[str, dict]:
    """計画用の知識グラフの一覧と、ID → (種類, キー, 名前) の対応を作る。"""
    ids: dict[str, tuple[str, str, str]] = {}
    lines = ["# 意味づけ（K）"]
    for i, c in enumerate(overview["concepts"]):
        kid = f"K{i + 1}"
        ids[kid] = ("concept", c["key"], c["text"])
        titles = "、".join(f"『{t}』" for t in c["titles"][:5])
        lines.append(f"- {kid}「{c['text']}」（{len(c['titles'])}冊: {titles}）")
    if not overview["concepts"]:
        lines.append("（まだない）")
    lines.append("\n# 内容テーマ（T）")
    for i, t in enumerate(overview["themes"]):
        tid = f"T{i + 1}"
        ids[tid] = ("theme", t["key"], t["text"])
        lines.append(f"- {tid}「{t['text']}」（{t['count']}冊）")
    if not overview["themes"]:
        lines.append("（まだない）")
    lines.append("\n# 分野ごとの冊数（NDCの大きな区分）")
    lines += [f"- {NDC_L1_LABELS.get(n['l1'], n['l1'])}: {n['count']}冊" for n in overview["ndc"]] or ["（なし）"]
    for b in books:
        ids[isbn_to_id[b["isbn"]]] = ("book", b["isbn"], b.get("title") or "")
    lines.append(f"\n# 本棚の本（B）\n{_shelf_text(books, isbn_to_id)}")
    return "\n".join(lines), ids


class PlanRequest(BaseModel):
    count: int
    wish: str = ""
    dialogue_session_id: str | None = None


class PlanItem(BaseModel):
    basis_kind: str
    basis_key: str
    keywords: list[str] = []
    aim: str = ""
    wish: str = ""
    dialogue_session_id: str | None = None


@router.post("/request/plan")
async def plan_requested_books(body: PlanRequest, participant_id: str = Depends(resolve_participant_id)):
    """持ち主に「本を入れて」と頼まれたとき、1冊ごとの根拠（知識グラフのノード）とねらいを決める。"""
    count = max(1, min(MAX_REQUEST_BOOKS, body.count))
    overview = _neo4j_guard(store.get_graph_overview, participant_id)
    books = _neo4j_guard(get_shelf_books, participant_id)
    if not books:
        raise HTTPException(status_code=400, detail="本棚に本がないので、根拠にできる知識グラフがありません")
    isbn_to_id, _ = _book_ids(books)
    text, ids = _overview_text(overview, books, isbn_to_id)
    content = (
        f"# 持ち主のお願い\n「{body.wish or f'本を{count}冊加えて'}」\n\n# 加える冊数\n{count}冊\n\n"
        f"# 持ち主の知識グラフ\n{text}\n\n計画を立ててください。"
    )
    data = await asyncio.to_thread(_call_llm, [PLAN_RULES], content, PLAN_SCHEMA, 1200)

    plans, used = [], set()
    for p in data.get("plans") or []:
        if not isinstance(p, dict) or str(p.get("basis", "")).strip() not in ids:
            continue
        kind, key, name = ids[str(p["basis"]).strip()]
        keywords = [str(k).strip() for k in (p.get("keywords") or []) if str(k).strip()][:3]
        plans.append({
            "basis_kind": kind, "basis_key": key, "label": store.basis_label(kind, name),
            "keywords": keywords, "aim": str(p.get("aim") or "").strip(),
        })
        used.add((kind, key))
        if len(plans) >= count:
            break

    # LLMの計画が足りなければ、まだ使っていない根拠（意味づけ → テーマ → 本）で埋める
    for kind, key, name in ids.values():
        if len(plans) >= count:
            break
        if (kind, key) not in used:
            plans.append({"basis_kind": kind, "basis_key": key, "label": store.basis_label(kind, name),
                          "keywords": [], "aim": ""})
            used.add((kind, key))
    return {"count": count, "wish": body.wish, "plans": plans}


@router.post("/request/item")
async def add_requested_book(
    body: PlanItem,
    background_tasks: BackgroundTasks,
    progress_id: str | None = None,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
):
    """計画の1冊ぶんを、根拠のノードから探して本棚に加える。"""
    if body.basis_kind not in store.BASIS_KINDS:
        raise HTTPException(status_code=400, detail="根拠の種類が正しくありません")
    context = _neo4j_guard(store.get_basis_context, participant_id, body.basis_kind, body.basis_key)
    if not context:
        raise HTTPException(status_code=404, detail="根拠のノードが知識グラフに見つかりません")
    return await _recommend_one(
        db, participant_id, context, background_tasks,
        trigger="request", extra_queries=body.keywords, wish=body.wish or None,
        aim=body.aim or None, dialogue_session_id=body.dialogue_session_id, progress_id=progress_id,
    )


# ============================================================
# エンドポイント（意味づけから・外したとき）
# ============================================================

# 知識グラフの育ち具合に合わせて、自動でおすすめを足す（対話の締めくくりのあとに呼ぶ）。
# 対話のたびに意味づけ1つにつき1冊足すと、本の増え方が知識グラフの育ち方より速く、
# 手がかりの少ない意味づけからも探すので外れやすい。そこで、
#   - 持ち主が付けた意味づけのつながり（本と意味づけの線）が AUTO_STEP_LINKS 本増えるごとに1冊
#     （対話1回でだいたいこのくらい増える）
#   - 意味づけのない本が本棚の AUTO_MAX_BARE_RATIO 以下のときだけ（本の増え方に意味づけが追いつくように）
#   - おすすめで加わってまだ意味づけのない本が AUTO_MAX_BARE_RECOMMENDED 冊以上あるときは足さない
#     （先に、その本について対話で話してもらう）
#   - 根拠は、本が AUTO_MIN_BOOKS 冊以上つながっていて、まだおすすめを出していない意味づけ
# にする。1回に足すのは1冊まで。
AUTO_STEP_LINKS = 6
AUTO_MIN_BOOKS = 2
AUTO_MAX_BARE_RATIO = 0.25
AUTO_MAX_BARE_RECOMMENDED = 2
AUTO_MAX_TRIES = 2  # 根拠の候補で本が見つからなかったら、次の候補を試す回数


class AutoRequest(BaseModel):
    # この対話で加わった・育った意味づけ（根拠に選ぶとき優先する）
    concept_ids: list[str] = []
    # きっかけになった対話（評価用に、おすすめをその対話に結び付ける）
    dialogue_session_id: str | None = None


@router.post("/auto")
async def recommend_auto(
    body: AutoRequest,
    background_tasks: BackgroundTasks,
    progress_id: str | None = None,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
):
    """育ち具合が足りていれば1冊足す。戻り値の status:
    added（足した）/ waiting（まだ育ち具合が足りない）/
    too_bare（意味づけのない本が多い）/ pending_recommended（意味づけのないおすすめの本がたまっている）/
    no_basis（根拠にできる意味づけがまだない）/ not_found（根拠はあるが、ふさわしい本が見つからなかった）。"""
    links = _neo4j_guard(store.count_meaning_links, participant_id)
    checkpoint = _neo4j_guard(store.get_recommend_checkpoint, participant_id)
    grown = links - checkpoint
    progress = {"grown": max(0, grown), "step": AUTO_STEP_LINKS, "remaining": max(0, AUTO_STEP_LINKS - grown)}
    if grown < AUTO_STEP_LINKS:
        return {"status": "waiting", "progress": progress}

    coverage = _neo4j_guard(store.get_meaning_coverage, participant_id)
    progress["coverage"] = coverage
    if coverage["bare_recommended"] >= AUTO_MAX_BARE_RECOMMENDED:
        return {"status": "pending_recommended", "progress": progress}
    if coverage["books"] and coverage["bare"] / coverage["books"] > AUTO_MAX_BARE_RATIO:
        return {"status": "too_bare", "progress": progress, "max_ratio": AUTO_MAX_BARE_RATIO}

    bases = _neo4j_guard(store.pick_auto_concepts, participant_id, AUTO_MIN_BOOKS, body.concept_ids, AUTO_MAX_TRIES)
    if not bases:
        return {"status": "no_basis", "progress": progress, "min_books": AUTO_MIN_BOOKS}

    last_error = None
    for basis in bases:
        context = _neo4j_guard(store.get_basis_context, participant_id, "concept", basis["concept_id"])
        if not context:
            continue
        try:
            result = await _recommend_one(db, participant_id, context, background_tasks, trigger="concept",
                                          dialogue_session_id=body.dialogue_session_id, progress_id=progress_id)
        except HTTPException as e:
            if e.status_code not in (404,):
                raise
            last_error = e.detail
            continue
        _neo4j_guard(store.set_recommend_checkpoint, participant_id, links)
        return {"status": "added", "progress": {**progress, "remaining": AUTO_STEP_LINKS}, "recommendation": result}
    return {"status": "not_found", "progress": progress, "detail": last_error}


@router.post("/concept/{concept_id}")
async def recommend_from_concept(
    concept_id: str,
    background_tasks: BackgroundTasks,
    progress_id: str | None = None,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
):
    """対話の締めくくりで加わった意味づけから、自動で1冊加える。"""
    context = _neo4j_guard(store.get_basis_context, participant_id, "concept", concept_id)
    if not context:
        raise HTTPException(status_code=404, detail="意味づけが見つかりません")
    return await _recommend_one(db, participant_id, context, background_tasks, trigger="concept",
                                progress_id=progress_id)


@router.get("/progress/{progress_id}")
async def recommend_progress(progress_id: str):
    """おすすめを探している途中の進み具合（画面の「本を探し中」の表示用）。まだ始まっていなければ pct なし。"""
    return progress.get(progress_id) or {"pct": None}


@router.post("/{recommendation_id}/removed")
def mark_recommendation_removed(recommendation_id: str, participant_id: str = Depends(resolve_participant_id)):
    """持ち主がおすすめの本を本棚から外したとき（本棚からの削除は /bookshelf/remove-book で行う）。"""
    if not _neo4j_guard(store.mark_removed, participant_id, recommendation_id):
        raise HTTPException(status_code=404, detail="おすすめが見つかりません")
    return {"status": "removed"}
