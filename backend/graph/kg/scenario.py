"""意味づけの反映のシナリオ（docs/meaning_method.md の8章の「テストのシナリオ」）。

テスト（tests/kg/test_meaning_service.py）と、手で再現するサンプルデータ投入（scripts/kg_seed_meaning_scenario.py）で使う。
LLM と埋め込みは決まった値を返すものにする（LLM の出力はモックで固定する）。

本棚（1人1つ。「棚1」「棚2」は段）:
  段1: 『広辞苑』『夜と霧』『嫌われる勇気』『君たちはどう生きるか』『深夜特急』（『広辞苑』と『夜と霧』が隣り合う）
  段2: 『旅をする木』『7つの習慣』『ノルウェイの森』
すでに確定しているテーマ（別の対話で）:
  『旅をする木』→「しんどいときに読む」、『7つの習慣』→「自分を変えたいとき」、『ノルウェイの森』→「喪失の時期」
対話:
  U1「就活でうまくいかなかったとき、立ち直るきっかけになった本たちです。深夜特急は、逃げたくなったときに読んでました」
  U2「自分の価値は他人の評価で決まらない、と思えたところです」
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone

from .config import MeaningSettings
from .embedding import FixedEmbedder
from .models import AuthorIn, BookIn, MeaningIn, PersonIn, ShelfStateIn

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
USER = "U-SCENARIO"
SHELF = "U-SCENARIO"

BOOKS = {
    "広辞苑": "9780000100001", "夜と霧": "9780000100002", "嫌われる勇気": "9780000100003",
    "君たちはどう生きるか": "9780000100004", "深夜特急": "9780000100005",
    "旅をする木": "9780000100006", "7つの習慣": "9780000100007", "ノルウェイの森": "9780000100008",
}
TIERS = [["広辞苑", "夜と霧", "嫌われる勇気", "君たちはどう生きるか", "深夜特急"],
         ["旅をする木", "7つの習慣", "ノルウェイの森"]]

U1 = "就活でうまくいかなかったとき、立ち直るきっかけになった本たちです。深夜特急は、逃げたくなったときに読んでました"
U2 = "自分の価値は他人の評価で決まらない、と思えたところです"
M1_THEME = "就活で落ち込んだ時期の支え"
M2_THEME = "逃げたくなったとき"
M3_THEME = "自分の価値は他人の評価で決まらない"
REPHRASED = "現実から少し離れたかったときの本"
PRIOR_THEMES = {"旅をする木": "しんどいときに読む", "7つの習慣": "自分を変えたいとき", "ノルウェイの森": "喪失の時期"}

# M1 のテーマとの類似度（コサイン）。ほかのテーマどうしはほぼ直交させる
SIMILARITY_TO_M1 = {
    "しんどいときに読む": 0.80,      # 拡張の提案の1番目（別の段のボーナス 0.1 で 0.90）
    "自分を変えたいとき": 0.55,      # 0.65
    "喪失の時期": 0.52,              # 0.62
    REPHRASED: 0.61,                 # 深夜特急は M1 の本と同じ段で隣り合うのでボーナスなし → 0.61（4番目 → 2回目に出る）
}
DIM = 32


def scenario_settings() -> MeaningSettings:
    """仕様の値（設定ファイルの値には左右されない）。1回に提示するのは上位3冊（仕様の「上位3〜5冊」の範囲）。"""
    return MeaningSettings(subject_align_threshold=0.85, theme_merge_threshold=0.85, extension_threshold=0.6,
                           extension_bonus=0.1, extension_max_books=3, extension_max_rounds=2)


def scenario_embedder() -> FixedEmbedder:
    def unit(axis: int) -> list[float]:
        v = [0.0] * DIM
        v[axis] = 1.0
        return v

    vectors = {M1_THEME: unit(0)}
    for k, (label, c) in enumerate(SIMILARITY_TO_M1.items(), start=1):
        v = [0.0] * DIM
        v[0], v[k] = c, math.sqrt(1 - c * c)
        vectors[label] = v
    for k, label in enumerate([M2_THEME, M3_THEME, "紀行"], start=10):
        vectors[label] = unit(k)
    return FixedEmbedder(vectors, dim=DIM)


class ScenarioLLM:
    """LLM の出力を固定する（抽出・言い直しの候補）。invalid_first=True なら最初に不正な JSON を返す。"""

    def __init__(self, invalid_first: int = 0) -> None:
        self.invalid_first = invalid_first
        self.calls: list[str] = []

    def chat(self, system_blocks, messages, max_tokens=1000, json_schema=None) -> str:
        props = (json_schema or {}).get("properties", {})
        kind = "extract" if "meanings" in props else "rephrase" if "options" in props else "other"
        self.calls.append(kind)
        if self.invalid_first > 0:
            self.invalid_first -= 1
            return '{"meanings": [{"kind": "group", "books": ["B99"]}]}' if kind == "extract" else "{}"
        content = messages[0]["content"]
        if kind == "rephrase":
            return json.dumps({"options": [REPHRASED, "逃げ出したかったときの本"]}, ensure_ascii=False)

        def bid(title: str) -> str:
            return re.search(rf"^- (B\d+)『{re.escape(title)}", content, flags=re.M).group(1)

        return json.dumps({"meanings": [
            {"kind": "group", "polarity": 1, "books": [bid("嫌われる勇気"), bid("夜と霧"), bid("君たちはどう生きるか")],
             "theme": {"label": M1_THEME, "kind": "period"}, "reason": "立ち直るきっかけになった本",
             "utterances": ["U1"], "quote": "立ち直るきっかけになった本たちです", "confidence": 0.9},
            {"kind": "evocation", "polarity": 1, "books": [bid("深夜特急")],
             "theme": {"label": M2_THEME, "kind": "emotion"}, "reason": "逃げたくなったときに読んだ",
             "utterances": ["U1"], "quote": "深夜特急は、逃げたくなったときに読んでました", "confidence": 0.8},
            {"kind": "value", "polarity": 1, "books": [],
             "theme": {"label": M3_THEME, "kind": "value"}, "reason": "価値は他人の評価で決まらない",
             "utterances": ["U2"], "quote": "自分の価値は他人の評価で決まらない", "confidence": 0.7},
        ]}, ensure_ascii=False)


def build(repo, svc, *, at: datetime = T0) -> str:
    """本棚・既存のテーマ・対話を入れ、対話の Session ID を返す（抽出はまだしない）。"""
    for title, isbn in BOOKS.items():
        repo.upsert_book(BookIn(isbn=isbn, title=title,
                                authors=[AuthorIn(person=PersonIn(name=f"{title}の著者"), order=0)]))
    repo.upsert_user(USER, "proposed")
    repo.upsert_shelf(USER, SHELF, "シナリオの本棚")
    for isbn in BOOKS.values():
        repo.add_ownership(USER, isbn, since=at)
    repo.update_shelf_state(ShelfStateIn(user_id=USER, shelf_id=SHELF, at=at,
                                         tiers=[[BOOKS[t] for t in row] for row in TIERS]))
    # 別の対話で確定済みのテーマ
    prior = repo.create_session(USER, session_id="S-PRIOR", started_at=at)
    for k, (title, label) in enumerate(PRIOR_THEMES.items()):
        u = repo.add_utterance(prior.id, "user", f"『{title}』は{label}本です", utterance_id=f"UT-PRIOR-{k}",
                               created_at=at + timedelta(minutes=k))
        m = repo.create_meaning(USER, MeaningIn(kind="evocation", book_isbns=[BOOKS[title]], utterance_ids=[u.id],
                                                theme_label=label, theme_kind="emotion", reason_text=label,
                                                quote_text=f"{label}本", status="confirmed"),
                                at=at + timedelta(minutes=k))
        svc.integrate_theme(m)
    # 今回の対話
    s = repo.create_session(USER, session_id="S-SCENARIO", started_at=at + timedelta(minutes=10))
    repo.add_utterance(s.id, "system", "この行の本は、どんな考えで並べましたか？", utterance_id="UT-S1",
                       created_at=at + timedelta(minutes=10))
    repo.add_utterance(s.id, "user", U1, utterance_id="UT-U1", created_at=at + timedelta(minutes=11))
    repo.add_utterance(s.id, "system", "立ち直るきっかけになったのは、どんなところですか？", utterance_id="UT-S2",
                       created_at=at + timedelta(minutes=12))
    repo.add_utterance(s.id, "user", U2, utterance_id="UT-U2", created_at=at + timedelta(minutes=13))
    return s.id
