// 意味づけの反映（対話の締めくくりのあと）。docs/meaning_method.md の8章、API は backend/routers/meanings.py。
//
// 3つの部品:
//   確認（チェックボックス） … 「この本たちは『〜』でまとまっている、で合っていますか？」当てはまる本にチェック。
//                              最初はすべてチェック済みで、当てはまらない本だけ外せばよい（持ち主の負担を小さくするため）。
//                              外した本には 言葉が少し違う / 理由が違う / 特に理由はない / 答えたくない を出す。
//                              「言葉を直す」で、本のチェックはそのままに、ラベルの言い方だけを直せる（3.3）。
//                              外した本の選択肢は本ごと（「理由が違う」は1冊につき1回まで。2回目は c・d だけ）。
//   言い直し（選択肢）       … 言葉が少し違う: LLM が作った言い直しの候補から選ぶか、自分で入力する。
//                              その本だけ言葉が違う場合に使う。
//   拡張の提案（チェックボックス＋「あとで」） … 確かめた意味づけに、ほかにも当てはまる本を尋ねる（最大2回）。
//   細かいまとまり・大きいまとまり・段をまたぐまとまりは、確認のあとに対話パネルの「本棚で選んで話す」で扱う
//   （このカードでは分けない。2026-12-02）。
// 自由記述は必須にしない。操作にかかった時間（elapsed_ms）を送り、評価用のログに残す。
import { useEffect, useRef, useState } from "react";

const API = "http://localhost:8000";
const ACCENT = "#d97757";   // 選んだ本の印（ボタンと同じ粘土色）

async function call(method, path, body) {
  const res = await fetch(`${API}${path}`, {
    method,
    headers: { "Content-Type": "application/json" },
    body: method === "GET" ? undefined : JSON.stringify(body ?? {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `エラーが発生しました (${res.status})`);
  return data;
}
const shortTitle = (t) => (t || "").split(/\s*[:：=＝]\s*/)[0].slice(0, 24);

// 部品を出してからの時間を測る
function useTimer(key) {
  const start = useRef(Date.now());
  useEffect(() => { start.current = Date.now(); }, [key]);
  return () => Date.now() - start.current;
}

const OPTIONS = [
  ["a", "言葉が少し違う"],
  ["b", "理由が違う"],
  ["c", "特に理由はない"],
  ["d", "答えたくない"],
];

// 締めくくりで取り出した意味づけの一覧。cards: /meanings/extract の meanings
// カードごとにチェックを付け（最初はすべて当てはまる）、いちばん下の「これでいい」を1回押すと、
// まとめて /meanings/{id}/confirm を送って知識グラフに反映する。そのあと、外した本の聞き直し・
// 拡張の提案が、それぞれのカードに出る。「これでいい」を押すまでは何も反映しない。
export default function MeaningReview({ cards, onAddCards, onHover, onConfirmed, onSettled }) {
  // カードごとの答え: 本のある意味づけ { checks: {isbn: bool} } / 本のない意味づけ（value） { applies: bool }
  const [choices, setChoices] = useState({});
  const [results, setResults] = useState({});   // { meaning_id: /confirm の応答 }
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const elapsed = useTimer(cards.length);

  // 好きな順（preference）のカードは、どちらの端の本ほど好きか（direction）も送る。最初は左
  const choiceOf = (c) => choices[c.meaning_id]
    ?? (c.books?.length
      ? { checks: Object.fromEntries(c.books.map(b => [b.isbn, true])), ...(c.preference ? { direction: "left" } : {}) }
      : { applies: true });
  const pending = cards.filter(c => !results[c.meaning_id]);

  const complete = async () => {
    setBusy(true); setError(null);
    const ms = elapsed();
    const got = {};
    const failed = [];
    for (const c of pending) {
      try {
        got[c.meaning_id] = await call("POST", `/meanings/${c.meaning_id}/confirm`, { ...choiceOf(c), elapsed_ms: ms });
      } catch (e) { failed.push(e.message); }
    }
    setResults(r => ({ ...r, ...got }));
    if (failed.length) setError(`${failed.length}件を反映できませんでした（${failed[0]}）`);
    setBusy(false);
  };

  if (!cards.length) return null;
  return (
    <div style={s.review}>
      <div style={s.reviewTitle}>{pending.length ? "この意味づけでいいですか？" : "意味づけを確かめました"}</div>
      {pending.length > 0 && <div style={s.note}>あなたの言葉から読み取りました。当てはまらない本があれば、押して外してください。</div>}
      {cards.map(c => (
        <MeaningCard
          key={c.meaning_id}
          card={c}
          choice={choiceOf(c)}
          onChoice={(v) => setChoices(prev => ({ ...prev, [c.meaning_id]: v }))}
          result={results[c.meaning_id]}
          onHover={onHover}
          onAddCards={onAddCards}
          onConfirmed={onConfirmed}
          onSettled={onSettled}
        />
      ))}
      {pending.length > 0 && (
        <div style={s.completeRow}>
          <span style={s.hint}>{pending.length}件</span>
          <button style={s.primary} onClick={complete} disabled={busy}>{busy ? "反映しています…" : "これでいい"}</button>
        </div>
      )}
      {error && <div style={s.error}>{error}</div>}
    </div>
  );
}

function MeaningCard({ card, choice, onChoice, result, onHover, onAddCards, onConfirmed, onSettled }) {
  const [meaning, setMeaning] = useState(card);
  const [phase, setPhase] = useState("confirm");   // confirm → resolve → done
  const [queue, setQueue] = useState([]);           // 外した本（a〜d を選ぶ）
  const settledRef = useRef(false);
  const appliedRef = useRef(false);

  const settle = () => {
    setPhase("done");
    if (!settledRef.current) { settledRef.current = true; onSettled?.(card.meaning_id); }
  };
  const afterConfirmed = (res) => {
    // 確かめたらすぐ次の意味づけへ進めるよう、ほかに当てはまる本の提案（拡張の提案）はここでは出さない
    // （持ち主は本棚で好きな本を選んで、いくらでも意味づけできるため）
    onConfirmed?.(res.concept_id, res.new_meaning || res.meaning);
  };

  // 「完了」で送った結果を受け取る
  useEffect(() => {
    if (!result || appliedRef.current) return;
    appliedRef.current = true;
    setMeaning(result.meaning);
    if (result.meaning.status === "confirmed") afterConfirmed(result, card.meaning_id);
    if (result.unresolved?.length) { setQueue(result.unresolved); setPhase("resolve"); } else settle(result.meaning);
  }, [result]); // eslint-disable-line react-hooks/exhaustive-deps

  const resolved = (res) => {
    if (res.meaning) setMeaning(res.meaning);
    if (res.new_meaning) afterConfirmed(res, res.new_meaning.meaning_id);
    if (res.created?.length) onAddCards?.(res.created);
    const rest = queue.slice(1);
    setQueue(rest);
    if (!rest.length) settle(res.meaning);
  };

  const label = meaning.kind === "value" ? "好み・価値観" : meaning.kind === "group" ? "まとまり"
    : meaning.kind === "connection" ? "つながり" : meaning.kind === "no_meaning" ? "特に理由はない" : "本の意味";
  const isbns = (meaning.books || []).map(b => b.isbn);
  const locked = !!result;
  const canEdit = phase === "confirm" && !locked && meaning.kind !== "no_meaning";

  return (
    <div style={{ ...s.card, ...(phase === "done" && meaning.status !== "confirmed" ? s.cardOff : {}) }}
      onMouseEnter={() => onHover?.(isbns)} onMouseLeave={() => onHover?.(null)}>
      <div style={s.head}>
        <span style={s.kindTag}>{label}</span>
        {meaning.polarity < 0 && <span style={s.negTag}>否定</span>}
        {phase === "done" && (
          <span style={s.statusText}>
            {meaning.status === "confirmed" ? "✓ 本棚の意味づけに加えました" : "加えませんでした"}
          </span>
        )}
      </div>
      {!(phase === "done" && meaning.status === "confirmed" && meaning.kind !== "value") && (
        <div style={s.text}>{meaning.text || card.text}</div>
      )}
      {card.quote && <div style={s.quote}>あなたの言葉：「{card.quote}」</div>}
      {canEdit && <EditWords meaning={meaning} onDone={(m) => setMeaning(m)} />}

      {phase === "confirm" && card.preference && (
        <div style={s.row}>
          {[["left", "左の本ほど好き"], ["right", "右の本ほど好き"]].map(([v, l]) => (
            <label key={v} style={s.check}>
              <input type="radio" name={`dir-${card.meaning_id}`} checked={(choice.direction || "left") === v}
                disabled={locked} onChange={() => onChoice({ ...choice, direction: v })} />
              {l}
            </label>
          ))}
        </div>
      )}
      {phase !== "confirm" && meaning.preference && meaning.status === "confirmed" && (
        <div style={s.quote}>
          好きな順：{(meaning.books || []).filter(b => b.rank).sort((a, b) => a.rank - b.rank)
            .map(b => `${b.rank}. ${shortTitle(b.title)}`).join("　")}
        </div>
      )}
      {phase === "confirm" && (card.books?.length ? (
        <>
          <div style={t.tiles}>
            {card.books.map(b => (
              <BookTile key={b.isbn} title={b.title} on={!!choice.checks?.[b.isbn]}
                onClick={() => !locked && onChoice({ ...choice, checks: { ...choice.checks, [b.isbn]: !choice.checks?.[b.isbn] } })} />
            ))}
          </div>
          <div style={s.hint}>当てはまらない本は、押してチェックを外してください</div>
        </>
      ) : (
        <div style={s.checks}>
          <label style={s.check}>
            <input type="checkbox" checked={!!choice.applies} disabled={locked}
              onChange={e => onChoice({ applies: e.target.checked })} />
            当てはまる
          </label>
        </div>
      ))}

      {phase === "resolve" && queue[0] && (
        <ResolveBox key={queue[0].isbn} meaningId={card.meaning_id} book={queue[0]} onDone={resolved} />
      )}


      {phase === "done" && meaning.status === "confirmed" && meaning.kind !== "value" && !meaning.preference && (
        <div style={t.node}>
          <div style={t.nodeHead}>
            <span style={t.rootName}>{meaning.label ? `『${meaning.label}』` : meaning.reason}</span>
            <span style={t.count}>{(meaning.books || []).filter(b => b.status === "confirmed").length}冊</span>
          </div>
          <div style={t.chips}>
            {(meaning.books || []).filter(b => b.status === "confirmed")
              .map(b => <span key={b.isbn} style={t.chip}>{shortTitle(b.title)}</span>)}
          </div>
        </div>
      )}
    </div>
  );
}

// 本のタイル（押して選ぶ・外す）
function BookTile({ title, on, onClick }) {
  return (
    <button type="button" style={{ ...t.tile, ...(on ? t.tileOn : {}) }} onClick={onClick} aria-pressed={on}>
      <span style={{ ...t.tick, ...(on ? t.tickOn : {}) }}>{on ? "✓" : ""}</span>
      <span style={t.tileTitle}>{shortTitle(title)}</span>
    </button>
  );
}

const INK = "#1f1e1d";
const t = {
  wrap: { marginTop: 10 },
  node: { padding: "8px 10px", borderRadius: 10, background: "#faf9f5", border: "1px solid #ebe8df" },
  nodeHead: { display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" },
  rootName: { fontSize: 14, fontWeight: 700, color: INK },
  nodeName: { fontSize: 13, fontWeight: 700, color: INK },
  nodeNameVague: { fontSize: 12.5, fontWeight: 600, color: "#73726c" },
  count: { fontSize: 11, color: "#73726c", background: "#fff", border: "1px solid #e6e3da", borderRadius: 999, padding: "0 7px" },
  actions: { marginLeft: "auto", display: "flex", gap: 4 },
  mini: {
    border: "1px solid #e0d2a8", background: "#fff", color: "#5e5d59", borderRadius: 999, fontSize: 11,
    padding: "2px 9px", cursor: "pointer",
  },
  chips: { display: "flex", flexWrap: "wrap", gap: 5, marginTop: 7, alignItems: "center" },
  chip: { fontSize: 11.5, color: INK, background: "#fff", border: "1px solid #e6e3da", borderRadius: 6, padding: "2px 7px" },
  chipVague: { fontSize: 11.5, color: "#73726c", background: "#f6f3ec", border: "1px dashed #d9ceb4", borderRadius: 6, padding: "2px 7px" },
  restLabel: { fontSize: 10.5, color: "#73726c", marginRight: 2 },
  child: { marginTop: 6, marginLeft: 14, paddingLeft: 10, borderLeft: "2px solid #e6d6a6" },
  ask: {
    marginTop: 10, padding: "11px 12px", borderRadius: 12, background: "#fff",
    border: `1.5px solid ${ACCENT}`, boxShadow: "0 2px 8px rgba(217,119,87,0.18)",
  },
  askQ: { fontSize: 13, fontWeight: 700, color: INK, lineHeight: 1.6 },
  choices: { display: "flex", flexDirection: "column", gap: 6, marginTop: 9 },
  choice: {
    display: "flex", flexDirection: "column", alignItems: "flex-start", gap: 1, textAlign: "left", cursor: "pointer",
    padding: "8px 11px", borderRadius: 10, border: "1px solid #e6dcc0", background: "#fffdf7", fontFamily: "inherit",
  },
  choiceTitle: { fontSize: 13, fontWeight: 700, color: INK },
  choiceDesc: { fontSize: 11, color: "#73726c" },
  editor: {
    marginTop: 10, padding: "11px 12px", borderRadius: 12, background: "#fff",
    border: `1.5px solid ${ACCENT}`, boxShadow: "0 2px 8px rgba(217,119,87,0.18)",
  },
  editorTitle: { fontSize: 12.5, color: INK, lineHeight: 1.6 },
  tiles: { display: "grid", gridTemplateColumns: "1fr 1fr", gap: 6, marginTop: 9 },
  tile: {
    display: "flex", alignItems: "center", gap: 7, padding: "7px 8px", borderRadius: 8, cursor: "pointer",
    border: "1px solid #e6dcc0", background: "#fffdf7", textAlign: "left", fontFamily: "inherit",
  },
  tileOn: { border: `1.5px solid ${ACCENT}`, background: "#fbeee8" },
  tick: {
    width: 16, height: 16, flexShrink: 0, borderRadius: 4, border: "1.5px solid #d3c49c", fontSize: 11, lineHeight: "13px",
    textAlign: "center", color: "#fff", background: "#fff",
  },
  tickOn: { background: ACCENT, borderColor: ACCENT },
  tileTitle: { fontSize: 12, color: INK, lineHeight: 1.35, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
  field: { display: "block", marginTop: 10 },
  fieldLabel: { display: "block", fontSize: 11, fontWeight: 700, color: "#5e5d59", marginBottom: 3 },
  input: {
    width: "100%", boxSizing: "border-box", padding: "7px 9px", borderRadius: 8, border: "1px solid #dedbd1",
    fontSize: 13, fontFamily: "inherit", color: INK, background: "#fff",
  },
  editorFoot: { display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 10 },
  ghost: { background: "none", border: "none", color: "#8f8d86", fontSize: 12, cursor: "pointer", padding: 0 },
  primary: {
    padding: "7px 16px", borderRadius: 999, border: "none", background: ACCENT, color: "#fff",
    fontSize: 12.5, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
  disabled: { opacity: 0.45, cursor: "default" },
  why: { fontSize: 11, color: "#b5583a", marginTop: 6, textAlign: "right" },
  finishRow: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginTop: 12 },
  muted: { fontSize: 11, color: "#73726c" },
  error: { fontSize: 11.5, color: "#b23b3b", marginTop: 6 },
};

// 確認の画面の「言葉を直す」: 本のチェックはそのままで、ラベルの言い方だけを直す（POST /meanings/{id}/relabel・confirm: false）
function EditWords({ meaning, onDone }) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(meaning.label || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const elapsed = useTimer(open);

  const save = async () => {
    if (!draft.trim() || busy) return;
    setBusy(true); setError(null);
    try {
      const res = await call("POST", `/meanings/${meaning.meaning_id}/relabel`,
        { label: draft.trim(), confirm: false, elapsed_ms: elapsed() });
      onDone(res.meaning);
      setOpen(false);
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  };

  if (!open) {
    return (
      <div style={s.row}>
        <button style={s.link} onClick={() => { setDraft(meaning.label || ""); setOpen(true); }}>言葉を直す</button>
      </div>
    );
  }
  return (
    <div style={s.sub}>
      <div style={s.subTitle}>あなたの言い方に直してください（本のチェックはそのままです）</div>
      <input style={s.input} value={draft} maxLength={20} onChange={e => setDraft(e.target.value)} autoFocus />
      <div style={s.row}>
        <button style={s.link} onClick={() => setOpen(false)} disabled={busy}>やめる</button>
        <button style={s.primary} onClick={save} disabled={busy || !draft.trim()}>直す</button>
      </div>
      {error && <div style={s.error}>{error}</div>}
    </div>
  );
}

// チェックを外した本: a〜d を選ぶ（a は言い直しの選択肢、b は短い問い）。book.options があれば、その選択肢だけを出す
function ResolveBox({ meaningId, book, onDone }) {
  const [mode, setMode] = useState(null);   // null / "a" / "b"
  const [options, setOptions] = useState([]);
  const [picked, setPicked] = useState(null);
  const [own, setOwn] = useState("");
  const [question, setQuestion] = useState(null);
  const [answer, setAnswer] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const elapsed = useTimer(`${book.isbn}-${mode}`);
  const base = `/meanings/${meaningId}/books/${book.isbn}`;

  const run = async (fn) => {
    setBusy(true); setError(null);
    try { await fn(); } catch (e) { setError(e.message); } finally { setBusy(false); }
  };
  const choose = (opt) => run(async () => {
    if (opt === "a") {
      const res = await call("POST", `${base}/rephrase-options`);
      setOptions(res.options); setPicked(res.options[0] ?? "__own"); setMode("a");
    } else if (opt === "b") {
      const res = await call("POST", `${base}/resolve`, { option: "b" });
      setQuestion(res.question); setMode("b");
    } else {
      onDone(await call("POST", `${base}/resolve`, { option: opt, elapsed_ms: elapsed() }));
    }
  });
  const submitA = () => run(async () => {
    const isOwn = picked === "__own";
    const text = isOwn ? own.trim() : picked;
    if (!text) return;
    onDone(await call("POST", `${base}/resolve`, {
      option: "a", text, source: isOwn ? "edit" : "option", elapsed_ms: elapsed(),
    }));
  });
  const submitB = () => run(async () => {
    if (!answer.trim()) return;
    onDone(await call("POST", `${base}/resolve`, { option: "b", text: answer.trim(), elapsed_ms: elapsed() }));
  });

  return (
    <div style={s.sub}>
      <div style={s.subTitle}>『{shortTitle(book.title)}』はどうしますか？</div>
      {!mode && (
        <div style={s.row}>
          {OPTIONS.filter(([v]) => !book.options || book.options.includes(v)).map(([v, l]) => (
            <button key={v} style={s.secondary} onClick={() => choose(v)} disabled={busy}>{l}</button>
          ))}
        </div>
      )}
      {mode === "a" && (
        <>
          <div style={s.options}>
            {options.map(o => (
              <label key={o} style={s.check}>
                <input type="radio" checked={picked === o} onChange={() => setPicked(o)} />{o}
              </label>
            ))}
            <label style={s.check}>
              <input type="radio" checked={picked === "__own"} onChange={() => setPicked("__own")} />自分で入力する
            </label>
            {picked === "__own" && (
              <input style={s.input} value={own} maxLength={40} onChange={e => setOwn(e.target.value)} autoFocus />
            )}
          </div>
          <div style={s.row}>
            <button style={s.link} onClick={() => setMode(null)} disabled={busy}>戻る</button>
            <button style={s.primary} onClick={submitA} disabled={busy || (picked === "__own" && !own.trim())}>決定</button>
          </div>
        </>
      )}
      {mode === "b" && (
        <>
          <div style={s.question}>{question}</div>
          <input style={s.input} value={answer} maxLength={100} onChange={e => setAnswer(e.target.value)} autoFocus />
          <div style={s.row}>
            <button style={s.link} onClick={() => setMode(null)} disabled={busy}>戻る</button>
            <button style={s.primary} onClick={submitB} disabled={busy || !answer.trim()}>送る</button>
          </div>
        </>
      )}
      {busy && <div style={s.hint}>考え中…</div>}
      {error && <div style={s.error}>{error}</div>}
    </div>
  );
}

// 拡張の提案: ほかにも当てはまる本にチェック（最初はチェックなし）。「あとで答える」も選べる。
// initial を渡すと、それを出す（次の対話の最初に出す「あとで」の提案）。
export function ExtensionBox({ meaningId, initial, onHover, onConfirmed }) {
  const [ext, setExt] = useState(initial ?? null);
  const [loaded, setLoaded] = useState(!!initial);
  const [checked, setChecked] = useState({});
  const [result, setResult] = useState(null);   // "answered" / "deferred"
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const elapsed = useTimer(ext?.round);

  const load = async () => {
    try {
      const res = await call("GET", `/meanings/${meaningId}/extension`);
      setExt(res.extension); setChecked({});
    } catch (e) { setError(e.message); } finally { setLoaded(true); }
  };
  useEffect(() => { if (!initial) load(); }, [meaningId]); // eslint-disable-line react-hooks/exhaustive-deps

  const answer = async (deferred) => {
    setBusy(true); setError(null);
    try {
      const accepted = Object.keys(checked).filter(i => checked[i]);
      await call("POST", `/meanings/${meaningId}/extension`, { accepted, deferred, elapsed_ms: elapsed() });
      if (deferred) { setResult("deferred"); return; }
      if (accepted.length) onConfirmed?.(null);
      setResult("answered");
      await load();          // 1回目に当てはまる本があれば、2回目の提案が出る
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  };

  if (!loaded) return null;
  if (result === "deferred") return <div style={s.hint}>あとで、次の対話の最初にもう一度お聞きします。</div>;
  if (!ext) return result === "answered" ? <div style={s.hint}>ありがとうございました。</div> : null;
  return (
    <div style={s.sub} onMouseEnter={() => onHover?.(ext.books.map(b => b.isbn))} onMouseLeave={() => onHover?.(null)}>
      <div style={s.subTitle}>{ext.prompt}</div>
      <div style={s.checks}>
        {ext.books.map(b => (
          <label key={b.isbn} style={s.check}>
            <input
              type="checkbox"
              checked={!!checked[b.isbn]}
              onChange={e => setChecked(c => ({ ...c, [b.isbn]: e.target.checked }))}
            />
            {shortTitle(b.title)}
          </label>
        ))}
      </div>
      <div style={s.row}>
        <button style={s.link} onClick={() => answer(true)} disabled={busy}>あとで答える</button>
        <button style={s.primary} onClick={() => answer(false)} disabled={busy}>決定</button>
      </div>
      {error && <div style={s.error}>{error}</div>}
    </div>
  );
}

const s = {
  review: {
    margin: "0 0 18px", padding: "14px 14px 6px", borderRadius: 14,
    background: "#fff", border: "1px solid #e6e3da", boxShadow: "0 1px 2px rgba(0,0,0,0.03), 0 4px 14px rgba(0,0,0,0.04)",
  },
  reviewTitle: { fontSize: 14.5, fontWeight: 600, color: INK, marginBottom: 4 },
  note: { fontSize: 12, color: "#73726c", lineHeight: 1.6, marginBottom: 12 },
  card: { padding: "8px 2px", borderRadius: 0, marginBottom: 8, background: "transparent", border: "none" },
  cardOff: { opacity: 0.55 },
  completeRow: { display: "flex", alignItems: "center", justifyContent: "flex-end", gap: 10, margin: "4px 0 10px" },
  head: { display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" },
  kindTag: { padding: "1px 8px", borderRadius: 6, background: "#f0eee6", color: "#5e5d59", fontSize: 10.5, fontWeight: 600 },
  negTag: { padding: "1px 8px", borderRadius: 999, background: "#f6e3e3", color: "#9a3b3b", fontSize: 10.5, fontWeight: 700 },
  statusText: { fontSize: 12, color: "#2e7d32", marginLeft: "auto" },
  text: { fontSize: 13, fontWeight: 700, color: "#1f1e1d", lineHeight: 1.6, marginTop: 6 },
  quote: { fontSize: 11.5, color: "#73726c", lineHeight: 1.6, marginTop: 4 },
  checks: { display: "flex", flexDirection: "column", gap: 6, marginTop: 10 },
  options: { display: "flex", flexDirection: "column", gap: 6, marginTop: 8 },
  check: { display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, color: "#3d3d3a", cursor: "pointer" },
  row: { display: "flex", gap: 8, marginTop: 10, flexWrap: "wrap", alignItems: "center", justifyContent: "flex-end" },
  primary: {
    padding: "7px 16px", borderRadius: 10, border: "none", background: "#d97757", color: "#fff",
    fontSize: 12.5, fontWeight: 600, cursor: "pointer",
  },
  secondary: {
    padding: "6px 12px", borderRadius: 10, border: "1px solid #e6e3da", background: "#fff",
    color: INK, fontSize: 12, fontWeight: 500, cursor: "pointer",
  },
  link: { background: "none", border: "none", color: "#8f8d86", fontSize: 12, cursor: "pointer", padding: 0, marginRight: "auto" },
  nested: { marginTop: 8, marginLeft: 12, paddingLeft: 10, borderLeft: "2px solid #e0d2a8" },
  sub: { marginTop: 10, padding: "10px 12px", borderRadius: 8, background: "#fffdf6", border: "1px dashed #e0d2a8" },
  subTitle: { fontSize: 12.5, fontWeight: 700, color: "#1f1e1d", lineHeight: 1.6 },
  question: { fontSize: 12.5, color: "#3d3d3a", lineHeight: 1.6, margin: "6px 0" },
  input: {
    width: "100%", boxSizing: "border-box", padding: "6px 8px", borderRadius: 8, border: "1px solid #dedbd1",
    fontSize: 13, fontFamily: "inherit", color: "#1f1e1d", background: "#fff", marginTop: 4,
  },
  hint: { fontSize: 11.5, color: "#73726c", marginTop: 8 },
  error: { fontSize: 11.5, color: "#b23b3b", marginTop: 6 },
};
