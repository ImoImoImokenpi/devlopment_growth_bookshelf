// 本棚の育ちの振り返り（見出しの「育ちを見る」で開く）。
//
// 対話の前後に残した本棚の記録（/evaluation/timeline）を、古い順に1コマずつ見せる。
//   - 本はコマが変わると新しい位置へすべるように動く。加わった本は芽吹くように出て、動いた本は青く光る
//   - 右に、冊数・意味づけ・つながりの数と、1つ前のコマから変わったこと
//   - 意味づけにマウスを乗せると、その意味づけの本だけが浮かぶ
//   - 再生で自動に進む。つまみ・矢印キーで1コマずつ動かせる
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

const API = "http://localhost:8000";
const PLAY_MS = 2400;
const GREEN = "#5aa64a";

export default function GrowthReplay({ open, onClose }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [idx, setIdx] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [hoverConcept, setHoverConcept] = useState(null);

  useEffect(() => {
    if (!open) return;
    setData(null);
    setError(null);
    setHoverConcept(null);
    fetch(`${API}/evaluation/timeline`)
      .then(res => (res.ok ? res.json() : Promise.reject(new Error(`読み込めませんでした（${res.status}）`))))
      .then(d => {
        setData(d);
        setIdx(0);
        setPlaying(d.frames.length > 1); // 開いたら最初から再生する
      })
      .catch(err => setError(err.message));
  }, [open]);

  const frames = useMemo(() => data?.frames || [], [data]);
  const last = frames.length - 1;
  const frame = frames[idx];
  const prev = idx > 0 ? frames[idx - 1] : null;

  // 再生: 最後のコマで止まる
  useEffect(() => {
    if (!playing) return;
    if (idx >= last) { setPlaying(false); return; }
    const t = setTimeout(() => setIdx(i => Math.min(i + 1, last)), PLAY_MS);
    return () => clearTimeout(t);
  }, [playing, idx, last]);

  const step = useCallback((d) => { setPlaying(false); setIdx(i => Math.max(0, Math.min(last, i + d))); }, [last]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e) => {
      if (e.key === "Escape") onClose();
      else if (e.key === "ArrowRight") step(1);
      else if (e.key === "ArrowLeft") step(-1);
      else if (e.key === " ") { e.preventDefault(); setPlaying(p => !p); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose, step]);

  if (!open) return null;

  const togglePlay = () => {
    if (idx >= last) { setIdx(0); setPlaying(true); } else setPlaying(p => !p);
  };

  return (
    <div style={s.overlay} onClick={onClose}>
      <style>{CSS}</style>
      <div style={s.box} onClick={e => e.stopPropagation()} role="dialog" aria-label="本棚の育ち">
        <div style={s.head}>
          <div>
            <div style={s.title}>🌱 本棚の育ち</div>
            {frame && (
              <div style={s.sub}>
                <b style={s.label}>{frame.label}</b>
                <span>{formatDate(frame.at)}</span>
                {frame.trial && <span style={s.trialTag} title="LLM が mock のときの対話">試し</span>}
              </div>
            )}
          </div>
          <button style={s.close} onClick={onClose} aria-label="閉じる">✕</button>
        </div>

        {error && <div style={s.note}>{error}</div>}
        {!data && !error && <div style={s.note}>読み込んでいます…</div>}

        {frame && (
          <div style={s.body}>
            <MiniShelf frames={frames} frame={frame} highlight={hoverConcept} />
            <SidePanel frame={frame} prev={prev} onHoverConcept={setHoverConcept} />
          </div>
        )}

        {frame && (
          <div style={s.controls}>
            <button style={s.ctrlBtn} onClick={() => step(-1)} disabled={idx === 0} aria-label="前のコマ">◀</button>
            <button style={{ ...s.ctrlBtn, ...s.playBtn }} onClick={togglePlay} disabled={frames.length < 2}>
              {playing ? "❚❚ 止める" : idx >= last && last > 0 ? "↺ 最初から" : "▶ 再生"}
            </button>
            <button style={s.ctrlBtn} onClick={() => step(1)} disabled={idx >= last} aria-label="次のコマ">▶</button>
            <div style={s.track}>
              <input
                type="range" min={0} max={Math.max(0, last)} value={idx} style={s.range}
                onChange={e => { setPlaying(false); setIdx(Number(e.target.value)); }}
                aria-label="コマを選ぶ"
              />
              <div style={s.ticks}>
                {frames.map((f, i) => (
                  <span key={i} style={{ ...s.tick, left: last ? `${(i / last) * 100}%` : "0%", ...(i === idx ? s.tickOn : {}) }} />
                ))}
              </div>
            </div>
            <span style={s.count}>{idx + 1} / {frames.length}</span>
          </div>
        )}

        {data && (
          <div style={s.foot}>
            {frames.length < 2
              ? "対話をすると、ここに本棚の育ちの記録がたまっていきます。"
              : "対話を始めたときと終えたときの本棚を、古い順に並べています。← → で1コマずつ、スペースで再生・停止。"}
            {data.sessions_without_record > 0 && ` 記録を始める前の対話（${data.sessions_without_record}回）は出ません。`}
          </div>
        )}
      </div>
    </div>
  );
}

// 小さな本棚。コマが変わると本が新しい位置へすべる
function MiniShelf({ frames, frame, highlight }) {
  const ref = useRef(null);
  const [width, setWidth] = useState(600);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => setWidth(el.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // どのコマでも同じ大きさで描く（コマごとに本棚の大きさが変わるとちらつくため）
  const maxCols = Math.max(...frames.map(f => f.grid_cols || 8));
  const maxRows = Math.max(1, ...frames.flatMap(f => f.books.map(b => b.row + 1)));
  const gap = 6;
  const tileW = Math.max(18, Math.min(58, (width - 24 - gap * (maxCols - 1)) / maxCols));
  const tileH = Math.round(tileW * 1.42);
  const rowGap = 14;
  const height = maxRows * (tileH + rowGap) + 12;

  const added = new Set(frame.changes.added);
  const moved = new Set(frame.changes.moved);
  const lit = highlight ? new Set(highlight.isbns) : null;

  return (
    <div ref={ref} style={s.shelfWrap}>
      <div style={{ ...s.shelf, height }}>
        {Array.from({ length: maxRows }).map((_, r) => (
          <div key={r} style={{ ...s.board, top: 6 + r * (tileH + rowGap) + tileH + 2 }} />
        ))}
        {frame.books.map(b => (
          <div
            key={b.isbn}
            title={b.title}
            className={added.has(b.isbn) ? "gr-sprout" : moved.has(b.isbn) ? "gr-moved" : undefined}
            style={{
              ...s.tile,
              width: tileW, height: tileH,
              left: 12 + b.col * (tileW + gap),
              top: 6 + b.row * (tileH + rowGap),
              opacity: lit && !lit.has(b.isbn) ? 0.18 : 1,
              outline: lit && lit.has(b.isbn) ? `2px solid ${highlight.color}` : "none",
            }}
          >
            <Cover isbn={b.isbn} title={b.title} />
            {b.recommended && <span style={s.badge}>✦</span>}
          </div>
        ))}
      </div>
    </div>
  );
}

function Cover({ isbn, title }) {
  const [failed, setFailed] = useState(false);
  if (failed) return <div style={s.coverEmpty}>{(title || "").slice(0, 8)}</div>;
  return <img src={`${API}/register/cover/${isbn}`} alt="" loading="lazy" style={s.cover} onError={() => setFailed(true)} draggable={false} />;
}

const CONCEPT_COLORS = ["#ff9d3d", "#e8577e", "#a26be0", "#2bb3a6", "#4a9ae8", "#d9c43a", "#6cc070"];

function SidePanel({ frame, prev, onHoverConcept }) {
  const ch = frame.changes;
  const titles = Object.fromEntries(frame.books.map(b => [b.isbn, b.title]));
  const newC = new Set(ch.new_concepts);
  const extC = new Set(ch.extended_concepts);
  const delta = (k) => {
    if (!prev) return null;
    const d = frame.stats[k] - prev.stats[k];
    return d ? <span style={d > 0 ? s.up : s.down}>{d > 0 ? `+${d}` : d}</span> : null;
  };
  const items = [
    ...ch.added.map(i => ({ kind: "add", text: `『${titles[i] || i}』が加わった` })),
    ...ch.new_concepts.map(id => ({ kind: "concept", text: `意味づけ「${frame.concepts.find(c => c.concept_id === id)?.text}」ができた` })),
    ...ch.extended_concepts.map(id => ({ kind: "extend", text: `「${frame.concepts.find(c => c.concept_id === id)?.text}」が広がった` })),
    ...(ch.moved.length ? [{ kind: "move", text: `${ch.moved.length}冊を並べ替えた` }] : []),
    ...ch.removed.map(b => ({ kind: "remove", text: `『${b.title || b.isbn}』を外した` })),
    ...(ch.cols_changed ? [{ kind: "move", text: `1行の冊数を ${ch.cols_changed[0]} → ${ch.cols_changed[1]} にした` }] : []),
  ];
  const mark = { add: "🌱", concept: "✨", extend: "➕", move: "↔", remove: "－" };

  return (
    <div style={s.side}>
      <div style={s.stats}>
        <div style={s.stat}><div style={s.statNum}>{frame.stats.books}{delta("books")}</div><div style={s.statLabel}>冊</div></div>
        <div style={s.stat}><div style={s.statNum}>{frame.stats.concepts}{delta("concepts")}</div><div style={s.statLabel}>意味づけ</div></div>
        <div style={s.stat}><div style={s.statNum}>{frame.stats.links}{delta("links")}</div><div style={s.statLabel}>つながり</div></div>
      </div>

      <div style={s.sectionTitle}>{prev ? "このコマで変わったこと" : "はじめのコマ"}</div>
      {prev && items.length === 0 && <div style={s.empty}>変わったことはありません</div>}
      {!prev && <div style={s.empty}>ここから本棚の記録が始まります</div>}
      <ul style={s.changes}>
        {items.map((it, i) => <li key={i} style={s.change}><span style={s.changeMark}>{mark[it.kind]}</span>{it.text}</li>)}
      </ul>

      <div style={s.sectionTitle}>意味づけ</div>
      {frame.concepts.length === 0 && <div style={s.empty}>まだありません</div>}
      <div style={s.chips}>
        {frame.concepts.map((c, i) => {
          const color = CONCEPT_COLORS[i % CONCEPT_COLORS.length];
          return (
            <span
              key={c.concept_id}
              style={{ ...s.chip, borderColor: color, ...(newC.has(c.concept_id) ? s.chipNew : {}) }}
              onMouseEnter={() => onHoverConcept({ isbns: c.isbns, color })}
              onMouseLeave={() => onHoverConcept(null)}
            >
              <span style={{ ...s.dot, background: color }} />
              {c.text}
              <span style={s.chipNum}>{c.isbns.length}冊</span>
              {newC.has(c.concept_id) && <span style={s.newTag}>新</span>}
              {extC.has(c.concept_id) && <span style={s.extTag}>＋</span>}
            </span>
          );
        })}
      </div>
    </div>
  );
}

function formatDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

const CSS = `
  @keyframes grSprout {
    0%   { transform: scale(0.1, 0.15); opacity: 0; box-shadow: 0 0 0 0 rgba(120,200,90,0.9); }
    60%  { transform: scale(1.1); opacity: 1; box-shadow: 0 0 0 6px rgba(120,200,90,0.5); }
    100% { transform: scale(1); box-shadow: 0 0 10px 3px rgba(120,200,90,0.55); }
  }
  .gr-sprout { transform-origin: 50% 100%; animation: grSprout 0.9s cubic-bezier(.25,.8,.3,1.15) 0.35s both; }
  @keyframes grMoved {
    0%, 100% { box-shadow: 0 0 0 0 rgba(74,154,232,0); }
    40%      { box-shadow: 0 0 0 3px rgba(74,154,232,0.9), 0 0 12px 3px rgba(74,154,232,0.5); }
  }
  .gr-moved { animation: grMoved 1.6s ease-in-out; }
`;

const s = {
  overlay: {
    position: "fixed", inset: 0, zIndex: 9000, background: "rgba(30,22,10,0.5)",
    display: "flex", alignItems: "center", justifyContent: "center", padding: 16,
  },
  box: {
    width: "min(1120px, 100%)", maxHeight: "calc(100vh - 32px)", overflowY: "auto", boxSizing: "border-box",
    background: "#fdfcf8", borderRadius: 18, padding: "20px 22px 16px", boxShadow: "0 20px 60px rgba(0,0,0,0.35)",
  },
  head: { display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12, marginBottom: 14 },
  title: { fontFamily: "serif", fontSize: 20, fontWeight: 700, color: "#2a1f0e" },
  sub: { display: "flex", alignItems: "center", gap: 10, fontSize: 13, color: "#8a7a5a", marginTop: 4, flexWrap: "wrap" },
  label: { color: "#3f6e34", fontSize: 14 },
  trialTag: { padding: "1px 8px", borderRadius: 999, background: "#e8f0fb", color: "#3b6fb6", fontSize: 11, fontWeight: 700 },
  close: {
    width: 32, height: 32, flexShrink: 0, borderRadius: "50%", border: "1px solid #e0d8c0",
    background: "#fff", color: "#888", cursor: "pointer", fontSize: 14,
  },
  note: { padding: "40px 0", textAlign: "center", color: "#9a8b76", fontSize: 13 },
  body: { display: "flex", gap: 16, alignItems: "flex-start", flexWrap: "wrap" },
  shelfWrap: { flex: "1 1 560px", minWidth: 0 },
  shelf: {
    position: "relative", borderRadius: 8, overflow: "hidden",
    background: "linear-gradient(rgba(0,0,0,0.3), rgba(0,0,0,0.3)), url(/sources/dark_wood_texture.jpg) center / 500px",
    borderLeft: "10px solid #8a6238", borderRight: "10px solid #8a6238",
  },
  board: { position: "absolute", left: 0, right: 0, height: 8, background: "#a87a48", boxShadow: "0 3px 5px rgba(0,0,0,0.35)" },
  tile: {
    position: "absolute", borderRadius: 2, overflow: "hidden", background: "#3a3020",
    boxShadow: "0 2px 5px rgba(0,0,0,0.45)",
    transition: "left 0.8s cubic-bezier(.4,0,.2,1), top 0.8s cubic-bezier(.4,0,.2,1), opacity 0.2s",
  },
  cover: { width: "100%", height: "100%", objectFit: "cover", display: "block" },
  coverEmpty: {
    width: "100%", height: "100%", display: "flex", alignItems: "center", justifyContent: "center",
    fontSize: 8, color: "#e8d5a3", textAlign: "center", padding: 2, boxSizing: "border-box", background: "#4a3c2a",
  },
  badge: { position: "absolute", top: 1, right: 2, fontSize: 9, color: "#f1d98a", textShadow: "0 0 3px #000" },
  side: { flex: "1 1 280px", maxWidth: 360, minWidth: 0 },
  stats: { display: "flex", gap: 8, marginBottom: 14 },
  stat: { flex: 1, background: "#fff", border: "1px solid #ede8da", borderRadius: 12, padding: "8px 10px", textAlign: "center" },
  statNum: { fontSize: 22, fontWeight: 700, color: "#2a1f0e", fontVariantNumeric: "tabular-nums" },
  statLabel: { fontSize: 11.5, color: "#9a8b76" },
  up: { marginLeft: 4, fontSize: 12, color: GREEN, fontWeight: 700 },
  down: { marginLeft: 4, fontSize: 12, color: "#b3261e", fontWeight: 700 },
  sectionTitle: { fontSize: 12.5, fontWeight: 700, color: "#8a7030", margin: "4px 0 6px" },
  empty: { fontSize: 12.5, color: "#a99c86", marginBottom: 10 },
  changes: { listStyle: "none", margin: "0 0 14px", padding: 0 },
  change: { display: "flex", gap: 8, fontSize: 13, color: "#3d3020", lineHeight: 1.6, marginBottom: 2 },
  changeMark: { width: 18, flexShrink: 0, textAlign: "center" },
  chips: { display: "flex", flexWrap: "wrap", gap: 6 },
  chip: {
    display: "inline-flex", alignItems: "center", gap: 5, padding: "3px 10px", borderRadius: 999,
    border: "1.5px solid", background: "#fff", fontSize: 12, color: "#3d3020", cursor: "default",
  },
  chipNew: { background: "#f1f8ee" },
  dot: { width: 8, height: 8, borderRadius: "50%" },
  chipNum: { fontSize: 10.5, color: "#9a8b76" },
  newTag: { fontSize: 10, fontWeight: 700, color: "#fff", background: GREEN, borderRadius: 999, padding: "0 6px" },
  extTag: { fontSize: 10, fontWeight: 700, color: GREEN },
  controls: { display: "flex", alignItems: "center", gap: 8, marginTop: 14 },
  ctrlBtn: {
    height: 34, minWidth: 34, padding: "0 10px", borderRadius: 999, border: "1px solid #e0d8c0",
    background: "#fff", color: "#6b5a3e", fontSize: 13, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
  playBtn: { background: "#c9a84c", borderColor: "#c9a84c", color: "#fff", minWidth: 100 },
  track: { position: "relative", flex: 1, minWidth: 0, padding: "0 6px" },
  range: { width: "100%", accentColor: GREEN },
  ticks: { position: "relative", height: 6, margin: "0 8px" },
  tick: { position: "absolute", top: 0, width: 4, height: 4, marginLeft: -2, borderRadius: "50%", background: "#d8ccb0" },
  tickOn: { background: GREEN },
  count: { fontSize: 12, color: "#9a8b76", fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" },
  foot: { fontSize: 11.5, color: "#9a8b76", marginTop: 10, lineHeight: 1.6 },
};
