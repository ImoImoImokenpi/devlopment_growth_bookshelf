"""推薦（確定スキーマの知識グラフ）。docs/育つ本棚_実装定義.md 第4部（2026-11-19 改訂）。

推薦の決まり:
  1. LLM には本を選ばせない（同じ入力からは必ず同じ3冊）
  2. 本人が確認していないもの（観点・件名・検索語）は候補探しにだけ使い、理由の根拠と得点には使わない
  3. 根拠のない理由は、表示も保存もしない

段階A 候補生成（generate_candidates。4.1・4.2）
  起点は確認済み・有効・肯定・basis=experience の意味づけと、確認済みで read の本（baseline は read の本の書誌ノード）。
    書誌の道: 起点の本の著者・件名・シリーズ（・分類）→ その書誌ノードを持つ候補。ノードごとに keep_per_node 冊
    意味の道: 意味づけ → 観点（Facet）→ 件名（subject=）・検索語（title= と subject=）→ 候補。観点ごとに per_facet_k 冊
  分類（NDC）は候補が ndc_only_when_fewer_than 冊に満たないときだけ探す。1人の著者から max_per_author 冊まで。
  NDL の総件数（numberOfRecords）をノードごとに残す（idf）。結果は candidate_cache_hours 使い回す。

段階B 内容紹介と照合（describe・stage1・match。4.3）
  照合の相手は常に本人の言葉（理由の文 R:意味づけ と、発話を句点で区切った文 発話ID#n）。観点とは照合しない。
    第1段: 本人の言葉の文と内容紹介の文の組ごとの max(0, cos) の最大値（埋め込み）
    第2段: LLM が候補1冊ずつ「あり／なし」を本人の言葉の文 ID と内容紹介の文 ID つきで判定（FitJudgment に残して使い回す）
  意味の道だけで来た候補は、内容紹介があり、第1段が stage1_floor 以上、意味づけごとの上位 stage1_keep 冊に入り、
  第2段で「あり」のときだけ残す。書誌の道を持つ候補は落とさない（第2段は選ばれたときにだけ行う）。判定は得点に入れない。

段階C 得点・選択・理由（score・select・write_reason。4.4）
  関連度 = 正規化した項（意味づけの強さ・書誌的な近さ（共有する書誌ノードの idf の合計）・内容の合い方（第1段））の
  等しい重みの平均（欠損の項は入れない。差が flat_range 未満の項は全候補 0.5）。baseline は意味づけの強さがない。
  3冊は MMR（λ = mmr_lambda）と制約（著者の重なり・同じ起点 max_same_anchor・思い入れの起点 max_cherished_anchor）で選ぶ。
  理由は2部構成（4.4.3）: ①あなたの言葉（起点の本と本人の発話の引用）②この本の根拠（内容紹介の単位か、共有する書誌）。
  引用・内容紹介の単位・書誌の値はサーバーが ID で決め（引用は第2段の判定の utterance_id。書誌なら起点の意味づけの最初の単位）、
  LLM は①と②をつなぐ言葉だけを {anchor}・{quote}・{evidence}／{bib}・{book} の位置の印つきで書く（文は②で終える）。
  検証に落ちたら書き直させ（llm_retries）、それでもだめならテンプレートの理由で出す（reason_source = template）。
  ①か②が作れない本だけ、MMR の順で次の本に入れ替える（max_replacements）。

関係 ID: 意味づけは Meaning の id。書誌は「種類:ISBN:キー」。観点は HAS_FACET:意味づけ:観点、件名は ALIGNED_WITH:観点:件名、
  検索語は HAS_TERM:観点:語 と候補側の MATCHES:ISBN:語:場所。本人の言葉の文は R:意味づけ・発話ID#n、内容紹介の単位は DESCRIPTION:ISBN#文の番号-単位の番号。

推薦の記録（RecommendationRun）の trace: settings・seeds・facets・candidates・judgments・match・ranked・mmr_order・
sensitivity（重みの感度分析）・meanings・rounds・labels・chosen。研究者用の画面（/research/recommendations）がこれを読む。
"""
from __future__ import annotations

import json
import logging
import math
import re
import statistics
import threading
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from pydantic import BaseModel

from .config import RecommendSettings, load_recommend_settings
from .llm_json import LLMOutputError, call_json, usable_temperature
from .models import BookIn, RecommendationIn, ViaNode, fallback_key

logger = logging.getLogger(__name__)

BIB_RELS = ("WRITTEN_BY", "HAS_SUBJECT", "CLASSIFIED_AS", "PART_OF_SERIES")
SEM_RELS = ("HAS_FACET", "ALIGNED_WITH", "HAS_TERM", "MATCHES")   # システムが推し量った関係（confirmed = false）
# テーマの統合で件名につないだ関係の source のうち、テーマ（subject:件名）として数えるもの（llm は使わない。4.4.2）
THEME_SUBJECT_SOURCES = ("exact", "embedding")
MEANING_REL = {"value": "VALUES", "evocation": "EVOKES", "group": "GROUPED_AS", "connection": "CONNECTED_BECAUSE"}
# LLM が書いたつなぎの言葉に入れてはいけない、売り込み・評価・感想の言葉（4.4.4）
PUSHY = ("きっと", "気に入", "間違いな", "必ず", "ぜひ", "絶対", "ぴったり", "おすすめ", "オススメ", "お勧め", "最適",
         "楽しめ", "満足", "魅力", "素晴らし", "すばらし", "最高")
LINK_TYPES = ("bibliographic", "content")


def _val(x) -> str:
    return x.value if hasattr(x, "value") else str(x)


def favorite_note(fav: dict, anchor_title: str | None) -> str:
    """理由のそばに出す一文（4.4.3）: 本人が確かめた好きな順の順位から、サーバーが決まった形で作る（LLM には書かせない）。"""
    title = re.split(r"\s[:：]\s|[:：]", anchor_title or "")[0][:30] or "この本"
    if fav["rank"] == 1:
        return f"あなたがいちばん好きな本として並べている『{title}』をもとに選びました。"
    return f"あなたが好きな順に並べている本の{fav['rank']}番目、『{title}』をもとに選びました。"


# ============================================================ 理由とは別の欄（4.4.6）
# 本の位置づけを決める言葉（書名か内容紹介の文にそのまま含まれるときだけ使う）
INTRO_WORDS = ("超入門", "入門", "はじめての", "はじめて", "初めて", "初心者", "ビギナー", "基礎から", "ゼロから",
               "いちばんやさしい", "やさしく")
STEP_WORDS = ("実践", "応用", "中級", "上級", "発展", "ステップアップ", "次の一歩", "さらに深", "本格")
SNIPPET_CHARS = 40
_BIB_SEARCH = {"Person": "同じ著者（{v}）", "Subject": "同じ件名『{v}』", "NDC": "同じ分類（{v}）",
               "Series": "同じシリーズ『{v}』"}


def _short_text(text: str | None, n: int = 30) -> str:
    t = re.split(r"\s[:：]\s|[:：]", text or "")[0].strip()
    return t[:n]


def _snippet(text: str, word: str, n: int = SNIPPET_CHARS) -> str:
    """word を含む部分を n 字まで（はみ出たところは「…」）。"""
    t = (text or "").strip().rstrip("。")
    if len(t) <= n:
        return t
    i = max(0, t.find(word) - (n - len(word)) // 2)
    part = t[i:i + n]
    return ("…" if i > 0 else "") + part + ("…" if i + n < len(t) else "")


def search_note(path, meaning_label: str | None) -> str | None:
    """探し方の説明（4.4.6）: 推薦の本を見つけた経路から、サーバーが決まった形で作る。観点・件名・検索語は本人が確かめて
    いないので、理由の根拠ではなく「どう探したか」として出す。"""
    v = (path.via_value or (path.via[1] if path.via else "") or "").strip()
    m = _short_text(meaning_label) if meaning_label else None
    label = path.via[0] if path.via else None
    if path.kind == "meaning" and m and v:
        how = f"『{v}』という言葉" if label == "Term" else f"件名『{v}』"
        # 観点のラベルは LLM が作った言葉なので参加者には見せない（研究者用ページの trace にだけ残す）。探した言葉だけを示す
        return f"あなたの『{m}』という意味づけから、{how}で探しました。"
    rel = _BIB_SEARCH.get(label or "")
    if not rel or not v:
        return None
    anchor = _short_text(path.anchor_title) or "この本"
    if m:
        return f"あなたの『{m}』という意味づけの本『{anchor}』と、{rel.format(v=v)}の本として探しました。"
    return f"読んだ本『{anchor}』と、{rel.format(v=v)}の本として探しました。"


def _word_in(text: str | None, words) -> str | None:
    return next((w for w in words if w in (text or "")), None)


def book_role(c, owned: list[dict], owned_series: list[dict], owned_titles: list[str]) -> dict | None:
    """本の位置づけ（4.4.6）: 続き > ステップアップ > 入門 の順に、根拠を確かめられるものを1つ。なければ None。
      続き           … 同じシリーズで、持っている巻の次の巻
      ステップアップ … 本人が読んだ入門の本（書名か内容紹介に入門の言葉）と同じ件名・分類（NDC 上3桁）で、
                       推薦の本の内容紹介に実践・応用などの言葉がある（推薦の本は入門の言葉を持たない）
      入門           … 推薦の本の書名か内容紹介に入門の言葉がある
    文はサーバーが作り、内容紹介の言葉はその文の原文から抜き出す（evidence_id はその文の ID）。"""
    from graph.main_kg.book_features import series_name, volume_number
    bk = c.book
    # 続き
    n = (bk.series.ordinal if bk.series else None) or volume_number(bk.title)
    if n and n >= 2:
        names = {x for x in (bk.series.key if bk.series else None, _series_norm(bk.series.title) if bk.series else None,
                             _series_norm(series_name(bk.title))) if x}
        for t in owned_titles:
            k = _series_norm(series_name(t))
            if k and k in names and (volume_number(t) or 0) == n - 1:
                return {"type": "sequel", "text": f"持っている『{_short_text(t)}』の次の巻です。"}
        for s in owned_series:
            if (s.get("id") in names or _series_norm(s.get("title")) in names) and (s.get("ordinal") or 0) == n - 1:
                return {"type": "sequel",
                        "text": f"持っているシリーズ『{_short_text(s.get('title'))}』の{n - 1}巻の、次の巻です。"}
    units = list(c.desc_units or [])
    intro_title = _word_in(bk.title, INTRO_WORDS)
    intro_unit = next(((uid, t, w) for uid, t in units if (w := _word_in(t, INTRO_WORDS))), None)
    # ステップアップ
    if not intro_title and not intro_unit:
        step = next(((uid, t, w) for uid, t in units if (w := _word_in(t, STEP_WORDS))), None)
        if step:
            subj = {s.ndl_auth_id or fallback_key("label", s.label): s.label for s in bk.subjects}
            ndc3 = (bk.ndc.code[:3] if bk.ndc and bk.ndc.code[:3].isdigit() else None)
            for b in owned:
                if not (_word_in(b.get("title"), INTRO_WORDS) or _word_in(b.get("description"), INTRO_WORDS)):
                    continue
                shared = next((subj[k] for k in (b.get("subject_keys") or []) if k in subj), None)
                field = f"件名『{shared}』" if shared else (
                    f"分類 {ndc3}" if ndc3 and (b.get("ndc") or "")[:3] == ndc3 else None)
                if field:
                    return {"type": "step_up", "evidence_id": step[0],
                            "text": f"読んだ入門の本『{_short_text(b.get('title'))}』と同じ分野（{field}）で、"
                                    f"内容紹介に「{_snippet(step[1], step[2])}」とある本です。"}
    # 入門
    if intro_title:
        return {"type": "intro", "text": f"書名に「{intro_title}」とある、入門向けの本です。"}
    if intro_unit:
        return {"type": "intro", "evidence_id": intro_unit[0],
                "text": f"内容紹介に「{_snippet(intro_unit[1], intro_unit[2])}」とある、入門向けの本です。"}
    return None


def bib_rel_id(rel: str, isbn: str, key: str) -> str:
    return f"{rel}:{isbn}:{key}"


def facet_rel_id(meaning_id: str, facet_id: str) -> str:
    return f"HAS_FACET:{meaning_id}:{facet_id}"


def aligned_rel_id(facet_id: str, subject_key: str) -> str:
    return f"ALIGNED_WITH:{facet_id}:{subject_key}"


def term_rel_id(facet_id: str, term: str) -> str:
    return f"HAS_TERM:{facet_id}:{term}"


def match_rel_id(isbn: str, term: str, place: str) -> str:
    return f"MATCHES:{isbn}:{term}:{place}"


def _norm(text: str | None) -> str:
    """比べるための形（全角半角をそろえ、空白を除く）。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def _title_key(title: str | None) -> str:
    """同じ本の別の版・上下巻をそろえるための書名（副題・原題・巻・記号を除く）。"""
    t = unicodedata.normalize("NFKC", title or "")
    t = re.split(r"\s[:：=]\s|[:：=]", t)[0]
    t = re.sub(r"(\s*[.．,、]\s*|\s+)(上|中|下|前編|後編|[上中下]巻|第?\d+巻?|[IVX]+)$", "", t.strip())
    return re.sub(r"[\s\W_]+", "", t).lower()


def _title_core(title: str | None) -> str:
    """理由に書名が入っているかを見るときの書名（副題を除いた先頭の8文字）。"""
    t = unicodedata.normalize("NFKC", title or "")
    return _norm(re.split(r"\s[:：]\s|[:：]", t)[0])[:8]


def split_sentences(text: str | None) -> list[str]:
    """句点・感嘆符・疑問符・改行で文に分ける（空は除く）。"""
    parts = re.split(r"(?<=[。！？!?])|\n+", text or "")
    return [p.strip() for p in parts if p and p.strip()]


def _sentence_units(sent: str, max_chars: int) -> list[str]:
    """1文を単位に分ける: max_chars を超える文は読点で区切って max_chars 以内にまとめ直す。"""
    if len(sent) <= max_chars:
        return [sent]
    out, buf = [], ""
    for piece in re.split(r"(?<=[、，,])", sent):
        if buf and len(buf) + len(piece) > max_chars:
            out.append(buf)
            buf = piece
        else:
            buf += piece
    if buf:
        out.append(buf)
    return [u for u in (x.strip() for x in out) if u]


def split_units(text: str | None, max_chars: int) -> list[str]:
    """本人の発話を引用の単位に分ける: 文に分け、max_chars を超える文は読点で区切って max_chars 以内にまとめ直す。
    読点で区切っても長すぎる部分は、そのまま1単位にする（照合には使うが、引用の候補にはならない）。"""
    return [u for sent in split_sentences(text) for u in _sentence_units(sent, max_chars)]


def description_units(isbn: str, text: str | None, max_chars: int) -> list[tuple[str, str]]:
    """内容紹介を単位に分けて ID を振る（DESCRIPTION:ISBN#文の番号-単位の番号）。本人の発話と同じく、max_chars を
    超える文は読点で区切る（4.3）。読点で区切っても長い部分は1単位のまま（照合には使うが、理由の根拠にはしない）。"""
    return [(f"DESCRIPTION:{isbn}#{n}-{k}", u)
            for n, sent in enumerate(split_sentences(text), start=1)
            for k, u in enumerate(_sentence_units(sent, max_chars), start=1)]


def book_bib(book: BookIn) -> set[tuple[str, str, str]]:
    """BookIn の書誌の関係 {(種類, ラベル, キー)}（upsert_book と同じキーの決め方）。"""
    out = set()
    for a in book.authors:
        out.add(("WRITTEN_BY", "Person", a.person.ndl_auth_id or fallback_key("name", a.person.name)))
    for s in book.subjects:
        out.add(("HAS_SUBJECT", "Subject", s.ndl_auth_id or fallback_key("label", s.label)))
    if book.ndc:
        out.add(("CLASSIFIED_AS", "NDC", book.ndc.code))
    if book.series:
        out.add(("PART_OF_SERIES", "Series", book.series.key))
    return out


def term_place(book: BookIn, term: str) -> str | None:
    """候補の書名・件名に検索語がそのまま含まれる場所（"title" / "subject"）。なければ None。"""
    w = _norm(term)
    if not w:
        return None
    if w in _norm(book.title):
        return "title"
    if any(w in _norm(s.label) for s in book.subjects):
        return "subject"
    return None


def _has_subject(book: BookIn, key: str, label: str | None) -> bool:
    lab = _norm(label)
    return any((s.ndl_auth_id and s.ndl_auth_id == key) or fallback_key("label", s.label) == key
               or (lab and _norm(s.label) == lab) for s in book.subjects)


def pub_year(book: BookIn) -> int:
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


def _cos01(a, b) -> float:
    from .embedding import cosine
    return max(0.0, min(1.0, cosine(a, b)))


def jaccard(a: list, b: list) -> float | None:
    sa, sb = set(a), set(b)
    return round(len(sa & sb) / len(sa | sb), 4) if sa | sb else None


def kendall_tau(a: list, b: list) -> float | None:
    """2つの順位の、共通する項目についての Kendall τ（共通が2つ未満なら None）。"""
    sb = set(b)
    common = [x for x in a if x in sb]
    if len(common) < 2:
        return None
    pb = {x: i for i, x in enumerate(b)}
    conc = disc = 0
    for i in range(len(common)):
        for j in range(i + 1, len(common)):
            if pb[common[i]] < pb[common[j]]:
                conc += 1
            else:
                disc += 1
    return round((conc - disc) / (conc + disc), 4)


# ============================================================ データの形
@dataclass
class SeedPath:
    """起点の手持ちの本からノード（書誌ノード・件名・検索語）までの経路（候補の本はまだ付いていない）。"""
    anchor_isbn: str
    anchor_title: str
    nodes: list[str]
    relations: list[str]
    meaning_ids: list[str]
    strength: float | None
    label: str                    # Person / Subject / NDC / Series / Term
    key: str
    value: str
    rel: str
    seed_bib: set[tuple[str, str, str]] = field(default_factory=set)
    kind: str = "bib"             # bib（書誌の道）/ meaning（意味の道）
    facet_id: str | None = None
    anchor_cherished: bool = False
    theme_key: str | None = None   # テーマの網羅（4.4.2）で数えるテーマ。Theme の id / subject:件名 / connection:id / meaning:id
    theme_label: str | None = None
    theme_weight: float = 0.0      # そのテーマを確認済みの意味づけで支える本の冊数
    theme_cherished: bool = False  # そのテーマに思い入れの本（CHERISHES）が入っているか
    anchor_favorite: dict | None = None   # 起点の本の好きな順（{rank, of, meaning_id}。4.4.1・4.4.3）
    facet_label: str | None = None        # 観点のラベル（探し方の説明に使う。4.4.6）
    patterns: list = field(default_factory=list)   # 意味づけが当たる並び方の型（型による探し方。4.4.1）
    facet_words: list = field(default_factory=list)          # 観点の検索語と件名（理由の①の引用を選ぶのに使う）
    facet_utterance_ids: list = field(default_factory=list)  # 観点の根拠の発話


@dataclass
class CandidatePath:
    nodes: list[str]
    relations: list[str]
    anchor_isbn: str
    anchor_title: str
    meaning_ids: list[str]
    strength: float | None
    via: tuple[str, str]
    seed_bib: set[tuple[str, str, str]] = field(default_factory=set)
    kind: str = "bib"
    facet_id: str | None = None
    anchor_cherished: bool = False
    theme_key: str | None = None   # テーマの網羅（4.4.2）で数えるテーマ。Theme の id / subject:件名 / connection:id / meaning:id
    theme_label: str | None = None
    theme_weight: float = 0.0      # そのテーマを確認済みの意味づけで支える本の冊数
    theme_cherished: bool = False  # そのテーマに思い入れの本（CHERISHES）が入っているか
    anchor_favorite: dict | None = None   # 起点の本の好きな順（{rank, of, meaning_id}）
    via_value: str | None = None   # 探した値の表示名（件名・検索語・著者名・分類・シリーズ名。探し方の説明に使う）
    facet_label: str | None = None
    facet_words: list = field(default_factory=list)
    facet_utterance_ids: list = field(default_factory=list)
    factor: float = 1.0
    terms: dict = field(default_factory=dict)       # 各項の生の値
    normalized: dict = field(default_factory=dict)  # 各項の正規化した値（欠損の項は、その回の中央値で補った値）
    relevance: float = 0.0
    imputed: list = field(default_factory=list)     # 中央値で補った項（4.4.1）
    relevance_dropped: float = 0.0                  # 欠損を平均から除いたときの関連度（感度分析の④。以前のやり方）

    @property
    def meaning_id(self) -> str | None:
        """経路の起点の意味づけ（value を除いた、本につながる意味づけ）。"""
        return self.meaning_ids[-1] if self.meaning_ids else None

    @property
    def key(self) -> str:
        return f"{self.anchor_isbn}|{self.nodes[-2]}"

    def as_dict(self) -> dict:
        return {"nodes": self.nodes, "relations": self.relations, "anchor_isbn": self.anchor_isbn,
                "meaning_ids": self.meaning_ids, "kind": self.kind, "facet_id": self.facet_id,
                "anchor_cherished": self.anchor_cherished, "theme_key": self.theme_key, "factor": self.factor,
                "terms": self.terms, "normalized": self.normalized, "imputed": self.imputed,
                "relevance": round(self.relevance, 4)}


@dataclass
class Candidate:
    book: BookIn
    paths: list[CandidatePath]
    description: str | None = None
    desc_units: list[tuple[str, str]] = field(default_factory=list)   # [(DESCRIPTION:ISBN#n-k, 単位)]
    fit_by_meaning: dict = field(default_factory=dict)                # meaning_id → (値, 本人の言葉の ID, 内容紹介の ID)
    fit_baseline: dict = field(default_factory=dict)                  # anchor_isbn → 値（baseline）
    judgment: dict = field(default_factory=dict)                      # meaning_id → 判定
    best: CandidatePath | None = None
    relevance: float = 0.0
    mmr: float | None = None
    priority: float = 0.0   # 意味の道の優先（4.4.2）。選ぶ順は relevance + priority で決める

    @property
    def order_value(self) -> float:
        """選ぶ順の値: 関連度に、意味の道で見つかった候補の優先（meaning_path_priority）を足したもの。"""
        return self.relevance + self.priority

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
    def subject_keys(self) -> set[str]:
        return {k for _, lab, k in book_bib(self.book) if lab == "Subject"}

    @property
    def has_bib_path(self) -> bool:
        return any(p.kind == "bib" for p in self.paths)


# ============================================================ LLM の出力
class FitOut(BaseModel):
    relation: str
    utterance_id: str = ""
    evidence_id: str = ""
    why: str = ""


FIT_SCHEMA = {
    "type": "object",
    "properties": {"relation": {"type": "string", "enum": ["あり", "なし"]}, "utterance_id": {"type": "string"},
                   "evidence_id": {"type": "string"}, "why": {"type": "string"}},
    "required": ["relation", "utterance_id", "evidence_id", "why"],
    "additionalProperties": False,
}

FIT_RULES = """あなたは、本棚の持ち主の言葉と、ある本の内容紹介が関係しているかを判定する係です。JSON だけを出力します。

# 入力
- 持ち主の言葉（W1 などの ID つきの文）
- 本の内容紹介（E1 などの ID つきの文）

# ルール
- 持ち主の言葉のどれかの文と、内容紹介のどれかの文が、同じ経験・気持ち・テーマについて述べているときだけ「あり」にする
- 同じ単語が出てくるだけ、ジャンルが同じだけでは「あり」にしない。内容紹介に書かれていないことを推測しない
- 「あり」のときは、対応する持ち主の言葉の ID（utterance_id）と内容紹介の ID（evidence_id）を必ず入れる。入力にない ID は書かない
- 「なし」のときは、utterance_id と evidence_id を空文字にする
- why は一行で

# 出力（JSONのみ）
{"relation": "あり", "utterance_id": "W1", "evidence_id": "E2", "why": "..."}"""


class ReasonOut(BaseModel):
    """LLM が書くのは、①と②をつなぐ言葉と位置の印だけ（4.4.3）。"""
    reason_frame: str


REASON_SCHEMA = {
    "type": "object",
    "properties": {"reason_frame": {"type": "string"}},
    "required": ["reason_frame"],
    "additionalProperties": False,
}

# 位置の印（サーバーが原文・書誌の値を入れる）
SLOTS = ("{anchor}", "{book}", "{quote}", "{evidence}", "{bib}")
SLOT_RE = re.compile(r"『?\{(?:anchor|book)\}』?|「?\{quote\}」?|\{(?:evidence|bib)\}")

# 2部構成の理由のテンプレート（LLM のつなぎが検証に落ちたときに使う。差し込む値はすべて原文なので検証で落ちない）
REASON_TEMPLATES = {
    "content": "{anchor}について{quote}と話していましたね。{book}は、{evidence}。",
    "bibliographic": "{anchor}について{quote}と話していましたね。{book}は、{bib}です。",
    "baseline": "{book}は、{anchor}と{bib}です。",
}

# 設計書 5.4（2026-11-19）、2部構成（2026-12-02）
REASON_RULES = """あなたは、すでに選ばれた本の推薦の理由について、決まった部品をつなぐ言葉だけを書く役割です。どの本を推薦するかは変えません。
推薦の目的は本を売り込むことではなく、持ち主がその本を自分に合うか判断できるようにすることです。

# 理由の形（2部構成）
① あなたの言葉: 持ち主が起点の本（anchor）について話した言葉（quote）を思い出させる
② この本の根拠: 推薦する本（book）がその言葉にどうつながるかを示す（second。内容紹介の一部 evidence か、2冊が共有する書誌 bib）
①と②を、つなぎの言葉で1〜2文にします。

# 入力
- anchor・book: 書名
- quote: 持ち主の言葉の原文（{{quote}} の位置にサーバーが「」つきで入れる）
- second: ②の種類（evidence か bib）と、入る原文（{{evidence}} か {{bib}} の位置にサーバーが入れる。bib は「〜の本」の形で、
  2冊に共通する書誌なら「同じ著者「〜」の本」のように「同じ」で始まる。共通しない書誌（件名・書名の言葉）に「も」「同じ」を付けない）

# ルール
- reason_frame には、部品の位置を {{anchor}}・{{quote}}・{{{second_slot}}}・{{book}} の印で書き、あなたはつなぐ言葉だけを書く
- 書名・持ち主の言葉・内容紹介・書誌の値を書き写さない（『』「」を使わない。サーバーが入れる）。人名も書かない
- {{anchor}}・{{quote}}・{{{second_slot}}} は1回ずつ必ず使う。{{book}} は1回まで。{{quote}} は {{{second_slot}}} より前に置く
- 理由は②の根拠で終える。{{{second_slot}}} のあとは「。」「です。」のような、ごく短い結びだけにする
- 評価・感想・売り込みの言葉（ぴったり・おすすめ・きっと・気に入る・楽しめる など）は書かない。入力にない事実を書かない
- 部品を入れたあとで{max_chars}字以内に収まるよう、つなぎは短くする

# 出力（JSONのみ）
{{"reason_frame": "{example}"}}"""

REASON_RULES_BASELINE = """あなたは、すでに選ばれた本の推薦の理由について、決まった部品をつなぐ言葉だけを書く役割です。どの本を推薦するかは変えません。

# 入力
- anchor・book: 書名
- second: 2冊が共有する書誌（{{bib}} の位置にサーバーが入れる。「同じ著者「〜」の本」のような形）

# ルール
- reason_frame には、部品の位置を {{anchor}}・{{bib}}・{{book}} の印で書き、あなたはつなぐ言葉だけを書く
- 書名・書誌の値を書き写さない（『』「」を使わない）。人名も書かない。本の内容に触れない
- {{anchor}}・{{bib}} は1回ずつ必ず使う。{{book}} は1回まで。理由は {{bib}} で終え、そのあとは「です。」のような短い結びだけにする
- 評価・感想・売り込みの言葉は書かない。部品を入れたあとで{max_chars}字以内

# 出力（JSONのみ）
{{"reason_frame": "{{book}}は、{{anchor}}と{{bib}}です。"}}"""

# ②の書誌の値の書き方（{bib} に入る形。4.4.3）。2冊に共通する書誌は「同じ」を付け、推薦する本だけの書誌（観点の件名で
# 見つけた本の件名）と、書名・件名に観点の検索語が入っていること（MATCHES）は「同じ」を付けない
BIB_PHRASES = {"PART_OF_SERIES": "シリーズ「{v}」の本", "WRITTEN_BY": "著者「{v}」の本",
               "HAS_SUBJECT": "件名「{v}」が付いた本", "CLASSIFIED_AS": "分類「{v}」の本"}
MATCH_PHRASES = {"title": "書名に「{v}」が入った本", "subject": "件名に「{v}」が入った本"}
BIB_ORDER = ("PART_OF_SERIES", "WRITTEN_BY", "HAS_SUBJECT", "CLASSIFIED_AS")
REL_LABEL = {"WRITTEN_BY": "Person", "HAS_SUBJECT": "Subject", "CLASSIFIED_AS": "NDC", "PART_OF_SERIES": "Series"}
# 記号で終わる原文のあとに「。」を重ねない（「…収録!。」にしない）
_DOUBLE_END = re.compile(r"([!！?？…♪])。")


def bib_value(book: BookIn | None, rel: str, key: str) -> str | None:
    """書誌の関係のキーから、表示する値（著者名・件名・分類記号・シリーズ名）を取る。"""
    if book is None:
        return None
    if rel == "WRITTEN_BY":
        return next((a.person.name for a in book.authors
                     if (a.person.ndl_auth_id or fallback_key("name", a.person.name)) == key), None)
    if rel == "HAS_SUBJECT":
        return next((x.label for x in book.subjects if x.key == key), None)
    if rel == "CLASSIFIED_AS":
        return book.ndc.code if book.ndc and book.ndc.code == key else None
    if rel == "PART_OF_SERIES":
        return book.series.title if book.series and book.series.key == key else None
    return None


@dataclass
class ReasonPlan:
    """サーバーが決める理由の部品（4.4.3）。LLM はこれをつなぐ言葉だけを書く。"""
    link_type: str                    # content（②が内容紹介）/ bibliographic（②が共有する書誌）
    grounding: list[str]              # 根拠の関係 ID（引用の意味づけと、bibliographic なら書誌の関係）
    anchor_title: str
    book_title: str
    quote: dict | None = None         # {id, text, meaning_id}（baseline は None）
    quote_source: str | None = None   # judgment（第2段の utterance_id）/ first_unit（起点の意味づけの最初の単位）
    evidence: dict | None = None      # {id, text}（content のとき）
    bib: dict | None = None           # {relation_id, type, value, text}（bibliographic のとき）

    @property
    def second_slot(self) -> str:
        return "evidence" if self.link_type == "content" else "bib"

    def values(self) -> dict[str, str]:
        out = {"anchor": f"『{_short_text(self.anchor_title, 40)}』", "book": f"『{_short_text(self.book_title, 40)}』"}
        if self.quote:
            out["quote"] = f"「{self.quote['text'].rstrip('。、，,')}」"
        if self.evidence:
            out["evidence"] = self.evidence["text"].rstrip("。、，,")
        if self.bib:
            out["bib"] = self.bib["text"]
        return out

    def fill(self, frame: str) -> str:
        """位置の印に原文を入れる（印の外側に LLM が書いた『』「」は重ねない）。"""
        vals = self.values()

        def rep(m):
            name = m.group(0).strip("『』「」")[1:-1]
            return vals.get(name, m.group(0))
        return _DOUBLE_END.sub(r"\1", SLOT_RE.sub(rep, frame.strip()))


class CandidateCache:
    """段階A の検索結果（問い合わせごと）を一定時間使い回す。意味づけを確かめた直後に裏で先に探しておく（prefetch）。"""
    def __init__(self):
        self._items: dict[tuple, tuple[float, list[BookIn], int | None]] = {}
        self._lock = threading.Lock()

    def get(self, key: tuple, max_age_seconds: float):
        with self._lock:
            hit = self._items.get(key)
        if hit and time.time() - hit[0] < max_age_seconds:
            return list(hit[1]), hit[2]
        return None

    def put(self, key: tuple, books: list[BookIn], total: int | None) -> None:
        with self._lock:
            self._items[key] = (time.time(), list(books), total)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_shared_cache = CandidateCache()


def _pmap(fn, items: list, workers: int) -> list:
    """fn を items に当てた結果を items の順で返す。workers が2以上なら同時に動かす（外部 API・LLM の待ち時間を重ねる）。"""
    if workers <= 1 or len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items)), thread_name_prefix="recommend") as ex:
        return list(ex.map(fn, items))


def _series_norm(name: str | None) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name or "")).lower()


def later_volume(bk: BookIn, owned_series: list[dict], owned_titles: list[str]) -> bool:
    """2巻目以降（下巻・中巻・2巻…）で、同じシリーズのそれより前の巻を持っていない本か。
    続きの巻を先に勧めないため。巻は NDL の巻、なければ書名から（上・中・下は 1・2・3）。"""
    from graph.main_kg.book_features import series_name, volume_number
    n = (bk.series.ordinal if bk.series else None) or volume_number(bk.title)
    if not n or n <= 1:
        return False
    names = {x for x in (bk.series.key if bk.series else None,
                         _series_norm(bk.series.title) if bk.series else None,
                         _series_norm(series_name(bk.title))) if x}
    for s in owned_series or []:
        if (s.get("id") in names or _series_norm(s.get("title")) in names) and 0 < (s.get("ordinal") or 0) < n:
            return False
    for t in owned_titles or []:
        k = _series_norm(series_name(t))
        if k and k in names and 0 < (volume_number(t) or 0) < n:
            return False
    return True


def allocate(themes: list[str], weights: dict[str, float], pick: int, held: dict[str, int],
             can_more: set[str]) -> dict[str, int]:
    """テーマの網羅の枠（4.4.2）。themes は並べる順（重みの大きい順 → 思い入れ → theme_key）。
    held はもう選んだ冊数（その分の枠は持ったまま）。まだ枠のないテーマに上から1枠ずつ配り、
    残りはサント・ラグ式（重み ÷ (2 × 持っている枠 + 1) が最大のテーマ。同点は並べる順）で1枠ずつ配る。
    枠を増やせるのは、制約を満たす候補が残っているテーマ（can_more）だけ。"""
    seats = {t: held.get(t, 0) for t in themes}
    left = pick - sum(seats.values())
    for t in themes:
        if left <= 0:
            break
        if seats[t] == 0 and t in can_more:
            seats[t], left = 1, left - 1
    rank = {t: i for i, t in enumerate(themes)}
    while left > 0:
        open_ = [t for t in themes if t in can_more]
        if not open_:
            break
        best = max(open_, key=lambda t: (weights.get(t, 0.0) / (2 * seats[t] + 1), -rank[t]))
        seats[best] += 1
        left -= 1
    return seats


class ThemeCoverage:
    """テーマの網羅（4.4.2）: 3冊の枠を上位のテーマに配り、枠のあるテーマの候補だけから MMR で1冊ずつ選ぶ。
    候補のテーマは、選んだ経路（c.best）のテーマ。テーマの判定に LLM は使わない。"""

    def __init__(self, cands: list["Candidate"], pick: int, blocked, sim, value=None, penalty: float | None = None,
                 lam: float = 0.7, record: bool = True):
        self.cands = sorted(cands, key=lambda c: c.isbn)
        self.pick, self.blocked, self.sim, self.lam = pick, blocked, sim, lam
        self.value = value or (lambda c: c.order_value)
        self.penalty = penalty
        self.record = record
        info: dict[str, dict] = {}
        for c in self.cands:
            p = c.best
            if p is None or not p.theme_key:
                continue
            x = info.setdefault(p.theme_key, {"theme_key": p.theme_key, "label": p.theme_label,
                                              "weight": p.theme_weight, "cherished": p.theme_cherished})
            x["weight"] = max(x["weight"], p.theme_weight)
            x["cherished"] = x["cherished"] or p.theme_cherished
        self.info = info
        self.order = sorted(info, key=lambda t: (-info[t]["weight"], not info[t]["cherished"], t))
        self.weights = {t: info[t]["weight"] for t in info}
        self.initial: dict[str, int] | None = None
        self.seats: dict[str, int] = {}
        self.returned: list[dict] = []

    @property
    def active(self) -> bool:
        return bool(self.info)

    @staticmethod
    def theme(c) -> str | None:
        return c.best.theme_key if c.best else None

    def next(self, chosen: list["Candidate"], excluded: set[str]) -> "Candidate | None":
        """次に理由を書かせる候補（枠が残っていなければ None）。excluded は理由・表紙で落ちた本。"""
        held: dict[str, int] = {}
        for c in chosen:
            held[self.theme(c)] = held.get(self.theme(c), 0) + 1
        chosen_isbns = {c.isbn for c in chosen}
        eligible = [c for c in self.cands if self.theme(c) and c.isbn not in excluded and c.isbn not in chosen_isbns
                    and not self.blocked(c, chosen)]
        can_more = {self.theme(c) for c in eligible}
        themes = [t for t in self.order if t in can_more or held.get(t)]
        seats = allocate(themes, self.weights, self.pick, held, can_more)
        if self.initial is None:
            self.initial = dict(seats)
        if self.record:
            for t, n in self.seats.items():
                lost = n - seats.get(t, 0)
                if lost > 0:
                    left = [c for c in self.cands if self.theme(c) == t and c.isbn not in excluded
                            and c.isbn not in chosen_isbns]
                    self.returned.append({"theme_key": t, "seats": lost, "after_chosen": len(chosen),
                                          "reason": "constraints" if left else "no_candidates"})
        self.seats = seats
        open_ = {t for t in themes if seats.get(t, 0) > held.get(t, 0)}
        best, best_key = None, None
        for c in eligible:
            if self.theme(c) not in open_:
                continue
            sim = max((self.sim(c, x) for x in chosen), default=0.0)
            v = self.value(c)
            mmr = (v - self.penalty * sim) if self.penalty is not None else self.lam * v - (1 - self.lam) * sim
            key = (round(mmr, 9), c.best.terms.get("closeness", 0.0))
            if best_key is None or key > best_key:   # ISBN の小さい方が先に見られるので、同点なら小さい方が残る
                best, best_key = c, key
        if best is not None and self.record:
            best.mmr = round(best_key[0], 4)
        return best

    def plan(self) -> list["Candidate"]:
        """理由がすべて通ったときに選ばれる本（先に理由を書かせる・感度分析に使う）。"""
        chosen: list = []
        while len(chosen) < self.pick:
            c = self.next(chosen, set())
            if c is None:
                break
            chosen.append(c)
        return chosen

    def summary(self, chosen: list["Candidate"]) -> dict:
        return {"themes": [{**self.info[t], "seats_initial": (self.initial or {}).get(t, 0),
                            "seats_final": self.seats.get(t, 0),
                            "chosen": [c.isbn for c in chosen if self.theme(c) == t]} for t in self.order],
                "returned": self.returned}


class RecommendError(RuntimeError):
    """推薦を作れなかった（起点がない・候補がない）。message は画面に出せる文。"""


@dataclass
class Problem:
    """検証で落ちた理由。check は落ちた検証の名前（RecommendationRejection に残す）。"""
    check: str
    message: str

    def __str__(self) -> str:
        return self.message


class _RealSearch:
    """本物の NDL（ndl.search_books と、その総件数）。"""
    def __call__(self, label, value, limit, **kw):
        from .ndl import search_books
        return search_books(label, value, limit, **kw)

    def total(self, label, value):
        from .ndl import search_total
        return search_total(label, value)


# ============================================================ 本体
class Recommender:
    def __init__(self, repo, llm, searcher=None, settings: RecommendSettings | None = None,
                 now: Callable[[], datetime] | None = None, cache: CandidateCache | None = None,
                 describer=None, embedder=None, cover=None, patterns=None):
        """searcher(label, value, limit) は BookIn の一覧を返す（total(label, value) があれば NDL の総件数も読む）。
        searcher を省くと本物の NDL・内容紹介・埋め込みを使う。渡したとき（テスト）は、describer を渡さなければ内容紹介なし。"""
        real = searcher is None
        if real:
            searcher = _RealSearch()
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
        # patterns(user_id) → 今の本棚の並び方の型（dialogue_plan.find_patterns）。なければ型による探し方はしない
        self.patterns = patterns
        self._real = real
        # cover(isbn) → 表紙の URL か None。渡したときは、表紙を取れない本を推薦しない（次の本に入れ替える）
        self.cover = cover
        self.df: dict[tuple[str, str], int] = {}

    @property
    def embedder(self):
        if self._embedder is None:
            if self._real:
                from .embedding import get_embedder
                self._embedder = get_embedder(self.settings.embedding_model)
            else:
                from .embedding import FixedEmbedder
                self._embedder = FixedEmbedder()
        return self._embedder

    @staticmethod
    def _progress(progress, pct: float, nxt: float, label: str, **extra) -> None:
        if progress:
            try:
                progress(pct, nxt, label, **extra)
            except Exception as e:  # noqa: BLE001 - 進み具合が出せなくても推薦は続ける
                logger.info("進み具合を知らせられませんでした: %s", e)

    # ---------------------------------------------------------------- 段階A
    def _theme_strength(self, meanings: list[dict], cherished: set[str]) -> tuple[float, dict | None]:
        """同じテーマを表す確認済みの意味づけ（experience）→ (強さ, value の意味づけ)。本1冊ごとに数える（4.4.1）。"""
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

    def seed_rows(self, user_id: str) -> list[dict]:
        return self.repo.recommend_meaning_seeds(user_id)

    def seed_paths(self, user_id: str, condition: str, labels: dict | None = None,
                   seed_isbns: set[str] | None = None, rows: list[dict] | None = None,
                   pattern_log: dict | None = None) -> list[SeedPath]:
        """起点からノードまでの経路。labels を渡せば表示名を入れる。seed_isbns は baseline の起点を限る。"""
        labels = {} if labels is None else labels
        if condition == "baseline":
            out = self._baseline_seeds(user_id)
            if seed_isbns is not None:
                out = [sp for sp in out if sp.anchor_isbn in seed_isbns]
            self._fill_labels(out, labels)
            return out
        facets_on = condition != "no_facets"
        rows = rows if rows is not None else self.seed_rows(user_id)
        cherished = set(self.repo.cherished_isbns(user_id))
        # 好きな順（arrangement・preference）の本の順位。起点の本が上位ほど、その経路の強さに足す（4.4.1）
        favorites = self.repo.favorite_ranks(user_id)

        def favor(isbn: str, strength: float) -> tuple[float, dict | None]:
            f = favorites.get(isbn)
            if not f:
                return strength, None
            return (min(1.0, strength + self.settings.preference_bonus * f["score"]),
                    {"rank": f["rank"], "of": f["of"], "meaning_id": f["meaning_id"]})

        by_theme: dict[str, dict[str, dict]] = {}
        theme_label: dict[str, str] = {}
        meaning_books: dict[str, set[str]] = {}
        for r in rows:
            meaning_books.setdefault(r["meaning_id"], set()).add(r["isbn"])
            for t in r["themes"]:
                theme_label[t["id"]] = t["label"]
            for m in r["theme_meanings"]:
                by_theme.setdefault(m["theme_id"], {})[m["id"]] = m
        theme_info = {tid: self._theme_strength(list(ms.values()), cherished) for tid, ms in by_theme.items()}
        # テーマの冊数 theme_books（4.4.1）: その theme_key に属する、確認済み・experience の意味づけの本を重複なく数えた冊数。
        # 意味づけの強さ（min(1, 冊数 ÷ 3)＋ボーナス）とテーマの網羅の重み（4.4.2。冊数そのもの）は、どちらもこの冊数から出す。
        # テーマの統合で件名につないだ意味づけ（ALIGNED_WITH の source が exact か embedding。llm は使わない）は
        # 「subject:件名」を1つのテーマとして数える
        theme_books = {tid: {i for m in ms.values() for i in (m.get("books") or [])} for tid, ms in by_theme.items()}
        subject_books: dict[str, set[str]] = {}
        subject_label: dict[str, str] = {}
        for r in rows:
            for a in r.get("aligned") or []:
                if a.get("source") in THEME_SUBJECT_SOURCES and a.get("key"):
                    subject_books.setdefault(a["key"], set()).add(r["isbn"])
                    subject_label[a["key"]] = a.get("label") or a["key"]

        def theme_of(r: dict, theme: dict | None) -> dict:
            if theme is not None:
                books = theme_books.get(theme["id"], set())
                return dict(theme_key=theme["id"], theme_label=theme.get("label"), theme_weight=float(len(books)),
                            theme_cherished=bool(books & cherished))
            subs = sorted((a["key"] for a in r.get("aligned") or []
                           if a.get("source") in THEME_SUBJECT_SOURCES and a.get("key")),
                          key=lambda k: (-len(subject_books[k]), k))
            if subs:
                books = subject_books[subs[0]]
                return dict(theme_key=f"subject:{subs[0]}", theme_label=subject_label[subs[0]],
                            theme_weight=float(len(books)), theme_cherished=bool(books & cherished))
            books = meaning_books[r["meaning_id"]]
            kind = "connection" if r["kind"] == "connection" else "meaning"
            return dict(theme_key=f"{kind}:{r['meaning_id']}", theme_label=r.get("theme_label") or r.get("reason_text"),
                        theme_weight=float(len(books)), theme_cherished=bool(books & cherished))

        out: list[SeedPath] = []
        conn: dict[str, list[dict]] = {}
        for r in rows:
            bib = {(b["rel"], b["label"], b["key"]) for b in r["bib"]}
            if r["kind"] == "connection":
                conn.setdefault(r["meaning_id"], []).append(r)
                continue
            best = max(((theme_info.get(t["id"], (0.0, None)), t) for t in r["themes"]),
                       key=lambda x: x[0][0], default=None)
            if best and best[0][0] > 0:
                (strength, value), theme = best
                prefix_nodes = [f"Theme:{theme['id']}", f"Book:{r['isbn']}"]
                prefix_rels, meaning_ids = [r["meaning_id"]], [r["meaning_id"]]
                if value:
                    prefix_nodes = [f"User:{user_id}"] + prefix_nodes
                    prefix_rels = [value["id"]] + prefix_rels
                    meaning_ids = [value["id"]] + meaning_ids
            th = theme_of(r, best[1] if best and best[0][0] > 0 else None)
            if not (best and best[0][0] > 0):
                # Theme のない意味づけ: 件名のテーマか、その意味づけだけのテーマの冊数から（4.4.1。value はない）
                strength = min(1.0, th["theme_weight"] / 3
                               + (self.settings.cherished_bonus if th["theme_cherished"] else 0.0))
                prefix_nodes, prefix_rels, meaning_ids = [f"Book:{r['isbn']}"], [r["meaning_id"]], [r["meaning_id"]]
            common = dict(anchor_isbn=r["isbn"], anchor_title=r["title"] or "", meaning_ids=meaning_ids,
                          seed_bib=bib, anchor_cherished=r["isbn"] in cherished, **th)
            common["strength"], common["anchor_favorite"] = favor(r["isbn"], strength)
            for b in r["bib"]:
                out.append(SeedPath(nodes=prefix_nodes + [f"{b['label']}:{b['key']}"],
                                    relations=prefix_rels + [bib_rel_id(b["rel"], r["isbn"], b["key"])],
                                    label=b["label"], key=b["key"], value=b["value"], rel=b["rel"], **common))
            if facets_on:
                out += self._facet_seeds(r, prefix_nodes, prefix_rels, common, labels)

        for mid, pair in conn.items():
            if len(pair) != 2:
                continue
            a, b = pair
            for holder, other in ((b, a), (a, b)):
                bib = {(y["rel"], y["label"], y["key"]) for y in holder["bib"]}
                common = dict(anchor_isbn=holder["isbn"], anchor_title=holder["title"] or "", meaning_ids=[mid],
                              strength=favor(holder["isbn"], 1.0)[0], anchor_favorite=favor(holder["isbn"], 1.0)[1],
                              seed_bib=bib, anchor_cherished=holder["isbn"] in cherished,
                              **theme_of(holder, None))
                prefix_nodes = [f"Book:{other['isbn']}", f"Book:{holder['isbn']}"]
                for x in holder["bib"]:
                    out.append(SeedPath(nodes=prefix_nodes + [f"{x['label']}:{x['key']}"],
                                        relations=[mid, bib_rel_id(x["rel"], holder["isbn"], x["key"])],
                                        label=x["label"], key=x["key"], value=x["value"], rel=x["rel"], **common))
                if facets_on:
                    out += self._facet_seeds(a, prefix_nodes, [mid], common, labels)
                labels[f"Book:{other['isbn']}"] = other["title"] or other["isbn"]
        for tid, lab in theme_label.items():
            labels[f"Theme:{tid}"] = lab
        labels[f"User:{user_id}"] = "利用者"
        self._apply_patterns(user_id, out, meaning_books, pattern_log)
        self._fill_labels(out, labels)
        return out

    def _apply_patterns(self, user_id: str, seeds: list[SeedPath], meaning_books: dict[str, set[str]],
                        pattern_log: dict | None) -> None:
        """型による探し方（4.4.1）: 意味づけの本が当たる並び方の型から、その型に合う道の経路の強さに足す。
        例: 著者でそろえた並びに当たる意味づけは、同じ著者・シリーズの道を強める。書誌で説明できない並び（興味・
        デザイン・浮いているもの・変わり目）に当たる意味づけは、意味の道（観点）を強める。型は参加者には見せない。
        当たった型は Meaning.patterns にも残す（知識グラフで、意味づけを型で見られるように）。"""
        if not self.patterns or not seeds:
            return
        from .dialogue_plan import meaning_patterns
        try:
            found = meaning_patterns(self.patterns(user_id) or [], meaning_books)
        except Exception as e:  # noqa: BLE001 - 型が取れなくても推薦は続ける
            logger.info("並び方の型を取れませんでした: %s", e)
            return
        table = self.settings.pattern_route_bonus or {}
        for sp in seeds:
            mid = sp.meaning_ids[-1] if sp.meaning_ids else None
            types = found.get(mid) or []
            if not types:
                continue
            route = "meaning" if sp.kind == "meaning" else sp.rel
            bonus = max(((table.get(t) or {}).get(route, 0.0) for t in types), default=0.0)
            sp.patterns = list(types)
            if bonus and sp.strength is not None:
                sp.strength = min(1.0, sp.strength + bonus)
        if pattern_log is not None:
            pattern_log.update(found)
        try:
            self.repo.set_meaning_patterns(found)
        except Exception as e:  # noqa: BLE001
            logger.info("意味づけの型を残せませんでした: %s", e)

    @staticmethod
    def _facet_seeds(r: dict, prefix_nodes: list[str], prefix_rels: list[str], common: dict,
                     labels: dict) -> list[SeedPath]:
        """意味の道: 意味づけ → 観点 → 件名・検索語（4.1）。"""
        out = []
        mid = r["meaning_id"]
        for f in r.get("facets") or []:
            labels[f"Facet:{f['id']}"] = f"観点「{f['label']}」"
            fn, fr = prefix_nodes + [f"Facet:{f['id']}"], prefix_rels + [facet_rel_id(mid, f["id"])]
            fw = list(dict.fromkeys([t for t in f.get("terms") or [] if t]
                                    + [sj["label"] for sj in f.get("subjects") or [] if sj.get("label")]))
            fx = {"facet_label": f.get("label"), "facet_utterance_ids": list(f.get("utterance_ids") or [])}
            for sj in f.get("subjects") or []:
                if not sj.get("key"):
                    continue
                out.append(SeedPath(nodes=fn + [f"Subject:{sj['key']}"], relations=fr + [aligned_rel_id(f["id"], sj["key"])],
                                    label="Subject", key=sj["key"], value=sj["label"], rel="HAS_SUBJECT",
                                    kind="meaning", facet_id=f["id"], facet_words=[sj["label"]] + fw, **fx, **common))
            for t in f.get("terms") or []:
                labels[f"Term:{t}"] = f"「{t}」"
                out.append(SeedPath(nodes=fn + [f"Term:{t}"], relations=fr + [term_rel_id(f["id"], t)],
                                    label="Term", key=t, value=t, rel="MATCHES", kind="meaning",
                                    facet_id=f["id"], facet_words=[t] + fw, **fx, **common))
        return out

    @staticmethod
    def _fill_labels(seeds: list[SeedPath], labels: dict) -> None:
        for sp in seeds:
            labels[f"Book:{sp.anchor_isbn}"] = sp.anchor_title or sp.anchor_isbn
            labels.setdefault(f"{sp.label}:{sp.key}", sp.value)

    def _baseline_seeds(self, user_id: str) -> list[SeedPath]:
        """baseline: 手持ちの read の本の書誌ノード（意味づけの強さの項はない）。"""
        out = []
        for r in self.repo.recommend_bib_seeds(user_id):
            bib = {(b["rel"], b["label"], b["key"]) for b in r["bib"]}
            for b in r["bib"]:
                out.append(SeedPath(
                    anchor_isbn=r["isbn"], anchor_title=r["title"] or "",
                    nodes=[f"Book:{r['isbn']}", f"{b['label']}:{b['key']}"],
                    relations=[bib_rel_id(b["rel"], r["isbn"], b["key"])], meaning_ids=[],
                    strength=None, label=b["label"], key=b["key"], value=b["value"], rel=b["rel"], seed_bib=bib))
        return out

    def _fetch_ahead(self, queries: list[tuple[str, str]]) -> dict[tuple[str, str], Exception]:
        """問い合わせを parallel_search 本ずつ同時に投げ、結果を使い回せるようにしておく。失敗したものはその例外を返す
        （同じ問い合わせをもう一度待たないため）。parallel_search が1なら何もしない（下の順番の処理で引く）。"""
        if self.settings.parallel_search <= 1:
            return {}

        def one(q):
            try:
                self._query(*q)
                return None
            except Exception as e:  # noqa: BLE001
                return e
        return {q: e for q, e in zip(queries, _pmap(one, queries, self.settings.parallel_search)) if e is not None}

    def _query(self, label: str, value: str, failed: dict | None = None) -> tuple[list[BookIn], int | None]:
        """1つの問い合わせ（使い回せる結果があればそれ）。出版年の新しい順に並べて返す。シリーズは書名で探す。"""
        if failed and (label, value) in failed:
            raise failed[(label, value)]
        n = self.settings.search_per_query
        key = (label, value, n)
        hit = self.cache.get(key, self.settings.candidate_cache_hours * 3600)
        if hit is not None:
            return hit
        index = "Title" if label == "Series" else label
        books = list(self.search(index, value, n))
        total = None
        if hasattr(self.search, "total"):
            try:
                total = self.search.total(index, value)
            except Exception:  # noqa: BLE001
                total = None
        books.sort(key=lambda b: -pub_year(b))
        self.cache.put(key, books, total)
        return books, total

    @staticmethod
    def _node_queries(label: str, value: str) -> list[tuple[str, str]]:
        """ノード1つの問い合わせ（検索語は書名と件名の両方）。"""
        return [("Title", value), ("Subject", value)] if label == "Term" else [(label, value)]

    @staticmethod
    def _verify(bk: BookIn, label: str, key: str, value: str) -> str | None:
        """候補が本当にそのノードを持つなら、候補側の最後の関係 ID。持たなければ None。"""
        bib = book_bib(bk)
        if label == "Term":
            place = term_place(bk, key)
            return match_rel_id(bk.isbn, key, place) if place else None
        if label == "Subject":
            return bib_rel_id("HAS_SUBJECT", bk.isbn, key) if _has_subject(bk, key, value) else None
        if not _has_node(bib, label, key):
            return None
        rel = next(r for r, lab, k in bib if lab == label and (k == key or (label == "NDC" and k.startswith(key))))
        return bib_rel_id(rel, bk.isbn, key)

    def generate_candidates(self, user_id: str, condition: str | None = None, exclusions: dict | None = None,
                            trace: dict | None = None, progress=None, seed_isbns: set[str] | None = None,
                            rows: list[dict] | None = None) -> list[Candidate]:
        """段階A。書誌の道はノードごと、意味の道は観点ごとに探し、経路つきの候補にする。"""
        s = self.settings
        ex = exclusions or self.repo.recommend_exclusions(user_id)
        condition = condition or ex.get("condition") or "proposed"
        labels = trace.setdefault("labels", {}) if trace is not None else {}
        pattern_log: dict = {}
        seeds = self.seed_paths(user_id, condition, labels, seed_isbns, rows=rows, pattern_log=pattern_log)
        if trace is not None:
            trace["meaning_patterns"] = pattern_log   # 意味づけごとの並び方の型（型による探し方。4.4.1）
        if not seeds:
            raise RecommendError("推薦の起点になる、確かめた意味づけがまだありません" if condition != "baseline"
                                 else "推薦の起点になる本がまだありません")
        owned, rejected, pending = set(ex["owned"]), set(ex["rejected"]), set(ex["pending"])
        owned_titles = {_title_key(t) for t in ex["owned_titles"] if t}
        rejected_paths = set(ex.get("rejected_paths") or [])
        dropped = {"owned": 0, "rejected": 0, "pending": 0, "same_title_as_owned": 0, "later_volume": 0,
                   "lacks_node": 0, "author_cap": 0, "over_keep": 0}
        owned_series, owned_title_list = ex.get("owned_series") or [], [t for t in ex["owned_titles"] if t]
        found: dict[str, Candidate] = {}
        per_author: dict[str, int] = {}
        self.df = {}
        anchors = sorted({sp.anchor_isbn for sp in seeds})
        if trace is not None:   # 確かめた意味づけのテーマ（推薦に出たテーマの割合の分母。scripts/recommendation_metrics.py）
            trace["theme_keys"] = sorted({sp.theme_key for sp in seeds if sp.theme_key})
        self._progress(progress, 8, 12, "確かめた意味づけの本から、たどる道を集めています", basis_isbns=anchors)

        def excluded(bk) -> str | None:
            return ("owned" if bk.isbn in owned else "rejected" if bk.isbn in rejected
                    else "pending" if bk.isbn in pending
                    else "same_title_as_owned" if _title_key(bk.title) in owned_titles
                    else "later_volume" if later_volume(bk, owned_series, owned_title_list) else None)

        def add(bk: BookIn, sps: list[SeedPath], label: str, key: str, last_rel: str) -> bool:
            is_new = bk.isbn not in found
            authors = _author_keys(bk)
            if is_new and any(per_author.get(a, 0) >= s.max_per_author for a in authors):
                dropped["author_cap"] += 1
                return False
            if is_new:
                for a in authors:
                    per_author[a] = per_author.get(a, 0) + 1
            labels[f"Book:{bk.isbn}"] = bk.title
            cand = found.setdefault(bk.isbn, Candidate(book=bk, paths=[]))
            for sp in sps:
                p = CandidatePath(nodes=sp.nodes + [f"Book:{bk.isbn}"], relations=sp.relations + [last_rel],
                                  anchor_isbn=sp.anchor_isbn, anchor_title=sp.anchor_title, meaning_ids=sp.meaning_ids,
                                  strength=sp.strength, via=(label, key), seed_bib=sp.seed_bib, kind=sp.kind,
                                  facet_id=sp.facet_id, anchor_cherished=sp.anchor_cherished,
                                  theme_key=sp.theme_key, theme_label=sp.theme_label, theme_weight=sp.theme_weight,
                                  theme_cherished=sp.theme_cherished, anchor_favorite=sp.anchor_favorite,
                                  via_value=sp.value, facet_label=sp.facet_label, facet_words=sp.facet_words,
                                  facet_utterance_ids=sp.facet_utterance_ids)
                if p.key in rejected_paths:
                    p.factor = s.rejected_path_penalty
                cand.paths.append(p)
            return True

        # 書誌の道（ノードごと。分類は最後に、候補が少ないときだけ）
        bib_nodes: dict[tuple[str, str], list[SeedPath]] = {}
        for sp in seeds:
            if sp.kind == "bib":
                bib_nodes.setdefault((sp.label, sp.key), []).append(sp)
        order = sorted(bib_nodes.items(),
                       key=lambda kv: (kv[0][0] == "NDC", -max((x.strength or 0) for x in kv[1]), kv[0]))
        by_facet: dict[str, list[SeedPath]] = {}
        for sp in seeds:
            if sp.kind == "meaning":
                by_facet.setdefault(sp.facet_id, []).append(sp)
        node_log, facet_log = [], []
        step = 50 / max(1, len(order) + len(by_facet))
        # 分類（NDC）以外の問い合わせを先に同時に投げておく（結果は self.cache に入る。処理と記録は下で今までどおりの順に）
        ahead = [(label, sps[0].value) for (label, _), sps in order if label != "NDC"]
        for fid in sorted(by_facet):
            for sp in by_facet[fid]:
                ahead += self._node_queries(sp.label, sp.value)
        failed = self._fetch_ahead(list(dict.fromkeys(ahead)))
        done = 0
        for (label, key), sps in order:
            log = {"node": f"{label}:{key}", "value": sps[0].value, "searched": False, "hits": 0, "kept": 0,
                   "total": None, "skipped": None, "error": None, "anchors": sorted({x.anchor_isbn for x in sps})}
            node_log.append(log)
            if label == "NDC" and len(found) >= s.ndc_only_when_fewer_than:
                log["skipped"] = "enough_without_ndc"
                continue
            done += 1
            what = {"Person": "著者", "Subject": "件名", "NDC": "分類", "Series": "シリーズ"}.get(label, label)
            self._progress(progress, 12 + step * (done - 1), 12 + step * done,
                           f"{what}「{sps[0].value}」で本を探しています", basis_isbns=log["anchors"])
            try:
                books, total = self._query(label, sps[0].value, failed)
            except Exception as e:  # noqa: BLE001
                log["error"] = str(e)[:200]
                continue
            log.update(searched=True, hits=len(books), total=total)
            if total is not None:
                self.df[(label, key)] = total
            for bk in books:
                why = excluded(bk)
                if why:
                    dropped[why] += 1
                    continue
                last = self._verify(bk, label, key, sps[0].value)
                if not last:
                    dropped["lacks_node"] += 1
                    continue
                if log["kept"] >= s.keep_per_node:
                    dropped["over_keep"] += 1
                    continue
                if add(bk, sps, label, key, last):
                    log["kept"] += 1

        # 意味の道（観点ごと。観点の中で出版年の新しい順に per_facet_k 冊まで）
        for fid in sorted(by_facet):
            fsps = by_facet[fid]
            flog = {"facet": fid, "label": labels.get(f"Facet:{fid}"), "queries": [], "kept": 0}
            facet_log.append(flog)
            done += 1
            self._progress(progress, 12 + step * (done - 1), 12 + step * done,
                           f"{labels.get(f'Facet:{fid}', '観点')}から本を探しています",
                           basis_isbns=sorted({x.anchor_isbn for x in fsps}))
            nodes: dict[tuple[str, str], list[SeedPath]] = {}
            for sp in fsps:
                nodes.setdefault((sp.label, sp.key), []).append(sp)
            pool = []
            for (label, key), sps in nodes.items():
                for index, value in self._node_queries(label, sps[0].value):
                    q = {"node": f"{label}:{key}", "index": index, "value": value, "hits": 0, "total": None,
                         "error": None}
                    flog["queries"].append(q)
                    try:
                        books, total = self._query(index, value, failed)
                    except Exception as e:  # noqa: BLE001
                        q["error"] = str(e)[:200]
                        continue
                    q.update(hits=len(books), total=total)
                    if label == "Subject" and total is not None:
                        self.df[("Subject", key)] = total
                    pool += [(bk, label, key, sps[0].value, sps) for bk in books]
            pool.sort(key=lambda x: -pub_year(x[0]))
            seen: set[str] = set()
            for bk, label, key, value, sps in pool:
                if bk.isbn in seen:
                    continue
                why = excluded(bk)
                if why:
                    dropped[why] += 1
                    continue
                last = self._verify(bk, label, key, value)
                if not last:
                    dropped["lacks_node"] += 1
                    continue
                if flog["kept"] >= s.per_facet_k:
                    dropped["over_keep"] += 1
                    continue
                if add(bk, sps, label, key, last):
                    flog["kept"] += 1
                    seen.add(bk.isbn)

        by_title: dict[str, Candidate] = {}
        for c in found.values():
            k = _title_key(c.book.title)
            if k not in by_title or len(c.paths) > len(by_title[k].paths):
                by_title[k] = c
        try:
            self.repo.set_ndl_counts([{"label": a, "key": b, "count": v} for (a, b), v in self.df.items()],
                                     at=self.now())
        except Exception as e:  # noqa: BLE001
            logger.info("NDL の総件数を残せませんでした: %s", e)
        if trace is not None:
            trace["seeds"] = [{"anchor_isbn": a,
                               "cherished": any(sp.anchor_cherished for sp in seeds if sp.anchor_isbn == a),
                               "meaning_ids": sorted({m for sp in seeds if sp.anchor_isbn == a for m in sp.meaning_ids})}
                              for a in anchors]
            trace["facets"] = facet_log
            trace["candidates"] = {"nodes": node_log, "found": len(found),
                                   "merged_same_title": len(found) - len(by_title), "dropped": dropped,
                                   "rejected_paths": sorted(rejected_paths)}
        return list(by_title.values())

    # ---------------------------------------------------------------- 段階B
    def words(self, meaning_rows: dict[str, dict]) -> dict[str, list[tuple[str, str]]]:
        """意味づけごとの本人の言葉の文 [(ID, 文)]: 理由の文（R:意味づけ）と、発話を単位に分けた文（発話ID#n）。"""
        out = {}
        for mid, r in meaning_rows.items():
            ws = []
            if r.get("reason_text"):
                ws.append((f"R:{mid}", r["reason_text"]))
            for u in r.get("utterance_rows") or []:
                for n, unit in enumerate(split_units(u["text"], self.settings.quote_max_chars), start=1):
                    ws.append((f"{u['id']}#{n}", unit))
            out[mid] = ws
        return out

    def describe(self, cands: list[Candidate], anchor_isbns: set[str] | None = None) -> dict[str, str | None]:
        """内容紹介を取り、文に分けて ID を振る。baseline は起点の本の内容紹介も取る（戻り値）。"""
        if self.describer is None:
            return {}
        isbns = [c.isbn for c in cands] + sorted(anchor_isbns or [])
        try:
            desc = self.describer.get(isbns)
        except Exception as e:  # noqa: BLE001
            logger.warning("内容紹介を取れませんでした: %s", e)
            desc = {}
        for c in cands:
            c.description = desc.get(c.isbn)
            c.desc_units = description_units(c.isbn, c.description, self.settings.evidence_max_chars)
        return desc

    def stage1(self, cands: list[Candidate], words: dict[str, list[tuple[str, str]]], condition: str,
               anchor_desc: dict[str, str | None] | None = None) -> None:
        """第1段: 本人の言葉の文と内容紹介の文の組ごとの max(0, cos) の最大値。"""
        from .embedding import encode
        anchor_units = {a: split_units(d, self.settings.evidence_max_chars) for a, d in (anchor_desc or {}).items() if d}
        docs = list(dict.fromkeys(t for c in cands for _, t in c.desc_units))
        queries = [t for ws in words.values() for _, t in ws] + [u for us in anchor_units.values() for u in us]
        queries = list(dict.fromkeys(queries))
        # 本人の言葉（baseline では起点の本の内容紹介）は検索の質問、候補の内容紹介は検索される文書（Ruri v3 の接頭辞）
        dvec = dict(zip(docs, encode(self.embedder, docs, "document"))) if docs else {}
        qvec = dict(zip(queries, encode(self.embedder, queries, "query"))) if queries else {}
        for c in cands:
            if not c.desc_units:
                continue
            if condition == "baseline":
                for p in c.paths:
                    us = anchor_units.get(p.anchor_isbn)
                    if us:
                        c.fit_baseline[p.anchor_isbn] = max(_cos01(qvec[u], dvec[d]) for u in us for _, d in c.desc_units)
                continue
            for mid in {p.meaning_id for p in c.paths if p.meaning_id}:
                best = (0.0, None, None)
                for wid, w in words.get(mid, []):
                    for eid, d in c.desc_units:
                        v = _cos01(qvec[w], dvec[d])
                        if v > best[0]:
                            best = (v, wid, eid)
                c.fit_by_meaning[mid] = best

    @staticmethod
    def _stale(j: dict | None, c: Candidate, words: list[tuple[str, str]]) -> bool:
        """「あり」の判定の ID が、今の本人の言葉・内容紹介の単位にない（単位の分け方が変わる前の判定）なら、判定し直す。"""
        if not j or j.get("relation") != "あり":
            return False
        return j.get("evidence_id") not in {i for i, _ in c.desc_units} or \
            j.get("utterance_id") not in {i for i, _ in words}

    def judge(self, user_id: str, c: Candidate, meaning_id: str, words: list[tuple[str, str]]) -> dict:
        """第2段: 候補1冊を独立に判定する（入力にない ID は「なし」）。判定は残して使い回す。"""
        wmap = {f"W{i}": wid for i, (wid, _) in enumerate(words, start=1)}
        emap = {f"E{i}": eid for i, (eid, _) in enumerate(c.desc_units, start=1)}
        content = ("# 持ち主の言葉\n" + "\n".join(f"[{k}] {t}" for k, (_, t) in zip(wmap, words))
                   + "\n\n# 本の内容紹介\n" + "\n".join(f"[{k}] {t}" for k, (_, t) in zip(emap, c.desc_units)))
        temperature = usable_temperature(self.llm, 0.0)   # 指定できれば 0、できなければ既定（None で残す。4.3）
        try:
            out = call_json(self.llm, [FIT_RULES], [{"role": "user", "content": content}], FitOut,
                            json_schema=FIT_SCHEMA, max_tokens=300, retries=1, temperature=temperature)
            ok = out.relation.strip() == "あり" and out.utterance_id in wmap and out.evidence_id in emap
            j = {"meaning_id": meaning_id, "isbn": c.isbn, "relation": "あり" if ok else "なし",
                 "utterance_id": wmap.get(out.utterance_id) if ok else None,
                 "evidence_id": emap.get(out.evidence_id) if ok else None, "why": (out.why or "")[:200],
                 "model": getattr(self.llm, "MODEL", None) or getattr(self.llm, "model", None)
                 or type(self.llm).__name__, "temperature": temperature}
        except LLMOutputError as e:
            j = {"meaning_id": meaning_id, "isbn": c.isbn, "relation": "なし", "utterance_id": None,
                 "evidence_id": None, "why": f"判定できませんでした: {str(e)[:120]}", "model": None,
                 "temperature": temperature}
        try:
            self.repo.save_fit_judgment(user_id, j, at=self.now())
        except Exception as e:  # noqa: BLE001
            logger.info("照合の判定を残せませんでした: %s", e)
        return j

    def match(self, user_id: str, cands: list[Candidate], words: dict, condition: str,
              trace: dict | None = None) -> list[Candidate]:
        """照合の決まり（4.3）。意味の道だけで来た候補を第1段・第2段で絞る。書誌の道の候補は落とさない。"""
        s = self.settings
        if condition in ("baseline", "no_content_check"):
            if trace is not None:
                trace["judgments"], trace["match"] = [], {"skipped": condition}
            return cands
        meaning_only = [c for c in cands if not c.has_bib_path]
        keep: list[tuple[float, str, str]] = []
        for mid in sorted({p.meaning_id for c in meaning_only for p in c.paths if p.meaning_id}):
            ranked = sorted((c for c in meaning_only if c.description and mid in c.fit_by_meaning
                             and c.fit_by_meaning[mid][0] >= s.stage1_floor),
                            key=lambda c: (-c.fit_by_meaning[mid][0], c.isbn))[:s.stage1_keep]
            keep += [(c.fit_by_meaning[mid][0], mid, c.isbn) for c in ranked]
        keep.sort(key=lambda x: (-x[0], x[2], x[1]))
        by_isbn = {c.isbn: c for c in meaning_only}
        cached = {k: j for k, j in self.repo.fit_judgments(user_id, [(m, i) for _, m, i in keep]).items()
                  if not self._stale(j, by_isbn[k[1]], words.get(k[0], []))}
        # 新しく判定する組（上から stage2_max_per_run 組まで）。判定は1組ずつ独立なので、同時に書かせる
        todo = [(mid, isbn) for _, mid, isbn in keep if (mid, isbn) not in cached][:s.stage2_max_per_run]
        fresh = dict(zip(todo, _pmap(lambda t: self.judge(user_id, by_isbn[t[1]], t[0], words.get(t[0], [])),
                                     todo, s.parallel_llm)))
        judgments = []
        for v, mid, isbn in keep:
            c = by_isbn[isbn]
            j = cached.get((mid, isbn))
            reused = j is not None
            if j is None:
                j = fresh.get((mid, isbn)) or {"meaning_id": mid, "isbn": isbn, "relation": None,
                                               "why": "判定の上限に達した"}
            c.judgment[mid] = j
            judgments.append({**{k: j.get(k) for k in ("meaning_id", "isbn", "relation", "utterance_id",
                                                        "evidence_id", "why")},
                              "stage1": round(v, 4), "reused": reused})
        kept = [c for c in cands if c.has_bib_path or any(j.get("relation") == "あり" for j in c.judgment.values())]
        if trace is not None:
            trace["judgments"] = judgments
            trace["match"] = {"meaning_only": len(meaning_only),
                              "stage1_pass": len({i for _, _, i in keep}),
                              "stage2_judged": len(judgments),
                              "stage2_pass": sum(1 for c in meaning_only if c in kept), "kept": len(kept),
                              # 意味の道だけで来た候補の（意味づけ・本）すべてと第1段の値（判定データを作るため。
                              # scripts/make_labeling_sheet.py）。内容紹介がなければ stage1 は None
                              "pairs": sorted(({"meaning_id": mid, "isbn": c.isbn,
                                                "stage1": round(c.fit_by_meaning[mid][0], 4)
                                                if mid in c.fit_by_meaning else None}
                                               for c in meaning_only
                                               for mid in sorted({p.meaning_id for p in c.paths if p.meaning_id})),
                                              key=lambda x: (x["meaning_id"], x["isbn"]))}
        return kept

    # ---------------------------------------------------------------- 段階C: 得点
    def _idf(self, node: tuple[str, str], median_df: float) -> float:
        df = self.df.get(node) or median_df
        return max(0.0, math.log(self.settings.idf_corpus_size / max(1.0, df)))

    def score(self, cands: list[Candidate], condition: str) -> list[Candidate]:
        """各経路の項（生の値）→ 候補全体で min-max 正規化 → 欠損の項はその回の正規化した値の中央値で補う
        （内容紹介のない本が、合い方の低い本より有利にも不利にもならないように。4.4.1）→ 関連度 = 等しい重みの平均。
        補った項は imputed に、欠損を平均から除いた関連度（以前のやり方）は relevance_dropped に残す（感度分析の④）。"""
        s = self.settings
        shared_of: dict[tuple[str, int], set] = {}
        for c in cands:
            cb = book_bib(c.book)
            for i, p in enumerate(c.paths):
                shared = {(lab, k) for _, lab, k in (p.seed_bib & cb) if lab in ("Person", "Subject", "Series", "NDC")}
                shared_of[(c.isbn, i)] = shared
        nodes = set().union(*shared_of.values()) if shared_of else set()
        missing = [n for n in nodes if n not in self.df]
        if missing:
            try:
                self.df.update(self.repo.ndl_counts(missing))
            except Exception:  # noqa: BLE001
                pass
        known = [v for v in self.df.values() if v]
        median_df = statistics.median(known) if known else 1000.0
        for c in cands:
            for i, p in enumerate(c.paths):
                p.terms = {"closeness": round(sum(self._idf(n, median_df) for n in shared_of[(c.isbn, i)]), 4)}
                if condition != "baseline":
                    p.terms["strength"] = p.strength
                    f = c.fit_by_meaning.get(p.meaning_id) if c.desc_units else None
                    p.terms["fit"] = round(f[0], 4) if f else None
                else:
                    f = c.fit_baseline.get(p.anchor_isbn)
                    p.terms["fit"] = round(f, 4) if f is not None else None
        names = ["strength", "closeness", "fit"] if condition != "baseline" else ["closeness", "fit"]
        rng = {}
        for n in names:
            vals = [p.terms[n] for c in cands for p in c.paths if p.terms.get(n) is not None]
            rng[n] = (min(vals), max(vals)) if vals else None
        for c in cands:
            for p in c.paths:
                p.normalized = {}
                for n in names:
                    v = p.terms.get(n)
                    if v is None or rng[n] is None:
                        continue
                    lo, hi = rng[n]
                    p.normalized[n] = 0.5 if hi - lo < s.flat_range else round((v - lo) / (hi - lo), 4)
        medians = {}
        for n in names:
            vals = [p.normalized[n] for c in cands for p in c.paths if n in p.normalized]
            medians[n] = round(statistics.median(vals), 4) if vals else None
        for c in cands:
            for p in c.paths:
                own = list(p.normalized.values())
                p.relevance_dropped = (sum(own) / len(own) if own else 0.0) * p.factor
                p.imputed = []
                for n in names:
                    if n not in p.normalized and medians[n] is not None:
                        p.normalized[n] = medians[n]
                        p.imputed.append(n)
                vals = list(p.normalized.values())
                p.relevance = (sum(vals) / len(vals) if vals else 0.0) * p.factor
            # 意味の道（観点から探した経路）を、書誌の道より必ず先に選ぶ（meaning_path_priority。4.4.2）
            prio = {id(p): (s.meaning_path_priority if p.kind == "meaning" else 0.0) for p in c.paths}
            c.paths.sort(key=lambda p: (-(p.relevance + prio[id(p)]), -p.terms["closeness"], p.anchor_isbn))
            c.best = c.paths[0]
            c.relevance = c.best.relevance
            c.priority = prio[id(c.best)]
        return sorted(cands, key=lambda c: (-c.order_value, c.isbn))

    # ---------------------------------------------------------------- 段階C: 選択
    @staticmethod
    def _sim(a: Candidate, b: Candidate) -> float:
        """MMR の似かた（4.4.2）: 同じいちばん細かい NDC なら 0.5、共有する件名があれば 0.5（合計の上限1）。
        著者の重なりは選択の制約（_blocked）で除くので数えない。"""
        v = 0.5 if a.ndc and a.ndc == b.ndc else 0.0
        if a.subject_keys & b.subject_keys:
            v += 0.5
        return min(1.0, v)

    def _coverage(self, cands: list[Candidate], condition: str, value=None, penalty: float | None = None,
                  record: bool = True) -> ThemeCoverage | None:
        """テーマの網羅（4.4.2）。baseline・theme_coverage = false・テーマを持つ候補がないときは None（MMR だけ）。"""
        if condition == "baseline" or not self.settings.theme_coverage:
            return None
        cov = ThemeCoverage(cands, self.settings.pick, self._blocked, self._sim, value=value, penalty=penalty,
                            lam=self.settings.mmr_lambda, record=record)
        return cov if cov.active else None

    def _blocked(self, c: Candidate, chosen: list[Candidate]) -> str | None:
        """選択の制約（4.4.2）に合わなければ、その理由。"""
        s = self.settings
        if any(c.author_keys & x.author_keys for x in chosen):
            return "author_overlap"
        if sum(1 for x in chosen if x.best.anchor_isbn == c.best.anchor_isbn) >= s.max_same_anchor:
            return "same_anchor"
        if c.best.anchor_cherished and sum(1 for x in chosen if x.best.anchor_cherished) >= s.max_cherished_anchor:
            return "cherished_anchor"
        return None

    def select(self, cands: list[Candidate], value=None, penalty: float | None = None,
               record: bool = True) -> tuple[list[Candidate], dict[str, str]]:
        """MMR と制約で1冊ずつ選び、制約を満たす候補すべてに順番を付ける（MMR の順）。同点は書誌的な近さ → ISBN の小さい方。
        value・penalty を渡すと、感度分析の別の得点（得点 − penalty × 似かた）で選ぶ。"""
        lam = self.settings.mmr_lambda
        value = value or (lambda c: c.order_value)
        order: list[Candidate] = []
        remaining = sorted(cands, key=lambda c: c.isbn)
        while remaining:
            best, best_key = None, None
            for c in remaining:
                if self._blocked(c, order):
                    continue
                sim = max((self._sim(c, x) for x in order), default=0.0)
                mmr = (value(c) - penalty * sim) if penalty is not None else lam * value(c) - (1 - lam) * sim
                key = (round(mmr, 9), c.best.terms["closeness"])
                if best_key is None or key > best_key:   # ISBN の小さい方が先に見られるので、同点なら小さい方が残る
                    best, best_key = c, key
            if best is None:
                break
            if record:
                best.mmr = round(best_key[0], 4)
            order.append(best)
            remaining.remove(best)
        skipped = {c.isbn: (self._blocked(c, order) or "not_reached") for c in remaining}
        return order, skipped

    # ---------------------------------------------------------------- 段階C: 理由
    def meaning_info(self, meaning_ids: list[str]) -> dict[str, dict]:
        out = {}
        for mid in meaning_ids:
            m = self.repo.get_meaning(mid)
            out[mid] = {
                "id": mid, "kind": _val(m.kind), "type": MEANING_REL.get(_val(m.kind), "MEANING"),
                "reason": m.reason_text or m.theme_label, "theme_label": m.theme_label,
                # 根拠にできるのは experience の本を持つ意味づけ（mixed も、その本の部分は experience。4.0）。
                # 経路は experience の本からしか作らないので、ここでは mixed を experience として扱う
                "basis": "expectation" if (getattr(m, "basis", None) or "experience") == "expectation" else "experience",
                "confirmed": _val(m.status) == "confirmed" and m.invalid_at is None,
                "quote_text": getattr(m, "quote_text", None),
                "utterances": [{"id": u["id"], "text": u["text"]} for u in self.repo.meaning_utterances(mid)]}
        return out

    @staticmethod
    def relations(c: Candidate, info: dict, condition: str) -> dict[str, dict]:
        """起点（best の anchor）から出ている経路の関係（relation_id → 種類・確認済みか）。"""
        rels: dict[str, dict] = {}
        for p in c.paths:
            if p.anchor_isbn != c.best.anchor_isbn:
                continue
            for rid in p.relations:
                if rid in rels:
                    continue
                if rid in info:
                    m = info[rid]
                    rels[rid] = {"relation_id": rid, "type": m["type"], "reason": m["reason"],
                                 "confirmed": m["confirmed"], "basis": m["basis"]}
                elif rid.split(":", 1)[0] in SEM_RELS:
                    rels[rid] = {"relation_id": rid, "type": rid.split(":", 1)[0], "confirmed": False}
                else:
                    rels[rid] = {"relation_id": rid, "type": rid.split(":", 1)[0], "confirmed": None}
        if condition == "baseline":
            rels = {k: v for k, v in rels.items() if v["confirmed"] is None}
        return rels

    def quotes(self, rels: dict, info: dict) -> list[dict]:
        """引用できる本人の言葉: 根拠にできる意味づけ（確認済み・experience）の発話を単位に分けたもののうち、
        min_quote_chars 以上・quote_max_chars 以下のもの。理由の文（R:）は本人の発話そのものではないので引用しない。"""
        s = self.settings
        out = []
        for rid, r in rels.items():
            if r["confirmed"] is True and r.get("basis") == "experience":
                for u in info[rid]["utterances"]:
                    for n, unit in enumerate(split_units(u["text"], s.quote_max_chars), start=1):
                        if s.min_quote_chars <= len(unit) <= s.quote_max_chars:
                            out.append({"id": f"{u['id']}#{n}", "text": unit, "meaning_id": rid})
        return out

    def evidence(self, user_id: str, c: Candidate, words: dict, condition: str) -> tuple[dict | None, dict | None]:
        """②に使える内容紹介の単位（第2段で「あり」の判定の evidence_id）と、その判定。書誌の道の候補は、ここで判定する。
        単位が evidence_max_chars を超えるときは使わない（読点で区切れない長い文。4.3）。"""
        if condition in ("baseline", "no_content_check") or not c.desc_units:
            return None, None
        mid = c.best.meaning_id
        if not mid:
            return None, None
        j = c.judgment.get(mid)
        if j is None or j.get("relation") is None:
            j = self.repo.fit_judgments(user_id, [(mid, c.isbn)]).get((mid, c.isbn))
            if j is None or self._stale(j, c, words.get(mid, [])):
                j = self.judge(user_id, c, mid, words.get(mid, []))
            c.judgment[mid] = j
        if j.get("relation") != "あり" or not j.get("evidence_id"):
            return None, j
        text = dict(c.desc_units).get(j["evidence_id"])
        if not text or len(text) > self.settings.evidence_max_chars:
            return None, j
        return {"id": j["evidence_id"], "text": text}, j

    @staticmethod
    def bib_part(c: Candidate, rels: dict, books: dict[str, BookIn | None]) -> dict | None:
        """②に使う書誌（内容紹介が使えないとき）。次の順に、値の取れる最初のもの:
          0. 2冊に共通する書誌（シリーズ → 著者 → 件名。経路の関係でなくても、2冊が同じノードを持てば使う）
          1. 選んだ経路で推薦する本が持つ書誌（観点の件名で見つけた本の件名。起点の本とは共通しない）
          2. 観点の検索語が推薦する本の書名・件名に入っていること（MATCHES）
          3. 2冊に共通する分類（NDC。ほとんどの小説が同じになるので最後）
        同じ順位では、選んだ経路の関係 → 種類の順 → ID の順。"""
        best = set(c.best.relations)
        anchor_keys = {(rel, key) for rel, _, key in c.best.seed_bib}
        ids = {r["relation_id"] for r in rels.values() if r["type"] in BIB_ORDER or r["type"] == "MATCHES"}
        for rel, _, key in book_bib(c.book):
            if (rel, key) in anchor_keys:
                ids.add(bib_rel_id(rel, c.isbn, key))
        opts = []
        for rid in ids:
            typ, rest = rid.split(":", 1)
            if typ == "MATCHES":
                isbn, tail = rest.split(":", 1)
                term, place = tail.rsplit(":", 1)
                if isbn != c.isbn or place not in MATCH_PHRASES or not term:
                    continue
                opts.append(((2, rid not in best, 0, rid), {"relation_id": rid, "type": typ, "value": term,
                                                             "shared": False,
                                                             "text": MATCH_PHRASES[place].format(v=term)}))
                continue
            isbn, key = rest.split(":", 1)
            if isbn != c.isbn:      # 起点・つながりの本の側の関係は、推薦する本についての事実ではない
                continue
            v = bib_value(books.get(isbn), typ, key)
            if not v:
                continue
            shared = (typ, key) in anchor_keys
            if shared:
                rank = 3 if typ == "CLASSIFIED_AS" else 0
            elif rid in best:
                rank = 1
            else:
                continue
            text = ("同じ" if shared else "") + BIB_PHRASES[typ].format(v=v)
            opts.append(((rank, rid not in best, BIB_ORDER.index(typ), rid),
                         {"relation_id": rid, "type": typ, "value": v, "shared": shared, "text": text}))
        return min(opts, key=lambda x: x[0])[1] if opts else None

    @staticmethod
    def _quote_of_facet(qs: list[dict], meaning_id: str, path) -> dict | None:
        """観点から探した本の①: 観点の根拠の発話の単位のうち、観点の言葉（見つけた検索語・件名 → ほかの検索語・件名）を
        含む最初の単位。言葉を含む単位がなければ、観点の根拠の発話の最初の単位。"""
        utts = set(path.facet_utterance_ids or [])
        units = [x for x in qs if x["meaning_id"] == meaning_id and (not utts or x["id"].split("#")[0] in utts)]
        if not units:
            return None
        for w in path.facet_words or []:
            nw = _norm(w)
            if len(nw) < 2:
                continue
            hit = next((x for x in units if nw in _norm(x["text"])), None)
            if hit:
                return hit
        return units[0] if utts else None

    @staticmethod
    def _quote_of_meaning(qs: list[dict], meaning_id: str, quote_text: str | None) -> dict | None:
        """その意味づけの quote_text と重なる単位（単位が quote_text を含むか、quote_text に含まれる）。"""
        qt = _norm(re.sub(r"[。、，,！？!?「」『』]", "", quote_text or ""))
        if len(qt) < 2:
            return None
        for x in qs:
            if x["meaning_id"] != meaning_id:
                continue
            u = _norm(re.sub(r"[。、，,！？!?「」『』]", "", x["text"]))
            if u and (qt in u or u in qt):
                return x
        return None

    def plan(self, user_id: str, c: Candidate, rels: dict, info: dict, words: dict, condition: str,
             anchor: BookIn | None, anchor_title: str) -> "ReasonPlan | Problem":
        """理由の部品をサーバーが決める（4.4.3）。①の引用: content なら第2段の判定の utterance_id。そうでなければ
        （または判定の文が引用の候補でなければ）起点の意味づけの quote_text と重なる単位、なければ
        その発話のうち min_quote_chars を満たす最初の単位。
        ②: 内容紹介の単位（判定が「あり」）> 共有する書誌。どちらかが作れなければ Problem（その本は入れ替える）。"""
        meanings = [r["relation_id"] for r in rels.values() if r["confirmed"] is True and r.get("basis") == "experience"]
        if condition != "baseline" and not meanings:
            return Problem("no_confirmed_meaning", "根拠に、確認済みで experience の意味づけの関係がありません")
        evidence, j = self.evidence(user_id, c, words, condition)
        bib = self.bib_part(c, rels, {c.isbn: c.book, **({anchor.isbn: anchor} if anchor else {})})
        if evidence:
            link = "content"
        elif bib:
            link = "bibliographic"
        else:
            return Problem("no_second_part", "②の根拠（判定が「あり」の内容紹介の単位も、共有する書誌も）がありません")
        p = ReasonPlan(link_type=link, grounding=[], anchor_title=anchor_title, book_title=c.book.title,
                       evidence=evidence if link == "content" else None, bib=bib if link == "bibliographic" else None)
        if condition != "baseline":
            qs = self.quotes(rels, info)
            main = c.best.meaning_id if c.best.meaning_id in meanings else meanings[0]
            q = None
            if link == "content" and j:
                q = next((x for x in qs if x["id"] == j.get("utterance_id") and x["meaning_id"] == main), None)
                if q:
                    p.quote_source = "judgment"
            if q is None and c.best.kind == "meaning" and c.best.meaning_id == main:
                # 観点から探した本は、その観点の言葉（見つけた検索語・件名から）を含む、観点の根拠の発話の単位を引用する
                q = self._quote_of_facet(qs, main, c.best)
                if q:
                    p.quote_source = "facet"
            if q is None:   # 取り出しで抜き出した言葉（quote_text）を含む単位を先に（同じ発話から複数の意味づけが出るため）
                q = self._quote_of_meaning(qs, main, (info.get(main) or {}).get("quote_text"))
                if q:
                    p.quote_source = "meaning_quote"
            if q is None:
                q = next((x for x in qs if x["meaning_id"] == main), None) or (qs[0] if qs else None)
                p.quote_source = "first_unit"
            if q is None:
                return Problem("no_quote", f"引用できる本人の言葉（{self.settings.min_quote_chars}〜"
                                           f"{self.settings.quote_max_chars}字の単位）がありません")
            p.quote = q
            p.grounding.append(q["meaning_id"])
        if link == "bibliographic":
            p.grounding.append(bib["relation_id"])
        return p

    @staticmethod
    def _names(cands: list[Candidate], c: Candidate, anchors: dict[str, BookIn | None]) -> set[str]:
        """理由に出てはいけない人名（ほかの候補と起点の本の著者で、この2冊の著者でない人）。"""
        allowed = {a.person.name for a in c.book.authors}
        anchor = anchors.get(c.best.anchor_isbn)
        if anchor:
            allowed |= {a.person.name for a in anchor.authors}
        names = {a.person.name for x in cands for a in x.book.authors}
        for b in anchors.values():
            if b:
                names |= {a.person.name for a in b.authors}
        return {n for n in names - allowed if n and len(_norm(n)) >= 2}

    def validate(self, out: ReasonOut, plan: ReasonPlan, condition: str, bad_names: set[str]) -> Problem | None:
        """4.4.4: LLM が書いたつなぎの言葉と位置の印の検証。部品（引用・内容紹介・書誌の値）はサーバーが決めた原文なので、
        言葉の検証はかけない（本人の引用に「きっと」や他の書名があっても落とさない）。"""
        s = self.settings
        frame = (out.reason_frame or "").strip()
        second = "{" + plan.second_slot + "}"
        other = "{bib}" if plan.second_slot == "evidence" else "{evidence}"
        if other in frame or frame.count("{book}") > 1 or (condition == "baseline" and "{quote}" in frame):
            return Problem("slot_invalid", "使えない位置の印があります")
        if re.search(r"\{[^{}]*\}", SLOT_RE.sub("", frame)):
            return Problem("slot_invalid", "知らない位置の印があります")
        need = ["{anchor}", second] + ([] if condition == "baseline" else ["{quote}"])
        for slot in need:
            if frame.count(slot) != 1:
                return Problem("slot_missing", f"{slot} を1回だけ使っていません")
        if condition != "baseline" and frame.index("{quote}") > frame.index(second):
            return Problem("slot_order", "①（{quote}）が②より後にあります")
        written = SLOT_RE.sub("", frame).strip()
        if not written:
            return Problem("reason_empty", "つなぎの言葉がありません")
        tail = frame[frame.index(second) + len(second):].strip()
        if len(tail) > s.frame_tail_max_chars:
            return Problem("not_ending_with_basis", f"②のあとに{len(tail)}字あります（理由は②の根拠で終える）")
        if any(w in written for w in PUSHY):
            return Problem("pushy", "売り込み・評価の言葉を使っています")
        if re.search(r"[『』「」]", written):
            return Problem("unknown_title_or_name", "つなぎの言葉に書名や引用を書いています")
        for n in bad_names:
            if _norm(n) in _norm(written):
                return Problem("unknown_title_or_name", f"2冊の著者でない人名があります: {n}")
        if len(written) > s.connector_max_chars:
            return Problem("connector_too_long", f"つなぎの言葉が{len(written)}字あります（{s.connector_max_chars}字まで）")
        return None

    def write_reason(self, user_id: str, c: Candidate, cands: list[Candidate], info: dict, words: dict,
                     condition: str, anchors: dict, rounds: list) -> tuple[dict | None, list[dict]]:
        """1冊の理由を作る。部品はサーバーが決め、LLM にはつなぎを書かせる（最大 llm_retries 回書き直させる）。
        それでも通らなければテンプレートの理由にする（reason_source = template）。部品が作れない本だけ None を返す。"""
        s = self.settings
        rels = self.relations(c, info, condition)
        anchor = anchors.get(c.best.anchor_isbn)
        anchor_title = c.best.anchor_title or (anchor.title if anchor else "")
        plan = self.plan(user_id, c, rels, info, words, condition, anchor, anchor_title)
        if isinstance(plan, Problem):
            rounds.append({"isbn": c.isbn, "attempt": 0, "result": "discarded", "check": plan.check,
                           "problem": plan.message})
            return None, [{"book_id": c.isbn, "check": plan.check, "problem": plan.message}]
        bad_names = self._names(cands, c, anchors)
        vals = plan.values()
        payload = {"anchor": vals["anchor"].strip("『』"), "book": vals["book"].strip("『』"),
                   "quote": plan.quote["text"] if plan.quote else None,
                   "second": {"kind": plan.second_slot, "text": vals.get(plan.second_slot)}}
        if condition == "baseline":
            payload.pop("quote")
            rules = REASON_RULES_BASELINE.format(max_chars=s.reason_max_chars)
        else:
            rules = REASON_RULES.format(max_chars=s.reason_max_chars, second_slot=plan.second_slot,
                                        example=REASON_TEMPLATES[plan.link_type])
        problems: list[dict] = []
        first = {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}
        msgs = [first]
        base = {"link_type": plan.link_type, "grounding": plan.grounding, "quote_source": plan.quote_source}
        for attempt in range(s.llm_retries + 1):
            entry = {"isbn": c.isbn, "attempt": attempt + 1, **base}
            rounds.append(entry)
            try:
                out = call_json(self.llm, [rules], msgs, ReasonOut, json_schema=REASON_SCHEMA, max_tokens=400, retries=1)
            except LLMOutputError as e:
                entry.update(result="discarded", check="json_invalid", problem=str(e)[:300])
                problems.append({"book_id": c.isbn, "check": "json_invalid", "problem": str(e)[:300]})
                continue
            entry["output"] = out.model_dump()
            problem = self.validate(out, plan, condition, bad_names)
            if problem:
                entry.update(result="discarded", check=problem.check, problem=problem.message)
                problems.append({"book_id": c.isbn, "check": problem.check, "problem": problem.message})
                msgs = [first, {"role": "assistant", "content": out.model_dump_json()},
                        {"role": "user", "content": f"（決まりに合いませんでした: {problem.message}。"
                                                    "同じ本について、決まりに合うつなぎを書き直してください）"}]
                continue
            entry.update(result="accepted", assembled=plan.fill(out.reason_frame))
            return self._reason_result(plan, out.reason_frame, "llm"), problems
        # 書き直しても通らなければ、テンプレートに原文を差し込んだだけの理由にする（4.4.5）
        frame = REASON_TEMPLATES["baseline" if condition == "baseline" else plan.link_type]
        rounds.append({"isbn": c.isbn, "attempt": "template", **base, "result": "template",
                       "assembled": plan.fill(frame)})
        return self._reason_result(plan, frame, "template"), problems

    @staticmethod
    def _reason_result(plan: "ReasonPlan", frame: str, source: str) -> dict:
        vals = plan.values()
        return {"plan": plan, "frame": frame, "assembled": plan.fill(frame), "reason_source": source,
                "link_type": plan.link_type, "grounding": plan.grounding,
                "quote_id": plan.quote["id"] if plan.quote else None,
                "quoted": vals["quote"].strip("「」") if plan.quote else None,
                "evidence_id": plan.evidence["id"] if plan.evidence else None,
                "evidence_text": vals.get("evidence") if plan.evidence else None}

    # ---------------------------------------------------------------- まとめ
    @staticmethod
    def _cand_trace(c: Candidate, rank: int, picked: set[str], skipped: dict) -> dict:
        return {"rank": rank, "isbn": c.isbn, "title": c.book.title, "authors": [a.person.name for a in c.book.authors],
                "ndc": c.ndc, "relevance": round(c.relevance, 4), "mmr": c.mmr,
                "terms": c.best.terms, "normalized": c.best.normalized,
                "missing": [n for n, v in c.best.terms.items() if v is None], "imputed": c.best.imputed,
                "anchor_isbn": c.best.anchor_isbn, "picked": c.isbn in picked, "skipped": skipped.get(c.isbn),
                "has_description": bool(c.description),
                "paths": [{**p.as_dict(), "via": f"{p.via[0]}:{p.via[1]}"} for p in c.paths]}

    def sensitivity(self, cands: list[Candidate], order: list[Candidate], condition: str = "proposed") -> dict:
        """重みの感度分析（4.8）: ①等しい重み ②以前の手で決めた重み ③RRF ④欠損を平均から除く（以前のやり方）の上位と
        選ばれる3冊、①との Jaccard と Kendall τ。テーマの網羅を使うときは、選ばれる3冊も網羅で選び、
        網羅を外したとき（MMR だけ）の3冊も残す。②〜④にも意味の道の優先（priority）を同じように効かせ、重みの違いだけを比べる。
        意味の道の優先を外したときの3冊も残す（no_meaning_priority）。"""
        s = self.settings
        n = s.trace_top_n
        big = 10.0   # 優先は、どの得点の差よりも大きく効かせる（意味の道の候補を必ず先に）

        def legacy(c):
            t = c.best.normalized
            return s.w1 * t.get("strength", 0) + s.w2 * t.get("closeness", 0) + s.w4 * t.get("fit", 0)

        ranks: dict[str, dict[str, int]] = {}
        for name in ("strength", "closeness", "fit"):
            have = sorted((c for c in cands if c.best.terms.get(name) is not None),
                          key=lambda c: (-c.best.terms[name], c.isbn))
            ranks[name] = {c.isbn: i for i, c in enumerate(have, start=1)}

        def rrf(c):
            return sum(1 / (60 + r[c.isbn]) for r in ranks.values() if c.isbn in r)

        equal_top = [c.isbn for c in sorted(cands, key=lambda c: (-c.order_value, c.isbn))][:n]
        covered = self._coverage(cands, condition, record=False) is not None

        def pick_with(value=None, penalty=None):
            if covered:
                return [c.isbn for c in self._coverage(cands, condition, value=value, penalty=penalty,
                                                        record=False).plan()]
            if value is None:
                return [c.isbn for c in order[:s.pick]]
            return [c.isbn for c in self.select(cands, value=value, penalty=penalty, record=False)[0][:s.pick]]

        equal_pick = pick_with()
        out = {"equal": {"top": equal_top, "picked": equal_pick}}
        if covered:
            plain = [c.isbn for c in order[:s.pick]]
            out["no_theme_coverage"] = {"picked": plain, "jaccard_picked": jaccard(plain, equal_pick)}
        def dropped(c):
            return c.best.relevance_dropped

        if any(c.priority for c in cands):
            raw = pick_with(lambda c: c.relevance)
            out["no_meaning_priority"] = {"picked": raw, "jaccard_picked": jaccard(raw, equal_pick)}

        def prioritized(fn):
            return lambda c: fn(c) + big * c.priority

        for name, fn, pen in (("legacy", prioritized(legacy), s.w3), ("rrf", prioritized(rrf), 0.0),
                              ("missing_dropped", prioritized(dropped), None)):
            top = [c.isbn for c in sorted(cands, key=lambda c: (-fn(c), c.isbn))][:n]
            picked = pick_with(fn, pen)
            out[name] = {"top": top, "picked": picked, "jaccard_top": jaccard(top, equal_top),
                         "kendall_tau_top": kendall_tau(equal_top, top), "jaccard_picked": jaccard(picked, equal_pick)}
        return out

    def prefetch(self, user_id: str) -> int:
        """観点を作り終えた直後に裏で呼ぶ: 段階A と、内容紹介・照合の第1段・第2段まで済ませておく（結果は使い回す）。"""
        try:
            ex = self.repo.recommend_exclusions(user_id)
            condition = ex.get("condition") or "proposed"
            rows = self.seed_rows(user_id) if condition != "baseline" else None
            cands = self.generate_candidates(user_id, condition, ex, rows=rows)
            if condition != "baseline":
                self.describe(cands)
                words = self.words({r["meaning_id"]: r for r in rows})
                self.stage1(cands, words, condition)
                self.match(user_id, cands, words, condition)
            return len(cands)
        except Exception as e:  # noqa: BLE001
            logger.info("先回りの検索をしませんでした %s: %s", user_id, e)
            return 0

    def _anchor_books(self, isbns: set[str]) -> dict[str, BookIn | None]:
        out: dict[str, BookIn | None] = {}
        for a in isbns:
            out[a] = None
            try:
                d = self.repo.get_book_detail(a)
                if d is not None:
                    out[a] = BookIn(isbn=a, title=d.title or a, authors=[
                        {"person": {"name": x.name}, "order": i} for i, x in enumerate(d.creators)
                        if x.role == "author"])
            except Exception:  # noqa: BLE001
                pass
        return out

    def recommend(self, user_id: str, progress=None, *, condition: str | None = None, shown: bool = True,
                  batch_id: str | None = None, session_id: str | None = None,
                  seed_isbns: set[str] | None = None, waited: dict | None = None) -> list[dict]:
        """段階A〜C を通し、検証を通った推薦を知識グラフに記録して返す（配置は呼び出し側）。
        うまくいかなかったときも含め、1回ごとの記録（RecommendationRun）を残す。"""
        run_id = str(uuid.uuid4())
        s = self.settings
        trace: dict = {"settings": asdict(s), "labels": {}}
        status, error, saved = "ok", None, []
        rejections: list[dict] = []
        timings: dict[str, float] = {}
        trace["timings"] = timings   # 段階ごとの秒数（遅いところを見つけるため）
        if waited is not None:       # 推薦の前に、裏の観点の生成と先回りを待った秒数（total には入れない）
            trace["background_wait"] = waited
        clock = [time.monotonic()]

        def lap(name):
            now = time.monotonic()
            timings[name] = round(now - clock[0], 2)
            clock[0] = now

        try:
            ex = self.repo.recommend_exclusions(user_id, ignore_batch=batch_id)
            condition = condition or ex.get("condition") or "proposed"
            trace["condition"], trace["shown"] = condition, shown
            rows = self.seed_rows(user_id) if condition != "baseline" else []
            found = self.generate_candidates(user_id, condition, ex, trace=trace, progress=progress,
                                             seed_isbns=seed_isbns, rows=rows if condition != "baseline" else None)
            lap("search")
            self._progress(progress, 62, 70, f"見つかった{len(found)}冊の内容紹介を読み、あなたの言葉と照らし合わせています")
            anchor_isbns = {p.anchor_isbn for c in found for p in c.paths} if condition == "baseline" else None
            desc = self.describe(found, anchor_isbns)
            words = self.words({r["meaning_id"]: r for r in rows})
            lap("describe")
            self.stage1(found, words, condition, {a: desc.get(a) for a in (anchor_isbns or [])})
            lap("embed")
            kept = self.match(user_id, found, words, condition, trace)
            lap("judge")
            if not kept:
                raise RecommendError("起点の本とつながる、まだ持っていない本が見つかりませんでした")
            cands = self.score(kept, condition)
            order, skipped = self.select(cands)
            picked = {c.isbn for c in order[:s.pick]}
            trace["ranked"] = [self._cand_trace(c, i, picked, skipped)
                               for i, c in enumerate(cands[:s.trace_top_n], start=1)]
            trace["mmr_order"] = [c.isbn for c in order]
            trace["sensitivity"] = self.sensitivity(cands, order, condition)
            for c in cands:
                for a in c.book.authors:
                    trace["labels"].setdefault(f"Person:{a.person.ndl_auth_id or fallback_key('name', a.person.name)}",
                                               a.person.name)
            info = self.meaning_info(sorted({m for c in order for p in c.paths for m in p.meaning_ids}))
            trace["meanings"] = info
            anchors = self._anchor_books({c.best.anchor_isbn for c in order})
            self._progress(progress, 70, 92, "選んだ本について、あなたの言葉で理由を書いています")
            rounds: list = []
            trace["rounds"] = rounds
            chosen: list[tuple[Candidate, dict]] = []
            replacements = 0

            def reason(c):
                rr: list = []
                result, problems = self.write_reason(user_id, c, cands, info, words, condition, anchors, rr)
                return result, problems, rr

            covers: dict[str, str | None] = {}

            def has_cover(c) -> bool:
                if self.cover is None:
                    return True
                if c.isbn not in covers:
                    try:
                        covers[c.isbn] = self.cover(c.isbn)
                    except Exception as e:  # noqa: BLE001
                        logger.info("表紙を取れませんでした %s: %s", c.isbn, e)
                        covers[c.isbn] = None
                return bool(covers[c.isbn])

            # 表紙は MMR の順の上のほうから同時に確かめておく（表紙を取れない本は推薦しない）
            if self.cover is not None:
                _pmap(has_cover, order[:s.pick + s.max_replacements], max(s.parallel_llm, 1))
            cov = self._coverage(cands, condition)
            trace["theme_coverage"] = ("not_applicable" if condition == "baseline" else "off" if not s.theme_coverage
                                       else "on" if cov else "no_themes")
            # 全部通ったときに選ばれる本（理由は本ごとに独立）を先に同時に書かせる。落ちた本の入れ替えは下で順に
            first: list[Candidate] = []
            if cov:
                first = [c for c in self._coverage(cands, condition, record=False).plan() if has_cover(c)]
            else:
                for c in order:
                    if len(first) >= s.pick:
                        break
                    if not self._blocked(c, first) and has_cover(c):
                        first.append(c)
            ready = dict(zip((c.isbn for c in first), _pmap(reason, first, s.parallel_llm)))                 if s.parallel_llm > 1 else {}
            def candidates():
                """理由を書かせる順。網羅なしは MMR の順、網羅ありは枠のあるテーマから1冊ずつ（落ちた本は飛ばす）。"""
                if not cov:
                    yield from order
                    return
                while len(chosen) < s.pick:
                    c = cov.next([x for x, _ in chosen], dropped)
                    if c is None:
                        return
                    yield c

            dropped: set[str] = set()
            for c in candidates():
                if len(chosen) >= s.pick:
                    break
                if self._blocked(c, [x for x, _ in chosen]):
                    continue
                if not has_cover(c):
                    rounds.append({"isbn": c.isbn, "result": "no_cover"})
                    dropped.add(c.isbn)
                    continue
                result, problems, rr = ready.get(c.isbn) or reason(c)
                rounds += rr
                rejections += problems
                if result is None:
                    rounds.append({"isbn": c.isbn, "result": "replaced"})
                    dropped.add(c.isbn)
                    replacements += 1
                    if replacements > s.max_replacements:
                        break
                    continue
                chosen.append((c, result))
            if cov:
                trace["allocation"] = cov.summary([x for x, _ in chosen])
            lap("reason")
            self._progress(progress, 92, 96, "本棚に置く準備をしています")
            saved = self._save(user_id, condition, chosen, shown=shown, batch_id=batch_id, exclusions=ex)
            for r in saved:
                r["cover"] = covers.get(r["isbn"])
            trace["chosen"] = [{k: v for k, v in r.items() if k != "book"} for r in saved]
            if not saved:
                status = "none_valid"
            return saved
        except RecommendError as e:
            status, error = ("no_seeds" if not trace.get("seeds") else "no_candidates"), str(e)
            raise
        except LLMOutputError as e:
            status, error = "llm_error", str(e)[:500]
            raise
        except Exception as e:
            status, error = "error", str(e)[:500]
            raise
        finally:
            timings["total"] = round(sum(v for k, v in timings.items() if k != "total") + time.monotonic() - clock[0], 2)
            logger.info("推薦 %s %s: %s", condition, user_id, timings)
            try:
                self.repo.save_recommendation_run(
                    user_id, run_id, condition=condition, status=status, error=error,
                    trace_json=json.dumps(trace, ensure_ascii=False, default=str),
                    recommendation_ids=[r["id"] for r in saved], at=self.now(), shown=shown, batch_id=batch_id,
                    session_id=session_id)
            except Exception as e:  # noqa: BLE001
                logger.warning("推薦の記録を残せませんでした: %s", e)
            try:
                self.repo.record_rejections(user_id, run_id, condition, rejections, at=self.now())
            except Exception as e:  # noqa: BLE001
                logger.warning("捨てた推薦の記録を残せませんでした: %s", e)

    def _save(self, user_id: str, condition: str, chosen: list[tuple[Candidate, dict]], *,
              shown: bool = True, batch_id: str | None = None, exclusions: dict | None = None) -> list[dict]:
        saved = []
        ex = exclusions or {}
        owned = self.repo.owned_profiles(user_id) if chosen else []
        for rank, (c, r) in enumerate(chosen, start=1):
            self.repo.upsert_book(c.book)
            if c.description:
                self.repo.copy_description_to_book(c.isbn, c.description)
            via = []
            for p in c.paths:
                if p.anchor_isbn != c.best.anchor_isbn:
                    continue
                if p.via[0] in ("Subject", "Person", "NDC", "Series", "Term"):
                    via.append(ViaNode(label=p.via[0], key=p.via[1]))
                if p.facet_id:
                    via.append(ViaNode(label="Facet", key=p.facet_id))
            via = list({(v.label, v.key): v for v in via}.values())
            meaning_ids = [x for x in r["grounding"] if ":" not in x]
            # 欠損を中央値で補った項は imputed: true で残す（4.4.1）
            term_values = json.dumps({"terms": c.best.terms, "normalized": c.best.normalized,
                                      "imputed": {n: True for n in c.best.imputed}}, ensure_ascii=False)
            fav = c.best.anchor_favorite if condition != "baseline" else None
            note = favorite_note(fav, c.best.anchor_title) if fav else None
            if fav:   # 好きな順の意味づけも根拠につなぐ（理由のそばに出す一文の根拠。4.4.3）
                meaning_ids = list(dict.fromkeys(meaning_ids + [fav["meaning_id"]]))
            # 理由とは別の欄（4.4.6）: 探し方の説明と、本の位置づけ（入門・ステップアップ・続き）。どちらもサーバーが作る
            mlabel = None
            if c.best.meaning_id:
                try:
                    bm = self.repo.get_meaning(c.best.meaning_id)
                    mlabel = bm.theme_label or bm.reason_text
                except Exception:  # noqa: BLE001
                    mlabel = None
            snote = search_note(c.best, mlabel)
            role = book_role(c, owned, ex.get("owned_series") or [], [t for t in ex.get("owned_titles") or [] if t])
            rec = self.repo.save_recommendation(RecommendationIn(
                user_id=user_id, isbn=c.isbn, rank=rank, score=round(c.relevance, 4), reason_text=r["assembled"],
                quoted_text=r["quoted"] if condition != "baseline" else None, anchor_isbn=c.best.anchor_isbn,
                meaning_ids=meaning_ids, grounding_relation_ids=r["grounding"], via=via,
                paths_json=json.dumps([p.as_dict() for p in c.paths], ensure_ascii=False),
                link_type=r["link_type"], evidence_text=r["evidence_text"], condition=condition, shown=shown,
                batch_id=batch_id, relevance=round(c.relevance, 4), term_values=term_values,
                mmr_score=c.mmr, quote_id=r["quote_id"], evidence_id=r["evidence_id"],
                reason_source=r["reason_source"], reason_frame=r["frame"],
                theme_key=c.best.theme_key, favorite_note=note, favorite_rank=fav["rank"] if fav else None,
                favorite_of=fav["of"] if fav else None, search_note=snote,
                role_type=role["type"] if role else None, role_note=role["text"] if role else None,
                role_evidence_id=role.get("evidence_id") if role else None))
            basis = [n.split(":", 1)[1] for n in c.best.nodes[:-1] if n.startswith("Book:")]
            saved.append({"id": rec.id, "isbn": c.isbn, "title": c.book.title, "reason_text": rec.reason_text,
                          "quoted_text": rec.quoted_text, "anchor_isbn": c.best.anchor_isbn, "rank": rank,
                          "score": rec.score, "grounding": r["grounding"], "book": c.book,
                          "link_type": r["link_type"], "evidence_text": r["evidence_text"],
                          "description": c.description, "quote_id": r["quote_id"],
                          "evidence_id": r["evidence_id"], "reason_source": r["reason_source"],
                          "theme_key": c.best.theme_key, "favorite_note": note, "search_note": snote,
                          "role_type": role["type"] if role else None, "role_note": role["text"] if role else None,
                          "basis_isbns": list(dict.fromkeys([c.best.anchor_isbn] + basis))})
        return saved
