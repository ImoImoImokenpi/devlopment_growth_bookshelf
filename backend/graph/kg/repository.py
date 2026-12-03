"""知識グラフのリポジトリ層（書誌層・配置層・意味づけ層・推薦）。

決まり（docs/knowledge_graph_schema.md の「確定スキーマ」）:
  1. 削除しない。配置層の関係は valid_to、Meaning は invalid_at、所持は removed_at を設定する。削除の関数はない。
  2. Meaning は DERIVED_FROM を1本以上持つ。発話IDが空なら MissingUtteranceError。
     根拠にできるのは、その利用者の対話の持ち主の発言（speaker = "user"）だけ（ForeignUtteranceError）。
  3. kind ごとの ABOUT_BOOK・EXPRESSES の数を検証する（MeaningShapeError）。
  4. 本人の修正は revise_meaning: 新しい Meaning を作り、SUPERSEDES で古い方につなぎ、古い方に invalid_at。
  5. 推薦の根拠は status="confirmed" かつ invalid_at が null の Meaning だけ（GroundingError）。
  6. ADJACENT_TO は ISBN の小さい方 → 大きい方の片方向だけ保存し、検索では向きを無視する。
  7. update_shelf_state は、なくなった PLACED_IN / ADJACENT_TO / IN_GROUP に valid_to を付け、
     新しく生まれたものだけを作る。変わっていないものは触らない。
  8. 書誌ノードは一意キーで MERGE する。典拠 ID がなければ "name:名前" などの仮キー（models.fallback_key）。
  9. 日時はすべて UTC の datetime で保存する。

1つの関数で実行する Cypher は1つだけ。検証が要る関数は、同じクエリの中で先に条件を調べ、
通らなければ何も書かずに理由を返す（OPTIONAL CALL / 条件つきの CALL）。それを見て Python 側で例外にする。

仕様に足したもの（仕様に書かれていないが必要なもの）:
  - (Session)-[:HELD_BY]->(User): 対話がどの利用者のものかを表す（Meaning の HELD_BY と同じ名前）
  - WRITTEN_BY.order / CONTRIBUTED_BY.order: 書誌に載っている著者の順
  - IN_GROUP.shelf_id: どの本棚のまとまりか（ADJACENT_TO.shelf_id と同じ考え方）
  - Meaning.decided_at: 確認・却下した時刻（get_graph_as_of でその時点の status を出すため）
  - Recommendation.responded_at: 反応を記録した時刻
  - Meaning.quote_text: 根拠の発話からの抜き出し（推薦理由の引用に使う）

利用者をまたがない: 本と書誌ノードは全員で共有するが、意味づけ・テーマ・並びはその人のもの。
  意味づけ・テーマ・隣どうしをたどるクエリは、必ず HELD_BY・HAS_SHELF で本人に絞る。
  テーマは人ごと: ほかの利用者の意味づけが表しているテーマにはつなげない（ForeignThemeError）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from neo4j import Driver, RoutingControl

from .config import QuestionWeights, load_question_weights
from .db import check_database
from .errors import (
    ForeignThemeError,
    ForeignUtteranceError,
    GroundingError,
    InvalidStateError,
    MeaningShapeError,
    MissingUtteranceError,
    NotFoundError,
    OwnershipError,
)
from .embedding import DEFAULT_MODEL, LEGACY_PROP, embedding_prop
from .models import (
    MEANING_SHAPE,
    VIA_KEYS,
    AskedAboutIn,
    BookDetailOut,
    BookIn,
    BookStatus,
    Candidate,
    Condition,
    GraphSnapshot,
    MeaningIn,
    MeaningOut,
    MeaningStatus,
    QuestionTarget,
    RecommendationIn,
    RecommendationOut,
    ResponseIn,
    SessionOut,
    ShelfStateIn,
    ShelfStateResult,
    CueOut,
    Speaker,
    UtteranceOut,
    UtteranceType,
    ndc_chain,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(v: datetime | None) -> datetime:
    if v is None:
        return utc_now()
    if v.tzinfo is None or v.utcoffset() is None:
        raise ValueError("日時にはタイムゾーンを付けてください")
    return v.astimezone(timezone.utc)


def _native(v: Any) -> Any:
    """Neo4j の値（DateTime・Date など）を Python の値に。"""
    if hasattr(v, "to_native"):
        n = v.to_native()
        return n.astimezone(timezone.utc) if isinstance(n, datetime) and n.tzinfo else n
    if isinstance(v, list):
        return [_native(x) for x in v]
    if isinstance(v, dict):
        return {k: _native(x) for k, x in v.items()}
    return v


# Meaning を返すときの共通の RETURN（m と、そのつながり）
# m{.*} はサブクエリの中で書き換えた値を返さないことがある（Neo4j 2026.03 で確認）ので properties(m) を使う
_MEANING_FIELDS = """
    properties(m) AS m,
    COLLECT { MATCH (m)-[ab:ABOUT_BOOK]->(b:Book) WHERE coalesce(ab.status, 'proposed') <> 'rejected'
              RETURN b.isbn ORDER BY b.isbn } AS book_isbns,
    COLLECT { MATCH (m)-[ab:ABOUT_BOOK]->(b:Book) RETURN [b.isbn, coalesce(ab.status, 'proposed')] } AS book_status,
    COLLECT { MATCH (m)-[:EXPRESSES]->(t:Theme) RETURN t.id ORDER BY t.id } AS theme_ids,
    COLLECT { MATCH (m)-[:ALIGNED_WITH]->(sj:Subject) RETURN sj.ndl_auth_id ORDER BY sj.ndl_auth_id } AS aligned_subjects,
    COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance) RETURN x.id ORDER BY x.id } AS utterance_ids,
    head(COLLECT { MATCH (m)-[:HELD_BY]->(hu:User) RETURN hu.id }) AS user_id,
    head(COLLECT { MATCH (m)-[:SUPERSEDES]->(o:Meaning) RETURN o.id }) AS supersedes
"""

# Meaning を作る部分（create_meaning と revise_meaning で共通）。u（User）が見えているところで使う。
_CREATE_MEANING = """
    CREATE (m:Meaning {
        id: $mid, kind: $kind, reason_text: $reason_text, polarity: $polarity,
        confidence: $confidence, status: $status, valid_from: $valid_from, created_at: $at,
        quote_text: $quote_text, theme_label: $theme_label, theme_kind: $theme_kind, decided_at: $decided_at,
        phase: $phase, reason_type: $reason_type,
        basis: CASE size([i IN $isbns WHERE EXISTS {
                   MATCH (u)-[o:OWNS]->(:Book {isbn: i}) WHERE o.removed_at IS NULL AND o.read_status = 'unread' }])
               WHEN 0 THEN 'experience' WHEN size($isbns) THEN 'expectation' ELSE 'mixed' END
    })
    CREATE (m)-[:HELD_BY]->(u)
    WITH *
    CALL (m, u) {
        UNWIND $isbns AS i MATCH (b:Book {isbn: i})
        CREATE (m)-[:ABOUT_BOOK {status: $book_status, decided_at: $decided_at,
                                 basis: CASE WHEN EXISTS { MATCH (u)-[o:OWNS]->(b)
                                                           WHERE o.removed_at IS NULL AND o.read_status = 'unread' }
                                             THEN 'expectation' ELSE 'experience' END}]->(b)
    }
    CALL (m) {
        UNWIND $themes AS t
        MERGE (th:Theme {id: t.id})
            ON CREATE SET th.label = t.label, th.kind = t.kind, th.__EMB__ = t.embedding
        CREATE (m)-[:EXPRESSES]->(th)
    }
    CALL (m) { UNWIND $utterance_ids AS i MATCH (x:Utterance {id: i}) CREATE (m)-[:DERIVED_FROM]->(x) }
"""

# 本ごとの状態から Meaning の状態を決め直す（m が見えているところで使う）。
#   1冊でも confirmed → confirmed。確認待ちがなく confirmed もない → rejected にして invalid_at を付ける。
#   本のない Meaning（value）は変えない。
_RECOMPUTE_STATUS = """
    WITH m, m.status AS before,
         COUNT { MATCH (m)-[ab:ABOUT_BOOK]->() WHERE ab.status = 'confirmed' } AS nconf,
         COUNT { MATCH (m)-[ab:ABOUT_BOOK]->() WHERE coalesce(ab.status, 'proposed') = 'proposed' } AS npend,
         COUNT { (m)-[:ABOUT_BOOK]->() } AS nbooks
    CALL (m, before, nconf, npend, nbooks) {
        WITH * WHERE nbooks > 0 AND m.invalid_at IS NULL
        SET m.status = CASE WHEN nconf > 0 THEN 'confirmed' WHEN npend = 0 THEN 'rejected' ELSE m.status END,
            m.decided_at = CASE WHEN before = 'proposed' AND (nconf > 0 OR npend = 0) THEN $at
                                ELSE m.decided_at END,
            m.invalid_at = CASE WHEN nconf = 0 AND npend = 0 THEN $at ELSE m.invalid_at END
    }
    WITH m, before
"""

# 意味づけの材料を確かめる式（u が見えているところで使う）
_MEANING_CHECKS = """
    [i IN $utterance_ids WHERE NOT EXISTS {
        MATCH (:Utterance {id: i, speaker: 'user'})-[:SAID_IN]->(:Session)-[:HELD_BY]->(u) }] AS bad_utterances,
    [i IN $isbns WHERE NOT EXISTS {
        MATCH (u)-[o:OWNS]->(:Book {isbn: i}) WHERE o.removed_at IS NULL }] AS bad_books,
    [t IN $themes WHERE EXISTS {
        MATCH (:Theme {id: t.id})<-[:EXPRESSES]-(:Meaning)-[:HELD_BY]->(other:User) WHERE other <> u }
     | t.id] AS bad_themes
"""


def path_keys(paths_json: str | None, anchor_isbn: str | None) -> list[str]:
    """推薦の経路（Recommendation.paths の JSON）→ 起点の本から出ている経路のキー "起点のISBN|経由ノード"
    （経由ノードは候補の本の1つ手前のノード。例 "9784…|Person:00104237"・"9784…|Term:転職"）。"""
    import json as _json
    try:
        paths = _json.loads(paths_json or "[]")
    except ValueError:
        return []
    out = []
    for p in paths:
        nodes = p.get("nodes") or []
        if len(nodes) < 2 or (anchor_isbn and p.get("anchor_isbn") != anchor_isbn):
            continue
        k = f"{p.get('anchor_isbn')}|{nodes[-2]}"
        if k not in out:
            out.append(k)
    return out


class KnowledgeGraphRepository:
    def __init__(self, driver: Driver, database: str, *, production: bool = False,
                 weights: QuestionWeights | None = None, embedding_model: str | None = None) -> None:
        self._driver = driver
        self._db = check_database(database, production)
        self._weights = weights
        self._embedding_model = embedding_model

    # ------------------------------------------------------------ 埋め込みのプロパティ（モデルごと）
    @property
    def embedding_model(self) -> str:
        """Theme・Subject の埋め込みを読み書きするモデル（既定は config/meaning.json の embedding_model）。"""
        if self._embedding_model is None:
            from .config import load_meaning_settings
            self._embedding_model = load_meaning_settings().embedding_model
        return self._embedding_model

    def _emb_set(self, model: str | None = None) -> str:
        return embedding_prop(model or self.embedding_model)

    def _emb_get(self, var: str, model: str | None = None) -> str:
        """読む式。MiniLM のときは前の版の `embedding` も代わりに読む。"""
        prop = embedding_prop(model or self.embedding_model)
        if prop == embedding_prop(DEFAULT_MODEL):
            return f"coalesce({var}.{prop}, {var}.{LEGACY_PROP})"
        return f"{var}.{prop}"

    def _create_meaning(self) -> str:
        return _CREATE_MEANING.replace("__EMB__", self._emb_set())

    # ------------------------------------------------------------ 実行
    def _run(self, query: str, params: dict[str, Any] | None = None, *, read: bool = False) -> list[dict]:
        records, _, _ = self._driver.execute_query(
            query, params or {}, database_=self._db,
            routing_=RoutingControl.READ if read else RoutingControl.WRITE,
        )
        return [_native(dict(r)) for r in records]

    # ================================================================ 利用者・本棚・所持
    def upsert_user(self, user_id: str, condition: Condition | str) -> dict:
        rows = self._run(
            "MERGE (u:User {id: $id}) SET u.condition = $condition RETURN u{.*} AS u",
            {"id": user_id, "condition": Condition(condition).value},
        )
        return rows[0]["u"]

    def upsert_shelf(self, user_id: str, shelf_id: str, name: str) -> dict:
        rows = self._run(
            """
            MATCH (u:User {id: $uid})
            MERGE (s:Shelf {id: $sid}) SET s.name = $name
            MERGE (u)-[:HAS_SHELF]->(s)
            RETURN s{.*} AS s
            """,
            {"uid": user_id, "sid": shelf_id, "name": name},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        return rows[0]["s"]

    def set_ownership_states(self, user_id: str, states: list[dict]) -> int:
        """所持中の OWNS に読了状態を写す（read_status.py）。states: [{isbn, read_status, read_status_at, acquired_via}]"""
        rows = self._run(
            """
            UNWIND $states AS st
            MATCH (:User {id: $uid})-[o:OWNS]->(:Book {isbn: st.isbn}) WHERE o.removed_at IS NULL
            SET o.read_status = st.read_status, o.read_status_at = st.read_status_at, o.acquired_via = st.acquired_via
            RETURN count(o) AS n
            """,
            {"uid": user_id, "states": [{**s, "read_status_at": _utc(s["read_status_at"]) if s.get("read_status_at")
                                        else None} for s in states]},
        )
        return rows[0]["n"] if rows else 0

    def expectation_meanings(self, user_id: str, isbn: str) -> list[dict]:
        """その本についての、有効な期待の意味づけ（その本の ABOUT_BOOK.basis = expectation）: id・kind・text。
        読み終えたときの問いに使う。"""
        return self._run(
            """
            MATCH (:User {id: $uid})<-[:HELD_BY]-(m:Meaning)-[ab:ABOUT_BOOK]->(:Book {isbn: $isbn})
            WHERE coalesce(ab.basis, m.basis) = 'expectation' AND m.invalid_at IS NULL AND m.status <> 'rejected'
              AND coalesce(ab.status, 'proposed') <> 'rejected'
            RETURN m.id AS id, m.kind AS kind, coalesce(m.reason_text, m.theme_label) AS text
            ORDER BY m.created_at
            """,
            {"uid": user_id, "isbn": isbn}, read=True,
        )

    def add_ownership(self, user_id: str, isbn: str, since: datetime | None = None) -> bool:
        """所持を始める。すでに所持中なら何もしない（False）。手放したあとなら新しい OWNS を作る。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid}), (b:Book {isbn: $isbn})
            WITH u, b, EXISTS { MATCH (u)-[o:OWNS]->(b) WHERE o.removed_at IS NULL } AS owning
            CALL (u, b, owning) { WITH * WHERE NOT owning CREATE (u)-[:OWNS {since: $at}]->(b) }
            RETURN NOT owning AS created
            """,
            {"uid": user_id, "isbn": isbn, "at": _utc(since)},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} または本 {isbn!r} がありません")
        return rows[0]["created"]

    def end_ownership(self, user_id: str, isbn: str, at: datetime | None = None) -> bool:
        """所持をやめる（OWNS に removed_at を付ける。消さない）。所持中でなければ False。"""
        rows = self._run(
            """
            MATCH (:User {id: $uid})-[o:OWNS]->(:Book {isbn: $isbn})
            WHERE o.removed_at IS NULL
            SET o.removed_at = $at
            RETURN count(o) AS n
            """,
            {"uid": user_id, "isbn": isbn, "at": _utc(at)},
        )
        return bool(rows and rows[0]["n"])

    def owned_isbns(self, user_id: str) -> list[str]:
        """今所持している本（removed_at のない OWNS）の ISBN。"""
        rows = self._run(
            """
            MATCH (:User {id: $uid})-[o:OWNS]->(b:Book) WHERE o.removed_at IS NULL
            RETURN DISTINCT b.isbn AS isbn ORDER BY isbn
            """,
            {"uid": user_id}, read=True,
        )
        return [r["isbn"] for r in rows]

    # ================================================================ 書誌
    def existing_isbns(self, isbns: list[str]) -> list[str]:
        """渡した ISBN のうち、Book がすでにあるもの。"""
        rows = self._run(
            "UNWIND $isbns AS i MATCH (b:Book {isbn: i}) RETURN b.isbn AS isbn",
            {"isbns": list(dict.fromkeys(isbns))}, read=True,
        )
        return [r["isbn"] for r in rows]

    def find_person_keys_by_name(self, names: list[str]) -> dict[str, str]:
        """名前から、典拠 ID を持つ Person の一意キーを探す（同じ名前の典拠が1人だけのときに限る）。
        NDL の書誌がない本の著者を、ほかの本で典拠 ID が分かっている人に寄せるために使う。"""
        rows = self._run(
            """
            UNWIND $names AS n
            MATCH (p:Person {name: n}) WHERE NOT p.ndl_auth_id STARTS WITH 'name:'
            WITH n, collect(p.ndl_auth_id) AS keys
            WHERE size(keys) = 1
            RETURN n AS name, keys[0] AS key
            """,
            {"names": list(dict.fromkeys(names))}, read=True,
        )
        return {r["name"]: r["key"] for r in rows}

    def get_book_detail(self, isbn: str) -> BookDetailOut | None:
        """本の詳細パネル用の書誌（著者は書誌の順、役割つき）。Book がなければ None。"""
        rows = self._run(
            """
            MATCH (b:Book {isbn: $isbn})
            RETURN b{.isbn, .title, .ndl_bib_id, .pub_date, .edition, .pages} AS book,
                   COLLECT { MATCH (b)-[w:WRITTEN_BY|CONTRIBUTED_BY]->(p:Person)
                             RETURN {name: p.name, ndl_auth_id: p.ndl_auth_id, yomi: p.yomi, order: w.order,
                                     role: CASE type(w) WHEN 'WRITTEN_BY' THEN 'author' ELSE w.role END}
                             ORDER BY coalesce(w.order, 999), p.name } AS creators,
                   head(COLLECT { MATCH (b)-[:PUBLISHED_BY]->(x:Publisher) RETURN x.name }) AS publisher,
                   head(COLLECT { MATCH (b)-[:CLASSIFIED_AS]->(n:NDC) RETURN n.code }) AS ndc,
                   COLLECT { MATCH (b)-[:HAS_SUBJECT]->(s:Subject)
                             RETURN {label: s.label, ndl_auth_id: s.ndl_auth_id} ORDER BY s.label } AS subjects,
                   head(COLLECT { MATCH (b)-[r:PART_OF_SERIES]->(s:Series)
                                  RETURN {title: s.title, ordinal: r.ordinal} }) AS series
            """,
            {"isbn": isbn}, read=True,
        )
        if not rows:
            return None
        r = rows[0]
        series = r["series"] or {}
        return BookDetailOut(**{k: v for k, v in r["book"].items() if v is not None},
                             creators=r["creators"], publisher=r["publisher"], ndc=r["ndc"],
                             subjects=r["subjects"], series_title=series.get("title"),
                             series_ordinal=series.get("ordinal"))

    def upsert_book(self, book: BookIn) -> str:
        """Book と、著者・寄与者・件名・分類・出版者・シリーズをまとめて MERGE する（ルール8）。
        書誌の関係は MERGE で足すだけで、前の関係は外さない（ルール1）。"""
        chain = ndc_chain(book.ndc.code) if book.ndc else []
        if chain and book.ndc and book.ndc.label:
            chain[-1]["label"] = book.ndc.label
        params = {
            "isbn": book.isbn, "title": book.title, "ndl_bib_id": book.ndl_bib_id,
            "pub_date": book.pub_date, "edition": book.edition, "pages": book.pages,
            "authors": [{"key": a.person.key, "name": a.person.name, "yomi": a.person.yomi,
                         "wikidata_id": a.person.wikidata_id, "order": a.order} for a in book.authors],
            "contributors": [{"key": c.person.key, "name": c.person.name, "yomi": c.person.yomi,
                              "wikidata_id": c.person.wikidata_id, "role": c.role, "order": c.order}
                             for c in book.contributors],
            "subjects": [{"key": s.key, "label": s.label} for s in book.subjects],
            "ndc": [{"code": c["code"], "level": c["level"], "label": c.get("label")} for c in chain],
            "ndc_leaf": [chain[-1]["code"]] if chain else [],
            "publisher": [{"key": book.publisher.key, "name": book.publisher.name}] if book.publisher else [],
            "series": [{"key": book.series.key, "title": book.series.title, "ordinal": book.series.ordinal}]
            if book.series else [],
        }
        self._run(
            """
            MERGE (b:Book {isbn: $isbn})
            SET b.title = $title,
                b.ndl_bib_id = coalesce($ndl_bib_id, b.ndl_bib_id),
                b.pub_date = coalesce($pub_date, b.pub_date),
                b.edition = coalesce($edition, b.edition),
                b.pages = coalesce($pages, b.pages)
            WITH b
            CALL (b) {
                UNWIND $authors AS a
                MERGE (p:Person {ndl_auth_id: a.key}) ON CREATE SET p.name = a.name
                SET p.yomi = coalesce(p.yomi, a.yomi), p.wikidata_id = coalesce(p.wikidata_id, a.wikidata_id)
                MERGE (b)-[w:WRITTEN_BY]->(p)
                SET w.order = a.order
            }
            CALL (b) {
                UNWIND $contributors AS c
                MERGE (p:Person {ndl_auth_id: c.key}) ON CREATE SET p.name = c.name
                SET p.yomi = coalesce(p.yomi, c.yomi), p.wikidata_id = coalesce(p.wikidata_id, c.wikidata_id)
                MERGE (b)-[w:CONTRIBUTED_BY {role: c.role}]->(p)
                SET w.order = c.order
            }
            CALL (b) {
                UNWIND $subjects AS s
                MERGE (x:Subject {ndl_auth_id: s.key}) ON CREATE SET x.label = s.label
                MERGE (b)-[:HAS_SUBJECT]->(x)
            }
            CALL (b) {
                UNWIND $ndc AS n
                MERGE (x:NDC {code: n.code}) ON CREATE SET x.level = n.level
                SET x.label = coalesce(n.label, x.label)
            }
            CALL (b) {
                UNWIND range(1, size($ndc) - 1) AS i
                MATCH (lo:NDC {code: $ndc[i].code}), (hi:NDC {code: $ndc[i - 1].code})
                MERGE (lo)-[:BROADER]->(hi)
            }
            CALL (b) {
                UNWIND $ndc_leaf AS code
                MATCH (x:NDC {code: code})
                MERGE (b)-[:CLASSIFIED_AS]->(x)
            }
            CALL (b) {
                UNWIND $publisher AS pub
                MERGE (x:Publisher {ndl_auth_id: pub.key}) ON CREATE SET x.name = pub.name
                MERGE (b)-[r:PUBLISHED_BY]->(x)
                SET r.pub_date = $pub_date
            }
            CALL (b) {
                UNWIND $series AS s
                MERGE (x:Series {id: s.key}) ON CREATE SET x.title = s.title
                MERGE (b)-[r:PART_OF_SERIES]->(x)
                SET r.ordinal = s.ordinal
            }
            RETURN b.isbn AS isbn
            """,
            params,
        )
        return book.isbn

    # ================================================================ 配置
    def update_shelf_state(self, state: ShelfStateIn) -> ShelfStateResult:
        """本棚の今の並びを渡すと、差分だけを反映する（ルール6・7）。
        並べる本・まとめる本は、その利用者が所持中でなければならない（OwnershipError）。"""
        at = _utc(state.at)
        placements, pairs = [], set()
        for tier, row in enumerate(state.tiers):
            for pos, isbn in enumerate(row):
                if isbn is None:
                    continue
                placements.append({"isbn": isbn, "tier": tier, "position": pos})
                right = row[pos + 1] if pos + 1 < len(row) else None
                if right is not None and right != isbn:
                    pairs.add(tuple(sorted((isbn, right))))   # 片方向だけ（小さい ISBN → 大きい ISBN）
        memberships = [{"isbn": i, "group_id": g.id} for g in state.groups for i in dict.fromkeys(g.isbns)]
        isbns = list(dict.fromkeys([p["isbn"] for p in placements] + [m["isbn"] for m in memberships]))
        rows = self._run(
            """
            MATCH (u:User {id: $uid})-[:HAS_SHELF]->(s:Shelf {id: $sid})
            WITH u, s, [i IN $isbns WHERE NOT EXISTS {
                MATCH (u)-[o:OWNS]->(:Book {isbn: i}) WHERE o.removed_at IS NULL }] AS missing
            WITH u, s, missing, size(missing) = 0 AS ok
            CALL (s, ok) {
                WITH * WHERE ok
                OPTIONAL MATCH (b:Book)-[r:PLACED_IN]->(s)
                WHERE r.valid_to IS NULL
                  AND NOT {isbn: b.isbn, tier: r.tier, position: r.position} IN $placements
                SET r.valid_to = $at
                RETURN count(r) AS placed_closed
            }
            CALL (s, ok) {
                WITH * WHERE ok
                UNWIND $placements AS p
                MATCH (b:Book {isbn: p.isbn})
                WITH s, b, p WHERE NOT EXISTS {
                    MATCH (b)-[r:PLACED_IN {tier: p.tier, position: p.position}]->(s) WHERE r.valid_to IS NULL }
                CREATE (b)-[:PLACED_IN {tier: p.tier, position: p.position, valid_from: $at}]->(s)
                RETURN count(*) AS placed_created
            }
            CALL (s, ok) {
                WITH * WHERE ok
                OPTIONAL MATCH (a:Book)-[r:ADJACENT_TO {shelf_id: s.id}]->(b:Book)
                WHERE r.valid_to IS NULL
                  AND NOT [a.isbn, b.isbn] IN $pairs AND NOT [b.isbn, a.isbn] IN $pairs
                SET r.valid_to = $at
                RETURN count(r) AS adjacent_closed
            }
            CALL (s, ok) {
                WITH * WHERE ok
                UNWIND $pairs AS p
                MATCH (a:Book {isbn: p[0]}), (b:Book {isbn: p[1]})
                WITH s, a, b WHERE NOT EXISTS {
                    MATCH (a)-[r:ADJACENT_TO {shelf_id: s.id}]-(b) WHERE r.valid_to IS NULL }
                CREATE (a)-[:ADJACENT_TO {shelf_id: s.id, valid_from: $at}]->(b)
                RETURN count(*) AS adjacent_created
            }
            CALL (ok) {
                WITH * WHERE ok
                UNWIND $groups AS g
                MERGE (x:Group {id: g.id}) SET x.label = g.label
            }
            CALL (s, ok) {
                WITH * WHERE ok
                OPTIONAL MATCH (b:Book)-[r:IN_GROUP {shelf_id: s.id}]->(g:Group)
                WHERE r.valid_to IS NULL AND NOT {isbn: b.isbn, group_id: g.id} IN $memberships
                SET r.valid_to = $at
                RETURN count(r) AS group_closed
            }
            CALL (s, ok) {
                WITH * WHERE ok
                UNWIND $memberships AS mb
                MATCH (b:Book {isbn: mb.isbn}), (g:Group {id: mb.group_id})
                WITH s, b, g WHERE NOT EXISTS {
                    MATCH (b)-[r:IN_GROUP {shelf_id: s.id}]->(g) WHERE r.valid_to IS NULL }
                CREATE (b)-[:IN_GROUP {shelf_id: s.id, valid_from: $at}]->(g)
                RETURN count(*) AS group_created
            }
            RETURN missing, placed_closed, placed_created, adjacent_closed, adjacent_created,
                   group_closed, group_created
            """,
            {"uid": state.user_id, "sid": state.shelf_id, "isbns": isbns, "placements": placements,
             "pairs": [list(p) for p in sorted(pairs)], "memberships": memberships,
             "groups": [{"id": g.id, "label": g.label} for g in state.groups], "at": at},
        )
        if not rows:
            raise NotFoundError(f"利用者 {state.user_id!r} の本棚 {state.shelf_id!r} がありません")
        row = rows[0]
        if row["missing"]:
            raise OwnershipError(f"所持していない本は並べられません: {row['missing']}")
        return ShelfStateResult(**{k: v for k, v in row.items() if k != "missing"})

    # ================================================================ 対話
    def create_session(self, user_id: str, *, session_id: str | None = None,
                       condition: Condition | str | None = None, started_at: datetime | None = None,
                       asked_about: list[AskedAboutIn] | None = None) -> SessionOut:
        """対話を始める。condition がなければ利用者の condition を写す。
        asked_about: 最初に尋ねた本と、その組の説明可能度（ASKED_ABOUT）。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})
            WITH u, coalesce($condition, u.condition) AS condition
            CREATE (s:Session {id: $id, started_at: $at, condition: condition})
            CREATE (s)-[:HELD_BY]->(u)
            WITH s, u
            CALL (s) {
                UNWIND $asked AS a
                MATCH (b:Book {isbn: a.isbn})
                CREATE (s)-[:ASKED_ABOUT {explainability: a.explainability}]->(b)
            }
            RETURN s{.*} AS s, u.id AS user_id
            """,
            {"uid": user_id, "id": session_id or str(uuid.uuid4()), "at": _utc(started_at),
             "condition": Condition(condition).value if condition else None,
             "asked": [a.model_dump() for a in asked_about or []]},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        return SessionOut(user_id=rows[0]["user_id"], **rows[0]["s"])

    def end_session(self, session_id: str, ended_at: datetime | None = None) -> SessionOut:
        rows = self._run(
            """
            MATCH (s:Session {id: $id})-[:HELD_BY]->(u:User)
            SET s.ended_at = coalesce(s.ended_at, $at)
            RETURN s{.*} AS s, u.id AS user_id
            """,
            {"id": session_id, "at": _utc(ended_at)},
        )
        if not rows:
            raise NotFoundError(f"対話 {session_id!r} がありません")
        return SessionOut(user_id=rows[0]["user_id"], **rows[0]["s"])

    def add_utterance(self, session_id: str, speaker: Speaker | str, text: str, *,
                      utterance_id: str | None = None, created_at: datetime | None = None,
                      type: UtteranceType | str = UtteranceType.SPEECH, cluster_id: str | None = None) -> UtteranceOut:
        """発話を足す。turn はその対話の中の順番（1から）。
        type: speech（話した内容）/ selection（選択肢を選んだ操作。選んだ文を text に入れる）/ edit（自由記述での修正）。
        selection と edit は持ち主の操作なので speaker は user にする。"""
        type = UtteranceType(type).value
        if type != UtteranceType.SPEECH.value and Speaker(speaker).value != Speaker.USER.value:
            raise ValueError("選択・自由記述の発話は持ち主（user）のものだけです")
        rows = self._run(
            """
            MATCH (s:Session {id: $sid})
            WITH s, COUNT { (:Utterance)-[:SAID_IN]->(s) } AS n
            CREATE (x:Utterance {id: $id, speaker: $speaker, text: $text, turn: n + 1, created_at: $at,
                                 type: $type, cluster_id: $cluster_id})
            CREATE (x)-[:SAID_IN]->(s)
            RETURN x{.*} AS x
            """,
            {"sid": session_id, "id": utterance_id or str(uuid.uuid4()), "speaker": Speaker(speaker).value,
             "text": text, "at": _utc(created_at), "type": type, "cluster_id": cluster_id},
        )
        if not rows:
            raise NotFoundError(f"対話 {session_id!r} がありません")
        return UtteranceOut(session_id=session_id, **{k: v for k, v in rows[0]["x"].items() if k != "cluster_id"})

    # ================================================================ 意味づけ
    @staticmethod
    def _validate_meaning(m: MeaningIn) -> None:
        ids = [i for i in m.utterance_ids if isinstance(i, str) and i.strip()]
        if not ids or len(ids) != len(m.utterance_ids):
            raise MissingUtteranceError("Meaning には根拠の発話ID（DERIVED_FROM）が1つ以上必要です")
        low, high, themes = MEANING_SHAPE[m.kind]
        n_books = len(m.book_isbns)
        n_themes = len(m.themes) + (1 if (m.theme_label or "").strip() else 0)
        if n_books < low or (high is not None and n_books > high) or n_themes != themes:
            want = f"{low}冊" if high == low else f"{low}冊以上"
            raise MeaningShapeError(
                f"kind={m.kind} は 本{want}・テーマ{themes}つ です（渡されたのは 本{n_books}冊・テーマ{n_themes}つ）")
        if len(set(m.book_isbns)) != len(m.book_isbns):
            raise MeaningShapeError("同じ本を2回つなぐことはできません")

    def _meaning_params(self, m: MeaningIn, at: datetime, status: str) -> dict:
        return {
            "mid": str(uuid.uuid4()), "kind": m.kind, "reason_text": m.reason_text, "polarity": m.polarity,
            "confidence": m.confidence, "status": status, "quote_text": m.quote_text,
            "theme_label": (m.theme_label or "").strip() or None, "theme_kind": m.theme_kind, "phase": m.phase,
            "reason_type": m.reason_type,
            "book_status": "confirmed" if status == MeaningStatus.CONFIRMED.value else "proposed",
            "decided_at": at if status == MeaningStatus.CONFIRMED.value else None,
            "valid_from": _utc(m.valid_from) if m.valid_from else at, "at": at,
            "isbns": list(m.book_isbns), "utterance_ids": list(dict.fromkeys(m.utterance_ids)),
            "themes": [{"id": t.id or str(uuid.uuid4()), "label": t.label, "kind": t.kind,
                        "embedding": t.embedding} for t in m.themes],
        }

    @staticmethod
    def _meaning_out(row: dict) -> MeaningOut:
        return MeaningOut(**{k: v for k, v in row["m"].items()}, book_isbns=row["book_isbns"],
                          book_status=dict(row["book_status"]), theme_ids=row["theme_ids"],
                          aligned_subjects=row["aligned_subjects"], utterance_ids=row["utterance_ids"],
                          user_id=row["user_id"], supersedes=row["supersedes"])

    @staticmethod
    def _raise_meaning_checks(row: dict) -> None:
        if row["bad_utterances"]:
            raise ForeignUtteranceError(f"この利用者の対話にない発話です: {row['bad_utterances']}")
        if row["bad_books"]:
            raise OwnershipError(f"所持していない本には意味づけできません: {row['bad_books']}")
        if row.get("bad_themes"):
            raise ForeignThemeError(f"ほかの利用者のテーマにはつなげません: {row['bad_themes']}")

    def create_meaning(self, user_id: str, meaning: MeaningIn, *, at: datetime | None = None) -> MeaningOut:
        self._validate_meaning(meaning)
        at = _utc(at)
        rows = self._run(
            f"""
            MATCH (u:User {{id: $uid}})
            WITH u, {_MEANING_CHECKS}
            OPTIONAL CALL (u, bad_utterances, bad_books, bad_themes) {{
                WITH * WHERE size(bad_utterances) = 0 AND size(bad_books) = 0 AND size(bad_themes) = 0
                {self._create_meaning()}
                RETURN m
            }}
            WITH bad_utterances, bad_books, bad_themes, m
            RETURN bad_utterances, bad_books, bad_themes, {_MEANING_FIELDS}
            """,
            {"uid": user_id, **self._meaning_params(meaning, at, meaning.status)},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        self._raise_meaning_checks(rows[0])
        return self._meaning_out(rows[0])

    def _decide(self, meaning_id: str, status: MeaningStatus, at: datetime | None) -> MeaningOut:
        rows = self._run(
            f"""
            MATCH (m:Meaning {{id: $id}})
            WITH m, m.status AS before, m.invalid_at IS NULL AS open
            CALL (m, before, open) {{
                WITH * WHERE before = 'proposed' AND open
                SET m.status = $status, m.decided_at = $at,
                    m.invalid_at = CASE WHEN $status = 'rejected' THEN $at ELSE m.invalid_at END
                WITH m
                MATCH (m)-[ab:ABOUT_BOOK]->() WHERE coalesce(ab.status, 'proposed') = 'proposed'
                SET ab.status = $status, ab.decided_at = $at
            }}
            RETURN before, open, {_MEANING_FIELDS}
            """,
            {"id": meaning_id, "status": status.value, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")
        row = rows[0]
        if not row["open"]:
            raise InvalidStateError(f"Meaning {meaning_id!r} はもう無効です")
        if row["before"] != MeaningStatus.PROPOSED.value:
            raise InvalidStateError(f"Meaning {meaning_id!r} は {row['before']} なので変えられません")
        return self._meaning_out(row)

    def confirm_meaning(self, meaning_id: str, at: datetime | None = None) -> MeaningOut:
        """利用者が確認した（proposed → confirmed）。確認待ちの本もすべて confirmed にする。"""
        return self._decide(meaning_id, MeaningStatus.CONFIRMED, at)

    def reject_meaning(self, meaning_id: str, at: datetime | None = None) -> MeaningOut:
        """利用者が違うと言った（proposed → rejected）。確認待ちの本もすべて rejected にし、invalid_at を付ける。"""
        return self._decide(meaning_id, MeaningStatus.REJECTED, at)

    def decide_books(self, meaning_id: str, decisions: dict[str, str], *,
                     at: datetime | None = None) -> tuple[MeaningOut, str]:
        """本ごとの確認（ABOUT_BOOK.status: proposed → confirmed / rejected）。確認待ちの本だけ変える。
        そのあと本ごとの状態から Meaning の状態を決め直す（_RECOMPUTE_STATUS）。戻り値は (Meaning, 前の status)。"""
        bad = {i: v for i, v in decisions.items() if v not in (BookStatus.CONFIRMED.value, BookStatus.REJECTED.value)}
        if bad:
            raise ValueError(f"本ごとの状態は confirmed か rejected です: {bad}")
        rows = self._run(
            f"""
            MATCH (m:Meaning {{id: $id}})
            WITH m, m.invalid_at IS NULL AS open,
                 [d IN $decisions WHERE NOT EXISTS {{ (m)-[:ABOUT_BOOK]->(:Book {{isbn: d.isbn}}) }} | d.isbn] AS unknown
            CALL (m, open, unknown) {{
                WITH * WHERE open AND size(unknown) = 0
                UNWIND $decisions AS d
                MATCH (m)-[ab:ABOUT_BOOK]->(:Book {{isbn: d.isbn}})
                WHERE coalesce(ab.status, 'proposed') = 'proposed'
                SET ab.status = d.status, ab.decided_at = $at
            }}
            WITH m, open, unknown
            CALL (m, open, unknown) {{
                WITH * WHERE open AND size(unknown) = 0
                {_RECOMPUTE_STATUS}
                RETURN before
            }}
            RETURN open, unknown, before, {_MEANING_FIELDS}
            """,
            {"id": meaning_id, "decisions": [{"isbn": i, "status": v} for i, v in decisions.items()],
             "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")
        row = rows[0]
        if not row["open"]:
            raise InvalidStateError(f"Meaning {meaning_id!r} はもう無効です")
        if row["unknown"]:
            raise NotFoundError(f"この Meaning の本ではありません: {row['unknown']}")
        return self._meaning_out(row), row["before"]

    def replace_for_book(self, old_id: str, isbn: str, new: MeaningIn, *,
                         at: datetime | None = None) -> tuple[MeaningOut, MeaningOut]:
        """その本についての置き換え（確認の「言葉が少し違う」）。新しい Meaning を作り、
        SUPERSEDES {at, isbn} で元の Meaning につなぎ、元の Meaning のその本の ABOUT_BOOK を rejected にする。
        元の Meaning はほかの本では有効なまま（本ごとの状態から決め直す）。戻り値は (新しい Meaning, 元の Meaning)。"""
        self._validate_meaning(new)
        at = _utc(at)
        rows = self._run(
            f"""
            MATCH (old:Meaning {{id: $old_id}})-[:HELD_BY]->(u:User)
            OPTIONAL MATCH (old)-[oab:ABOUT_BOOK]->(:Book {{isbn: $isbn}})
            WITH old, u, oab, old.invalid_at IS NULL AS open, {_MEANING_CHECKS}
            OPTIONAL CALL (old, u, oab, open, bad_utterances, bad_books, bad_themes) {{
                WITH * WHERE open AND oab IS NOT NULL AND size(bad_utterances) = 0 AND size(bad_books) = 0 AND size(bad_themes) = 0
                SET oab.status = 'rejected', oab.decided_at = $at
                WITH old, u
                {self._create_meaning()}
                WITH m, old
                CREATE (m)-[:SUPERSEDES {{at: $at, isbn: $isbn}}]->(old)
                RETURN m AS created
            }}
            WITH old, open, oab IS NOT NULL AS has_book, bad_utterances, bad_books, bad_themes, created
            CALL (old, created) {{
                WITH old AS m, created WHERE created IS NOT NULL
                {_RECOMPUTE_STATUS}
                RETURN before AS old_before
            }}
            WITH open, has_book, bad_utterances, bad_books, bad_themes, created AS m, old
            RETURN open, has_book, bad_utterances, bad_books, bad_themes, {_MEANING_FIELDS},
                   old.id AS old_id
            """,
            {"old_id": old_id, "isbn": isbn, **self._meaning_params(new, at, MeaningStatus.CONFIRMED.value)},
        )
        if not rows:
            raise NotFoundError(f"Meaning {old_id!r} がありません")
        row = rows[0]
        if not row["open"]:
            raise InvalidStateError(f"Meaning {old_id!r} はもう無効なので置き換えられません")
        if not row["has_book"]:
            raise NotFoundError(f"この Meaning の本ではありません: {isbn}")
        self._raise_meaning_checks(row)
        return self._meaning_out(row), self.get_meaning(old_id)

    def add_book_to_meaning(self, meaning_id: str, isbn: str, utterance_id: str, *,
                            at: datetime | None = None) -> MeaningOut:
        """拡張の提案で「当てはまる」と選ばれた本を足す（ABOUT_BOOK は confirmed）。
        選んだ操作の発話（type=selection）を DERIVED_FROM でつなぐ。"""
        rows = self._run(
            f"""
            MATCH (m:Meaning {{id: $id}})-[:HELD_BY]->(u:User)
            WITH m, u, m.invalid_at IS NULL AS open,
                 EXISTS {{ MATCH (u)-[o:OWNS]->(:Book {{isbn: $isbn}}) WHERE o.removed_at IS NULL }} AS owned,
                 EXISTS {{ MATCH (:Utterance {{id: $uid, speaker: 'user'}})-[:SAID_IN]->(:Session)-[:HELD_BY]->(u) }}
                     AS utt_ok,
                 EXISTS {{ (m)-[:ABOUT_BOOK]->(:Book {{isbn: $isbn}}) }} AS already
            CALL (m, u, open, owned, utt_ok, already) {{
                WITH * WHERE open AND owned AND utt_ok AND NOT already
                MATCH (b:Book {{isbn: $isbn}}), (x:Utterance {{id: $uid}})
                CREATE (m)-[:ABOUT_BOOK {{status: 'confirmed', decided_at: $at,
                    basis: CASE WHEN EXISTS {{ MATCH (u)-[o:OWNS]->(b)
                                               WHERE o.removed_at IS NULL AND o.read_status = 'unread' }}
                                THEN 'expectation' ELSE 'experience' END}}]->(b)
                MERGE (m)-[:DERIVED_FROM]->(x)
                WITH m
                WITH m, COLLECT {{ MATCH (m)-[x:ABOUT_BOOK]->() RETURN coalesce(x.basis, 'experience') }} AS bs
                SET m.basis = CASE WHEN all(v IN bs WHERE v = 'experience') THEN 'experience'
                                   WHEN all(v IN bs WHERE v = 'expectation') THEN 'expectation' ELSE 'mixed' END
            }}
            RETURN open, owned, utt_ok, already, {_MEANING_FIELDS}
            """,
            {"id": meaning_id, "isbn": isbn, "uid": utterance_id, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")
        row = rows[0]
        if not row["open"]:
            raise InvalidStateError(f"Meaning {meaning_id!r} はもう無効です")
        if not row["owned"]:
            raise OwnershipError(f"所持していない本です: {isbn}")
        if not row["utt_ok"]:
            raise ForeignUtteranceError(f"この利用者の発話ではありません: {utterance_id}")
        if row["already"]:
            raise InvalidStateError(f"この本はもうこの Meaning にあります: {isbn}")
        return self._meaning_out(row)

    def get_meaning(self, meaning_id: str) -> MeaningOut:
        rows = self._run(f"MATCH (m:Meaning {{id: $id}}) RETURN {_MEANING_FIELDS}", {"id": meaning_id}, read=True)
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")
        return self._meaning_out(rows[0])

    def list_meanings(self, *, session_id: str | None = None, user_id: str | None = None,
                      status: str | None = None) -> list[MeaningOut]:
        """対話（session_id: 根拠の発話がその対話のもの）か利用者で絞った Meaning（作った順）。"""
        rows = self._run(
            f"""
            MATCH (m:Meaning)-[:HELD_BY]->(u:User)
            WHERE ($uid IS NULL OR u.id = $uid) AND ($status IS NULL OR m.status = $status)
              AND ($sid IS NULL OR EXISTS {{ (m)-[:DERIVED_FROM]->(:Utterance)-[:SAID_IN]->(:Session {{id: $sid}}) }})
            WITH m ORDER BY m.created_at, m.id
            RETURN {_MEANING_FIELDS}
            """,
            {"sid": session_id, "uid": user_id, "status": status}, read=True,
        )
        return [self._meaning_out(r) for r in rows]

    def meaning_session(self, meaning_id: str) -> str | None:
        """Meaning を取り出した対話（根拠の発話の対話のうち最初のもの）。確認の操作の発話をこの対話に残す。"""
        rows = self._run(
            """
            MATCH (:Meaning {id: $id})-[:DERIVED_FROM]->(x:Utterance)-[:SAID_IN]->(s:Session)
            RETURN s.id AS sid ORDER BY x.created_at LIMIT 1
            """,
            {"id": meaning_id}, read=True,
        )
        return rows[0]["sid"] if rows else None

    def meaning_utterances(self, meaning_id: str) -> list[dict]:
        """根拠の発話（id・type・text）。"""
        return self._run(
            """
            MATCH (:Meaning {id: $id})-[:DERIVED_FROM]->(x:Utterance)
            RETURN x.id AS id, coalesce(x.type, 'speech') AS type, x.text AS text ORDER BY x.created_at
            """,
            {"id": meaning_id}, read=True,
        )

    def session_utterances(self, session_id: str) -> list[dict]:
        """対話の発話（順番どおり）: id・speaker・type・text・turn・cluster_id（第5部のまとまり）。"""
        return self._run(
            """
            MATCH (x:Utterance)-[:SAID_IN]->(:Session {id: $sid})
            RETURN x.id AS id, x.speaker AS speaker, coalesce(x.type, 'speech') AS type, x.text AS text,
                   x.turn AS turn, x.cluster_id AS cluster_id
            ORDER BY x.turn
            """,
            {"sid": session_id}, read=True,
        )

    def session_user(self, session_id: str) -> str | None:
        rows = self._run("MATCH (:Session {id: $sid})-[:HELD_BY]->(u:User) RETURN u.id AS uid",
                         {"sid": session_id}, read=True)
        return rows[0]["uid"] if rows else None

    def shelf_books(self, user_id: str, *, include_dormant: bool = False) -> list[dict]:
        """所持中の本と今の段・位置（並んでいなければ空）: isbn・title・tier・position・read_status。
        推薦で入ってまだ読んでいない本（眠っている本）は含めない。読み終えるまでは、対話・意味づけの
        材料にしない（docs/system_definition.md 第4部 改訂版 4.5）。
        include_dormant: 眠っている本も含める。持ち主が「本棚で選んで話す」で自分で選んだときだけ使う（2026-12-03）。"""
        return self._run(
            """
            MATCH (u:User {id: $uid})-[o:OWNS]->(b:Book) WHERE o.removed_at IS NULL
              AND ($dormant OR NOT (o.acquired_via = 'recommendation' AND coalesce(o.read_status, 'read') = 'unread'))
            OPTIONAL MATCH (b)-[p:PLACED_IN]->(:Shelf)<-[:HAS_SHELF]-(u) WHERE p.valid_to IS NULL
            RETURN DISTINCT b.isbn AS isbn, b.title AS title, p.tier AS tier, p.position AS position,
                   coalesce(o.read_status, 'read') AS read_status
            ORDER BY tier, position, isbn
            """,
            {"uid": user_id, "dormant": include_dormant}, read=True,
        )

    def shelf_adjacency(self, user_id: str) -> list[list[str]]:
        """利用者の本棚で今隣り合っている本の組（ADJACENT_TO、valid_to が空）。向きはない（[小さい ISBN, 大きい ISBN]）。
        空きマスを挟んだ本は隣り合わない（update_shelf_state が作らない）。"""
        rows = self._run(
            """
            MATCH (:User {id: $uid})-[:HAS_SHELF]->(s:Shelf)
            MATCH (a:Book)-[r:ADJACENT_TO {shelf_id: s.id}]->(b:Book) WHERE r.valid_to IS NULL
            RETURN a.isbn AS a, b.isbn AS b
            """,
            {"uid": user_id}, read=True,
        )
        return [sorted((r["a"], r["b"])) for r in rows]

    def shelf_bib_material(self, user_id: str) -> dict[str, dict]:
        """問いのきっかけ（第5部 5.2）の材料: isbn → {authors: [典拠 ID]（著者だけ。訳者などは除く）,
        ndc: いちばん細かい NDC（桁の多いもの。同じ桁なら小さいもの）}。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})-[o:OWNS]->(b:Book) WHERE o.removed_at IS NULL
            RETURN b.isbn AS isbn,
                   COLLECT { MATCH (b)-[:WRITTEN_BY]->(p:Person) RETURN DISTINCT p.ndl_auth_id } AS authors,
                   head(COLLECT { MATCH (b)-[:CLASSIFIED_AS]->(n:NDC)
                                  RETURN n.code ORDER BY size(n.code) DESC, n.code }) AS ndc
            """,
            {"uid": user_id}, read=True,
        )
        return {r["isbn"]: {"authors": sorted(a for a in r["authors"] if a), "ndc": r["ndc"]} for r in rows}

    # ================================================================ テーマの統合
    def user_themes(self, user_id: str, model: str | None = None) -> list[dict]:
        """同じ利用者の確認済みの Meaning が表している Theme（id・label・kind・embedding（そのモデルの））。"""
        return self._run(
            f"""
            MATCH (u:User {{id: $uid}})<-[:HELD_BY]-(m:Meaning {{status: 'confirmed'}})-[:EXPRESSES]->(t:Theme)
            WHERE u.experiment_started_at IS NULL OR m.created_at >= u.experiment_started_at
            RETURN DISTINCT t.id AS id, t.label AS label, t.kind AS kind, {self._emb_get("t", model)} AS embedding
            ORDER BY id
            """,
            {"uid": user_id}, read=True,
        )

    def subjects(self, model: str | None = None) -> list[dict]:
        """件名（Subject）の一覧（key・label・embedding（そのモデルの））。"""
        return self._run(f"MATCH (s:Subject) RETURN s.ndl_auth_id AS key, s.label AS label, "
                         f"{self._emb_get('s', model)} AS embedding ORDER BY key", read=True)

    def set_subject_embeddings(self, items: list[dict], model: str | None = None) -> None:
        """件名のラベルの埋め込みを、そのモデルのプロパティに保存する（[{key, embedding}]。ほかのモデルの分は消さない）。"""
        self._run(f"UNWIND $items AS it MATCH (s:Subject {{ndl_auth_id: it.key}}) "
                  f"SET s.{self._emb_set(model)} = it.embedding", {"items": items})

    def all_themes(self) -> list[dict]:
        """すべての Theme（id・label）。scripts/reembed.py が使う。"""
        return self._run("MATCH (t:Theme) RETURN t.id AS id, t.label AS label ORDER BY id", read=True)

    def set_theme_embeddings(self, items: list[dict], model: str | None = None) -> None:
        """テーマのラベルの埋め込みを、そのモデルのプロパティに保存する（[{id, embedding}]。ほかのモデルの分は消さない）。"""
        self._run(f"UNWIND $items AS it MATCH (t:Theme {{id: it.id}}) "
                  f"SET t.{self._emb_set(model)} = it.embedding", {"items": items})

    def attach_theme(self, meaning_id: str, mode: str, *, key: str, label: str | None = None,
                     kind: str | None = None, embedding: list[float] | None = None,
                     model: str | None = None, source: str = "embedding",
                     score: float | None = None) -> MeaningOut:
        """テーマの統合判定の結果をつなぐ。mode:
          subject  … 既存の Subject（key = ndl_auth_id）に ALIGNED_WITH（Theme は作らない）。
                     source は exact（正規化して同じ文字）/ embedding（類似度。score つき）（3.3）
          existing … 同じ利用者の既存の Theme（key = id）に EXPRESSES
          new      … 新しい Theme（key = 新しい id、label・kind・embedding）を作って EXPRESSES"""
        if mode not in ("subject", "existing", "new"):
            raise ValueError(f"mode が不明: {mode}")
        if source not in ("exact", "embedding"):
            raise ValueError(f"source が不明: {source}")
        rows = self._run(
            f"""
            MATCH (m:Meaning {{id: $id}})-[:HELD_BY]->(u:User)
            WITH m, EXISTS {{
                MATCH (:Theme {{id: $key}})<-[:EXPRESSES]-(:Meaning)-[:HELD_BY]->(other:User) WHERE other <> u
            }} AND $mode <> 'subject' AS foreign
            CALL (m, foreign) {{
                WITH m WHERE $mode = 'subject'
                MATCH (sj:Subject {{ndl_auth_id: $key}}) MERGE (m)-[a:ALIGNED_WITH]->(sj)
                    ON CREATE SET a.source = $source, a.score = $score, a.confirmed = true
            }}
            CALL (m, foreign) {{
                WITH m WHERE $mode = 'existing' AND NOT foreign
                MATCH (t:Theme {{id: $key}}) MERGE (m)-[:EXPRESSES]->(t)
            }}
            CALL (m, foreign) {{
                WITH m WHERE $mode = 'new' AND NOT foreign
                MERGE (t:Theme {{id: $key}})
                    ON CREATE SET t.label = $label, t.kind = $kind, t.{self._emb_set(model)} = $embedding
                MERGE (m)-[:EXPRESSES]->(t)
            }}
            RETURN foreign, {_MEANING_FIELDS}
            """,
            {"id": meaning_id, "mode": mode, "key": key, "label": label, "kind": kind, "embedding": embedding,
             "source": source, "score": score},
        )
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")
        if rows[0]["foreign"]:
            raise ForeignThemeError(f"ほかの利用者のテーマにはつなげません: {key}")
        return self._meaning_out(rows[0])

    def attach_inferred_links(self, meaning_id: str, subjects: list[dict], terms: list[str], *,
                              at: datetime | None = None) -> None:
        """意味づけの中身から LLM が作った件名・検索語をつなぐ（graph/kg/meaning_terms.py）。
        システムが推し量った関係なので confirmed = false（推薦の経路には使うが、理由の「」の根拠にはしない）。
        subjects: [{id（NDLSH の典拠 ID）, label}]。すでに埋め込みでつないだ件名（source = embedding）はそのまま。"""
        self._run(
            """
            MATCH (m:Meaning {id: $id})
            CALL (m) {
                UNWIND $subjects AS s
                MERGE (sj:Subject {ndl_auth_id: s.id}) ON CREATE SET sj.label = s.label
                MERGE (m)-[a:ALIGNED_WITH]->(sj)
                    ON CREATE SET a.source = 'llm', a.confirmed = false, a.created_at = $at
            }
            CALL (m) {
                UNWIND $terms AS w
                MERGE (t:Term {text: w})
                MERGE (m)-[h:HAS_TERM]->(t)
                    ON CREATE SET h.source = 'llm', h.confirmed = false, h.created_at = $at
            }
            """,
            {"id": meaning_id, "subjects": subjects, "terms": terms, "at": _utc(at)},
        )

    def inferred_links(self, meaning_id: str) -> dict:
        """意味づけにつながる件名（source・confirmed つき）と検索語。"""
        rows = self._run(
            """
            MATCH (m:Meaning {id: $id})
            RETURN COLLECT { MATCH (m)-[a:ALIGNED_WITH]->(s:Subject)
                             RETURN {id: s.ndl_auth_id, label: s.label, source: coalesce(a.source, 'embedding'),
                                     confirmed: coalesce(a.confirmed, true)} } AS subjects,
                   COLLECT { MATCH (m)-[:HAS_TERM]->(t:Term) RETURN t.text } AS terms
            """,
            {"id": meaning_id}, read=True,
        )
        return rows[0] if rows else {"subjects": [], "terms": []}

    # ================================================================ 拡張の提案
    def extension_context(self, meaning_id: str, model: str | None = None) -> dict | None:
        """拡張の提案に要る材料。LLM は使わず、点数は呼び出し側で計算する。
          meaning:  id・user_id・kind・status・テーマ（Theme か Subject のラベルと埋め込み、なければ reason_text）
          books:    この Meaning の本（rejected 以外）と、その段（tier）
          neighbors: この Meaning の本と今隣り合っている本
          proposed: これまでの EXTENSION_PROPOSED（isbn・round・result）
          owned:    利用者が所持している本と、その段・件名のラベル・内容紹介（取ってあるものだけ）・
                    ほかの確認済みの Meaning のテーマ（ラベル・埋め込み）"""
        rows = self._run(
            """
            MATCH (m:Meaning {id: $id})-[:HELD_BY]->(u:User)
            RETURN m.id AS id, u.id AS user_id, m.kind AS kind, m.status AS status, m.invalid_at AS invalid_at,
                   coalesce(m.theme_label, m.reason_text) AS label,
                   head(COLLECT { MATCH (m)-[:EXPRESSES]->(t:Theme) RETURN {label: t.label, embedding: __T__} }) AS theme,
                   head(COLLECT { MATCH (m)-[:ALIGNED_WITH]->(sj:Subject) RETURN {label: sj.label, embedding: __SJ__} }) AS subject,
                   COLLECT { MATCH (m)-[ab:ABOUT_BOOK]->(b:Book) WHERE coalesce(ab.status, 'proposed') <> 'rejected'
                             OPTIONAL MATCH (b)-[p:PLACED_IN]->(:Shelf)<-[:HAS_SHELF]-(u) WHERE p.valid_to IS NULL
                             RETURN {isbn: b.isbn, tier: p.tier} } AS books,
                   COLLECT { MATCH (m)-[ab:ABOUT_BOOK]->(b:Book)-[r:ADJACENT_TO]-(n:Book)
                             WHERE coalesce(ab.status, 'proposed') <> 'rejected' AND r.valid_to IS NULL
                               AND EXISTS { MATCH (u)-[:HAS_SHELF]->(:Shelf {id: r.shelf_id}) }   // 本人の本棚の並びだけ
                             RETURN DISTINCT n.isbn } AS neighbors,
                   COLLECT { MATCH (m)-[e:EXTENSION_PROPOSED]->(b:Book)
                             RETURN {isbn: b.isbn, round: e.round, result: e.result, score: e.score} } AS proposed,
                   COLLECT { MATCH (u)-[o:OWNS]->(b:Book) WHERE o.removed_at IS NULL AND NOT (o.acquired_via = 'recommendation' AND coalesce(o.read_status, 'read') = 'unread')
                             OPTIONAL MATCH (b)-[p:PLACED_IN]->(:Shelf)<-[:HAS_SHELF]-(u) WHERE p.valid_to IS NULL
                             RETURN {isbn: b.isbn, title: b.title, tier: p.tier,
                                     subjects: COLLECT { MATCH (b)-[:HAS_SUBJECT]->(sx:Subject) RETURN sx.label },
                                     description: coalesce(b.description,
                                         head(COLLECT { MATCH (d:BookDescription {isbn: b.isbn}) RETURN d.text })),
                                     themes: COLLECT {
                                         MATCH (b)<-[ab2:ABOUT_BOOK {status: 'confirmed'}]-(m2:Meaning {status: 'confirmed'})
                                               -[:HELD_BY]->(u)
                                         WHERE m2 <> m AND m2.invalid_at IS NULL AND m2.kind <> 'no_meaning'
                                         OPTIONAL MATCH (m2)-[:EXPRESSES]->(t2:Theme)
                                         OPTIONAL MATCH (m2)-[:ALIGNED_WITH]->(s2:Subject)
                                         RETURN {label: coalesce(t2.label, s2.label, m2.theme_label, m2.reason_text),
                                                 embedding: coalesce(__T2__, __S2__)} } } } AS owned
            """.replace("__T2__", self._emb_get("t2", model)).replace("__S2__", self._emb_get("s2", model))
               .replace("__T__", self._emb_get("t", model)).replace("__SJ__", self._emb_get("sj", model)),
            {"id": meaning_id}, read=True,
        )
        return rows[0] if rows else None

    def link_extends(self, group_id: str, evocation_id: str, *, at: datetime | None = None) -> None:
        """拡張の提案で evocation から作った group を、もとの evocation につなぐ（(group)-[:EXTENDS]->(evocation)。3.3）。
        テーマ（EXPRESSES・テーマの統合でつないだ件名の ALIGNED_WITH）はもとのものを引き継ぐ。
        もとの evocation の提案の記録（EXTENSION_PROPOSED）も group に写す（2回目の提案は group に対して行うため）。"""
        self._run(
            """
            MATCH (g:Meaning {id: $gid}), (e:Meaning {id: $eid})
            MERGE (g)-[x:EXTENDS]->(e) ON CREATE SET x.at = $at
            WITH g, e
            CALL (g, e) {
                MATCH (e)-[:EXPRESSES]->(t:Theme) MERGE (g)-[:EXPRESSES]->(t)
            }
            CALL (g, e) {
                MATCH (e)-[a:ALIGNED_WITH]->(s:Subject) WHERE coalesce(a.source, 'embedding') <> 'llm'
                MERGE (g)-[b:ALIGNED_WITH]->(s) ON CREATE SET b = properties(a)
            }
            CALL (g, e) {
                MATCH (e)-[p:EXTENSION_PROPOSED]->(b:Book)
                WHERE NOT EXISTS { (g)-[:EXTENSION_PROPOSED {round: p.round}]->(b) }
                CREATE (g)-[q:EXTENSION_PROPOSED]->(b) SET q = properties(p)
            }
            """,
            {"gid": group_id, "eid": evocation_id, "at": _utc(at)},
        )

    def set_meaning_patterns(self, patterns: dict[str, list[str]]) -> None:
        """意味づけが当たる並び方の型を Meaning.patterns に残す（解釈用。推薦のたびに今の並びで付け直す）。"""
        if not patterns:
            return
        self._run(
            """
            UNWIND $rows AS r
            MATCH (m:Meaning {id: r.id}) SET m.patterns = r.patterns
            """,
            {"rows": [{"id": k, "patterns": v} for k, v in patterns.items()]},
        )

    def link_refines(self, child_id: str, parent_id: str, *, at: datetime | None = None) -> None:
        """もっと細かく分けた意味づけを、もとのまとまりにつなぐ（(細かい)-[:REFINES]->(もと)。3.3）。もとは書き換えない。"""
        self._run(
            """
            MATCH (c:Meaning {id: $cid}), (p:Meaning {id: $pid})
            MERGE (c)-[x:REFINES]->(p) ON CREATE SET x.at = $at
            """,
            {"cid": child_id, "pid": parent_id, "at": _utc(at)},
        )

    def extended_by(self, meaning_id: str) -> str | None:
        """この意味づけ（evocation）を拡張して作った、有効な group の id（なければ None）。"""
        rows = self._run(
            """
            MATCH (g:Meaning)-[:EXTENDS]->(:Meaning {id: $id})
            WHERE g.invalid_at IS NULL
            RETURN g.id AS id ORDER BY g.created_at DESC LIMIT 1
            """,
            {"id": meaning_id}, read=True,
        )
        return rows[0]["id"] if rows else None

    def record_extension_proposals(self, meaning_id: str, round: int, books: list[dict], *,
                                   at: datetime | None = None) -> None:
        """提示した本を EXTENSION_PROPOSED {round, proposed_at, score} で残す（result は答えるまで空）。
        books: [{isbn, score}]"""
        self._run(
            """
            MATCH (m:Meaning {id: $id})
            UNWIND $books AS it MATCH (b:Book {isbn: it.isbn})
            CREATE (m)-[:EXTENSION_PROPOSED {round: $round, proposed_at: $at, score: it.score}]->(b)
            """,
            {"id": meaning_id, "books": books, "round": round, "at": _utc(at)},
        )

    def decide_extension(self, meaning_id: str, results: dict[str, str], *, at: datetime | None = None) -> list[dict]:
        """拡張の提案への答え（accepted / declined / deferred）を、その本のいちばん新しい提案に書く。
        まだ答えていないか「あとで」にしたものだけを書き換える。戻り値は書いた [{isbn, round, result}]。"""
        bad = {i: v for i, v in results.items() if v not in ("accepted", "declined", "deferred")}
        if bad:
            raise ValueError(f"result は accepted / declined / deferred です: {bad}")
        return self._run(
            """
            MATCH (m:Meaning {id: $id})
            UNWIND $results AS r
            CALL (m, r) {
                MATCH (m)-[e:EXTENSION_PROPOSED]->(:Book {isbn: r.isbn})
                WHERE e.result IS NULL OR e.result = 'deferred'
                WITH e ORDER BY e.round DESC LIMIT 1
                SET e.result = r.result, e.decided_at = $at
                RETURN e.round AS round
            }
            RETURN r.isbn AS isbn, round, r.result AS result
            """,
            {"id": meaning_id, "results": [{"isbn": i, "result": v} for i, v in results.items()], "at": _utc(at)},
        )

    def deferred_extensions(self, user_id: str) -> list[dict]:
        """「あとで」にした拡張の提案（Meaning ごと）。次の対話の最初に出す。"""
        return self._run(
            """
            MATCH (:User {id: $uid})<-[:HELD_BY]-(m:Meaning)-[e:EXTENSION_PROPOSED {result: 'deferred'}]->(b:Book)
            WHERE m.invalid_at IS NULL
            WITH m, collect(b.isbn) AS isbns, max(e.proposed_at) AS at
            OPTIONAL MATCH (m)-[:EXPRESSES]->(t:Theme)
            OPTIONAL MATCH (m)-[:ALIGNED_WITH]->(sj:Subject)
            RETURN m.id AS meaning_id, coalesce(t.label, sj.label, m.theme_label, m.reason_text) AS label, isbns
            ORDER BY at DESC
            """,
            {"uid": user_id}, read=True,
        )

    # ================================================================ 評価のログ
    def log_event(self, event: dict, *, at: datetime | None = None) -> None:
        """意味づけの反映の操作を MeaningEvent として残す（評価用。scripts/export_meaning_events.py で CSV に）。
        event: user_id・action・session_id・meaning_id・isbn・result・round・similarity・shown・accepted・declined・
               deferred・choice・elapsed_ms・detail など（値は数・文字列・真偽のいずれか）"""
        props = {k: v for k, v in event.items() if v is not None}
        self._run("CREATE (e:MeaningEvent) SET e = $props, e.id = $id, e.at = $at",
                  {"props": props, "id": str(uuid.uuid4()), "at": _utc(at)})

    def list_events(self, user_id: str | None = None) -> list[dict]:
        return self._run(
            "MATCH (e:MeaningEvent) WHERE $uid IS NULL OR e.user_id = $uid RETURN properties(e) AS e ORDER BY e.at",
            {"uid": user_id}, read=True,
        )

    def revise_meaning(self, old_id: str, new: MeaningIn, *, at: datetime | None = None) -> MeaningOut:
        """本人が直した（ルール4）。新しい Meaning を作って SUPERSEDES で古い方につなぎ、古い方に invalid_at。
        本人が直したものなので、status を指定しなければ confirmed にする。"""
        self._validate_meaning(new)
        at = _utc(at)
        status = new.status if "status" in new.model_fields_set else MeaningStatus.CONFIRMED.value
        rows = self._run(
            f"""
            MATCH (old:Meaning {{id: $old_id}})-[:HELD_BY]->(u:User)
            WITH old, u, old.invalid_at IS NULL AS open, {_MEANING_CHECKS}
            OPTIONAL CALL (old, u, open, bad_utterances, bad_books, bad_themes) {{
                WITH * WHERE open AND size(bad_utterances) = 0 AND size(bad_books) = 0 AND size(bad_themes) = 0
                SET old.invalid_at = $at
                WITH old, u
                {self._create_meaning()}
                WITH m, old
                CREATE (m)-[:SUPERSEDES {{at: $at}}]->(old)
                RETURN m
            }}
            WITH open, bad_utterances, bad_books, bad_themes, m
            RETURN open, bad_utterances, bad_books, bad_themes, {_MEANING_FIELDS}
            """,
            {"old_id": old_id, **self._meaning_params(new, at, status)},
        )
        if not rows:
            raise NotFoundError(f"Meaning {old_id!r} がありません")
        row = rows[0]
        if not row["open"]:
            raise InvalidStateError(f"Meaning {old_id!r} はもう無効なので直せません")
        self._raise_meaning_checks(row)
        return self._meaning_out(row)

    # ================================================================ 問いの対象
    def pair_explainability(self, pairs: list[tuple[str, str]], weights: QuestionWeights | None = None) -> list[float]:
        """本の組ごとの「書誌情報で説明できる度合い」（同じ著者×author ＋ 同じ件名×subject ＋ 同じシリーズ×series）。
        find_question_targets と同じ数え方（第5部 5.2 のまとまりの得点に使う）。"""
        if not pairs:
            return []
        w = weights or self._weights or load_question_weights()
        rows = self._run(
            """
            UNWIND range(0, size($pairs) - 1) AS k
            MATCH (a:Book {isbn: $pairs[k][0]}), (b:Book {isbn: $pairs[k][1]})
            RETURN k,
                   COUNT { (a)-[:WRITTEN_BY]->(:Person)<-[:WRITTEN_BY]-(b) } * $wa
                   + COUNT { (a)-[:HAS_SUBJECT]->(:Subject)<-[:HAS_SUBJECT]-(b) } * $ws
                   + COUNT { (a)-[:PART_OF_SERIES]->(:Series)<-[:PART_OF_SERIES]-(b) } * $wr AS score
            """,
            {"pairs": [list(p) for p in pairs], "wa": w.author, "ws": w.subject, "wr": w.series}, read=True,
        )
        got = {r["k"]: float(r["score"]) for r in rows}
        return [got.get(k, 0.0) for k in range(len(pairs))]

    def find_question_targets(self, user_id: str, limit: int = 3,
                              weights: QuestionWeights | None = None) -> list[QuestionTarget]:
        """今隣り合っている組（どちらも所持中）のうち、確認済みの connection も「特に理由はない」（no_meaning）も
        まだない組を、
        説明可能度（同じ著者の数×author ＋ 同じ件名の数×subject ＋ 同じシリーズの数×series）の低い順に返す。"""
        w = weights or self._weights or load_question_weights()
        rows = self._run(
            """
            MATCH (u:User {id: $uid})-[:HAS_SHELF]->(s:Shelf)
            MATCH (a:Book)-[r:ADJACENT_TO {shelf_id: s.id}]->(b:Book)
            WHERE r.valid_to IS NULL
              AND EXISTS { MATCH (u)-[o:OWNS]->(a) WHERE o.removed_at IS NULL }
              AND EXISTS { MATCH (u)-[o:OWNS]->(b) WHERE o.removed_at IS NULL }
              AND NOT EXISTS {
                  MATCH (m:Meaning {status: 'confirmed'})-[:HELD_BY]->(u)
                  WHERE m.kind IN ['connection', 'no_meaning'] AND m.invalid_at IS NULL
                    AND EXISTS { (m)-[:ABOUT_BOOK {status: 'confirmed'}]->(a) }
                    AND EXISTS { (m)-[:ABOUT_BOOK {status: 'confirmed'}]->(b) } }
            WITH s, a, b,
                 COUNT { (a)-[:WRITTEN_BY]->(:Person)<-[:WRITTEN_BY]-(b) } AS authors,
                 COUNT { (a)-[:HAS_SUBJECT]->(:Subject)<-[:HAS_SUBJECT]-(b) } AS subjects,
                 COUNT { (a)-[:PART_OF_SERIES]->(:Series)<-[:PART_OF_SERIES]-(b) } AS series
            RETURN a.isbn AS isbn_a, b.isbn AS isbn_b, s.id AS shelf_id,
                   authors * $wa + subjects * $ws + series * $wr AS explainability,
                   authors AS shared_authors, subjects AS shared_subjects, series AS shared_series
            ORDER BY explainability ASC, isbn_a, isbn_b
            LIMIT $limit
            """,
            {"uid": user_id, "limit": limit, "wa": w.author, "ws": w.subject, "wr": w.series},
            read=True,
        )
        return [QuestionTarget(**r) for r in rows]

    # ================================================================ 候補生成
    def find_candidates(self, user_id: str) -> list[Candidate]:
        """確認済みで有効な Meaning → ABOUT_BOOK の手持ちの本 → HAS_SUBJECT / WRITTEN_BY / PART_OF_SERIES
        → 所持していない本、の経路をすべて返す（ルール5）。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})<-[:HELD_BY]-(m:Meaning {status: 'confirmed'})
            WHERE m.invalid_at IS NULL
            MATCH (m)-[:ABOUT_BOOK]->(src:Book)
            WHERE EXISTS { MATCH (u)-[o:OWNS]->(src) WHERE o.removed_at IS NULL }
            MATCH (src)-[r1:HAS_SUBJECT|WRITTEN_BY|PART_OF_SERIES]->(via)<-[r2:HAS_SUBJECT|WRITTEN_BY|PART_OF_SERIES]-(c:Book)
            WHERE type(r1) = type(r2) AND c <> src
              AND NOT EXISTS { MATCH (u)-[o:OWNS]->(c) WHERE o.removed_at IS NULL }
            WITH DISTINCT c, src, m, type(r1) AS via_rel, via
            RETURN c.isbn AS isbn, c.title AS title, src.isbn AS source_isbn, m.id AS meaning_id, via_rel,
                   labels(via)[0] AS via_label,
                   CASE labels(via)[0] WHEN 'Series' THEN via.id ELSE via.ndl_auth_id END AS via_key
            ORDER BY isbn, source_isbn, meaning_id, via_rel, via_key
            """,
            {"uid": user_id},
            read=True,
        )
        return [Candidate(isbn=r["isbn"], title=r["title"], source_isbn=r["source_isbn"],
                          meaning_id=r["meaning_id"], via_rel=r["via_rel"],
                          via={"label": r["via_label"], "key": r["via_key"]}) for r in rows]

    # ================================================================ 推薦
    # ---------------------------------------------------------------- 推薦の起点（graph/kg/recommender.py）
    # 手持ちの本から出る書誌の関係（著者・件名・分類）。関係 ID は「種類:本:キー」
    _BIB = """
        COLLECT { MATCH (b)-[r:WRITTEN_BY|HAS_SUBJECT|CLASSIFIED_AS|PART_OF_SERIES]->(x)
                  RETURN {rel: type(r), label: labels(x)[0], key: coalesce(x.ndl_auth_id, x.code, x.id),
                          value: coalesce(x.name, x.label, x.code, x.title)} } AS bib
    """

    def recommend_meaning_seeds(self, user_id: str) -> list[dict]:
        """推薦の起点（proposed）: 確認済みで有効な肯定の意味づけ（evocation / group / connection）と、
        確認済み（ABOUT_BOOK.status = confirmed）で所持中のその本。1行 = (意味づけ, 本)。
        themes はその意味づけが表すテーマ、theme_meanings は同じテーマを表す確認済みの意味づけ
        （value を含む。強さの計算に使う）、bib は本の書誌の関係。
        aligned・terms は意味づけの中身から作った件名（ALIGNED_WITH）と検索語（HAS_TERM）。confirmed = false の
        関係で、推薦の経路（意味の経路）には使うが、理由の「」の根拠にはしない（第4部 改訂版 4.1）。"""
        return self._run(
            """
            MATCH (u:User {id: $uid})<-[:HELD_BY]-(m:Meaning {status: 'confirmed'})
            WHERE m.invalid_at IS NULL AND m.polarity = 1 AND m.kind IN ['evocation', 'group', 'connection']
            MATCH (m)-[ab:ABOUT_BOOK {status: 'confirmed'}]->(b:Book)
            WHERE coalesce(ab.basis, m.basis, 'experience') = 'experience'   // 本ごとの basis（4.0。mixed は experience の本だけ）
              AND EXISTS { MATCH (u)-[o:OWNS]->(b) WHERE o.removed_at IS NULL AND coalesce(o.read_status, 'read') = 'read' }
              // connection は2冊とも experience のときだけ起点にする（4.1）
              AND (m.kind <> 'connection' OR NOT EXISTS {
                    MATCH (m)-[x:ABOUT_BOOK {status: 'confirmed'}]->() WHERE coalesce(x.basis, m.basis, 'experience') <> 'experience' })
            RETURN m.id AS meaning_id, m.kind AS kind, m.confidence AS confidence,
                   m.reason_text AS reason_text, m.theme_label AS theme_label,
                   head(COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance)
                                  RETURN x.created_at ORDER BY x.created_at DESC }) AS last_said,
                   COLLECT { MATCH (m)-[:EXPRESSES]->(t:Theme) RETURN {id: t.id, label: t.label} } AS themes,
                   COLLECT { MATCH (m)-[:EXPRESSES]->(t:Theme)
                             MATCH (t)<-[:EXPRESSES]-(o:Meaning {status: 'confirmed'})-[:HELD_BY]->(u)
                             WHERE o.invalid_at IS NULL AND o.polarity = 1 AND coalesce(o.basis, 'experience') <> 'expectation'
                             RETURN DISTINCT {id: o.id, kind: o.kind, theme_id: t.id, confidence: o.confidence,
                                     books: COLLECT { MATCH (o)-[ob_ab:ABOUT_BOOK {status: 'confirmed'}]->(ob:Book)
                                                      WHERE coalesce(ob_ab.basis, o.basis, 'experience') = 'experience'
                                                        AND EXISTS { MATCH (u)-[oo:OWNS]->(ob) WHERE oo.removed_at IS NULL }
                                                      RETURN ob.isbn },
                                     last_said: head(COLLECT { MATCH (o)-[:DERIVED_FROM]->(y:Utterance)
                                                               RETURN y.created_at ORDER BY y.created_at DESC })}
                           } AS theme_meanings,
                   COLLECT { MATCH (m)-[a:ALIGNED_WITH]->(sj:Subject) WHERE sj.ndl_auth_id IS NOT NULL
                             RETURN DISTINCT {key: sj.ndl_auth_id, label: sj.label,
                                              source: coalesce(a.source, 'embedding')} } AS aligned,
                   COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance) RETURN x.text } AS utterances,
                   COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance) RETURN {id: x.id, text: x.text} } AS utterance_rows,
                   COLLECT { MATCH (m)-[:HAS_FACET]->(f:Facet) WHERE f.invalid_at IS NULL
                             RETURN {id: f.id, label: f.label, utterance_ids: f.utterance_ids,
                                     subjects: COLLECT { MATCH (f)-[:ALIGNED_WITH]->(sj:Subject)
                                                         RETURN {key: sj.ndl_auth_id, label: sj.label} },
                                     terms: COLLECT { MATCH (f)-[:HAS_TERM]->(t:Term) RETURN t.text }} } AS facets,
                   COLLECT { MATCH (m)-[:HAS_TERM]->(t:Term) RETURN DISTINCT t.text } AS terms,
                   b.isbn AS isbn, b.title AS title,
            """ + self._BIB + """
            ORDER BY meaning_id, isbn
            """,
            {"uid": user_id}, read=True,
        )

    def recommend_bib_seeds(self, user_id: str) -> list[dict]:
        """推薦の起点（baseline）: 所持中の本と、その書誌の関係（意味づけは使わない）。"""
        return self._run(
            """
            MATCH (u:User {id: $uid})-[o:OWNS]->(b:Book)
            WHERE o.removed_at IS NULL AND coalesce(o.read_status, 'read') = 'read'
            RETURN DISTINCT b.isbn AS isbn, b.title AS title,
            """ + self._BIB + """
            ORDER BY isbn
            """,
            {"uid": user_id}, read=True,
        )

    def recommend_exclusions(self, user_id: str, ignore_batch: str | None = None) -> dict:
        """推薦から除く本: 所持したことのある本（ISBN と書名。シリーズと巻は owned_series）・「いらない」と答えた本・仮置き中の本。
        あわせて利用者の実験条件（condition）、今 read の所持中の本（read。推薦の起点にできる本）、
        「いらない」と答えた推薦の経路（rejected_paths。"起点のISBN|経由ノード"。得点を下げるのに使う）を返す。
        ignore_batch: 同じ時点の4条件（4.7）を同じ除外の決まりで作るため、その batch の推薦は除外に使わない。実験開始（start_experiment）より前に手放した本・
        「いらない」と答えた本は除かない（練習の操作で、実験の推薦が変わらないように）。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})
            WITH u, u.experiment_started_at AS start
            RETURN u.condition AS condition,
                   COLLECT { MATCH (u)-[o:OWNS]->(b:Book)
                             WHERE o.removed_at IS NULL OR start IS NULL OR o.removed_at >= start
                             RETURN DISTINCT b.isbn } AS owned,
                   COLLECT { MATCH (u)-[o:OWNS]->(b:Book)
                             WHERE o.removed_at IS NULL OR start IS NULL OR o.removed_at >= start
                             RETURN DISTINCT b.title } AS owned_titles,
                   COLLECT { MATCH (u)-[o:OWNS]->(b:Book)-[r:PART_OF_SERIES]->(s:Series)
                             WHERE o.removed_at IS NULL OR start IS NULL OR o.removed_at >= start
                             RETURN DISTINCT {id: s.id, title: s.title, ordinal: r.ordinal} } AS owned_series,
                   COLLECT { MATCH (u)<-[:FOR_USER]-(r:Recommendation)-[:RECOMMENDS]->(b:Book)
                             WHERE r.response = 'rejected' AND (start IS NULL OR r.created_at >= start)
                             RETURN DISTINCT b.isbn } AS rejected,
                   COLLECT { MATCH (u)<-[:FOR_USER]-(r:Recommendation)-[:RECOMMENDS]->(b:Book)
                             WHERE r.response IS NULL AND r.withdrawn_at IS NULL AND coalesce(r.shown, true)
                               AND ($batch IS NULL OR coalesce(r.batch_id, '') <> $batch)
                             RETURN DISTINCT b.isbn } AS pending,
                   COLLECT { MATCH (u)-[o:OWNS]->(b:Book)
                             WHERE o.removed_at IS NULL AND coalesce(o.read_status, 'read') = 'read'
                             RETURN DISTINCT b.isbn } AS read,
                   COLLECT { MATCH (u)<-[:FOR_USER]-(r:Recommendation)
                             WHERE r.response = 'rejected' AND (start IS NULL OR r.created_at >= start)
                             UNWIND coalesce(r.rejected_paths, []) AS k RETURN DISTINCT k } AS rejected_paths
            """,
            {"uid": user_id, "batch": ignore_batch}, read=True,
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        return rows[0]

    def pending_recommendations(self, user_id: str) -> list[dict]:
        """まだ答えていない推薦（本棚に仮置き中）: id・isbn・title・reason_text・quoted_text・anchor_isbn・
        grounding（根拠にした関係 ID）・created_at。新しい順。"""
        return self._run(
            """
            MATCH (:User {id: $uid})<-[:FOR_USER]-(r:Recommendation)-[:RECOMMENDS]->(b:Book)
            WHERE r.response IS NULL AND r.withdrawn_at IS NULL
            RETURN r.id AS id, b.isbn AS isbn, b.title AS title, r.reason_text AS reason_text,
                   r.quoted_text AS quoted_text, r.rank AS rank, r.created_at AS created_at,
                   head(COLLECT { MATCH (r)-[:ANCHORED_AT]->(a:Book) RETURN a.isbn }) AS anchor_isbn,
                   coalesce(r.grounding_relation_ids, []) AS grounding,
                   r.link_type AS link_type, r.evidence_text AS evidence_text, b.description AS description,
                   r.favorite_note AS favorite_note, r.search_note AS search_note, r.role_type AS role_type,
                   r.role_note AS role_note, r.moved_at AS moved_at
            ORDER BY created_at DESC, rank
            """,
            {"uid": user_id}, read=True,
        )

    def dormant_isbns(self, user_id: str) -> list[str]:
        """推薦で入ってまだ読んでいない本（眠っている本）。読み終えるまで、対話・意味づけ・拡張の提案の
        材料にしない（第4部 改訂版 4.5）。読了状態は本棚（SQLite）から OWNS に写したもの。"""
        rows = self._run(
            """
            MATCH (:User {id: $uid})-[o:OWNS]->(b:Book) WHERE o.removed_at IS NULL AND (o.acquired_via = 'recommendation' AND coalesce(o.read_status, 'read') = 'unread')
            RETURN DISTINCT b.isbn AS isbn ORDER BY isbn
            """,
            {"uid": user_id}, read=True,
        )
        return [r["isbn"] for r in rows]

    def recommendations_by_ids(self, user_id: str, ids: list[str]) -> list[dict]:
        """推薦（理由のカード用）: id・isbn・title・reason_text・quoted_text・anchor_isbn・grounding・
        link_type・evidence_text・description・created_at。その利用者の推薦だけ。"""
        return self._run(
            """
            MATCH (:User {id: $uid})<-[:FOR_USER]-(r:Recommendation)-[:RECOMMENDS]->(b:Book)
            WHERE r.id IN $ids
            RETURN r.id AS id, b.isbn AS isbn, b.title AS title, r.reason_text AS reason_text,
                   r.quoted_text AS quoted_text, r.rank AS rank, r.created_at AS created_at,
                   head(COLLECT { MATCH (r)-[:ANCHORED_AT]->(a:Book) RETURN a.isbn }) AS anchor_isbn,
                   coalesce(r.grounding_relation_ids, []) AS grounding,
                   r.link_type AS link_type, r.evidence_text AS evidence_text, b.description AS description,
                   r.favorite_note AS favorite_note, r.search_note AS search_note, r.role_type AS role_type,
                   r.role_note AS role_note
            ORDER BY created_at DESC, rank
            """,
            {"uid": user_id, "ids": list(ids)}, read=True,
        )

    def get_recommendation(self, recommendation_id: str) -> dict | None:
        """推薦1件（user_id・isbn・anchor_isbn・response・grounding）。"""
        rows = self._run(
            """
            MATCH (r:Recommendation {id: $id})-[:FOR_USER]->(u:User), (r)-[:RECOMMENDS]->(b:Book)
            RETURN r.id AS id, u.id AS user_id, b.isbn AS isbn, r.response AS response,
                   r.withdrawn_at AS withdrawn_at,
                   r.reason_text AS reason_text, r.quoted_text AS quoted_text,
                   head(COLLECT { MATCH (r)-[:ANCHORED_AT]->(a:Book) RETURN a.isbn }) AS anchor_isbn,
                   coalesce(r.grounding_relation_ids, []) AS grounding,
                   COLLECT { MATCH (r)-[:GROUNDED_IN]->(m:Meaning) RETURN m.id } AS meaning_ids,
                   r.paths AS paths, r.moved_at AS moved_at, coalesce(r.moved_neighbors, []) AS moved_neighbors,
                   r.shown AS shown, r.presented_at AS presented_at,
                   COUNT { MATCH (r)-[:IN_RUN]->(:RecommendationRun)<-[:IN_RUN]-(o:Recommendation)
                           WHERE o.presented_at IS NOT NULL AND o <> r } AS presented_count
            """,
            {"id": recommendation_id}, read=True,
        )
        return rows[0] if rows else None

    def save_recommendation(self, rec: RecommendationIn) -> RecommendationOut:
        """推薦を記録する。GROUNDED_IN は確認済みで有効な、その利用者の Meaning だけ（ルール5）。
        VIA は経由した書誌ノード（Subject / Person / NDC / Series）、ANCHORED_AT は仮置きする隣の本。
        根拠の Meaning がない推薦は、実験条件が baseline（書誌だけで推薦する）のときだけ記録できる。"""
        via = {label: [v.key for v in rec.via if v.label == label] for label in VIA_KEYS}
        rows = self._run(
            """
            MATCH (u:User {id: $uid}), (b:Book {isbn: $isbn})
            WITH u, b,
                 [i IN $meaning_ids WHERE NOT EXISTS {
                     MATCH (m:Meaning {id: i})-[:HELD_BY]->(u)
                     WHERE m.status = 'confirmed' AND m.invalid_at IS NULL }] AS bad_meanings,
                 [k IN $via_subject WHERE NOT EXISTS { MATCH (:Subject {ndl_auth_id: k}) }]
                 + [k IN $via_person WHERE NOT EXISTS { MATCH (:Person {ndl_auth_id: k}) }]
                 + [k IN $via_ndc WHERE NOT EXISTS { MATCH (:NDC {code: k}) }]
                 + [k IN $via_series WHERE NOT EXISTS { MATCH (:Series {id: k}) }]
                 + [k IN $via_term WHERE NOT EXISTS { MATCH (:Term {text: k}) }]
                 + [k IN $via_facet WHERE NOT EXISTS { MATCH (:Facet {id: k}) }] AS bad_via,
                 $anchor IS NULL OR EXISTS { MATCH (:Book {isbn: $anchor}) } AS anchor_ok,
                 size($meaning_ids) > 0 OR coalesce($condition, u.condition) = 'baseline' AS grounded
            OPTIONAL CALL (u, b, bad_meanings, bad_via, anchor_ok, grounded) {
                WITH * WHERE size(bad_meanings) = 0 AND size(bad_via) = 0 AND anchor_ok AND grounded
                CREATE (r:Recommendation {
                    id: $id, rank: $rank, score: $score, reason_text: $reason_text, quoted_text: $quoted_text,
                    condition: coalesce($condition, u.condition), created_at: $at,
                    grounding_relation_ids: $grounding, paths: $paths,
                    link_type: $link_type, evidence_text: $evidence_text, shown: $shown, batch_id: $batch_id,
                    relevance: $relevance, term_values: $term_values, mmr_score: $mmr_score,
                    quote_id: $quote_id, evidence_id: $evidence_id, theme_key: $theme_key,
                    reason_source: $reason_source, reason_frame: $reason_frame,
                    favorite_note: $favorite_note, favorite_rank: $favorite_rank, favorite_of: $favorite_of,
                    search_note: $search_note, role_type: $role_type, role_note: $role_note,
                    role_evidence_id: $role_evidence_id
                })
                CREATE (r)-[:FOR_USER]->(u)
                CREATE (r)-[:RECOMMENDS]->(b)
                WITH r
                CALL (r) {
                    UNWIND CASE WHEN $anchor IS NULL THEN [] ELSE [$anchor] END AS a
                    MATCH (x:Book {isbn: a}) CREATE (r)-[:ANCHORED_AT]->(x)
                }
                CALL (r) { UNWIND $meaning_ids AS i MATCH (m:Meaning {id: i}) CREATE (r)-[:GROUNDED_IN]->(m) }
                CALL (r) { UNWIND $via_subject AS k MATCH (n:Subject {ndl_auth_id: k}) CREATE (r)-[:VIA]->(n) }
                CALL (r) { UNWIND $via_person AS k MATCH (n:Person {ndl_auth_id: k}) CREATE (r)-[:VIA]->(n) }
                CALL (r) { UNWIND $via_ndc AS k MATCH (n:NDC {code: k}) CREATE (r)-[:VIA]->(n) }
                CALL (r) { UNWIND $via_series AS k MATCH (n:Series {id: k}) CREATE (r)-[:VIA]->(n) }
                CALL (r) { UNWIND $via_term AS k MATCH (n:Term {text: k}) CREATE (r)-[:VIA]->(n) }
                CALL (r) { UNWIND $via_facet AS k MATCH (n:Facet {id: k}) CREATE (r)-[:VIA]->(n) }
                RETURN r
            }
            RETURN bad_meanings, bad_via, anchor_ok, grounded, r{.*} AS r, u.id AS user_id
            """,
            {"uid": rec.user_id, "isbn": rec.isbn, "id": str(uuid.uuid4()), "rank": rec.rank, "score": rec.score,
             "reason_text": rec.reason_text, "quoted_text": rec.quoted_text, "anchor": rec.anchor_isbn,
             "meaning_ids": list(dict.fromkeys(rec.meaning_ids)), "condition": rec.condition,
             "at": _utc(rec.created_at), "via_subject": via["Subject"], "via_person": via["Person"],
             "via_ndc": via["NDC"], "via_series": via["Series"], "via_term": via["Term"], "via_facet": via["Facet"],
             "grounding": list(rec.grounding_relation_ids), "paths": rec.paths_json,
             "link_type": rec.link_type, "evidence_text": rec.evidence_text, "shown": rec.shown,
             "batch_id": rec.batch_id, "relevance": rec.relevance, "term_values": rec.term_values,
             "mmr_score": rec.mmr_score, "quote_id": rec.quote_id, "evidence_id": rec.evidence_id,
             "reason_source": rec.reason_source, "reason_frame": rec.reason_frame,
             "theme_key": rec.theme_key, "favorite_note": rec.favorite_note, "favorite_rank": rec.favorite_rank,
             "favorite_of": rec.favorite_of, "search_note": rec.search_note, "role_type": rec.role_type,
             "role_note": rec.role_note, "role_evidence_id": rec.role_evidence_id},
        )
        if not rows:
            raise NotFoundError(f"利用者 {rec.user_id!r} または本 {rec.isbn!r} がありません")
        row = rows[0]
        if not row["grounded"]:
            raise GroundingError("根拠の Meaning がない推薦は記録できません（baseline の利用者を除く）")
        if row["bad_meanings"]:
            raise GroundingError(f"確認済みで有効な Meaning だけを根拠にできます: {row['bad_meanings']}")
        if row["bad_via"]:
            raise NotFoundError(f"経由した書誌ノードがありません: {row['bad_via']}")
        if not row["anchor_ok"]:
            raise NotFoundError(f"仮置きの隣の本 {rec.anchor_isbn!r} がありません")
        return RecommendationOut(user_id=row["user_id"], isbn=rec.isbn,
                                 **{k: v for k, v in row["r"].items() if k in RecommendationOut.model_fields})

    def record_response(self, recommendation_id: str, response: ResponseIn) -> RecommendationOut:
        """推薦への反応（accepted / rejected / moved）と評価（1〜5）を記録する。
        rejected のときは、その推薦の経路のうち起点の本から出ているものを rejected_paths
        （"起点のISBN|経由ノード"）に残す。次からの推薦で、同じ経路の得点を下げる（第4部 改訂版 4.6）。"""
        rejected_paths: list[str] = []
        if response.response == "rejected":
            rec = self.get_recommendation(recommendation_id)
            if rec is not None:
                rejected_paths = path_keys(rec.get("paths"), rec.get("anchor_isbn"))
        rows = self._run(
            """
            MATCH (r:Recommendation {id: $id})-[:FOR_USER]->(u:User), (r)-[:RECOMMENDS]->(b:Book)
            SET r.response = $response, r.rating_interest = $interest,
                r.rating_convincing = $convincing, r.responded_at = $at,
                r.rejected_paths = CASE WHEN $response = 'rejected' THEN $rejected_paths ELSE r.rejected_paths END
            RETURN r{.*} AS r, u.id AS user_id, b.isbn AS isbn
            """,
            {"id": recommendation_id, "response": response.response, "interest": response.rating_interest,
             "convincing": response.rating_convincing, "at": _utc(response.at), "rejected_paths": rejected_paths},
        )
        if not rows:
            raise NotFoundError(f"推薦 {recommendation_id!r} がありません")
        return RecommendationOut(user_id=rows[0]["user_id"], isbn=rows[0]["isbn"],
                                 **{k: v for k, v in rows[0]["r"].items() if k in RecommendationOut.model_fields})

    def record_moved(self, recommendation_id: str, neighbors: list[str], *, at: datetime | None = None) -> None:
        """仮置きの本を持ち主が別の場所へドラッグした（まだ本棚の本にはしない。第4部 改訂版 4.6）。
        置いた場所の左隣・右隣の本（neighbors）と日時を残す。このあと「棚に加える／いらない」で反応が決まる。"""
        rows = self._run(
            """
            MATCH (r:Recommendation {id: $id})
            SET r.moved_at = $at, r.moved_neighbors = $neighbors,
                r.move_count = coalesce(r.move_count, 0) + 1
            RETURN r.id AS id
            """,
            {"id": recommendation_id, "neighbors": list(neighbors), "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"推薦 {recommendation_id!r} がありません")

    def record_rejections(self, user_id: str, run_id: str | None, condition: str | None, items: list[dict], *,
                          at: datetime | None = None) -> None:
        """段階C の検証で捨てた推薦（recommendation_rejections）。items: [{book_id, check, problem}]。
        check は落ちた検証の名前（graph/kg/recommender.py の検証）。"""
        if not items:
            return
        self._run(
            """
            MATCH (u:User {id: $uid})
            UNWIND $items AS it
            CREATE (x:RecommendationRejection {id: randomUUID(), condition: coalesce($condition, u.condition),
                                               book_id: it.book_id, check: it.check, problem: it.problem,
                                               run_id: $run_id, created_at: $at})
            CREATE (x)-[:FOR_USER]->(u)
            """,
            {"uid": user_id, "run_id": run_id, "condition": condition, "items": items, "at": _utc(at)},
        )

    def recommendation_rejections(self, user_id: str | None = None) -> list[dict]:
        """検証で捨てた推薦の記録（評価用）。"""
        return self._run(
            """
            MATCH (x:RecommendationRejection)-[:FOR_USER]->(u:User)
            WHERE $uid IS NULL OR u.id = $uid
            RETURN u.id AS user_id, x.condition AS condition, x.book_id AS book_id, x.check AS check,
                   x.problem AS problem, x.run_id AS run_id, x.created_at AS created_at
            ORDER BY created_at
            """,
            {"uid": user_id}, read=True,
        )

    # ---------------------------------------------------------------- 内容紹介（第4部 改訂版 4.3）
    def get_descriptions(self, isbns: list[str]) -> dict[str, dict]:
        """取りに行ったことのある本の内容紹介 → {isbn: {text, source, checked_at}}（text が null なら取れなかった）。
        まだ知識グラフにない候補の本の分は BookDescription に持ち、Book があれば Book.description にも写す。"""
        rows = self._run(
            """
            UNWIND $isbns AS i
            OPTIONAL MATCH (d:BookDescription {isbn: i})
            OPTIONAL MATCH (b:Book {isbn: i})
            WITH i, d, b WHERE d IS NOT NULL OR b.description_checked_at IS NOT NULL
            RETURN i AS isbn, coalesce(d.text, b.description) AS text,
                   coalesce(d.source, b.description_source) AS source,
                   coalesce(d.checked_at, b.description_checked_at) AS checked_at
            """,
            {"isbns": list(dict.fromkeys(isbns))}, read=True,
        )
        return {r["isbn"]: r for r in rows}

    def save_descriptions(self, items: list[dict], *, at: datetime | None = None) -> None:
        """内容紹介を残す。items: [{isbn, text（取れなければ null）, source（openbd / google_books / null）}]。
        取れなかったことも checked_at で残す（description_retry_days のあいだ取りに行かない）。"""
        if not items:
            return
        self._run(
            """
            UNWIND $items AS it
            MERGE (d:BookDescription {isbn: it.isbn})
            SET d.text = it.text, d.source = it.source, d.checked_at = $at
            WITH d, it
            OPTIONAL MATCH (b:Book {isbn: it.isbn})
            FOREACH (_ IN CASE WHEN b IS NULL THEN [] ELSE [1] END |
                SET b.description = it.text, b.description_source = it.source, b.description_checked_at = $at)
            """,
            {"items": items, "at": _utc(at)},
        )

    def copy_description_to_book(self, isbn: str, text: str | None = None) -> None:
        """推薦した本を書誌層に取り込んだあと、取ってあった内容紹介を Book に写す
        （BookDescription がなければ、渡された text を写す）。"""
        self._run(
            """
            MATCH (b:Book {isbn: $isbn})
            OPTIONAL MATCH (d:BookDescription {isbn: $isbn})
            SET b.description = coalesce(d.text, $text, b.description),
                b.description_source = coalesce(d.source, b.description_source),
                b.description_checked_at = coalesce(d.checked_at, b.description_checked_at)
            """,
            {"isbn": isbn, "text": text},
        )

    def mark_reason_shown(self, recommendation_id: str, *, at: datetime | None = None) -> None:
        """理由を見せた時刻（4.5。本 → 理由の順に見せる）。2回目は変えない。"""
        rows = self._run(
            """
            MATCH (r:Recommendation {id: $id})
            SET r.reason_shown_at = coalesce(r.reason_shown_at, $at)
            RETURN r.id AS id
            """,
            {"id": recommendation_id, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"推薦 {recommendation_id!r} がありません")

    def mark_presented(self, recommendation_id: str, display_order: int, *, at: datetime | None = None) -> None:
        """参加者に見せた順番と時刻（第4部 4.5。1冊ずつ配置して見せる）。"""
        rows = self._run(
            """
            MATCH (r:Recommendation {id: $id})
            SET r.display_order = $order, r.presented_at = coalesce(r.presented_at, $at)
            RETURN r.id AS id
            """,
            {"id": recommendation_id, "order": display_order, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"推薦 {recommendation_id!r} がありません")

    def session_recommendations(self, session_id: str) -> list[dict]:
        """その対話のあとに作った、参加者に見せる推薦（proposed・shown）を順位の順に。
        id・isbn・title・reason_text・quoted_text・anchor_isbn・link_type・evidence_text・display_order・presented_at。"""
        return self._run(
            """
            MATCH (x:RecommendationRun {session_id: $sid}) WHERE coalesce(x.shown, true)
            MATCH (r:Recommendation)-[:IN_RUN]->(x), (r)-[:RECOMMENDS]->(b:Book)
            RETURN r.id AS id, b.isbn AS isbn, b.title AS title, r.reason_text AS reason_text,
                   r.quoted_text AS quoted_text, r.rank AS rank, r.link_type AS link_type,
                   r.evidence_text AS evidence_text, b.description AS description,
                   r.display_order AS display_order, r.presented_at AS presented_at,
                   r.reason_shown_at AS reason_shown_at, r.favorite_note AS favorite_note,
                   r.search_note AS search_note, r.role_type AS role_type, r.role_note AS role_note,
                   head(COLLECT { MATCH (r)-[:ANCHORED_AT]->(a:Book) RETURN a.isbn }) AS anchor_isbn,
                   coalesce(r.grounding_relation_ids, []) AS grounding
            ORDER BY r.rank
            """,
            {"sid": session_id}, read=True,
        )

    def session_runs(self, session_id: str) -> list[dict]:
        """その対話のあとに作った推薦の回（condition・status・shown）。同じ対話で作り直さないために見る。"""
        return self._run(
            """
            MATCH (x:RecommendationRun {session_id: $sid})
            RETURN x.id AS id, x.condition AS condition, x.status AS status, coalesce(x.shown, true) AS shown,
                   x.batch_id AS batch_id
            ORDER BY x.created_at
            """,
            {"sid": session_id}, read=True,
        )

    # ================================================================ 2段階の対話（第5部）
    def get_session(self, session_id: str) -> SessionOut | None:
        rows = self._run(
            "MATCH (s:Session {id: $id})-[:HELD_BY]->(u:User) RETURN s{.*} AS s, u.id AS user_id",
            {"id": session_id}, read=True,
        )
        if not rows:
            return None
        return SessionOut(user_id=rows[0]["user_id"],
                          **{k: v for k, v in rows[0]["s"].items() if k in SessionOut.model_fields})

    def set_session_phase(self, session_id: str, *, phase: int | None, phase1_ended_at: datetime | None = None,
                          phase2_started_at: datetime | None = None, end_reason: str | None = None) -> None:
        """対話の段階を変える。日時と end_reason は、渡したものだけを書く（前の値は消さない）。"""
        self._run(
            """
            MATCH (s:Session {id: $id})
            SET s.phase = $phase,
                s.phase1_ended_at = coalesce($p1, s.phase1_ended_at),
                s.phase2_started_at = coalesce($p2, s.phase2_started_at),
                s.end_reason = coalesce($reason, s.end_reason)
            """,
            {"id": session_id, "phase": phase, "p1": _utc(phase1_ended_at) if phase1_ended_at else None,
             "p2": _utc(phase2_started_at) if phase2_started_at else None, "reason": end_reason},
        )

    def set_theme_label(self, meaning_id: str, label: str) -> None:
        """確認待ちの意味づけのテーマのラベルを書き換える（第5部 5.4 の「直す」。理由・引用は変えない）。"""
        rows = self._run("MATCH (m:Meaning {id: $id}) SET m.theme_label = $label RETURN m.id AS id",
                         {"id": meaning_id, "label": label})
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")

    def set_meaning_words(self, meaning_id: str, *, label: str | None = None, reason: str | None = None,
                          utterance_id: str | None = None) -> None:
        """確認の画面の「言葉を直す」（3.3）: 確認待ちの意味づけのラベル・理由の言い方を書き換え、直した文の発話
        （Utterance（edit））を DERIVED_FROM でつなぐ。本の状態（ABOUT_BOOK）は変えない。"""
        rows = self._run(
            """
            MATCH (m:Meaning {id: $id})
            SET m.theme_label = CASE WHEN $label IS NULL THEN m.theme_label ELSE $label END,
                m.reason_text = CASE WHEN $reason IS NULL THEN m.reason_text ELSE $reason END
            WITH m
            CALL (m) {
                MATCH (x:Utterance {id: $uid}) MERGE (m)-[:DERIVED_FROM]->(x)
            }
            RETURN m.id AS id
            """,
            {"id": meaning_id, "label": label, "reason": reason, "uid": utterance_id},
        )
        if not rows:
            raise NotFoundError(f"Meaning {meaning_id!r} がありません")

    def set_preference_ranks(self, meaning_id: str, direction: str) -> dict[str, int]:
        """好きな順（arrangement・preference）の確かめた本に、今の並びと向きから順位を付ける（ABOUT_BOOK.rank。3.3）。
        段の上から、段の中は direction（left: 左の本ほど好き / right: 右の本ほど好き）の順。並びにない本は最後。
        Meaning.direction も残す。戻り値は {isbn: 順位}。"""
        if direction not in ("left", "right"):
            raise ValueError(f"direction が不明: {direction}")
        rows = self._run(
            """
            MATCH (m:Meaning {id: $id})-[:HELD_BY]->(u:User)
            SET m.direction = $dir
            WITH m, u
            MATCH (m)-[ab:ABOUT_BOOK]->(b:Book)
            CALL (ab) { WITH ab WHERE coalesce(ab.status, 'proposed') <> 'confirmed' SET ab.rank = null }   // 外した本は順位なし
            WITH m, u, ab, b WHERE ab.status = 'confirmed'
            OPTIONAL MATCH (b)-[p:PLACED_IN]->(:Shelf)<-[:HAS_SHELF]-(u) WHERE p.valid_to IS NULL
            WITH ab, b, p ORDER BY coalesce(p.tier, 999999),
                 CASE WHEN $dir = 'right' THEN -coalesce(p.position, -999999) ELSE coalesce(p.position, 999999) END,
                 b.isbn
            WITH collect({ab: ab, isbn: b.isbn}) AS xs
            UNWIND range(0, size(xs) - 1) AS i
            WITH xs[i].ab AS ab, xs[i].isbn AS isbn, i + 1 AS rank
            SET ab.rank = rank
            RETURN isbn, rank
            """,
            {"id": meaning_id, "dir": direction},
        )
        return {r["isbn"]: r["rank"] for r in rows}

    def owned_profiles(self, user_id: str) -> list[dict]:
        """本の位置づけ（4.4.6）の材料: 今も本棚にある読んだ本の書名・内容紹介・件名のキー・いちばん細かい NDC。"""
        return self._run(
            """
            MATCH (u:User {id: $uid})-[o:OWNS]->(b:Book)
            WHERE o.removed_at IS NULL AND coalesce(o.read_status, 'read') = 'read'
            RETURN b.isbn AS isbn, b.title AS title,
                   coalesce(b.description, head(COLLECT { MATCH (d:BookDescription {isbn: b.isbn}) RETURN d.text }))
                       AS description,
                   COLLECT { MATCH (b)-[:HAS_SUBJECT]->(s:Subject) RETURN s.ndl_auth_id } AS subject_keys,
                   head(COLLECT { MATCH (b)-[:CLASSIFIED_AS]->(n:NDC) RETURN n.code ORDER BY size(n.code) DESC, n.code })
                       AS ndc
            ORDER BY isbn
            """,
            {"uid": user_id}, read=True,
        )

    def book_ranks(self, meaning_id: str) -> dict[str, int]:
        """好きな順の意味づけの本ごとの順位（付いているものだけ）。"""
        rows = self._run(
            "MATCH (:Meaning {id: $id})-[ab:ABOUT_BOOK]->(b:Book) WHERE ab.rank IS NOT NULL "
            "RETURN b.isbn AS isbn, ab.rank AS rank",
            {"id": meaning_id}, read=True,
        )
        return {r["isbn"]: r["rank"] for r in rows}

    def favorite_ranks(self, user_id: str) -> dict[str, dict]:
        """推薦に使う好きな順（4.4.1）: 確かめた有効な好きな順の意味づけで、今も本棚にある本の順位。
        {isbn: {rank, of（その並びの冊数）, meaning_id}}。同じ本が2つの並びにあれば、上位の割合が高い方。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})<-[:HELD_BY]-(m:Meaning {kind: 'arrangement', reason_type: 'preference',
                                                              status: 'confirmed'})
            WHERE m.invalid_at IS NULL AND m.polarity = 1
            WITH u, m, COUNT { MATCH (m)-[x:ABOUT_BOOK {status: 'confirmed'}]->() WHERE x.rank IS NOT NULL } AS n
            MATCH (m)-[ab:ABOUT_BOOK {status: 'confirmed'}]->(b:Book)
            WHERE ab.rank IS NOT NULL AND EXISTS { MATCH (u)-[o:OWNS]->(b) WHERE o.removed_at IS NULL }
            RETURN b.isbn AS isbn, ab.rank AS rank, n AS of, m.id AS meaning_id
            ORDER BY isbn, meaning_id
            """,
            {"uid": user_id}, read=True,
        )
        out: dict[str, dict] = {}
        for r in rows:
            score = (r["of"] - r["rank"] + 1) / r["of"] if r["of"] else 0.0
            if r["isbn"] not in out or score > out[r["isbn"]]["score"]:
                out[r["isbn"]] = {"rank": r["rank"], "of": r["of"], "meaning_id": r["meaning_id"], "score": score}
        return out

    def b_used_isbns(self, user_id: str, session_id: str | None) -> set[str]:
        """その対話で「理由が違う」（b）をもう使った本（b は1冊につき1回まで。3.3）。"""
        rows = self._run(
            """
            MATCH (e:MeaningEvent {action: 'confirm_book', result: 'b', user_id: $uid})
            WHERE $sid IS NULL OR e.session_id = $sid
            RETURN DISTINCT e.isbn AS isbn
            """,
            {"uid": user_id, "sid": session_id}, read=True,
        )
        return {r["isbn"] for r in rows if r["isbn"]}

    def create_cues(self, session_id: str, cues: list[dict]) -> list[CueOut]:
        """問いのきっかけを残す（第5部 5.2）。cues: [{id, cue_type, isbns, focal_isbns, priority, reading_order, order,
        status}]。本へは INCLUDES {focal}（焦点の本か）でつなぐ。"""
        cues = [{"focal_isbns": c.get("focal_isbns") or c["isbns"], "priority": None, "reading_order": None,
                 "order": None, "status": "pending", **c} for c in cues]
        self._run(
            """
            MATCH (s:Session {id: $sid})
            UNWIND $cues AS c
            CREATE (t:Cue {id: c.id, session_id: $sid, cue_type: c.cue_type, isbns: c.isbns, focal_isbns: c.focal_isbns,
                           priority: c.priority, reading_order: c.reading_order, order: c.order, status: c.status,
                           turns: 0})
            CREATE (s)-[:TARGETS]->(t)
            WITH t, c
            CALL (t, c) {
                UNWIND c.isbns AS i MATCH (b:Book {isbn: i})
                CREATE (t)-[:INCLUDES {focal: i IN c.focal_isbns}]->(b)
            }
            """,
            {"sid": session_id, "cues": cues},
        )
        return self.cues(session_id)

    def cues(self, session_id: str) -> list[CueOut]:
        """その対話のきっかけ（聞く順）。以前の TargetCluster も Cue として読む（migrate の DATA_MIGRATIONS）。"""
        rows = self._run(
            """
            MATCH (:Session {id: $sid})-[:TARGETS]->(t:Cue)
            RETURN t{.*} AS t ORDER BY coalesce(t.order, 1000000), t.id
            """,
            {"sid": session_id}, read=True,
        )
        return [CueOut(**{k: v for k, v in r["t"].items() if k in CueOut.model_fields}) for r in rows]

    def update_cue(self, cue_id: str, *, status: str | None = None, turns: int | None = None) -> None:
        self._run(
            """
            MATCH (t:Cue {id: $id})
            SET t.status = coalesce($status, t.status), t.turns = coalesce($turns, t.turns)
            """,
            {"id": cue_id, "status": status, "turns": turns},
        )

    def add_cue(self, session_id: str, cue: dict) -> CueOut:
        """あとから足すきっかけ（第2段階の思い入れの本: cue_type = deep）。"""
        self.create_cues(session_id, [cue])
        return next(c for c in self.cues(session_id) if c.id == cue["id"])

    def cue_outcomes(self, user_ids: list[str] | None = None) -> list[dict]:
        """評価用: きっかけごとの結果（第5部 5.6）。型・往復数・状態・焦点の本と、そのきっかけの発話から確かめた
        意味づけ（kind・本）と、その意味づけを根拠にした推薦の数。user_ids を渡せば、その人だけ。"""
        return self._run(
            """
            MATCH (u:User)<-[:HELD_BY]-(s:Session)-[:TARGETS]->(t:Cue)
            WHERE ($uids IS NULL OR u.id IN $uids) AND t.cue_type <> 'deep'
            OPTIONAL MATCH (x:Utterance {cluster_id: t.id})
            WITH u, s, t, collect(x) AS xs
            RETURN u.id AS user_id, s.id AS session_id, s.started_at AS started_at, t.id AS cue_id,
                   t.cue_type AS cue_type, t.status AS status, coalesce(t.turns, 0) AS turns,
                   coalesce(t.focal_isbns, t.isbns) AS focal_isbns,
                   COLLECT { UNWIND xs AS x MATCH (m:Meaning {status: 'confirmed'})-[:DERIVED_FROM]->(x)
                             RETURN DISTINCT {id: m.id, kind: m.kind,
                                              books: COLLECT { MATCH (m)-[:ABOUT_BOOK {status: 'confirmed'}]->(b:Book)
                                                               RETURN b.isbn },
                                              recommended: COUNT { MATCH (r:Recommendation)-[:GROUNDED_IN]->(m) WHERE coalesce(r.shown, true) }} }
                     AS meanings
            ORDER BY started_at, t.order
            """,
            {"uids": user_ids}, read=True,
        )

    def add_cherish(self, user_id: str, isbn: str, *, session_id: str, chosen_from: str,
                    at: datetime | None = None) -> None:
        """思い入れのある本（第5部 5.4）。chosen_from: top_candidates / other。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid}), (b:Book {isbn: $isbn})
            CREATE (u)-[:CHERISHES {session_id: $sid, chosen_from: $from, at: $at}]->(b)
            RETURN b.isbn AS isbn
            """,
            {"uid": user_id, "isbn": isbn, "sid": session_id, "from": chosen_from, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} または本 {isbn!r} がありません")

    def cherished_isbns(self, user_id: str) -> list[str]:
        """思い入れのある本（実験を始めた利用者は、開始より後に選んだものだけ。今も本棚にある本）。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})-[c:CHERISHES]->(b:Book)
            WHERE (u.experiment_started_at IS NULL OR c.at >= u.experiment_started_at)
              AND EXISTS { MATCH (u)-[o:OWNS]->(b) WHERE o.removed_at IS NULL }
            RETURN DISTINCT b.isbn AS isbn ORDER BY isbn
            """,
            {"uid": user_id}, read=True,
        )
        return [r["isbn"] for r in rows]

    def answered_isbns(self, session_id: str) -> list[str]:
        """その対話で「答えあり」になった本（第5部 5.3）: その対話の発話から取り出して確認済みになった意味づけ
        （ABOUT_BOOK.status = confirmed）の本、確認済みの no_meaning の本、外した本で c・d を選んだ本。"""
        rows = self._run(
            """
            MATCH (s:Session {id: $sid})
            WITH s, COLLECT { MATCH (m:Meaning)-[:DERIVED_FROM]->(:Utterance)-[:SAID_IN]->(s) RETURN DISTINCT m } AS ms
            WITH s, ms,
                 COLLECT { UNWIND ms AS m MATCH (m)-[:ABOUT_BOOK {status: 'confirmed'}]->(b:Book)
                           WHERE m.status = 'confirmed' AND m.invalid_at IS NULL RETURN DISTINCT b.isbn } AS confirmed,
                 COLLECT { UNWIND ms AS m MATCH (e:MeaningEvent {action: 'confirm_book', meaning_id: m.id})
                           WHERE e.result IN ['c', 'd'] RETURN DISTINCT e.isbn } AS declined
            RETURN confirmed + declined AS isbns
            """,
            {"sid": session_id}, read=True,
        )
        return sorted(set(rows[0]["isbns"])) if rows else []

    def cluster_turns(self, user_id: str) -> list[dict]:
        """評価用: まとまりごとの往復数（本1冊あたりの往復数のばらつきを見る。第5部 5.6）。"""
        return self._run(
            """
            MATCH (u:User {id: $uid})<-[:HELD_BY]-(s:Session)-[:TARGETS]->(t:TargetCluster)
            WHERE t.status <> 'skipped'
            RETURN s.id AS session_id, t.id AS cluster_id, t.kind AS kind, t.isbns AS isbns, t.turns AS turns,
                   t.status AS status
            """,
            {"uid": user_id}, read=True,
        )

    # ================================================================ 観点（第4部 4.1）
    def attach_facets(self, meaning_id: str, facets: list[dict], *, at: datetime | None = None) -> list[str]:
        """意味づけの観点を作り直す（前の観点には invalid_at を付ける）。facets: [{label, utterance_ids,
        subjects: [{id, label}], terms: [str]}]。どれもシステムが推し量ったもの（confirmed: false）。作った id を返す。"""
        items = [{**f, "id": str(uuid.uuid4())} for f in facets]
        self._run(
            """
            MATCH (m:Meaning {id: $mid})
            CALL (m) {
                MATCH (m)-[:HAS_FACET]->(old:Facet) WHERE old.invalid_at IS NULL
                SET old.invalid_at = $at
            }
            WITH m
            UNWIND $items AS it
            CREATE (f:Facet {id: it.id, label: it.label, utterance_ids: it.utterance_ids, created_at: $at,
                             invalid_at: null})
            CREATE (m)-[:HAS_FACET {source: 'llm', confirmed: false}]->(f)
            WITH f, it
            CALL (f, it) {
                UNWIND it.subjects AS sj
                MERGE (s:Subject {ndl_auth_id: sj.id}) ON CREATE SET s.label = sj.label
                CREATE (f)-[:ALIGNED_WITH {source: 'llm', confirmed: false}]->(s)
            }
            CALL (f, it) {
                UNWIND it.terms AS w
                MERGE (t:Term {text: w})
                CREATE (f)-[:HAS_TERM {source: 'llm', confirmed: false}]->(t)
            }
            """,
            {"mid": meaning_id, "items": items, "at": _utc(at)},
        )
        return [i["id"] for i in items]

    def facets_of(self, meaning_id: str) -> list[dict]:
        """有効な観点（id・label・utterance_ids・件名・検索語）。"""
        return self._run(
            """
            MATCH (:Meaning {id: $mid})-[:HAS_FACET]->(f:Facet) WHERE f.invalid_at IS NULL
            RETURN f.id AS id, f.label AS label, f.utterance_ids AS utterance_ids,
                   COLLECT { MATCH (f)-[:ALIGNED_WITH]->(s:Subject) RETURN {id: s.ndl_auth_id, label: s.label} } AS subjects,
                   COLLECT { MATCH (f)-[:HAS_TERM]->(t:Term) RETURN t.text } AS terms
            ORDER BY f.created_at, f.id
            """,
            {"mid": meaning_id}, read=True,
        )

    def meanings_without_facets(self, user_id: str | None = None) -> list[str]:
        """観点がまだない、確認済みで有効な肯定の意味づけ（scripts/backfill_facets.py）。"""
        rows = self._run(
            """
            MATCH (m:Meaning {status: 'confirmed'})-[:HELD_BY]->(u:User)
            WHERE ($uid IS NULL OR u.id = $uid) AND m.invalid_at IS NULL AND m.polarity = 1
              AND m.kind IN ['evocation', 'group', 'connection'] AND coalesce(m.basis, 'experience') <> 'expectation'
              AND NOT EXISTS { MATCH (m)-[:HAS_FACET]->(f:Facet) WHERE f.invalid_at IS NULL }
            RETURN m.id AS id ORDER BY m.created_at
            """,
            {"uid": user_id}, read=True,
        )
        return [r["id"] for r in rows]

    # ---------------------------------------------------------------- NDL の総件数（4.2・4.4.1 の idf）
    def set_ndl_counts(self, items: list[dict], *, at: datetime | None = None) -> None:
        """書誌ノードの NDL の検索の総件数を残す。items: [{label（Person / Subject / NDC / Series）, key, count}]。
        まだ知識グラフにないノードには書かない。"""
        if not items:
            return
        self._run(
            """
            UNWIND $items AS it
            OPTIONAL MATCH (p:Person {ndl_auth_id: it.key}) WHERE it.label = 'Person'
            OPTIONAL MATCH (s:Subject {ndl_auth_id: it.key}) WHERE it.label = 'Subject'
            OPTIONAL MATCH (n:NDC {code: it.key}) WHERE it.label = 'NDC'
            OPTIONAL MATCH (r:Series {id: it.key}) WHERE it.label = 'Series'
            WITH it, coalesce(p, s, n, r) AS x WHERE x IS NOT NULL
            SET x.ndl_count = it.count, x.ndl_count_at = $at
            """,
            {"items": items, "at": _utc(at)},
        )

    def ndl_counts(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        """残してある NDL の総件数 → {(label, key): count}。"""
        rows = self._run(
            """
            UNWIND $items AS it
            OPTIONAL MATCH (p:Person {ndl_auth_id: it.key}) WHERE it.label = 'Person'
            OPTIONAL MATCH (s:Subject {ndl_auth_id: it.key}) WHERE it.label = 'Subject'
            OPTIONAL MATCH (n:NDC {code: it.key}) WHERE it.label = 'NDC'
            OPTIONAL MATCH (r:Series {id: it.key}) WHERE it.label = 'Series'
            WITH it, coalesce(p, s, n, r) AS x WHERE x IS NOT NULL AND x.ndl_count IS NOT NULL
            RETURN it.label AS label, it.key AS key, x.ndl_count AS count
            """,
            {"items": [{"label": a, "key": b} for a, b in keys]}, read=True,
        )
        return {(r["label"], r["key"]): r["count"] for r in rows}

    # ---------------------------------------------------------------- 照合の第2段（4.3）
    def save_fit_judgment(self, user_id: str, j: dict, *, at: datetime | None = None) -> None:
        """j: {meaning_id, isbn, relation（あり / なし）, utterance_id, evidence_id, why, model, temperature}。
        temperature は使った温度（指定できないモデルで既定のままなら None。4.3）。"""
        self._run(
            """
            MATCH (u:User {id: $uid})
            CREATE (x:FitJudgment {meaning_id: $j.meaning_id, isbn: $j.isbn, relation: $j.relation,
                                   utterance_id: $j.utterance_id, evidence_id: $j.evidence_id, why: $j.why,
                                   model: $j.model, temperature: $temperature, created_at: $at})
            CREATE (x)-[:FOR_USER]->(u)
            """,
            {"uid": user_id, "j": j, "temperature": j.get("temperature"), "at": _utc(at)},
        )

    def fit_judgments(self, user_id: str, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
        """（意味づけ・本）の組ごとの、いちばん新しい判定（使い回す）。"""
        if not pairs:
            return {}
        rows = self._run(
            """
            UNWIND $pairs AS pr
            MATCH (:User {id: $uid})<-[:FOR_USER]-(x:FitJudgment {meaning_id: pr[0], isbn: pr[1]})
            WITH pr, x ORDER BY x.created_at DESC
            WITH pr, head(collect(x)) AS x
            RETURN pr[0] AS meaning_id, pr[1] AS isbn, x.relation AS relation, x.utterance_id AS utterance_id,
                   x.evidence_id AS evidence_id, x.why AS why, x.model AS model, x.temperature AS temperature
            """,
            {"uid": user_id, "pairs": [list(p) for p in pairs]}, read=True,
        )
        return {(r["meaning_id"], r["isbn"]): r for r in rows}

    # ---------------------------------------------------------------- 推薦の記録（研究者用）
    def save_recommendation_run(self, user_id: str, run_id: str, *, condition: str | None, status: str,
                                error: str | None, trace_json: str, recommendation_ids: list[str],
                                at: datetime | None = None, shown: bool = True, batch_id: str | None = None,
                                session_id: str | None = None) -> None:
        """1回の推薦の記録（RecommendationRun）。trace は JSON の文字列（graph/kg/recommender.py）。
        記録した推薦は (Recommendation)-[:IN_RUN]->(RecommendationRun) でつなぐ。"""
        self._run(
            """
            MATCH (u:User {id: $uid})
            CREATE (x:RecommendationRun {id: $id, condition: coalesce($condition, u.condition), status: $status,
                                         error: $error, created_at: $at, trace: $trace, shown: $shown,
                                         batch_id: $batch_id, session_id: $session_id})
            CREATE (x)-[:FOR_USER]->(u)
            WITH x
            CALL (x) { UNWIND $rids AS rid MATCH (r:Recommendation {id: rid}) CREATE (r)-[:IN_RUN]->(x) }
            """,
            {"uid": user_id, "id": run_id, "condition": condition, "status": status, "error": error,
             "at": _utc(at), "trace": trace_json, "rids": list(recommendation_ids), "shown": shown,
             "batch_id": batch_id, "session_id": session_id},
        )

    def list_recommendation_runs(self, user_id: str, limit: int = 50, since: datetime | None = None) -> list[dict]:
        """推薦の記録の一覧（新しい順）: id・created_at・condition・status・error・推薦の数。since より後だけ。"""
        return self._run(
            """
            MATCH (:User {id: $uid})<-[:FOR_USER]-(x:RecommendationRun)
            WHERE $since IS NULL OR x.created_at >= $since
            RETURN x.id AS id, x.created_at AS created_at, x.condition AS condition, x.status AS status,
                   x.error AS error, COUNT { (:Recommendation)-[:IN_RUN]->(x) } AS recommendations
            ORDER BY created_at DESC LIMIT $limit
            """,
            {"uid": user_id, "limit": limit, "since": since}, read=True,
        )

    def recommendation_run_users(self) -> list[dict]:
        """推薦の記録がある利用者（user_id・condition・記録の数・最後の記録）。"""
        return self._run(
            """
            MATCH (u:User)<-[:FOR_USER]-(x:RecommendationRun)
            RETURN u.id AS user_id, u.condition AS condition, count(x) AS runs, max(x.created_at) AS last
            ORDER BY last DESC
            """,
            read=True,
        )

    def get_recommendation_run(self, run_id: str) -> dict | None:
        """推薦の記録1件と、その回の推薦（反応つき）。trace は JSON の文字列のまま返す。"""
        rows = self._run(
            """
            MATCH (x:RecommendationRun {id: $id})-[:FOR_USER]->(u:User)
            RETURN x.id AS id, u.id AS user_id, x.created_at AS created_at, x.condition AS condition,
                   x.status AS status, x.error AS error, x.trace AS trace,
                   COLLECT { MATCH (r:Recommendation)-[:IN_RUN]->(x), (r)-[:RECOMMENDS]->(b:Book)
                             RETURN {id: r.id, isbn: b.isbn, title: b.title, rank: r.rank, score: r.score,
                                     reason_text: r.reason_text, quoted_text: r.quoted_text,
                                     response: r.response, responded_at: r.responded_at,
                                     grounding: coalesce(r.grounding_relation_ids, []),
                                     anchor_isbn: head(COLLECT { MATCH (r)-[:ANCHORED_AT]->(a:Book) RETURN a.isbn })}
                             ORDER BY r.rank } AS recommendations
            """,
            {"id": run_id}, read=True,
        )
        return rows[0] if rows else None

    def recommendation_run_of(self, recommendation_id: str) -> str | None:
        rows = self._run("MATCH (:Recommendation {id: $id})-[:IN_RUN]->(x:RecommendationRun) RETURN x.id AS id",
                         {"id": recommendation_id}, read=True)
        return rows[0]["id"] if rows else None

    # ---------------------------------------------------------------- 実験の開始（研究者用）
    def start_experiment(self, user_id: str, at: datetime | None = None) -> dict:
        """この利用者の実験を、at から始める（何も削除しない）。
          - User.experiment_started_at を記録する
          - 今の並び（PLACED_IN・ADJACENT_TO・IN_GROUP）を at で終え、同じ並びを at からの最初の配置として作り直す
          - 有効な意味づけを at で終える（invalid_at・ended_by = "experiment_start"）。推薦の根拠・テーマの統合に使わない
          - まだ答えていない推薦を取り下げる（withdrawn_at）。使っていない次の問いの候補を使ったことにする
        もう一度呼ぶと、その時刻から始め直す。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})
            SET u.experiment_started_at = $at
            WITH u, COLLECT { MATCH (u)-[:HAS_SHELF]->(s:Shelf) RETURN s.id } AS shelf_ids
            CALL (u) {
                MATCH (u)-[:HAS_SHELF]->(s:Shelf)<-[r:PLACED_IN]-(b:Book) WHERE r.valid_to IS NULL
                SET r.valid_to = $at
                CREATE (b)-[n:PLACED_IN]->(s) SET n = properties(r), n.valid_from = $at, n.valid_to = null
                RETURN count(n) AS placed
            }
            CALL (shelf_ids) {
                MATCH (a:Book)-[r:ADJACENT_TO]->(b:Book) WHERE r.valid_to IS NULL AND r.shelf_id IN shelf_ids
                SET r.valid_to = $at
                CREATE (a)-[n:ADJACENT_TO]->(b) SET n = properties(r), n.valid_from = $at, n.valid_to = null
                RETURN count(n) AS adjacent
            }
            CALL (shelf_ids) {
                MATCH (b:Book)-[r:IN_GROUP]->(g) WHERE r.valid_to IS NULL AND r.shelf_id IN shelf_ids
                SET r.valid_to = $at
                CREATE (b)-[n:IN_GROUP]->(g) SET n = properties(r), n.valid_from = $at, n.valid_to = null
                RETURN count(n) AS grouped
            }
            CALL (u) {
                MATCH (u)<-[:HELD_BY]-(m:Meaning) WHERE m.invalid_at IS NULL
                SET m.invalid_at = $at, m.ended_by = 'experiment_start'
                RETURN count(m) AS meanings
            }
            CALL (u) {
                MATCH (u)<-[:FOR_USER]-(r:Recommendation) WHERE r.response IS NULL AND r.withdrawn_at IS NULL
                SET r.withdrawn_at = $at
                RETURN count(r) AS withdrawn
            }
            CALL (u) {
                MATCH (u)<-[:FOR_USER]-(q:QuestionCue) WHERE q.used_at IS NULL
                SET q.used_at = $at, q.used_in = 'experiment_start'
                RETURN count(q) AS cues
            }
            RETURN u.experiment_started_at AS started_at, placed, adjacent, grouped, meanings, withdrawn, cues
            """,
            {"uid": user_id, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        return rows[0]

    def list_users(self) -> list[dict]:
        """利用者の一覧（研究者用）: id・condition・experiment_started_at・推薦の記録の数（開始後）。"""
        return self._run(
            """
            MATCH (u:User)
            RETURN u.id AS user_id, u.condition AS condition, u.experiment_started_at AS experiment_started_at,
                   COUNT { MATCH (u)<-[:FOR_USER]-(x:RecommendationRun)
                           WHERE u.experiment_started_at IS NULL OR x.created_at >= u.experiment_started_at } AS runs
            ORDER BY user_id
            """,
            read=True,
        )

    def experiment_started_at(self, user_id: str) -> datetime | None:
        rows = self._run("MATCH (u:User {id: $uid}) RETURN u.experiment_started_at AS at", {"uid": user_id}, read=True)
        return rows[0]["at"] if rows else None

    # ---------------------------------------------------------------- 次の問いの候補（QuestionCue）
    def create_question_cue(self, user_id: str, kind: str, isbns: list[str], *,
                            recommendation_id: str | None = None, source: str | None = None,
                            at: datetime | None = None) -> str:
        """次の対話の最初の問いの候補を残す（第4部 改訂版 4.6）。kind: placement（並びについて。source は
        accepted = 推薦の本を起点の隣のまま棚に加えた / moved = 別の場所に置いてから棚に加えた）/
        read_completed（読み終えた本。isbns は1冊）。古い記録の kind accepted・moved は placement と同じに扱う。
        isbns は問いの対象の本（順番どおり）。取り出すときは read_completed を先にする。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})
            CREATE (q:QuestionCue {id: $id, kind: $kind, source: $source, isbns: $isbns, created_at: $at,
                                   used_at: null})
            CREATE (q)-[:FOR_USER]->(u)
            WITH q
            CALL (q) { UNWIND $isbns AS i MATCH (b:Book {isbn: i}) CREATE (q)-[:ABOUT_BOOK]->(b) }
            CALL (q) { UNWIND CASE WHEN $rid IS NULL THEN [] ELSE [$rid] END AS rid
                       MATCH (r:Recommendation {id: rid}) CREATE (q)-[:FROM_RECOMMENDATION]->(r) }
            RETURN q.id AS id
            """,
            {"uid": user_id, "id": str(uuid.uuid4()), "kind": kind, "isbns": list(isbns),
             "rid": recommendation_id, "source": source, "at": _utc(at)},
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        return rows[0]["id"]

    def take_question_cue(self, user_id: str, session_id: str | None = None, *,
                          at: datetime | None = None) -> dict | None:
        """まだ使っていない問いの候補（read_completed）のうち、いちばん古いものを1つ取り出し、使った印（used_at）を付ける。
        対象の本がもう所持されていなければ飛ばす。前の版の placement・accepted・moved の候補は使わない。"""
        rows = self._run(
            """
            MATCH (u:User {id: $uid})<-[:FOR_USER]-(q:QuestionCue) WHERE q.used_at IS NULL
              AND q.kind = 'read_completed'   // 推薦の並びについての問い（placement）は使わない（第4部 改訂版 4.5）
              AND all(i IN q.isbns WHERE EXISTS { MATCH (u)-[o:OWNS]->(:Book {isbn: i}) WHERE o.removed_at IS NULL })
            WITH q ORDER BY CASE q.kind WHEN 'read_completed' THEN 0 ELSE 1 END, q.created_at LIMIT 1
            SET q.used_at = $at, q.used_in = $sid
            RETURN q.id AS id,
                   CASE WHEN q.kind IN ['accepted', 'moved'] THEN 'placement' ELSE q.kind END AS kind,
                   coalesce(q.source, CASE WHEN q.kind IN ['accepted', 'moved'] THEN q.kind END) AS source,
                   q.isbns AS isbns
            """,
            {"uid": user_id, "sid": session_id, "at": _utc(at)},
        )
        return rows[0] if rows else None

    # ================================================================ 時点指定
    def get_graph_as_of(self, user_id: str, as_of: datetime) -> GraphSnapshot:
        """as_of の時点で有効だった所持・配置・まとまり・意味づけを返す（区間は [始まり, 終わり)）。
        Meaning の status は、その時点より後に確認・却下されたものは proposed として返す。"""
        at = _utc(as_of)
        rows = self._run(
            """
            MATCH (u:User {id: $uid})
            RETURN
              COLLECT { MATCH (u)-[o:OWNS]->(b:Book)
                        WHERE o.since <= $at AND (o.removed_at IS NULL OR $at < o.removed_at)
                        RETURN DISTINCT b.isbn AS isbn ORDER BY isbn } AS owned,
              COLLECT { MATCH (u)-[:HAS_SHELF]->(s:Shelf)<-[r:PLACED_IN]-(b:Book)
                        WHERE r.valid_from <= $at AND (r.valid_to IS NULL OR $at < r.valid_to)
                        RETURN {isbn: b.isbn, shelf_id: s.id, tier: r.tier, position: r.position} AS p
                        ORDER BY p.shelf_id, p.tier, p.position } AS placements,
              COLLECT { MATCH (u)-[:HAS_SHELF]->(s:Shelf)
                        MATCH (a:Book)-[r:ADJACENT_TO {shelf_id: s.id}]->(b:Book)
                        WHERE r.valid_from <= $at AND (r.valid_to IS NULL OR $at < r.valid_to)
                        RETURN {isbn_a: a.isbn, isbn_b: b.isbn, shelf_id: s.id} AS p
                        ORDER BY p.shelf_id, p.isbn_a, p.isbn_b } AS adjacencies,
              COLLECT { MATCH (u)-[:HAS_SHELF]->(s:Shelf)
                        MATCH (b:Book)-[r:IN_GROUP {shelf_id: s.id}]->(g:Group)
                        WHERE r.valid_from <= $at AND (r.valid_to IS NULL OR $at < r.valid_to)
                        RETURN {isbn: b.isbn, group_id: g.id, label: g.label} AS p
                        ORDER BY p.group_id, p.isbn } AS groups,
              COLLECT { MATCH (m:Meaning)-[:HELD_BY]->(u)
                        WHERE m.valid_from <= $at AND (m.invalid_at IS NULL OR $at < m.invalid_at)
                        RETURN m{.*,
                            status: CASE WHEN m.decided_at IS NOT NULL AND $at < m.decided_at
                                         THEN 'proposed' ELSE m.status END,
                            decided_at: CASE WHEN m.decided_at IS NOT NULL AND $at < m.decided_at
                                             THEN null ELSE m.decided_at END,
                            user_id: u.id,
                            book_isbns: COLLECT { MATCH (m)-[ab:ABOUT_BOOK]->(b:Book)
                                                  WHERE NOT (ab.status = 'rejected' AND ab.decided_at <= $at)
                                                  RETURN b.isbn ORDER BY b.isbn },
                            theme_ids: COLLECT { MATCH (m)-[:EXPRESSES]->(t:Theme) RETURN t.id ORDER BY t.id },
                            utterance_ids: COLLECT { MATCH (m)-[:DERIVED_FROM]->(x:Utterance)
                                                     RETURN x.id ORDER BY x.id },
                            supersedes: head(COLLECT { MATCH (m)-[:SUPERSEDES]->(o:Meaning) RETURN o.id })
                        } AS mm
                        ORDER BY mm.created_at, mm.id } AS meanings
            """,
            {"uid": user_id, "at": at},
            read=True,
        )
        if not rows:
            raise NotFoundError(f"利用者 {user_id!r} がありません")
        r = rows[0]
        return GraphSnapshot(user_id=user_id, as_of=at, owned_isbns=r["owned"], placements=r["placements"],
                             adjacencies=r["adjacencies"], groups=r["groups"],
                             meanings=[MeaningOut(**m) for m in r["meanings"]])
