// 本棚との対話パネル（育つ本棚の右ペイン）。
//
// 並べ替えを終えて「本棚と話す」を押すと開く。開いたら、待ち中の並べ替えを
// すぐ保存してから /dialogue/start を呼び、知識グラフを読んだLLMが
// 今回の並べ替えについて問いかけるところから会話が始まる。
//
// 会話の途中では意味づけを出さない。LLMが会話を締めくくったとき
// （または持ち主が途中で「対話を終える」を押したとき）に /meanings/extract で意味づけを取り出し、
// 持ち主に本ごとに確かめてもらう（MeaningReview.js。docs/meaning_method.md の8章）。
// 確認のカードは、会話の流れの中（締めくくりのところ）に出す。「もう少し話す」で続けた会話は、その下に続く。
// チェックを付け終えて、カードの下の「完了」を押すと、まとめて知識グラフに反映する。
// 確かめたものだけが本棚の意味づけになり、そのあと「ほかにも当てはまる本」を尋ねる（拡張の提案）。
// 「あとで答える」にした拡張の提案は、次の対話の最初に出す。
//
// 推薦: 意味づけをすべて確かめ終え、読んだ本についての意味づけを1件でも確かめていれば、自動で推薦を作って
// 起点の本の右隣に配置する（/recommendations/generate。graph/kg/recommender.py）。仮置きはしない。
// 配置した本は「未読」で入り、「新」の札が付いているあいだ選ぶと理由が出る（GridShelfView・recommend/Provisional.js）。
// 推薦を作るのは、この自動の1回だけ（本棚の上の「推薦を見る」はなくした）。
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { MyBookshelfContext } from "../../context/MyBookshelfContext";
import { useShelfWorkspace } from "../../context/ShelfWorkspaceContext";
import { runRecommendations } from "../recommend/Provisional";
import { SeekProgress } from "../recommend/RecProgress";
import { FEATURES } from "../../config/features";
import MeaningReview, { ExtensionBox } from "./MeaningReview";

const API = "http://localhost:8000";
const ACCENT = "#c9a84c";
const HIGHLIGHT_COLOR = "#e0587a";
async function postJson(path, body) {
  const res = await fetch(`${API}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `エラーが発生しました (${res.status})`);
  return data;
}

// origin: 対話がどう始まったか（評価用に記録する）。{ trigger: "button" | "book" | "prompt", selectedIsbn, prompt? }
export default function DialoguePanel({ onClose, origin }) {
  const { myBookshelf, fetchBookshelf } = useContext(MyBookshelfContext);
  const {
    flushLayoutSync, setHighlightIsbns, setConceptHighlight,
    refreshGrowth, dialogueSessionIdRef, setRecFx,
  } = useShelfWorkspace();

  const [sessionId, setSessionId] = useState(null);
  // 会話の流れ。{ role: "assistant" | "user", text } と、締めくくりの確認 { type: "review", round }
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [acceptedCount, setAcceptedCount] = useState(0);
  // LLMが会話を締めくくったら true。入力欄の代わりに終了の操作を出す
  const [done, setDone] = useState(false);
  // 直近の締めくくりで加わった件数（下の帯に出す）
  const [lastGrownCount, setLastGrownCount] = useState(0);
  // 締めくくりごとに取り出した意味づけ（持ち主が確かめる。/meanings/extract の meanings）。reviews[round]
  const [reviews, setReviews] = useState([]);
  const roundCountRef = useRef(0);
  // 締めくくりごとの、答え終えた意味づけの数
  const [settled, setSettled] = useState({});
  // 「あとで答える」にした拡張の提案（対話の最初に出す）
  const [deferredExt, setDeferredExt] = useState(null);
  // この締めくくりで確かめた意味づけの数（1件でもあれば推薦を作る）と、推薦を試したか
  const roundConfirmedRef = useRef(0);
  const autoDoneRef = useRef(false);
  const [llmMode, setLlmMode] = useState(null); // "off" | "mock" | "live"
  // 締めくくりのあとの推薦 { status: "loading" | "placed" | "error", round, recs, seek, error }
  const [auto, setAuto] = useState(null);
  const listRef = useRef(null);
  const startedRef = useRef(false);

  const titleByIsbn = useMemo(() => {
    const map = {};
    (myBookshelf?.shelves || []).forEach(s => (s.books || []).forEach(b => { map[b.isbn] = b.title; }));
    return map;
  }, [myBookshelf]);

  const hasUserMessage = messages.some(m => m.role === "user");

  const start = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      await flushLayoutSync();
      const data = await postJson("/dialogue/start", {
        trigger: origin?.trigger || "button",
        selected_isbn: origin?.selectedIsbn || null,
        prompt: origin?.prompt || null, // 本棚からの問いかけから始めたとき（その問いが最初のひと言になる）
      });
      setSessionId(data.session_id);
      // ここから先の並べ替えは「対話の中の移動」として記録される
      dialogueSessionIdRef.current = data.session_id;
      setMessages([{ role: "assistant", text: data.message }]);
      setHighlightIsbns(data.focus_isbns || []);
      setDeferredExt(data.deferred_extension || null);
      // 対話が始まると「前回の対話より後に加わった本」の印は消えるので、本棚を取り直す
      fetchBookshelf();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }, [flushLayoutSync, setHighlightIsbns, dialogueSessionIdRef, fetchBookshelf, origin]);

  // モック・停止中は本番と見分けられるよう、タイトルの横に印を出す
  useEffect(() => {
    fetch(`${API}/dialogue/mode`)
      .then(res => (res.ok ? res.json() : null))
      .then(data => setLlmMode(data?.mode || null))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (startedRef.current) return; // StrictModeの二重実行で対話が2つ始まらないようにする
    startedRef.current = true;
    start();
  }, [start]);

  // パネルを閉じたら本棚の強調を消し、以後の並べ替えは対話の外として扱う
  useEffect(() => () => {
    setHighlightIsbns([]);
    setConceptHighlight(null);
    dialogueSessionIdRef.current = null;
  }, [setHighlightIsbns, setConceptHighlight, dialogueSessionIdRef]);

  // 新しい発言や、加わった意味づけ・おすすめが出たら一番下へ
  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: "smooth" });
  }, [messages, busy, auto]);

  // 確かめた意味づけをもとに推薦を作り、本棚に配置する（理由は「新」の札の本を選ぶと出る）
  // 本棚には「本を探し中」の札と、根拠の本から伸びるツタで新しい本が育つ演出を出す（recommend/Provisional.js）
  const autoRecommend = useCallback(async (round) => {
    setAuto({ status: "loading", round });
    const onProgress = (p) => setAuto(a => (a?.status === "loading" ? { ...a, seek: p } : a));
    try {
      const placed = await runRecommendations({ flushLayoutSync, fetchBookshelf, setRecFx, setHighlightIsbns, onProgress });
      setAuto({ status: "placed", round, recs: placed });
    } catch (err) {
      setAuto({ status: "error", round, error: err.message });
    }
  }, [flushLayoutSync, fetchBookshelf, setRecFx, setHighlightIsbns]);

  // LLMの返事を画面に反映する（返事・締めくくりで共通）。
  // 締めくくりの意味づけはサーバー側ですでに本棚に加わっているので、見せるだけ
  const applyResponse = async (data) => {
    setMessages(prev => [...prev, { role: "assistant", text: data.message }]);
    setHighlightIsbns(data.focus_isbns || []);
    setDone(!!data.done);
    if (!data.done) return;
    // 意味づけを取り出し、持ち主に本ごとに確かめてもらう（確かめるまでは本棚に加えない）
    setLastGrownCount(0);
    roundConfirmedRef.current = 0;
    autoDoneRef.current = false;
    try {
      const res = await postJson("/meanings/extract", { session_id: sessionId });
      const cards = res.meanings || [];
      if (!cards.length) return;
      const round = roundCountRef.current++;
      setReviews(prev => [...prev, cards]);
      // 確認のカードを、締めくくりの発言のすぐ下（会話の流れの中）に置く
      setMessages(prev => [...prev, { type: "review", round }]);
    } catch (err) {
      setError(err.message);
    }
  };

  // 意味づけが本棚に加わった（確かめた・言い直した・拡張の提案で本が増えた）
  // 推薦の起点になるのは、読んだ本についての意味づけ（basis = experience）だけ。読んでない本についての
  // 期待（expectation）しか確かめなかった対話では、推薦を作らない（第4部 改訂版 4.7）
  const onConfirmed = useCallback((_conceptId, meaning) => {
    setAcceptedCount(n => n + 1);
    setLastGrownCount(n => n + 1);
    refreshGrowth();
    if (meaning && meaning.basis !== "expectation") roundConfirmedRef.current += 1;
  }, [refreshGrowth]);
  const onSettled = useCallback((round) => setSettled(prev => ({ ...prev, [round]: (prev[round] || 0) + 1 })), []);
  const onAddCards = useCallback((round, more) => setReviews(prev => prev.map((c, i) => (i === round ? [...c, ...more] : c))), []);

  // いちばん新しい締めくくりの意味づけをすべて確かめ終えたら、experience の意味づけを1件でも確かめていれば推薦を1回だけ作る
  const lastRound = reviews.length - 1;
  const lastCards = reviews[lastRound] || [];
  const lastSettled = settled[lastRound] || 0;
  useEffect(() => {
    if (lastCards.length === 0 || autoDoneRef.current || lastSettled < lastCards.length) return;
    autoDoneRef.current = true;
    if (roundConfirmedRef.current > 0) autoRecommend(lastRound);
  }, [lastSettled, lastCards.length, lastRound, autoRecommend]);

  const undecidedCount = Math.max(0, lastCards.length - lastSettled);

  const send = async () => {
    const text = input.trim();
    if (!text || !sessionId || busy) return;
    setInput("");
    setError(null);
    setMessages(prev => [...prev, { role: "user", text }]);
    setBusy(true);
    try {
      await flushLayoutSync();
      applyResponse(await postJson(`/dialogue/${sessionId}/message`, { text }));
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  // 途中で「対話を終える」を押したとき: すぐ閉じず、LLMに締めくくらせて確認を出す
  const wrapUp = async () => {
    if (!sessionId || busy) return;
    setError(null);
    setBusy(true);
    try {
      await flushLayoutSync();
      applyResponse(await postJson(`/dialogue/${sessionId}/wrap-up`));
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  // 締めくくりのあとも話を続けられる（取り出した意味づけは画面に残り、あとからでも確かめられる）
  const continueTalking = () => {
    setConceptHighlight(null);
    setDone(false);
  };

  const finish = async () => {
    // 対話中に動かした本がまだ保存待ちなら、対話の移動として先に保存してから終える
    try { await flushLayoutSync(); } catch (err) { console.error(err); }
    dialogueSessionIdRef.current = null;
    if (sessionId) {
      try { await postJson(`/dialogue/${sessionId}/end`); } catch (err) { console.error(err); }
    }
    onClose();
  };

  // ヘッダーの「対話を終える」: 話した内容があればまず締めくくり、なければそのまま閉じる
  const onHeaderEnd = () => {
    if (sessionId && !done && hasUserMessage) wrapUp();
    else finish();
  };

  const onKeyDown = (e) => {
    // 日本語入力の変換確定のEnterでは送らない
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    }
  };

  return (
    <aside style={s.panel}>
      <div style={s.header}>
        <div>
          <div style={s.title}>
            本棚と対話
            {llmMode === "mock" && <span style={s.modeBadge}>モック</span>}
            {llmMode === "off" && <span style={{ ...s.modeBadge, ...s.modeBadgeOff }}>停止中</span>}
          </div>
          {acceptedCount > 0 && <div style={s.sub}>意味づけ +{acceptedCount}</div>}
        </div>
        <button style={s.endBtn} onClick={onHeaderEnd} disabled={busy}>終える</button>
      </div>

      <div ref={listRef} style={s.list}>
        {messages.map((m, i) => {
          if (m.type === "review") {
            return (
              <div key={`review-${m.round}`}>
                <MeaningReview
                  cards={reviews[m.round] || []}
                  onAddCards={(more) => onAddCards(m.round, more)}
                  onHover={(isbns) => setConceptHighlight(isbns?.length ? { color: HIGHLIGHT_COLOR, isbns } : null)}
                  onConfirmed={onConfirmed}
                  onSettled={() => onSettled(m.round)}
                />
                {auto?.round === m.round && <AutoRecommendBlock auto={auto} titleByIsbn={titleByIsbn} />}
              </div>
            );
          }
          return (
            <div key={i}>
              <div style={m.role === "user" ? s.rowUser : s.rowAssistant}>
                <div style={m.role === "user" ? s.bubbleUser : s.bubbleAssistant}>{m.text}</div>
              </div>
              {/* 「あとで答える」にした拡張の提案は、最初の問いのすぐ下に出す */}
              {i === 0 && deferredExt && (
                <div style={s.review}>
                  <div style={s.reviewTitle}>前回の続き</div>
                  <ExtensionBox
                    meaningId={deferredExt.meaning_id}
                    initial={deferredExt}
                    onHover={(isbns) => setConceptHighlight(isbns?.length ? { color: HIGHLIGHT_COLOR, isbns } : null)}
                    onConfirmed={onConfirmed}
                  />
                </div>
              )}
            </div>
          );
        })}

        {busy && <div style={s.thinking}>考え中…</div>}
        {error && (
          <div style={s.error}>
            {error}
            {!sessionId && <button style={s.retryBtn} onClick={start}>もう一度</button>}
          </div>
        )}
      </div>

      {done ? (
        <div style={s.bottomBar}>
          <div style={s.bottomText}>
            {undecidedCount > 0
              ? `確かめていない意味づけが${undecidedCount}件あります`
              : lastGrownCount > 0
                ? `✓ 意味づけが${lastGrownCount}件、本棚に加わりました`
                : "おつかれさまでした"}
          </div>
          <div style={s.bottomActions}>
            <button style={s.secondaryBtn} onClick={continueTalking}>もう少し話す</button>
            <button style={s.primaryBtn} onClick={finish}>終える</button>
          </div>
        </div>
      ) : (
        <div style={s.inputRow}>
          <textarea
            style={s.input}
            rows={2}
            value={input}
            placeholder={sessionId ? "メッセージを入力" : ""}
            onChange={e => setInput(e.target.value)}
            onKeyDown={onKeyDown}
            disabled={!sessionId}
          />
          <button
            style={{ ...s.primaryBtn, ...((!input.trim() || busy || !sessionId) ? s.disabled : {}) }}
            onClick={send}
            disabled={!input.trim() || busy || !sessionId}
          >
            送信
          </button>
        </div>
      )}
    </aside>
  );
}

// 締めくくりのあとの推薦。配置した本の一覧（理由は本棚で「新」の札の本を選ぶと出る）。
// 研究者用に、その回のロジック（/research/recommendations）を新しいタブで開くリンクを付ける
function AutoRecommendBlock({ auto, titleByIsbn }) {
  if (auto.status === "loading") {
    return (
      <div style={s.review}>
        <div style={s.reviewTitle}>確かめた意味づけをもとに、本を探しています</div>
        <div style={s.item}><SeekProgress {...(auto.seek || { pct: 1, next: 8, label: "準備しています" })} /></div>
      </div>
    );
  }
  // 推薦があればその回、なければいちばん新しい回（失敗した回も記録されている）を開く
  const logic = FEATURES.researchLinks && (
    <a style={s.logicLink} href={`/research/recommendations${auto.recs?.length ? `?rec=${auto.recs[0].id}` : ""}`}
       target="_blank" rel="noopener noreferrer">この推薦のロジックを見る（研究者用）↗</a>
  );
  if (auto.status === "error") return <div style={s.autoNote}>推薦を作れませんでした（{auto.error}）{logic}</div>;
  if (!auto.recs?.length) {
    return <div style={s.autoNote}>今回は、理由をはっきり示せる本が見つからなかったので、推薦はありません{logic}</div>;
  }
  return (
    <div style={s.review}>
      <div style={s.reviewTitle}>本棚に{auto.recs.length}冊が育ちました</div>
      {auto.recs.map(r => (
        <div key={r.id} style={s.item}>
          <div style={s.recTitle}>『{r.title}』</div>
          <div style={s.recMeta}>『{titleByIsbn[r.anchor_isbn] || "起点の本"}』の右隣</div>
        </div>
      ))}
      <div style={s.recMeta}>「未読」の本として入りました。「新」の札の本を選ぶと、理由が出ます。読み終えたら、本のメニューで「読んだ」にしてください。</div>
      {logic}
    </div>
  );
}

const s = {
  logicLink: { display: "block", marginTop: 6, fontSize: 11, color: "#8a7a5a" },
  extendTag: {
    marginLeft: 6, padding: "1px 8px", borderRadius: 999, background: "#eef4e8", color: "#4f7a3a",
    fontSize: 10.5, fontWeight: 700, whiteSpace: "nowrap",
  },
  autoNote: {
    margin: "6px 4px 2px", padding: "8px 12px", borderRadius: 10,
    background: "#f7f3e8", color: "#8a7a5a", fontSize: 12, lineHeight: 1.6,
  },
  panel: {
    display: "flex", flexDirection: "column", width: "100%", height: "100%",
    background: "#fff", boxSizing: "border-box",
  },
  header: {
    flexShrink: 0, display: "flex", alignItems: "flex-start", justifyContent: "space-between",
    gap: 12, padding: "18px 20px 14px", borderBottom: "1px solid #ede8da",
  },
  title: {
    fontFamily: "serif", fontSize: 16, fontWeight: 700, color: "#2a1f0e",
    display: "flex", alignItems: "center", gap: 8,
  },
  modeBadge: {
    fontFamily: "inherit", fontSize: 11.5, fontWeight: 700, padding: "2px 8px",
    borderRadius: 999, background: "#e8f0fb", color: "#3b6fb6",
  },
  modeBadgeOff: { background: "#f2eee6", color: "#9a8b76" },
  sub: { fontSize: 12, color: "#9a8b76", marginTop: 4 },
  endBtn: {
    flexShrink: 0, padding: "5px 12px", borderRadius: 999, border: "1px solid #e0d8c0",
    background: "#fff", color: "#6b5a3e", fontSize: 12, fontWeight: 600, cursor: "pointer",
  },
  list: { flex: 1, minHeight: 0, overflowY: "auto", padding: "14px 14px 8px" },
  rowAssistant: { display: "flex", justifyContent: "flex-start", marginBottom: 8 },
  rowUser: { display: "flex", justifyContent: "flex-end", marginBottom: 8 },
  bubbleAssistant: {
    maxWidth: "88%", padding: "12px 15px", borderRadius: "4px 16px 16px 16px",
    background: "#fff", border: "1px solid #ede8da", color: "#2a1f0e",
    fontSize: 13.5, lineHeight: 1.65, whiteSpace: "pre-wrap",
  },
  bubbleUser: {
    maxWidth: "88%", padding: "12px 15px", borderRadius: "16px 4px 16px 16px",
    background: ACCENT, color: "#fff", fontSize: 13.5, lineHeight: 1.65, whiteSpace: "pre-wrap",
  },
  thinking: { fontSize: 12.5, color: "#9a8b76", padding: "4px 2px 10px" },
  error: {
    fontSize: 12, color: "#b3261e", background: "#fdecea", borderRadius: 8,
    padding: "8px 10px", margin: "4px 0 10px", lineHeight: 1.6,
  },
  retryBtn: {
    marginLeft: 8, padding: "2px 10px", borderRadius: 999, border: "1px solid #e8c4c0",
    background: "#fff", color: "#b3261e", fontSize: 11, cursor: "pointer",
  },

  // 本棚に加わった意味づけ
  review: {
    margin: "4px 0 14px", padding: "16px 16px 6px", borderRadius: 14,
    background: "#fdf8ea", border: `1.5px solid ${ACCENT}`,
  },
  reviewTitle: { fontFamily: "serif", fontSize: 14, fontWeight: 700, color: "#2a1f0e", marginBottom: 8 },
  item: {
    padding: "10px 12px", borderRadius: 10, marginBottom: 10,
    background: "#fff", border: "1px solid #ede3c6", transition: "opacity 0.15s",
  },
  itemOff: { opacity: 0.5 },
  itemHead: { display: "flex", alignItems: "center", gap: 8 },
  itemMark: { width: 18, flexShrink: 0, textAlign: "center", color: "#2e7d32", fontWeight: 700 },
  itemNameText: { flex: 1, minWidth: 0, fontSize: 13.5, fontWeight: 700, color: "#2a1f0e" },
  chips: { display: "flex", flexWrap: "wrap", gap: 5, marginTop: 8, paddingLeft: 26 },
  chip: {
    maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap",
    padding: "3px 10px", borderRadius: 999, border: "1px solid #e0d2a8",
    background: "#fffdf6", color: "#5a4a2e", fontSize: 11.5,
  },

  // 下部
  inputRow: {
    flexShrink: 0, display: "flex", gap: 8, alignItems: "flex-end",
    padding: "10px 14px 14px", borderTop: "1px solid #ede8da",
  },
  input: {
    flex: 1, resize: "none", padding: "8px 10px", borderRadius: 10,
    border: "1px solid #e0d8c0", fontSize: 13.5, lineHeight: 1.6, fontFamily: "inherit",
    background: "#fff", color: "#2a1f0e",
  },
  bottomBar: {
    flexShrink: 0, padding: "14px 18px 16px", borderTop: "1px solid #ede8da",
    background: "#fdfaf1",
  },
  bottomText: { fontSize: 13, color: "#6b5a3e", marginBottom: 10, lineHeight: 1.6 },
  bottomActions: { display: "flex", justifyContent: "flex-end", gap: 8, flexWrap: "wrap" },
  primaryBtn: {
    padding: "9px 18px", borderRadius: 999, border: "none",
    background: ACCENT, color: "#fff", fontSize: 13, fontWeight: 700, cursor: "pointer",
  },
  secondaryBtn: {
    padding: "9px 16px", borderRadius: 999, border: "1px solid #e0d8c0",
    background: "#fff", color: "#6b5a3e", fontSize: 13, fontWeight: 600, cursor: "pointer",
  },
  disabled: { opacity: 0.5, cursor: "not-allowed" },
  // おすすめ
  rec: { marginTop: 10, paddingLeft: 26 },
  recBtn: {
    padding: "5px 12px", borderRadius: 999, border: `1px dashed ${ACCENT}`,
    background: "#fffdf6", color: "#8a7030", fontSize: 11.5, fontWeight: 600, cursor: "pointer",
  },
  recWait: { fontSize: 12, color: "#9a8b76" },
  recCard: {
    marginLeft: 26, paddingLeft: 12, paddingTop: 8, paddingBottom: 8, paddingRight: 10,
    borderLeft: `3px solid ${ACCENT}`, background: "#fffdf6", borderRadius: 6,
  },
  recLabel: { fontSize: 11.5, fontWeight: 700, color: "#8a7030", marginBottom: 2 },
  recTitle: { fontSize: 13, fontWeight: 700, color: "#2a1f0e", lineHeight: 1.5 },
  recReason: { fontSize: 12, color: "#3d3020", lineHeight: 1.7, marginTop: 4 },
  recMeta: { fontSize: 12, color: "#9a8b76", lineHeight: 1.6, marginTop: 2 },
  recRemove: {
    marginTop: 6, padding: "3px 10px", borderRadius: 999, border: "1px solid #e0d8c0",
    background: "#fff", color: "#6b5a3e", fontSize: 12, cursor: "pointer",
  },
  reqBasis: { fontSize: 12.5, fontWeight: 700, color: "#2a1f0e" },
  reqCount: { marginLeft: 8, fontSize: 12, fontWeight: 600, color: "#2e7d32", fontFamily: "inherit" },
  recError: { fontSize: 12, color: "#b3261e", marginTop: 4, lineHeight: 1.6 },
  linkBtn: {
    padding: "9px 4px", border: "none", background: "none",
    color: "#8a7030", fontSize: 13, fontWeight: 600, cursor: "pointer", textDecoration: "underline",
  },
};
