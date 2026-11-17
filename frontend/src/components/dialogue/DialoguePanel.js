// 本棚との対話パネル（育つ本棚の右ペイン）。2段階の対話（docs/育つ本棚_実装定義_改訂.md 第5部）。
//
// どのまとまりを聞くか・いつ次へ移るか・いつ段階を変えるかはサーバー（graph/kg/dialogue_flow.py）が決める。
//   第1段階: 本棚のまとまり（隣り合う3〜5冊）について順に問う。1つのまとまりで2往復まで。
//            まとまりを聞き終えると（cluster_done）、そのまとまりの意味づけを取り出して本ごとに確かめてもらい
//            （/meanings/extract の cluster_id。MeaningReview.js）、すべて答えたら /dialogue/{id}/next で次へ進む
//   第2段階: 決まった文で、特に思い入れのある本をたずねる（候補のボタン・ほかの読んだ本・「特にない」）。
//            選んだ本を3往復まで深掘りし、同じように確かめる
//   推薦:    2段階が終わったら推薦を作り（/recommendations/generate）、得点の順に1冊ずつ配置して理由を見せる
//            （/recommendations/{id}/present）。「次の推薦へ」で次の1冊。見せ終えたら（0冊でも）アンケートの案内を出す
// 「あとで答える」にした拡張の提案は、対話の最初に出す。
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { MyBookshelfContext } from "../../context/MyBookshelfContext";
import { useShelfWorkspace } from "../../context/ShelfWorkspaceContext";
import { createRecommendations, showRecommendation } from "../recommend/Provisional";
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

export default function DialoguePanel({ onClose }) {
  const { myBookshelf, fetchBookshelf } = useContext(MyBookshelfContext);
  const {
    flushLayoutSync, setHighlightIsbns, setConceptHighlight,
    refreshGrowth, dialogueSessionIdRef, setRecFx,
  } = useShelfWorkspace();

  const [sessionId, setSessionId] = useState(null);
  // 会話の流れ。{ role: "assistant" | "user", text }・確認 { type: "review", round }・
  // 第2段階の選択 { type: "cherish", candidates, others }
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [acceptedCount, setAcceptedCount] = useState(0);
  // stage: talk（答えを入力）/ review（まとまりの意味づけを確かめている）/ cherish（思い入れの本を選ぶ）/
  //        recommend（推薦を見せている）/ end（アンケートの案内）
  const [stage, setStage] = useState("talk");
  const [phase, setPhase] = useState(1);
  // まとまりごとに取り出した意味づけ（reviews[round]）と、答え終えた数
  const [reviews, setReviews] = useState([]);
  const [settled, setSettled] = useState({});
  const advancedRef = useRef({});   // round → /next を呼んだか
  const roundCountRef = useRef(0);
  const [deferredExt, setDeferredExt] = useState(null);
  const [llmMode, setLlmMode] = useState(null); // "off" | "mock" | "live"
  // 推薦 { status: "loading" | "showing" | "error", recs, index, seek, error }
  const [rec, setRec] = useState(null);
  const listRef = useRef(null);
  const startedRef = useRef(false);

  const titleByIsbn = useMemo(() => {
    const map = {};
    (myBookshelf?.shelves || []).forEach(s => (s.books || []).forEach(b => { map[b.isbn] = b.title; }));
    return map;
  }, [myBookshelf]);

  const hover = (isbns) => setConceptHighlight(isbns?.length ? { color: HIGHLIGHT_COLOR, isbns } : null);

  // ── 推薦: 作って、1冊ずつ見せる ──
  const presentAt = useCallback(async (recs, index) => {
    if (index >= recs.length) { setStage("end"); return; }
    setRec(r => ({ ...(r || {}), status: "showing", recs, index, placing: true }));
    try {
      await showRecommendation(recs[index], { fetchBookshelf, setRecFx, setHighlightIsbns });
      setRec(r => ({ ...r, placing: false }));
    } catch (err) {
      setRec(r => ({ ...r, status: "error", error: err.message }));
    }
  }, [fetchBookshelf, setRecFx, setHighlightIsbns]);

  const startRecommendations = useCallback(async (sid) => {
    setStage("recommend");
    setRec({ status: "loading" });
    const onProgress = (p) => setRec(r => (r?.status === "loading" ? { ...r, seek: p } : r));
    try {
      const recs = await createRecommendations({ sessionId: sid, flushLayoutSync, setRecFx, onProgress });
      if (!recs.length) { setRec({ status: "showing", recs: [], index: 0 }); setStage("end"); return; }
      await presentAt(recs, 0);
    } catch (err) {
      setRec({ status: "error", error: err.message });
      setStage("end");
    }
  }, [flushLayoutSync, setRecFx, presentAt]);

  // ── サーバーが返した次の一歩を画面に反映する（question / answer / cherish / done） ──
  const applyStep = useCallback(async (data, sid) => {
    if (data.phase) setPhase(data.phase);
    if (data.type === "done") { await startRecommendations(sid); return; }
    if (data.type === "cherish") {
      setMessages(prev => [...prev, { role: "assistant", text: data.message },
        { type: "cherish", candidates: data.candidates || [], others: data.others || [] }]);
      setHighlightIsbns((data.candidates || []).map(c => c.isbn));
      setStage("cherish");
      return;
    }
    setMessages(prev => [...prev, { role: "assistant", text: data.message }]);
    setHighlightIsbns(data.focus_isbns || []);
    if (!data.cluster_done) { setStage("talk"); return; }
    // まとまりを聞き終えた: そのまとまりの意味づけを取り出し、確かめてもらう（なければすぐ次へ）
    setStage("review");
    const res = await postJson("/meanings/extract", { session_id: sid, cluster_id: data.cluster_id });
    const cards = res.meanings || [];
    if (!cards.length) {
      await applyStep(await postJson(`/dialogue/${sid}/next`), sid);
      return;
    }
    const round = roundCountRef.current++;
    setReviews(prev => [...prev, cards]);
    setMessages(prev => [...prev, { type: "review", round }]);
  }, [setHighlightIsbns, startRecommendations]);

  const run = useCallback(async (fn) => {
    setBusy(true);
    setError(null);
    try { await fn(); } catch (err) { setError(err.message); } finally { setBusy(false); }
  }, []);

  const start = useCallback(() => run(async () => {
    await flushLayoutSync();
    const data = await postJson("/dialogue/start");
    setSessionId(data.session_id);
    // ここから先の並べ替えは「対話の中の移動」として記録される
    dialogueSessionIdRef.current = data.session_id;
    setDeferredExt(data.deferred_extension || null);
    fetchBookshelf();
    await applyStep(data, data.session_id);
  }), [run, flushLayoutSync, dialogueSessionIdRef, fetchBookshelf, applyStep]);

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

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: "smooth" });
  }, [messages, busy, rec, stage]);

  const onConfirmed = useCallback(() => {
    setAcceptedCount(n => n + 1);
    refreshGrowth();
  }, [refreshGrowth]);
  const onSettled = useCallback((round) => setSettled(prev => ({ ...prev, [round]: (prev[round] || 0) + 1 })), []);
  const onAddCards = useCallback((round, more) => setReviews(prev => prev.map((c, i) => (i === round ? [...c, ...more] : c))), []);

  // いちばん新しいまとまりの意味づけをすべて確かめ終えたら、次へ進む（1回だけ）
  const lastRound = reviews.length - 1;
  const lastCards = reviews[lastRound] || [];
  const lastSettled = settled[lastRound] || 0;
  useEffect(() => {
    if (stage !== "review" || lastCards.length === 0 || lastSettled < lastCards.length) return;
    if (advancedRef.current[lastRound]) return;
    advancedRef.current[lastRound] = true;
    run(async () => applyStep(await postJson(`/dialogue/${sessionId}/next`), sessionId));
  }, [stage, lastSettled, lastCards.length, lastRound, run, applyStep, sessionId]);

  const send = () => {
    const text = input.trim();
    if (!text || !sessionId || busy || stage !== "talk") return;
    setInput("");
    setMessages(prev => [...prev, { role: "user", text }]);
    run(async () => {
      await flushLayoutSync();
      await applyStep(await postJson(`/dialogue/${sessionId}/message`, { text }), sessionId);
    });
  };

  const chooseCherish = (isbn, label) => {
    if (busy) return;
    setMessages(prev => [...prev.filter(m => m.type !== "cherish"), { role: "user", text: label }]);
    run(async () => applyStep(await postJson(`/dialogue/${sessionId}/cherish`, { isbn }), sessionId));
  };

  const nextRecommendation = () => {
    if (!rec?.recs || rec.placing) return;
    presentAt(rec.recs, rec.index + 1);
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

  const onKeyDown = (e) => {
    // 日本語入力の変換確定のEnterでは送らない
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    }
  };

  const undecided = Math.max(0, lastCards.length - lastSettled);
  const current = rec?.recs?.[rec.index];

  return (
    <aside style={s.panel}>
      <div style={s.header}>
        <div>
          <div style={s.title}>
            本棚と対話
            {llmMode === "mock" && <span style={s.modeBadge}>モック</span>}
            {llmMode === "off" && <span style={{ ...s.modeBadge, ...s.modeBadgeOff }}>停止中</span>}
          </div>
          <div style={s.sub}>
            {stage === "recommend" || stage === "end" ? "おすすめ" : phase === 2 ? "思い入れのある本" : "本棚の並びについて"}
            {acceptedCount > 0 && `　意味づけ +${acceptedCount}`}
          </div>
        </div>
        <button style={s.endBtn} onClick={finish} disabled={busy}>終える</button>
      </div>

      <div ref={listRef} style={s.list}>
        {messages.map((m, i) => {
          if (m.type === "review") {
            return (
              <MeaningReview
                key={`review-${m.round}`}
                cards={reviews[m.round] || []}
                onAddCards={(more) => onAddCards(m.round, more)}
                onHover={hover}
                onConfirmed={onConfirmed}
                onSettled={() => onSettled(m.round)}
              />
            );
          }
          if (m.type === "cherish") {
            return <CherishChoice key={`cherish-${i}`} candidates={m.candidates} others={m.others}
                                  disabled={busy} onChoose={chooseCherish} />;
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
                  <ExtensionBox meaningId={deferredExt.meaning_id} initial={deferredExt} onHover={hover}
                                onConfirmed={onConfirmed} />
                </div>
              )}
            </div>
          );
        })}

        {rec && <RecommendBlock rec={rec} current={current} titleByIsbn={titleByIsbn} />}
        {stage === "end" && (
          <div style={s.review}>
            <div style={s.reviewTitle}>おすすめは以上です</div>
            <div style={s.recMeta}>アンケートに進んでください。「終える」で対話を閉じます。</div>
          </div>
        )}
        {busy && <div style={s.thinking}>考え中…</div>}
        {error && (
          <div style={s.error}>
            {error}
            {!sessionId && <button style={s.retryBtn} onClick={start}>もう一度</button>}
          </div>
        )}
      </div>

      {stage === "talk" && (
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
      {stage === "review" && (
        <div style={s.bottomBar}>
          <div style={s.bottomText}>
            {undecided > 0 ? `上の意味づけを確かめてください（あと${undecided}件）` : "次へ進んでいます…"}
          </div>
        </div>
      )}
      {stage === "recommend" && rec?.status === "showing" && current && (
        <div style={s.bottomBar}>
          <div style={s.bottomActions}>
            <button style={{ ...s.primaryBtn, ...(rec.placing ? s.disabled : {}) }} onClick={nextRecommendation}
                    disabled={rec.placing}>
              {rec.index + 1 < rec.recs.length ? "次の推薦へ" : "おすすめを終える"}
            </button>
          </div>
        </div>
      )}
      {stage === "end" && (
        <div style={s.bottomBar}>
          <div style={s.bottomActions}>
            <button style={s.primaryBtn} onClick={finish}>終える</button>
          </div>
        </div>
      )}
    </aside>
  );
}

// 第2段階: 思い入れのある本を選ぶ（候補のボタン・ほかの読んだ本・「特にない」）
function CherishChoice({ candidates, others, disabled, onChoose }) {
  const [other, setOther] = useState("");
  return (
    <div style={s.review}>
      <div style={s.chips}>
        {candidates.map(c => (
          <button key={c.isbn} style={s.choiceBtn} disabled={disabled} onClick={() => onChoose(c.isbn, `『${c.title}』`)}>
            『{c.title}』
          </button>
        ))}
      </div>
      {others.length > 0 && (
        <div style={s.otherRow}>
          <select style={s.select} value={other} onChange={e => setOther(e.target.value)} disabled={disabled}>
            <option value="">ほかの本から選ぶ</option>
            {others.map(o => <option key={o.isbn} value={o.isbn}>{o.title}</option>)}
          </select>
          <button style={{ ...s.secondaryBtn, ...(!other ? s.disabled : {}) }} disabled={disabled || !other}
                  onClick={() => onChoose(other, `『${others.find(o => o.isbn === other)?.title}』`)}>
            この本
          </button>
        </div>
      )}
      <button style={s.linkBtn} disabled={disabled} onClick={() => onChoose(null, "特にない")}>特にない</button>
    </div>
  );
}

// 推薦を1冊ずつ見せる（理由・起点の本・内容紹介の該当部分）
function RecommendBlock({ rec, current, titleByIsbn }) {
  if (rec.status === "loading") {
    return (
      <div style={s.review}>
        <div style={s.reviewTitle}>確かめた意味づけをもとに、本を探しています</div>
        <div style={s.item}><SeekProgress {...(rec.seek || { pct: 1, next: 8, label: "準備しています" })} /></div>
      </div>
    );
  }
  const logic = FEATURES.researchLinks && (
    <a style={s.logicLink} href={`/research/recommendations${current ? `?rec=${current.id}` : ""}`}
       target="_blank" rel="noopener noreferrer">この推薦のロジックを見る（研究者用）↗</a>
  );
  if (rec.status === "error") return <div style={s.autoNote}>推薦を作れませんでした（{rec.error}）{logic}</div>;
  if (!rec.recs?.length) {
    return <div style={s.autoNote}>今回は、理由をはっきり示せる本が見つからなかったので、おすすめはありません{logic}</div>;
  }
  if (!current) return null;
  return (
    <div style={s.review}>
      <div style={s.reviewTitle}>おすすめ {rec.index + 1} / {rec.recs.length}</div>
      <div style={s.item}>
        <div style={s.recTitle}>『{current.title}』</div>
        <div style={s.recReason}>{current.reason_text}</div>
        {current.link_type === "content" && current.evidence_text && (
          <div style={s.recMeta}>内容紹介より: …{current.evidence_text}…</div>
        )}
        <div style={s.recMeta}>『{titleByIsbn[current.anchor_isbn] || "起点の本"}』の右隣に置きました（未読）</div>
      </div>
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
  choiceBtn: {
    padding: "7px 12px", borderRadius: 999, border: `1px solid ${ACCENT}`,
    background: "#fff", color: "#6b5a3e", fontSize: 12.5, fontWeight: 600, cursor: "pointer",
  },
  otherRow: { display: "flex", gap: 8, alignItems: "center", marginTop: 10, flexWrap: "wrap" },
  select: {
    flex: 1, minWidth: 0, padding: "7px 8px", borderRadius: 8, border: "1px solid #e0d8c0",
    fontSize: 12.5, background: "#fff", color: "#2a1f0e",
  },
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
