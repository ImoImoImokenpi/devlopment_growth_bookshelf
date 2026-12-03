// 本棚との対話パネル（育つ本棚の右ペイン）。2段階の対話（docs/育つ本棚_実装定義.md 第5部）。
//
//   標準（system_cues = false）では、「対話する」を押すと 3' から始まる（持ち主が本棚で意味づけしたい本を選ぶ）
//   1. 対話する: サーバーが選んだ問いのきっかけ（本の並び）について問い、持ち主が答える（1つのきっかけで2往復まで）
//   2. 意味づけの確認: きっかけを聞き終えると、意味づけのカードが出る（当てはまる本を選ぶ）。カードの「完了」を押すと
//   3. 次の問い: 次のきっかけについて問う。1〜3 をくり返す（どこを聞くかはサーバーが決める）
//   3'. 本棚で選んで話す: 1〜3 を終えたら、持ち主が本棚で本を押して選び、「この本について話す」で同じように話す
//      （大きいまとまり・その一部・段をまたぐまとまり。何度でも）。「次へ」で 4 に進む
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
const ACCENT = "#d97757";   // 選んだ本の印（ボタンと同じ粘土色）
// 対話の画面は Claude のチャットに寄せる: 温かい白の地、システムの文は吹き出しなしの本文、持ち主の文は淡い吹き出し、
// 入力は下の角丸の箱（送信ボタンは箱の中）
const INK = "#1f1e1d";
const MUTED = "#73726c";
const LINE = "#e6e3da";
const BG = "#faf9f5";
const CLAY = "#d97757";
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
    talkPick, setTalkPickActive, toggleTalkPick, clearTalkPick,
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
  const [progress, setProgress] = useState(null);
  const [highlightNow, setHighlightNow] = useState([]);   // いま話している本（選び直すときに選び直しの初めの状態にする）
  const [freePhase, setFreePhase] = useState(false);   // 本棚で選んで話す段階（選んだ本の問い・確認の途中も含む）     // { asked, total（まとまり）, answered_books, total_books（本） }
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
  const inputRef = useRef(null);
  const startedRef = useRef(false);
  const abortedRef = useRef(false);   // 「中断する」を押した後は、遅れて届いた返事を画面に反映しない
  const sessionIdRef = useRef(null);

  const hover = (isbns) => setConceptHighlight(isbns?.length ? { color: HIGHLIGHT_COLOR, isbns } : null);
  const shelfTitle = useMemo(() => {
    const map = {};
    (myBookshelf?.shelves || []).forEach(s => (s.books || []).forEach(b => { map[b.isbn] = b.title; }));
    return map;
  }, [myBookshelf]);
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
    if (abortedRef.current) return;
    if (data.progress) setProgress(data.progress);
    if (data.phase != null) setFreePhase(data.phase === 3);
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
    if (data.type === "free") {   // 本棚で選んで話す（2回目からは文を出さず、選べる状態に戻るだけ）
      if (data.message) setMessages(prev => [...prev, { role: "assistant", text: data.message }]);
      setHighlightIsbns([]);
      setStage("free");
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
    setHighlightNow(data.focus_isbns || []);
    if (!data.cluster_done) { setStage("talk"); return; }
    // まとまりを聞き終えた: そのまとまりの意味づけを取り出し、確かめてもらう（なければすぐ次の問いへ）
    setStage("review");
    const res = await postJson("/meanings/extract", { session_id: sid, cluster_id: data.cluster_id });
    const cards = res.meanings || [];
    if (abortedRef.current) return;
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
    try { await fn(); } catch (err) { if (!abortedRef.current) setError(err.message); } finally { setBusy(false); }
  }, []);

  const start = useCallback(() => run(async () => {
    await flushLayoutSync();
    const data = await postJson("/dialogue/start");
    sessionIdRef.current = data.session_id;
    if (abortedRef.current) {   // 始まるのを待つあいだに中断された: できた対話はすぐ終える
      try { await postJson(`/dialogue/${data.session_id}/end`); } catch (err) { console.error(err); }
      return;
    }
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

  // 入力欄は書いた文に合わせて伸ばす（8行ほどまで。それより長いと中でスクロール）
  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  }, [input, stage]);
  // 問いが出たら、すぐ書けるように入力欄に移る
  useEffect(() => {
    if (stage === "talk" && !busy && sessionId) inputRef.current?.focus();
  }, [stage, busy, sessionId, messages.length]);

  // 「本棚で選んで話す」のあいだだけ、本棚の本を押すと選べるようにする
  useEffect(() => { setTalkPickActive(stage === "free"); }, [stage, setTalkPickActive]);
  useEffect(() => () => setTalkPickActive(false), [setTalkPickActive]);
  const talkAbout = () => {
    const isbns = talkPick.isbns;
    if (!isbns.length || busy) return;
    setMessages(prev => [...prev, { role: "user", text: `${isbns.map(i => `『${(shelfTitle[i] || i).slice(0, 24)}』`).join("")}について話す` }]);
    run(async () => {
      await flushLayoutSync();
      const data = await postJson(`/dialogue/${sessionId}/select`, { isbns });
      clearTalkPick();
      await applyStep(data, sessionId);
    });
  };
  // 選んだ本について話している途中で「選び直す」: その話をやめて、同じ本を選んだ状態で選べる画面に戻る
  const reselect = () => {
    if (busy) return;
    const prev = talkingIsbns;
    run(async () => {
      const data = await postJson(`/dialogue/${sessionId}/reselect`);
      clearTalkPick();
      prev.forEach(i => toggleTalkPick(i));
      setMessages(m => [...m, { role: "note", text: "選び直します" }]);
      await applyStep(data, sessionId);
    });
  };
  const talkingIsbns = freePhase && stage === "talk" ? highlightNow : [];

  const endFree = () => {
    if (busy) return;
    run(async () => { clearTalkPick(); await applyStep(await postJson(`/dialogue/${sessionId}/free-end`), sessionId); });
  };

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
  // 本棚の強調（ShelfWorkspace の state）は、setPicked の更新関数の中では変えない（描画中に別の部品を更新する警告になる）
  const togglePick = (isbn) => {
    const next = { ...picked };
    if (isbn in next) delete next[isbn]; else next[isbn] = "";
    setPicked(next);
    setHighlightIsbns(Object.keys(next));
  };
  const pickedIsbns = Object.keys(picked);
  const canFinish = pickedIsbns.length > 0 && pickedIsbns.every(i => picked[i].trim());
  const submitCherish = (none) => {
    if (busy) return;
    const items = none ? [] : pickedIsbns.map(isbn => ({ isbn, text: picked[isbn].trim() }));
    run(async () => applyStep(await postJson(`/dialogue/${sessionId}/cherish`, { items }), sessionId));
  };

  // 推薦に進まずにやめる（どの段階でも、考え中でも押せる）。確かめ終えた意味づけは残る
  const abort = async () => {
    if (abortedRef.current) return;
    if (sessionIdRef.current && !window.confirm("対話を中断しますか？\nここまでに確かめた意味づけは残ります。おすすめには進みません。")) return;
    abortedRef.current = true;
    clearTalkPick();
    const ending = endSession(sessionIdRef.current);   // 保存待ちの並べ替えを先に送り出してから閉じる
    onClose({});
    await ending;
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
              : stage === "free" || freePhase ? "本棚で選んで話す"
              : progress?.total ? `本棚の並びについて（きっかけ ${Math.min(progress.asked, progress.total)} / ${progress.total}）`
                : "本棚の並びについて"}
            {acceptedCount > 0 && `　・意味づけ +${acceptedCount}`}
          </div>
        </div>
        <button style={s.abortBtn} onClick={abort} title="おすすめに進まずに対話をやめる">中断する</button>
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
              {m.role === "user" ? (
                <div style={s.rowUser}><div style={s.bubbleUser}>{m.text}</div></div>
              ) : m.role === "note" ? (
                <div style={s.note}>{m.text}</div>
              ) : (
                <div style={s.assistantText}>{m.text}</div>
              )}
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

        {busy && (
          <div style={s.thinking} aria-label="考え中">
            <style>{"@keyframes dlgPulse{0%,100%{opacity:.25;transform:scale(.8)}50%{opacity:1;transform:scale(1)}}"}</style>
            <span style={{ ...s.dot, animationDelay: "0s" }} /><span style={{ ...s.dot, animationDelay: "0.2s" }} />
            <span style={{ ...s.dot, animationDelay: "0.4s" }} />
          </div>
        )}
        {error && (
          <div style={s.error}>
            {error}
            {!sessionId && <button style={s.retryBtn} onClick={start}>もう一度</button>}
          </div>
        )}
      </div>

      {stage === "talk" && (
        <div style={s.composerWrap}>
          {talkingIsbns.length > 0 && (
            <div style={s.talkingBar}>
              <span style={s.talkingText}>
                {talkingIsbns.map(i => `『${(shelfTitle[i] || i).split(/\s*[:：]\s*/)[0].slice(0, 14)}』`).slice(0, 3).join("")}
                {talkingIsbns.length > 3 ? ` など${talkingIsbns.length}冊` : ""}について
              </span>
              <button style={s.reselectBtn} onClick={reselect} disabled={busy} title="この本の話をやめて、本を選び直す">
                選び直す
              </button>
            </div>
          )}
          <div style={s.composer} className="dlg-composer">
            <textarea
              ref={inputRef}
              data-bare
              style={s.composerInput}
              rows={1}
              value={input}
              placeholder={sessionId ? "返信を入力…" : ""}
              onChange={e => setInput(e.target.value)}
              onKeyDown={onKeyDown}
              disabled={!sessionId}
            />
            <div style={s.composerFoot}>
              <span style={s.composerHint}><kbd>Enter</kbd> で送信・<kbd>Shift</kbd>+<kbd>Enter</kbd> で改行</span>
              <button
                style={{ ...s.sendBtn, ...((!input.trim() || busy || !sessionId) ? s.sendOff : {}) }}
                onClick={send}
                disabled={!input.trim() || busy || !sessionId}
                aria-label="送信" title="送信"
              >
                ↑
              </button>
            </div>
          </div>
        </div>
      )}
      {stage === "free" && (
        <div style={s.composerWrap}><div style={s.freeBar}>
          {talkPick.isbns.length === 0 ? (
            <div style={s.freeHint}>
              本棚の本を押して選んでください。何冊でも、段をまたいでも選べます
            </div>
          ) : (
            <>
              <div style={s.freeHead}>選んだ本 <span style={s.freeCount}>{talkPick.isbns.length}冊</span>
              </div>
              <div style={s.freeChips}>
                {talkPick.isbns.map(i => (
                  <button key={i} style={s.freeChip} onClick={() => toggleTalkPick(i)} disabled={busy} title="押すと外します">
                    {(shelfTitle[i] || i).split(/\s*[:：]\s*/)[0].slice(0, 18)}<span style={s.freeChipX}>×</span>
                  </button>
                ))}
              </div>
            </>
          )}
          <div style={s.bottomActions}>
            <button style={s.secondaryBtn} onClick={endFree} disabled={busy}>対話を終える</button>
            <button style={{ ...s.primaryBtn, ...((!talkPick.isbns.length || busy) ? s.disabled : {}) }}
                    onClick={talkAbout} disabled={!talkPick.isbns.length || busy}>
              この本について話す
            </button>
          </div>
        </div></div>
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
  freeBar: { background: "#fff", border: `1px solid ${LINE}`, borderRadius: 18, padding: "12px 14px 10px",
             boxShadow: "0 1px 2px rgba(0,0,0,0.03), 0 4px 16px rgba(0,0,0,0.04)", display: "flex", flexDirection: "column", gap: 10 },
  freeHint: { fontSize: 13.5, color: "#a3a199", lineHeight: 1.7, padding: "2px 0" },
  freeHead: { display: "flex", alignItems: "center", gap: 6, fontSize: 12.5, fontWeight: 600, color: INK },
  freeCount: { fontSize: 11, fontWeight: 600, color: "#73726c", background: "#fff", border: "1px solid #eadfbf", borderRadius: 999, padding: "0 7px" },
  freeChips: { display: "flex", flexWrap: "wrap", gap: 5, maxHeight: 92, overflowY: "auto" },
  freeChip: { display: "inline-flex", alignItems: "center", gap: 5, fontSize: 12, color: "#1f1e1d", background: "#fbeee8",
              border: `1.5px solid ${ACCENT}`, borderRadius: 8, padding: "3px 8px", cursor: "pointer", fontFamily: "inherit" },
  freeChipX: { fontSize: 11, color: "#b5583a" },
  labelCard: { borderTop: `1px solid ${LINE}`, padding: "12px 2px 10px", marginTop: 4 },
  labelBook: { fontSize: 13.5, fontWeight: 600, color: INK },
  labelWritten: { fontSize: 12.5, color: MUTED, margin: "4px 0", lineHeight: 1.7 },
  labelQuestion: { fontSize: 13.5, color: INK, margin: "6px 0 10px", lineHeight: 1.7 },
  labelOk: { fontSize: 12.5, color: "#3d7a2a" },
  labelEdit: { display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" },
  labelInput: { flex: 1, minWidth: 120, padding: "7px 10px", border: `1px solid ${LINE}`, borderRadius: 10, fontSize: 13.5,
                fontFamily: "inherit", color: INK, outline: "none" },
  logicLink: { display: "block", marginTop: 6, fontSize: 11, color: "#73726c" },
  extendTag: {
    marginLeft: 6, padding: "1px 8px", borderRadius: 999, background: "#eef4e8", color: "#4f7a3a",
    fontSize: 10.5, fontWeight: 700, whiteSpace: "nowrap",
  },
  autoNote: {
    margin: "6px 4px 2px", padding: "8px 12px", borderRadius: 10,
    background: "#f7f3e8", color: "#73726c", fontSize: 12, lineHeight: 1.6,
  },
  panel: {
    display: "flex", flexDirection: "column", width: "100%", height: "100%",
    background: BG, boxSizing: "border-box", color: INK,
  },
  header: {
    flexShrink: 0, display: "flex", alignItems: "flex-start", justifyContent: "space-between",
    gap: 12, padding: "14px 20px 12px", borderBottom: `1px solid ${LINE}`, background: BG,
  },
  title: {
    fontSize: 15, fontWeight: 600, color: INK,
    display: "flex", alignItems: "center", gap: 8,
  },
  modeBadge: {
    fontFamily: "inherit", fontSize: 11.5, fontWeight: 700, padding: "2px 8px",
    borderRadius: 999, background: "#e8f0fb", color: "#3b6fb6",
  },
  modeBadgeOff: { background: "#f2eee6", color: "#8f8d86" },
  sub: { fontSize: 12, color: MUTED, marginTop: 3 },
  abortBtn: {
    flexShrink: 0, padding: "4px 10px", border: `1px solid ${LINE}`, borderRadius: 8, background: "#fff",
    color: MUTED, fontSize: 12, fontFamily: "inherit", cursor: "pointer",
  },
  pickGrid: { display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(84px, 1fr))", gap: 8, marginBottom: 10 },
  pick: {
    position: "relative", display: "flex", flexDirection: "column", alignItems: "center", gap: 4, padding: 6,
    borderRadius: 10, border: `1px solid ${LINE}`, background: "#fff", cursor: "pointer", textAlign: "center",
    fontFamily: "inherit",
  },
  pickOn: { border: `2px solid ${ACCENT}`, background: "#fdf3ee", padding: 5 },
  pickCover: { width: 48, height: 68, objectFit: "cover", borderRadius: 3 },
  pickCoverNone: {
    width: 48, height: 68, borderRadius: 3, background: "#f0eee6", color: MUTED, fontSize: 10,
    display: "flex", alignItems: "center", justifyContent: "center", padding: 2, boxSizing: "border-box",
  },
  pickTitle: {
    fontSize: 11, color: INK, lineHeight: 1.35, width: "100%", overflow: "hidden",
    display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical",
  },
  pickTag: {
    position: "absolute", top: 3, left: 3, padding: "0 5px", borderRadius: 6, background: "#f0eee6",
    color: "#5e5d59", fontSize: 9.5, fontWeight: 600,
  },
  writeRow: { marginTop: 12 },
  writeLabel: { fontSize: 12.5, fontWeight: 600, color: INK, marginBottom: 5 },
  endBtn: {
    flexShrink: 0, padding: "5px 12px", borderRadius: 999, border: "1px solid #dedbd1",
    background: "#fff", color: "#5e5d59", fontSize: 12, fontWeight: 600, cursor: "pointer",
  },
  list: { flex: 1, minHeight: 0, overflowY: "auto", padding: "20px 20px 8px" },
  rowUser: { display: "flex", justifyContent: "flex-end", margin: "4px 0 18px" },
  assistantText: {
    color: INK, fontSize: 14.5, lineHeight: 1.85, whiteSpace: "pre-wrap", margin: "0 2px 18px",
  },
  bubbleUser: {
    maxWidth: "85%", padding: "10px 14px", borderRadius: 16,
    background: "#f0eee6", color: INK, fontSize: 14, lineHeight: 1.7, whiteSpace: "pre-wrap",
  },
  thinking: { display: "flex", gap: 5, padding: "2px 4px 16px" },
  dot: { width: 7, height: 7, borderRadius: "50%", background: CLAY, animation: "dlgPulse 1s ease-in-out infinite" },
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
    margin: "0 0 18px", padding: "14px 14px 8px", borderRadius: 14,
    background: "#fff", border: `1px solid ${LINE}`, boxShadow: "0 1px 2px rgba(0,0,0,0.03), 0 4px 14px rgba(0,0,0,0.04)",
  },
  reviewTitle: { fontSize: 14.5, fontWeight: 600, color: INK, marginBottom: 10 },
  item: {
    padding: "10px 12px", borderRadius: 10, marginBottom: 10,
    background: "#fff", border: "1px solid #ede3c6", transition: "opacity 0.15s",
  },
  itemOff: { opacity: 0.5 },
  itemHead: { display: "flex", alignItems: "center", gap: 8 },
  itemMark: { width: 18, flexShrink: 0, textAlign: "center", color: "#2e7d32", fontWeight: 700 },
  itemNameText: { flex: 1, minWidth: 0, fontSize: 13.5, fontWeight: 700, color: "#1f1e1d" },
  chips: { display: "flex", flexWrap: "wrap", gap: 5, marginTop: 8, paddingLeft: 26 },
  chip: {
    maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap",
    padding: "3px 10px", borderRadius: 999, border: "1px solid #e0d2a8",
    background: "#fffdf6", color: "#5a4a2e", fontSize: 11.5,
  },

  // 下部
  // 入力欄（Claude の入力欄に寄せた角丸の箱）
  composerWrap: { flexShrink: 0, padding: "6px 14px 14px", background: BG },
  talkingBar: { display: "flex", alignItems: "center", gap: 8, padding: "0 4px 8px" },
  talkingText: { flex: 1, minWidth: 0, fontSize: 12, color: MUTED, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
  reselectBtn: {
    flexShrink: 0, padding: "4px 10px", borderRadius: 8, border: `1px solid ${LINE}`, background: "#fff",
    color: INK, fontSize: 12, fontWeight: 500, cursor: "pointer", fontFamily: "inherit",
  },
  note: { textAlign: "center", fontSize: 11.5, color: "#a3a199", margin: "-6px 0 16px" },
  composer: {
    background: "#fff", border: `1px solid ${LINE}`, borderRadius: 18, padding: "10px 12px 8px 14px",
    boxShadow: "0 1px 2px rgba(0,0,0,0.03), 0 4px 16px rgba(0,0,0,0.04)",
  },
  composerInput: {
    width: "100%", boxSizing: "border-box", resize: "none", border: "none", outline: "none", padding: "2px 0",
    fontSize: 14.5, lineHeight: 1.7, fontFamily: "inherit", background: "transparent", color: INK,
  },
  composerFoot: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginTop: 4 },
  composerHint: { fontSize: 11, color: "#a3a199" },
  sendBtn: {
    width: 32, height: 32, flexShrink: 0, borderRadius: 9, border: "none", background: CLAY, color: "#fff",
    fontSize: 17, fontWeight: 700, lineHeight: 1, cursor: "pointer", display: "flex", alignItems: "center", justifyContent: "center",
  },
  sendOff: { background: "#ecc5b6", cursor: "not-allowed" },
  input: {
    width: "100%", boxSizing: "border-box", resize: "none", padding: "9px 12px", borderRadius: 12,
    border: `1px solid ${LINE}`, fontSize: 13.5, lineHeight: 1.7, fontFamily: "inherit",
    background: BG, color: INK, outline: "none",
  },
  // 下の操作の箱（入力欄と同じ白い角丸の箱。外側の余白は composerWrap と同じ）
  bottomBar: {
    flexShrink: 0, margin: "6px 14px 14px", padding: "12px 14px 10px", borderRadius: 18,
    background: "#fff", border: `1px solid ${LINE}`, boxShadow: "0 1px 2px rgba(0,0,0,0.03), 0 4px 14px rgba(0,0,0,0.04)",
  },
  bottomText: { fontSize: 13, color: MUTED, marginBottom: 10, lineHeight: 1.6 },
  bottomActions: { display: "flex", justifyContent: "flex-end", gap: 8, flexWrap: "wrap" },
  primaryBtn: {
    padding: "8px 16px", borderRadius: 10, border: "none",
    background: CLAY, color: "#fff", fontSize: 13, fontWeight: 600, cursor: "pointer",
  },
  secondaryBtn: {
    padding: "8px 14px", borderRadius: 10, border: `1px solid ${LINE}`,
    background: "#fff", color: INK, fontSize: 13, fontWeight: 500, cursor: "pointer",
  },
  disabled: { opacity: 0.5, cursor: "not-allowed" },
  choiceBtn: {
    padding: "7px 12px", borderRadius: 999, border: `1px solid ${ACCENT}`,
    background: "#fff", color: "#5e5d59", fontSize: 12.5, fontWeight: 600, cursor: "pointer",
  },
  otherRow: { display: "flex", gap: 8, alignItems: "center", marginTop: 10, flexWrap: "wrap" },
  select: {
    flex: 1, minWidth: 0, padding: "7px 8px", borderRadius: 8, border: "1px solid #dedbd1",
    fontSize: 12.5, background: "#fff", color: "#1f1e1d",
  },
  // おすすめ
  rec: { marginTop: 10, paddingLeft: 26 },
  recBtn: {
    padding: "5px 12px", borderRadius: 999, border: `1px dashed ${ACCENT}`,
    background: "#fffdf6", color: "#8a7030", fontSize: 11.5, fontWeight: 600, cursor: "pointer",
  },
  recWait: { fontSize: 12, color: "#8f8d86" },
  recCard: {
    marginLeft: 26, paddingLeft: 12, paddingTop: 8, paddingBottom: 8, paddingRight: 10,
    borderLeft: `3px solid ${ACCENT}`, background: "#fffdf6", borderRadius: 6,
  },
  recLabel: { fontSize: 11.5, fontWeight: 700, color: "#8a7030", marginBottom: 2 },
  recTitle: { fontSize: 13, fontWeight: 700, color: "#1f1e1d", lineHeight: 1.5 },
  recReason: { fontSize: 12, color: "#3d3d3a", lineHeight: 1.7, marginTop: 4 },
  recMeta: { fontSize: 12, color: "#8f8d86", lineHeight: 1.6, marginTop: 2 },
  recRemove: {
    marginTop: 6, padding: "3px 10px", borderRadius: 999, border: "1px solid #dedbd1",
    background: "#fff", color: "#5e5d59", fontSize: 12, cursor: "pointer",
  },
  reqBasis: { fontSize: 12.5, fontWeight: 700, color: "#1f1e1d" },
  reqCount: { marginLeft: 8, fontSize: 12, fontWeight: 600, color: "#2e7d32", fontFamily: "inherit" },
  recError: { fontSize: 12, color: "#b3261e", marginTop: 4, lineHeight: 1.6 },
  linkBtn: {
    padding: "9px 4px", border: "none", background: "none",
    color: "#8a7030", fontSize: 13, fontWeight: 600, cursor: "pointer", textDecoration: "underline",
  },
};
