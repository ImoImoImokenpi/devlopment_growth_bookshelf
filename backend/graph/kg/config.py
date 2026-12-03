"""知識グラフの設定ファイルの読み込み。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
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
    explainable_threshold: float = 3.0   # 隣り合う2冊が「説明できる」（同じ著者×3＋同じ件名×2＋同じシリーズ×3）の下限（仮）
    color_delta_e: float = 20.0          # 表紙の色が近い（Lab の ΔE）の上限（仮）
    transition_min_run: int = 2          # 変わり目の両側の並びの最小冊数
    design_min_run: int = 3              # デザインとしての並びの最小冊数
    genre_min_run: int = 3               # ジャンルに関する並びの最小冊数
    author_min_run: int = 2              # 著者でそろえた並びの最小冊数
    density_min_books: int = 4           # 本の密度: 同じ分類（NDC 上3桁）の本の最小冊数（仮）
    density_ratio: float = 0.3           # 本の密度: 本棚全体に占める割合の下限（仮）
    max_cue_books: int = 5               # 1つのきっかけに出す本の上限
    max_turns_per_cue: int = 2           # 1つのきっかけで深掘りする往復の上限
    free_selection: bool = True          # 第1段階のあとに、持ち主が本棚で本を選んで話す段階を入れる（2026-12-02）
    system_cues: bool = False            # システムがまとまりを順に聞く第1段階を行うか。False なら最初から本棚で選んで話す（2026-12-02）
    phase1_time_limit_min: float | None = 20.0   # 第1段階の上限時間（分。対話の開始から、確認の時間を含む。仮）。None なら上限なし
    cherished_candidates: int = 3        # 第2段階で示す思い入れの本の候補の数
    banned_words: tuple[str, ...] = ("浮い", "変わり目", "ジャンル", "分野", "著者", "作家", "同じ作", "色", "デザイン",
                                     "集め", "まとめ", "シリーズ", "分類", "多く集め", "たくさん並")   # 問いに出さない言葉（5.5）
    allowed_words: tuple[str, ...] = ("色々", "いろいろ", "景色", "特色")   # 禁止語の判定の前に除く語（5.5。予備実験で集める）
    bridge_max_chars: int = 40           # つなぎの一言の上限
    followup_max_chars: int = 80         # 深掘りの問いの上限


def load_dialogue_settings(path: str | os.PathLike | None = None) -> DialogueSettings:
    p = Path(path or os.environ.get("KG_DIALOGUE_SETTINGS") or DEFAULT_DIALOGUE_PATH)
    if not p.exists():
        return DialogueSettings()
    data = json.loads(p.read_text(encoding="utf-8"))
    fields = DialogueSettings.__dataclass_fields__
    for key in ("banned_words", "allowed_words"):
        if isinstance(data.get(key), list):
            data[key] = tuple(data[key])
    return DialogueSettings(**{k: v for k, v in data.items() if k in fields})


DEFAULT_RECOMMEND_PATH = Path(__file__).resolve().parents[2] / "config" / "recommend.json"


@dataclass(frozen=True)
class RecommendSettings:
    """推薦の設定（backend/config/recommend.json。環境変数 KG_RECOMMEND_SETTINGS で変更可）。
    docs/育つ本棚_実装定義.md 第4部 4.12。関連度 = 正規化した項（意味づけの強さ・書誌的な近さ・内容の合い方）の
    等しい重みの平均。3冊は MMR と制約で機械的に選ぶ。"""
    embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"   # 照合の第1段（4.3）
    # 観点（4.1）
    facets_per_meaning: int = 5        # 意味づけ1つから作る観点の数の上限
    subjects_per_facet: int = 2        # 観点1つの NDLSH 件名の候補の数
    terms_per_facet: int = 3           # 観点1つの検索語の数
    # 候補生成（4.2）
    search_per_query: int = 30         # 1つの問い合わせで NDL から取ってくる本の数
    per_facet_k: int = 8               # 観点1つから残す本の数
    keep_per_node: int = 10            # 書誌の道でノード1つから残す本の数（出版年の新しい順）
    ndc_only_when_fewer_than: int = 20 # 候補がこの冊数より少ないときだけ分類（NDC）でも探す
    max_per_author: int = 3            # 1人の著者から残す候補の数の上限
    candidate_cache_hours: float = 24  # 段階A の検索結果を使い回す時間
    background_wait_seconds: float = 300  # 推薦の前に、裏の観点の生成と先回りの検索が終わるのを待つ最大の秒数
    # 並行（結果は変えない。順番に処理したときと同じ結果になる）。既定の1は順番に（テスト）。config/recommend.json で増やす
    parallel_search: int = 1           # NDL の検索を同時に投げる数（投げる間隔は ndl.MIN_INTERVAL のまま）
    parallel_llm: int = 1              # 照合の判定・理由を同時に書かせる数
    # 照合（4.3）
    stage1_floor: float = 0.2          # 第1段（埋め込み）の値の下限（意味の道だけで来た候補）
    stage1_keep: int = 30              # 意味づけごとに第2段へ進める上位の数
    stage2_max_per_run: int = 60       # 1回の推薦で第2段（LLM の判定）を新しく呼ぶ回数の上限（判定は使い回す）
    # 得点（4.4.1）
    value_bonus: float = 0.2           # 価値観（value）と同じテーマなら強さに足す
    cherished_bonus: float = 0.2       # 思い入れの本（CHERISHES）を含むテーマなら強さに足す
    preference_bonus: float = 0.2      # 好きな順の本を起点にした経路の強さに足す（1位で満額、下位ほど小さい。仮。4.4.1）
    # 型による探し方（4.4.1）: 意味づけの本が当たる並び方の型（dialogue_plan.detect_patterns）ごとに、どの道の経路の強さに
    # いくつ足すか。道は書誌の関係（WRITTEN_BY など）か meaning（意味の道）。複数の型に当たれば、道ごとに大きいほう。仮の値
    pattern_route_bonus: dict = field(default_factory=lambda: {
        "author": {"WRITTEN_BY": 0.2, "PART_OF_SERIES": 0.2},
        "genre": {"HAS_SUBJECT": 0.2, "CLASSIFIED_AS": 0.2},
        "density": {"HAS_SUBJECT": 0.1, "CLASSIFIED_AS": 0.1},
        "design": {"meaning": 0.2},
        "interest": {"meaning": 0.2},
        "outlier": {"meaning": 0.2},
        "transition": {"meaning": 0.2},
    })
    meaning_path_priority: float = 1.0  # 意味の道（観点から探した経路）の候補を先に選ぶ優先。0 で優先しない（4.4.2）
    idf_corpus_size: float = 4_000_000 # idf の分子（NDL の ISBN つき書誌の概数。仮）
    flat_range: float = 0.05           # 最大と最小の差がこれ未満の項は全候補で 0.5 にする
    # 選択（4.4.2）
    mmr_lambda: float = 0.7
    pick: int = 3
    theme_coverage: bool = True        # テーマの網羅（上位のテーマに1冊ずつ。false で MMR だけに戻す。比べるため）
    max_same_anchor: int = 2
    max_cherished_anchor: int = 1
    # 理由（4.4.3〜4.4.5）
    llm_retries: int = 2               # 理由1つを書き直させる回数
    max_replacements: int = 5          # 理由が落ちた本を MMR の順で入れ替える冊数の上限
    reason_max_chars: int = 80         # 組み立てたあとの字数の目安（プロンプトで頼むだけ。超えても捨てない）
    min_quote_chars: int = 6
    quote_max_chars: int = 40          # 引用の候補にする本人の言葉の単位の最大字数（長い文は読点で区切る）
    evidence_max_chars: int = 40       # ②にする内容紹介の単位の最大字数（内容紹介も読点で区切る。4.3）
    connector_max_chars: int = 40      # LLM が書くつなぎの言葉（位置の印を除く）の最大字数（4.4.4）
    frame_tail_max_chars: int = 10     # ②の印のあとに書いてよい結びの字数（理由は②の根拠で終える。4.4.4）
    # そのほか
    description_retry_days: float = 7
    trace_top_n: int = 20
    rejected_path_penalty: float = 0.5 # 前の版の「いらない」の経路の関連度に掛ける値（前の版の記録にだけ効く）
    # 感度分析（4.8）の②にだけ使う、以前の手で決めた重み
    w1: float = 1.0
    w2: float = 0.6
    w3: float = 0.3
    w4: float = 0.8


def load_recommend_settings(path: str | os.PathLike | None = None) -> RecommendSettings:
    p = Path(path or os.environ.get("KG_RECOMMEND_SETTINGS") or DEFAULT_RECOMMEND_PATH)
    data = json.loads(p.read_text(encoding="utf-8"))
    fields = RecommendSettings.__dataclass_fields__
    return RecommendSettings(**{k: v for k, v in data.items() if k in fields})
