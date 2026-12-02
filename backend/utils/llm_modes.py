# llm_modes.py
"""LLM_MODE=off / mock 用のクライアント（APIを呼ばないのでクレジットを使わない）。

本物のクライアント（ClaudeClient など）と同じ呼び出し口
（chat / generate_text / generate_json / generate_from_image）を持たせ、
呼び出し側のコードを変えずに差し替えられるようにする。
"""
import json
import re
import time


class LLMDisabledError(RuntimeError):
    """LLM_MODE=off のときに LLM を呼ぼうとした。"""


class DisabledClient:
    """停止モード。呼ばれたら必ず LLMDisabledError にする。"""

    MESSAGE = "LLMは停止中です（LLM_MODE=off）。"

    def chat(self, *args, **kwargs) -> str:
        raise LLMDisabledError(self.MESSAGE)

    def generate_text(self, *args, **kwargs) -> str:
        raise LLMDisabledError(self.MESSAGE)

    def generate_json(self, *args, **kwargs) -> str:
        raise LLMDisabledError(self.MESSAGE)

    def generate_from_image(self, *args, **kwargs) -> str:
        raise LLMDisabledError(self.MESSAGE)


class MockClient:
    """モックモード。決まった形の返事を返す（画面・知識グラフの開発用）。

    本棚対話（chat）は、システムプロンプトの本の一覧（B1「書名」…）と会話の進み具合を読み、
    問いかけ → 返事 → 締めくくり＋意味づけの候補、を本物と同じJSONの形で返す。
    返事の頭には（モック）を付け、本番の発言と見分けられるようにする。
    """

    DELAY_SECONDS = 0.5  # 「考え中…」の表示などを確認できるよう、少しだけ待つ

    def __init__(self):
        self._book_cursor = 0

    # ---- 本棚対話 ----
    supports_temperature = True   # 決まった返事なので、温度 0 を指定したものとして記録する

    def chat(self, system_blocks: list[str], messages: list[dict], max_tokens: int = 1024,
             json_schema: dict | None = None, temperature: float | None = None) -> str:
        time.sleep(self.DELAY_SECONDS)
        props = (json_schema or {}).get("properties", {})
        if "pick" in props:
            return self._recommend(messages)
        if "plans" in props:
            return self._plan(messages)
        if "keywords" in props:
            return json.dumps({"keywords": []}, ensure_ascii=False)
        if "recommendations" in props:
            return self._rerank(messages)
        if "terms" in props and "subjects" in props:
            return self._terms(messages)
        if "meanings" in props:
            return self._extract_meanings(messages)
        if "options" in props:
            return self._rephrase(messages)
        if list(props) == ["label"]:
            text = messages[-1]["content"] if messages else ""
            return json.dumps({"label": text.strip()[:20] or "思い入れ"}, ensure_ascii=False)
        if "bridge" in props:
            return json.dumps({"bridge": "お話ありがとうございます。"}, ensure_ascii=False)
        if "move_on" in props:
            return self._cluster_turn(messages)
        if "facets" in props:
            return self._facets(messages)
        if "relation" in props and "evidence_id" in props:
            return self._fit(messages)
        if "quote_id" in props:
            return self._reason(messages)
        books = re.findall(r"- (B\d+)「(.+?)」", "\n".join(system_blocks))
        note = messages[-1]["content"] if messages and messages[-1]["role"] == "system" else ""
        user_texts = [
            m["content"] for m in messages
            if m["role"] == "user" and not m["content"].startswith("（")
        ]

        def short(title: str) -> str:
            return title.split(" : ")[0].split(" = ")[0][:20]

        def next_books(n: int) -> list[tuple[str, str]]:
            if not books:
                return []
            picked = [books[(self._book_cursor + i) % len(books)] for i in range(n)]
            self._book_cursor = (self._book_cursor + n) % len(books)
            return picked

        if "最初のひと言" in note:
            # 本物のきまりに合わせて、これまでの対話で話題にした本を避け、意味づけのない本を優先する
            context = "\n".join(system_blocks)
            history = context.split("# これまでの対話", 1)[1].split("# 対話のきっかけ", 1)[0] if "# これまでの対話" in context else ""
            asked = set(re.findall(r"『(.+?)』", history))
            lines = re.findall(r"^- (B\d+)「(.+?)」(.*)$", context, flags=re.M)
            fresh = [i for i, (bid, title, rest) in enumerate(lines)
                     if title not in asked and "持ち主の意味づけ" not in rest]
            start = fresh[0] if fresh else 0
            self._book_cursor = start
            pair = next_books(2)
            names = "』と『".join(short(t) for _, t in pair) or "この本棚"
            return self._json(
                f"（モック）『{names}』をこう並べたのは、何か考えがありますか？",
                focus=[i for i, _ in pair],
            )

        wrap_up = "必ず締めくくる" in note or "締めくくってよい" in note
        if wrap_up:
            return self._json("（モック）お話ありがとうございました。", done=True)

        last = user_texts[-1] if user_texts else ""
        nxt = next_books(1)
        target = f"隣の『{short(nxt[0][1])}』" if nxt else "隣の本"
        return self._json(
            f"（モック）「{last[:20]}」なんですね。{target}とは、何か関係がありますか？",
            focus=[i for i, _ in nxt],
        )

    @staticmethod
    def _recommend(messages: list[dict]) -> str:
        """おすすめ（routers/recommend.py）。最初の候補を、根拠につながる本の最初の1冊の右に置く。"""
        text = messages[-1]["content"] if messages else ""
        basis = re.search(r"# 根拠（知識グラフ）\n(.+)", text)
        anchor = re.search(r"# 根拠につながる本\n- (B\d+)", text)
        title = re.search(r"- C1「(.+?)」", text)
        has_candidate = title is not None
        return json.dumps({
            "pick": "C1" if has_candidate else "",
            "reason": f"（モック）『{title.group(1)[:20] if title else ''}』は{basis.group(1) if basis else ''}とつながりそうです。",
            "anchor": anchor.group(1) if anchor else "",
            "side": "right",
            "placement_reason": "（モック）根拠の本の隣に置きました。",
        }, ensure_ascii=False)

    @staticmethod
    def _plan(messages: list[dict]) -> str:
        """頼まれた冊数の計画（routers/recommend.py）。意味づけ → テーマ → 本の順に根拠を1つずつ使う。"""
        text = messages[-1]["content"] if messages else ""
        m = re.search(r"# 加える冊数\n(\d+)冊", text)
        count = int(m.group(1)) if m else 3
        ids = re.findall(r"^- ([KTB]\d+)[「]", text, flags=re.M)
        plans = [{"basis": i, "keywords": [], "aim": f"（モック）{i}を根拠に1冊"} for i in ids[:count]]
        return json.dumps({"plans": plans}, ensure_ascii=False)

    @staticmethod
    def _json(message: str, focus=None, done: bool = False) -> str:
        return json.dumps({"message": message, "focus": focus or [], "done": done}, ensure_ascii=False)

    # ---- 意味づけの反映（graph/kg/meaning_service.py） ----
    @staticmethod
    def _extract_meanings(messages: list[dict]) -> str:
        """意味づけの取り出しのモック: 持ち主の発言を順に group（先頭の3冊）・evocation（4冊目）・value にする。"""
        content = messages[0]["content"] if messages else ""
        books = re.findall(r"^- (B\d+)『", content, flags=re.M)
        utts = re.findall(r"^\[(U\d+)\] 持ち主: (.+)$", content, flags=re.M)
        target = re.search(r"（(B\d+)）についての答えです", content)
        out = []
        for k, (uid, text) in enumerate(utts[-3:]):
            label = re.sub(r"[。、！？!?\s]+$", "", text)[:20] or "モックの意味づけ"
            way = ("author" if re.search(r"作家|著者|作者", text) else "design" if re.search(r"色|表紙|大きさ", text)
                   else "genre" if re.search(r"ジャンル|分野", text) else None)
            if way and not target and len(books) >= 2:   # 並べ方そのものを答えた → arrangement（本人の言葉のまま）
                out.append({"kind": "arrangement", "books": books, "polarity": 1, "theme": None, "reason": label,
                            "utterances": [uid], "quote": text[:40], "confidence": 0.9, "reason_type": way})
                continue
            if target:
                out.append({"kind": "evocation", "books": [target.group(1)]})
            elif k == 0 and len(books) >= 3:
                out.append({"kind": "group", "books": books[:3]})
            elif k == 1 and len(books) >= 4:
                out.append({"kind": "evocation", "books": [books[3]]})
            else:
                out.append({"kind": "value", "books": []})
            out[-1].update({"polarity": 1, "theme": {"label": label, "kind": "period"}, "reason": label,
                            "utterances": [uid], "quote": text[:40], "confidence": round(0.9 - k * 0.1, 2),
                            "reason_type": None})
            if target:
                break
        return json.dumps({"meanings": out}, ensure_ascii=False)

    @staticmethod
    def _terms(messages: list[dict]) -> str:
        """意味づけの件名・検索語のモック（graph/kg/meaning_terms.py）。理由の文とテーマのラベルの漢字・カタカナの語。"""
        text = messages[0]["content"] if messages else ""
        part = text.split("# 根拠になった")[0]
        words = []
        for w in re.findall(r"[\u4e00-\u9fff々]{2,}|[\u30a0-\u30ffー]{2,}", part):
            if w not in words and w not in ("理由", "文", "テーマ", "ラベル"):
                words.append(w)
        return json.dumps({"subjects": words[:3], "terms": words[:5]}, ensure_ascii=False)

    @staticmethod
    def _facets(messages: list[dict]) -> str:
        """観点のモック（graph/kg/facets.py）。発話ごとに1つ、発話の漢字・カタカナの語から観点を作る。"""
        text = messages[0]["content"] if messages else ""
        utts = re.findall(r"^\[(U\d+)\] (.+)$", text, flags=re.M)
        out = []
        for uid, said in utts[:3]:
            words = [w for w in re.findall(r"[一-鿿々]{2,}|[゠-ヿー]{2,}", said)][:3]
            if not words:
                continue
            out.append({"label": "".join(words[:2])[:12], "utterance_ids": [uid], "subjects": words[:1],
                        "terms": words[:3]})
        return json.dumps({"facets": out}, ensure_ascii=False)

    @staticmethod
    def _fit(messages: list[dict]) -> str:
        """照合の第2段のモック（graph/kg/recommender.py）。本人の言葉と内容紹介に同じ語（漢字・カタカナ2字以上）が
        あれば「あり」。"""
        text = messages[0]["content"] if messages else ""
        words = re.findall(r"^\[(W\d+)\] (.+)$", text, flags=re.M)
        evid = re.findall(r"^\[(E\d+)\] (.+)$", text, flags=re.M)
        pat = r"[一-鿿々]{2,}|[゠-ヿー]{2,}"
        for wid, w in words:
            ws = set(re.findall(pat, w))
            for eid, e in evid:
                if ws & set(re.findall(pat, e)):
                    return json.dumps({"relation": "あり", "utterance_id": wid, "evidence_id": eid,
                                       "why": "同じ言葉が出てくる（モック）"}, ensure_ascii=False)
        return json.dumps({"relation": "なし", "utterance_id": "", "evidence_id": "", "why": "（モック）"},
                          ensure_ascii=False)

    @staticmethod
    def _reason(messages: list[dict]) -> str:
        """理由のモック（graph/kg/recommender.py の 4.4.3）。最初の引用の候補と、書誌の関係か内容紹介の文で書く。"""
        data = json.loads(messages[0]["content"]) if messages else {}
        anchor = re.split(r"\s[:：]\s|[:：]", data.get("anchor", {}).get("title", ""))[0][:14]
        rels = data.get("relations", [])
        meaning = next((r["relation_id"] for r in rels if r.get("confirmed") is True), None)
        bib = next((r["relation_id"] for r in rels
                    if r.get("type") in ("WRITTEN_BY", "HAS_SUBJECT", "CLASSIFIED_AS", "PART_OF_SERIES")), None)
        quotes = data.get("quotes") or []
        evidence = data.get("evidence")
        content = bool(evidence)
        grounding = [x for x in (meaning, bib) if x]
        if quotes:
            reason = f"『{anchor}』について{{quote}}と話していました。" + \
                ("この本には{evidence}とあります。" if content else "（モック）この本も近い流れです。")
        else:
            reason = f"『{anchor}』と書誌でつながる本です。（モック）"
        return json.dumps({"link_type": "content" if content else "bibliographic", "grounding_relation_ids": grounding,
                           "quote_id": quotes[0]["id"] if quotes else "", "reason": reason}, ensure_ascii=False)

    @staticmethod
    def _cluster_turn(messages: list[dict]) -> str:
        """2段階の対話の1往復（graph/kg/dialogue_flow.py）。最初はまとまりの本の並びをたずね、
        持ち主が「特に」「ない」と答えたか、残りの往復が 0 ならお礼を言って次へ移る。"""
        content = messages[-1]["content"] if messages else ""
        titles = re.findall(r"- B\d+『(.+?)』", content)
        remaining = re.search(r"# 残りの往復\n(\d+)", content)
        remaining = int(remaining.group(1)) if remaining else 0
        said = re.findall(r"持ち主: (.+)", content)
        if "最初の問いを書いてください" in content:   # 「選んだわけ」の「最初の問いの例」と取り違えない
            if "読み終えました" in content and titles:
                msg = f"『{titles[0]}』を読み終えたんですね。読んでみてどうでしたか？（モック）"
            elif "思い入れ" in content and titles:
                msg = f"『{titles[0]}』には、どんな思い入れがありますか？（モック）"
            else:
                names = "』と『".join(titles[:3]) or "この本"
                msg = f"『{names}』を並べているのはなぜですか？（モック）"
            return json.dumps({"message": msg, "move_on": False}, ensure_ascii=False)
        last = said[-1] if said else ""
        if remaining <= 0 or ("特に" in last and "ない" in last):
            return json.dumps({"message": "教えてくださって、ありがとうございます。（モック）", "move_on": True},
                              ensure_ascii=False)
        return json.dumps({"message": "なるほど。そう感じたのは、どんなときでしたか？（モック）", "move_on": False},
                          ensure_ascii=False)

    @staticmethod
    def _rerank(messages: list[dict]) -> str:
        """推薦の再ランキングのモック（graph/kg/recommender.py の段階C）。上の候補から順に、最初の経路の
        起点の本と、確認済みの意味づけの関係の最初の発話（先頭12文字）を使って理由を書く。
        経路に書誌の関係があれば bibliographic、なければ内容紹介の先頭を evidence_text にして content にする。
        著者が重なる候補・同じ起点の3冊目は選ばない。"""
        data = json.loads(messages[0]["content"]) if messages else {}
        out, authors, anchors = [], set(), []
        bib_types = ("WRITTEN_BY", "HAS_SUBJECT", "CLASSIFIED_AS")
        for c in data.get("candidates", []):
            if len(out) >= int(data.get("pick", 3)):
                break
            if authors & set(c.get("authors") or []):
                continue
            g = data["subgraphs"].get(c["book_id"], {})
            path = next((p for p in g.get("paths") or [] if anchors.count(p["anchor_book_id"]) < 2), None)
            if not path:
                continue
            rels = {r["relation_id"]: r for r in g.get("relations", [])}
            title = re.split(r"\s[:：]\s|[:：]", path["anchor_title"])[0][:14]
            meaning = next((rels[i] for i in path["relation_ids"]
                            if i in rels and rels[i].get("confirmed") and rels[i].get("utterances")), None)
            bib = next((i for i in path["relation_ids"] if i in rels and rels[i]["type"] in bib_types), None)
            desc = c.get("description")
            if not bib and not desc:
                continue
            link = {"link_type": "bibliographic", "evidence_text": ""} if bib else \
                {"link_type": "content", "evidence_text": desc[:30]}
            grounding = [x for x in (meaning["relation_id"] if meaning else None, bib) if x]
            if meaning:
                quote = re.sub(r"[。、！？!?\s]+$", "", meaning["utterances"][0]["text"])[:12]
                reason = f"『{title}』を「{quote}」と話していました。（モック）この本も同じ流れです。"
            else:
                quote = ""
                reason = f"『{title}』と書誌でつながる本です。（モック）"
            out.append({"book_id": c["book_id"], "anchor_book_id": path["anchor_book_id"], "reason": reason,
                        "grounding_relation_ids": grounding, "quoted_text": quote, **link})
            authors |= set(c.get("authors") or [])
            anchors.append(path["anchor_book_id"])
        return json.dumps({"recommendations": out}, ensure_ascii=False)

    @staticmethod
    def _rephrase(messages: list[dict]) -> str:
        """言い直しの候補のモック。"""
        content = messages[0]["content"] if messages else ""
        m = re.search(r"# 元の意味づけ\n(.+)", content)
        label = (m.group(1).strip() if m else "この本")[:12]
        return json.dumps({"options": [f"{label}の本", f"{label}ときに読んだ本", f"（モック）{label}"]},
                          ensure_ascii=False)

    # ---- そのほかの機能（テーマ生成・比較カードなど） ----
    def generate_text(self, prompt: str, max_tokens: int = 1024) -> str:
        time.sleep(self.DELAY_SECONDS)
        return "（モック）LLMの応答の代わりの文章です。"

    def generate_json(self, prompt: str, max_tokens: int = 2048) -> str:
        time.sleep(self.DELAY_SECONDS)
        return "{}"

    def generate_from_image(self, image_data: bytes, media_type: str, prompt: str, max_tokens: int = 256) -> str:
        # 背表紙写真からのISBN読み取り。モックでは読み取れなかった扱いにする
        time.sleep(self.DELAY_SECONDS)
        return ""
