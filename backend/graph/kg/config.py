"""知識グラフの設定ファイルの読み込み。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_WEIGHTS_PATH = Path(__file__).resolve().parents[2] / "config" / "question_weights.json"


@dataclass(frozen=True)
class QuestionWeights:
    """説明可能度 = 同じ著者の数×author ＋ 同じ件名の数×subject ＋ 同じシリーズの数×series"""
    author: float = 3.0
    subject: float = 2.0
    series: float = 3.0


DEFAULT_MEANING_PATH = Path(__file__).resolve().parents[2] / "config" / "meaning.json"


@dataclass(frozen=True)
class MeaningSettings:
    """意味づけの反映の設定（backend/config/meaning.json。環境変数 KG_MEANING_SETTINGS で変更可）。"""
    embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    subject_align_threshold: float = 0.85   # テーマのラベルと件名の類似度がこれ以上なら ALIGNED_WITH
    theme_merge_threshold: float = 0.85     # 同じ利用者の既存のテーマとの類似度がこれ以上なら、そのテーマにつなぐ
    extension_threshold: float = 0.6        # 拡張の提案に出す点数の下限
    extension_bonus: float = 0.1            # 別の段にある・この意味づけの本と隣り合っていない本に足す点数
    extension_max_books: int = 5            # 1回に提示する本の数の上限
    extension_max_rounds: int = 2           # 1つの意味づけについての提案の回数の上限
    label_max_chars: int = 20               # テーマのラベル・理由の文字数の上限
    llm_retries: int = 2                    # LLM の出力が不正なときに出し直させる回数


def load_meaning_settings(path: str | os.PathLike | None = None) -> MeaningSettings:
    p = Path(path or os.environ.get("KG_MEANING_SETTINGS") or DEFAULT_MEANING_PATH)
    data = json.loads(p.read_text(encoding="utf-8"))
    fields = MeaningSettings.__dataclass_fields__
    return MeaningSettings(**{k: v for k, v in data.items() if k in fields})


def load_question_weights(path: str | os.PathLike | None = None) -> QuestionWeights:
    """設定ファイル（既定は backend/config/question_weights.json。環境変数 KG_QUESTION_WEIGHTS で変更可）。"""
    p = Path(path or os.environ.get("KG_QUESTION_WEIGHTS") or DEFAULT_WEIGHTS_PATH)
    data = json.loads(p.read_text(encoding="utf-8"))
    return QuestionWeights(**{k: float(data[k]) for k in ("author", "subject", "series") if k in data})


DEFAULT_DIALOGUE_PATH = Path(__file__).resolve().parents[2] / "config" / "dialogue.json"


@dataclass(frozen=True)
class DialogueSettings:
    """2段階の対話の設定（backend/config/dialogue.json。環境変数 KG_DIALOGUE_SETTINGS で変更可。第5部 5.7）。"""
    cluster_size: int = 4                # まとまりの冊数（段ごとに左から区切る）
    explainable_threshold: float = 3.0   # 書誌で説明できる度合いがこれ以上のまとまりは問わない（仮）
    max_turns_per_cluster: int = 2       # 1つのまとまりで深掘りする往復の上限
    phase1_time_limit_min: float = 25.0  # 第1段階の上限時間（分。仮）
    cherished_candidates: int = 3        # 第2段階で示す思い入れの本の候補の数
    max_turns_phase2: int = 3            # 第2段階で深掘りする往復の上限


def load_dialogue_settings(path: str | os.PathLike | None = None) -> DialogueSettings:
    p = Path(path or os.environ.get("KG_DIALOGUE_SETTINGS") or DEFAULT_DIALOGUE_PATH)
    if not p.exists():
        return DialogueSettings()
    data = json.loads(p.read_text(encoding="utf-8"))
    fields = DialogueSettings.__dataclass_fields__
    return DialogueSettings(**{k: v for k, v in data.items() if k in fields})


DEFAULT_RECOMMEND_PATH = Path(__file__).resolve().parents[2] / "config" / "recommend.json"


@dataclass(frozen=True)
class RecommendSettings:
    """推薦の設定（backend/config/recommend.json。環境変数 KG_RECOMMEND_SETTINGS で変更可）。
    score = w1×意味づけの強さ + w2×書誌的な近さ + w4×内容の合い方 − w3×重複ペナルティ（第4部 改訂版 4.3）"""
    w1: float = 1.0
    w2: float = 0.6
    w3: float = 0.3
    w4: float = 0.8                    # 内容の合い方（意味づけの文と内容紹介の埋め込みの類似度）
    half_life_days: float = 30.0       # 使わない（改訂版 4.3: 1回の実験の中では差が出ないため、減衰なし）
    value_bonus: float = 0.2           # 価値観（value）と同じテーマなら強さに足す
    cherished_bonus: float = 0.2       # 思い入れの本（CHERISHES）を含むテーマなら強さに足す（第4部 4.3）
    max_cherished_anchor: int = 1      # 思い入れの本を起点にする推薦の上限（3冊のうち）
    max_seed_nodes: int = 10           # NDL で探すノード（書誌ノード・件名・検索語）の数の上限（1つ3秒以上かかる）
    search_per_node: int = 30          # 1つのノードで NDL から取ってくる本の数
    keep_per_node: int = 10            # そのうち、出版年の新しい順に並べて残す本の数（NDL が五十音順で返す偏りを減らす）
    ndc_only_when_fewer_than: int = 20 # 著者・件名・検索語で見つかった候補がこの冊数より少ないときだけ分類（NDC）でも探す
    max_per_author: int = 3            # 1人の著者から残す候補の数の上限（著者に偏らないように）
    candidate_cache_hours: float = 24  # 段階A の検索結果を使い回す時間（意味づけを確かめた時点で裏で先に探しておく）
    subjects_per_meaning: int = 3      # 意味づけの中身から作る件名の候補の数（graph/kg/meaning_terms.py）
    terms_per_meaning: int = 5         # 意味づけの中身から作る検索語の数
    top_n: int = 20                    # 段階C（LLM）に渡す候補の数
    max_same_author_top10: int = 2     # 上位10件に並べてよい同じ著者の本の数
    pick: int = 3                      # 推薦する本の数
    llm_retries: int = 2               # 検証に通る推薦がそろわないときに LLM へ出し直させる回数
    reason_max_chars: int = 80
    min_fit: float = 0.30              # 意味の経路だけの候補・link_type=content の推薦に要る内容の合い方
    min_quote_chars: int = 6           # 理由の「」の中と quoted_text の最低字数
    description_retry_days: float = 7  # 内容紹介が取れなかった本を、次に取りに行くまでの日数
    rejected_path_penalty: float = 0.5 # 「いらない」と答えた推薦と同じ経路（起点と経由ノード）の得点に掛ける値


def load_recommend_settings(path: str | os.PathLike | None = None) -> RecommendSettings:
    p = Path(path or os.environ.get("KG_RECOMMEND_SETTINGS") or DEFAULT_RECOMMEND_PATH)
    data = json.loads(p.read_text(encoding="utf-8"))
    fields = RecommendSettings.__dataclass_fields__
    return RecommendSettings(**{k: v for k, v in data.items() if k in fields})
