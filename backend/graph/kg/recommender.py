"""推薦（確定スキーマの知識グラフ）。設計書 第5章 5.4、docs/system_definition.md 第4部 推薦定義（改訂版）。

段階A 候補生成（generate_candidates。4.1・4.2）
  起点は必ず意味づけ層（確認済み・有効・肯定・basis=experience の Meaning と、確認済みで read の本）。
    テーマ（書誌）:   [User -value-> ] Theme <-evocation/group- 起点の Book -(WRITTEN_BY|HAS_SUBJECT|CLASSIFIED_AS)-> 書誌ノード <- 候補
    テーマ（件名）:   [User -value-> ] Theme <-意味づけ- 起点の Book -ALIGNED_WITH-> Subject（NDLSH）<-HAS_SUBJECT- 候補
    テーマ（検索語）: [User -value-> ] Theme <-意味づけ- 起点の Book -HAS_TERM-> 検索語 -MATCHES- 候補
                      （候補の書名か件名に検索語がそのまま含まれる。内容紹介との照合は段階B）
    つながり（書誌）: Book1 -connection- Book2、どちらか一方の書誌ノード <- 候補（2冊に共通する書誌ノードを条件にしない）
    つながり（件名・検索語）: connection の Meaning -ALIGNED_WITH-> Subject、-HAS_TERM-> 検索語 ～ 候補
  件名と検索語は意味づけを確かめたときに作ったもの（graph/kg/meaning_terms.py。confirmed = false）。
  ノード（書誌ノード・件名・検索語）ごとにまとめ、書誌の経路（著者・件名）と意味の経路（件名・検索語）を
  強い順のまま交互に max_seed_nodes 個まで探す。分類（NDC）は候補が ndc_only_when_fewer_than 冊に満たないときだけ。
  1つにつき search_per_node 冊を取り、出版年の新しい順に並べ、そのノードを本当に持つ本を keep_per_node 冊まで残す
  （NDL の五十音順の偏りを減らす）。検索語は書名（title=）と件名（subject=）の両方で探す。
  探した結果は candidate_cache_hours のあいだ使い回し、意味づけを確かめた直後に裏で先に探しておく（prefetch）。
  1人の著者から残す候補は max_per_author 冊まで。候補はそこに至った経路をすべて持つ。
  本棚にある本（読んだ・読んでない）・あったことのある本・「いらない」と答えた本・仮置き中の本・手持ちと同じ書名の本は除く。
  baseline の利用者は、意味づけを使わず手持ちの read の本の書誌ノードだけを起点にする（実験条件）。

段階B 内容紹介と得点づけ（score_candidates。4.3）
  候補ごとに内容紹介を取る（graph/kg/description.py。openBD → Google Books）。
  score = w1×意味づけの強さ + w2×書誌的な近さ + w4×内容の合い方 − w3×重複ペナルティ（config/recommend.json）
    意味づけの強さ: 同じテーマを表す確認済みの意味づけの確信度を合わせたもの（value があれば value_bonus を足す）
                    （話した量に左右されないよう本1冊ごとに数える: min(1, テーマを支える確認済み experience の本の冊数 / 3)
                    ＋ value_bonus ＋ 思い入れの本を含めば cherished_bonus。上限1。確信度・件数・発話の回数・減衰は使わない。
                    つながりは確認済みなら1）。baseline はそのノードを持つ手持ちの本の数 ÷ 3（最大1）
    書誌的な近さ: 0.5×min(1, 2/書誌部分の長さ) + 0.5×min(1, 起点の本と重なる書誌ノードの数/3)。意味の経路は 0
    内容の合い方: 意味づけの文（理由・テーマのラベル・根拠の発話）と内容紹介の埋め込みのコサイン類似度（0 未満は 0）。
                  baseline は起点の本の内容紹介と候補の内容紹介の類似度
    重複ペナルティ: すでに上にある本との似かたの最大値（同じ著者 1、同じ NDC だけ 0.5。MMR のように1冊ずつ選ぶ）
  「いらない」と答えた推薦と同じ経路（起点と経由ノード）は、その経路の得点を rejected_path_penalty 倍にする。
  意味の経路だけで来た候補は、内容紹介があり内容の合い方が min_fit 以上のときだけ残す。
  上位10件に同じ著者は max_same_author_top10 冊まで。上位 top_n 件を段階Cに渡す。

段階C 再ランキングと理由（choose。4.4）
  候補（内容紹介つき）と、経路上の関係（関係 ID・種類・理由・根拠の発話）を部分グラフの JSON にして LLM に渡し、3冊を選ばせる。
  検証（validate。通らない推薦は捨て、残りの候補から選び直させて補う。捨てた分は recommendation_rejections に残す）。
  根拠のない理由は、決して保存も表示もしない。

関係 ID: 意味づけの関係は Meaning の id。書誌の関係は「種類:ISBN:キー」（例 "WRITTEN_BY:9784…:00104237"）。
  意味の経路は "ALIGNED_WITH:MeaningのID:件名のID"・"HAS_TERM:MeaningのID:語" と、候補側の
  "HAS_SUBJECT:ISBN:件名のID"・"MATCHES:ISBN:語:場所"（場所は title か subject）。内容紹介は "DESCRIPTION:ISBN"。

条件（第4部 4.7）: proposed（すべて）・baseline（意味づけを使わず、読んだ本の書誌ノードだけ。起点の本を seed_isbns に
  限れる）・no_meaning_paths（意味の経路を作らない）・no_content_check（min_fit で落とさず、content の fit・evidence を検証しない）。
  参加者に見せるのは proposed だけ（shown）。同じ時点の4条件は batch_id で束ね、NDL と内容紹介の結果を使い回す。

推薦の記録（RecommendationRun）: 1回の推薦ごとに、起点のノード・除いた本の数・上位の候補と得点の内訳・
LLM の提案と検証の結果を trace（JSON）に残す。研究者用の画面（/research/recommendations）がこれを読む。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable

from pydantic import BaseModel

from .config import RecommendSettings, load_recommend_settings
from .llm_json import LLMOutputError, call_json
from .models import BookIn, RecommendationIn, ViaNode, fallback_key

logger = logging.getLogger(__name__)

BIB_RELS = ("WRITTEN_BY", "HAS_SUBJECT", "CLASSIFIED_AS")
SEM_RELS = ("ALIGNED_WITH", "HAS_TERM", "MATCHES")   # システムが推し量った関係（confirmed = false）
MEANING_REL = {"value": "VALUES", "evocation": "EVOKES", "group": "GROUPED_AS", "connection": "CONNECTED_BECAUSE"}
PUSHY = ("きっと", "気に入", "間違いな", "必ず", "ぜひ", "絶対")
LINK_TYPES = ("bibliographic", "content")


def _val(x) -> str:
    return x.value if hasattr(x, "value") else str(x)


def bib_rel_id(rel: str, isbn: str, key: str) -> str:
    return f"{rel}:{isbn}:{key}"


def aligned_rel_id(meaning_id: str, subject_key: str) -> str:
    return f"ALIGNED_WITH:{meaning_id}:{subject_key}"


def term_rel_id(meaning_id: str, term: str) -> str:
    return f"HAS_TERM:{meaning_id}:{term}"


def match_rel_id(isbn: str, term: str, place: str) -> str:
    return f"MATCHES:{isbn}:{term}:{place}"


def description_rel_id(isbn: str) -> str:
    return f"DESCRIPTION:{isbn}"


def _norm(text: str | None) -> str:
    """比べるための形（全角半角をそろえ、空白を除く）。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def _title_key(title: str | None) -> str:
    """同じ本の別の版・上下巻をそろえるための書名（副題・原題・巻・記号を除く）。
    「アイネクライネナハトムジーク = Eine kleine Nachtmusik」「同. 上」「同 下巻」→ 同じ。"""
    t = unicodedata.normalize("NFKC", title or "")
    t = re.split(r"\s[:：=]\s|[:：=]", t)[0]
    t = re.sub(r"(\s*[.．,、]\s*|\s+)(上|中|下|前編|後編|[上中下]巻|第?\d+巻?|[IVX]+)$", "", t.strip())
    return re.sub(r"[\s\W_]+", "", t).lower()


def _title_core(title: str | None) -> str:
    """理由に書名が入っているかを見るときの書名（副題を除いた先頭の8文字）。"""
    t = unicodedata.normalize("NFKC", title or "")
    return _norm(re.split(r"\s[:：]\s|[:：]", t)[0])[:8]


def book_bib(book: BookIn) -> set[tuple[str, str, str]]:
    """BookIn の書誌の関係 {(種類, ラベル, キー)}（upsert_book と同じキーの決め方）。"""
    out = set()
    for a in book.authors:
        out.add(("WRITTEN_BY", "Person", a.person.ndl_auth_id or fallback_key("name", a.person.name)))
    for s in book.subjects:
        out.add(("HAS_SUBJECT", "Subject", s.ndl_auth_id or fallback_key("label", s.label)))
    if book.ndc:
        out.add(("CLASSIFIED_AS", "NDC", book.ndc.code))
    return out


def term_place(book: BookIn, term: str) -> str | None:
    """候補の書名・件名に検索語がそのまま含まれる場所（"title" / "subject"）。なければ None
    （検索に当たっただけでは経路にしない。内容紹介との照合は段階B で行う）。"""
    w = _norm(term)
    if not w:
        return None
    if w in _norm(book.title):
        return "title"
    if any(w in _norm(s.label) for s in book.subjects):
        return "subject"
    return None


def _has_subject(book: BookIn, key: str, label: str | None) -> bool:
    """候補がその件名を持つか（典拠 ID か、見出し語の一致）。"""
    lab = _norm(label)
    return any((s.ndl_auth_id and s.ndl_auth_id == key) or fallback_key("label", s.label) == key
               or (lab and _norm(s.label) == lab) for s in book.subjects)


def pub_year(book: BookIn) -> int:
    """出版年（わからなければ 0）。"""
    d = book.pub_date
    if d is None:
        return 0
    if hasattr(d, "year"):
        return d.year
    m = re.search(r"(1[5-9]\d\d|20\d\d)", unicodedata.normalize("NFKC", str(d)))
    return int(m.group(1)) if m else 0


def _author_keys(book: BookIn) -> set[str]:
    return {a.person.ndl_auth_id or fallback_key("name", a.person.name) for a in book.authors}


def _has_node(bib: set[tuple[str, str, str]], label: str, key: str) -> bool:
    if label == "NDC":
        return any(lab == "NDC" and (k == key or k.startswith(key)) for _, lab, k in bib)
    return any(lab == label and k == key for _, lab, k in bib)


def _cos01(a: list[float] | None, b: list[float] | None) -> float:
    """コサイン類似度を 0〜1 にならす（0 未満は 0。内容が合わないものは 0 に寄せる）。"""
    from .embedding import cosine
    return max(0.0, min(1.0, cosine(a, b)))


# ============================================================ データの形
@dataclass
class SeedPath:
    """起点の手持ちの本からノード（書誌ノード・件名・検索語）までの経路（候補の本はまだ付いていない）。"""
    anchor_isbn: str
    anchor_title: str
    nodes: list[str]
    relations: list[str]          # 関係 ID（候補の本への最後の関係は含まない）
    meaning_ids: list[str]
    strength: float
    label: str                    # ノードのラベル（Person / Subject / NDC / Term）
    key: str
    value: str                    # 検索に使う値（名前・件名・分類記号・検索語）
    rel: str                      # ノードへの関係の種類
    seed_bib: set[tuple[str, str, str]] = field(default_factory=set)
    kind: str = "bib"             # "bib"（書誌の経路）/ "meaning"（意味づけの中身からの件名・検索語）
    fit_text: str = ""            # 内容の合い方を測る文（意味づけの理由・テーマのラベル・根拠の発話）
    anchor_cherished: bool = False  # 起点の本が思い入れの本（CHERISHES）か


@dataclass
class CandidatePath:
    nodes: list[str]
    relations: list[str]
    anchor_isbn: str
    anchor_title: str
    meaning_ids: list[str]
    strength: float
    overlap: int
    via: tuple[str, str]          # (ラベル, キー)
    kind: str = "bib"
    fit_text: str = ""
    factor: float = 1.0           # 「いらない」と答えた経路なら rejected_path_penalty
    anchor_cherished: bool = False

    @property
    def length(self) -> int:
        return len(self.relations)

    @property
    def bib_length(self) -> int:
        """書誌部分の長さ（起点の本 → 書誌ノード → 候補。value や Theme の段は数えない）。"""
        try:
            i = self.nodes.index(f"Book:{self.anchor_isbn}")
        except ValueError:
            return self.length
        return len(self.nodes) - 1 - i

    @property
    def key(self) -> str:
        """「いらない」の経路と比べるキー（起点の本と、候補の1つ手前のノード）。"""
        return f"{self.anchor_isbn}|{self.nodes[-2]}"

    def as_dict(self) -> dict:
        return {"nodes": self.nodes, "relations": self.relations, "anchor_isbn": self.anchor_isbn,
                "meaning_ids": self.meaning_ids, "strength": round(self.strength, 4), "overlap": self.overlap,
                "kind": self.kind, "factor": self.factor}


@dataclass
class ScoredCandidate:
    book: BookIn
    paths: list[CandidatePath]
    base: float = 0.0             # w1×強さ + w2×近さ（いちばんよい経路）+ w4×内容の合い方
    strength: float = 0.0
    closeness: float = 0.0
    fit: float = 0.0
    description: str | None = None
    penalty: float = 0.0
    score: float = 0.0

    @property
    def isbn(self) -> str:
        return self.book.isbn

    @property
    def author_keys(self) -> set[str]:
        return _author_keys(self.book)

    @property
    def ndc(self) -> str | None:
        return self.book.ndc.code if self.book.ndc else None

    @property
    def has_bib_path(self) -> bool:
        return any(p.kind == "bib" for p in self.paths)


# ============================================================ 段階C の LLM の出力
class RecOut(BaseModel):
    book_id: str
    anchor_book_id: str
    reason: str
    grounding_relation_ids: list[str]
    quoted_text: str | None = None
    link_type: str = "bibliographic"
    evidence_text: str | None = None


class RecsOut(BaseModel):
    recommendations: list[RecOut]


# Claude の構造化出力の決まり: object にはすべて additionalProperties: false、項目はすべて required
# （tests/kg/test_llm_schemas.py で検査する）。baseline は quoted_text を空文字、bibliographic は evidence_text を空文字にする
RECS_SCHEMA = {
    "type": "object",
    "properties": {"recommendations": {"type": "array", "items": {
        "type": "object",
        "properties": {"book_id": {"type": "string"}, "anchor_book_id": {"type": "string"},
                       "link_type": {"type": "string", "enum": list(LINK_TYPES)},
                       "reason": {"type": "string"}, "grounding_relation_ids": {"type": "array", "items": {"type": "string"}},
                       "quoted_text": {"type": "string"}, "evidence_text": {"type": "string"}},
        "required": ["book_id", "anchor_book_id", "link_type", "reason", "grounding_relation_ids", "quoted_text",
                     "evidence_text"],
        "additionalProperties": False,
    }}},
    "required": ["recommendations"],
    "additionalProperties": False,
}

# 設計書 5.4（proposed）
RERANK_RULES = """あなたは、利用者が納得できる本の推薦を選び、その理由を書く役割です。
推薦の目的は本を売り込むことではなく、利用者がその本を自分に合うか判断できるようにすることです。

# 入力
- 候補：candidates（最大20件。book_id、書名、著者、件名、分類、得点、内容紹介 description（ないときは null））
- 各候補の部分グラフ：subgraphs（経路上の関係。各関係に relation_id、種類、from、to、reason、confirmed、根拠の発話本文）

# ルール
- {pick}冊を選ぶ。3冊の著者はすべて異なるようにする。同じ起点の本は2冊まで。同じテーマばかりにならないようにする。
- 思い入れの本（経路の anchor_cherished が true）を起点にするのは、{pick}冊のうち{max_cherished}冊まで。
- 理由は、部分グラフにある関係と内容紹介だけを根拠にする。入力にない事実や、本の内容についての一般的な知識を理由に使わない。
- 内容紹介に書かれていないことを、本の内容として書かない。
- 理由には、起点になった手持ちの本の書名と、利用者の発話からの短い引用（「」で囲む、{min_quote}字以上）を必ず含める。
  引用は confirmed が true の意味づけの関係の発話本文にある言葉をそのまま使う。
  ALIGNED_WITH・HAS_TERM・MATCHES（confirmed が false）は、システムが推し量ったつながりなので、引用の根拠にしない。
- link_type を選ぶ:
  - "content"：内容紹介の中に、利用者の意味づけに合う部分があるとき。evidence_text に、内容紹介からその部分を
    そのまま（20〜60字）抜き出す。理由では、その部分に触れてよい。
  - "bibliographic"：書誌のつながり（同じ著者・同じ件名・同じ分類）で説明するとき。evidence_text は空文字にし、
    理由で本の内容に触れない。内容紹介が null の本は必ず "bibliographic" にする。
- 理由は{max_chars}字以内。形の例：
  「『A』を「転職を考えていたときの支え」と話していました。この本もキャリアの転機を扱っています。」
- 「きっと気に入ります」のような断定や売り込みの表現を使わない。
- 根拠にできる関係がない候補は選ばない。
- anchor_book_id には、本棚でその隣に置く手持ちの本（経路の起点 anchor_book_id）を入れる。
- grounding_relation_ids には、理由の根拠にした関係の relation_id を入れる。confirmed が true の意味づけの関係を
  必ず1つ以上含める。"bibliographic" のときは、書誌の関係（WRITTEN_BY・HAS_SUBJECT・CLASSIFIED_AS）も含める。
- quoted_text には、理由の「」の中に入れた言葉をそのまま入れる。

# 出力（JSONのみ）
{{"recommendations": [
  {{"book_id": "...", "anchor_book_id": "...", "link_type": "content", "reason": "...",
   "grounding_relation_ids": ["..."], "quoted_text": "引用した言葉", "evidence_text": "内容紹介から抜き出した部分"}}
]}}"""

# baseline: 書誌と内容紹介だけを根拠にする（意味づけ・発話は渡さない）
RERANK_RULES_BASELINE = """あなたは、本の推薦を選び、その理由を書く役割です。
推薦の目的は本を売り込むことではなく、利用者がその本を自分に合うか判断できるようにすることです。

# 入力
- 候補：candidates（最大20件。book_id、書名、著者、件名、分類、得点、内容紹介 description（ないときは null））
- 各候補の部分グラフ：subgraphs（経路上の書誌の関係。各関係に relation_id、種類）

# ルール
- {pick}冊を選ぶ。3冊の著者はすべて異なるようにする。同じ起点の本は2冊まで。同じ分類ばかりにならないようにする。
- 理由は、部分グラフにある書誌の関係（同じ著者・同じ件名・同じ分類）と内容紹介だけを根拠にする。
  入力にない事実や、本の内容についての一般的な知識を理由に使わない。内容紹介に書かれていないことを、本の内容として書かない。
- link_type を選ぶ:
  - "content"：内容紹介の中に、起点の本とのつながりを示す部分があるとき。evidence_text に、内容紹介からその部分を
    そのまま（20〜60字）抜き出す。grounding_relation_ids には DESCRIPTION の関係も入れる。
  - "bibliographic"：書誌のつながりで説明するとき。evidence_text は空文字にし、理由で本の内容に触れない。
    内容紹介が null の本は必ず "bibliographic" にする。
- 理由には、起点になった手持ちの本の書名（『』で囲む）を必ず含める。「」は使わない。
- 理由は{max_chars}字以内。形の例：「『A』と同じ著者の本です。」
- 「きっと気に入ります」のような断定や売り込みの表現を使わない。
- anchor_book_id には、本棚でその隣に置く手持ちの本（経路の起点）を入れる。
- grounding_relation_ids には、理由の根拠にした関係の relation_id を入れる（書誌の関係を必ず1つ以上）。

# 出力（JSONのみ）
{{"recommendations": [
  {{"book_id": "...", "anchor_book_id": "...", "link_type": "bibliographic", "reason": "...",
   "grounding_relation_ids": ["..."], "quoted_text": "", "evidence_text": ""}}
]}}"""


class CandidateCache:
    """段階A の検索結果（ノードごと）を一定時間使い回す。意味づけを確かめた直後に裏で先に探しておき
    （Recommender.prefetch）、推薦のときはまだ探していないノードだけを探す。"""
    def __init__(self):
        self._items: dict[tuple, tuple[float, list[BookIn]]] = {}
        self._lock = threading.Lock()

    def get(self, key: tuple, max_age_seconds: float) -> list[BookIn] | None:
        with self._lock:
            hit = self._items.get(key)
        if hit and time.time() - hit[0] < max_age_seconds:
            return list(hit[1])
        return None

    def put(self, key: tuple, books: list[BookIn]) -> None:
        with self._lock:
            self._items[key] = (time.time(), list(books))

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_shared_cache = CandidateCache()   # 本物の NDL を使うとき（アプリ）に、推薦と先回りの検索で共有する


class RecommendError(RuntimeError):
    """推薦を作れなかった（起点がない・候補がない）。message は画面に出せる文。"""


@dataclass
class Problem:
    """検証で落ちた理由。check は落ちた検証の名前（recommendation_rejections に残す）。"""
    check: str
    message: str

    def __str__(self) -> str:
        return self.message


# ============================================================ 本体
class Recommender:
    def __init__(self, repo, llm, searcher: Callable[..., list[BookIn]] | None = None,
                 settings: RecommendSettings | None = None, now: Callable[[], datetime] | None = None,
                 cache: CandidateCache | None = None, describer=None, embedder=None):
        """searcher を省くと本物の NDL を使い、内容紹介（describer）も本物の API から取る。
        searcher を渡したとき（テスト）は、describer を渡さなければ内容紹介なしとして扱う。"""
        real = searcher is None
        if real:
            from .ndl import search_books
            searcher = search_books
            cache = cache or _shared_cache
        self.cache = cache or CandidateCache()
        self.repo = repo
        self.llm = llm
        self.search = searcher
        self.settings = settings or load_recommend_settings()
        self.now = now or (lambda: datetime.now(timezone.utc))
        if describer is None and real:
            from .description import DescriptionStore
            describer = DescriptionStore(repo, retry_days=self.settings.description_retry_days, now=self.now)
        self.describer = describer
        self._embedder = embedder
        self._real = real

    @property
    def embedder(self):
        if self._embedder is None:
            if self._real:
                from .embedding import get_embedder
                self._embedder = get_embedder()
            else:
                from .embedding import FixedEmbedder
                self._embedder = FixedEmbedder()
        return self._embedder

    @staticmethod
    def _progress(progress, pct: float, nxt: float, label: str, **extra) -> None:
        """画面の「本を探し中」の札へ進み具合を知らせる（progress は (pct, next, label, **extra) を受け取る関数）。"""
        if progress:
            try:
                progress(pct, nxt, label, **extra)
            except Exception as e:  # noqa: BLE001 - 進み具合が出せなくても推薦は続ける
                logger.info("進み具合を知らせられませんでした: %s", e)

    # ---------------------------------------------------------------- 段階A
    def _theme_strength(self, meanings: list[dict], cherished: set[str]) -> tuple[float, dict | None]:
        """同じテーマを表す確認済みの意味づけ（experience）→ (強さ, value の意味づけ)。
        話した量に左右されないよう、本1冊ごとに数える: min(1, テーマを支える本の冊数 / 3)。
        value があれば value_bonus、思い入れの本（CHERISHES）を含めば cherished_bonus を足す（上限1）。
        意味づけの件数・発話の回数・確信度・phase・経過日数は使わない（第4部 4.3）。"""
        if not meanings:
            return 0.0, None
        books = {i for m in meanings for i in (m.get("books") or [])}
        raw = min(1.0, len(books) / 3)
        values = sorted((m for m in meanings if m["kind"] == "value"), key=lambda m: m["id"])
        if values:
            raw += self.settings.value_bonus
        if books & cherished:
            raw += self.settings.cherished_bonus
        return min(1.0, raw), (values[0] if values else None)

    @staticmethod
    def _fit_text(r: dict) -> str:
        """内容の合い方を測る意味づけの文（理由・テーマのラベル・根拠の発話）。"""
        parts = [r.get("reason_text"), r.get("theme_label")] + [t["label"] for t in r.get("themes") or []] \
            + list(r.get("utterances") or [])
        return "\n".join(dict.fromkeys(p for p in parts if p))

    def seed_paths(self, user_id: str, condition: str, labels: dict | None = None,
                   seed_isbns: set[str] | None = None) -> list[SeedPath]:
        """labels を渡せば、経路のノードの表示名（テーマ・本・書誌ノード・検索語）を入れる。
        seed_isbns を渡せば、baseline の起点をその本に限る（問いかけたまとまりの本。proposed と範囲をそろえる）。"""
        labels = {} if labels is None else labels
        if condition == "baseline":
            out = self._baseline_seeds(user_id)
            if seed_isbns is not None:
                out = [sp for sp in out if sp.anchor_isbn in seed_isbns]
            self._fill_labels(out, labels)
            return out
        meaning_paths = condition != "no_meaning_paths"
        rows = self.repo.recommend_meaning_seeds(user_id)
        cherished = set(self.repo.cherished_isbns(user_id))
        # テーマごとの強さ
        by_theme: dict[str, dict[str, dict]] = {}
        theme_label: dict[str, str] = {}
        for r in rows:
            for t in r["themes"]:
                theme_label[t["id"]] = t["label"]
            for m in r["theme_meanings"]:
                by_theme.setdefault(m["theme_id"], {})[m["id"]] = m
        theme_info = {tid: self._theme_strength(list(ms.values()), cherished) for tid, ms in by_theme.items()}
        meaning_books: dict[str, set[str]] = {}
        for r in rows:
            meaning_books.setdefault(r["meaning_id"], set()).add(r["isbn"])

        out: list[SeedPath] = []
        conn: dict[str, list[dict]] = {}
        for r in rows:
            bib = {(b["rel"], b["label"], b["key"]) for b in r["bib"]}
            if r["kind"] == "connection":
                conn.setdefault(r["meaning_id"], []).append(r)
                continue
            # いちばん強いテーマを通る経路（テーマがなければ意味づけそのものの強さ）
            best = max(((theme_info.get(t["id"], (0.0, None)), t) for t in r["themes"]),
                       key=lambda x: x[0][0], default=None)
            if best and best[0][0] > 0:
                (strength, value), theme = best
                prefix_nodes = [f"Theme:{theme['id']}", f"Book:{r['isbn']}"]
                prefix_rels = [r["meaning_id"]]
                meaning_ids = [r["meaning_id"]]
                if value:
                    prefix_nodes = [f"User:{user_id}"] + prefix_nodes
                    prefix_rels = [value["id"]] + prefix_rels
                    meaning_ids = [value["id"]] + meaning_ids
            else:
                # テーマのない意味づけ: その意味づけの本の冊数で数える（同じ決まり）
                books = meaning_books[r["meaning_id"]]
                strength = min(1.0, len(books) / 3 + (self.settings.cherished_bonus if books & cherished else 0.0))
                prefix_nodes, prefix_rels, meaning_ids = [f"Book:{r['isbn']}"], [r["meaning_id"]], [r["meaning_id"]]
            common = dict(anchor_isbn=r["isbn"], anchor_title=r["title"] or "", meaning_ids=meaning_ids,
                          strength=strength, seed_bib=bib, fit_text=self._fit_text(r),
                          anchor_cherished=r["isbn"] in cherished)
            for b in r["bib"]:
                out.append(SeedPath(nodes=prefix_nodes + [f"{b['label']}:{b['key']}"],
                                    relations=prefix_rels + [bib_rel_id(b["rel"], r["isbn"], b["key"])],
                                    label=b["label"], key=b["key"], value=b["value"], rel=b["rel"], **common))
            if meaning_paths:
                out += self._meaning_seeds(r, prefix_nodes, prefix_rels, common, labels)

        # つながり（connection）: どちらか一方の本の書誌ノード、と connection の意味づけの件名・検索語
        for mid, pair in conn.items():
            if len(pair) != 2:
                continue
            a, b = pair
            strength = 1.0   # 確認済みのつながり
            for holder, other in ((b, a), (a, b)):
                bib = {(y["rel"], y["label"], y["key"]) for y in holder["bib"]}
                common = dict(anchor_isbn=holder["isbn"], anchor_title=holder["title"] or "", meaning_ids=[mid],
                              strength=strength, seed_bib=bib, fit_text=self._fit_text(a),
                              anchor_cherished=holder["isbn"] in cherished)
                prefix_nodes = [f"Book:{other['isbn']}", f"Book:{holder['isbn']}"]
                for x in holder["bib"]:
                    out.append(SeedPath(nodes=prefix_nodes + [f"{x['label']}:{x['key']}"],
                                        relations=[mid, bib_rel_id(x["rel"], holder["isbn"], x["key"])],
                                        label=x["label"], key=x["key"], value=x["value"], rel=x["rel"], **common))
                if meaning_paths:
                    out += self._meaning_seeds(a, prefix_nodes, [mid], common, labels)
                labels[f"Book:{other['isbn']}"] = other["title"] or other["isbn"]
        for tid, lab in theme_label.items():
            labels[f"Theme:{tid}"] = lab
        labels[f"User:{user_id}"] = "利用者"
        self._fill_labels(out, labels)
        return out

    @staticmethod
    def _meaning_seeds(r: dict, prefix_nodes: list[str], prefix_rels: list[str], common: dict,
                       labels: dict) -> list[SeedPath]:
        """意味づけの中身から作った件名（ALIGNED_WITH）と検索語（HAS_TERM）を通る経路（意味の経路）。"""
        out = []
        mid = r["meaning_id"]
        for a in r.get("aligned") or []:
            out.append(SeedPath(nodes=prefix_nodes + [f"Subject:{a['key']}"],
                                relations=prefix_rels + [aligned_rel_id(mid, a["key"])],
                                label="Subject", key=a["key"], value=a["label"], rel="HAS_SUBJECT", kind="meaning",
                                **common))
        for t in r.get("terms") or []:
            labels[f"Term:{t}"] = f"「{t}」"
            out.append(SeedPath(nodes=prefix_nodes + [f"Term:{t}"], relations=prefix_rels + [term_rel_id(mid, t)],
                                label="Term", key=t, value=t, rel="MATCHES", kind="meaning", **common))
        return out

    @staticmethod
    def _fill_labels(seeds: list[SeedPath], labels: dict) -> None:
        for sp in seeds:
            labels[f"Book:{sp.anchor_isbn}"] = sp.anchor_title or sp.anchor_isbn
            labels.setdefault(f"{sp.label}:{sp.key}", sp.value)

    def _baseline_seeds(self, user_id: str) -> list[SeedPath]:
        """baseline: 手持ちの read の本の書誌ノード。強さは、そのノードを持つ手持ちの本の数 ÷ 3（最大1）。"""
        rows = self.repo.recommend_bib_seeds(user_id)
        count: dict[tuple[str, str], int] = {}
        for r in rows:
            for b in r["bib"]:
                count[(b["label"], b["key"])] = count.get((b["label"], b["key"]), 0) + 1
        out = []
        for r in rows:
            bib = {(b["rel"], b["label"], b["key"]) for b in r["bib"]}
            for b in r["bib"]:
                out.append(SeedPath(
                    anchor_isbn=r["isbn"], anchor_title=r["title"] or "",
                    nodes=[f"Book:{r['isbn']}", f"{b['label']}:{b['key']}"],
                    relations=[bib_rel_id(b["rel"], r["isbn"], b["key"])], meaning_ids=[],
                    strength=min(1.0, count[(b["label"], b["key"])] / 3), label=b["label"], key=b["key"],
                    value=b["value"], rel=b["rel"], seed_bib=bib))
        return out

    def _ordered_nodes(self, seeds: list[SeedPath]) -> list[tuple[tuple[str, str], list[SeedPath]]]:
        """ノードごとにまとめ、探す順に並べる。書誌の経路（著者・件名）と意味の経路（件名・検索語）を、
        それぞれ強い順のまま交互に取る（どちらか一方で探す数を使い切らないように）。
        分類（NDC）は広く当たり NDL も書名順に返すので、最後に回し、候補が足りないときだけ使う。"""
        nodes: dict[tuple[str, str], list[SeedPath]] = {}
        for sp in seeds:
            nodes.setdefault((sp.label, sp.key), []).append(sp)
        ranked = sorted(nodes.items(), key=lambda kv: (-max(s.strength for s in kv[1]), -len(kv[1]), kv[0]))

        def alternate(items, kinds):
            by: dict[str, list] = {}
            for kv in items:
                by.setdefault(kv[0][0], []).append(kv)
            order = [k for k in kinds if k in by] + [k for k in by if k not in kinds]
            out = []
            while any(by.values()):
                for k in order:
                    if by.get(k):
                        out.append(by[k].pop(0))
            return out

        bib = [kv for kv in ranked if kv[0][0] != "NDC" and any(s.kind == "bib" for s in kv[1])]
        sem = [kv for kv in ranked if kv[0][0] != "NDC" and all(s.kind == "meaning" for s in kv[1])]
        bib, sem = alternate(bib, ("Person", "Subject")), alternate(sem, ("Subject", "Term"))
        mixed = []
        while bib or sem:
            if bib:
                mixed.append(bib.pop(0))
            if sem:
                mixed.append(sem.pop(0))
        return mixed + [kv for kv in ranked if kv[0][0] == "NDC"]

    def _search_node(self, label: str, value: str) -> list[BookIn]:
        """1つのノードで NDL を探す（使い回せる結果があればそれを使う）。検索語は書名と件名の両方で探す。
        出版年の新しい順に並べて返す。"""
        n = self.settings.search_per_node
        key = (label, value, n)
        hit = self.cache.get(key, self.settings.candidate_cache_hours * 3600)
        if hit is not None:
            return hit
        if label == "Term":
            books, seen = [], set()
            for index in ("Title", "Subject"):
                for bk in self.search(index, value, n):
                    if bk.isbn not in seen:
                        seen.add(bk.isbn)
                        books.append(bk)
        else:
            books = list(self.search(label, value, n))
        books.sort(key=lambda b: -pub_year(b))   # 安定な並べ替え（同じ年なら NDL の順）
        self.cache.put(key, books)
        return books

    def prefetch(self, user_id: str) -> int:
        """意味づけを確かめた直後に裏で呼ぶ: 推薦で探すはずのノード（分類を除く）を先に探しておく。探したノードの数を返す。"""
        try:
            ex = self.repo.recommend_exclusions(user_id)
            seeds = self.seed_paths(user_id, ex.get("condition") or "proposed")
        except Exception as e:  # noqa: BLE001
            logger.info("先回りの検索をしませんでした %s: %s", user_id, e)
            return 0
        done = 0
        for (label, _), sps in self._ordered_nodes(seeds):
            if done >= self.settings.max_seed_nodes or label == "NDC":
                break
            try:
                self._search_node(label, sps[0].value)
            except Exception as e:  # noqa: BLE001
                logger.info("先回りの検索で %s %s を探せませんでした: %s", label, sps[0].value, e)
            done += 1
        return done

    def generate_candidates(self, user_id: str, condition: str | None = None,
                            exclusions: dict | None = None, trace: dict | None = None,
                            progress=None, seed_isbns: set[str] | None = None) -> list[ScoredCandidate]:
        """段階A。起点のノード（強い順に max_seed_nodes 個）で NDL を探し、経路つきの候補にする。
        trace を渡せば、起点のノードと除いた本の数を記録する。"""
        s = self.settings
        ex = exclusions or self.repo.recommend_exclusions(user_id)
        condition = condition or ex.get("condition") or "proposed"
        labels = trace.setdefault("labels", {}) if trace is not None else {}
        seeds = self.seed_paths(user_id, condition, labels, seed_isbns)
        if not seeds:
            raise RecommendError("推薦の起点になる、確かめた意味づけがまだありません" if condition != "baseline"
                                 else "推薦の起点になる本がまだありません")
        ranked = self._ordered_nodes(seeds)
        owned, rejected, pending = set(ex["owned"]), set(ex["rejected"]), set(ex["pending"])
        owned_titles = {_title_key(t) for t in ex["owned_titles"] if t}
        rejected_paths = set(ex.get("rejected_paths") or [])
        dropped = {"owned": 0, "rejected": 0, "pending": 0, "same_title_as_owned": 0, "lacks_node": 0,
                   "author_cap": 0, "over_keep_per_node": 0}
        node_log = []
        for (label, key), sps in ranked:
            node_log.append({
                "node": f"{label}:{key}", "label": label, "key": key, "value": sps[0].value,
                "kind": "bib" if any(sp.kind == "bib" for sp in sps) else "meaning",
                "strength": round(max(sp.strength for sp in sps), 4), "paths": len(sps),
                "anchors": sorted({sp.anchor_isbn for sp in sps}),
                "meaning_ids": sorted({m for sp in sps for m in sp.meaning_ids}),
                "searched": False, "skipped": None, "hits": 0, "kept": 0, "error": None})
        anchors = sorted({sp.anchor_isbn for sp in seeds})
        self._progress(progress, 8, 12, "確かめた意味づけの本から、たどる道を集めています", basis_isbns=anchors)
        if trace is not None:
            trace["seed_path_count"] = len(seeds)
            trace["seed_nodes"] = node_log
            trace["dropped"] = dropped

        found: dict[str, ScoredCandidate] = {}
        per_author: dict[str, int] = {}
        searched = 0
        for i, ((label, key), sps) in enumerate(ranked):
            log = node_log[i]
            if searched >= s.max_seed_nodes:
                log["skipped"] = "max_seed_nodes"
                continue
            if label == "NDC" and len(found) >= s.ndc_only_when_fewer_than:
                log["skipped"] = "enough_without_ndc"
                continue
            searched += 1
            log["searched"] = True
            step = 50 / max(1, s.max_seed_nodes)
            what = {"Person": "著者", "Subject": "件名", "NDC": "分類", "Term": "言葉"}.get(label, label)
            self._progress(progress, 12 + step * (searched - 1), 12 + step * searched,
                           f"{what}「{sps[0].value}」で本を探しています",
                           basis_isbns=sorted({sp.anchor_isbn for sp in sps}))
            try:
                books = self._search_node(label, sps[0].value)
            except Exception as e:  # noqa: BLE001 - 1つのノードで失敗しても続ける
                logger.warning("NDL で %s %s を探せませんでした: %s", label, sps[0].value, e)
                log["error"] = str(e)[:200]
                continue
            log["hits"] = len(books)
            for bk in books:
                why = ("owned" if bk.isbn in owned else "rejected" if bk.isbn in rejected
                       else "pending" if bk.isbn in pending
                       else "same_title_as_owned" if _title_key(bk.title) in owned_titles else None)
                if why:
                    dropped[why] += 1
                    continue
                bib = book_bib(bk)
                if label == "Term":
                    place = term_place(bk, key)
                    if not place:
                        dropped["lacks_node"] += 1
                        continue   # 書名・件名に検索語がない（検索に当たっただけ）
                    last_rel = match_rel_id(bk.isbn, key, place)
                elif label == "Subject":
                    if not _has_subject(bk, key, sps[0].value):
                        dropped["lacks_node"] += 1
                        continue
                    last_rel = bib_rel_id("HAS_SUBJECT", bk.isbn, key)
                else:
                    if not _has_node(bib, label, key):
                        dropped["lacks_node"] += 1
                        continue   # 検索には当たったが、その書誌ノードを持っていない（訳者として当たったなど）
                    rel = next(r for r, lab, k in bib
                               if lab == label and (k == key or (label == "NDC" and k.startswith(key))))
                    last_rel = bib_rel_id(rel, bk.isbn, key)
                if log["kept"] >= s.keep_per_node:
                    dropped["over_keep_per_node"] += 1
                    continue
                is_new = bk.isbn not in found
                authors = _author_keys(bk)
                if is_new and any(per_author.get(a, 0) >= s.max_per_author for a in authors):
                    dropped["author_cap"] += 1
                    continue   # 1人の著者から残すのは max_per_author 冊まで
                if is_new:
                    for a in authors:
                        per_author[a] = per_author.get(a, 0) + 1
                log["kept"] += 1
                labels[f"Book:{bk.isbn}"] = bk.title
                cand_keys = {(lab, k) for _, lab, k in bib}
                for sp in sps:
                    overlap = sum(1 for _, lab, k in sp.seed_bib if (lab, k) in cand_keys)
                    path = CandidatePath(
                        nodes=sp.nodes + [f"Book:{bk.isbn}"],
                        relations=sp.relations + [last_rel],
                        anchor_isbn=sp.anchor_isbn, anchor_title=sp.anchor_title, meaning_ids=sp.meaning_ids,
                        strength=sp.strength, overlap=max(1, overlap), via=(label, key), kind=sp.kind,
                        anchor_cherished=sp.anchor_cherished,
                        fit_text=sp.fit_text)
                    if path.key in rejected_paths:
                        path.factor = s.rejected_path_penalty
                    found.setdefault(bk.isbn, ScoredCandidate(book=bk, paths=[])).paths.append(path)
        # 同じ書名（別の版）は1冊にまとめる（経路の多い方を残す）
        by_title: dict[str, ScoredCandidate] = {}
        for c in found.values():
            k = _title_key(c.book.title)
            if k not in by_title or len(c.paths) > len(by_title[k].paths):
                by_title[k] = c
        if trace is not None:
            trace["found"] = len(found)
            trace["merged_same_title"] = len(found) - len(by_title)
            trace["rejected_paths"] = sorted(rejected_paths)
        return list(by_title.values())

    # ---------------------------------------------------------------- 段階B
    def _closeness(self, p: CandidatePath) -> float:
        if p.kind != "bib":
            return 0.0   # 意味の経路は書誌的な近さを持たない
        return 0.5 * min(1.0, 2.0 / max(1, p.bib_length)) + 0.5 * min(1.0, p.overlap / 3.0)

    def _path_value(self, p: CandidatePath) -> float:
        s = self.settings
        return p.factor * (s.w1 * p.strength + s.w2 * self._closeness(p))

    def describe(self, cands: list[ScoredCandidate], condition: str, trace: dict | None = None) -> None:
        """内容紹介を取り、内容の合い方（fit）を入れる。"""
        if self.describer is None:
            return
        isbns = [c.isbn for c in cands]
        if condition == "baseline":
            isbns += sorted({p.anchor_isbn for c in cands for p in c.paths})
        try:
            desc = self.describer.get(isbns)
        except Exception as e:  # noqa: BLE001 - 内容紹介が取れなくても書誌の経路で続ける
            logger.warning("内容紹介を取れませんでした: %s", e)
            desc = {}
        for c in cands:
            c.description = desc.get(c.isbn)
        texts: list[str] = []
        for c in cands:
            if not c.description:
                continue
            texts.append(c.description)
            for p in c.paths:
                t = desc.get(p.anchor_isbn) if condition == "baseline" else p.fit_text
                if t:
                    texts.append(t)
        texts = list(dict.fromkeys(texts))
        vec = dict(zip(texts, self.embedder.embed(texts))) if texts else {}
        for c in cands:
            if not c.description:
                c.fit = 0.0
                continue
            fits = []
            for p in c.paths:
                t = desc.get(p.anchor_isbn) if condition == "baseline" else p.fit_text
                if t:
                    fits.append(_cos01(vec[t], vec[c.description]))
            c.fit = max(fits, default=0.0)
        if trace is not None:
            trace["descriptions"] = {"asked": len(set(isbns)), "found": sum(1 for c in cands if c.description)}

    def score_candidates(self, cands: list[ScoredCandidate], condition: str = "proposed",
                         trace: dict | None = None) -> list[ScoredCandidate]:
        s = self.settings
        self.describe(cands, condition, trace)
        kept = []
        low_fit = []
        for c in cands:
            # 意味の経路（件名・検索語）だけで来た候補は、内容紹介が意味づけに合うときだけ残す
            if condition != "no_content_check" and not c.has_bib_path and (not c.description or c.fit < s.min_fit):
                low_fit.append(c.isbn)
                continue
            kept.append(c)
        if trace is not None:
            trace.setdefault("dropped", {})["low_fit"] = len(low_fit)
            trace["dropped_low_fit"] = low_fit
        for c in kept:
            c.paths.sort(key=lambda p: -self._path_value(p))
            best = c.paths[0]
            c.strength, c.closeness = best.factor * best.strength, best.factor * self._closeness(best)
            c.base = self._path_value(best) + s.w4 * c.fit
        remaining = sorted(kept, key=lambda c: (-c.base, c.isbn))
        selected: list[ScoredCandidate] = []
        while remaining and len(selected) < s.top_n:
            def adjusted(c: ScoredCandidate) -> float:
                # MMR: すでに選んだ本との似かたの最大値（同じ著者 1、同じ分類だけ 0.5）。足し上げると、
                # 小説のようにほぼ全部が同じ分類のときに得点が下がり続けるので、最大値にする
                pen = max([1.0 if x.author_keys & c.author_keys else 0.5 if c.ndc and x.ndc == c.ndc else 0.0
                           for x in selected], default=0.0)
                c.penalty = pen
                return c.base - s.w3 * pen

            pool = remaining
            if len(selected) < 10:
                def too_many(c: ScoredCandidate) -> bool:
                    return any(sum(1 for x in selected if a in x.author_keys) >= s.max_same_author_top10
                               for a in c.author_keys)
                ok = [c for c in remaining if not too_many(c)]
                pool = ok or remaining   # 著者の違う候補が尽きたときだけ、上限を越える
            best = max(pool, key=lambda c: (adjusted(c), -remaining.index(c)))
            best.score = adjusted(best)
            selected.append(best)
            remaining.remove(best)
        return selected

    # ---------------------------------------------------------------- 段階C
    def subgraph(self, cands: list[ScoredCandidate], condition: str) -> tuple[list[dict], dict[str, dict]]:
        """LLM に渡す候補の一覧と、候補ごとの部分グラフ（関係の一覧）。"""
        info = self.meaning_info(sorted({m for c in cands for p in c.paths for m in p.meaning_ids}))
        titles = {p.anchor_isbn: p.anchor_title for c in cands for p in c.paths}
        cand_list, graphs = [], {}
        for c in cands:
            cand_list.append({
                "book_id": c.isbn, "title": c.book.title,
                "authors": [a.person.name for a in c.book.authors],
                "subjects": [x.label for x in c.book.subjects], "ndc": c.ndc, "score": round(c.score, 3),
                "description": c.description})
            rels: dict[str, dict] = {}
            for p in c.paths:
                for rid, (a, b) in zip(p.relations, zip(p.nodes, p.nodes[1:])):
                    if rid in rels:
                        continue
                    if rid in info:
                        m = info[rid]
                        rels[rid] = {
                            "relation_id": rid, "type": m["type"],
                            "from": self._label(a, titles), "to": self._label(b, titles),
                            "reason": m["reason"], "confirmed": m["confirmed"], "basis": m["basis"],
                            "utterances": m["utterances"]}
                    elif rid.split(":", 1)[0] in SEM_RELS:
                        # システムが推し量った関係。経路には使うが、理由の「」の根拠にはできない
                        rels[rid] = {"relation_id": rid, "type": rid.split(":", 1)[0],
                                     "from": self._label(a, titles, c), "to": self._label(b, titles, c),
                                     "confirmed": False}
                    else:
                        rels[rid] = {"relation_id": rid, "type": rid.split(":", 1)[0],
                                     "from": self._label(a, titles, c), "to": self._label(b, titles, c),
                                     "confirmed": None}
            if c.description:
                rid = description_rel_id(c.isbn)
                rels[rid] = {"relation_id": rid, "type": "DESCRIPTION", "from": f"『{c.book.title}』（候補）",
                             "to": "内容紹介", "confirmed": None}
            graphs[c.isbn] = {
                "paths": [{"anchor_book_id": p.anchor_isbn, "anchor_title": p.anchor_title,
                           "kind": p.kind, "anchor_cherished": p.anchor_cherished,
                           "relation_ids": p.relations} for p in c.paths[:5]],
                "relations": list(rels.values()) if condition != "baseline"
                else [r for r in rels.values() if r["confirmed"] is None],
            }
        return cand_list, graphs

    def meaning_info(self, meaning_ids: list[str]) -> dict[str, dict]:
        """意味づけの関係の中身（種類・理由・確認済みか・basis・根拠の発話）。"""
        out = {}
        for mid in meaning_ids:
            m = self.repo.get_meaning(mid)
            out[mid] = {
                "id": mid, "kind": _val(m.kind), "type": MEANING_REL.get(_val(m.kind), "MEANING"),
                "reason": m.reason_text or m.theme_label, "theme_label": m.theme_label,
                "confidence": m.confidence, "status": _val(m.status),
                "basis": getattr(m, "basis", None) or "experience",
                "confirmed": _val(m.status) == "confirmed" and m.invalid_at is None,
                "utterances": [{"id": u["id"], "text": u["text"]} for u in self.repo.meaning_utterances(mid)]}
        return out

    @staticmethod
    def _label(node: str, titles: dict[str, str], cand: ScoredCandidate | None = None) -> str:
        kind, _, key = node.partition(":")
        if kind == "Book":
            if cand and key == cand.isbn:
                return f"『{cand.book.title}』（候補）"
            return f"『{titles.get(key, key)}』"
        if kind == "User":
            return "利用者"
        if kind == "Term":
            return f"検索語「{key}」"
        if kind == "Theme":
            return f"テーマ {key}"
        if cand:
            for a in cand.book.authors:
                if (a.person.ndl_auth_id or fallback_key("name", a.person.name)) == key:
                    return a.person.name
            for s in cand.book.subjects:
                if (s.ndl_auth_id or fallback_key("label", s.label)) == key:
                    return s.label
        return f"{kind} {key}"

    def validate(self, rec: RecOut, cands: dict[str, ScoredCandidate], graphs: dict[str, dict],
                 condition: str, chosen: list[tuple[RecOut, ScoredCandidate]] = (),
                 read: set[str] | None = None) -> Problem | None:
        """推薦1件を検証する（第4部 改訂版 4.4 の表）。通れば None、通らなければ Problem。
        chosen はすでに通った推薦（著者の重なり・同じ起点の数を見る）、read は今 read の手持ちの本。"""
        s = self.settings
        c = cands.get(rec.book_id)
        if c is None:
            return Problem("not_candidate", f"候補にない本です: {rec.book_id}")
        anchors = {p.anchor_isbn: p.anchor_title for p in c.paths}
        if rec.anchor_book_id not in anchors:
            return Problem("anchor_not_origin", f"anchor_book_id が経路の起点ではありません: {rec.anchor_book_id}")
        if read is not None and rec.anchor_book_id not in read:
            return Problem("anchor_unread", f"起点の本が「読んだ」ではありません: {rec.anchor_book_id}")
        rels = {r["relation_id"]: r for r in graphs[rec.book_id]["relations"]}
        if not rec.grounding_relation_ids:
            return Problem("no_grounding", "根拠の関係がありません")
        for rid in rec.grounding_relation_ids:
            if rid not in rels:
                return Problem("relation_not_in_subgraph", f"部分グラフにない関係です: {rid}")
        grounding = [rels[rid] for rid in rec.grounding_relation_ids]
        meanings = [r for r in grounding if r["confirmed"] is True and r.get("basis", "experience") == "experience"]
        if condition != "baseline" and not meanings:
            return Problem("no_confirmed_meaning",
                           "根拠に、確認済みで experience の意味づけの関係がありません")
        if condition == "baseline" and any(r["confirmed"] is not None for r in grounding):
            return Problem("baseline_non_bib_relation", "baseline の根拠に書誌以外の関係があります")
        # 理由の形
        reason = rec.reason.strip()
        if not reason or len(reason) > s.reason_max_chars:
            return Problem("reason_too_long", f"理由が空か、{s.reason_max_chars}字を超えています")
        if any(w in reason for w in PUSHY):
            return Problem("pushy", "売り込みの言葉を使っています")
        core = _title_core(anchors[rec.anchor_book_id])
        if core and core not in _norm(reason):
            return Problem("reason_no_title", "理由に起点の本の書名がありません")
        # 引用
        quotes = re.findall(r"「(.+?)」", reason)
        if condition == "baseline":
            if quotes:
                return Problem("baseline_quote", "baseline の理由に引用があります")
        else:
            if not quotes:
                return Problem("quote_missing", "理由に発話の引用（「」）がありません")
            said = [_norm(u["text"]) for r in meanings for u in r.get("utterances", [])]
            for q in quotes + ([rec.quoted_text] if rec.quoted_text else []):
                if len(_norm(q)) < s.min_quote_chars:
                    return Problem("quote_too_short", f"引用が{s.min_quote_chars}字未満です: 「{q}」")
                if not any(_norm(q) in t for t in said):
                    return Problem("quote_not_in_utterance", f"引用が根拠の発話にありません: 「{q}」")
        # link_type
        if rec.link_type not in LINK_TYPES:
            return Problem("bad_link_type", f"link_type が不正です: {rec.link_type}")
        if rec.link_type == "content":
            if not c.description:
                return Problem("content_without_description", "内容紹介のない本で、内容から説明しています")
            if condition != "no_content_check" and c.fit < s.min_fit:
                return Problem("content_low_fit", f"内容の合い方が {s.min_fit} に届きません: {c.fit:.2f}")
            ev = _norm(rec.evidence_text)
            if condition != "no_content_check" and (not ev or ev not in _norm(c.description)):
                return Problem("evidence_not_in_description", f"evidence_text が内容紹介にありません: {rec.evidence_text}")
        else:
            if not any(r["type"] in BIB_RELS for r in grounding):
                return Problem("bibliographic_without_bib_relation", "書誌のつながりの根拠（書誌の関係）がありません")
        # 3冊の組み合わせ
        for _, x in chosen:
            if x.author_keys & c.author_keys:
                return Problem("author_overlap", "すでに選んだ推薦と著者が重なっています")
        if sum(1 for r, _ in chosen if r.anchor_book_id == rec.anchor_book_id) >= 2:
            return Problem("anchor_over_limit", "同じ起点の本の推薦が3冊目です")
        if self._cherished_anchor(c, rec.anchor_book_id):
            used = sum(1 for r, x in chosen if self._cherished_anchor(x, r.anchor_book_id))
            if used >= s.max_cherished_anchor:
                return Problem("cherished_over_limit",
                               f"思い入れの本を起点にした推薦が {s.max_cherished_anchor} 冊を超えます")
        return None

    @staticmethod
    def _cherished_anchor(c: ScoredCandidate, anchor_isbn: str) -> bool:
        return any(p.anchor_cherished for p in c.paths if p.anchor_isbn == anchor_isbn)

    def choose(self, cands: list[ScoredCandidate], condition: str, trace: dict | None = None,
               read: set[str] | None = None) -> tuple[list[tuple[RecOut, ScoredCandidate]], list[dict]]:
        """段階C。検証を通った推薦（最大 pick 件）と、捨てた推薦（book_id・check・problem）を返す。
        足りなければ残りの候補で選び直させる。trace を渡せば、LLM に渡した候補・LLM の提案・検証の結果を回ごとに記録する。"""
        rounds = trace.setdefault("rounds", []) if trace is not None else []
        s = self.settings
        chosen: list[tuple[RecOut, ScoredCandidate]] = []
        rejections: list[dict] = []
        pool = list(cands)
        rules = (RERANK_RULES_BASELINE if condition == "baseline" else RERANK_RULES).format(
            pick=s.pick, max_chars=s.reason_max_chars, min_quote=s.min_quote_chars,
            max_cherished=s.max_cherished_anchor)
        for _ in range(s.llm_retries + 1):
            need = s.pick - len(chosen)
            if need <= 0 or not pool:
                break
            cand_list, graphs = self.subgraph(pool, condition)
            content = json.dumps({"pick": need, "candidates": cand_list, "subgraphs": graphs},
                                 ensure_ascii=False)
            rnd = {"need": need, "offered": [c.isbn for c in pool], "proposals": [], "error": None}
            rounds.append(rnd)
            try:
                out = self._ask(rules, need, content)
            except LLMOutputError as e:
                rnd["error"] = str(e)[:500]
                raise
            by_isbn = {c.isbn: c for c in pool}
            tried: set[str] = set()
            for rec in out.recommendations:
                if not rec.evidence_text:
                    rec.evidence_text = None
                entry = rec.model_dump()
                rnd["proposals"].append(entry)
                if len(chosen) >= s.pick:
                    entry["result"] = "not_evaluated"
                    continue
                if rec.book_id in tried or any(rec.book_id == c.isbn for _, c in chosen):
                    entry["result"] = "duplicate"
                    continue
                tried.add(rec.book_id)
                problem = self.validate(rec, by_isbn, graphs, condition, chosen, read)
                if problem:
                    logger.info("推薦を捨てました（%s）: %s", rec.book_id, problem)
                    entry["result"] = "discarded"
                    entry["problem"] = problem.message
                    entry["check"] = problem.check
                    rejections.append({"book_id": rec.book_id, "check": problem.check, "problem": problem.message})
                    continue
                if not rec.quoted_text and condition != "baseline":
                    rec.quoted_text = re.findall(r"「(.+?)」", rec.reason)[0]
                entry["result"] = "accepted"
                chosen.append((rec, by_isbn[rec.book_id]))
            # 選んだ本・捨てた本を除いた残りの候補で補う
            pool = [c for c in pool if c.isbn not in tried]
        return chosen, rejections

    def _ask(self, rules: str, need: int, content: str) -> RecsOut:
        s = self.settings
        return call_json(self.llm, [rules.replace(f"{s.pick}冊を選ぶ", f"{need}冊を選ぶ")],
                         [{"role": "user", "content": content}], RecsOut,
                         json_schema=RECS_SCHEMA, max_tokens=2000, retries=1)

    # ---------------------------------------------------------------- まとめ
    def _cand_trace(self, c: ScoredCandidate, rank: int) -> dict:
        s = self.settings
        return {
            "rank": rank, "isbn": c.isbn, "title": c.book.title, "authors": [a.person.name for a in c.book.authors],
            "author_keys": sorted(c.author_keys), "ndc": c.ndc, "subjects": [x.label for x in c.book.subjects],
            "strength": round(c.strength, 4), "closeness": round(c.closeness, 4), "fit": round(c.fit, 4),
            "has_description": bool(c.description), "penalty": c.penalty,
            "base": round(c.base, 4), "score": round(c.score, 4),
            "terms": {"w1_strength": round(s.w1 * c.strength, 4), "w2_closeness": round(s.w2 * c.closeness, 4),
                      "w4_fit": round(s.w4 * c.fit, 4), "w3_penalty": round(s.w3 * c.penalty, 4)},
            "paths": [{**p.as_dict(), "length": p.length, "bib_length": p.bib_length,
                       "closeness": round(self._closeness(p), 4), "via": f"{p.via[0]}:{p.via[1]}"} for p in c.paths],
        }

    def recommend(self, user_id: str, progress=None, *, condition: str | None = None, shown: bool = True,
                  batch_id: str | None = None, session_id: str | None = None,
                  seed_isbns: set[str] | None = None) -> list[dict]:
        """段階A〜C を通し、検証を通った推薦を知識グラフに記録して返す（配置は呼び出し側）。
        condition を省くと利用者の条件。shown=False は推薦手法の評価のために裏で作るだけの推薦（4.7）。
        うまくいかなかったときも含め、1回ごとの記録（RecommendationRun）を残す。"""
        run_id = str(uuid.uuid4())
        trace: dict = {"settings": asdict(self.settings), "labels": {}}
        status, error, saved = "ok", None, []
        rejections: list[dict] = []
        try:
            ex = self.repo.recommend_exclusions(user_id, ignore_batch=batch_id)
            condition = condition or ex.get("condition") or "proposed"
            trace["condition"], trace["shown"] = condition, shown
            trace["exclusions"] = {"owned": len(ex["owned"]), "rejected": len(ex["rejected"]),
                                   "pending": len(ex["pending"]), "rejected_paths": len(ex.get("rejected_paths") or [])}
            found = self.generate_candidates(user_id, condition, ex, trace=trace, progress=progress,
                                             seed_isbns=seed_isbns)
            self._progress(progress, 62, 66, f"見つかった{len(found)}冊の内容紹介を読み、点数を付けています")
            cands = self.score_candidates(found, condition, trace=trace)
            trace["ranked"] = [self._cand_trace(c, i) for i, c in enumerate(cands, start=1)]
            for c in cands:
                for a in c.book.authors:
                    trace["labels"].setdefault(f"Person:{a.person.ndl_auth_id or fallback_key('name', a.person.name)}",
                                               a.person.name)
            if not cands:
                raise RecommendError("起点の本とつながる、まだ持っていない本が見つかりませんでした")
            trace["meanings"] = self.meaning_info(sorted({m for c in cands for p in c.paths for m in p.meaning_ids}))
            self._progress(progress, 66, 90, "上位の本から選び、あなたの言葉で理由を書いています")
            read = set(ex["read"]) if ex.get("read") is not None else None
            picked, rejections = self.choose(cands, condition, trace=trace, read=read)
            self._progress(progress, 90, 96, "本棚に置いています")
            saved = self._save(user_id, condition, picked, shown=shown, batch_id=batch_id)
            trace["chosen"] = [{k: v for k, v in r.items() if k != "book"} for r in saved]
            if not saved:
                status = "none_valid"
            return saved
        except RecommendError as e:
            status, error = ("no_seeds" if not trace.get("seed_nodes") else "no_candidates"), str(e)
            raise
        except LLMOutputError as e:
            status, error = "llm_error", str(e)[:500]
            raise
        except Exception as e:
            status, error = "error", str(e)[:500]
            raise
        finally:
            try:
                self.repo.save_recommendation_run(
                    user_id, run_id, condition=condition, status=status, error=error,
                    trace_json=json.dumps(trace, ensure_ascii=False, default=str),
                    recommendation_ids=[r["id"] for r in saved], at=self.now(), shown=shown, batch_id=batch_id,
                    session_id=session_id)
            except Exception as e:  # noqa: BLE001 - 記録が残せなくても推薦は返す
                logger.warning("推薦の記録を残せませんでした: %s", e)
            try:
                self.repo.record_rejections(user_id, run_id, condition, rejections, at=self.now())
            except Exception as e:  # noqa: BLE001
                logger.warning("捨てた推薦の記録を残せませんでした: %s", e)

    def _save(self, user_id: str, condition: str, picked: list[tuple[RecOut, ScoredCandidate]], *,
              shown: bool = True, batch_id: str | None = None) -> list[dict]:
        saved = []
        for rank, (rec, c) in enumerate(picked, start=1):
            self.repo.upsert_book(c.book)
            if c.description:
                self.repo.copy_description_to_book(c.isbn, c.description)
            via = [ViaNode(label=p.via[0], key=p.via[1]) for p in c.paths
                   if p.anchor_isbn == rec.anchor_book_id and p.via[0] in ("Subject", "Person", "NDC", "Series", "Term")]
            via = list({(v.label, v.key): v for v in via}.values())[:3]
            meaning_ids = [r for r in rec.grounding_relation_ids if ":" not in r]
            content = rec.link_type == "content"
            out = self.repo.save_recommendation(RecommendationIn(
                user_id=user_id, isbn=c.isbn, rank=rank, score=round(c.score, 4), reason_text=rec.reason.strip(),
                quoted_text=rec.quoted_text if condition != "baseline" else None, anchor_isbn=rec.anchor_book_id,
                meaning_ids=meaning_ids, grounding_relation_ids=rec.grounding_relation_ids, via=via,
                paths_json=json.dumps([p.as_dict() for p in c.paths], ensure_ascii=False),
                link_type=rec.link_type, evidence_text=rec.evidence_text if content else None,
                condition=condition, shown=shown, batch_id=batch_id))
            # ツタを伸ばす元: 根拠にした経路の上の手持ちの本（起点の本・つながりのもう1冊）
            path = next((p for p in c.paths if p.anchor_isbn == rec.anchor_book_id
                         and set(rec.grounding_relation_ids) & set(p.relations)), None) \
                or next((p for p in c.paths if p.anchor_isbn == rec.anchor_book_id), None)
            basis = [n.split(":", 1)[1] for n in (path.nodes[:-1] if path else []) if n.startswith("Book:")]
            saved.append({"id": out.id, "isbn": c.isbn, "title": c.book.title, "reason_text": out.reason_text,
                          "quoted_text": out.quoted_text, "anchor_isbn": rec.anchor_book_id, "rank": rank,
                          "score": out.score, "grounding": rec.grounding_relation_ids, "book": c.book,
                          "link_type": rec.link_type, "evidence_text": rec.evidence_text if content else None,
                          "description": c.description,
                          "basis_isbns": list(dict.fromkeys([rec.anchor_book_id] + basis))})
        return saved
