"""2段階の対話の進行（docs/育つ本棚_実装定義.md 第5部）。

どのきっかけを聞くか・いつ閉じるか・いつ段階を変えるかはサーバー（このモジュール）が決める。
最初の問いもサーバーが決まった形で作り（first_question）、LLM はつなぎの一言と、開いた深掘りだけを書く（5.5）。
LLM に渡すのは、今のきっかけの本（書名・段と位置・未読）・残りの往復数・そのきっかけでの会話だけ（型は渡さない）。
LLM の文は検証し（check_text: 『』の書名・禁止語・問いは1つ・理由の候補を示さない・字数）、通らなければ1回出し直させ、
それでもだめなら決まった文にする（question_fallback）。状態は確定スキーマの Session（phase）と Cue（status・turns）に置く。

  第1段階（phase = 1）: きっかけ（graph/kg/dialogue_plan.py の find_cues）を一覧の順に聞く
    - 焦点の本がすべて「答えあり」のきっかけは飛ばす（cue_skipped・already_answered）
    - 1つのきっかけで max_turns_per_cue 往復まで。LLM が move_on（「特に意味はない」など）を返したら閉じる
    - 閉じたら、画面がそのきっかけの意味づけを取り出して確かめ（/meanings/extract の cluster_id）、済んだら advance を呼ぶ
    - 終わる条件: 対象の本すべてに答えがある（all_answered）／経過時間が phase1_time_limit_min に達した（time_limit。
      残りのきっかけは cue_skipped・time_limit）／聞くきっかけが残っていない（all_asked）
    - 読み終えた本の問い（read_completed）があれば、その本を最初に聞く（4.0 の問い）
  自由に選ぶ段階（phase = 3）【新規：2026-12-02 選んで話す】: 第1段階が終わったら、持ち主が本棚で好きな本を選んで
    話せるようにする（select）。選んだ本は cue_type = selected のきっかけになり、聞き方・閉じ方・確認は第1段階と同じ。
    何度でも選べる（大きいまとまり・小さいまとまり・段をまたぐまとまり）。「次へ」（end_free）で第2段階に進む
  第2段階（phase = 2）: 決まった文で思い入れのある本をたずねる。持ち主は読んだ本から何冊でも選び、本ごとに思い入れを書く。
    書いた文は、理由・引用をそのままにした evocation（phase = deep）になり、LLM が作ったテーマのラベルだけを1回確かめる
    （cherish_review。確かめるまでは proposed）。確かめ終えたら advance で終わり
  終わり（phase = 0）: 画面が推薦に進む

きっかけの status: pending → asked（聞いている）→ closed（聞き終えた。確認待ち）→ answered（確認まで済んだ）／skipped。
ログ（MeaningEvent）: cue_start・cue_end・cue_skipped・question_fallback・phase_end・cherish_choice・cherish_none（5.6）。
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Callable

from pydantic import BaseModel

from .config import DialogueSettings, load_dialogue_settings
from .dialogue_plan import find_cues
from .llm_json import LLMOutputError, call_json

logger = logging.getLogger(__name__)

PHASE1, PHASE2, DONE = 1, 2, 0
FREE = 3   # 自由に選ぶ段階（第1段階と第2段階のあいだ）


class TurnOut(BaseModel):
    message: str
    move_on: bool = False


class BridgeOut(BaseModel):
    bridge: str = ""


# Claude の構造化出力の決まり（tests/kg/test_llm_schemas.py で検査する）
TURN_SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string"}, "move_on": {"type": "boolean"}},
    "required": ["message", "move_on"],
    "additionalProperties": False,
}
BRIDGE_SCHEMA = {
    "type": "object",
    "properties": {"bridge": {"type": "string"}},
    "required": ["bridge"],
    "additionalProperties": False,
}

# 5.5 の決まり（禁止語は設定から差し込む）
TURN_RULES = """あなたは、本棚の持ち主の話を聞く聞き手です。JSON だけを出力します。

# 決まり
- 持ち主の最後の答えを受けて、開いた問いを1つだけ返す（例「そのとき、どんなことがありましたか？」
  「もう少し聞かせてもらえますか？」）。{max_chars}字以内。です・ます調で、やわらかく
- 『』で囲んでよい書名は「今聞いている本」だけ。ほかの本や、本棚の外の話題に移らない
- 並びの理由を決めつけない。理由の候補や選択肢を示さない（「〜だからですか？」「〜ですか、それとも〜ですか？」と聞かない）
- 本の分け方や並べ方を表す言葉を使わない。とくに次の言葉は使わない: {banned}
  （ただし、持ち主が直前の答えで使った言葉は、そのまま受けて使ってよい）
- 持ち主の答えが並べ方の説明だけ（「同じ作家だから」「色でそろえた」など）で、残りの往復が 1 以上なら、
  move_on にせず、その答えについての開いた問いを1つだけ聞く（例「どんなきっかけで、そうしたのですか？」）
- 印象に残っている本・思い入れのある本・心に残った内容は聞かない（対話の最後に別にたずねるため）
- 1回の発言で問うのは1つだけ。答えを先回りしない
- 読んでいない本（未読）については、内容の感想ではなく、どんな期待から置いたかを聞く
- 持ち主が「特に意味はない」「理由はない」のように答えたら、それ以上聞かずに短くお礼を言い、move_on を true にする
- 残りの往復が 0 のときは、問いかけずに短くお礼を言い、move_on を true にする
- 十分に語られたら、move_on を true にしてよい（そのときは問いかけずにお礼を言う）

# 出力（JSONのみ）
{{"message": "持ち主への発言", "move_on": false}}"""

BRIDGE_RULES = """あなたは、本棚の持ち主の話を聞く聞き手です。JSON だけを出力します。
持ち主の直前の答えを受けて、次の話題に移る前の「つなぎの一言」を書く。{max_chars}字以内の一文で、問いかけはしない
（例「お話ありがとうございます。では、隣の段も見てみますね。」）。書名は出さない。次の言葉は使わない: {banned}
いらなければ空の文字列にする。
# 出力（JSONのみ）
{{"bridge": "…"}}"""

FALLBACK_FOLLOWUP = "もう少し聞かせてもらえますか？"
FALLBACK_THANKS = "教えてくださって、ありがとうございます。"
READ_COMPLETED_TEXT = "『{title}』を読み終えたんですね。{before}読んでみてどうでしたか？"
UNREAD_TEXT = "まだ読んでいない『{title}』は、どんな期待から置きましたか？"
CHERISH_TEXT_MANY = "上の段に{books}を置いていますね。この中に、特に思い入れのある本はありますか？ ほかの段の本でもかまいません。"
CHERISH_TEXT_NONE = "この本棚の中に、特に思い入れのある本はありますか？"
FREE_TEXT_START = ("本棚の中から、意味づけをしたい本を選んでください。1冊でも何冊でも、段をまたいでもかまいません。"
                   "選んだら「この本について話す」を押してください。")
FREE_TEXT_FIRST = ("ありがとうございました。ほかにも意味づけしたい本があれば、本棚で本を選んで話してください。"
                   "大きなまとまりでも、その中の一部でも、段をまたいでもかまいません。")
NO_CHERISH_TEXT = "特にない"
_SUGGEST = re.compile(r"(から|ため|ので)(です|でしょう)か|それとも|または")


def _short(title: str | None, n: int = 24) -> str:
    t = (title or "").split(" : ")[0].split("：")[0]
    return t[:n]


def cherish_text(titles: list[str]) -> str:
    """第2段階の決まった文（5.4）。"""
    if not titles:
        return CHERISH_TEXT_NONE
    return CHERISH_TEXT_MANY.format(books="や".join(f"『{_short(t)}』" for t in titles[:2]))


def first_question(cue_type: str, titles: list[str], *, unread: list[str] | None = None,
                   hopes: list[str] | None = None) -> str:
    """最初の問い（サーバーが作る。5.5 の表）。titles はきっかけの本の書名（本棚の並び順）。型の言葉は出さない。"""
    names = [f"『{_short(t)}』" for t in titles]
    if cue_type == "read_completed":
        before = f"読む前は「{'」「'.join(hopes[:2])}」とのことでしたが、" if hopes else ""
        return READ_COMPLETED_TEXT.format(title=_short(titles[0]), before=before)
    if cue_type == "selected":   # 持ち主が自分で選んだ本（自由に選ぶ段階）
        if len(names) == 1:
            text = f"選んだ{names[0]}は、あなたにとってどんな本ですか？"
        elif len(names) > 4:
            text = f"選んだ{''.join(names[:3])}など{len(names)}冊は、どんなまとまりですか？"
        else:
            text = f"選んだ{''.join(names)}は、どんなまとまりですか？"
    elif cue_type == "cluster" and len(names) == 1:
        text = f"{names[0]}について、教えてください。"
    elif cue_type == "cluster" and len(names) > 4:   # まとまりは段まるごとのこともあるので、書名は3冊まで
        text = f"{''.join(names[:3])}など、{len(names)}冊の並びについて、教えてください。"
    elif cue_type == "density":   # 「〜から〜までの並び」は使わない（離れた本もまとめるため。5.5）
        text = f"{''.join(names[:3])}など、{len(names)}冊の本について、聞かせてください。"
    elif len(names) > 4:
        text = f"{names[0]}から{names[-1]}までの並びについて、教えてください。"
    else:
        text = f"{''.join(names)}と並んでいますね。この並びについて教えてください。"
    if unread:
        text += UNREAD_TEXT.format(title=_short(unread[0]))
    return text


def check_text(text: str, *, allowed_titles: list[str], banned: tuple[str, ...], max_chars: int,
               allow_question: bool = True, allowed_words: tuple[str, ...] = (),
               user_text: str | None = None) -> list[str]:
    """LLM の文の検証（5.5）。落ちた決まりの一覧（空なら通った）。
    禁止語は、allowed_words（色々・景色 など）に一致する部分を除いてから調べる。user_text（深掘りのときの、直前の
    持ち主の発話）に出てきた禁止語は使ってよい（本人の言葉を受けて聞くため。つなぎの一言では渡さない）。"""
    bad = []
    t = (text or "").strip()
    if not t:
        bad.append("empty")
    if len(t) > max_chars:
        bad.append("too_long")
    scan = t
    for w in sorted(allowed_words, key=len, reverse=True):
        if w:
            scan = scan.replace(w, "\x00")
    said = user_text or ""
    hit = [w for w in banned if w in scan and w not in said]
    if hit:
        bad.append("banned_word:" + ",".join(hit))
    for name in re.findall(r"『(.+?)』", t):
        if not any(name and (full.startswith(name) or name in full) for full in allowed_titles):
            bad.append("title_not_in_cue")
            break
    q = t.count("？") + t.count("?")
    if q > 1:
        bad.append("multiple_questions")
    if q and not allow_question:
        bad.append("question_in_bridge")
    if _SUGGEST.search(t):
        bad.append("suggests_reason")
    return bad


class DialogueFlowError(ValueError):
    """今の段階ではできない操作（画面に出せる文）。"""


class DialogueFlow:
    def __init__(self, repo, llm, settings: DialogueSettings | None = None,
                 now: Callable[[], datetime] | None = None,
                 on_utterance: Callable[[str, str, str, str], None] | None = None,
                 meaning_writer: Callable[..., dict] | None = None,
                 colors: Callable[[list[str]], dict] | None = None):
        """on_utterance(session_id, utterance_id, role, text): 発話を確定スキーマに残したあとに呼ぶ
        （今のアプリのグラフにも同じ ID で残すため。role は user / assistant）。
        meaning_writer(user_id, isbn, text, utterance_id, session_id=): 第2段階で書いた思い入れを意味づけ（proposed）にし、
        確認のカード（dict）を返す。省けば確認待ちの evocation を直接作る（テスト用）。
        colors(isbns): 表紙の平均色（Lab）。デザインの型に使う（SQLite の registered_books.cover_lab）。"""
        self.repo = repo
        self.llm = llm
        self.s = settings or load_dialogue_settings()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.on_utterance = on_utterance
        self.meaning_writer = meaning_writer or self._write_meaning
        self.colors = colors

    # ---------------------------------------------------------------- 記録
    def _say(self, session_id: str, role: str, text: str, cue_id: str | None, type: str = "speech") -> str:
        uid = str(uuid.uuid4())
        self.repo.add_utterance(session_id, "user" if role == "user" else "system", text, utterance_id=uid,
                                created_at=self.now(), type=type, cluster_id=cue_id)
        if self.on_utterance:
            try:
                self.on_utterance(session_id, uid, role, text)
            except Exception as e:  # noqa: BLE001 - 今のグラフに残せなくても対話は続ける
                logger.warning("発話を今のグラフに残せませんでした: %s", e)
        return uid

    def _log(self, action: str, **ev) -> None:
        try:
            self.repo.log_event({"action": action, **ev}, at=self.now())
        except Exception as e:  # noqa: BLE001
            logger.warning("対話のログを残せませんでした（%s）: %s", action, e)

    # ---------------------------------------------------------------- 状態
    def _session(self, session_id: str):
        s = self.repo.get_session(session_id)
        if s is None:
            raise DialogueFlowError("対話が見つかりません")
        return s

    def _cues(self, session_id: str):
        return self.repo.cues(session_id)

    def _current(self, session_id: str):
        return next((c for c in self._cues(session_id) if c.status == "asked"), None)

    def _books(self, user_id: str) -> dict[str, dict]:
        """対話の材料にする本（眠っている本は含まない。repository.shelf_books）。"""
        # 書名・未読の参照用。選んで話すきっかけには眠っている本（推薦で入った未読の本）も入りうるので含める
        return {b["isbn"]: b for b in self.repo.shelf_books(user_id, include_dormant=True)}

    def _progress(self, session_id: str) -> dict:
        """画面に出す進み具合: 聞いた（または聞いている）きっかけの数と、きっかけの数（飛ばしたものを除く）。
        answered_books・total_books は、答えが出た本の数と対象の本の数。"""
        cs = [c for c in self._cues(session_id) if c.cue_type not in ("deep", "selected")]
        targets = {i for c in cs for i in c.focal_isbns}
        answered = set(self.repo.answered_isbns(session_id)) & targets
        live = [c for c in cs if c.status != "skipped"]
        return {"asked": sum(1 for c in live if c.status != "pending"), "total": len(live),
                "answered_books": len(answered), "total_books": len(targets)}

    # ---------------------------------------------------------------- LLM（つなぎ・深掘り）と検証
    def _titles(self, cue, books: dict[str, dict]) -> list[str]:
        return [(books.get(i) or {}).get("title") or i for i in cue.isbns]

    def _checked(self, call, check, fallback: str, *, user_id: str, session_id: str, cue, what: str):
        """LLM を呼び、検証を通らなければ1回出し直させる。それでもだめなら fallback（question_fallback を残す）。"""
        feedback = None
        failed: list[str] = []
        for attempt in range(2):
            try:
                out = call(feedback)
            except LLMOutputError as e:
                failed = [f"json_invalid: {str(e)[:80]}"]
                continue
            failed = check(out)
            if not failed:
                return out, None
            feedback = "前の出力は決まりに合いませんでした: " + "・".join(failed) + "。決まりを守って書き直してください。"
        self._log("question_fallback", user_id=user_id, session_id=session_id, cluster_id=cue.id, kind=what,
                  detail=",".join(failed))
        return None, fallback

    def _bridge(self, user_id: str, session_id: str, cue) -> str:
        """つなぎの一言（直前の持ち主の答えがあるときだけ）。通らなければ付けない。"""
        last = next((u["text"] for u in reversed(self.repo.session_utterances(session_id)) if u["speaker"] == "user"),
                    None)
        if not last:
            return ""
        s = self.s
        rules = BRIDGE_RULES.format(max_chars=s.bridge_max_chars, banned="・".join(s.banned_words))

        def call(feedback):
            content = f"# 持ち主の直前の答え\n{last}" + (f"\n\n# 注意\n{feedback}" if feedback else "")
            return call_json(self.llm, [rules], [{"role": "user", "content": content}], BridgeOut,
                             json_schema=BRIDGE_SCHEMA, max_tokens=200, retries=0)

        def check(out):
            if not out.bridge.strip():
                return []
            return check_text(out.bridge, allowed_titles=[], banned=s.banned_words, max_chars=s.bridge_max_chars,
                              allow_question=False, allowed_words=s.allowed_words)

        out, fb = self._checked(call, check, "", user_id=user_id, session_id=session_id, cue=cue, what="bridge")
        return "" if out is None else out.bridge.strip()

    def _followup(self, user_id: str, session_id: str, cue, remaining: int) -> TurnOut:
        """持ち主の答えへの返事（開いた深掘り1つ、またはお礼で move_on）。"""
        s = self.s
        books = self._books(user_id)
        titles = self._titles(cue, books)
        lines = []
        for i, isbn in enumerate(cue.isbns, start=1):
            b = books.get(isbn) or {"title": isbn}
            place = (f"{b['tier'] + 1}段目・{b['position'] + 1}番目" if b.get("tier") is not None else "")
            unread = "・未読" if b.get("read_status") == "unread" else ""
            lines.append(f"- B{i}『{_short(b.get('title'), 40)}』（{place}{unread}）")
        talk = [u for u in self.repo.session_utterances(session_id) if u.get("cluster_id") == cue.id]
        history = [f"{'持ち主' if u['speaker'] == 'user' else '聞き手'}: {u['text']}" for u in talk]
        last_user = next((u["text"] for u in reversed(talk) if u["speaker"] == "user"), None)
        rules = TURN_RULES.format(max_chars=s.followup_max_chars, banned="・".join(s.banned_words))

        def call(feedback):
            content = ("# 今聞いている本\n" + "\n".join(lines) + f"\n\n# 残りの往復\n{remaining}"
                       + "\n\n# この話題での会話\n" + ("\n".join(history) or "（まだない）")
                       + "\n\n持ち主の最後の発言に返事をしてください。" + (f"\n\n# 注意\n{feedback}" if feedback else ""))
            return call_json(self.llm, [rules], [{"role": "user", "content": content}], TurnOut,
                             json_schema=TURN_SCHEMA, max_tokens=400, retries=0)

        def check(out):
            return check_text(out.message, allowed_titles=titles, banned=s.banned_words,
                              max_chars=s.followup_max_chars, allow_question=not (out.move_on or remaining <= 0),
                              allowed_words=s.allowed_words, user_text=last_user)

        out, fb = self._checked(call, check, "", user_id=user_id, session_id=session_id, cue=cue, what="followup")
        if out is not None:
            return out
        done = remaining <= 0
        return TurnOut(message=FALLBACK_THANKS if done else FALLBACK_FOLLOWUP, move_on=done)

    # ---------------------------------------------------------------- 問う
    def _ask(self, user_id: str, session_id: str, cue, *, bridge_on: bool = True, phase: int = PHASE1) -> dict:
        """きっかけの最初の問い（サーバーが作る）。直前の答えがあれば、LLM のつなぎの一言を前に付ける。"""
        books = self._books(user_id)
        titles = self._titles(cue, books)
        unread = [(books.get(i) or {}).get("title") or i for i in cue.isbns
                  if (books.get(i) or {}).get("read_status") == "unread"]
        hopes = None
        if cue.cue_type == "read_completed":
            hopes = [m["text"] for m in self.repo.expectation_meanings(user_id, cue.isbns[0]) if m.get("text")]
            unread = []
        question = first_question(cue.cue_type, titles, unread=unread, hopes=hopes)
        bridge = self._bridge(user_id, session_id, cue) if bridge_on else ""
        message = f"{bridge}{question}" if bridge else question
        self.repo.update_cue(cue.id, status="asked")
        self._say(session_id, "assistant", message, cue.id)
        self._log("cue_start", user_id=user_id, session_id=session_id, cluster_id=cue.id, kind=cue.cue_type,
                  detail=",".join(cue.isbns), choice=",".join(cue.focal_isbns))
        return {"type": "question", "message": message, "cluster_id": cue.id, "focus_isbns": list(cue.isbns),
                "phase": phase, "progress": self._progress(session_id)}

    # ---------------------------------------------------------------- 操作
    def start(self, user_id: str, session_id: str) -> dict:
        """きっかけの一覧を作り、最初のきっかけについて問う（Session は呼び出し側で作っておく）。"""
        books = self._books(user_id)
        colors = {}
        if self.colors:
            try:
                colors = self.colors(sorted(books)) or {}
            except Exception as e:  # noqa: BLE001 - 色がなくても対話はできる（デザインの型が出ないだけ）
                logger.warning("表紙の色を読めませんでした: %s", e)
        # system_cues が False なら、システムのきっかけは作らず、最初から本棚で選んで話す（読み終えた本の問いだけ先に聞く）
        cues = find_cues(self.repo, user_id, self.s, colors=colors) if self.s.system_cues else []
        cue = self.repo.take_question_cue(user_id, session_id, at=self.now())
        if cue and cue["kind"] == "read_completed" and cue["isbns"] and cue["isbns"][0] in books:
            cues.insert(0, {"id": str(uuid.uuid4()), "cue_type": "read_completed", "isbns": [cue["isbns"][0]],
                            "focal_isbns": [cue["isbns"][0]], "priority": 0, "reading_order": None,
                            "order": -1, "status": "pending"})
        self.repo.create_cues(session_id, cues)
        self.repo.set_session_phase(session_id, phase=PHASE1)
        return self.advance(session_id, user_id=user_id)

    def reply(self, session_id: str, text: str) -> dict:
        """持ち主の答え。往復の上限か move_on で、そのきっかけを閉じる（cluster_done）。"""
        sess = self._session(session_id)
        cue = self._current(session_id)
        if cue is None:
            raise DialogueFlowError("今は答えを受け付けていません")
        self._say(session_id, "user", text, cue.id)
        turns = cue.turns + 1
        remaining = max(0, self.s.max_turns_per_cue - turns)
        self.repo.update_cue(cue.id, turns=turns)
        out = self._followup(sess.user_id, session_id, cue, remaining)
        done = out.move_on or remaining <= 0
        self._say(session_id, "assistant", out.message.strip(), cue.id)
        if done:
            self.repo.update_cue(cue.id, status="closed")
        return {"type": "answer", "message": out.message.strip(), "cluster_id": cue.id, "cluster_done": done,
                "focus_isbns": list(cue.isbns), "phase": sess.phase or PHASE1, "progress": self._progress(session_id)}

    def advance(self, session_id: str, user_id: str | None = None) -> dict:
        """きっかけの確認が済んだら呼ぶ。次のきっかけの問い・第2段階の問い・終わり（done）のどれかを返す。"""
        sess = self._session(session_id)
        user_id = user_id or sess.user_id
        cues = self._cues(session_id)
        if any(c.status == "asked" for c in cues):
            raise DialogueFlowError("まだ聞いているきっかけがあります")
        answered = set(self.repo.answered_isbns(session_id))
        for c in cues:
            if c.status == "closed":
                self.repo.update_cue(c.id, status="answered")
                self._log("cue_end", user_id=user_id, session_id=session_id, cluster_id=c.id, kind=c.cue_type,
                          detail=",".join(c.isbns), choice=",".join(c.focal_isbns), turns=c.turns,
                          answered_books=sum(1 for i in c.focal_isbns if i in answered))
        if sess.phase == FREE:
            return self._free_prompt(session_id, first=False)
        if sess.phase == PHASE1:
            phase1 = [c for c in cues if c.cue_type not in ("deep", "selected")]
            targets = {i for c in phase1 for i in c.focal_isbns}
            elapsed = (self.now() - sess.started_at).total_seconds() / 60
            limit = self.s.phase1_time_limit_min
            over = limit is not None and elapsed >= limit
            pending = []
            for c in phase1:
                if c.status != "pending":
                    continue
                if not over and set(c.focal_isbns) <= answered:   # 焦点の本がすべて答えあり → 飛ばす
                    self.repo.update_cue(c.id, status="skipped")
                    self._log("cue_skipped", user_id=user_id, session_id=session_id, cluster_id=c.id,
                              kind=c.cue_type, result="already_answered", detail=",".join(c.isbns))
                else:
                    pending.append(c)
            reason = ("all_answered" if targets <= answered else
                      "time_limit" if over else
                      "all_asked" if not pending else None)
            if reason is None:
                return self._ask(user_id, session_id, pending[0])
            if reason == "time_limit":
                for c in pending:
                    self.repo.update_cue(c.id, status="skipped")
                    self._log("cue_skipped", user_id=user_id, session_id=session_id, cluster_id=c.id,
                              kind=c.cue_type, result="time_limit", detail=",".join(c.isbns))
            # 一度も問われなかった本: どのきっかけでも聞いていない本
            asked_books = {i for c in self._cues(session_id) if c.cue_type not in ("deep", "selected")
                           and c.status in ("asked", "closed", "answered") for i in c.isbns}
            unasked = len(targets - asked_books)
            self._log("phase_end", user_id=user_id, session_id=session_id, phase=1, end_reason=reason,
                      unasked_books=unasked, elapsed_min=round(elapsed, 3), turns=sum(c.turns for c in phase1))
            if self.s.free_selection or not self.s.system_cues:   # 持ち主が本棚で選んで話す段階へ
                self.repo.set_session_phase(session_id, phase=FREE, phase1_ended_at=self.now(), end_reason=reason)
                return self._free_prompt(session_id, first=True, opening=not asked_books)
            self.repo.set_session_phase(session_id, phase=PHASE2, phase1_ended_at=self.now(),
                                        phase2_started_at=self.now(), end_reason=reason)
            return self._cherish_question(user_id, session_id)
        if sess.phase == PHASE2:
            return self._finish(user_id, session_id, sess)
        return {"type": "done", "phase": DONE}

    # ---------------------------------------------------------------- 自由に選ぶ段階
    def _free_prompt(self, session_id: str, *, first: bool, opening: bool = False) -> dict:
        """opening: まだ何も聞いていない（対話の最初）。2回目からは何も言わない（持ち主は好きなだけ選べるので、
        「ほかにもありますか」とは聞かない。画面は選べる状態に戻るだけ）。"""
        if not first:
            return {"type": "free", "message": None, "phase": FREE, "progress": self._progress(session_id)}
        text = FREE_TEXT_START if opening else FREE_TEXT_FIRST
        self._say(session_id, "assistant", text, None)
        return {"type": "free", "message": text, "phase": FREE, "progress": self._progress(session_id)}

    def select(self, session_id: str, isbns: list[str]) -> dict:
        """自由に選ぶ段階: 持ち主が本棚で選んだ本について問う。選んだ本は本棚の読み順に並べ、cue_type = selected の
        きっかけにする（焦点は選んだ本すべて）。つなぎの一言は付けない（持ち主が自分で話題を選んだため）。"""
        sess = self._session(session_id)
        if sess.phase != FREE:
            raise DialogueFlowError("今は本を選んで話す時間ではありません")
        if self._current(session_id) is not None:
            raise DialogueFlowError("まだ話している本があります")
        # 持ち主が自分で選んだ本なら、推薦で入ってまだ読んでいない本でも話せる（2026-12-03）
        books = {b["isbn"]: b for b in self.repo.shelf_books(sess.user_id, include_dormant=True)
                 if b["tier"] is not None}
        picked = list(dict.fromkeys(i for i in isbns or [] if i))
        if not picked:
            raise DialogueFlowError("本棚で本を選んでください")
        unknown = [i for i in picked if i not in books]
        if unknown:
            raise DialogueFlowError("本棚に並んでいる本から選んでください")
        picked.sort(key=lambda i: (books[i]["tier"], books[i]["position"], i))
        n = sum(1 for c in self._cues(session_id) if c.cue_type == "selected")
        cue = self.repo.add_cue(session_id, {"id": str(uuid.uuid4()), "cue_type": "selected", "isbns": picked,
                                             "focal_isbns": list(picked), "priority": None, "reading_order": None,
                                             "order": 1000 + n, "status": "pending"})
        self._log("free_select", user_id=sess.user_id, session_id=session_id, cluster_id=cue.id,
                  shown=len(picked), detail=",".join(picked), round=n + 1)
        return self._ask(sess.user_id, session_id, cue, bridge_on=False, phase=FREE)

    def reselect(self, session_id: str) -> dict:
        """選んだ本について話している途中で「選び直す」: そのきっかけを飛ばして（skipped）、選べる状態に戻る。
        途中の答えは発話として残るが、意味づけは取り出さない。"""
        sess = self._session(session_id)
        if sess.phase != FREE:
            raise DialogueFlowError("今は本を選んで話す時間ではありません")
        cur = self._current(session_id)
        if cur is None or cur.cue_type != "selected":
            raise DialogueFlowError("選び直す本がありません")
        self.repo.update_cue(cur.id, status="skipped")
        self._log("free_reselect", user_id=sess.user_id, session_id=session_id, cluster_id=cur.id,
                  shown=len(cur.isbns), turns=cur.turns)
        return self._free_prompt(session_id, first=False)

    def end_free(self, session_id: str) -> dict:
        """自由に選ぶ段階を終えて、第2段階（思い入れの本）へ。"""
        sess = self._session(session_id)
        if sess.phase != FREE:
            raise DialogueFlowError("今は本を選んで話す時間ではありません")
        if self._current(session_id) is not None:
            raise DialogueFlowError("まだ話している本があります")
        cues = self._cues(session_id)
        for c in cues:   # 閉じたまま確認を終えていないきっかけがあれば、ここで済ませる
            if c.status == "closed":
                self.repo.update_cue(c.id, status="answered")
        chosen = [c for c in cues if c.cue_type == "selected"]
        self._log("free_end", user_id=sess.user_id, session_id=session_id, shown=len(chosen),
                  turns=sum(c.turns for c in chosen))
        self.repo.set_session_phase(session_id, phase=PHASE2, phase2_started_at=self.now())
        return self._cherish_question(sess.user_id, session_id)

    # ---------------------------------------------------------------- 第2段階
    def _cherish_candidates(self, user_id: str) -> tuple[list[dict], list[dict]]:
        """第2段階の候補（上の段の読んだ本から cherished_candidates 冊。確認済みの意味づけがある本を優先し、同じなら左から）
        と、ほかの読んだ本。推薦で入った未読の本は出さない（shelf_books が除く）。"""
        books = [b for b in self.repo.shelf_books(user_id) if b["tier"] is not None and b["read_status"] == "read"]
        if not books:
            return [], []
        top = min(b["tier"] for b in books)
        meant = {i for m in self.repo.list_meanings(user_id=user_id, status="confirmed") if m.invalid_at is None
                 for i, st in m.book_status.items() if st == "confirmed"}
        cands = sorted((b for b in books if b["tier"] == top),
                       key=lambda b: (b["isbn"] not in meant, b["position"]))[:self.s.cherished_candidates]
        ids = {b["isbn"] for b in cands}
        others = [b for b in sorted(books, key=lambda b: (b["tier"], b["position"])) if b["isbn"] not in ids]
        pick = lambda b: {"isbn": b["isbn"], "title": b["title"]}  # noqa: E731
        return [pick(b) for b in cands], [pick(b) for b in others]

    def _cherish_question(self, user_id: str, session_id: str) -> dict:
        cands, others = self._cherish_candidates(user_id)
        text = cherish_text([c["title"] for c in cands])
        self._say(session_id, "assistant", text, None)
        return {"type": "cherish", "message": text, "candidates": cands, "others": others, "phase": PHASE2}

    def _write_meaning(self, user_id: str, isbn: str, text: str, utterance_id: str, *, session_id=None) -> dict:
        """テスト用の meaning_writer: ラベルは書いた文の頭（LLM は使わない）。確認待ちで作り、カードの形で返す。"""
        from .models import MeaningIn
        m = self.repo.create_meaning(user_id, MeaningIn(
            kind="evocation", utterance_ids=[utterance_id], book_isbns=[isbn], theme_label=text.strip()[:20],
            reason_text=text.strip(), quote_text=text.strip(), confidence=1.0, phase="deep"), at=self.now())
        return {"meaning_id": m.id, "label": m.theme_label, "reason": m.reason_text, "quote": m.quote_text,
                "kind": "evocation", "books": [{"isbn": isbn, "status": "proposed"}]}

    def cherish(self, session_id: str, items: list[dict] | None) -> dict:
        """第2段階の答え。items: [{isbn, text}]（選んだ本と、本ごとに書いた思い入れ）。空か None なら「特にない」。
        本ごとに CHERISHES（chosen_from: 候補から top_candidates / ほかの本 other）と、書いた文の発話
        （Utterance。その本の deep のきっかけ）と、確認待ちの意味づけ（理由・引用は書いた文のまま）を残し、
        ラベルの確認のカードを返す（cherish_review）。確かめ終えたら advance で終わる。"""
        sess = self._session(session_id)
        if sess.phase != PHASE2:
            raise DialogueFlowError("今は思い入れの本をたずねていません")
        if any(c.cue_type == "deep" for c in self._cues(session_id)):
            raise DialogueFlowError("思い入れの本はもう選んであります")
        cands, others = self._cherish_candidates(sess.user_id)
        shown = ",".join(c["isbn"] for c in cands)
        items = [i for i in (items or []) if i.get("isbn")]
        if not items:
            self._say(session_id, "user", NO_CHERISH_TEXT, None, type="selection")
            self._log("cherish_none", user_id=sess.user_id, session_id=session_id, detail=shown)
            return self._finish(sess.user_id, session_id, sess)
        titles = {b["isbn"]: b["title"] for b in cands + others}
        isbns = [i["isbn"] for i in items]
        if len(set(isbns)) != len(isbns):
            raise DialogueFlowError("同じ本が2回選ばれています")
        for it in items:
            if it["isbn"] not in titles:
                raise DialogueFlowError("この本棚の読んだ本から選んでください")
            if not (it.get("text") or "").strip():
                raise DialogueFlowError(f"『{_short(titles[it['isbn']])}』の思い入れを書いてください")
        top = {c["isbn"] for c in cands}
        cards = []
        for it in items:
            isbn, text = it["isbn"], it["text"].strip()
            chosen_from = "top_candidates" if isbn in top else "other"
            self.repo.add_cherish(sess.user_id, isbn, session_id=session_id, chosen_from=chosen_from, at=self.now())
            deep = self.repo.add_cue(session_id, {"id": str(uuid.uuid4()), "cue_type": "deep", "isbns": [isbn],
                                                  "focal_isbns": [isbn], "status": "answered"})
            uid = self._say(session_id, "user", text, deep.id)
            cards.append(self.meaning_writer(sess.user_id, isbn, text, uid, session_id=session_id))
            self._log("cherish_choice", user_id=sess.user_id, session_id=session_id, isbn=isbn, choice=chosen_from,
                      detail=shown, chars=len(text))
        return {"type": "cherish_review", "meanings": cards, "phase": PHASE2}

    def _finish(self, user_id: str, session_id: str, sess) -> dict:
        self.repo.set_session_phase(session_id, phase=DONE)
        elapsed = ((self.now() - sess.phase2_started_at).total_seconds() / 60) if sess.phase2_started_at else 0.0
        deep = [c for c in self._cues(session_id) if c.cue_type == "deep"]
        self._log("phase_end", user_id=user_id, session_id=session_id, phase=2,
                  end_reason="cherished" if deep else "none", elapsed_min=round(elapsed, 3), cherished_books=len(deep))
        return {"type": "done", "phase": DONE}
