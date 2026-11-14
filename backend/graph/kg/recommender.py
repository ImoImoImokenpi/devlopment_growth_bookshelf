"""推薦（確定スキーマの知識グラフ）。設計書 第5章 5.4。

段階A 候補生成（generate_candidates）
  起点は必ず意味づけ層（確認済み・有効・肯定の Meaning と、確認済みの本）。
    テーマ: [User -value-> ] Theme <-evocation/group- 手持ちの Book -(WRITTEN_BY|HAS_SUBJECT|CLASSIFIED_AS)-> 書誌ノード
    つながり: connection の2冊が共通して持つ書誌ノード
    テーマの言葉: [User -value-> ] Theme <-evocation/group- 手持ちの Book、Theme の言葉（漢字・カタカナの語）を
                  書名に含む本（起点の本と同じ分類の中）。小説には件名がないので、著者以外のつながりはここから出る
  その書誌ノードを持つ未所持の本を NDL から探す（ndl.search_books）。著者・件名・テーマの言葉を交互に探し、
  1人の著者から残す候補は max_per_author 冊まで。著者・件名を先に探し、分類（NDC）は
  候補が ndc_only_when_fewer_than 冊に満たないときだけ探す（分類は広く当たり、NDL は書名順に返すため）。候補はそこに至った経路をすべて持つ。
  所持したことのある本・「いらない」と答えた本・仮置き中の本・手持ちと同じ書名の本は除く。
  baseline の利用者は、意味づけを使わず手持ちの本の書誌ノードだけを起点にする（実験条件）。

段階B 得点づけ（score_candidates）
  score = w1×意味づけの強さ + w2×書誌的な近さ − w3×重複ペナルティ（config/recommend.json）
    意味づけの強さ: 同じテーマを表す確認済みの意味づけの確信度を合わせたもの（value があれば value_bonus を足す）
                    × 0.5^(最後に語られてからの日数 / half_life_days)
    書誌的な近さ: 経路長の逆数（3本で1）と、起点の本と重なる書誌ノードの数（3つで1）の平均
    重複ペナルティ: すでに上にある本との似かたの最大値（同じ著者 1、同じ NDC だけ 0.5。MMR のように1冊ずつ選ぶ）
  上位10件に同じ著者は max_same_author_top10 冊まで。上位 top_n 件を段階Cに渡す。

段階C 再ランキングと理由（choose）
  候補と、経路上の関係（関係 ID・種類・理由・根拠の発話）を部分グラフの JSON にして LLM に渡し、3冊を選ばせる。
  検証（通らない推薦は捨て、残りの候補から選び直させて補う）:
    - book_id が候補にあり、anchor_book_id がその候補の経路の起点であること
    - 根拠の関係 ID がその候補の部分グラフにあり、confirmed=true（確認済みの意味づけ）であること
      （baseline は書誌の関係だけ。意味づけは使わない）
    - 理由の「」の中の言葉が、根拠にした関係のもとの発話にそのまま含まれること（baseline は「」を使わない）
    - 理由に起点の本の書名があり、80字以内で、売り込みの言葉を使っていないこと
  根拠のない理由は、決して保存も表示もしない。

関係 ID: 意味づけの関係は Meaning の id。書誌の関係は「種類:ISBN:キー」（例 "WRITTEN_BY:9784…:00104237"）。

推薦の記録（RecommendationRun）: 1回の推薦ごとに、起点の書誌ノード・除いた本の数・上位の候補と得点の内訳・
LLM の提案と検証の結果を trace（JSON）に残す。研究者用の画面（/research/recommendations）がこれを読む。
"""
from __future__ import annotations

import json
import logging
import math
import re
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
MEANING_REL = {"value": "VALUES", "evocation": "EVOKES", "group": "GROUPED_AS", "connection": "CONNECTED_BECAUSE"}
PUSHY = ("きっと", "気に入", "間違いな", "必ず", "ぜひ", "絶対")


def _val(x) -> str:
    return x.value if hasattr(x, "value") else str(x)


def bib_rel_id(rel: str, isbn: str, key: str) -> str:
    return f"{rel}:{isbn}:{key}"


# テーマの言葉として使わない、どのテーマにも出てくる言葉
WORD_STOP = {"時期", "時代", "気持", "気持ち", "テーマ", "作品", "感じ", "雰囲気", "印象", "内容", "自分", "一冊",
             "本棚", "思い出", "好み", "関係", "系統", "ジャンル", "シリーズ"}


def theme_words(label: str | None, limit: int = 2) -> list[str]:
    """テーマのラベルから、本を探す言葉（漢字・カタカナが2文字以上続くまとまり）を取り出す。
    「青春の群青劇」→ ["青春", "群青劇"]、「お気に入り度が低いミステリー」→ ["ミステリー"]。"""
    text = unicodedata.normalize("NFKC", label or "")
    words = re.findall(r"[\u4e00-\u9fff々]{2,}|[\u30a0-\u30ffー]{2,}", text)
    out = []
    for w in words:
        if w not in WORD_STOP and w not in out:
            out.append(w)
    return out[:limit]


def word_rel_id(theme_id: str, word: str) -> str:
    return f"HAS_WORD:{theme_id}:{word}"


def _norm(text: str | None) -> str:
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


def _has_word(book: BookIn, word: str) -> bool:
    """候補の書名・件名に、テーマの言葉がそのまま含まれるか（検索に当たっただけでは経路にしない）。"""
    w = _norm(word)
    return bool(w) and (w in _norm(book.title) or any(w in _norm(s.label) for s in book.subjects))


def _has_node(bib: set[tuple[str, str, str]], label: str, key: str) -> bool:
    if label == "NDC":
        return any(lab == "NDC" and (k == key or k.startswith(key)) for _, lab, k in bib)
    return any(lab == label and k == key for _, lab, k in bib)


# ============================================================ データの形
@dataclass
class SeedPath:
    """起点の手持ちの本から書誌ノードまでの経路（候補の本はまだ付いていない）。"""
    anchor_isbn: str
    anchor_title: str
    nodes: list[str]
    relations: list[str]          # 関係 ID（候補の本への最後の関係は含まない）
    meaning_ids: list[str]
    strength: float
    label: str                    # 書誌ノードのラベル（Person / Subject / NDC）
    key: str
    value: str                    # 検索に使う値（名前・件名・分類記号）
    rel: str                      # 書誌ノードへの関係の種類
    seed_bib: set[tuple[str, str, str]] = field(default_factory=set)
    ndc_filter: str | None = None # テーマの言葉で探すときに絞る分類（起点の本の NDC の上3桁）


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

    @property
    def length(self) -> int:
        return len(self.relations)

    def as_dict(self) -> dict:
        return {"nodes": self.nodes, "relations": self.relations, "anchor_isbn": self.anchor_isbn,
                "meaning_ids": self.meaning_ids, "strength": round(self.strength, 4), "overlap": self.overlap}


@dataclass
class ScoredCandidate:
    book: BookIn
    paths: list[CandidatePath]
    base: float = 0.0             # w1×強さ + w2×近さ（いちばんよい経路）
    strength: float = 0.0
    closeness: float = 0.0
    penalty: float = 0.0
    score: float = 0.0

    @property
    def isbn(self) -> str:
        return self.book.isbn

    @property
    def author_keys(self) -> set[str]:
        return {a.person.ndl_auth_id or fallback_key("name", a.person.name) for a in self.book.authors}

    @property
    def ndc(self) -> str | None:
        return self.book.ndc.code if self.book.ndc else None


# ============================================================ 段階C の LLM の出力
class RecOut(BaseModel):
    book_id: str
    anchor_book_id: str
    reason: str
    grounding_relation_ids: list[str]
    quoted_text: str | None = None


class RecsOut(BaseModel):
    recommendations: list[RecOut]


# Claude の構造化出力の決まり: object にはすべて additionalProperties: false、項目はすべて required
# （tests/kg/test_llm_schemas.py で検査する）。baseline は quoted_text を空文字にする
RECS_SCHEMA = {
    "type": "object",
    "properties": {"recommendations": {"type": "array", "items": {
        "type": "object",
        "properties": {"book_id": {"type": "string"}, "anchor_book_id": {"type": "string"},
                       "reason": {"type": "string"}, "grounding_relation_ids": {"type": "array", "items": {"type": "string"}},
                       "quoted_text": {"type": "string"}},
        "required": ["book_id", "anchor_book_id", "reason", "grounding_relation_ids", "quoted_text"],
        "additionalProperties": False,
    }}},
    "required": ["recommendations"],
    "additionalProperties": False,
}

# 設計書 5.4（proposed）
RERANK_RULES = """あなたは、利用者が納得できる本の推薦を選び、その理由を書く役割です。
推薦の目的は本を売り込むことではなく、利用者がその本を自分に合うか判断できるようにすることです。

# 入力
- 候補：candidates（最大20件。book_id、書名、著者、件名、得点）
- 各候補の部分グラフ：subgraphs（経路上の関係。各関係に relation_id、種類、reason、根拠の発話本文）

# ルール
- {pick}冊を選ぶ。同じ著者や同じテーマばかりにならないようにする。
- 理由は、部分グラフにある関係だけを根拠にする。入力にない事実や、本の内容についての一般的な知識を理由に使わない。
- 理由には、起点になった手持ちの本の書名と、利用者の発話からの短い引用（「」で囲む）を必ず含める。
  引用は発話本文にある言葉をそのまま使う。
- 理由は{max_chars}字以内。形の例：
  「『A』を「転職を考えていたときの支え」と話していました。この本もキャリアの転機を扱っています。」
- 「きっと気に入ります」のような断定や売り込みの表現を使わない。
- 根拠にできる関係がない候補は選ばない。
- anchor_book_id には、本棚でその隣に置く手持ちの本（経路の起点）を入れる。
- grounding_relation_ids には、理由の根拠にした意味づけの関係（confirmed が true のもの）の relation_id を入れる。
- quoted_text には、理由の「」の中に入れた言葉をそのまま入れる。

# 出力（JSONのみ）
{{"recommendations": [
  {{"book_id": "...", "anchor_book_id": "...", "reason": "...",
   "grounding_relation_ids": ["..."], "quoted_text": "引用した言葉"}}
]}}"""

# baseline: 書誌だけを根拠にする（意味づけ・発話は渡さない）
RERANK_RULES_BASELINE = """あなたは、本の推薦を選び、その理由を書く役割です。
推薦の目的は本を売り込むことではなく、利用者がその本を自分に合うか判断できるようにすることです。

# 入力
- 候補：candidates（最大20件。book_id、書名、著者、件名、得点）
- 各候補の部分グラフ：subgraphs（経路上の書誌の関係。各関係に relation_id、種類）

# ルール
- {pick}冊を選ぶ。同じ著者や同じ分類ばかりにならないようにする。
- 理由は、部分グラフにある書誌の関係（同じ著者・同じ件名・同じ分類）だけを根拠にする。
  入力にない事実や、本の内容についての一般的な知識を理由に使わない。
- 理由には、起点になった手持ちの本の書名（『』で囲む）を必ず含める。「」は使わない。
- 理由は{max_chars}字以内。形の例：「『A』と同じ著者の本です。」
- 「きっと気に入ります」のような断定や売り込みの表現を使わない。
- anchor_book_id には、本棚でその隣に置く手持ちの本（経路の起点）を入れる。
- grounding_relation_ids には、理由の根拠にした関係の relation_id を入れる。

# 出力（JSONのみ）
{{"recommendations": [
  {{"book_id": "...", "anchor_book_id": "...", "reason": "...", "grounding_relation_ids": ["..."], "quoted_text": ""}}
]}}"""


class RecommendError(RuntimeError):
    """推薦を作れなかった（起点がない・候補がない）。message は画面に出せる文。"""


# ============================================================ 本体
class Recommender:
    def __init__(self, repo, llm, searcher: Callable[[str, str, int], list[BookIn]] | None = None,
                 settings: RecommendSettings | None = None, now: Callable[[], datetime] | None = None):
        if searcher is None:
            from .ndl import search_books
            searcher = search_books
        self.repo = repo
        self.llm = llm
        self.search = searcher
        self.settings = settings or load_recommend_settings()
        self.now = now or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _progress(progress, pct: float, nxt: float, label: str, **extra) -> None:
        """画面の「本を探し中」の札へ進み具合を知らせる（progress は (pct, next, label, **extra) を受け取る関数）。"""
        if progress:
            try:
                progress(pct, nxt, label, **extra)
            except Exception as e:  # noqa: BLE001 - 進み具合が出せなくても推薦は続ける
                logger.info("進み具合を知らせられませんでした: %s", e)

    # ---------------------------------------------------------------- 段階A
    def _decay(self, last: datetime | None) -> float:
        if last is None:
            return 1.0
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        days = max(0.0, (self.now() - last).total_seconds() / 86400)
        return 0.5 ** (days / max(1e-9, self.settings.half_life_days))

    def _theme_strength(self, meanings: list[dict]) -> tuple[float, dict | None]:
        """同じテーマを表す確認済みの意味づけ → (強さ, いちばん確信度の高い value)。"""
        if not meanings:
            return 0.0, None
        raw = 1.0 - math.prod(1.0 - min(0.999, float(m["confidence"] or 0)) for m in meanings)
        values = sorted((m for m in meanings if m["kind"] == "value"), key=lambda m: -float(m["confidence"] or 0))
        if values:
            raw = min(1.0, raw + self.settings.value_bonus)
        last = max((m["last_said"] for m in meanings if m.get("last_said")), default=None)
        return raw * self._decay(last), (values[0] if values else None)

    def seed_paths(self, user_id: str, condition: str, labels: dict | None = None) -> list[SeedPath]:
        """labels を渡せば、経路のノードの表示名（テーマ・本・書誌ノード）を入れる。"""
        labels = {} if labels is None else labels
        if condition == "baseline":
            out = self._baseline_seeds(user_id)
            self._fill_labels(out, labels)
            return out
        rows = self.repo.recommend_meaning_seeds(user_id)
        # テーマごとの強さ
        by_theme: dict[str, dict[str, dict]] = {}
        theme_label: dict[str, str] = {}
        for r in rows:
            for t in r["themes"]:
                theme_label[t["id"]] = t["label"]
            for m in r["theme_meanings"]:
                by_theme.setdefault(m["theme_id"], {})[m["id"]] = m
        theme_info = {tid: self._theme_strength(list(ms.values())) for tid, ms in by_theme.items()}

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
                strength = float(r["confidence"] or 0) * self._decay(r["last_said"])
                prefix_nodes, prefix_rels, meaning_ids = [f"Book:{r['isbn']}"], [r["meaning_id"]], [r["meaning_id"]]
            for b in r["bib"]:
                out.append(SeedPath(
                    anchor_isbn=r["isbn"], anchor_title=r["title"] or "",
                    nodes=prefix_nodes + [f"{b['label']}:{b['key']}"],
                    relations=prefix_rels + [bib_rel_id(b["rel"], r["isbn"], b["key"])],
                    meaning_ids=meaning_ids, strength=strength, label=b["label"], key=b["key"],
                    value=b["value"], rel=b["rel"], seed_bib=bib))
            # テーマの言葉: 手持ちの本 -意味づけ- テーマ -言葉- （書名にその言葉を含む候補）。起点の本と同じ分類の中で探す
            if best and best[0][0] > 0:
                ndc3 = next((k[:3] for rel, lab, k in bib if lab == "NDC"), None)
                for w in theme_words(theme["label"], self.settings.theme_words_per_theme):
                    key = f"{w}@{ndc3 or ''}"
                    labels[f"Word:{key}"] = f"「{w}」"
                    out.append(SeedPath(
                        anchor_isbn=r["isbn"], anchor_title=r["title"] or "",
                        nodes=[f"Book:{r['isbn']}", f"Theme:{theme['id']}", f"Word:{key}"],
                        relations=[r["meaning_id"], word_rel_id(theme["id"], w)],
                        meaning_ids=meaning_ids, strength=strength, label="Word", key=key, value=w,
                        rel="TITLE_HAS", seed_bib=bib, ndc_filter=ndc3))

        # つながり（connection）の2冊が共通して持つ書誌ノード
        for mid, pair in conn.items():
            if len(pair) != 2:
                continue
            a, b = pair
            strength = float(a["confidence"] or 0) * self._decay(a["last_said"])
            keys_b = {(x["rel"], x["label"], x["key"]): x for x in b["bib"]}
            for x in a["bib"]:
                k = (x["rel"], x["label"], x["key"])
                if k not in keys_b:
                    continue
                out.append(SeedPath(
                    anchor_isbn=a["isbn"], anchor_title=a["title"] or "",
                    nodes=[f"Book:{a['isbn']}", f"Book:{b['isbn']}", f"{x['label']}:{x['key']}"],
                    relations=[mid, bib_rel_id(x["rel"], a["isbn"], x["key"]), bib_rel_id(x["rel"], b["isbn"], x["key"])],
                    meaning_ids=[mid], strength=strength, label=x["label"], key=x["key"], value=x["value"],
                    rel=x["rel"], seed_bib={(y["rel"], y["label"], y["key"]) for y in a["bib"]}))
            labels[f"Book:{b['isbn']}"] = b["title"] or b["isbn"]
        for tid, lab in theme_label.items():
            labels[f"Theme:{tid}"] = lab
        labels[f"User:{user_id}"] = "利用者"
        self._fill_labels(out, labels)
        return out

    @staticmethod
    def _fill_labels(seeds: list[SeedPath], labels: dict) -> None:
        for sp in seeds:
            labels[f"Book:{sp.anchor_isbn}"] = sp.anchor_title or sp.anchor_isbn
            labels[f"{sp.label}:{sp.key}"] = sp.value

    def _baseline_seeds(self, user_id: str) -> list[SeedPath]:
        """baseline: 手持ちの本の書誌ノード。強さは、そのノードを持つ手持ちの本の数（いちばん多いもので1）。"""
        rows = self.repo.recommend_bib_seeds(user_id)
        count: dict[tuple[str, str], int] = {}
        for r in rows:
            for b in r["bib"]:
                count[(b["label"], b["key"])] = count.get((b["label"], b["key"]), 0) + 1
        top = max(count.values(), default=1)
        out = []
        for r in rows:
            bib = {(b["rel"], b["label"], b["key"]) for b in r["bib"]}
            for b in r["bib"]:
                out.append(SeedPath(
                    anchor_isbn=r["isbn"], anchor_title=r["title"] or "",
                    nodes=[f"Book:{r['isbn']}", f"{b['label']}:{b['key']}"],
                    relations=[bib_rel_id(b["rel"], r["isbn"], b["key"])], meaning_ids=[],
                    strength=count[(b["label"], b["key"])] / top, label=b["label"], key=b["key"],
                    value=b["value"], rel=b["rel"], seed_bib=bib))
        return out

    def generate_candidates(self, user_id: str, condition: str | None = None,
                            exclusions: dict | None = None, trace: dict | None = None,
                            progress=None) -> list[ScoredCandidate]:
        """段階A。起点の書誌ノード（強い順に max_seed_nodes 個）で NDL を探し、経路つきの候補にする。
        trace を渡せば、起点の書誌ノードと除いた本の数を記録する。"""
        ex = exclusions or self.repo.recommend_exclusions(user_id)
        condition = condition or ex.get("condition") or "proposed"
        labels = trace.setdefault("labels", {}) if trace is not None else {}
        seeds = self.seed_paths(user_id, condition, labels)
        if not seeds:
            raise RecommendError("推薦の起点になる、確かめた意味づけがまだありません" if condition != "baseline"
                                 else "推薦の起点になる本がまだありません")
        # 書誌ノードごとにまとめ、強い順に選ぶ
        nodes: dict[tuple[str, str], list[SeedPath]] = {}
        for sp in seeds:
            nodes.setdefault((sp.label, sp.key), []).append(sp)
        ranked = sorted(nodes.items(), key=lambda kv: (-max(s.strength for s in kv[1]), -len(kv[1]), kv[0]))
        # 著者・件名・テーマの言葉を、強い順のまま交互に並べる（どれか1種類で探す数を使い切らないように）。
        # 分類（NDC）は広く当たり、NDL も書名順に返すので、最後に回し、候補が足りないときだけ使う
        by_kind: dict[str, list] = {}
        for kv in ranked:
            if kv[0][0] != "NDC":
                by_kind.setdefault(kv[0][0], []).append(kv)
        mixed = []
        while any(by_kind.values()):
            for kind in ("Word", "Person", "Subject"):
                if by_kind.get(kind):
                    mixed.append(by_kind[kind].pop(0))
            for kind in [k for k in by_kind if k not in ("Word", "Person", "Subject")]:
                if by_kind[kind]:
                    mixed.append(by_kind[kind].pop(0))
        ranked = mixed + [kv for kv in ranked if kv[0][0] == "NDC"]
        owned, rejected, pending = set(ex["owned"]), set(ex["rejected"]), set(ex["pending"])
        owned_titles = {_title_key(t) for t in ex["owned_titles"] if t}
        dropped = {"owned": 0, "rejected": 0, "pending": 0, "same_title_as_owned": 0, "lacks_node": 0}
        node_log = []
        for i, ((label, key), sps) in enumerate(ranked):
            node_log.append({
                "node": f"{label}:{key}", "label": label, "key": key, "value": sps[0].value,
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
        searched = 0
        for i, ((label, key), sps) in enumerate(ranked):
            log = node_log[i]
            if searched >= self.settings.max_seed_nodes:
                log["skipped"] = "max_seed_nodes"
                continue
            if label == "NDC" and len(found) >= self.settings.ndc_only_when_fewer_than:
                log["skipped"] = "enough_without_ndc"
                continue
            searched += 1
            log["searched"] = True
            step = 50 / max(1, self.settings.max_seed_nodes)
            what = {"Person": "著者", "Subject": "件名", "NDC": "分類", "Word": "言葉"}.get(label, label)
            self._progress(progress, 12 + step * (searched - 1), 12 + step * searched,
                           f"{what}「{sps[0].value}」で本を探しています",
                           basis_isbns=sorted({sp.anchor_isbn for sp in sps}))
            try:
                if label == "Word":
                    # NDL は書名順でしか返さないので、日ごとに変わる位置から取る（同じ日なら同じ結果）
                    books = self.search(label, sps[0].value, self.settings.search_per_node, ndc=sps[0].ndc_filter,
                                        from_year=self.settings.word_from_year,
                                        spread_seed=f"{sps[0].value}:{self.now().date().isoformat()}")
                else:
                    books = self.search(label, sps[0].value, self.settings.search_per_node)
            except Exception as e:  # noqa: BLE001 - 1つの書誌ノードで失敗しても続ける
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
                if label == "Word":
                    if not _has_word(bk, sps[0].value):
                        dropped["lacks_node"] += 1
                        continue   # 書名・件名にテーマの言葉がない
                    rel, last_rel = "TITLE_HAS", f"TITLE_HAS:{bk.isbn}:{sps[0].value}"
                else:
                    if not _has_node(bib, label, key):
                        dropped["lacks_node"] += 1
                        continue   # 検索には当たったが、その書誌ノードを持っていない（訳者として当たったなど）
                    rel = next(r for r, lab, k in bib
                               if lab == label and (k == key or (label == "NDC" and k.startswith(key))))
                    last_rel = bib_rel_id(rel, bk.isbn, key)
                if label == "Person" and log["kept"] >= self.settings.max_per_author:
                    dropped["author_cap"] = dropped.get("author_cap", 0) + 1
                    continue   # 1人の著者から残すのは max_per_author 冊まで
                log["kept"] += 1
                labels[f"Book:{bk.isbn}"] = bk.title
                cand_keys = {(lab, k) for _, lab, k in bib}
                for sp in sps:
                    overlap = sum(1 for _, lab, k in sp.seed_bib if (lab, k) in cand_keys)
                    path = CandidatePath(
                        nodes=sp.nodes + [f"Book:{bk.isbn}"],
                        relations=sp.relations + [last_rel],
                        anchor_isbn=sp.anchor_isbn, anchor_title=sp.anchor_title, meaning_ids=sp.meaning_ids,
                        strength=sp.strength, overlap=max(1, overlap), via=(label, key))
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
        return list(by_title.values())

    # ---------------------------------------------------------------- 段階B
    def _closeness(self, p: CandidatePath) -> float:
        return 0.5 * min(1.0, 3.0 / max(1, p.length)) + 0.5 * min(1.0, p.overlap / 3.0)

    def score_candidates(self, cands: list[ScoredCandidate]) -> list[ScoredCandidate]:
        s = self.settings
        for c in cands:
            best = max(c.paths, key=lambda p: s.w1 * p.strength + s.w2 * self._closeness(p))
            c.paths.sort(key=lambda p: -(s.w1 * p.strength + s.w2 * self._closeness(p)))
            c.strength, c.closeness = best.strength, self._closeness(best)
            c.base = s.w1 * c.strength + s.w2 * c.closeness
        remaining = sorted(cands, key=lambda c: (-c.base, c.isbn))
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
                "subjects": [x.label for x in c.book.subjects], "ndc": c.ndc, "score": round(c.score, 3)})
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
                            "reason": m["reason"], "confirmed": m["confirmed"], "utterances": m["utterances"]}
                    else:
                        rels[rid] = {"relation_id": rid, "type": rid.split(":", 1)[0],
                                     "from": self._label(a, titles, c), "to": self._label(b, titles, c),
                                     "confirmed": None}
            graphs[c.isbn] = {
                "paths": [{"anchor_book_id": p.anchor_isbn, "anchor_title": p.anchor_title,
                           "relation_ids": p.relations} for p in c.paths[:5]],
                "relations": list(rels.values()) if condition != "baseline"
                else [r for r in rels.values() if r["confirmed"] is None],
            }
        return cand_list, graphs

    def meaning_info(self, meaning_ids: list[str]) -> dict[str, dict]:
        """意味づけの関係の中身（種類・理由・確認済みか・根拠の発話）。"""
        out = {}
        for mid in meaning_ids:
            m = self.repo.get_meaning(mid)
            out[mid] = {
                "id": mid, "kind": _val(m.kind), "type": MEANING_REL.get(_val(m.kind), "MEANING"),
                "reason": m.reason_text or m.theme_label, "theme_label": m.theme_label,
                "confidence": m.confidence, "status": _val(m.status),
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
        if kind == "Word":
            return f"言葉「{key.split('@')[0]}」"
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
                 condition: str) -> str | None:
        """推薦1件を検証する。通れば None、通らなければ理由。"""
        s = self.settings
        c = cands.get(rec.book_id)
        if c is None:
            return f"候補にない本です: {rec.book_id}"
        anchors = {p.anchor_isbn: p.anchor_title for p in c.paths}
        if rec.anchor_book_id not in anchors:
            return f"anchor_book_id が経路の起点ではありません: {rec.anchor_book_id}"
        rels = {r["relation_id"]: r for r in graphs[rec.book_id]["relations"]}
        if not rec.grounding_relation_ids:
            return "根拠の関係がありません"
        for rid in rec.grounding_relation_ids:
            r = rels.get(rid)
            if r is None:
                return f"部分グラフにない関係です: {rid}"
            if condition != "baseline" and r["confirmed"] is not True:
                return f"確認済みの意味づけの関係ではありません: {rid}"
        reason = rec.reason.strip()
        if not reason or len(reason) > s.reason_max_chars:
            return f"理由が空か、{s.reason_max_chars}字を超えています"
        if any(w in reason for w in PUSHY):
            return "売り込みの言葉を使っています"
        core = _title_core(anchors[rec.anchor_book_id])
        if core and core not in _norm(reason):
            return "理由に起点の本の書名がありません"
        quotes = re.findall(r"「(.+?)」", reason)
        if condition == "baseline":
            if quotes:
                return "baseline の理由に引用があります"
            return None
        if not quotes:
            return "理由に発話の引用（「」）がありません"
        said = [_norm(u["text"]) for rid in rec.grounding_relation_ids for u in rels[rid].get("utterances", [])]
        for q in quotes:
            if not _norm(q) or not any(_norm(q) in t for t in said):
                return f"引用が根拠の発話にありません: 「{q}」"
        if rec.quoted_text and not any(_norm(rec.quoted_text) in t for t in said):
            return f"quoted_text が根拠の発話にありません: {rec.quoted_text}"
        return None

    def choose(self, cands: list[ScoredCandidate], condition: str,
               trace: dict | None = None) -> list[tuple[RecOut, ScoredCandidate]]:
        """段階C。検証を通った推薦だけを、最大 pick 件返す。足りなければ残りの候補で選び直させる。
        trace を渡せば、LLM に渡した候補・LLM の提案・検証の結果を回ごとに記録する。"""
        rounds = trace.setdefault("rounds", []) if trace is not None else []
        s = self.settings
        chosen: list[tuple[RecOut, ScoredCandidate]] = []
        pool = list(cands)
        rules = (RERANK_RULES_BASELINE if condition == "baseline" else RERANK_RULES).format(
            pick=s.pick, max_chars=s.reason_max_chars)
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
                entry = rec.model_dump()
                rnd["proposals"].append(entry)
                if len(chosen) >= s.pick:
                    entry["result"] = "not_evaluated"
                    continue
                if rec.book_id in tried or any(rec.book_id == c.isbn for _, c in chosen):
                    entry["result"] = "duplicate"
                    continue
                tried.add(rec.book_id)
                problem = self.validate(rec, by_isbn, graphs, condition)
                if problem:
                    logger.info("推薦を捨てました（%s）: %s", rec.book_id, problem)
                    entry["result"] = "discarded"
                    entry["problem"] = problem
                    continue
                if not rec.quoted_text and condition != "baseline":
                    rec.quoted_text = re.findall(r"「(.+?)」", rec.reason)[0]
                entry["result"] = "accepted"
                chosen.append((rec, by_isbn[rec.book_id]))
            # 選んだ本・捨てた本を除いた残りの候補で補う
            pool = [c for c in pool if c.isbn not in tried]
        return chosen

    def _ask(self, rules: str, need: int, content: str) -> RecsOut:
        s = self.settings
        return call_json(self.llm, [rules.replace(f"{s.pick}冊を選ぶ", f"{need}冊を選ぶ")],
                         [{"role": "user", "content": content}], RecsOut,
                         json_schema=RECS_SCHEMA, max_tokens=1500, retries=1)

    # ---------------------------------------------------------------- まとめ
    def _cand_trace(self, c: ScoredCandidate, rank: int) -> dict:
        s = self.settings
        return {
            "rank": rank, "isbn": c.isbn, "title": c.book.title, "authors": [a.person.name for a in c.book.authors],
            "author_keys": sorted(c.author_keys), "ndc": c.ndc, "subjects": [x.label for x in c.book.subjects],
            "strength": round(c.strength, 4), "closeness": round(c.closeness, 4), "penalty": c.penalty,
            "base": round(c.base, 4), "score": round(c.score, 4),
            "terms": {"w1_strength": round(s.w1 * c.strength, 4), "w2_closeness": round(s.w2 * c.closeness, 4),
                      "w3_penalty": round(s.w3 * c.penalty, 4)},
            "paths": [{**p.as_dict(), "length": p.length, "closeness": round(self._closeness(p), 4),
                       "via": f"{p.via[0]}:{p.via[1]}"} for p in c.paths],
        }

    def recommend(self, user_id: str, progress=None) -> list[dict]:
        """段階A〜C を通し、検証を通った推薦を知識グラフに記録して返す（仮置きは呼び出し側）。
        うまくいかなかったときも含め、1回ごとの記録（RecommendationRun）を残す。"""
        run_id = str(uuid.uuid4())
        trace: dict = {"settings": asdict(self.settings), "labels": {}}
        status, error, saved = "ok", None, []
        condition = None
        try:
            ex = self.repo.recommend_exclusions(user_id)
            condition = ex.get("condition") or "proposed"
            trace["exclusions"] = {"owned": len(ex["owned"]), "rejected": len(ex["rejected"]),
                                   "pending": len(ex["pending"])}
            found = self.generate_candidates(user_id, condition, ex, trace=trace, progress=progress)
            self._progress(progress, 62, 66, f"見つかった{len(found)}冊に点数を付けています")
            cands = self.score_candidates(found)
            trace["ranked"] = [self._cand_trace(c, i) for i, c in enumerate(cands, start=1)]
            for c in cands:
                for a in c.book.authors:
                    trace["labels"].setdefault(f"Person:{a.person.ndl_auth_id or fallback_key('name', a.person.name)}",
                                               a.person.name)
            if not cands:
                raise RecommendError("起点の本とつながる、まだ持っていない本が見つかりませんでした")
            trace["meanings"] = self.meaning_info(sorted({m for c in cands for p in c.paths for m in p.meaning_ids}))
            self._progress(progress, 66, 90, "上位の本から選び、あなたの言葉で理由を書いています")
            picked = self.choose(cands, condition, trace=trace)
            self._progress(progress, 90, 96, "本棚に置いています")
            saved = self._save(user_id, condition, picked)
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
                    recommendation_ids=[r["id"] for r in saved], at=self.now())
            except Exception as e:  # noqa: BLE001 - 記録が残せなくても推薦は返す
                logger.warning("推薦の記録を残せませんでした: %s", e)

    def _save(self, user_id: str, condition: str, picked: list[tuple[RecOut, ScoredCandidate]]) -> list[dict]:
        saved = []
        for rank, (rec, c) in enumerate(picked, start=1):
            self.repo.upsert_book(c.book)
            via = [ViaNode(label=p.via[0], key=p.via[1]) for p in c.paths
                   if p.anchor_isbn == rec.anchor_book_id and p.via[0] in ("Subject", "Person", "NDC", "Series")][:3]
            meaning_ids = [r for r in rec.grounding_relation_ids if ":" not in r]
            out = self.repo.save_recommendation(RecommendationIn(
                user_id=user_id, isbn=c.isbn, rank=rank, score=round(c.score, 4), reason_text=rec.reason.strip(),
                quoted_text=rec.quoted_text if condition != "baseline" else None, anchor_isbn=rec.anchor_book_id,
                meaning_ids=meaning_ids, grounding_relation_ids=rec.grounding_relation_ids, via=via,
                paths_json=json.dumps([p.as_dict() for p in c.paths], ensure_ascii=False)))
            # ツタを伸ばす元: 根拠にした経路の上の手持ちの本（起点の本・つながりのもう1冊）
            path = next((p for p in c.paths if p.anchor_isbn == rec.anchor_book_id
                         and set(rec.grounding_relation_ids) & set(p.relations)), None) \
                or next((p for p in c.paths if p.anchor_isbn == rec.anchor_book_id), None)
            basis = [n.split(":", 1)[1] for n in (path.nodes[:-1] if path else []) if n.startswith("Book:")]
            saved.append({"id": out.id, "isbn": c.isbn, "title": c.book.title, "reason_text": out.reason_text,
                          "quoted_text": out.quoted_text, "anchor_isbn": rec.anchor_book_id, "rank": rank,
                          "score": out.score, "grounding": rec.grounding_relation_ids, "book": c.book,
                          "basis_isbns": list(dict.fromkeys([rec.anchor_book_id] + basis))})
        return saved
