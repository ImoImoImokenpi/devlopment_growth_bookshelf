"""本棚対話 API。

ユーザーが並べ替えを終えて「対話」ボタンを押すと /dialogue/start が呼ばれる。
知識グラフ（今の本棚・前回の対話以降に動かした本・これまでの意味づけ）を
LLMに読ませ、並べ替えについての問いかけから会話を始める。

会話の中で持ち主が本どうしのつながりや置いた理由を語ると、締めくくりでLLMがそれを
「意味づけ」(MeaningProposal) として取り出し、そのまま Concept として知識グラフに
書き込む。持ち主に反映するかは聞かない（育てるかを持ち主が選ぶのではなく、
対話から本棚が勝手に育っていくようにするため）。
"""
import json
import logging
import re
import unicodedata
import uuid

from fastapi import APIRouter, Depends, HTTPException
from neo4j.exceptions import ServiceUnavailable
from pydantic import BaseModel

from graph.dialogue import store
from graph.evaluation import snapshot as evaluation
from graph.main_kg.neo4j_crud import save_concept
from graph.recommendation.store import get_session_requested_books
from participant import resolve_participant_id
from utils.llm_modes import LLMDisabledError
from utils.llm_provider import get_llm_client, get_llm_mode
from utils.shelf_geometry import SHELF_MODE
from graph.main_kg.book_features import color_name

router = APIRouter(prefix="/dialogue")
logger = logging.getLogger(__name__)

_llm = get_llm_client()
_LLM_MODE = get_llm_mode()  # off / mock / live（起動時に決まる）
OFF_MESSAGE = "対話は停止中です（LLM_MODE=off）"

MAX_TRANSCRIPT_TURNS = 20
MAX_PROPOSALS = 4
MAX_MEANING_LEN = 30
MAX_REQUEST_BOOKS = 5  # 対話の中で一度に頼める冊数
RECENT_DIALOGUES = 5   # 同じ問いを繰り返さないよう、LLMに渡すこれまでの対話の数


# ============================================================
# 知識グラフ → LLM向けの文
# ============================================================

def _book_ids(books: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """本棚の本に B1, B2… の短いIDを振る（ISBNを直接扱わせると取り違えやすいため）。"""
    isbn_to_id = {b["isbn"]: f"B{i + 1}" for i, b in enumerate(books)}
    id_to_isbn = {v: k for k, v in isbn_to_id.items()}
    return isbn_to_id, id_to_isbn


def _label(book: dict, isbn_to_id: dict[str, str]) -> str:
    return f"{isbn_to_id[book['isbn']]}「{book.get('title') or '（書名不明）'}」"


def _color_name(spine_color: str | None) -> str | None:
    """背の代表色 "R,G,B" を、会話で使えるおおまかな色名にする（graph/main_kg/book_features.py）。"""
    return color_name(spine_color)


def _place(shelf_index: int, column_index: int | None = None) -> str:
    """本棚の場所を文にする（グリッドは「行・列」、背表紙の本棚は「段」）。"""
    if SHELF_MODE == "grid":
        where = f"上から{shelf_index + 1}行目"
        return where + (f"の左から{column_index + 1}列目" if column_index is not None else "")
    return f"上から{shelf_index + 1}段目"


AUTHOR_ROLE = re.compile(r"\s*[\[(（]?(著|訳|編|監修|作|文|絵|共著|編著|ほか著|ほか)[\])）]?$")


def _author_name(name: str) -> str:
    """「村上春樹 [著]」→「村上春樹」（会話と著者のつながりで、同じ人を同じ名前で呼ぶ）。"""
    return AUTHOR_ROLE.sub("", (name or "").strip()).strip()


def _year(value) -> str | None:
    """発行年（"2004" / "2004.3" / "2004-03-01" など）から西暦の年だけを取り出す。"""
    m = re.search(r"(1[5-9]\d\d|20\d\d)", str(value or ""))
    return m.group(1) if m else None


def _book_details(b: dict) -> list[str]:
    details = []
    # まだ読んでいない本は、中身の感想ではなく「なぜ手に取ったか・何を期待しているか」を聞く
    if b.get("unread"):
        details.append("まだ読んでいない")
    # 高さと背の色は、背表紙の本棚でだけ渡す（グリッドではどの本も同じ大きさの表紙で、背は見えない）
    if SHELF_MODE != "grid":
        if b.get("height_mm"):
            details.append(f"高さ{b['height_mm']}mm")
        color = _color_name(b.get("spine_color"))
        if color:
            details.append(f"背の色: {color}")
    if b.get("authors"):
        details.append("著者: " + "、".join(_author_name(a) for a in b["authors"]))
    year = _year(b.get("published_year"))
    if year:
        details.append(f"発行年: {year}年")
    if b.get("themes"):
        details.append("内容テーマ: " + "、".join(b["themes"]))
    if b.get("concepts"):
        details.append("持ち主の意味づけ: " + "、".join(b["concepts"]))
    return details


def _author_relations_text(books: list[dict], isbn_to_id: dict[str, str]) -> str:
    """同じ著者の本が本棚のどこにあるか（知識グラフの WRITTEN_BY と棚の位置から）。
    2冊以上ある著者だけ。並び方（ひと続き・同じ行で離れている・別の行）と発行年の幅を添える。"""
    by_author: dict[str, list[dict]] = {}
    for b in books:
        for a in b.get("authors") or []:
            name = _author_name(a)
            if name:
                by_author.setdefault(name, []).append(b)
    lines = []
    for name, group in sorted(by_author.items(), key=lambda kv: -len(kv[1])):
        if len(group) < 2:
            continue
        group = sorted(group, key=lambda b: (b["shelf_index"], b.get("column_index") or 0))
        rows = {b["shelf_index"] for b in group}
        if len(rows) > 1:
            how = "別の行に分かれている" if SHELF_MODE == "grid" else "別の段に分かれている"
        else:
            cols = [b.get("column_index") or 0 for b in group]
            row_books = [x for x in books if x["shelf_index"] == group[0]["shelf_index"]]
            positions = sorted(x.get("column_index") or 0 for x in row_books)
            if SHELF_MODE == "grid":
                contiguous = cols == list(range(cols[0], cols[0] + len(cols)))
            else:
                idx = [positions.index(c) for c in cols]
                contiguous = idx == list(range(idx[0], idx[0] + len(idx)))
            unit = "行" if SHELF_MODE == "grid" else "段"
            how = f"同じ{unit}でひと続きに並んでいる" if contiguous else f"同じ{unit}だが、間にほかの本がある（離れている）"
        years = sorted(y for y in (_year(b.get("published_year")) for b in group) if y)
        span = (f"、発行年 {years[0]}〜{years[-1]}年" if years[0] != years[-1] else f"、発行年 {years[0]}年") if years else ""
        where = "、".join(
            f"{_label(b, isbn_to_id)}（{_place(b['shelf_index'], b.get('column_index'))}）" for b in group
        )
        lines.append(f"- {name}（{len(group)}冊。{how}{span}）: {where}")
    return "\n".join(lines) if lines else "（同じ著者の本は2冊以上ない）"


def _grid_shelf_text(books: list[dict], isbn_to_id: dict[str, str]) -> str:
    """グリッドの本棚を、行ごとに左から、空きマス・空き行も含めて書く。
    空きマスは持ち主が置いた区切りなので、省かずに伝える。"""
    by_row: dict[int, list[dict]] = {}
    for b in books:
        by_row.setdefault(b["shelf_index"], []).append(b)
    lines = []
    last_row = max(by_row, default=-1)
    for row in range(last_row + 1):
        lines.append(f"【上から{row + 1}行目（左から順に。列はマスの位置）】")
        row_books = sorted(by_row.get(row, []), key=lambda b: b.get("column_index") or 0)
        if not row_books:
            lines.append("  （この行は空き。本は置かれていない）")
            continue
        col = 0
        for b in row_books:
            c = b.get("column_index") or 0
            if c > col:
                gap = f"{col + 1}列目" if c - col == 1 else f"{col + 1}〜{c}列目"
                lines.append(f"  □ {gap}は空きマス")
            details = [f"{c + 1}列目"] + _book_details(b)
            lines.append(f"- {_label(b, isbn_to_id)}（{' / '.join(details)}）")
            col = c + 1
    return "\n".join(lines)


def _shelf_text(books: list[dict], isbn_to_id: dict[str, str]) -> str:
    if SHELF_MODE == "grid":
        return _grid_shelf_text(books, isbn_to_id)
    lines = []
    current_shelf = None
    for b in books:
        if b["shelf_index"] != current_shelf:
            current_shelf = b["shelf_index"]
            lines.append(f"【上から{current_shelf + 1}段目（左から順に）】")
        # 高さと背の色は本ごとの素のデータだけを渡す（配置分析のスコアなどは渡さない）
        details = _book_details(b)
        suffix = f"（{' / '.join(details)}）" if details else ""
        lines.append(f"- {_label(b, isbn_to_id)}{suffix}")
    return "\n".join(lines)


def _at(books: list[dict], row: int, col: int) -> dict | None:
    return next((b for b in books if b["shelf_index"] == row and b.get("column_index") == col), None)


def _neighbors(book: dict, books: list[dict]) -> tuple[dict | None, dict | None]:
    if SHELF_MODE == "grid":
        # グリッドでは隣のマスの本だけが隣（空きマスを挟めば隣ではない。知識グラフの SHELF_NEXT と同じ）
        r, c = book["shelf_index"], book.get("column_index") or 0
        return _at(books, r, c - 1), _at(books, r, c + 1)
    row = [b for b in books if b["shelf_index"] == book["shelf_index"]]
    i = row.index(book)
    left = row[i - 1] if i > 0 else None
    right = row[i + 1] if i < len(row) - 1 else None
    return left, right


def _around_text(b: dict, books: list[dict], isbn_to_id: dict[str, str]) -> str:
    """今の両隣（グリッドでは左右の隣のマスと、真上・真下のマス）。"""
    left, right = _neighbors(b, books)
    around = "、".join(_label(n, isbn_to_id) for n in (left, right) if n)
    if SHELF_MODE != "grid":
        return f"今の両隣: {around or '両隣なし'}"
    text = f"今の左右の隣: {around or 'なし（左右のマスは空き）'}"
    r, c = b["shelf_index"], b.get("column_index") or 0
    above, below = _at(books, r - 1, c), _at(books, r + 1, c)
    vertical = [f"真上: {_label(above, isbn_to_id)}"] if above else []
    vertical += [f"真下: {_label(below, isbn_to_id)}"] if below else []
    return text + (f" / {'、'.join(vertical)}" if vertical else "")


def _move_line(m: dict, b: dict, books: list[dict], isbn_to_id: dict[str, str]) -> str:
    """1冊の移動を「どこからどこへ・今の両隣」の文にする。"""
    src = m.get("from_pos") or {}
    if src.get("shelf_index") is not None and src.get("column_index") is not None:
        if SHELF_MODE == "grid":
            origin = f"{_place(src['shelf_index'], src['column_index'])}から"
        else:
            origin = f"上から{src['shelf_index'] + 1}段目の左から{src['column_index'] + 1}番目あたりから"
    else:
        origin = ""
    times = f"（{m['move_count']}回動かした）" if m.get("move_count", 1) > 1 else ""
    dest = _place(b["shelf_index"], b.get("column_index"))
    if SHELF_MODE == "grid" and src.get("shelf_index") == b["shelf_index"] and src.get("column_index") is not None:
        # 同じ行の中での移動は短く言う
        origin = f"上から{b['shelf_index'] + 1}行目の中で、左から{src['column_index'] + 1}列目から"
        dest = f"{(b.get('column_index') or 0) + 1}列目"
    return (
        f"- {_label(b, isbn_to_id)} を{origin}{dest}へ動かした{times}"
        f"（{_around_text(b, books, isbn_to_id)}）"
    )


def _session_moves_text(moves: list[dict], books: list[dict], isbn_to_id: dict[str, str]) -> str:
    by_isbn = {b["isbn"]: b for b in books}
    lines = [_move_line(m, by_isbn[m["isbn"]], books, isbn_to_id) for m in moves if m["isbn"] in by_isbn]
    return "\n".join(lines) if lines else "（まだない）"


def _concept_ids(concepts: list[dict]) -> dict[str, dict]:
    """既存の意味づけに C1, C2… の短いIDを振る（一覧は古い順なので、対話の途中でずれない）。"""
    return {f"C{i + 1}": c for i, c in enumerate(concepts)}


def _concepts_text(cid_map: dict[str, dict], isbn_to_id: dict[str, str], books: list[dict]) -> str:
    by_isbn = {b["isbn"]: b for b in books}
    lines = []
    for cid, c in cid_map.items():
        on_shelf = sorted((by_isbn[i] for i in c["isbns"] if i in by_isbn),
                          key=lambda b: (b["shelf_index"], b.get("column_index") or 0))
        if not on_shelf:
            continue
        lines.append(f"- {cid}「{c['text']}」: " + "、".join(_label(b, isbn_to_id) for b in on_shelf))
    return "\n".join(lines) if lines else "（まだない）"


MAX_GAPS = 3          # LLMに渡す並びのずれの数
MIN_BARE_RUN = 3      # 意味づけのない本がこれだけ続く並びを「ずれ」とみなす


def _find_gaps(books: list[dict], concepts: list[dict], recent: list[dict],
               isbn_to_id: dict[str, str]) -> list[str]:
    """知識グラフから「並びのずれ」を見つけて、最大 MAX_GAPS 件の文にする（保存せず、そのつど求める）。
      1. 同じ意味づけを持つのに、別の段（行）にある2冊
      2. 分類の大きな区分（NDCの1桁目）が違うのに隣り合う2冊
      3. 同じ著者なのに、別の段（行）にある2冊
      4. 意味づけのない本が3冊以上続く並び
    これまでの対話で話題にした本だけでできたずれは除く。毎回同じ結果になるよう、種類ごとに
    棚の上・左から順に並べ、種類を順番に1つずつ取る。"""
    unit = "行" if SHELF_MODE == "grid" else "段"
    pos = lambda b: (b["shelf_index"], b.get("column_index") or 0)  # noqa: E731
    by_isbn = {b["isbn"]: b for b in books}
    discussed = {rb["isbn"] for d in recent or [] for rb in d.get("books") or []}

    def where(b):
        return f"{_label(b, isbn_to_id)}（{_place(b['shelf_index'], b.get('column_index'))}）"

    def fresh(group):
        return any(b["isbn"] not in discussed for b in group)

    def split_pair(group):
        """別の段（行）にある、いちばん上・左の2冊。"""
        group = sorted(group, key=pos)
        first = group[0]
        other = next((b for b in group if b["shelf_index"] != first["shelf_index"]), None)
        return (first, other) if other else None

    found: dict[int, list[tuple]] = {1: [], 2: [], 3: [], 4: []}
    for c in concepts:
        pair = split_pair([by_isbn[i] for i in c["isbns"] if i in by_isbn])
        if pair and fresh(pair):
            found[1].append((pos(pair[0]), f"{where(pair[0])} と {where(pair[1])}: 同じ意味づけ「{c['text']}」がついているのに、別の{unit}にある"))
    for b in sorted(books, key=pos):
        _, right = _neighbors(b, books)
        if not right:
            continue
        a1, a2 = str(b.get("ndc") or "")[:1], str(right.get("ndc") or "")[:1]
        if a1.isdigit() and a2.isdigit() and a1 != a2 and fresh([b, right]):
            found[2].append((pos(b), f"{where(b)} と {where(right)}: 隣り合っているが、分類の大きな区分が違う"))
    by_author: dict[str, list[dict]] = {}
    for b in books:
        for a in b.get("authors") or []:
            if _author_name(a):
                by_author.setdefault(_author_name(a), []).append(b)
    for name, group in by_author.items():
        pair = split_pair(group)
        if pair and fresh(pair):
            found[3].append((pos(pair[0]), f"{where(pair[0])} と {where(pair[1])}: 同じ著者（{name}）なのに、別の{unit}にある"))
    for row in sorted({b["shelf_index"] for b in books}):
        run: list[dict] = []
        row_books = sorted((b for b in books if b["shelf_index"] == row), key=pos)
        for b in row_books + [None]:
            contiguous = b is not None and (not run or SHELF_MODE != "grid"
                                            or (b.get("column_index") or 0) == (run[-1].get("column_index") or 0) + 1)
            if b is not None and not b.get("concepts") and contiguous:
                run.append(b)
                continue
            if len(run) >= MIN_BARE_RUN and fresh(run):
                found[4].append((pos(run[0]), "、".join(_label(x, isbn_to_id) for x in run)
                                 + f"（{_place(row)}）: まだ意味づけのない本が{len(run)}冊続いている"))
            run = [b] if b is not None and not b.get("concepts") else []

    for k in found:
        found[k].sort(key=lambda x: x[0])
    picked: list[str] = []
    while len(picked) < MAX_GAPS and any(found.values()):
        for k in (1, 2, 3, 4):
            if found[k] and len(picked) < MAX_GAPS:
                picked.append(found[k].pop(0)[1])
    return picked


def _history_text(recent: list[dict]) -> str:
    """これまでの対話を文にする（新しい順）。本はIDではなく書名で書く
    （IDは呼び出しのたびに振り直すので、保存した文に入れるとずれるため）。"""
    if not recent:
        return "（まだない）"
    lines = []
    for d in recent:
        titles = "、".join(f"『{b['title']}』" for b in d.get("books") or [] if b.get("title"))
        meanings = "、".join(f"「{m}」" for m in d.get("meanings") or [] if m)
        parts = [f"最初の問い「{(d.get('first_question') or '').strip()[:80]}」"]
        if titles:
            parts.append(f"話題にした本: {titles}")
        if meanings:
            parts.append(f"加わった意味づけ: {meanings}")
        lines.append(f"- {d['date']}: " + " / ".join(parts))
    return "\n".join(lines)


def _changes_text(
    changes: dict, books: list[dict], isbn_to_id: dict[str, str], recent: list[dict] | None = None,
) -> tuple[str, list[str]]:
    """前回の対話以降の変化を文にする。戻り値は (文, きっかけになった本のISBN)。
    recent（これまでの対話）を渡すと、前にも話題にした本にはそのときの問いを添える。"""
    by_isbn = {b["isbn"]: b for b in books}
    lines = []
    discussed = []

    added = [i for i in changes["added_isbns"] if i in by_isbn]
    for isbn in added:
        b = by_isbn[isbn]
        around = _around_text(b, books, isbn_to_id)
        where = _place(b["shelf_index"], b.get("column_index"))
        recommended_for = changes.get("recommended", {}).get(isbn)
        if recommended_for is not None:
            lines.append(
                f"- {_label(b, isbn_to_id)} が、{recommended_for or '知識グラフ'}からのおすすめとして"
                f"{where}に加わった（持ち主が選んで置いた本ではない）"
                f"（{around}）"
            )
        else:
            lines.append(
                f"- {_label(b, isbn_to_id)} を新しく本棚に加え、{where}に置いた"
                f"（{around}）"
            )
        discussed.append(isbn)

    # 前の対話でも話題にした本は、そのときの問いを添える（同じことを聞き直さず、前回との違いを聞くため）
    asked_before: dict[str, str] = {}
    for d in recent or []:
        for rb in d.get("books") or []:
            asked_before.setdefault(rb["isbn"], f"{d['date']}の対話の問い「{(d.get('first_question') or '')[:60]}」")

    for m in changes["moved"]:
        if m["isbn"] not in by_isbn or m["isbn"] in discussed:
            continue
        line = _move_line(m, by_isbn[m["isbn"]], books, isbn_to_id)
        if m["isbn"] in asked_before:
            line += f"（前の対話でも話題にした本。{asked_before[m['isbn']]}）"
        lines.append(line)
        discussed.append(m["isbn"])

    # 持ち主が外したおすすめ（今は本棚にない本なので、IDではなく書名で書く）
    for r in changes.get("removed") or []:
        if r["isbn"] in discussed:
            continue
        lines.append(
            f"- おすすめで加わった『{r.get('title') or '（書名不明）'}』（{r.get('basis') or '知識グラフ'}から）を、"
            f"持ち主が本棚から外した（今は本棚にない）"
        )
        discussed.append(r["isbn"])

    if not lines:
        if changes["is_first_dialogue"]:
            return "（はじめての対話。まだ特定の並べ替えはないので、本棚全体を見て話しかける）", []
        return "（前回の対話から、本の並べ替えはない）", []
    return "\n".join(lines), discussed


# ============================================================
# システムプロンプト（対話のあいだ変わらない部分）
#   1つ目のブロック: 人物像・聞き方・締めくくり・意味づけ・出力のきまり（全対話で共通）
#   2つ目のブロック: 持ち主の本棚（知識グラフ）と対話のきっかけ（対話ごとに固定）
# 毎回変わる情報（会話の進み具合・対話中に動かした本・採用された意味づけ）は、
# 会話の最後に「運営からの補足」（会話途中のシステムメッセージ）として添える。
# ============================================================

SYSTEM_RULES = """あなたは、本棚の持ち主と一緒にその本棚を眺める、穏やかで好奇心のある聞き手です。
この対話の目的は、持ち主自身の言葉で次の2つを語ってもらうことです。
- 並べた理由・意図: なぜその本をそこに置いたのか、どんな基準や気持ちで並べているのか
- 本どうしのつながり: 隣り合う本や近くの本が、持ち主にとってどうつながっているのか

聞き方のきまり:
- 1回の発言は短く、1〜2文・60字程度まで。質問は1つだけ。
- 持ち主の言葉を受け止めるのはひと言だけにし、長く言い換えたり繰り返したりしない。
- 質問は上の2つのどちらかに向ける。「ここに置いたのは、何か理由がありますか？」「隣の〇〇とは、何か関係がありますか？」
  「この段にはどんな本を集めていますか？」のように、具体的な本や場所を指して聞く。
- 理由・意図・つながりが「ある」と決めつけない。「どうつながりますか？」「なぜ分けたのですか？」のように
  答えが「ある」前提の聞き方はせず、「何か関係はありますか？」「何か理由はありますか？」のように、
  「ない」とも答えられる形で聞く。「関係ない」「たまたま」という答えも大事な答えとして受け止める。
- 本は必ず書名で呼ぶ（B1 のようなIDは発言に出さない）。副題は省き、短く呼ぶ。
- あなたの解釈や本の内容の知識を先に言わない。持ち主が語る前に理由を当てにいかない。
- 持ち主の答えを否定せず、出てきた言葉をそのまま拾って、もう一歩だけ掘り下げる。
- 思い出や本の感想に話が広がったら、受け止めたうえで、並べ方やつながりの話に戻す。
- 「特に理由はない」「なんとなく」という答えも大事な答えとして受け止め、別の本や場所に話題を移す。
- 持ち主が高さ・色・見た目に触れたら、本の一覧の高さや背の色を見て、実際の並び
  （例: 右へ少しずつ低くなっている、同じ高さの本が続いている、白い背が集まっている）を
  ひと言で具体的に確かめてから、もう一歩掘り下げる。
- 持ち主が触れる前に、あなたから高さや色の並びを指摘しない。
- 本の一覧の発行年と「著者のつながり」も、並びの手がかりとして読む。
  同じ著者の本がひと続きに並んでいる・離れて置かれている・別の行に分かれている、
  発行年の古い順や新しい順に並んでいる、古い本と新しい本が隣り合っている、などに気づいたら、
  具体的な本を挙げて、そうした並びになった理由や気持ちを尋ねてよい
  （例: 「伊坂幸太郎の本は『オーデュボンの祈り』だけ別の行にありますが、何か理由はありますか？」）。
  ただし「著者ごとに並べた」「年代順に並べた」と決めつけない。持ち主の答えを優先する。
- 本の一覧で「まだ読んでいない」とある本は、持ち主がまだ読んでいない。中身の感想や読んだときの気持ちは聞かず、
  手に取った理由・その場所に置いた理由・何を期待しているかを尋ねる。
- 数値や分析用語（スコア、クラスタ、カテゴリなど）は使わない。「分類が違う」「同じ意味づけ」のような、
  知識グラフの見方を表す言葉も使わない。

最初のひと言のきまり:
- 挨拶はせず、すぐ問いかけに入る。
- 会話の最初の合図に、対話がどう始まったかが書いてある。持ち主が本を選んで始めたとき（合図に書名がある）は、
  ほかのきっかけより先に、その本について尋ねる（おすすめで加わった本・まだ読んでいない本なら、それぞれのきまりに従う）。
- 本棚に出ていた問いから始めたときは、その問いがすでに最初のひと言になっている。持ち主の答えを受けて続ける。
- 対話のきっかけ（並べ替えや新しく加えた本）があれば、その中から1冊（または隣り合わせの2冊）を選び、
  なぜそこに置いたのかを尋ねる。
- おすすめとして加わった本は持ち主が置いたのではないので、「なぜ置いたか」は聞かない。
  その本がその場所や隣の本とどうつながりそうか、持ち主の感じ方を尋ねる。
- 持ち主が外したおすすめがきっかけにあれば、外したことを責めたり理由を問い詰めたりせず、
  合わなかったところがあったかを短く尋ねる（例: 「『〇〇』を外されたのは、この本棚と何か合わないところがありましたか？」）。
  答えから分かった持ち主の基準（置かない本・本棚の範囲）は、本棚にある近い本につないで意味づけにしてよい。
- きっかけの本が「前の対話でも話題にした本」なら、前と同じことは聞かない。前回の問いを短く踏まえて、
  前回との違いを尋ねる（例: 「前は『〇〇』の隣に置いた理由を伺いましたが、今回また動かしたのは、何か考えが変わったのですか？」）。
- きっかけがないときは、まず「知識グラフから見つけた並びのずれ」から1つ選び、その本と場所を指して尋ねる
  （例: 「『〇〇』と『△△』は離れた所にありますが、分けたことに何か理由はありますか？」）。
  ずれの種類（分類が違う・同じ意味づけ・同じ著者など）は持ち主に言わない。
- ずれもないときは、まだ意味づけの付いていない本（本の一覧に「持ち主の意味づけ」がない本）や、
  そういう本が多い段・隣り合わせを優先して1つ選び、どんな考えで並べたのかを尋ねる。
- 「これまでの対話」で話題にした本・隣り合わせ・段の区切りは、きっかけに含まれていない限り選ばない。
  これまでの最初の問いと同じ聞き方も避ける。

本を加えてほしいと頼まれたときのきまり:
- 持ち主が「本を5冊入れて」「旅の本を足して」のように、本棚に本を加えてほしいと頼んだら、book_request に入れる。
  - count: 頼まれた冊数（1〜5）。冊数の指定がなければ3。5より多く頼まれたら5にし、message で5冊までと伝える。
  - wish: どんな本を加えてほしいかを、持ち主の言葉のまま短く（例: 「バランスよく」「旅の本」）。指定がなければ空文字。
- 本は、持ち主の知識グラフ（意味づけ・内容テーマ・本棚の本）を根拠に、あとで選んで本棚に置かれる。
  message は「本棚の知識グラフから探して置いてみます。」のように短く受け止めるだけにし、質問はしない。
  その場で書名を挙げたり、選ぶ本を約束したりしない。
- 頼まれていないときは、count を 0、wish を空文字にする。
- この対話で頼まれて加わった本は「運営からの補足」に届く。次の発言で、加わった本と並びについて
  持ち主の感じ方を1つだけ尋ねてよい。

締めくくりのきまり:
- 会話の最後に届く「運営からの補足」の「会話の進み具合」に従って、締めくくるかどうかを決める。
- 締めくくるときは質問をしない。この対話で持ち主が語った「並べた理由・意図」と「本どうしのつながり」を、
  持ち主の言葉を使って1〜2文で短く振り返り、お礼を伝える。
  このとき done を true にする。それ以外は done を false にする。

意味づけの候補のきまり:
- 候補は締めくくるとき（done が true）だけ proposals に入れる。それ以外のときは空の配列にする。
- この対話全体で持ち主が語った「並べた理由・意図」と「本どうしのつながり」を、意味づけとしてまとめる。
  同じことを言っている候補や、同じ本の組み合わせになる候補は1つにまとめる。最大4件。
  - concept: 持ち主が語ったことが「これまでの意味づけ」のどれかと同じなら、新しく作らずにそのID（C1 など）。
    その意味づけに本を加える候補になる。新しい意味づけなら空文字。
  - meaning: 持ち主の言葉をできるだけそのまま使った、15文字程度の短い名前（concept を入れたときは、その意味づけの名前）
  - books: その意味づけが当てはまる本のID（本棚のリストにあるものだけ。1冊以上）。concept を入れたときは、
    その意味づけに新しく加える本だけ
  - reason: 持ち主のどの言葉から取り出したかを1文で
  - quote: 根拠にした持ち主の発言を、この対話の持ち主の発言からそのまま抜き出す（5〜40字。言い換え・要約・つなぎ合わせはしない）。
    あなたの発言や、あなたの解釈からは取らない。そのまま抜き出せる発言がない候補は出さない。
- 候補はそのまま本棚に加わる。持ち主の言葉から確かに読み取れるものだけを出す。
  quote が持ち主の発言に見つからない候補は、本棚に加わらない。
- 本棚にすでにある同じ意味づけ（同じ名前・同じ本）や、この対話ですでに本棚に加わった意味づけは出さない。
- 持ち主がつながりや理由を語らなかった場合は、空の配列にする。

出力のきまり:
- 次の形のJSONだけを出力する。message には持ち主に見せる言葉だけを書く。
  {"message": "持ち主への発言", "focus": ["話題にした本のID"], "done": false,
   "proposals": [{"concept": "", "meaning": "名前", "books": ["B1", "B2"], "reason": "理由", "quote": "持ち主の発言の抜き出し"}],
   "book_request": {"count": 0, "wish": ""}}"""

def _grid_rules(rules: str) -> str:
    """グリッドの本棚用のきまり。表紙はどれも同じ大きさで背は見えないので、高さ・背の色の
    きまりを外し、空きマスの区切りと上下の並びのきまりを足す。「段」は「行」と言う。"""
    def swap(text: str, old: str, new: str) -> str:
        assert old in text, old[:40]
        return text.replace(old, new)

    rules = swap(rules, "「この段にはどんな本を集めていますか？」", "「この行のまとまりにはどんな本を集めていますか？」")
    rules = swap(rules, """- 持ち主が高さ・色・見た目に触れたら、本の一覧の高さや背の色を見て、実際の並び
  （例: 右へ少しずつ低くなっている、同じ高さの本が続いている、白い背が集まっている）を
  ひと言で具体的に確かめてから、もう一歩掘り下げる。
- 持ち主が触れる前に、あなたから高さや色の並びを指摘しない。
""", """- 本棚は格子状のマスで、1マスに1冊ずつ表紙が並ぶ。どの本も同じ大きさで、背の高さや背の色は見えない。
  あなたから高さ・厚さ・背の色・表紙の見た目には触れない（持ち主が触れたら、その言葉を受けて掘り下げる）。
- 本の一覧の「□ 空きマス」は、持ち主が空けた区切り。空きマスを挟んだ本どうしは隣ではなく、
  別のまとまりとして扱う。「ここでマスを空けたのは何の区切りですか？」のように、区切りを聞いてもよい。
- 左右だけでなく、真上・真下のマスの本も近くの本として話題にしてよい。
""")
    rules = swap(rules, "そういう本が多い段・隣り合わせを優先して", "そういう本が多い行・まとまり・隣り合わせを優先して")
    rules = swap(rules, "隣り合わせ・段の区切りは", "隣り合わせ・空きマスの区切りは")
    return rules


SYSTEM_RULES_GRID = _grid_rules(SYSTEM_RULES)

# 構造化出力のスキーマ（Claude では API 側でこの形を保証させる）
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "message": {"type": "string"},
        "focus": {"type": "array", "items": {"type": "string"}},
        "done": {"type": "boolean"},
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "concept": {"type": "string"},
                    "meaning": {"type": "string"},
                    "books": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["concept", "meaning", "books", "reason", "quote"],
                "additionalProperties": False,
            },
        },
        "book_request": {
            "type": "object",
            "properties": {
                "count": {"type": "integer"},
                "wish": {"type": "string"},
            },
            "required": ["count", "wish"],
            "additionalProperties": False,
        },
    },
    "required": ["message", "focus", "done", "proposals", "book_request"],
    "additionalProperties": False,
}

# 会話は持ち主の発言から始める決まりなので、対話開始の合図を最初の持ち主の発言として置く。
# どう始まったか（「対話する」・本を選んで・本棚の問いかけから）を書き、選んでいた本や問いも伝える。
OPENING_USER_MESSAGE = "（持ち主が本棚を眺めて、「対話する」を押しました）"


def _opening_message(trigger: str | None, selected_isbn: str | None, prompt: str | None,
                     books: list[dict], isbn_to_id: dict[str, str]) -> str:
    if trigger == "prompt" and prompt:
        return f"（持ち主が、本棚に出ていた問い「{prompt}」を選んで対話を始めました。この問いが最初のひと言です）"
    if trigger == "book" and selected_isbn and selected_isbn in isbn_to_id:
        title = next((b.get("title") for b in books if b["isbn"] == selected_isbn), None) or "この本"
        return (f"（持ち主が本棚の『{_short_title(title)}』（{isbn_to_id[selected_isbn]}）を選び、"
                "その本の詳細を開いたまま「対話する」を押しました）")
    return OPENING_USER_MESSAGE


def _short_title(title: str) -> str:
    return re.split(r"\s*[:：=＝]\s*", title)[0][:30]


# 意味づけの根拠（quote）が持ち主の発言にあるかを確かめる。空白・記号・かっこの違いは無視する
_QUOTE_STRIP = re.compile(r"[\s、。，．,.!?！？「」『』（）()…・〜ー\-—\"'“”‘’]")
MIN_QUOTE_LEN = 4


def _normalize_quote(text: str) -> str:
    return _QUOTE_STRIP.sub("", unicodedata.normalize("NFKC", text or ""))


def _quote_grounded(quote: str, user_texts: list[str]) -> bool:
    q = _normalize_quote(quote)
    return len(q) >= MIN_QUOTE_LEN and any(q in _normalize_quote(t) for t in user_texts)


def _system_blocks(
    books: list[dict], isbn_to_id: dict[str, str], changes_text: str, history_text: str = "",
    cid_map: dict[str, dict] | None = None, gaps: list[str] | None = None,
) -> list[str]:
    gaps_text = "\n".join(f"- {g}" for g in gaps or []) or "（見つからない）"
    context = (
        f"# 持ち主の本棚（知識グラフより）\n{_shelf_text(books, isbn_to_id)}\n\n"
        f"# これまでの意味づけ（持ち主が付けた意味づけ。C1, C2… はID）\n{_concepts_text(cid_map or {}, isbn_to_id, books)}\n\n"
        f"# 著者のつながり（知識グラフより。同じ著者の本がどこにあるか）\n{_author_relations_text(books, isbn_to_id)}\n\n"
        f"# 知識グラフから見つけた並びのずれ（最大{MAX_GAPS}か所。本と場所を指すためだけに使う）\n{gaps_text}\n\n"
        f"# これまでの対話（新しい順。同じ問いを繰り返さないために使う）\n{history_text or '（まだない）'}\n\n"
        f"# 対話のきっかけ（前回の対話以降に持ち主がしたこと）\n{changes_text}"
    )
    return [SYSTEM_RULES_GRID if SHELF_MODE == "grid" else SYSTEM_RULES, context]


def _conversation(turns: list[dict], opening: str = OPENING_USER_MESSAGE) -> list[dict]:
    """知識グラフに残した発言を、そのまま交互のメッセージにする。"""
    messages = [{"role": "user", "content": opening}]
    for turn in turns[-MAX_TRANSCRIPT_TURNS:]:
        messages.append({"role": turn["role"], "content": turn["text"]})
    return messages


# 締めくくりの目安（持ち主の発言回数）。締めくくった後に持ち主が続けた場合は短めに数え直す。
WRAP_UP_RANGE = (3, 5)
WRAP_UP_RANGE_AFTER_CONTINUE = (1, 3)


def _wrap_up_rule(turns: list[dict]) -> str:
    """持ち主の発言回数から、今回締めくくるべきかの指示を作る。"""
    last_wrap = max((i for i, t in enumerate(turns) if t.get("is_wrap_up")), default=-1)
    n = sum(1 for t in turns[last_wrap + 1:] if t["role"] == "user")
    low, high = WRAP_UP_RANGE_AFTER_CONTINUE if last_wrap >= 0 else WRAP_UP_RANGE
    head = (
        f"一度締めくくった後、持ち主が話を続けました。続けてからの発言はこれで{n}回目です。"
        if last_wrap >= 0 else
        f"持ち主の発言はこれで{n}回目です。{low}〜{high}往復を目安に締めくくります。"
    )
    if n < low:
        rule = "まだ締めくくらず、問いかけを続ける（done は false）。"
    elif n < high:
        rule = ("並べた理由やつながりが語られ、話が一巡したと思えば締めくくってよい（done は true）。"
                "まだ聞きたいことがあれば問いかけを続ける（done は false）。")
    else:
        rule = "今回で必ず締めくくる（done は true）。"
    return f"{head}\n{rule}"


def _accepted_text(accepted: list[dict], isbn_to_id: dict[str, str]) -> str:
    if not accepted:
        return "（まだない）"
    lines = []
    for a in accepted:
        ids = " ".join(isbn_to_id[i] for i in (a.get("isbns") or []) if i in isbn_to_id)
        lines.append(f"- {a['text']}（{ids}）")
    return "\n".join(lines)


def _parse_json(raw: str) -> dict:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r"\{.*\}", raw or "", flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return {}


def _ids_to_isbns(ids, id_to_isbn: dict[str, str]) -> list[str]:
    if not isinstance(ids, list):
        return []
    out = []
    for i in ids:
        isbn = id_to_isbn.get(str(i).strip())
        if isbn and isbn not in out:
            out.append(isbn)
    return out


def _call_llm(system_blocks: list[str], messages: list[dict], max_tokens: int) -> dict:
    """Claude ではシステムプロンプト＋会話＋構造化出力で呼ぶ。
    それ以外のプロバイダーでは1つの文章にまとめ、出力からJSONを取り出す。"""
    try:
        raw = _llm.chat(system_blocks, messages, max_tokens=max_tokens, json_schema=RESPONSE_SCHEMA)
    except LLMDisabledError:
        raise HTTPException(status_code=503, detail=OFF_MESSAGE)
    except Exception as e:
        logger.exception("対話のLLM呼び出しに失敗しました")
        raise HTTPException(status_code=502, detail=f"LLMの応答を取得できませんでした: {e}")
    data = _parse_json(raw)
    if not isinstance(data.get("message"), str) or not data["message"].strip():
        logger.warning("対話のLLM応答を解釈できませんでした: %s", raw)
        raise HTTPException(status_code=502, detail="LLMの応答を解釈できませんでした。もう一度お試しください。")
    return data


def _neo4j_guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ServiceUnavailable:
        raise HTTPException(status_code=503, detail="知識グラフ(Neo4j)に接続できません。Neo4jを起動してください。")


# ============================================================
# エンドポイント
# ============================================================

@router.get("/mode")
def llm_mode():
    """画面に今のLLMのモードを出すため（off / mock / live）。"""
    return {"mode": _LLM_MODE}


class StartPrompt(BaseModel):
    text: str
    isbns: list[str] = []


class StartRequest(BaseModel):
    # 対話がどう始まったか（評価用に記録する）。
    # button: 見出しの「対話する」/ book: 本を選んで / prompt: 本棚の問いかけから / other
    trigger: str = "button"
    # 始めたときに本の詳細で開いていた本（なければ None）
    selected_isbn: str | None = None
    # 本棚の問いかけ（graph/prompts）から始めたときの問い。あれば、それを最初のひと言にする（LLM は呼ばない）
    prompt: StartPrompt | None = None


def _evaluation_guard(fn, *args, **kwargs):
    """評価用の記録。失敗しても対話は止めないが、記録が抜けたことは必ずログに残す。"""
    try:
        return fn(*args, **kwargs)
    except Exception:
        logger.exception("評価用の記録に失敗しました（%s）", getattr(fn, "__name__", fn))
        return None


@router.post("/start")
def start_dialogue(
    body: StartRequest | None = None,
    participant_id: str = Depends(resolve_participant_id),
):
    body = body or StartRequest()
    if _LLM_MODE == "off":
        raise HTTPException(status_code=503, detail=OFF_MESSAGE)
    books = _neo4j_guard(store.get_shelf_books, participant_id)
    if not books:
        raise HTTPException(status_code=400, detail="本棚に本がありません。「本を探す」から本を加えてください。")
    changes = _neo4j_guard(store.get_changes_since_last_dialogue, participant_id)

    recent = _neo4j_guard(store.get_recent_dialogues, participant_id, RECENT_DIALOGUES)

    isbn_to_id, id_to_isbn = _book_ids(books)
    changes_text, discussed = _changes_text(changes, books, isbn_to_id, recent)
    history_text = _history_text(recent)
    concepts = _neo4j_guard(store.get_concept_list, participant_id)
    gaps = _find_gaps(books, concepts, recent, isbn_to_id)

    system_blocks = _system_blocks(books, isbn_to_id, changes_text, history_text, _concept_ids(concepts), gaps)
    prompt_text = (body.prompt.text.strip() if body.prompt else "")[:200]
    opening = _opening_message(body.trigger, body.selected_isbn, prompt_text, books, isbn_to_id)
    messages = [
        {"role": "user", "content": opening},
        {"role": "system", "content": "最初のひと言を書いてください（最初のひと言のきまりに従う）。"},
    ]
    if prompt_text:
        # 本棚の問いかけから始めたときは、その問いをそのまま最初のひと言にする
        message = prompt_text
        focus_isbns = [i for i in (body.prompt.isbns or []) if i in isbn_to_id]
    else:
        data = _call_llm(system_blocks, messages, max_tokens=500)
        message = data["message"].strip()
        focus_isbns = _ids_to_isbns(data.get("focus"), id_to_isbn)
    session_id = str(uuid.uuid4())
    # 終える操作がないまま残った前の対話は、ここで「終わり」の記録を付けて閉じる
    _evaluation_guard(evaluation.close_open_sessions, participant_id)
    _neo4j_guard(
        store.create_session, participant_id, session_id, discussed, changes_text,
        opened_with_isbns=focus_isbns, history_text=history_text,
    )
    # 評価用: どう始まったかと、始まったときの本棚・意味づけの状態
    _evaluation_guard(evaluation.record_start, participant_id, session_id, body.trigger, body.selected_isbn,
                      llm_mode=_LLM_MODE, prompt=prompt_text or None)
    _evaluation_guard(evaluation.take_snapshot, participant_id, session_id, "start")
    _neo4j_guard(store.add_turn, participant_id, session_id, str(uuid.uuid4()), "assistant", message)

    return {
        "session_id": session_id,
        "message": message,
        "focus_isbns": focus_isbns,
        "discussed_isbns": discussed,
    }


class MessageRequest(BaseModel):
    text: str


def _respond(session_id: str, participant_id: str, info: dict, force_wrap_up: bool = False) -> dict:
    """会話の続きを LLM に書かせる。締めくくり（done）のときだけ、対話全体から
    まとめた意味づけの候補を保存して返す（会話の途中では候補を出さない）。"""
    # 会話の途中で並べ替えや意味づけが増えていることがあるので、本棚は毎回読み直す
    books = _neo4j_guard(store.get_shelf_books, participant_id)
    turns = _neo4j_guard(store.get_turns, participant_id, session_id)
    session_moves = _neo4j_guard(store.get_session_moves, participant_id, session_id)
    accepted = _neo4j_guard(store.get_accepted_meanings, participant_id, session_id)
    requested = _neo4j_guard(get_session_requested_books, participant_id, session_id)
    isbn_to_id, id_to_isbn = _book_ids(books)

    if force_wrap_up:
        progress = "持ち主が対話を終えようとしています。今回で必ず締めくくる（done は true）。"
        ask = "締めくくりのきまりに従って、この対話を振り返ってください。"
    else:
        progress = _wrap_up_rule(turns)
        ask = "持ち主の最後の発言に返事をしてください。対話の中で本を動かしていれば、その移動にも自然に触れてかまいません。"

    concepts = _neo4j_guard(store.get_concept_list, participant_id)
    cid_map = _concept_ids(concepts)
    recent = _neo4j_guard(store.get_recent_dialogues, participant_id, RECENT_DIALOGUES + 1)
    recent = [d for d in recent if d.get("first_question") != (turns[0]["text"] if turns else None)][:RECENT_DIALOGUES]
    system_blocks = _system_blocks(
        books, isbn_to_id, info.get("changes_text") or "（なし）", info.get("history_text") or "",
        cid_map, _find_gaps(books, concepts, recent, isbn_to_id),
    )
    note = (
        f"# 会話の進み具合\n{progress}\n\n"
        "# この対話の中で持ち主が動かした本（会話を受けて並べ替えた可能性がある）\n"
        f"{_session_moves_text(session_moves, books, isbn_to_id)}\n\n"
        f"# この対話で本棚に加わった意味づけ\n{_accepted_text(accepted, isbn_to_id)}\n\n"
        f"# この対話で頼まれて本棚に加わった本\n{_requested_text(requested, books, isbn_to_id)}\n\n"
        f"{ask}"
    )
    opening = _opening_message(info.get("start_trigger"), info.get("start_selected_isbn"),
                               info.get("start_prompt"), books, isbn_to_id)
    messages = _conversation(turns, opening)
    if messages[-1]["role"] != "user":
        # 補足(system)は持ち主の発言の後ろにしか置けない。途中で終えるときは
        # 「対話を終える」を押したことを持ち主側の合図として置く
        messages.append({"role": "user", "content": "（持ち主が「対話を終える」を押しました）"})
    messages.append({"role": "system", "content": note})
    data = _call_llm(system_blocks, messages, max_tokens=1000)
    message = data["message"].strip()
    done = force_wrap_up or data.get("done") is True

    assistant_turn_id = str(uuid.uuid4())
    _neo4j_guard(
        store.add_turn, participant_id, session_id, assistant_turn_id, "assistant", message,
        is_wrap_up=done,
    )

    proposals = []
    raw_proposals = data.get("proposals") if done and isinstance(data.get("proposals"), list) else []
    user_texts = [t["text"] for t in turns if t["role"] == "user"]
    for p in raw_proposals[:MAX_PROPOSALS]:
        if not isinstance(p, dict):
            continue
        meaning = str(p.get("meaning") or "").strip()[:MAX_MEANING_LEN]
        isbns = _ids_to_isbns(p.get("books"), id_to_isbn)
        # 既存の意味づけ（C1 など）への追加なら、その意味づけの名前で本をつなぐ
        target = cid_map.get(str(p.get("concept") or "").strip())
        if target:
            meaning = target["text"]
            isbns = [i for i in isbns if i not in target["isbns"]]
        if not meaning or not isbns:
            continue
        reason = str(p.get("reason") or "").strip()
        quote = str(p.get("quote") or "").strip()[:200]
        proposal_id = str(uuid.uuid4())
        # 対話全体をまとめた候補なので、締めくくりの発言から取り出したものとして記録する
        _neo4j_guard(
            store.add_proposal, participant_id, session_id, assistant_turn_id,
            proposal_id, meaning, isbns, reason,
            kind="extend" if target else "new", target_concept_id=target["concept_id"] if target else None,
            quote=quote,
        )
        # 根拠の発言が持ち主の発言に見つからない候補は、本棚に加えない（記録だけ残す）
        if not _quote_grounded(quote, user_texts):
            logger.info("根拠の発言が見つからない意味づけの候補を外しました: %s / %s", meaning, quote)
            _neo4j_guard(store.resolve_proposal, participant_id, proposal_id, "ungrounded")
            continue
        # 持ち主に確認せず、そのまま本棚（知識グラフ）に加える。
        # 持ち主が選んで反映した意味づけ（confirmed）と区別できるよう confidence は auto にする
        concept_id = _neo4j_guard(
            save_concept, isbns, meaning, participant_id=participant_id,
            origin="dialogue", confidence="auto",
        )
        _neo4j_guard(
            store.resolve_proposal, participant_id, proposal_id, "accepted",
            final_text=meaning, final_isbns=isbns, concept_id=concept_id,
        )
        proposals.append({
            "proposal_id": proposal_id, "concept_id": concept_id,
            "meaning": meaning, "isbns": isbns, "reason": reason, "extends": bool(target),
        })

    # 「本を入れて」と頼まれたら、冊数と希望を画面に返す（本を選んで置くのは /recommend/request/*）
    book_request = None
    req = data.get("book_request") if not done and isinstance(data.get("book_request"), dict) else {}
    try:
        count = int(req.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count > 0:
        book_request = {"count": min(count, MAX_REQUEST_BOOKS), "wish": str(req.get("wish") or "").strip()}
        # 評価用: 対話の中で「本を入れて」と頼まれた回数（置いた本は Recommendation の trigger=request で数える）
        _evaluation_guard(evaluation.count_book_request, participant_id, session_id)

    return {
        "message": message,
        "focus_isbns": _ids_to_isbns(data.get("focus"), id_to_isbn),
        "proposals": proposals,
        "done": done,
        "book_request": book_request,
    }


def _requested_text(requested: list[dict], books: list[dict], isbn_to_id: dict[str, str]) -> str:
    if not requested:
        return "（まだない）"
    by_isbn = {b["isbn"]: b for b in books}
    lines = []
    for r in requested:
        b = by_isbn.get(r["isbn"])
        head = _label(b, isbn_to_id) if b else f"「{r['title']}」"
        lines.append(f"- {head}（お願い「{r.get('wish') or '本を加えて'}」から。理由: {r.get('reason') or 'なし'}）")
    return "\n".join(lines)


def _active_session(participant_id: str, session_id: str) -> dict:
    info = _neo4j_guard(store.get_session_info, participant_id, session_id)
    if not info:
        raise HTTPException(status_code=404, detail="対話が見つかりません")
    if info["status"] != "active":
        raise HTTPException(status_code=400, detail="この対話はもう終わっています")
    return info


@router.post("/{session_id}/message")
def send_message(session_id: str, body: MessageRequest, participant_id: str = Depends(resolve_participant_id)):
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="メッセージが空です")
    info = _active_session(participant_id, session_id)
    _neo4j_guard(store.add_turn, participant_id, session_id, str(uuid.uuid4()), "user", text)
    return _respond(session_id, participant_id, info)


@router.post("/{session_id}/wrap-up")
def wrap_up(session_id: str, participant_id: str = Depends(resolve_participant_id)):
    """持ち主が途中で「対話を終える」を押したとき。LLM に締めくくらせ、
    対話全体からまとめた意味づけを本棚に加えて返す。"""
    info = _active_session(participant_id, session_id)
    return _respond(session_id, participant_id, info, force_wrap_up=True)


class AcceptRequest(BaseModel):
    # 持ち主が名前や対象の本を直してから採用できるようにする（未指定なら提案のまま）
    meaning: str | None = None
    isbns: list[str] | None = None


@router.post("/{session_id}/proposals/{proposal_id}/accept")
def accept_proposal(
    session_id: str, proposal_id: str, body: AcceptRequest,
    participant_id: str = Depends(resolve_participant_id),
):
    proposal = _neo4j_guard(store.get_proposal, participant_id, proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="提案が見つかりません")
    if proposal["status"] != "pending":
        raise HTTPException(status_code=400, detail="この提案はもう処理済みです")

    meaning = (body.meaning or proposal["text"]).strip()[:MAX_MEANING_LEN]
    isbns = body.isbns if body.isbns else proposal["isbns"]
    if not meaning or not isbns:
        raise HTTPException(status_code=400, detail="意味づけの名前と本が必要です")

    concept_id = _neo4j_guard(
        save_concept, isbns, meaning, participant_id=participant_id,
        origin="dialogue", confidence="confirmed",
    )
    _neo4j_guard(
        store.resolve_proposal, participant_id, proposal_id, "accepted",
        final_text=meaning, final_isbns=isbns, concept_id=concept_id,
    )
    return {"concept_id": concept_id, "meaning": meaning, "isbns": isbns}


@router.post("/{session_id}/proposals/{proposal_id}/reject")
def reject_proposal(session_id: str, proposal_id: str, participant_id: str = Depends(resolve_participant_id)):
    proposal = _neo4j_guard(store.get_proposal, participant_id, proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="提案が見つかりません")
    if proposal["status"] == "pending":
        _neo4j_guard(store.resolve_proposal, participant_id, proposal_id, "rejected")
    return {"status": "rejected"}


@router.post("/{session_id}/continue")
def continue_dialogue(session_id: str, participant_id: str = Depends(resolve_participant_id)):
    """締めくくりのあと「もう少し話す」を選んだとき。確認中の候補は置き換えにして、
    次の締めくくりで対話全体から改めてまとめ直す。"""
    _active_session(participant_id, session_id)
    count = _neo4j_guard(store.supersede_pending_proposals, participant_id, session_id)
    return {"superseded": count}


@router.post("/{session_id}/end")
def end_dialogue(session_id: str, participant_id: str = Depends(resolve_participant_id)):
    # 評価用: 終わったときの状態（締めくくりのあとの自動のおすすめも入った状態）
    _evaluation_guard(evaluation.take_snapshot, participant_id, session_id, "end", closed_by="end_button")
    _neo4j_guard(store.end_session, participant_id, session_id)
    return {"status": "ended"}
