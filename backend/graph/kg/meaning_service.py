"""意味づけの反映（docs/meaning_method.md の8章）。

対話から意味づけを取り出し（抽出）、持ち主に本ごとに確かめてもらい（確認）、
確かめた意味づけをテーマとして統合し（テーマの統合）、ほかの本にも当てはまるかを回数制限つきで尋ねる（拡張の提案）。
持ち主の負担を小さくするため、自由記述は必須にしない（選ぶだけで進められる）。

  extract           対話の発言から意味づけを取り出す（LLM。JSON をスキーマ検証し、不正なら出し直させる）→ proposed
  confirmation      確認の文（テンプレート）と本の一覧
  confirm           本ごとのチェック（チェックした本は confirmed。外した本は resolve で a〜d を選ぶ）
  rephrase_options  「言葉が少し違う」の言い直しの候補（LLM）
  resolve           外した本: a 言葉が少し違う / b 理由が違う / c 特に理由はない / d 答えたくない
  extension         拡張の提案の候補（LLM は使わない。テーマの埋め込みの類似度＋配置のボーナス）
  decide_extension  拡張の提案への答え（accepted / declined / deferred）
  no_meaning        隣り合う本などの組について「特に理由はない」を選んだ
すべての操作を MeaningEvent として時刻つきで残す（評価用。scripts/export_meaning_events.py で CSV に）。
"""
from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from typing import Callable, Literal

from pydantic import BaseModel, Field

from .config import MeaningSettings, load_meaning_settings
from .embedding import DEFAULT_MODEL, Embedder, cosine, encode
from .llm_json import call_json
from .models import MeaningIn, MeaningOut
from .repository import KnowledgeGraphRepository

logger = logging.getLogger(__name__)

THEME_KINDS = ("period", "event", "emotion", "value", "taste", "category")
# 拡張の提案をする kind（3.3）。connection は「2冊の間のつながり」なので拡張しない
EXTENSION_KINDS = ("group", "evocation")
# 今のグラフの Concept にも書く kind（対話の材料。3.7）
CONCEPT_KINDS = ("group", "connection", "evocation")
_SENTENCE = re.compile(r"(?<=[。！？!?])|\n")
RESOLVE_OPTIONS = {"a": "言葉が少し違う", "b": "理由が違う", "c": "特に理由はない", "d": "答えたくない"}
NO_REASON_TEXT = "特に理由はない"


# ============================================================ LLM の出力の形
class ExtractedTheme(BaseModel):
    label: str = Field(min_length=1)
    kind: Literal["period", "event", "emotion", "value", "taste", "category"]


class ExtractedMeaning(BaseModel):
    kind: Literal["group", "evocation", "value", "connection", "arrangement"]
    polarity: Literal[1, -1] = 1
    books: list[str] = []
    theme: ExtractedTheme | None = None
    reason: str = Field(min_length=1)
    utterances: list[str] = Field(min_length=1)
    quote: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    reason_type: Literal["author", "genre", "design", "preference", "other"] | None = None   # arrangement のときだけ


class ExtractionOut(BaseModel):
    meanings: list[ExtractedMeaning]


class LabelOut(BaseModel):
    label: str = Field(min_length=1)


class RephraseOut(BaseModel):
    options: list[str] = Field(min_length=2, max_length=3)


_THEME_SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string"}, "kind": {"type": "string", "enum": list(THEME_KINDS)}},
    "required": ["label", "kind"], "additionalProperties": False,
}
EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {"meanings": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["group", "evocation", "value", "connection", "arrangement"]},
            "polarity": {"type": "integer", "enum": [1, -1]},
            "books": {"type": "array", "items": {"type": "string"}},
            "theme": {"anyOf": [_THEME_SCHEMA, {"type": "null"}]},
            "reason": {"type": "string"},
            "utterances": {"type": "array", "items": {"type": "string"}},
            "quote": {"type": "string"},
            "confidence": {"type": "number"},
            # author・genre は以前の記録のためにモデルには残すが、新しい取り出しでは出させない（作家・ジャンルは group）
            "reason_type": {"anyOf": [{"type": "string", "enum": ["design", "preference", "other"]},
                                      {"type": "null"}]},
        },
        "required": ["kind", "polarity", "books", "theme", "reason", "utterances", "quote", "confidence",
                     "reason_type"],
        "additionalProperties": False,
    }}},
    "required": ["meanings"], "additionalProperties": False,
}
LABEL_SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string"}},
    "required": ["label"], "additionalProperties": False,
}
REPHRASE_SCHEMA = {
    "type": "object",
    "properties": {"options": {"type": "array", "items": {"type": "string"}}},
    "required": ["options"], "additionalProperties": False,
}

# ============================================================ プロンプト（6.1 抽出・6.3 言い直し）
EXTRACTION_RULES = """あなたは、本棚との対話から持ち主の「意味づけ」を取り出す係です。JSON だけを出力します。

入力: 本棚の本（B1, B2… のID、段と位置）と、対話の発言（持ち主の発言には U1, U2… のIDが付いている）。

意味づけの種類（kind）:
持ち主は、自分の意味づけで本を分けて本棚に並べている。分け方には2つある:
  明確な分類（はっきりした基準があるもの）:
    名前のあるまとまり: 「ホラー」「ミステリー」「同じ作家（〜さん）の本」「大学時代の本」「お気に入り」など。
      既存のジャンルや作家でも、自分だけの基準でもよい。→ group（1冊なら evocation）。theme の label は、その分類の名前。
    順番: 好きな順・お気に入りの順など、本に順番を付けて並べた。→ arrangement（reason_type = preference）。
  曖昧な並べ方（基準に名前がないもの）: なんとなく、見た目（色・大きさ）で並べた など。→ arrangement（design / other）。

- group: 持ち主が2冊以上の本のまとまりについて語った（「この本たちは〜」）。books は2冊以上、theme は必須。
  ジャンルや作家でまとめたと語ったときも group にする（例: 「ホラーでまとめた」→ label「ホラー」、
  「好きな作家の本を並べている」→ label はその作家名か「好きな作家」）。
- evocation: 1冊の本が持ち主にとって何か・何を思い出させるかを語った。books は1冊、theme は必須。
  まとまりの中で1冊だけ違う理由が語られたとき（例: 「この本は逃げたくなったときに読んだ」）は、
  その本を group から外し、別の evocation として出す。
  1つの段やまとまりを、位置で分けて語ったとき（例: 「左にミステリー、右にホラー」「上の段は仕事、下は趣味」）は、
  分けた部分ごとに group を出す。theme の label はその部分を表す持ち主の言葉（「ミステリー」「ホラー」）。
  books には、本棚の段・番目から、その部分にあたる本を入れる（境目が語られていなければ位置から推し量る。持ち主が確認で直す）。
  部分が1冊だけなら evocation にする。quote はその部分について話した言葉（「左にミステリー」など）。
  並べ方そのもの（arrangement）や、まとまり全体についての意味づけ（「お気に入り」など）も、語られていれば別に出す。
- value: 本を離れて、自分の好み・大事にしていることを語った。books は空、theme は必須。
- connection: 2冊だけの間のつながりを語った（テーマにはならないもの）。books はちょうど2冊、theme は null。
- arrangement: 持ち主が、名前のあるまとまりではない並べ方（順番:「好きな順に並べた」、曖昧な並べ方:「なんとなく」
  「表紙の色で並べた」「大きさでそろえた」）を語った。books は2冊以上、theme は null。reason は持ち主の言葉のまま。
  ジャンル・作家・時期など、分類の名前があるものは arrangement にせず group にする。
  reason_type は design（色・大きさ・見た目）/ preference（好きな順・お気に入りの順など、好みの順番で並べた）/ other のどれか。
  好きな順に並べたと語ったときは、その並びの本をすべて books に入れる（順番は本棚の位置から分かるので書かない）。
  arrangement 以外の kind では reason_type を null にする。
- 「〜ではない」「〜は置かない」のような否定は polarity を -1、それ以外は 1。
- 本への低い評価（「好きではない」「お気に入り度が低い」「合わなかった」「つまらなかった」「読まなくていい」など）も
  否定として polarity を -1 にする。theme の label は評価の対象を表す言葉にする（例: 「お気に入り度が低いミステリー」→
  label「ミステリー」、polarity -1）。否定の意味づけは、似た本を薦める根拠には使わない。

theme:
- label: できるだけ持ち主の言葉を使い、20字以内。
- kind: period（時期）/ event（出来事）/ emotion（気持ち）/ value（大事にしていること）/ taste（好み）/
  category（ジャンル・作家など、分類の名前そのもの。「ホラー」「伊坂幸太郎」）のどれか。
reason: 持ち主の言葉を使って20字以内。
utterances: 根拠にした持ち主の発言のID（U1 など）。必ず1つ以上。聞き手の発言だけを根拠にしない。
quote: utterances の発言から、そのまま抜き出した言葉（5〜40字。言い換え・要約・つなぎ合わせはしない）。
confidence: 持ち主の言葉からどれだけはっきり読み取れたか（0〜1）。

持ち主の言葉から確かに読み取れるものだけを、最大5件出す。なければ空の配列にする。
出力の形:
{"meanings": [{"kind": "group", "polarity": 1, "books": ["B1", "B2"], "theme": {"label": "…", "kind": "period"},
  "reason": "…", "utterances": ["U1"], "quote": "…", "confidence": 0.8, "reason_type": null}]}"""

LABEL_RULES = """あなたは、本棚の持ち主が書いた「思い入れ」の文に、短いラベルを付ける係です。JSON だけを出力します。
ラベルは、その本が持ち主にとってどんな本かを表す{max_chars}字以内の言葉。できるだけ持ち主の言葉を使い、
書いてないことは足さない。出力の形: {{"label": "…"}}"""

REPHRASE_RULES = """あなたは、持ち主の意味づけの「言い直しの候補」を作る係です。JSON だけを出力します。

入力: 本の書名、元の意味づけ、根拠にした持ち主の発言。
言い直しの候補を2〜3個出す。持ち主が話した内容から離れない範囲で、表現だけを変える。新しい事実を足さない。
それぞれ20字以内。元の意味づけと同じ文は出さない。
出力の形: {"options": ["…", "…"]}"""

# ============================================================ テンプレート（6.2 確認文・6.4 拡張の提案文）
CONFIRM_TEXT = {
    ("group", 1): "この本たちは『{label}』でまとまっている、で合っていますか？当てはまる本にチェックしてください",
    ("group", -1): "この本たちは『{label}』ではない、で合っていますか？当てはまる本にチェックしてください",
    ("evocation", 1): "この本は『{label}』の本、で合っていますか？",
    ("evocation", -1): "この本は『{label}』ではない、で合っていますか？",
    ("connection", 1): "この2冊は『{label}』でつながっている、で合っていますか？当てはまる本にチェックしてください",
    ("connection", -1): "この2冊は『{label}』でつながってはいない、で合っていますか？",
    ("value", 1): "『{label}』を大事にしている、で合っていますか？",
    ("value", -1): "『{label}』は合わない、で合っていますか？",
    ("no_meaning", 1): "この本たちは、並べたことに特に理由はない、で合っていますか？",
    ("arrangement", 1): "この本たちは『{label}』と並べている、で合っていますか？当てはまる本にチェックしてください",
}
# 好きな順（arrangement・preference）の確認の文。向き（左から／右から）を選んでもらう（3.3）
PREFERENCE_TEXT = ("この本たちは、好きな順に並べている、で合っていますか？どちらの端の本ほど好きかを選んで、"
                   "当てはまる本にチェックしてください")
PREFERENCE_EXTENSION_TEXT = "この段のほかの本も、好きな順の並びに入っていますか？"
DIRECTIONS = ("left", "right")
EXTENSION_TEXT = "『{label}』に、ほかにも当てはまる本はありますか？"
REASON_QUESTION = "『{title}』は、どんな理由でここに置きましたか？ひと言で教えてください。"
_QUOTE_STRIP = re.compile(r"[\s、。，．,.!?！？「」『』（）()…・〜ー\-—\"'“”‘’]")


def _norm(text: str | None) -> str:
    return _QUOTE_STRIP.sub("", unicodedata.normalize("NFKC", text or ""))


def _grounded(quote: str, text: str) -> bool:
    q = _norm(quote)
    return len(q) >= 4 and q in _norm(text)


def _short(text: str | None, n: int) -> str:
    return (text or "").strip()[:n]


def _short_title(title: str | None) -> str:
    return re.split(r"\s*[:：=＝]\s*", title or "")[0][:30]


class MeaningService:
    def __init__(self, repo: KnowledgeGraphRepository, llm, embedder: Embedder, *,
                 settings: MeaningSettings | None = None,
                 concept_writer: Callable[[str, list[str], str], str | None] | None = None,
                 term_enricher: Callable[[MeaningOut], None] | None = None) -> None:
        """concept_writer(user_id, isbns, name): 確かめた肯定の意味づけを今のグラフの Concept にも書く
        （今のアプリのおすすめ・対話の材料がまだそこを読むため）。戻り値は Concept の ID。"""
        self.repo = repo
        self.llm = llm
        self.embedder = embedder
        self.s = settings or load_meaning_settings()
        self.concept_writer = concept_writer
        # 確かめた意味づけの中身から件名・検索語を作る（graph/kg/meaning_terms.py。裏で動かす）
        self.term_enricher = term_enricher

    # ------------------------------------------------------------ 共通
    def _log(self, action: str, **ev) -> None:
        try:
            self.repo.log_event({"action": action, **ev})
        except Exception as e:  # noqa: BLE001 - ログが書けなくても操作は止めない
            logger.warning("意味づけの操作のログを残せませんでした（%s）: %s", action, e)

    def _titles(self, user_id: str) -> dict[str, str]:
        return {b["isbn"]: b["title"] for b in self.repo.shelf_books(user_id, include_dormant=True)}

    @staticmethod
    def label_of(m: MeaningOut) -> str:
        if m.kind == "no_meaning":
            return NO_REASON_TEXT
        if m.kind == "arrangement":
            return m.reason_text or ""
        return m.theme_label or m.reason_text or ""

    def confirmation(self, meaning_id: str, m: MeaningOut | None = None) -> dict:
        """確認の文と本の一覧（6.2。持ち主の言葉をそのまま使うテンプレート）。"""
        m = m or self.repo.get_meaning(meaning_id)
        titles = self._titles(m.user_id)
        label = _short(self.label_of(m), 40)
        text = CONFIRM_TEXT.get((m.kind, m.polarity), CONFIRM_TEXT.get((m.kind, 1), "")).format(label=label)
        opts = self._resolve_options(m)
        preference = self._is_preference(m)
        ranks = self.repo.book_ranks(m.id) if preference else {}
        if preference:
            text = PREFERENCE_TEXT
        return {
            "meaning_id": m.id, "kind": m.kind, "polarity": m.polarity, "status": m.status,
            "basis": getattr(m, "basis", None) or "experience",   # expectation は推薦の起点にしない（第4部 改訂版 4.0）
            "invalid": m.invalid_at is not None, "label": label, "reason": m.reason_text, "quote": m.quote_text,
            "phase": m.phase, "reason_type": m.reason_type,
            "preference": preference, "direction": m.direction,
            "text": text,
            "books": [{"isbn": i, "title": titles.get(i, i), "status": st, "options": opts.get(i, list(RESOLVE_OPTIONS)),
                       **({"rank": ranks.get(i)} if preference else {})}
                      for i, st in m.book_status.items()],
        }

    @staticmethod
    def _is_preference(m: MeaningOut) -> bool:
        """好きな順に並べた、という並べ方（arrangement・reason_type = preference。3.1）。"""
        return m.kind == "arrangement" and m.reason_type == "preference" and m.polarity == 1

    def _resolve_options(self, m: MeaningOut) -> dict[str, list[str]]:
        """外した本に示す選択肢（本ごと）。b（理由が違う）は1冊につき1回まで。取り出し直した意味づけをまた外したときは
        c・d だけを示す（3.3）。"""
        if not m.book_status:
            return {}
        used = self.repo.b_used_isbns(m.user_id, self.repo.meaning_session(m.id))
        return {i: (["c", "d"] if i in used else list(RESOLVE_OPTIONS)) for i in m.book_status}

    # ------------------------------------------------------------ 抽出（6.1）
    def extract(self, session_id: str, *, target_isbn: str | None = None, cluster_id: str | None = None,
                elapsed_ms: int | None = None) -> list[dict]:
        """対話の発言から意味づけを取り出して proposed で残し、確認の情報を返す。
        target_isbn: 「理由が違う」で聞き直したときは、その本についての意味づけだけを残す。
        cluster_id: 2段階の対話（第5部）で、そのまとまりについての発話と本だけから取り出す。
        意味づけの phase は、第2段階（思い入れの本）のまとまりなら deep、それ以外は even。"""
        user_id = self.repo.session_user(session_id)
        if not user_id:
            raise ValueError(f"対話 {session_id!r} がありません")
        utts = self.repo.session_utterances(session_id)
        # まとまりを指定したときは、そのまとまりの本だけに絞るので、眠っている本も含めてよい（選んで話す本。2026-12-03）
        books = [b for b in self.repo.shelf_books(user_id, include_dormant=bool(cluster_id)) if b["tier"] is not None]
        phase = None
        if cluster_id:
            cluster = next((c for c in self.repo.cues(session_id) if c.id == cluster_id), None)
            if cluster is None:
                raise ValueError(f"まとまり {cluster_id!r} がありません")
            utts = [u for u in utts if u.get("cluster_id") == cluster_id]
            books = [b for b in books if b["isbn"] in set(cluster.isbns)]
            phase = "deep" if cluster.cue_type == "deep" else "even"
            if not any(u["speaker"] == "user" for u in utts):
                return []
        bid = {f"B{i + 1}": b["isbn"] for i, b in enumerate(books)}
        isbn_to_bid = {v: k for k, v in bid.items()}
        uid, lines, n = {}, [], 0
        for u in utts:
            if u["speaker"] == "user":
                n += 1
                uid[f"U{n}"] = u
                lines.append(f"[U{n}] 持ち主: {u['text']}")
            else:
                lines.append(f"聞き手: {u['text']}")
        book_lines = [f"- {isbn_to_bid[b['isbn']]}『{_short_title(b['title'])}』（{b['tier'] + 1}段目・{b['position'] + 1}番目）"
                      for b in books]
        target = ""
        if target_isbn:
            target = (f"\n\n# 取り出す範囲\n最後の持ち主の発言は『{_short_title(next((b['title'] for b in books if b['isbn'] == target_isbn), ''))}』"
                      f"（{isbn_to_bid.get(target_isbn, '')}）についての答えです。この本についての意味づけだけを出してください。")
        content = f"# 本棚の本\n" + "\n".join(book_lines) + "\n\n# 対話\n" + "\n".join(lines) + target

        def check(out: ExtractionOut) -> None:
            for x in out.meanings:
                unknown_b = [b for b in x.books if b not in bid]
                unknown_u = [u for u in x.utterances if u not in uid]
                if unknown_b or unknown_u:
                    raise ValueError(f"本棚にない本・持ち主の発言でないIDがあります: {unknown_b + unknown_u}")
                shape = {"group": (2, None, True), "evocation": (1, 1, True), "value": (0, 0, True),
                         "connection": (2, 2, False), "arrangement": (2, None, False)}[x.kind]
                nb = len(set(x.books))
                if nb < shape[0] or (shape[1] is not None and nb > shape[1]) or (x.theme is not None) != shape[2]:
                    raise ValueError(f"kind={x.kind} の本・テーマの数が違います（本{nb}冊・テーマ{'あり' if x.theme else 'なし'}）")

        out = call_json(self.llm, [EXTRACTION_RULES], [{"role": "user", "content": content}], ExtractionOut,
                        json_schema=EXTRACTION_SCHEMA, max_tokens=1500, retries=self.s.llm_retries, check=check)
        created: list[MeaningOut] = []
        for x in out.meanings:
            refs = [uid[u]["id"] for u in dict.fromkeys(x.utterances)]
            grounded = [r for r in refs if any(u["id"] == r and _grounded(x.quote, u["text"]) for u in uid.values())]
            if not grounded:   # ID が違っていても、抜き出しが含まれる持ち主の発言があれば、そちらに寄せる
                grounded = [u["id"] for u in uid.values() if _grounded(x.quote, u["text"])][:1]
            isbns = [bid[b] for b in dict.fromkeys(x.books)]
            if not grounded:
                self._log("extract_ungrounded", user_id=user_id, session_id=session_id, kind=x.kind, detail=x.quote)
                continue
            if target_isbn and target_isbn not in isbns:
                continue
            try:
                m = self.repo.create_meaning(user_id, MeaningIn(
                    kind=x.kind, polarity=x.polarity, utterance_ids=grounded, book_isbns=isbns,
                    theme_label=_short(x.theme.label, self.s.label_max_chars) if x.theme else None,
                    theme_kind=x.theme.kind if x.theme else None,
                    reason_text=_short(x.reason, self.s.label_max_chars), quote_text=_short(x.quote, 200),
                    confidence=x.confidence, phase=phase,
                    reason_type=(x.reason_type or "other") if x.kind == "arrangement" else None))
            except Exception as e:  # noqa: BLE001
                logger.warning("意味づけの候補を残せませんでした: %s", e)
                self._log("extract_failed", user_id=user_id, session_id=session_id, kind=x.kind, detail=str(e)[:200])
                continue
            created.append(m)
        self._log("extract", user_id=user_id, session_id=session_id, shown=len(created),
                  detail=",".join(m.kind for m in created), elapsed_ms=elapsed_ms)
        return [self.confirmation(m.id, m) for m in created]

    # ------------------------------------------------------------ 確認
    def confirm(self, meaning_id: str, *, checks: dict[str, bool] | None = None, applies: bool | None = None,
                direction: str | None = None, elapsed_ms: int | None = None) -> dict:
        """本ごとのチェック。チェックした本は confirmed、外した本は確認待ちのまま（resolve で a〜d を選ぶ）。
        本のない意味づけ（value）は applies（当てはまる／当てはまらない）で決める。
        好きな順（preference）は direction（left: 左の本ほど好き / right: 右の本ほど好き）も受け取り、確かめた本に、
        今の並びからの順位（ABOUT_BOOK.rank。1 がいちばん好き）を付ける（3.3）。"""
        m = self.repo.get_meaning(meaning_id)
        if direction is not None and direction not in DIRECTIONS:
            raise ValueError(f"direction は {list(DIRECTIONS)} のどちらかです")
        concept_id = None
        if not m.book_status:            # value
            if applies is None:
                raise ValueError("本のない意味づけは applies（true / false）で答えてください")
            if applies:
                m = self.repo.confirm_meaning(meaning_id)
                concept_id = self._on_confirmed(m)
            else:
                m = self.repo.reject_meaning(meaning_id)
            self._log("confirm_book", user_id=m.user_id, meaning_id=m.id, kind=m.kind,
                      result="confirmed" if applies else "rejected", elapsed_ms=elapsed_ms)
            return {"meaning": self.confirmation(m.id, m), "unresolved": [], "concept_id": concept_id}

        checks = checks or {}
        unknown = [i for i in checks if i not in m.book_status]
        if unknown:
            raise ValueError(f"この意味づけの本ではありません: {unknown}")
        decisions = {i: "confirmed" for i, ok in checks.items() if ok and m.book_status[i] == "proposed"}
        before = m.status
        if decisions:
            m, before = self.repo.decide_books(meaning_id, decisions)
        for i in decisions:
            self._log("confirm_book", user_id=m.user_id, meaning_id=m.id, isbn=i, kind=m.kind, result="confirmed",
                      elapsed_ms=elapsed_ms)
        if before != "confirmed" and m.status == "confirmed":
            concept_id = self._on_confirmed(m)
        if self._is_preference(m) and m.status == "confirmed":
            m = self._rank(m, direction or m.direction or "left", elapsed_ms=elapsed_ms)
        titles = self._titles(m.user_id)
        opts = self._resolve_options(m)
        unresolved = [{"isbn": i, "title": titles.get(i, i), "options": opts.get(i, list(RESOLVE_OPTIONS))}
                      for i, st in m.book_status.items() if st == "proposed"]
        return {"meaning": self.confirmation(m.id, m), "unresolved": unresolved, "concept_id": concept_id}

    def rephrase_options(self, meaning_id: str, isbn: str) -> list[str]:
        """「言葉が少し違う」の言い直しの候補（6.3。LLM）。"""
        m = self.repo.get_meaning(meaning_id)
        title = self._titles(m.user_id).get(isbn, isbn)
        sources = [u["text"] for u in self.repo.meaning_utterances(meaning_id)]
        content = (f"# 本の書名\n{_short_title(title)}\n\n# 元の意味づけ\n{self.label_of(m)}\n\n"
                   "# 根拠にした持ち主の発言\n" + "\n".join(f"- {t}" for t in sources))
        original = _norm(self.label_of(m))

        def check(out: RephraseOut) -> None:
            if any(not o.strip() for o in out.options):
                raise ValueError("空の候補があります")
            if len({_norm(o) for o in out.options}) != len(out.options):
                raise ValueError("同じ候補が重なっています")

        out = call_json(self.llm, [REPHRASE_RULES], [{"role": "user", "content": content}], RephraseOut,
                        json_schema=REPHRASE_SCHEMA, max_tokens=400, retries=self.s.llm_retries, check=check)
        return [_short(o, self.s.label_max_chars) for o in out.options if _norm(o) != original]

    def resolve(self, meaning_id: str, isbn: str, option: str, *, text: str | None = None,
                source: str = "option", elapsed_ms: int | None = None) -> dict:
        """チェックを外した本の扱い。
          a 言葉が少し違う → 選んだ文（または入力した文）で、その本1冊の evocation を confirmed で作り、
                             SUPERSEDES {isbn} で元につなぐ。元のその本は rejected
          b 理由が違う     → text がなければ短い問いを返す。text があれば、その答えから取り出し直す（proposed）。元のその本は rejected
          c 特に理由はない → 元のその本は rejected。その本とまとまりの残りの本で no_meaning を confirmed で作る
          d 答えたくない   → 元のその本は rejected。それ以上は何も作らない"""
        if option not in RESOLVE_OPTIONS:
            raise ValueError(f"option は {list(RESOLVE_OPTIONS)} のどれかです")
        m = self.repo.get_meaning(meaning_id)
        if m.book_status.get(isbn) != "proposed":
            raise ValueError(f"この本は確認待ちではありません: {isbn}（{m.book_status.get(isbn)}）")
        sid = self.repo.meaning_session(meaning_id)
        if option == "a" and isbn in self.repo.b_used_isbns(m.user_id, sid):
            raise ValueError("取り出し直した意味づけでは「特に理由はない」か「答えたくない」を選んでください")
        titles = self._titles(m.user_id)
        out: dict = {"option": option}

        if option == "a":
            text = (text or "").strip()
            if not text:
                raise ValueError("言い直しの文を選ぶか入力してください")
            utype = "edit" if source == "edit" else "selection"
            utt = self.repo.add_utterance(sid, "user", text, type=utype)
            new, old = self.repo.replace_for_book(meaning_id, isbn, MeaningIn(
                kind="evocation", polarity=m.polarity, book_isbns=[isbn],
                utterance_ids=[utt.id] + [u for u in m.utterance_ids if u != utt.id],
                theme_label=_short(text, self.s.label_max_chars), theme_kind=m.theme_kind,
                reason_text=_short(text, self.s.label_max_chars), quote_text=text, confidence=1.0,
                status="confirmed"))
            out["concept_id"] = self._on_confirmed(new)
            out["new_meaning"] = self.confirmation(new.id, new)
            m = old
            self._log("confirm_book", user_id=m.user_id, meaning_id=meaning_id, isbn=isbn, kind=m.kind, result="a",
                      choice=utype, detail=text, elapsed_ms=elapsed_ms)
        elif option == "b":
            if isbn in self.repo.b_used_isbns(m.user_id, sid):
                raise ValueError("この本の「理由が違う」はもう答えてもらいました。「特に理由はない」か「答えたくない」を選んでください")
            text = (text or "").strip()
            if not text:
                return {"option": "b", "question": REASON_QUESTION.format(title=_short_title(titles.get(isbn, "")))}
            self.repo.add_utterance(sid, "user", text, type="speech")
            m, _ = self.repo.decide_books(meaning_id, {isbn: "rejected"})
            self._log("confirm_book", user_id=m.user_id, meaning_id=meaning_id, isbn=isbn, kind=m.kind, result="b",
                      session_id=sid, elapsed_ms=elapsed_ms)
            out["created"] = self.extract(sid, target_isbn=isbn)
        elif option == "c":
            utt = self.repo.add_utterance(sid, "user", NO_REASON_TEXT, type="selection")
            others = [i for i, st in m.book_status.items() if i != isbn and st != "rejected"]
            m, _ = self.repo.decide_books(meaning_id, {isbn: "rejected"})
            if others:
                nm = self.repo.create_meaning(m.user_id, MeaningIn(
                    kind="no_meaning", book_isbns=[isbn] + others, utterance_ids=[utt.id],
                    reason_text=NO_REASON_TEXT, quote_text=NO_REASON_TEXT, confidence=1.0, status="confirmed"))
                out["no_meaning"] = self.confirmation(nm.id, nm)
            self._log("confirm_book", user_id=m.user_id, meaning_id=meaning_id, isbn=isbn, kind=m.kind, result="c",
                      elapsed_ms=elapsed_ms)
        else:  # d
            m, _ = self.repo.decide_books(meaning_id, {isbn: "rejected"})
            self._log("confirm_book", user_id=m.user_id, meaning_id=meaning_id, isbn=isbn, kind=m.kind, result="d",
                      elapsed_ms=elapsed_ms)
        out["meaning"] = self.confirmation(m.id, m)
        return out

    def no_meaning(self, session_id: str, isbns: list[str], *, elapsed_ms: int | None = None) -> dict:
        """組（隣り合う本など）について「特に理由はない」を選んだ: no_meaning を confirmed で作る。"""
        user_id = self.repo.session_user(session_id)
        if not user_id:
            raise ValueError(f"対話 {session_id!r} がありません")
        utt = self.repo.add_utterance(session_id, "user", NO_REASON_TEXT, type="selection")
        m = self.repo.create_meaning(user_id, MeaningIn(
            kind="no_meaning", book_isbns=list(dict.fromkeys(isbns)), utterance_ids=[utt.id],
            reason_text=NO_REASON_TEXT, quote_text=NO_REASON_TEXT, confidence=1.0, status="confirmed"))
        self._log("no_meaning", user_id=user_id, session_id=session_id, meaning_id=m.id, kind="no_meaning",
                  result="confirmed", detail=",".join(m.book_isbns), elapsed_ms=elapsed_ms)
        return self.confirmation(m.id, m)

    # ------------------------------------------------------------ 本人が書いた思い入れ（第5部 5.4）
    def add_written_meaning(self, user_id: str, isbn: str, text: str, utterance_id: str, *,
                            session_id: str | None = None, phase: str = "deep") -> dict:
        """思い入れのある本について本人が書いた文を、その本の evocation（確認待ち）にする（第5部 5.4）。
        理由（reason_text）と引用（quote_text）は書いた文のまま。LLM が作るのはテーマのラベル（label_max_chars 字以内）だけで、
        持ち主が1回確かめる（confirm）か直す（relabel）まで confirmed にしない。確認のカードを返す。"""
        text = text.strip()
        label = self.make_label(text)
        m = self.repo.create_meaning(user_id, MeaningIn(
            kind="evocation", utterance_ids=[utterance_id], book_isbns=[isbn], theme_label=label,
            reason_text=text, quote_text=text, confidence=1.0, phase=phase))
        self._log("written_meaning", user_id=user_id, session_id=session_id, meaning_id=m.id, isbn=isbn,
                  kind="evocation", detail=label)
        return self.confirmation(m.id, m)

    def make_label(self, text: str) -> str:
        """書いた文からテーマのラベルを作る（LLM）。作れなければ文の頭。"""
        n = self.s.label_max_chars
        try:
            out = call_json(self.llm, [LABEL_RULES.format(max_chars=n)], [{"role": "user", "content": text}],
                            LabelOut, json_schema=LABEL_SCHEMA, max_tokens=100, retries=self.s.llm_retries)
            label = _short(out.label, n)
            if label:
                return label
        except Exception as e:  # noqa: BLE001 - ラベルが作れなくても、本人が確かめるときに直せる
            logger.warning("思い入れのラベルを作れませんでした: %s", e)
        return _short(text, n)

    def relabel(self, meaning_id: str, label: str, *, confirm: bool = True, elapsed_ms: int | None = None) -> dict:
        """言葉を本人の言葉に直す（理由・引用の原文は変えない）。
          confirm = True  … 思い入れの確認のカード（第5部 5.4）の「直す」: ラベルを書き換えて、その意味づけを confirmed にする
          confirm = False … 確認の画面の「言葉を直す」（3.3）: 本のチェックはそのままで、ラベル（ラベルのない種類は理由）の
                            言い方だけを直す。直した文は Utterance（edit）に残して DERIVED_FROM でつなぐ"""
        label = _short(label, self.s.label_max_chars)
        if not label:
            raise ValueError("ラベルを入力してください")
        m = self.repo.get_meaning(meaning_id)
        if m.status != "proposed" or m.theme_ids or m.aligned_subjects:
            raise ValueError("確認待ちで、まだテーマにつないでいない意味づけだけ直せます")
        if not confirm:
            sid = self.repo.meaning_session(meaning_id)
            utt = self.repo.add_utterance(sid, "user", label, type="edit")
            if m.theme_label or m.kind in ("group", "evocation", "value"):
                self.repo.set_meaning_words(meaning_id, label=label, utterance_id=utt.id)
            else:   # connection・arrangement はラベルを持たないので、理由の言い方を直す
                self.repo.set_meaning_words(meaning_id, reason=label, utterance_id=utt.id)
            m = self.repo.get_meaning(meaning_id)
            self._log("confirm_book", user_id=m.user_id, meaning_id=m.id, kind=m.kind, result="words_edited",
                      detail=label, elapsed_ms=elapsed_ms)
            return {"meaning": self.confirmation(m.id, m), "unresolved": [], "concept_id": None}
        self.repo.set_theme_label(meaning_id, label)
        m, before = self.repo.decide_books(meaning_id, {i: "confirmed" for i, st in m.book_status.items()
                                                        if st == "proposed"})
        for i in m.book_status:
            self._log("confirm_book", user_id=m.user_id, meaning_id=m.id, isbn=i, kind=m.kind,
                      result="label_edited", detail=label, elapsed_ms=elapsed_ms)
        concept_id = self._on_confirmed(m) if m.status == "confirmed" and before != "confirmed" else None
        return {"meaning": self.confirmation(m.id, m), "unresolved": [], "concept_id": concept_id}

    def _rank(self, m: MeaningOut, direction: str, *, elapsed_ms: int | None = None) -> MeaningOut:
        """好きな順（preference）の本に、今の並び（段・位置）と向きから順位を付ける（ABOUT_BOOK.rank。1 がいちばん好き）。
        順位はその時点の並びで決め、あとで本を動かしても変えない（並びは時刻つきで残っている）。"""
        ranks = self.repo.set_preference_ranks(m.id, direction)
        self._log("preference_rank", user_id=m.user_id, meaning_id=m.id, kind=m.kind, choice=direction,
                  shown=len(ranks), detail=",".join(f"{i}:{r}" for i, r in sorted(ranks.items(), key=lambda x: x[1])),
                  elapsed_ms=elapsed_ms)
        return self.repo.get_meaning(m.id)

    # ------------------------------------------------------------ 確かめた直後: テーマの統合（3章）
    def _on_confirmed(self, m: MeaningOut) -> str | None:
        if m.theme_label and not m.theme_ids and not m.aligned_subjects and m.kind in ("evocation", "group", "value"):
            self.integrate_theme(m)
        if self.term_enricher:
            try:
                self.term_enricher(m)
            except Exception as e:  # noqa: BLE001 - 件名・検索語が作れなくても、確認は終わる
                logger.warning("件名・検索語を作る処理を始められませんでした: %s", e)
        if self.concept_writer and m.polarity == 1 and m.kind in CONCEPT_KINDS:
            isbns = [i for i, st in m.book_status.items() if st == "confirmed"]
            try:
                return self.concept_writer(m.user_id, isbns, self.label_of(m))
            except Exception as e:  # noqa: BLE001
                logger.warning("今のグラフの Concept に書けませんでした: %s", e)
        return None

    @property
    def _model(self) -> str:
        """埋め込みのモデル名。保存してある埋め込みも、このモデルのプロパティを読み書きする。"""
        return getattr(self.embedder, "model_name", None) or DEFAULT_MODEL

    def _enc(self, texts: list[str]) -> list[list[float]]:
        """テーマどうし・テーマと件名の比較（接頭辞なし）。"""
        return encode(self.embedder, texts, "semantic")

    def integrate_theme(self, m: MeaningOut) -> dict:
        """1. 件名と一致（正規化して同じ・埋め込みの類似度が閾値以上）→ ALIGNED_WITH
           2. 同じ利用者の既存のテーマと類似度が閾値以上 → そのテーマに EXPRESSES
           3. どちらでもない → 新しいテーマ"""
        label = m.theme_label or ""
        result: dict = {"mode": "new", "similarity": None, "target": None}
        model = self._model
        subjects = self.repo.subjects(model)
        exact = next((s for s in subjects if _norm(s["label"]) == _norm(label)), None)
        if exact:
            result = {"mode": "subject_exact", "similarity": 1.0, "target": exact["key"]}
        else:
            vec = self._enc([label])[0]
            missing = [s for s in subjects if not s["embedding"]]
            if missing:
                vecs = self._enc([s["label"] for s in missing])
                for s, v in zip(missing, vecs):
                    s["embedding"] = v
                self.repo.set_subject_embeddings([{"key": s["key"], "embedding": s["embedding"]} for s in missing], model)
            best_s = max(((cosine(vec, s["embedding"]), s) for s in subjects), default=(0.0, None), key=lambda x: x[0])
            themes = self.repo.user_themes(m.user_id, model)
            no_vec = [t for t in themes if not t["embedding"]]
            for t, v in zip(no_vec, self._enc([t["label"] for t in no_vec]) if no_vec else []):
                t["embedding"] = v
            best_t = max(((cosine(vec, t["embedding"]), t) for t in themes), default=(0.0, None), key=lambda x: x[0])
            if best_s[1] and best_s[0] >= self.s.subject_align_threshold:
                result = {"mode": "subject_embedding", "similarity": best_s[0], "target": best_s[1]["key"]}
            elif best_t[1] and best_t[0] >= self.s.theme_merge_threshold:
                result = {"mode": "existing_theme", "similarity": best_t[0], "target": best_t[1]["id"]}
            else:
                result = {"mode": "new", "similarity": max(best_s[0], best_t[0]), "target": str(uuid.uuid4()),
                          "embedding": vec}
            result["best_subject"] = best_s[0]
            result["best_theme"] = best_t[0]
        mode = {"subject_exact": "subject", "subject_embedding": "subject", "existing_theme": "existing"}.get(
            result["mode"], "new")
        # 件名とのつなぎ方を source に残す: 同じ文字なら exact、類似度なら embedding（score つき）（3.3）
        source = "exact" if result["mode"] == "subject_exact" else "embedding"
        self.repo.attach_theme(m.id, mode, key=result["target"], label=label, kind=m.theme_kind,
                               embedding=result.get("embedding"), model=model, source=source,
                               score=round(result["similarity"], 4) if result["mode"] == "subject_embedding" else None)
        self._log("theme_integration", user_id=m.user_id, meaning_id=m.id, kind=m.kind, result=result["mode"],
                  similarity=result["similarity"], detail=f"{label} → {result['target']}")
        logger.info("テーマの統合: %s → %s（%s, 類似度 %s）", label, result["target"], result["mode"], result["similarity"])
        return result

    # ------------------------------------------------------------ 拡張の提案（4章）
    def extension(self, meaning_id: str) -> dict | None:
        """拡張の提案の候補。答えていない（または「あとで」にした）提案があれば、それを出す。
        なければ、回数の制限（最大2回。2回目は1回目に accepted があったときだけ）の中で新しく選ぶ。なければ None。
        evocation を拡張して group を作ったあとは、その group について提案する（3.3）。
        点数 = max(① その本につながるほかの確定した意味づけのテーマとの類似度、② この意味づけのテーマのラベルと、
        その本の書名・件名・内容紹介（取ってあるものだけ）の各文との類似度の最大値) ＋ 配置のボーナス。LLM は使わない。"""
        group_id = self.repo.extended_by(meaning_id)
        if group_id:
            return self.extension(group_id)
        ctx = self.repo.extension_context(meaning_id, self._model)
        preference = bool(ctx) and ctx["kind"] == "arrangement" and self._is_preference(self.repo.get_meaning(meaning_id))
        if (not ctx or (ctx["kind"] not in EXTENSION_KINDS and not preference) or ctx["status"] != "confirmed"
                or ctx["invalid_at"] is not None):
            return None
        titles = {b["isbn"]: b["title"] for b in ctx["owned"]}
        label = _short(ctx["label"], 40)
        prompt = PREFERENCE_EXTENSION_TEXT if preference else EXTENSION_TEXT.format(label=label)
        open_items = [p for p in ctx["proposed"] if p["result"] in (None, "deferred")]
        if open_items:   # 答えていない提案は、提示したときと同じ順番・点数で出し直す
            rnd = max(p["round"] for p in open_items)
            open_items.sort(key=lambda p: (-(p["score"] or 0.0), p["isbn"]))
            return {"meaning_id": meaning_id, "round": rnd, "prompt": prompt, "label": label,
                    "books": [{"isbn": p["isbn"], "title": titles.get(p["isbn"], p["isbn"]), "score": p["score"]}
                              for p in open_items]}
        done = max((p["round"] for p in ctx["proposed"]), default=0)
        if done >= self.s.extension_max_rounds:
            return None
        if done >= 1 and not any(p["round"] == done and p["result"] == "accepted" for p in ctx["proposed"]):
            return None

        m = self.repo.get_meaning(meaning_id)
        excluded = set(m.book_status) | {p["isbn"] for p in ctx["proposed"]}
        tiers = {b["tier"] for b in ctx["books"] if b["tier"] is not None}
        neighbors = set(ctx["neighbors"])
        if preference:
            # 好きな順: 同じ段のほかの本をすべて示す（点数は使わない。きっかけが5冊ずつに分かれても、段全体を1つの順位にする）
            same_row = sorted((b for b in ctx["owned"] if b["isbn"] not in excluded and b["tier"] in tiers),
                              key=lambda b: b["isbn"])
            if not same_row:
                return None
            rnd = done + 1
            self.repo.record_extension_proposals(meaning_id, rnd, [{"isbn": b["isbn"], "score": 1.0} for b in same_row])
            self._log("extension_round", user_id=ctx["user_id"], meaning_id=meaning_id, kind=ctx["kind"], round=rnd,
                      shown=len(same_row), detail=",".join(f"{b['isbn']}:1.000:row" for b in same_row))
            return {"meaning_id": meaning_id, "round": rnd, "prompt": prompt, "label": label,
                    "books": [{"isbn": b["isbn"], "title": b["title"], "score": 1.0} for b in same_row]}
        base = (ctx["theme"] or {}).get("embedding") or (ctx["subject"] or {}).get("embedding")
        if not base:
            base = self._enc([ctx["label"] or ""])[0]
        cands = [b for b in ctx["owned"] if b["isbn"] not in excluded]
        need = [t for b in cands for t in b["themes"] if not t["embedding"] and t["label"]]
        if need:
            for t, v in zip(need, self._enc([t["label"] for t in need])):
                t["embedding"] = v
        # ②: テーマのラベルと、本の書名・件名・内容紹介の各文（意味づけのない本も候補にするため）
        texts = {b["isbn"]: self._book_texts(b) for b in cands}
        uniq = list(dict.fromkeys(t for ts in texts.values() for t in ts))
        label_vec = self._enc([ctx["label"] or ""])[0]
        vec = dict(zip(uniq, self._enc(uniq))) if uniq else {}
        scored = []
        for b in cands:
            by_theme = max((cosine(base, t["embedding"]) for t in b["themes"] if t["embedding"]), default=0.0)
            by_text = max((cosine(label_vec, vec[t]) for t in texts[b["isbn"]]), default=0.0)
            sim, via = (by_theme, "theme") if by_theme >= by_text else (by_text, "text")
            bonus = self.s.extension_bonus if (b["tier"] not in tiers or b["isbn"] not in neighbors) else 0.0
            scored.append((sim + bonus, via, b))
        scored.sort(key=lambda x: (-x[0], x[2]["isbn"]))
        picks = [x for x in scored if x[0] >= self.s.extension_threshold][: self.s.extension_max_books]
        if not picks:
            return None
        rnd = done + 1
        self.repo.record_extension_proposals(meaning_id, rnd,
                                             [{"isbn": b["isbn"], "score": round(s, 4)} for s, _, b in picks])
        # どちらで出たか（theme = ①、text = ②）もログに残す（3.5）
        self._log("extension_round", user_id=ctx["user_id"], meaning_id=meaning_id, kind=ctx["kind"], round=rnd,
                  shown=len(picks), detail=",".join(f"{b['isbn']}:{s:.3f}:{via}" for s, via, b in picks))
        return {"meaning_id": meaning_id, "round": rnd, "prompt": prompt, "label": label,
                "books": [{"isbn": b["isbn"], "title": b["title"], "score": round(s, 4)} for s, _, b in picks]}

    @staticmethod
    def _book_texts(b: dict) -> list[str]:
        """拡張の提案の点数②に使う、本の書名・件名・内容紹介の各文（取ってあるものだけ）。"""
        out = [(b.get("title") or "").strip()] + [s for s in (b.get("subjects") or []) if s]
        out += [x.strip() for x in _SENTENCE.split(b.get("description") or "") if x and x.strip()]
        return [t for t in out if t]

    def decide_extension(self, meaning_id: str, *, accepted: list[str] | None = None, deferred: bool = False,
                         elapsed_ms: int | None = None) -> dict:
        """拡張の提案への答え。チェックした本は accepted、チェックしなかった本は declined、「あとで」は deferred。
        選んだ操作は type=selection の発話にして DERIVED_FROM でつなぐ。accepted の本は kind ごとに（3.3）:
          group     … その本の ABOUT_BOOK を confirmed で足す
          evocation … もとの evocation は変えず、もとの本とチェックした本で新しい group を confirmed で作る
                      （テーマ・理由・根拠の発話を引き継ぎ、(新しい group)-[:EXTENDS]->(もとの evocation)。次の提案は group に）"""
        group_id = self.repo.extended_by(meaning_id)
        if group_id:
            return self.decide_extension(group_id, accepted=accepted, deferred=deferred, elapsed_ms=elapsed_ms)
        ctx = self.repo.extension_context(meaning_id, self._model)
        if not ctx:
            raise ValueError(f"Meaning {meaning_id!r} がありません")
        open_items = [p for p in ctx["proposed"] if p["result"] in (None, "deferred")]
        if not open_items:
            raise ValueError("答える拡張の提案がありません")
        rnd = max(p["round"] for p in open_items)
        open_isbns = [p["isbn"] for p in open_items]
        if deferred:
            results = {i: "deferred" for i in open_isbns}
        else:
            acc = set(accepted or [])
            unknown = acc - set(open_isbns)
            if unknown:
                raise ValueError(f"提案していない本です: {sorted(unknown)}")
            results = {i: ("accepted" if i in acc else "declined") for i in open_isbns}
        self.repo.decide_extension(meaning_id, results)
        out_id = meaning_id
        if not deferred and acc:
            titles = {b["isbn"]: b["title"] for b in ctx["owned"]}
            sid = self.repo.meaning_session(meaning_id)
            label = _short(ctx["label"], 40)
            utts = [self.repo.add_utterance(sid, "user", f"『{_short_title(titles.get(i, i))}』も『{label}』に当てはまる",
                                            type="selection") for i in open_isbns if i in acc]
            if ctx["kind"] == "evocation":
                out_id = self._group_from_evocation(meaning_id, [i for i in open_isbns if i in acc], [u.id for u in utts])
            else:
                for isbn, utt in zip([i for i in open_isbns if i in acc], utts):
                    self.repo.add_book_to_meaning(meaning_id, isbn, utt.id)
                m = self.repo.get_meaning(meaning_id)
                if self._is_preference(m):   # 好きな順に本が足されたら、今の並びから順位を付け直す
                    self._rank(m, m.direction or "left", elapsed_ms=elapsed_ms)
                elif self.concept_writer and m.polarity == 1 and m.kind in CONCEPT_KINDS:
                    try:
                        self.concept_writer(m.user_id, sorted(acc), self.label_of(m))
                    except Exception as e:  # noqa: BLE001
                        logger.warning("今のグラフの Concept に書けませんでした: %s", e)
        counts = {k: sum(1 for v in results.values() if v == k) for k in ("accepted", "declined", "deferred")}
        self._log("extension_answer", user_id=ctx["user_id"], meaning_id=meaning_id, kind=ctx["kind"], round=rnd,
                  shown=len(open_isbns), elapsed_ms=elapsed_ms,
                  detail=f"group:{out_id}" if out_id != meaning_id else None, **counts)
        return {"meaning": self.confirmation(out_id), "round": rnd, "results": results,
                "extended_from": meaning_id if out_id != meaning_id else None}

    def _group_from_evocation(self, evocation_id: str, accepted: list[str], utterance_ids: list[str]) -> str:
        """evocation の拡張: もとの本とチェックした本で新しい group を confirmed で作り、EXTENDS でつなぐ（3.3）。
        もとの evocation は書き換えない。テーマ・理由・根拠の発話はもとのものを引き継ぐ。"""
        e = self.repo.get_meaning(evocation_id)
        books = [i for i, st in e.book_status.items() if st == "confirmed"] + [i for i in accepted
                                                                              if i not in e.book_status]
        g = self.repo.create_meaning(e.user_id, MeaningIn(
            kind="group", polarity=e.polarity, book_isbns=books,
            utterance_ids=list(dict.fromkeys(list(e.utterance_ids) + utterance_ids)),
            theme_label=e.theme_label or e.reason_text or "", theme_kind=e.theme_kind,
            reason_text=e.reason_text, quote_text=e.quote_text, confidence=e.confidence,
            phase=e.phase, status="confirmed"))
        self.repo.link_extends(g.id, evocation_id)
        self._on_confirmed(self.repo.get_meaning(g.id))
        return g.id

    # ------------------------------------------------------------ 確かめたあとの分け直し（3.3）
    def _editable(self, meaning_id: str) -> MeaningOut:
        m = self.repo.get_meaning(meaning_id)
        if m.status != "confirmed" or m.invalid_at is not None:
            raise ValueError("確かめた意味づけだけ変えられます")
        if m.kind not in ("group", "evocation") and not self._is_preference(m):
            raise ValueError("まとまり・本の意味・好きな順だけ変えられます")
        if m.polarity != 1:
            raise ValueError("否定の意味づけは変えられません")
        return m

    def addable_books(self, meaning_id: str) -> dict:
        """「本を足す」で選べる本: 本棚の本のうち、この意味づけにまだ入っていない本（段・位置の順）。"""
        group_id = self.repo.extended_by(meaning_id)
        m = self._editable(group_id or meaning_id)
        inside = {i for i, st in m.book_status.items() if st != "rejected"}
        return {"meaning_id": m.id, "label": _short(self.label_of(m), 40),
                "books": [{"isbn": b["isbn"], "title": b["title"], "tier": b["tier"]}
                          for b in self.repo.shelf_books(m.user_id) if b["isbn"] not in inside]}

    def add_books(self, meaning_id: str, isbns: list[str], *, elapsed_ms: int | None = None) -> dict:
        """持ち主が自分で選んだ本を、同じ分類として足す（拡張の提案とは別に、本棚のどの本でも選べる）。
        選んだ操作は type=selection の発話にして DERIVED_FROM でつなぐ。evocation に足すと、拡張の提案と同じく
        もとの本と足した本で新しい group を作る（EXTENDS）。好きな順に足したら、今の並びから順位を付け直す。"""
        group_id = self.repo.extended_by(meaning_id)
        m = self._editable(group_id or meaning_id)
        isbns = list(dict.fromkeys(i for i in isbns or [] if i))
        if not isbns:
            raise ValueError("足す本を選んでください")
        allowed = {b["isbn"] for b in self.addable_books(m.id)["books"]}
        unknown = [i for i in isbns if i not in allowed]
        if unknown:
            raise ValueError(f"足せない本です: {unknown}")
        titles = self._titles(m.user_id)
        sid = self.repo.meaning_session(m.id)
        label = _short(self.label_of(m), 40)
        utts = [self.repo.add_utterance(sid, "user", f"『{_short_title(titles.get(i, i))}』も『{label}』に当てはまる",
                                        type="selection") for i in isbns]
        out_id = m.id
        if m.kind == "evocation":
            out_id = self._group_from_evocation(m.id, isbns, [u.id for u in utts])
        else:
            for isbn, utt in zip(isbns, utts):
                self.repo.add_book_to_meaning(m.id, isbn, utt.id)
            m2 = self.repo.get_meaning(m.id)
            if self._is_preference(m2):
                self._rank(m2, m2.direction or "left", elapsed_ms=elapsed_ms)
            elif self.concept_writer and m2.kind in CONCEPT_KINDS:
                try:
                    self.concept_writer(m2.user_id, isbns, self.label_of(m2))
                except Exception as e:  # noqa: BLE001
                    logger.warning("今のグラフの Concept に書けませんでした: %s", e)
        self._log("add_books", user_id=m.user_id, meaning_id=m.id, kind=m.kind, shown=len(isbns),
                  detail=",".join(isbns) + (f";group:{out_id}" if out_id != m.id else ""), elapsed_ms=elapsed_ms)
        return {"meaning": self.confirmation(out_id), "added": isbns,
                "extended_from": m.id if out_id != m.id else None}

    def refine(self, meaning_id: str, isbns: list[str], label: str, *, elapsed_ms: int | None = None) -> dict:
        """確かめたまとまりの一部の本を、もっと細かい分類として分ける（例:「ホラー」の中の「和ホラー」）。
        もとのまとまりはそのまま残し（入れ子）、選んだ本で新しい意味づけを confirmed で作って
        (新しい)-[:REFINES]->(もと) でつなぐ。2冊以上なら group、1冊なら evocation。
        名前（label）は持ち主が入力した言葉で、Utterance（edit）に残して根拠にする。"""
        group_id = self.repo.extended_by(meaning_id)
        m = self._editable(group_id or meaning_id)
        if m.kind != "group":
            raise ValueError("細かく分けられるのは、2冊以上のまとまりだけです")
        label = _short((label or "").strip(), self.s.label_max_chars)
        if not label:
            raise ValueError("分けたまとまりの名前を入力してください")
        mine = [i for i, st in m.book_status.items() if st == "confirmed"]
        isbns = list(dict.fromkeys(i for i in isbns or [] if i))
        if not isbns:
            raise ValueError("分ける本を選んでください")
        unknown = [i for i in isbns if i not in mine]
        if unknown:
            raise ValueError(f"このまとまりにない本です: {unknown}")
        if len(isbns) >= len(mine):
            raise ValueError("まとまりの一部の本を選んでください（全部なら「言葉を直す」を使います）")
        sid = self.repo.meaning_session(m.id)
        utt = self.repo.add_utterance(sid, "user", label, type="edit")
        child = self.repo.create_meaning(m.user_id, MeaningIn(
            kind="group" if len(isbns) >= 2 else "evocation", polarity=1, book_isbns=isbns,
            utterance_ids=[utt.id] + [u for u in m.utterance_ids if u != utt.id],
            theme_label=label, theme_kind=m.theme_kind, reason_text=label, quote_text=label, confidence=1.0,
            phase=m.phase, status="confirmed"))
        self.repo.link_refines(child.id, m.id)
        concept_id = self._on_confirmed(self.repo.get_meaning(child.id))
        self._log("refine", user_id=m.user_id, meaning_id=m.id, kind=child.kind, shown=len(isbns),
                  detail=f"{child.id};{label};" + ",".join(isbns), elapsed_ms=elapsed_ms)
        return {"meaning": self.confirmation(m.id), "new_meaning": self.confirmation(child.id),
                "concept_id": concept_id}

    VAGUE_TEXT = "なんとなく並べている"
    REST_CHOICES = ("vague", "keep")

    def answer_rest(self, meaning_id: str, isbns: list[str], choice: str, *, elapsed_ms: int | None = None) -> dict:
        """細分化のあとの「残りの本は、どうですか？」への答え（3.3）。isbns は、まだ細かく分けていない残りの本。
          vague … なんとなく並べている: 残りの本で arrangement（reason_type = other。曖昧な並べ方）を confirmed で作り、
                   REFINES でもとのまとまりにつなぐ。推薦の起点・根拠には使わない。もとのまとまりには入ったまま
          keep  … このままでよい: 何も作らない（ログだけ）
        「名前を付けて分ける」は refine を使う。"""
        if choice not in self.REST_CHOICES:
            raise ValueError(f"choice は {list(self.REST_CHOICES)} のどれかです")
        group_id = self.repo.extended_by(meaning_id)
        m = self._editable(group_id or meaning_id)
        mine = [i for i, st in m.book_status.items() if st == "confirmed"]
        isbns = list(dict.fromkeys(i for i in isbns or [] if i))
        if not isbns:
            raise ValueError("残りの本がありません")
        unknown = [i for i in isbns if i not in mine]
        if unknown:
            raise ValueError(f"このまとまりにない本です: {unknown}")
        if choice == "vague" and len(isbns) < 2:   # arrangement は2冊以上（1冊なら「このままでよい」か名前を付ける）
            raise ValueError("「なんとなく並べている」は、残りの本が2冊以上のときに選べます")
        out: dict = {"choice": choice, "meaning": self.confirmation(m.id)}
        if choice == "vague":
            titles = self._titles(m.user_id)
            sid = self.repo.meaning_session(m.id)
            names = "".join(f"『{_short_title(titles.get(i, i))}』" for i in isbns)
            utt = self.repo.add_utterance(sid, "user", f"{names}は、{self.VAGUE_TEXT}", type="selection")
            a = self.repo.create_meaning(m.user_id, MeaningIn(
                kind="arrangement", polarity=1, book_isbns=isbns, utterance_ids=[utt.id],
                reason_text=self.VAGUE_TEXT, quote_text=self.VAGUE_TEXT, reason_type="other", confidence=1.0,
                phase=m.phase, status="confirmed"))
            self.repo.link_refines(a.id, m.id)
            out["new_meaning"] = self.confirmation(a.id)
        self._log("refine_rest", user_id=m.user_id, meaning_id=m.id, kind=m.kind, result=choice, shown=len(isbns),
                  detail=",".join(isbns), elapsed_ms=elapsed_ms)
        return out

    def deferred_extension(self, user_id: str) -> dict | None:
        """「あとで」にした拡張の提案のうち、いちばん新しいもの（次の対話の最初に出す）。"""
        items = self.repo.deferred_extensions(user_id)
        return self.extension(items[0]["meaning_id"]) if items else None
