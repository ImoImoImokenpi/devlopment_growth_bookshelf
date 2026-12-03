"""知識グラフ（書誌層・配置層・意味づけ層・推薦）の入出力の型。

ノードと関係は docs/knowledge_graph_schema.md の「確定スキーマ」と1対1に対応する。
日時はすべて UTC の aware な datetime にそろえる（タイムゾーンのないものは受けない）。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, field_validator


def _to_utc(v: datetime) -> datetime:
    return v.astimezone(timezone.utc)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=False, use_enum_values=True)


# ============================================================ 列挙
class Condition(str, Enum):
    BASELINE = "baseline"
    PROPOSED = "proposed"
    # 推薦手法の評価のために裏で作る条件（第4部 4.7。利用者の条件にはしない）
    NO_FACETS = "no_facets"
    NO_CONTENT_CHECK = "no_content_check"
    NO_MEANING_PATHS = "no_meaning_paths"   # 前の版（2026-11-17）の記録を読むためだけに残す


class Speaker(str, Enum):
    USER = "user"
    SYSTEM = "system"


class MeaningKind(str, Enum):
    CONNECTION = "connection"   # 本2冊・テーマ0
    EVOCATION = "evocation"     # 本1冊・テーマ1
    GROUP = "group"             # 本2冊以上・テーマ1
    VALUE = "value"             # 本0冊・テーマ1
    NO_MEANING = "no_meaning"   # 本2冊以上・テーマ0（「特に理由はない」の記録。推薦の根拠には使わない）
    ARRANGEMENT = "arrangement" # 本2冊以上・テーマ0（本人が述べた並べ方そのもの。推薦の起点・根拠には使わない）


class BookStatus(str, Enum):
    """ABOUT_BOOK の本ごとの確認状態。"""
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class UtteranceType(str, Enum):
    SPEECH = "speech"           # 話した内容
    SELECTION = "selection"     # 選択肢を選んだ操作（選んだ文を text に入れる）
    EDIT = "edit"               # 自由記述での修正


class MeaningStatus(str, Enum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class ThemeKind(str, Enum):
    PERIOD = "period"
    EVENT = "event"
    EMOTION = "emotion"
    VALUE = "value"
    TASTE = "taste"
    CATEGORY = "category"   # ジャンル・作家など、分類の名前そのもの（2026-12-02。分析で分けて見るため）


class RecommendationResponse(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    MOVED = "moved"


class ContributorRole(str, Enum):
    TRANSLATOR = "translator"
    EDITOR = "editor"
    ILLUSTRATOR = "illustrator"
    SUPERVISOR = "supervisor"
    OTHER = "other"


# kind ごとの本の数（最小, 最大。None は上限なし）とテーマの数（ルール3）。
# テーマは EXPRESSES（Theme）・ALIGNED_WITH（Subject）・まだ統合していないテーマのラベル（theme_label）のどれか1つ
MEANING_SHAPE: dict[str, tuple[int, int | None, int]] = {
    MeaningKind.CONNECTION.value: (2, 2, 0),
    MeaningKind.EVOCATION.value: (1, 1, 1),
    MeaningKind.GROUP.value: (2, None, 1),
    MeaningKind.VALUE.value: (0, 0, 1),
    MeaningKind.NO_MEANING.value: (2, None, 0),
    MeaningKind.ARRANGEMENT.value: (2, None, 0),
}

# arrangement の並べ方の種類（本人の言葉から取り出す）
REASON_TYPES = ("author", "genre", "design", "preference", "other")

# VIA で経由できる書誌ノードと、その一意キー
VIA_KEYS: dict[str, str] = {"Subject": "ndl_auth_id", "Person": "ndl_auth_id", "NDC": "code", "Series": "id",
                             "Term": "text", "Facet": "id"}


def fallback_key(prefix: str, text: str) -> str:
    """典拠 ID がないときの仮の一意キー（例: "name:村上春樹"）。表記ゆれをそろえてから付ける。"""
    from graph.main_kg.book_features import normalize_creator_name
    return f"{prefix}:{normalize_creator_name(unicodedata.normalize('NFKC', text))}"


# ============================================================ 書誌層
class PersonIn(_Model):
    name: str = Field(min_length=1)
    ndl_auth_id: str | None = None      # NDL 典拠 ID。なければ "name:名前" を使う
    yomi: str | None = None
    wikidata_id: str | None = None

    @property
    def key(self) -> str:
        return self.ndl_auth_id or fallback_key("name", self.name)


class AuthorIn(_Model):
    person: PersonIn
    order: int = Field(ge=0)            # 書誌に載っている順（0から）


class ContributorIn(_Model):
    person: PersonIn
    role: ContributorRole
    order: int = Field(ge=0)


class SubjectIn(_Model):
    label: str = Field(min_length=1)
    ndl_auth_id: str | None = None      # NDLSH の典拠 ID。なければ "label:件名"

    @property
    def key(self) -> str:
        return self.ndl_auth_id or fallback_key("label", self.label)


class PublisherIn(_Model):
    name: str = Field(min_length=1)
    ndl_auth_id: str | None = None

    @property
    def key(self) -> str:
        return self.ndl_auth_id or fallback_key("name", self.name)


class SeriesIn(_Model):
    title: str = Field(min_length=1)
    id: str | None = None               # なければ "title:シリーズ名"
    ordinal: int | None = Field(default=None, ge=0)

    @property
    def key(self) -> str:
        return self.id or fallback_key("title", self.title)


class NdcIn(_Model):
    code: str = Field(min_length=1)     # NDC9 の分類記号（例 "913.6"）
    label: str | None = None


class BookIn(_Model):
    """upsert_book に渡す書誌データ一式。"""
    isbn: str = Field(pattern=r"^\d{13}$")
    title: str = Field(min_length=1)
    ndl_bib_id: str | None = None
    pub_date: date | str | None = None  # 日付に直せれば date、直せなければ NDL の文字列のまま
    edition: str | None = None
    pages: int | None = Field(default=None, ge=1)
    authors: list[AuthorIn] = []
    contributors: list[ContributorIn] = []
    subjects: list[SubjectIn] = []
    ndc: NdcIn | None = None
    publisher: PublisherIn | None = None
    series: SeriesIn | None = None

    @field_validator("pub_date", mode="before")
    @classmethod
    def _parse_pub_date(cls, v):
        return parse_pub_date(v)


def parse_pub_date(v):
    """NDL の発行日（"2013.12" / "2013-12-01" / "2013"）を date に。直せなければ文字列のまま。"""
    if v is None or isinstance(v, date):
        return v
    s = unicodedata.normalize("NFKC", str(v)).strip()
    m = re.fullmatch(r"(\d{4})(?:[.\-/](\d{1,2}))?(?:[.\-/](\d{1,2}))?", s)
    if not m:
        return s or None
    y, mo, d = int(m.group(1)), int(m.group(2) or 1), int(m.group(3) or 1)
    try:
        return date(y, mo, d)
    except ValueError:
        return s


def ndc_chain(code: str) -> list[dict]:
    """NDC の分類記号を上位から並べる（"913.6" → 9(1), 91(2), 913(3), 913.6(4)）。BROADER は下から上へ張る。"""
    code = code.strip()
    chain = []
    digits = code.split(".")[0]
    for n in (1, 2, 3):
        if len(digits) >= n and digits[:n].isdigit():
            chain.append({"code": digits[:n], "level": n})
    if code not in [c["code"] for c in chain]:
        chain.append({"code": code, "level": len(chain) + 1})
    return chain


# ============================================================ 配置層
class GroupIn(_Model):
    id: str = Field(min_length=1)
    label: str | None = None
    isbns: list[str] = Field(min_length=1)


class ShelfStateIn(_Model):
    """update_shelf_state の入力。tiers は段ごとの並び（左から、空きマスは None）。"""
    user_id: str
    shelf_id: str
    tiers: list[list[str | None]]
    groups: list[GroupIn] = []
    at: UtcDatetime | None = None


class ShelfStateResult(_Model):
    placed_closed: int
    placed_created: int
    adjacent_closed: int
    adjacent_created: int
    group_closed: int
    group_created: int


# ============================================================ 意味づけ層
class ThemeIn(_Model):
    label: str = Field(min_length=1)
    kind: ThemeKind | None = None       # テーマの種類は保留中（docs/meaning_method.md の6）なので空でもよい
    id: str | None = None               # 既存のテーマを使うときは id を渡す
    embedding: list[float] | None = None


def theme_id(user_id: str, label: str) -> str:
    """テーマの ID。テーマの扱いが決まるまでは「同じ利用者で名前が同じなら同じテーマ」とする。"""
    return f"theme:{user_id}:{fallback_key('label', label).split(':', 1)[1]}"


class MeaningIn(_Model):
    """create_meaning / revise_meaning の入力。"""
    kind: MeaningKind
    utterance_ids: list[str]            # DERIVED_FROM（1つ以上。空ならルール2の例外）
    book_isbns: list[str] = []          # ABOUT_BOOK
    themes: list[ThemeIn] = []          # EXPRESSES
    reason_text: str | None = None
    polarity: Literal[1, -1] = 1
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    status: MeaningStatus = MeaningStatus.PROPOSED
    valid_from: UtcDatetime | None = None
    quote_text: str | None = None       # 根拠の発話からの抜き出し（推薦理由の引用に使う）
    # テーマを Theme にする前のラベルと種類（確認されたあとにテーマの統合判定をして、Theme か Subject につなぐ）
    theme_label: str | None = None
    theme_kind: ThemeKind | None = None
    phase: Literal["even", "deep"] | None = None   # 第5部: even（第1段階）/ deep（第2段階）
    # arrangement の並べ方の種類。preference は好きな順（順位は確かめるときに ABOUT_BOOK.rank に残す。3.1）
    reason_type: Literal["author", "genre", "design", "preference", "other"] | None = None


class MeaningOut(_Model):
    id: str
    user_id: str
    kind: MeaningKind
    basis: str = "experience"           # experience（読んだ本）/ expectation（読んでない本についての期待）
    phase: str | None = None            # even / deep（第5部）
    reason_type: str | None = None      # arrangement の並べ方の種類（author / genre / design / preference / other）
    direction: str | None = None        # preference の向き: left（左の本ほど好き）/ right（右の本ほど好き）
    patterns: list[str] = []            # 当たる並び方の型（解釈用。推薦のたびに付け直す。4.4.1 の型による探し方）
    reason_text: str | None = None
    polarity: int
    confidence: float
    status: MeaningStatus
    valid_from: UtcDatetime
    invalid_at: UtcDatetime | None = None
    ended_by: str | None = None         # invalid_at を付けた理由（experiment_start: 実験の開始で練習の意味づけを終えた）
    created_at: UtcDatetime
    decided_at: UtcDatetime | None = None
    quote_text: str | None = None
    theme_label: str | None = None
    theme_kind: ThemeKind | None = None
    book_isbns: list[str] = []          # 確認で外された（rejected）本は含めない
    book_status: dict[str, str] = {}    # 本ごとの確認状態（ABOUT_BOOK.status）
    theme_ids: list[str] = []
    aligned_subjects: list[str] = []    # ALIGNED_WITH の Subject（ndl_auth_id）
    utterance_ids: list[str] = []
    supersedes: str | None = None


class SessionOut(_Model):
    id: str
    user_id: str
    started_at: UtcDatetime
    ended_at: UtcDatetime | None = None
    condition: Condition
    phase: int | None = None                       # 第5部: 1・2（終わったら null）
    phase1_ended_at: UtcDatetime | None = None
    phase2_started_at: UtcDatetime | None = None
    end_reason: str | None = None                  # all_answered / time_limit


# 問いのきっかけは cluster（空きで区切ったまとまり）だけ。deep は第2段階、read_completed は読み終えた本。
# 7つの並び方の型（PATTERN_TYPES）は問いに使わず、解釈（推薦の探し方）に使う【変更：2026-12-02 まとまりで聞く】
PATTERN_TYPES = ("outlier", "transition", "interest", "density", "design", "genre", "author")
CUE_TYPES = ("cluster",) + PATTERN_TYPES
CUE_PRIORITY = {"cluster": 1, **{t: n for n, t in enumerate(PATTERN_TYPES, start=1)}}


class CueOut(_Model):
    """問いのきっかけ（第5部 5.2。以前の TargetCluster を広げたもの）。"""
    id: str
    session_id: str
    cue_type: str                                  # outlier・transition・interest・density・design・genre・author・deep・read_completed
    isbns: list[str]                               # 問いに出す本（本棚の読み順）
    focal_isbns: list[str] = []                    # 焦点の本（「答えあり」を見る本）
    priority: int | None = None                    # 型の優先（1〜7。read_completed は 0、deep は null）
    reading_order: int | None = None               # 本棚の読み順（上の段から、左から右へ）での位置
    order: int | None = None                       # 聞く順
    status: str = "pending"                        # pending / asked / closed / answered / skipped
    turns: int = 0                                 # 使った往復数


TargetClusterOut = CueOut   # 前の名前（読み出しの互換）

class UtteranceOut(_Model):
    id: str
    session_id: str
    speaker: Speaker
    text: str
    turn: int
    created_at: UtcDatetime
    type: UtteranceType = UtteranceType.SPEECH


class AskedAboutIn(_Model):
    isbn: str
    explainability: float


# ============================================================ 問い・候補・推薦
class QuestionTarget(_Model):
    isbn_a: str
    isbn_b: str
    shelf_id: str
    explainability: float
    shared_authors: int
    shared_subjects: int
    shared_series: int


class ViaNode(_Model):
    label: Literal["Subject", "Person", "NDC", "Series", "Term", "Facet"]
    key: str


class Candidate(_Model):
    isbn: str
    title: str | None = None
    source_isbn: str                    # 起点の手持ちの本
    meaning_id: str                     # 使った Meaning（confirmed・有効）
    via_rel: Literal["HAS_SUBJECT", "WRITTEN_BY", "PART_OF_SERIES"]
    via: ViaNode


class RecommendationIn(_Model):
    user_id: str
    isbn: str
    rank: int = Field(ge=1)
    score: float
    reason_text: str
    quoted_text: str | None = None
    anchor_isbn: str | None = None      # 本棚で仮置きする隣の本
    meaning_ids: list[str] = []         # GROUNDED_IN（confirmed・有効なものだけ）。空にできるのは baseline だけ
    grounding_relation_ids: list[str] = []   # 理由の根拠にした関係 ID（Meaning の id、書誌は「種類:本:キー」）
    paths_json: str | None = None       # 候補に至った経路（JSON。評価のために残す）
    via: list[ViaNode] = []
    link_type: Literal["bibliographic", "content"] | None = None   # 理由を書誌のつながりで書いたか、内容で書いたか
    evidence_text: str | None = None    # link_type = content のとき、内容紹介から抜き出した部分
    shown: bool = True                  # 参加者に見せる推薦か（裏で作った比較用の条件は false。4.7）
    batch_id: str | None = None         # 同じ時点で作った4条件の推薦を束ねる id
    relevance: float | None = None      # 関連度（正規化した項の平均。4.4.1）
    term_values: str | None = None      # 各項の生の値と正規化した値（JSON）
    mmr_score: float | None = None      # 選んだときの MMR の値（4.4.2）
    quote_id: str | None = None         # 引用した本人の言葉の文の ID（4.4.3）
    evidence_id: str | None = None      # 内容紹介の単位の ID（link_type = content のとき）
    reason_source: Literal["llm", "template"] | None = None   # 理由のつなぎを LLM が書いたか、テンプレートか（4.4.5）
    reason_frame: str | None = None     # 位置の印つきの理由（LLM のつなぎ、またはテンプレート）
    theme_key: str | None = None        # テーマの網羅（4.4.2）で数えたテーマ
    favorite_note: str | None = None    # 起点の本が好きな順の本なら、理由のそばに出す一文（サーバーが作る。4.4.3）
    favorite_rank: int | None = None    # その順位
    favorite_of: int | None = None      # その好きな順の冊数
    # 理由とは別の欄（4.4.6）。どちらもサーバーが記録と書誌から作る
    search_note: str | None = None      # 探し方の説明（意味づけと、探した件名・検索語・書誌ノード）
    role_type: Literal["intro", "step_up", "sequel"] | None = None   # 本の位置づけの型
    role_note: str | None = None        # 本の位置づけの文
    role_evidence_id: str | None = None # 位置づけの根拠にした内容紹介の文の ID（書名・シリーズのときは空）
    condition: Condition | None = None  # なければ利用者の condition を写す
    created_at: UtcDatetime | None = None


class ResponseIn(_Model):
    response: RecommendationResponse | None
    rating_interest: int | None = Field(default=None, ge=1, le=5)
    rating_convincing: int | None = Field(default=None, ge=1, le=5)
    at: UtcDatetime | None = None


class RecommendationOut(_Model):
    id: str
    user_id: str
    isbn: str
    rank: int
    score: float
    reason_text: str
    quoted_text: str | None = None
    condition: Condition
    created_at: UtcDatetime
    response: RecommendationResponse | None = None
    rating_interest: int | None = None
    rating_convincing: int | None = None
    responded_at: UtcDatetime | None = None
    link_type: str | None = None
    evidence_text: str | None = None
    shown: bool | None = None
    batch_id: str | None = None
    display_order: int | None = None
    presented_at: UtcDatetime | None = None
    reason_shown_at: UtcDatetime | None = None   # 理由を見せた時刻（4.5。本 → 理由の順に見せる）


# ============================================================ 本の詳細（書誌）
class CreatorOut(_Model):
    name: str
    role: str                           # author / translator / editor / illustrator / supervisor / other
    order: int | None = None
    ndl_auth_id: str                    # 典拠 ID。なければ "name:名前"
    yomi: str | None = None

    @property
    def has_authority(self) -> bool:
        return not self.ndl_auth_id.startswith("name:")


class SubjectOut(_Model):
    label: str
    ndl_auth_id: str


class BookDetailOut(_Model):
    isbn: str
    title: str
    ndl_bib_id: str | None = None
    pub_date: date | str | None = None
    edition: str | None = None
    pages: int | None = None
    creators: list[CreatorOut] = []
    publisher: str | None = None
    ndc: str | None = None
    subjects: list[SubjectOut] = []
    series_title: str | None = None
    series_ordinal: int | None = None


# ============================================================ 時点指定
class PlacementOut(_Model):
    isbn: str
    shelf_id: str
    tier: int
    position: int


class AdjacencyOut(_Model):
    isbn_a: str
    isbn_b: str
    shelf_id: str


class GroupMemberOut(_Model):
    isbn: str
    group_id: str
    label: str | None = None


class GraphSnapshot(_Model):
    user_id: str
    as_of: UtcDatetime
    owned_isbns: list[str]
    placements: list[PlacementOut]
    adjacencies: list[AdjacencyOut]
    groups: list[GroupMemberOut]
    meanings: list[MeaningOut]
