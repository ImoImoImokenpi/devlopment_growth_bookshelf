"""本の「機械的に決まる特徴」（全参加者で共有する層）。

書誌データだけから、LLMを使わずに決まるもの:
  - 著者の役割（書いた・訳した・編んだ…）: 書誌の著者名に付いた「著」「訳」「編」などから
  - 判型（文庫・新書・単行本・大型本）: 高さから
  - 厚さの目安（薄い・ふつう・厚い）: ページ数から
  - 翻訳書かどうか: 訳者がいるか
  - 分類の名前: NDC の1桁目から
  - シリーズ名と巻数: 書名から（「相棒. season12上」→ シリーズ「相棒」12巻）

意味づけ（持ち主の言葉）や概要（LLMがまとめたもの）とは混ぜない。どれも Book ノードの
プロパティとして持ち、本を登録したとき（neo4j_crud.add_book_with_meaning）と
既存の本の一括補完（scripts/backfill_book_features.py）で付ける。
"""
from __future__ import annotations

import re
import unicodedata

# ── 著者の役割 ──────────────────────────────────────────
# 書誌の著者名は「村上春樹 [著]」「瀬尾まいこ 著」「岸見一郎, 古賀史健著」のように、役割の語が付いてくる。
_ROLE_WORDS = [
    ("translator", ("翻訳", "監訳", "訳", "訳者")),
    ("editor", ("編著", "編集", "編", "監修", "責任編集")),
    ("illustrator", ("絵", "画", "イラスト", "装画")),
    ("author", ("ほか著", "共著", "著者", "著", "作", "文", "原作", "述", "談")),
]
ROLE_LABELS = {"author": "著", "translator": "訳", "editor": "編", "illustrator": "絵"}
_ROLE_SUFFIX = re.compile(
    r"(?P<sep>\s*[\[(【]?\s*)(?P<word>"
    + "|".join(sorted({w for _, ws in _ROLE_WORDS for w in ws}, key=len, reverse=True))
    + r")\s*[\])】]?\s*$"
)
# 名前の最後の字にもよく使われる1文字の役割の語（「山田理絵」「山田耕作」）。
# 空白かかっこで名前と区切られているときだけ役割とみなす。
# 「湊かなえ著」のように区切らずに付くことが多い 著・訳・編 と、2文字以上の語は区切りがなくてもよい。
_NEEDS_SEPARATOR = {"作", "文", "画", "絵", "述", "談"}

# 日本語の文字（ひらがな・カタカナ・漢字・々〆〇）。この字どうしの間の空白は名前の一部ではないので消す
# （書誌によって「大石　哲之」「大石哲之」と揺れ、同じ人が別の著者になるのを防ぐ）。
# 英字の名前（「John Smith」）の空白は残す。
_JA = r"々-〇぀-ヿ㐀-䶿一-鿿豈-﫿"
_JA_SPACE = re.compile(rf"(?<=[{_JA}])\s+(?=[{_JA}])")


def normalize_creator_name(name: str) -> str:
    """名前の表記をそろえる: 文字幅（NFKC）・日本語の字の間の空白を消す・連続した空白を1つに。"""
    text = unicodedata.normalize("NFKC", name or "").strip()
    text = _JA_SPACE.sub("", text)
    return re.sub(r"\s+", " ", text)


def parse_creator(raw: str) -> tuple[str, str | None]:
    """「村上春樹 [著]」→ ("村上春樹", "author")。役割の語がなければ役割は None。
    NFKC で全角のかっこ（）も半角になるので、かっこは半角だけを見ればよい。"""
    text = unicodedata.normalize("NFKC", raw or "").strip()
    m = _ROLE_SUFFIX.search(text)
    role = None
    if m and (m.group("sep") or m.group("word") not in _NEEDS_SEPARATOR or not text[:m.start()].strip()):
        word = m.group("word")
        role = next(r for r, ws in _ROLE_WORDS if word in ws)
        text = text[:m.start()]
    return normalize_creator_name(text.strip(" ,、")), role


def split_creators(authors) -> list[tuple[str, str]]:
    """書誌の著者（リストか "a, b" の文字列）を (名前, 役割) の並びにする。"""
    if isinstance(authors, str):
        parts = [p for p in re.split(r"[,、;；]", authors)]
    else:
        parts = list(authors or [])
    parsed = [parse_creator(str(p)) for p in parts]
    # 「岡本明, 安村通晃, 野島久雄 訳」のように、役割はまとめて最後の名前に付くことが多い。
    # 役割の付いていない名前は、すぐ後ろで役割が付いている名前と同じ役割にする（最後まで無ければ「著」）
    out = []
    following = "author"
    for name, role in reversed(parsed):
        if role:
            following = role
        role = role or following
        if name and name != "不明" and (name, role) not in out:
            out.append((name, role))
    return list(reversed(out))


# ── 判型・厚さ ──────────────────────────────────────────
def book_format(height_mm) -> str | None:
    """高さから判型の目安。文庫(A6 148mm)・新書(173〜182mm)・単行本(四六判188mm・A5判210mm)・大型本。
    幅が分からないので、新書と B6 判（182mm）は見分けられない。"""
    try:
        h = float(height_mm)
    except (TypeError, ValueError):
        return None
    if h <= 0:
        return None
    if h <= 160:
        return "文庫"
    if h <= 183:
        return "新書"
    if h <= 225:
        return "単行本"
    return "大型本"


def thickness(pages) -> str | None:
    try:
        n = int(pages)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    if n < 150:
        return "薄い"
    if n <= 400:
        return "ふつう"
    return "厚い"


# ── 背の色の名前 ────────────────────────────────────────
def color_name(spine_color) -> str | None:
    """背の代表色 "R,G,B" を、会話で使えるおおまかな色名にする。"""
    try:
        r, g, b = (int(float(x)) / 255 for x in str(spine_color).split(",")[:3])
    except (TypeError, ValueError):
        return None
    hi, lo = max(r, g, b), min(r, g, b)
    sat = 0 if hi == 0 else (hi - lo) / hi
    if hi < 0.3:
        return "黒"
    if sat < 0.15:
        return "白" if hi > 0.85 else "灰"
    d = hi - lo
    if hi == r:
        hue = 60 * (((g - b) / d) % 6)
    elif hi == g:
        hue = 60 * ((b - r) / d + 2)
    else:
        hue = 60 * ((r - g) / d + 4)
    if hue < 15 or hue >= 340:
        return "赤"
    if hue < 40:
        return "茶" if hi < 0.6 else "橙"
    if hue < 70:
        return "黄"
    if hue < 165:
        return "緑"
    if hue < 255:
        return "青"
    return "紫" if hue < 300 else "ピンク"


# ── 分類の名前 ──────────────────────────────────────────
NDC_L1_LABELS = {
    "0": "総記", "1": "哲学・宗教", "2": "歴史・地理", "3": "社会科学", "4": "自然科学",
    "5": "技術・工学", "6": "産業", "7": "芸術・スポーツ", "8": "言語", "9": "文学",
}


def ndc_label(ndc) -> str | None:
    code = str(ndc or "").strip()
    return NDC_L1_LABELS.get(code[:1]) if code[:1].isdigit() else None


# ── シリーズ名と巻数 ────────────────────────────────────
_KANJI_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_VOLUME_PATTERNS = [
    re.compile(r"season\s*(\d+)", re.I),                              # 相棒 season12
    re.compile(r"(?:vol(?:ume)?|no|part|book)\.?\s*(\d+)", re.I),       # Vol.2 / Part 3
    re.compile(r"第\s*(\d+|[一二三四五六七八九十]+)\s*[巻部集弾章幕]"),  # 第3巻 / 第二部
    re.compile(r"(\d+)\s*巻"),                                         # 3巻
    re.compile(r"[\(\[（【［]\s*(\d+)\s*[\)\]）】］]"),                  # (2) / [3]
    re.compile(r"[:：.．]\s*(\d+)\s*$"),                                # 本を守ろうとする猫の話 : 2
    re.compile(r"\s(\d{1,2})\s*$"),                                     # 〇〇 2
    re.compile(r"\s(\d{1,2})\s+\S"),                                   # 深夜特急 1 香港・マカオ
    re.compile(r"[぀-ヿ一-鿿](\d{1,2})(?:\s|[:：.．]|$)"),  # 三体2 黒暗森林（かな・漢字の直後の数字）
]
_PART = re.compile(r"(?:^|[\s.．:：・(（\[])(上|中|下)(?:巻)?\s*[)）\]]?\s*$")  # ノルウェイの森. 下


def volume_info(title: str | None) -> tuple[int | None, int | None]:
    """書名から (巻数, 巻を表す部分が始まる位置) を読み取る。上・中・下は 1・2・3 とみなす。
    巻の数字と上・中・下の両方があるとき（「三体2 黒暗森林 上」「相棒 season1 下」）は、
    数字が2以上か、中・下なら途中の巻。シリーズ名は数字より前で切る。"""
    t = unicodedata.normalize("NFKC", title or "").strip()
    if not t:
        return None, None
    num = num_at = None
    for pat in _VOLUME_PATTERNS:
        m = pat.search(t)
        if not m:
            continue
        raw = m.group(1)
        n = int(raw) if raw.isdigit() else sum(_KANJI_NUM.get(ch, 0) for ch in raw) or None
        if n and 1 <= n <= 200:
            # 最後のパターンは数字の前の1文字（かな・漢字）も含むので、数字の位置で切る
            num, num_at = n, (m.start(1) if pat is _VOLUME_PATTERNS[-1] else m.start())
            break
    m = _PART.search(t)
    part, part_at = ({"上": 1, "中": 2, "下": 3}[m.group(1)], m.start()) if m else (None, None)
    if num and num > 1:
        return num, num_at
    if part and part > 1:
        return part, (num_at if num else part_at)
    if num == 1:
        return 1, num_at
    if part == 1:
        return 1, part_at
    return None, None


def volume_number(title: str | None) -> int | None:
    return volume_info(title)[0]


def series_name(title: str | None) -> str | None:
    """巻数の付いた書名から、シリーズ名（巻を表す部分より前）を取り出す。巻数がなければ None。"""
    n, at = volume_info(title)
    if n is None or at is None:
        return None
    t = unicodedata.normalize("NFKC", title or "")
    name = re.sub(r"[\s.．:：・,、(（\[【]+$", "", t[:at]).strip()
    return name or None


def derive_features(*, title=None, height_mm=None, pages=None, spine_color=None, ndc=None,
                    creators: list[tuple[str, str]] | None = None) -> dict:
    """Book ノードに付ける特徴を返す（値が決まらないものは None）。"""
    roles = {r for _, r in creators or []}
    return {
        "format": book_format(height_mm),
        "thickness": thickness(pages),
        "isTranslation": "translator" in roles,
        "ndcLabel": ndc_label(ndc),
        "seriesName": series_name(title),
        "volume": volume_number(title),
    }
