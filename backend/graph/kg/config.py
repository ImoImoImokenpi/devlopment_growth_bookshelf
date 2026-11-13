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
