"""2段階の対話の進行（docs/育つ本棚_実装定義_2026-11-19.md 第5部）。

どのまとまりを聞くか・いつ次へ移るか・いつ段階を変えるかはサーバー（このモジュール）が決め、
LLM には「今聞くまとまり」「このまとまりを選んだわけ（違和感。持ち主には言わない）」「残りの往復数」だけを渡す（5.5）。
状態は確定スキーマの Session（phase）と TargetCluster（status・turns）に置く。

  第1段階（phase = 1）: まとまり（graph/kg/dialogue_plan.py）を、違和感のあるところから1つずつ聞く
    - 1つのまとまりで max_turns_per_cluster 往復まで。LLM が move_on（「特に意味はない」など）を返したら次へ
    - まとまりを閉じたら、画面がそのまとまりの意味づけを取り出して確かめ（/meanings/extract の cluster_id）、
      済んだら advance を呼ぶ
    - 本がすべて答えありになったまとまりは聞かない（skipped）
    - 聞くまとまりがなくなっても答えのない本があれば、その本をもう1回聞く（followup_rounds 回まで）
    - 終わる条件: 対象の本すべてに答えがある（all_answered）／聞き直しまで終えた（all_asked）／
      phase1_time_limit_min を設定していれば、その時間に達した（time_limit。既定は上限なし）
    - 読み終えた本の問い（read_completed）があれば、その本を1冊のまとまりとして最初に聞く
  第2段階（phase = 2）: 決まった文で思い入れのある本をたずねる（LLM に作らせない）。持ち主は本棚の読んだ本から
    何冊でも選び、選んだ本ごとに思い入れを書く。書いた文は、その本の意味づけ（evocation・確定・phase = deep）になる
    （meaning_writer。graph/kg/meaning_service.py の add_written_meaning）。「特にない」なら第2段階を飛ばす
  終わり（phase = 0）: 画面が推薦に進む

まとまりの status: pending（まだ）→ asked（聞いている）→ closed（聞き終えた。確認待ち）→ answered（確認まで済んだ）
／skipped（本がすべて答えありになったので聞かない）。
ログ（MeaningEvent）: cluster_start・cluster_end・phase_end・cherish_choice・cherish_none（5.6）。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Callable

from pydantic import BaseModel

from .config import DialogueSettings, load_dialogue_settings
from .dialogue_plan import find_target_clusters, followup_clusters
from .llm_json import call_json

logger = logging.getLogger(__name__)

PHASE1, PHASE2, DONE = 1, 2, 0


class TurnOut(BaseModel):
    message: str
    move_on: bool = False


# Claude の構造化出力の決まり（tests/kg/test_llm_schemas.py で検査する）
TURN_SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string"}, "move_on": {"type": "boolean"}},
    "required": ["message", "move_on"],
    "additionalProperties": False,
}

# 設計書 5.1 に 5.5 を加えたもの
TURN_RULES = """あなたは、本棚の持ち主に、本の並びについて短く問いかける聞き手です。JSON だけを出力します。

# 決まり
- 「今聞くまとまり」の本についてだけ話す。ほかの本や、まとまりの外の話題に移らない
- 並びの理由を決めつけない。答えを先回りして示さない（「上の段は好きな本ですよね」のような聞き方をしない）
- 1回の発言は、問いを1つだけ。80字以内。です・ます調で、やわらかく
- 読んでいない本（未読）については、内容の感想ではなく、どんな期待から置いたかを聞く
- 持ち主が「特に意味はない」「理由はない」のように答えたら、それ以上聞かずに短くお礼を言い、move_on を true にする
- 残りの往復が 0 のときは、問いかけずに短くお礼を言い、move_on を true にする
- 並びの理由が十分に語られたら、move_on を true にしてよい（そのときは問いかけずにお礼を言う）
- 「このまとまりを選んだわけ」があれば、それを手がかりに本と場所を指して聞く。ただし、わけ（分野が違う・同じ著者・
  同じ意味づけなど）は持ち主に言わない。分析の言葉（分類・カテゴリ・意味づけ など）も使わない

# 出力（JSONのみ）
{"message": "持ち主への発言", "move_on": false}"""

CHERISH_TEXT_MANY = "上の段に{books}を置いていますね。この中に、特に思い入れのある本はありますか？ ほかの段の本でもかまいません。"
CHERISH_TEXT_NONE = "この本棚の中に、特に思い入れのある本はありますか？"
NO_CHERISH_TEXT = "特にない"


def _short(title: str | None, n: int = 24) -> str:
    t = (title or "").split(" : ")[0].split("：")[0]
    return t[:n]


def cherish_text(titles: list[str]) -> str:
    """第2段階の決まった文（5.4）。"""
    if not titles:
        return CHERISH_TEXT_NONE
    return CHERISH_TEXT_MANY.format(books="や".join(f"『{_short(t)}』" for t in titles[:2]))


class DialogueFlowError(ValueError):
    """今の段階ではできない操作（画面に出せる文）。"""


class DialogueFlow:
    def __init__(self, repo, llm, settings: DialogueSettings | None = None,
                 now: Callable[[], datetime] | None = None,
                 on_utterance: Callable[[str, str, str, str], None] | None = None,
                 meaning_writer: Callable[..., object] | None = None):
        """on_utterance(session_id, utterance_id, role, text): 発話を確定スキーマに残したあとに呼ぶ
        （今のアプリのグラフにも同じ ID で残すため。role は user / assistant）。
        meaning_writer(user_id, isbn, text, utterance_id, session_id=): 第2段階で書いた思い入れを意味づけにする。
        省けば確定の evocation を直接作る（確かめた直後の処理は通さない。テスト用）。"""
        self.repo = repo
        self.llm = llm
        self.s = settings or load_dialogue_settings()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.on_utterance = on_utterance
        self.meaning_writer = meaning_writer or self._write_meaning

    # ---------------------------------------------------------------- 記録
    def _say(self, session_id: str, role: str, text: str, cluster_id: str | None, type: str = "speech") -> str:
        uid = str(uuid.uuid4())
        self.repo.add_utterance(session_id, "user" if role == "user" else "system", text, utterance_id=uid,
                                created_at=self.now(), type=type, cluster_id=cluster_id)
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

    def _clusters(self, session_id: str):
        return self.repo.target_clusters(session_id)

    def _current(self, session_id: str):
        return next((c for c in self._clusters(session_id) if c.status == "asked"), None)

    def _books(self, user_id: str) -> dict[str, dict]:
        """対話の材料にする本（眠っている本は含まない。repository.shelf_books）。"""
        return {b["isbn"]: b for b in self.repo.shelf_books(user_id)}

    def _progress(self, session_id: str) -> dict:
        """画面に出す進み具合: 答えが出た本の数と、対象の本の数（第1段階。全部の本に答えが出るまで続ける）。
        asked・total は、聞き終えた（または聞いている）まとまりの数と、まとまりの数（答えが出て聞かなかったものを除く）。"""
        cs = [c for c in self._clusters(session_id) if c.kind != "deep"]
        targets = {i for c in cs for i in c.isbns}
        answered = set(self.repo.answered_isbns(session_id)) & targets
        live = [c for c in cs if c.status != "skipped"]
        return {"asked": sum(1 for c in live if c.status != "pending"), "total": len(live),
                "answered_books": len(answered), "total_books": len(targets)}

    def _max_turns(self, cluster) -> int:
        return self.s.max_turns_per_cluster

    # ---------------------------------------------------------------- LLM
    def _turn(self, user_id: str, session_id: str, cluster, remaining: int, first: bool) -> TurnOut:
        books = self._books(user_id)
        lines = []
        for i, isbn in enumerate(cluster.isbns, start=1):
            b = books.get(isbn) or {"title": isbn}
            place = (f"{b['tier'] + 1}段目・{b['position'] + 1}番目" if b.get("tier") is not None else "")
            unread = "・未読" if b.get("read_status") == "unread" else ""
            lines.append(f"- B{i}『{_short(b.get('title'), 40)}』（{place}{unread}）")
        note = f"\n# このまとまりを選んだわけ（持ち主には言わない）\n{cluster.note}" if cluster.note else ""
        if cluster.kind == "read_completed":
            hopes = [m["text"] for m in self.repo.expectation_meanings(user_id, cluster.isbns[0]) if m.get("text")]
            note = ("\n# このまとまりについて\n持ち主はこの本を読み終えました。読み終えたことにふれ、読んでみてどうだったかを"
                    "たずねてください。" + (f"読む前は「{'」「'.join(hopes[:2])}」という期待でした。" if hopes else ""))
        history = []
        for u in self.repo.session_utterances(session_id):
            if u.get("cluster_id") == cluster.id:
                history.append(f"{'持ち主' if u['speaker'] == 'user' else '聞き手'}: {u['text']}")
        ask = ("このまとまりについての最初の問いを書いてください。並びをきっかけに問う（例「『A』と『B』を並べているのはなぜですか？」）。"
               if first else "持ち主の最後の発言に返事をしてください。")
        content = ("# 今聞くまとまり\n" + "\n".join(lines) + note
                   + f"\n\n# 残りの往復\n{remaining}"
                   + "\n\n# このまとまりでの会話\n" + ("\n".join(history) or "（まだない）")
                   + f"\n\n{ask}")
        return call_json(self.llm, [TURN_RULES], [{"role": "user", "content": content}], TurnOut,
                         json_schema=TURN_SCHEMA, max_tokens=400, retries=1)

    def _ask(self, user_id: str, session_id: str, cluster) -> dict:
        """まとまりの最初の問いを出す。"""
        out = self._turn(user_id, session_id, cluster, self._max_turns(cluster), first=True)
        self.repo.update_cluster(cluster.id, status="asked")
        self._say(session_id, "assistant", out.message.strip(), cluster.id)
        self._log("cluster_start", user_id=user_id, session_id=session_id, cluster_id=cluster.id,
                  detail=",".join(cluster.isbns), kind=cluster.kind, result=cluster.reason)
        return {"type": "question", "message": out.message.strip(), "cluster_id": cluster.id,
                "focus_isbns": list(cluster.isbns), "phase": PHASE1, "progress": self._progress(session_id)}

    # ---------------------------------------------------------------- 操作
    def start(self, user_id: str, session_id: str) -> dict:
        """まとまりを作り、最初のまとまりについて問う（Session は呼び出し側で作っておく）。"""
        clusters = find_target_clusters(self.repo, user_id, self.s)
        cue = self.repo.take_question_cue(user_id, session_id, at=self.now())
        books = self._books(user_id)
        if cue and cue["kind"] == "read_completed" and cue["isbns"] and cue["isbns"][0] in books:
            isbn = cue["isbns"][0]
            for c in clusters:   # 同じ本を2回聞かない
                c["isbns"] = [i for i in c["isbns"] if i != isbn]
            clusters = [c for c in clusters if c["isbns"]]
            clusters.insert(0, {"id": str(uuid.uuid4()), "isbns": [isbn], "explainability": 0.0, "order": -1,
                                "status": "pending", "kind": "read_completed", "reason": None, "note": None})
        self.repo.create_target_clusters(session_id, clusters)
        self.repo.set_session_phase(session_id, phase=PHASE1)
        return self.advance(session_id, user_id=user_id)

    def reply(self, session_id: str, text: str) -> dict:
        """持ち主の答え。往復の上限か move_on で、そのまとまりを閉じる（cluster_done）。"""
        sess = self._session(session_id)
        cluster = self._current(session_id)
        if cluster is None:
            raise DialogueFlowError("今は答えを受け付けていません")
        self._say(session_id, "user", text, cluster.id)
        turns = cluster.turns + 1
        remaining = max(0, self._max_turns(cluster) - turns)
        self.repo.update_cluster(cluster.id, turns=turns)
        out = self._turn(sess.user_id, session_id, cluster, remaining, first=False)
        done = out.move_on or remaining <= 0
        self._say(session_id, "assistant", out.message.strip(), cluster.id)
        if done:
            self.repo.update_cluster(cluster.id, status="closed")
        return {"type": "answer", "message": out.message.strip(), "cluster_id": cluster.id, "cluster_done": done,
                "focus_isbns": list(cluster.isbns), "phase": PHASE1, "progress": self._progress(session_id)}

    def advance(self, session_id: str, user_id: str | None = None) -> dict:
        """まとまりの確認が済んだら呼ぶ。次のまとまりの問い・第2段階の問い・終わり（done）のどれかを返す。"""
        sess = self._session(session_id)
        user_id = user_id or sess.user_id
        clusters = self._clusters(session_id)
        if any(c.status == "asked" for c in clusters):
            raise DialogueFlowError("まだ聞いているまとまりがあります")
        answered = set(self.repo.answered_isbns(session_id))
        for c in clusters:
            if c.status == "closed":
                self.repo.update_cluster(c.id, status="answered")
                self._log("cluster_end", user_id=user_id, session_id=session_id, cluster_id=c.id, kind=c.kind,
                          detail=",".join(c.isbns), turns=c.turns, answered_books=sum(1 for i in c.isbns if i in answered))
        if sess.phase == PHASE1:
            targets = {i for c in clusters if c.kind != "deep" for i in c.isbns}
            # 本がすべて答えありになったまとまりは聞かない（違和感のまとまりで、ほかの本と一緒に答えが出た本など）
            pending = []
            for c in clusters:
                if c.status == "pending" and c.kind != "deep":
                    if set(c.isbns) <= answered:
                        self.repo.update_cluster(c.id, status="skipped")
                    else:
                        pending.append(c)
            elapsed = (self.now() - sess.started_at).total_seconds() / 60
            limit = self.s.phase1_time_limit_min
            if not pending and not targets <= answered:
                pending = self._followup(user_id, session_id, clusters, targets - answered)
            reason = ("all_answered" if targets <= answered else
                      "time_limit" if limit is not None and elapsed >= limit else
                      "all_asked" if not pending else None)
            if reason is None:
                return self._ask(user_id, session_id, pending[0])
            # 問われなかった本: どのまとまりでも聞いていない本（ほかの本と一緒に答えが出た本も含む）
            asked_books = {i for c in self._clusters(session_id) if c.kind != "deep"
                           and c.status in ("asked", "closed", "answered") for i in c.isbns}
            unasked = len(targets - asked_books)
            self.repo.set_session_phase(session_id, phase=PHASE2, phase1_ended_at=self.now(),
                                        phase2_started_at=self.now(), end_reason=reason)
            self._log("phase_end", user_id=user_id, session_id=session_id, phase=1, end_reason=reason,
                      unasked_books=unasked, elapsed_min=round(elapsed, 3), turns=sum(c.turns for c in clusters))
            return self._cherish_question(user_id, session_id)
        if sess.phase == PHASE2:
            return self._finish(user_id, session_id, sess)
        return {"type": "done", "phase": DONE}

    def _followup(self, user_id: str, session_id: str, clusters, unanswered: set[str]) -> list:
        """聞き終えても答えのない本を、もう1回聞くまとまりを足す（followup_rounds 回まで）。足したまとまりを返す。"""
        done = max((c.followup_round or 0 for c in clusters), default=0)
        if done >= self.s.followup_rounds:
            return []
        new = followup_clusters(self.repo, user_id, sorted(unanswered), done + 1, self.s)
        start = max((c.order for c in clusters if c.order is not None), default=0) + 1
        for n, c in enumerate(new):
            c["order"] = start + n
        if not new:
            return []
        self.repo.create_target_clusters(session_id, new)
        ids = {c["id"] for c in new}
        return [c for c in self._clusters(session_id) if c.id in ids]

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

    def _write_meaning(self, user_id: str, isbn: str, text: str, utterance_id: str, *, session_id=None):
        from .models import MeaningIn
        label = text.strip()[:20]
        return self.repo.create_meaning(user_id, MeaningIn(
            kind="evocation", utterance_ids=[utterance_id], book_isbns=[isbn], theme_label=label, reason_text=label,
            quote_text=text.strip()[:200], confidence=1.0, status="confirmed", phase="deep"), at=self.now())

    def cherish(self, session_id: str, items: list[dict] | None) -> dict:
        """第2段階の答え。items: [{isbn, text}]（選んだ本と、本ごとに書いた思い入れ）。空か None なら「特にない」。
        本ごとに CHERISHES（chosen_from: 候補から top_candidates / ほかの本 other）と、書いた文の発話
        （Utterance。その本の kind = deep のまとまり）と、確定の意味づけを残す。"""
        sess = self._session(session_id)
        if sess.phase != PHASE2:
            raise DialogueFlowError("今は思い入れの本をたずねていません")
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
        for it in items:
            isbn, text = it["isbn"], it["text"].strip()
            chosen_from = "top_candidates" if isbn in top else "other"
            self.repo.add_cherish(sess.user_id, isbn, session_id=session_id, chosen_from=chosen_from, at=self.now())
            deep = self.repo.add_target_cluster(session_id, {"id": str(uuid.uuid4()), "isbns": [isbn],
                                                             "explainability": 0.0, "order": None,
                                                             "status": "answered", "kind": "deep"})
            uid = self._say(session_id, "user", text, deep.id)
            self.meaning_writer(sess.user_id, isbn, text, uid, session_id=session_id)
            self._log("cherish_choice", user_id=sess.user_id, session_id=session_id, isbn=isbn, choice=chosen_from,
                      detail=shown, chars=len(text))
        return self._finish(sess.user_id, session_id, sess)

    def _finish(self, user_id: str, session_id: str, sess) -> dict:
        self.repo.set_session_phase(session_id, phase=DONE)
        elapsed = ((self.now() - sess.phase2_started_at).total_seconds() / 60) if sess.phase2_started_at else 0.0
        deep = [c for c in self._clusters(session_id) if c.kind == "deep"]
        self._log("phase_end", user_id=user_id, session_id=session_id, phase=2,
                  end_reason="cherished" if deep else "none", elapsed_min=round(elapsed, 3), cherished_books=len(deep))
        return {"type": "done", "phase": DONE}
