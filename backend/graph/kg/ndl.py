"""国立国会図書館（NDL）の書誌を確定スキーマの BookIn に変える。

使うのは NDL 自身の書誌（BibAdminResource が R100000002 のもの）だけ。NDL サーチは NII（CiNii）など
ほかの機関の書誌も一緒に返すが、それには典拠 ID がないので使わない。NDL の書誌がない本は
from_registered_book で、アプリが登録した書誌（SQLite の registered_books）から作る。

dcndl から取るもの:
  title       dcterms:title
  ndl_bib_id  dcterms:identifier（NDLBibID）
  pub_date    dcterms:date（"2013.12"）→ なければ dcterms:issued
  edition     dcndl:edition
  pages       dcterms:extent（"294p ; 19cm" → 294）
  著者        dcterms:creator/foaf:Agent（典拠 ID = auth/entity/ の番号、foaf:name、dcndl:transcription = 読み）
              役割と順番は dc:creator（「岸見一郎, 古賀史健 著」「岡本明 [ほか] 訳」）から取り、名前で突き合わせる
  件名        dcterms:subject/rdf:Description（auth/ndlsh/ と auth/ndlna/ の典拠 ID と rdf:value）
  分類        dcterms:subject の class/ndc9/ → なければ ndc10/ → なければ dc:subject（NDC8）
  出版者      dcterms:publisher/foaf:Agent/foaf:name（典拠 ID はない）
  シリーズ    作品のシリーズ: dcndl:volume があるとき、dc:title の rdf:value をシリーズ名、巻を ordinal にする。
              なければ書名から（graph/main_kg/book_features.py の series_name / volume_number）。
              dcndl:seriesTitle（「講談社文庫」などの叢書名）は Series にしない。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field

from lxml import etree

from graph.main_kg.book_features import (
    normalize_creator_name,
    series_name,
    split_creators,
    volume_number,
)

from .models import AuthorIn, BookIn, ContributorIn, NdcIn, PersonIn, PublisherIn, SeriesIn, SubjectIn

logger = logging.getLogger(__name__)

SRU_URL = "https://ndlsearch.ndl.go.jp/api/sru"
NDL_RECORD = "R100000002"

NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "dcterms": "http://purl.org/dc/terms/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcndl": "http://ndl.go.jp/dcndl/terms/",
    "foaf": "http://xmlns.com/foaf/0.1/",
}
_RDF_ABOUT = f"{{{NS['rdf']}}}about"
_RDF_RESOURCE = f"{{{NS['rdf']}}}resource"
_RDF_DATATYPE = f"{{{NS['rdf']}}}datatype"

# アプリの役割（book_features）→ 確定スキーマの CONTRIBUTED_BY.role
_CONTRIBUTOR_ROLE = {"translator": "translator", "editor": "editor", "illustrator": "illustrator"}
_KANJI_VOLUME = {"上": 1, "中": 2, "下": 3, "前": 1, "後": 2, "前編": 1, "後編": 2, "上巻": 1, "中巻": 2, "下巻": 3}


# ============================================================ 取得
# NDL サーチは短い間隔で続けて引くと 429（Too Many Requests）を返すので、
# プロセス全体で問い合わせの間隔を空け（既定3秒。環境変数 NDL_MIN_INTERVAL）、429・時間切れはやり直す。
_throttle_lock = threading.Lock()
_last_request = 0.0
MIN_INTERVAL = float(os.environ.get("NDL_MIN_INTERVAL", "3"))
RETRY_WAITS = (10.0, 30.0, 60.0)


def _wait_turn() -> None:
    global _last_request
    with _throttle_lock:
        wait = _last_request + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()


def fetch_sru(isbn: str, timeout: float = 90.0) -> bytes:
    """ISBN で NDL サーチ SRU を引き、応答（XML）をそのまま返す。429・時間切れは待ってやり直す。"""
    return query_sru(f'isbn="{isbn}"', 10, timeout=timeout)


def query_sru(cql: str, max_records: int, timeout: float = 90.0, start: int = 1) -> bytes:
    """CQL で NDL サーチ SRU を引き、応答（XML）をそのまま返す。429・時間切れは待ってやり直す。"""
    import httpx
    isbn = cql
    params = {"operation": "searchRetrieve", "query": cql, "maximumRecords": max_records,
              "recordSchema": "dcndl", "startRecord": max(1, int(start))}
    for attempt in range(len(RETRY_WAITS) + 1):
        _wait_turn()
        try:
            r = httpx.get(SRU_URL, params=params, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
            r.raise_for_status()
            return r.content
        except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.TransportError) as e:
            resp = getattr(e, "response", None)
            if resp is not None and resp.status_code not in (429,) and resp.status_code < 500:
                raise
            if attempt == len(RETRY_WAITS):
                raise
            retry_after = resp.headers.get("Retry-After") if resp is not None else None
            wait = float(retry_after) if retry_after and retry_after.isdigit() else RETRY_WAITS[attempt]
            logger.info("NDL サーチをやり直します（%s 秒後）query=%s: %s", wait, isbn, e)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def split_records(sru_xml: bytes) -> list[etree._Element]:
    """SRU の応答から、書誌レコード（rdf:RDF）を取り出す。"""
    root = etree.fromstring(sru_xml)
    out = []
    for el in root.iter():
        if not isinstance(el.tag, str) or etree.QName(el).localname != "recordData":
            continue
        if len(el):                                   # recordPacking=xml
            out.extend(list(el))
        elif (el.text or "").strip():                 # recordPacking=string（XML が文字列で入っている）
            out.append(etree.fromstring(el.text.strip().encode("utf-8")))
    return out


def pick_ndl_record(records: list[etree._Element]) -> etree._Element | None:
    """NDL 自身の書誌（R100000002）を選ぶ。なければ None。"""
    for rec in records:
        for adm in rec.iter(f"{{{NS['dcndl']}}}BibAdminResource"):
            if NDL_RECORD in (adm.get(_RDF_ABOUT) or ""):
                return rec
    return None


# ============================================================ 解析
@dataclass
class NdlAgent:
    auth_id: str | None
    name: str            # foaf:name（「岸見, 一郎, 1956-」）
    yomi: str | None     # dcndl:transcription


def isbn13(raw: str | None) -> str | None:
    """"978-4-478-02581-9" / "4-06-263924-X" → 13桁の ISBN。読めなければ None。"""
    d = re.sub(r"[^0-9Xx]", "", raw or "").upper()
    if len(d) == 13 and d.isdigit():
        return d
    if len(d) == 10:
        core = "978" + d[:9]
        check = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
        return core + str(check)
    return None


@dataclass
class NdlRecord:
    title: str
    ndl_bib_id: str | None
    pub_date: str | None
    edition: str | None
    pages: int | None
    agents: list[NdlAgent] = field(default_factory=list)
    creator_texts: list[str] = field(default_factory=list)   # dc:creator（役割つきの表記）
    subjects: list[tuple[str, str]] = field(default_factory=list)  # (典拠ID, 件名)
    ndc: str | None = None
    publisher: str | None = None
    title_value: str | None = None   # dc:title の rdf:value（巻を除いた書名）
    volume: str | None = None        # dcndl:volume
    series_title: str | None = None  # dcndl:seriesTitle（叢書名。Series にはしない）
    isbn: str | None = None          # dcterms:identifier（ISBN、13桁に直す）


def _text(el, path: str) -> str | None:
    v = el.findtext(path, namespaces=NS)
    return v.strip() if v and v.strip() else None


def _auth_id(uri: str | None) -> str | None:
    """http://id.ndl.go.jp/auth/entity/00419960 → 00419960（ndlsh・ndlna も同じ番号の体系）。"""
    m = re.search(r"id\.ndl\.go\.jp/auth/(?:entity|ndlsh|ndlna)/([0-9A-Za-z]+)", uri or "")
    return m.group(1) if m else None


def parse_pages(extent: str | None) -> int | None:
    """"294p ; 19cm" → 294、"xii, 294p" → 294。ページの数が読めなければ None。"""
    if not extent:
        return None
    m = re.search(r"(\d+)\s*p\b", unicodedata.normalize("NFKC", extent))
    return int(m.group(1)) if m else None


def parse_record(rec: etree._Element) -> NdlRecord:
    bib = next(rec.iter(f"{{{NS['dcndl']}}}BibResource"))
    ids = {(e.get(_RDF_DATATYPE) or "").rsplit("/", 1)[-1]: (e.text or "").strip()
           for e in bib.findall("dcterms:identifier", NS)}
    agents = []
    for ag in bib.findall("dcterms:creator/foaf:Agent", NS):
        agents.append(NdlAgent(auth_id=_auth_id(ag.get(_RDF_ABOUT)), name=_text(ag, "foaf:name") or "",
                               yomi=_text(ag, "dcndl:transcription")))
    subjects = []
    ndc9 = ndc10 = None
    for s in bib.findall("dcterms:subject", NS):
        res = s.get(_RDF_RESOURCE) or ""
        if "/class/ndc9/" in res:
            ndc9 = ndc9 or res.rsplit("/", 1)[1]
        elif "/class/ndc10/" in res:
            ndc10 = ndc10 or res.rsplit("/", 1)[1]
        for d in s.findall("rdf:Description", NS):
            aid = _auth_id(d.get(_RDF_ABOUT))
            label = _text(d, "rdf:value")
            if aid and label and (aid, label) not in subjects:
                subjects.append((aid, label))
    ndc8 = next((e.text.strip() for e in bib.findall("dc:subject", NS)
                 if (e.text or "").strip() and "NDC" in (e.get(_RDF_DATATYPE) or "")), None)
    return NdlRecord(
        isbn=isbn13(ids.get("ISBN")),
        title=_text(bib, "dcterms:title") or "",
        ndl_bib_id=ids.get("NDLBibID"),
        pub_date=_text(bib, "dcterms:date") or _text(bib, "dcterms:issued"),
        edition=_text(bib, "dcndl:edition"),
        pages=parse_pages(_text(bib, "dcterms:extent")),
        agents=agents,
        creator_texts=[e.text.strip() for e in bib.findall("dc:creator", NS) if (e.text or "").strip()],
        subjects=subjects,
        ndc=ndc9 or ndc10 or ndc8,
        publisher=_text(bib, "dcterms:publisher/foaf:Agent/foaf:name"),
        title_value=_text(bib, "dc:title/rdf:Description/rdf:value"),
        volume=_text(bib, "dcndl:volume/rdf:Description/rdf:value"),
        series_title=_text(bib, "dcndl:seriesTitle/rdf:Description/rdf:value"),
    )


# ============================================================ 著者の突き合わせ
_DATES = re.compile(r",?\s*\d{3,4}\s*-\s*(\d{3,4})?\s*$")
_SPLIT = re.compile(r"[\s,・=.＝]+")


def _strip_dates(s: str) -> str:
    return _DATES.sub("", unicodedata.normalize("NFKC", s or "")).strip(" ,")


def _tokens(s: str) -> list[str]:
    return [t for t in _SPLIT.split(unicodedata.normalize("NFKC", s or "")) if t]


def _is_japanese(s: str) -> bool:
    return bool(re.search(r"[぀-ヿ㐀-鿿]", s))


def agent_display_name(agent: NdlAgent) -> str:
    """foaf:name から表示用の名前。日本語は「岸見, 一郎」→「岸見一郎」、欧文は「Norman, Donald A.」→「Donald A. Norman」。"""
    name = _strip_dates(agent.name)
    parts = [p.strip() for p in name.split(",") if p.strip()]
    if len(parts) >= 2:
        if _is_japanese(parts[0]):
            return normalize_creator_name("".join(parts))
        return normalize_creator_name(" ".join(parts[1:] + parts[:1]))
    return normalize_creator_name(name)


def _same_person(display: str, agent: NdlAgent) -> bool:
    """dc:creator の名前（本に載っている表記）と、典拠の名前・読みが同じ人か。"""
    want = "".join(_tokens(display))
    want_set = sorted(_tokens(display))
    for cand in (agent.name, agent.yomi):
        if not cand:
            continue
        toks = _tokens(_strip_dates(cand))
        if not toks:
            continue
        if "".join(toks) == want or "".join(reversed(toks)) == want or sorted(toks) == want_set:
            return True
    return False


def creators_from_record(rec: NdlRecord) -> tuple[list[AuthorIn], list[ContributorIn]]:
    """典拠つきの著者（dcterms:creator）と、役割つきの表記（dc:creator）を突き合わせる。
    順番と役割は dc:creator に従う。dc:creator にない典拠の人は著者として後ろに足す。
    典拠のない人（dc:creator にだけいる人）は仮キー（name:名前）になる。"""
    listed = split_creators(", ".join(rec.creator_texts)) if rec.creator_texts else []
    agents = list(rec.agents)
    people: list[tuple[PersonIn, str]] = []
    for name, role in listed:
        hit = next((a for a in agents if _same_person(name, a)), None)
        if hit:
            agents.remove(hit)
        people.append((PersonIn(name=name, ndl_auth_id=hit.auth_id if hit else None,
                                yomi=_strip_dates(hit.yomi) if hit and hit.yomi else None), role))
    for a in agents:   # dc:creator に名前が出ていない典拠の人
        people.append((PersonIn(name=agent_display_name(a), ndl_auth_id=a.auth_id,
                                yomi=_strip_dates(a.yomi) if a.yomi else None), "author"))
    authors, contributors = [], []
    for order, (p, role) in enumerate(people):
        if role in _CONTRIBUTOR_ROLE:
            contributors.append(ContributorIn(person=p, role=_CONTRIBUTOR_ROLE[role], order=order))
        else:
            authors.append(AuthorIn(person=p, order=order))
    return authors, contributors


# ============================================================ BookIn にする
def _volume_ordinal(volume: str | None) -> int | None:
    if not volume:
        return None
    v = unicodedata.normalize("NFKC", volume).strip()
    if v in _KANJI_VOLUME:
        return _KANJI_VOLUME[v]
    m = re.search(r"\d+", v)
    return int(m.group(0)) if m else None


def series_from(title: str, title_value: str | None = None, volume: str | None = None) -> SeriesIn | None:
    """作品のシリーズ。NDL の巻（dcndl:volume）があればそれを、なければ書名から決める。"""
    if volume and title_value:
        return SeriesIn(title=normalize_creator_name(title_value), ordinal=_volume_ordinal(volume))
    name = series_name(title)
    if name:
        return SeriesIn(title=normalize_creator_name(name), ordinal=volume_number(title))
    return None


def book_from_record(isbn: str, rec: NdlRecord) -> BookIn:
    authors, contributors = creators_from_record(rec)
    return BookIn(
        isbn=isbn, title=rec.title, ndl_bib_id=rec.ndl_bib_id, pub_date=rec.pub_date, edition=rec.edition,
        pages=rec.pages, authors=authors, contributors=contributors,
        subjects=[SubjectIn(label=label, ndl_auth_id=aid) for aid, label in rec.subjects],
        ndc=NdcIn(code=rec.ndc) if rec.ndc else None,
        publisher=PublisherIn(name=rec.publisher) if rec.publisher else None,
        series=series_from(rec.title, rec.title_value, rec.volume),
    )


def from_registered_book(rb) -> BookIn:
    """NDL の書誌がない本: アプリが登録した書誌（SQLite の registered_books の行）から作る。典拠 ID はない。"""
    people = split_creators(rb.authors or "")
    authors = [AuthorIn(person=PersonIn(name=n), order=i) for i, (n, r) in enumerate(people)
               if r not in _CONTRIBUTOR_ROLE]
    contributors = [ContributorIn(person=PersonIn(name=n), role=_CONTRIBUTOR_ROLE[r], order=i)
                    for i, (n, r) in enumerate(people) if r in _CONTRIBUTOR_ROLE]
    return BookIn(
        isbn=rb.isbn, title=rb.title, pub_date=rb.published_year, pages=rb.pages or None,
        authors=authors, contributors=contributors,
        ndc=NdcIn(code=rb.ndc) if rb.ndc else None,
        publisher=PublisherIn(name=rb.publisher) if rb.publisher else None,
        series=series_from(rb.title or ""),
    )


def fetch_book(isbn: str) -> BookIn | None:
    """NDL 自身の書誌から BookIn を作る。NDL の書誌がなければ None。"""
    rec = pick_ndl_record(split_records(fetch_sru(isbn)))
    return book_from_record(isbn, parse_record(rec)) if rec is not None else None


# ============================================================ 書誌ノードから本を探す（推薦の候補）
SEARCH_INDEX = {"Person": "creator", "Subject": "subject", "NDC": "ndc", "Title": "title", "Word": "title"}
_search_cache: dict[tuple, tuple[float, list[BookIn]]] = {}
SEARCH_CACHE_SECONDS = 24 * 3600
SRU_MAX_REACHABLE = 500


def _total(sru_xml: bytes) -> int:
    m = re.search(rb"<numberOfRecords>(\d+)</numberOfRecords>", sru_xml)
    return int(m.group(1)) if m else 0


def search_books(label: str, value: str, limit: int = 10, ndc: str | None = None,
                 from_year: int | None = None, spread_seed: str | None = None) -> list[BookIn]:
    """書誌ノード（Person の名前・Subject の件名・NDC の分類記号）を持つ本を NDL から探す。
    label="Title" は、書名にその語を含む本（意味づけの検索語。graph/kg/recommender.py）。
    label="Word" は（旧版）、テーマの言葉を書名に含む本（ndc を渡せばその分類の中だけ。例 "913" で日本の小説）。
    from_year を渡せばその年以降に出た本だけ。NDL は書名の五十音順でしか返さないので、spread_seed を渡すと、
    全件の中のその値で決まる位置から取る（1ページ目だけだと「あ」で始まる本ばかりになるため。1回多く問い合わせる）。
    NDL 自身の書誌で ISBN のあるものだけを、最大 limit 冊返す。同じ問い合わせは1日のあいだ使い回す。"""
    index = SEARCH_INDEX[label]
    key = (index, value, limit, ndc, from_year, spread_seed)
    hit = _search_cache.get(key)
    if hit and time.time() - hit[0] < SEARCH_CACHE_SECONDS:
        return list(hit[1])
    value_q = value.replace('"', "")
    cql = f'{index}="{value_q}" AND mediatype="books"'
    if ndc:
        cql += f' AND ndc="{ndc.replace(chr(34), "")}"'
    if from_year:
        cql += f' AND from="{int(from_year)}"'
    page = min(50, limit * 4)
    raw = query_sru(cql, page)
    total = _total(raw)
    reachable = min(total, SRU_MAX_REACHABLE)   # NDL は先頭の500件までしか取れない（それより後ろは illegal startRecord）
    if spread_seed and reachable > page:
        import hashlib
        offset = int(hashlib.sha256(spread_seed.encode("utf-8")).hexdigest(), 16) % (reachable - page + 1)
        if offset:
            raw = query_sru(cql, page, start=1 + offset)
    recs = split_records(raw)
    out: list[BookIn] = []
    seen: set[str] = set()
    for rec in recs:
        if not any(NDL_RECORD in (adm.get(_RDF_ABOUT) or "")
                   for adm in rec.iter(f"{{{NS['dcndl']}}}BibAdminResource")):
            continue
        try:
            parsed = parse_record(rec)
        except StopIteration:
            continue
        if not parsed.isbn or parsed.isbn in seen or not parsed.title:
            continue
        seen.add(parsed.isbn)
        try:
            out.append(book_from_record(parsed.isbn, parsed))
        except Exception as e:  # noqa: BLE001 - 1冊の書誌が読めなくても続ける
            logger.info("NDL の書誌を読めませんでした %s: %s", parsed.isbn, e)
        if len(out) >= limit:
            break
    _search_cache[key] = (time.time(), out)
    _totals[(label, value)] = total
    return list(out)


_totals: dict[tuple[str, str], int] = {}


def search_total(label: str, value: str) -> int | None:
    """直前に search_books で探したときの NDL の総件数（numberOfRecords）。推薦の idf に使う（第4部 4.4.1）。"""
    return _totals.get((label, value))
