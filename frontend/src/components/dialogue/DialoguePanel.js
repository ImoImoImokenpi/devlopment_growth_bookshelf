// 本棚との対話パネル（育つ本棚の右ペイン）。2段階の対話（docs/育つ本棚_実装定義_2026-11-19.md 第5部）。
//
//   1. 対話する: サーバーが選んだ問いのきっかけ（本の並び）について問い、持ち主が答える（1つのきっかけで2往復まで）
//   2. 意味づけの確認: きっかけを聞き終えると、意味づけのカードが出る（当てはまる本を選ぶ）。カードの「完了」を押すと
//   3. 次の問い: 次のきっかけについて問う。1〜3 をくり返す（どこを聞くかはサーバーが決める）
//   4. 思い入れ: 決まった文で、特に思い入れのある本をたずねる。本棚の読んだ本から何冊でも選び、本ごとに思い入れを書く
//   5. 「終わる」: 書いた思い入れのラベルを1回だけ確かめる（「合っている」か「直す」）
//   6. 確かめ終えると、パネルが閉じ、本棚の上で推薦を見せる（recommend/RecommendationShow.js。種が飛び、100% になると
//      1冊ずつ育てて、本 → 理由の順にモーダルで見せる）
// ヘッダーの「中断する」は、推薦に進まずに対話をやめる。「あとで答える」にした拡張の提案は、対話の最初に出す。
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { MyBookshelfContext } from "../../context/MyBookshelfContext";
import { useShelfWorkspace } from "../../context/ShelfWorkspaceContext";
import MeaningReview, { ExtensionBox } from "./MeaningReview";
import BookCover from "../BookCover";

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

// onClose({ recommendSession }): 対話を終えたとき。recommendSession があれば、本棚の上で推薦を見せる（Home）
export default function DialoguePanel({ onClose }) {
  const { myBookshelf, fetchBookshelf } = useContext(MyBookshelfContext);
  const {
    flushLayoutSync, setHighlightIsbns, setConceptHighlight,
    refreshGrowth, dialogueSessionIdRef,
  } = useShelfWorkspace();

  const [sessionId, setSessionId] = useState(null);
  // 会話の流れ。{ role: "assistant" | "user", text }・確認 { type: "review", round }
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [acceptedCount, setAcceptedCount] = useState(0);
  // stage: talk（答えを入力）/ review（意味づけを確かめている）/ cherish（思い入れの本を選んで書く）/ label（思い入れのラベルを確かめる）
  const [stage, setStage] = useState("talk");
  const [progress, setProgress] = useState(null);     // { asked, total（まとまり）, answered_books, total_books（本） }
  const [reviews, setReviews] = useState([]);
  const [settled, setSettled] = useState({});
  const advancedRef = useRef({});   // round → 次へ進んだか
  const roundCountRef = useRef(0);
  const [deferredExt, setDeferredExt] = useState(null);
  const [llmMode, setLlmMode] = useState(null); // "off" | "mock" | "live"
  // 思い入れ: 候補（上の段）とほかの読んだ本、選んだ本ごとの文 { isbn: text }
  const [cherish, setCherish] = useState(null);
  const [picked, setPicked] = useState({});
  // 思い入れのラベルの確認: カード（サーバーの確認の形）と、確かめ終えたカード { meaning_id: true }
  const [labelCards, setLabelCards] = useState([]);
  const [labelDone, setLabelDone] = useState({});
  const listRef = useRef(null);
  const startedRef = useRef(false);

  const hover = (isbns) => setConceptHighlight(isbns?.length ? { color: HIGHLIGHT_COLOR, isbns } : null);
  const coverOf = useMemo(() => {
    const map = {};
    (myBookshelf?.shelves || []).forEach(s => (s.books || []).forEach(b => { map[b.isbn] = b.cover; }));
    return map;
  }, [myBookshelf]);

  const endSession = useCallback(async (sid) => {
    // 対話中に動かした本がまだ保存待ちなら、対話の移動として先に保存してから終える
    try { await flushLayoutSync(); } catch (err) { console.error(err); }
    dialogueSessionIdRef.current = null;
    if (sid) {
      try { await postJson(`/dialogue/${sid}/end`); } catch (err) { console.error(err); }
    }
  }, [flushLayoutSync, dialogueSessionIdRef]);

  // ── サーバーが返した次の一歩を画面に反映する（question / answer / cherish / done） ──
  const applyStep = useCallback(async (data, sid) => {
    if (data.progress) setProgress(data.progress);
    if (data.type === "done") {
      await endSession(sid);
      onClose({ recommendSession: sid });   // パネルを閉じ、本棚の上で推薦を見せる
      return;
    }
    if (data.type === "cherish_review") {
      setLabelCards(data.meanings || []);
      setLabelDone({});
      setStage("label");
      return;
    }
    if (data.type === "cherish") {
      setMessages(prev => [...prev, { role: "assistant", text: data.message }]);
      setCherish({ candidates: data.candidates || [], others: data.others || [] });
      setHighlightIsbns((data.candidates || []).map(c => c.isbn));
      setStage("cherish");
      return;
    }
    setMessages(prev => [...prev, { role: "assistant", text: data.message }]);
    setHighlightIsbns(data.focus_isbns || []);
    if (!data.cluster_done) { setStage("talk"); return; }
    // まとまりを聞き終えた: そのまとまりの意味づけを取り出し、確かめてもらう（なければすぐ次の問いへ）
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
  }, [setHighlightIsbns, endSession, onClose]);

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
  }, [messages, busy, stage]);

  const onConfirmed = useCallback(() => {
    setAcceptedCount(n => n + 1);
    refreshGrowth();
  }, [refreshGrowth]);
  const onSettled = useCallback((round) => setSettled(prev => ({ ...prev, [round]: (prev[round] || 0) + 1 })), []);
  const onAddCards = useCallback((round, more) => setReviews(prev => prev.map((c, i) => (i === round ? [...c, ...more] : c))), []);

  // カードの「完了」で、いちばん新しいまとまりの意味づけをすべて確かめ終えたら、次の問いへ（1回だけ）
  const lastRound = reviews.length - 1;
  const lastCards = reviews[lastRound] || [];
  const lastSettled = settled[lastRound] || 0;
  useEffect(() => {
    if (stage !== "review" || lastCards.length === 0 || lastSettled < lastCards.length) return;
    if (advancedRef.current[lastRound]) return;
    advancedRef.current[lastRound] = true;
    run(async () => applyStep(await postJson(`/dialogue/${sessionId}/next`), sessionId));
  }, [stage, lastSettled, lastCards.length, lastRound, run, applyStep, sessionId]);

  // 思い入れのラベルをすべて確かめたら、終わりへ（1回だけ）
  const labelAdvancedRef = useRef(false);
  useEffect(() => {
    if (stage !== "label" || !labelCards.length || labelCards.some(c => !labelDone[c.meaning_id])) return;
    if (labelAdvancedRef.current) return;
    labelAdvancedRef.current = true;
    run(async () => applyStep(await postJson(`/dialogue/${sessionId}/next`), sessionId));
  }, [stage, labelCards, labelDone, run, applyStep, sessionId]);
  const onLabelDone = (id) => { setLabelDone(d => ({ ...d, [id]: true })); onConfirmed(); };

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

  // 思い入れ: 本を選ぶ／外す、本ごとに書く
  const togglePick = (isbn) => setPicked(p => {
    const next = { ...p };
    if (isbn in next) delete next[isbn]; else next[isbn] = "";
    setHighlightIsbns(Object.keys(next));
    return next;
  });
  const pickedIsbns = Object.keys(picked);
  const canFinish = pickedIsbns.length > 0 && pickedIsbns.every(i => picked[i].trim());
  const submitCherish = (none) => {
    if (busy) return;
    const items = none ? [] : pickedIsbns.map(isbn => ({ isbn, text: picked[isbn].trim() }));
    run(async () => applyStep(await postJson(`/dialogue/${sessionId}/cherish`, { items }), sessionId));
  };

  // 推薦に進まずにやめる
  const abort = async () => {
    await endSession(sessionId);
    onClose({});
  };

  const onKeyDown = (e) => {
    // 日本語入力の変換確定のEnterでは送らない
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    }
  };

  const books = cherish ? [...cherish.candidates.map(b => ({ ...b, top: true })), ...cherish.others] : [];
  const titleOf = Object.fromEntries(books.map(b => [b.isbn, b.title]));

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
            {stage === "cherish" || stage === "label" ? "思い入れのある本"
              : progress?.total ? `本棚の並びについて（きっかけ ${Math.min(progress.asked, progress.total)} / ${progress.total}）`
                : "本棚の並びについて"}
            {acceptedCount > 0 && `　・意味づけ +${acceptedCount}`}
          </div>
        </div>
        <button style={s.abortBtn} onClick={abort} disabled={busy}>中断する</button>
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

        {stage === "cherish" && cherish && (
          <div style={s.review}>
            <div style={s.reviewTitle}>思い入れのある本を選んでください（何冊でも）</div>
            <div style={s.pickGrid}>
              {books.map(b => {
                const on = b.isbn in picked;
                return (
                  <button key={b.isbn} style={{ ...s.pick, ...(on ? s.pickOn : {}) }} onClick={() => togglePick(b.isbn)}
                          disabled={busy} title={b.title}>
                    {/* 表紙は本棚と同じ取り方（BookCover） */}
                    <BookCover isbn={b.isbn} cover={coverOf[b.isbn]} title={b.title} style={s.pickCover}
                               emptyStyle={s.pickCoverNone} chars={8} />
                    <div style={s.pickTitle}>{on ? "✓ " : ""}{b.title}</div>
                    {b.top && <div style={s.pickTag}>上の段</div>}
                  </button>
                );
              })}
            </div>
            {pickedIsbns.map(isbn => (
              <div key={isbn} style={s.writeRow}>
                <div style={s.writeLabel}>『{titleOf[isbn]}』への思い入れ</div>
                <textarea
                  style={s.input}
                  rows={3}
                  value={picked[isbn]}
                  placeholder="どんな思い入れがありますか？"
                  onChange={e => setPicked(p => ({ ...p, [isbn]: e.target.value }))}
                  disabled={busy}
                />
              </div>
            ))}
          </div>
        )}

        {stage === "label" && labelCards.length > 0 && (
          <div style={s.review}>
            <div style={s.reviewTitle}>書いてくださった思い入れの、短い名前を確かめてください</div>
            {labelCards.map(card => (
              <LabelCard key={card.meaning_id} card={card} done={!!labelDone[card.meaning_id]}
                         onDone={() => onLabelDone(card.meaning_id)} onHover={hover} />
            ))}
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
      {stage === "label" && (
        <div style={s.bottomBar}>
          <div style={s.bottomText}>すべて確かめると、おすすめに進みます</div>
        </div>
      )}
      {stage === "cherish" && (
        <div style={s.bottomBar}>
          <div style={s.bottomText}>
            {pickedIsbns.length === 0 ? "本を選ぶと、思い入れを書く欄が出ます"
              : canFinish ? "書き終えたら「終わる」を押してください。おすすめに進みます"
                : "選んだ本それぞれに、思い入れを書いてください"}
          </div>
          <div style={s.bottomActions}>
            <button style={s.secondaryBtn} onClick={() => submitCherish(true)} disabled={busy}>特にない</button>
            <button style={{ ...s.primaryBtn, ...((!canFinish || busy) ? s.disabled : {}) }}
                    onClick={() => submitCherish(false)} disabled={!canFinish || busy}>
              終わる
            </button>
          </div>
        </div>
      )}
    </aside>
  );
}

// 思い入れのラベルの確認（第5部 5.4）: 「この本は『〜』の本、で合っていますか？」を1回だけ。
// 「合っている」で確かめる（/meanings/{id}/confirm）。「直す」で自分の言葉に書き換えて確かめる（/meanings/{id}/relabel）。
// 理由と引用は書いた文のまま変わらない
function LabelCard({ card, done, onDone, onHover }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(card.label || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [label, setLabel] = useState(card.label);
  const isbns = (card.books || []).map(b => b.isbn);
  const act = async (fn) => {
    setBusy(true);
    setError(null);
    try { await fn(); onDone(); } catch (err) { setError(err.message); } finally { setBusy(false); }
  };
  const confirm = () => act(() => postJson(`/meanings/${card.meaning_id}/confirm`,
    { checks: Object.fromEntries(isbns.map(i => [i, true])) }));
  const relabel = () => act(async () => {
    const res = await postJson(`/meanings/${card.meaning_id}/relabel`, { label: text.trim() });
    setLabel(res.meaning?.label || text.trim());
  });
  return (
    <div style={s.labelCard} onMouseEnter={() => onHover(isbns)} onMouseLeave={() => onHover(null)}>
      <div style={s.labelBook}>『{(card.books || [])[0]?.title}』</div>
      <div style={s.labelWritten}>「{card.reason}」</div>
      <div style={s.labelQuestion}>この本は『{label}』の本、で合っていますか？</div>
      {done ? <div style={s.labelOk}>✓ 確かめました</div> : editing ? (
        <div style={s.labelEdit}>
          <input style={s.labelInput} value={text} maxLength={20} onChange={e => setText(e.target.value)} disabled={busy} />
          <button style={{ ...s.primaryBtn, ...((!text.trim() || busy) ? s.disabled : {}) }} onClick={relabel}
                  disabled={!text.trim() || busy}>これで確かめる</button>
        </div>
      ) : (
        <div style={s.labelEdit}>
          <button style={s.primaryBtn} onClick={confirm} disabled={busy}>合っている</button>
          <button style={s.secondaryBtn} onClick={() => setEditing(true)} disabled={busy}>直す</button>
        </div>
      )}
      {error && <div style={s.error}>{error}</div>}
    </div>
  );
}

const s = {
  labelCard: { border: "1px solid #e6dcc4", borderRadius: 10, padding: "10px 12px", marginTop: 8, background: "#fffdf7" },
  labelBook: { fontSize: 13, fontWeight: 700, color: "#4a3f2a" },
  labelWritten: { fontSize: 12, color: "#6b5a3e", margin: "4px 0", lineHeight: 1.6 },
  labelQuestion: { fontSize: 13, margin: "6px 0" },
  labelOk: { fontSize: 12, color: "#3d7a2a" },
  labelEdit: { display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" },
  labelInput: { flex: 1, minWidth: 120, padding: "6px 8px", border: "1px solid #d8ccb0", borderRadius: 6, fontSize: 13 },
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
  abortBtn: {
    flexShrink: 0, padding: "4px 10px", border: "none", background: "none",
    color: "#9a8b76", fontSize: 12, textDecoration: "underline", cursor: "pointer",
  },
  pickGrid: { display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(84px, 1fr))", gap: 8, marginBottom: 10 },
  pick: {
    position: "relative", display: "flex", flexDirection: "column", alignItems: "center", gap: 4, padding: 6,
    borderRadius: 10, border: "1px solid #e0d8c0", background: "#fff", cursor: "pointer", textAlign: "center",
  },
  pickOn: { border: `2px solid ${ACCENT}`, background: "#fffaf0" },
  pickCover: { width: 48, height: 68, objectFit: "cover", borderRadius: 3 },
  pickCoverNone: {
    width: 48, height: 68, borderRadius: 3, background: "#efe6cf", color: "#6b5a3e", fontSize: 10,
    display: "flex", alignItems: "center", justifyContent: "center", padding: 2, boxSizing: "border-box",
  },
  pickTitle: {
    fontSize: 11, color: "#2a1f0e", lineHeight: 1.35, width: "100%", overflow: "hidden",
    display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical",
  },
  pickTag: {
    position: "absolute", top: 3, left: 3, padding: "0 5px", borderRadius: 6, background: "#eef4e8",
    color: "#4f7a3a", fontSize: 9.5, fontWeight: 700,
  },
  writeRow: { marginTop: 10 },
  writeLabel: { fontSize: 12, fontWeight: 700, color: "#6b5a3e", marginBottom: 4 },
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
