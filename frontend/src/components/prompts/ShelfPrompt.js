// 本棚からの問いかけ（試しの機能。config/features.js の shelfPrompts で出し入れする）。
//
// 本棚の上に短い問いを1つ出す。「話してみる」を押すと、その問いを最初のひと言にして対話が始まる。
// 「ほかの問い」で次の問いに替え、✕ で今回は閉じる。問いにマウスを乗せると、その本が本棚で光る。
// 問いはサーバーが本棚の様子から決まりで作る（/prompts/shelf、LLM は使わない）。
import { useEffect, useState } from "react";
import { useShelfWorkspace } from "../../context/ShelfWorkspaceContext";

const API = "http://localhost:8000";
const COLOR = "#7a9be0";

export default function ShelfPrompt({ onTalk, refreshKey }) {
  const { setConceptHighlight } = useShelfWorkspace();
  const [prompts, setPrompts] = useState([]);
  const [i, setI] = useState(0);
  const [closed, setClosed] = useState(false);

  useEffect(() => {
    let alive = true;
    fetch(`${API}/prompts/shelf`)
      .then(res => (res.ok ? res.json() : { prompts: [] }))
      .then(d => { if (alive) { setPrompts(d.prompts || []); setI(0); } })
      .catch(() => {});
    return () => { alive = false; };
  }, [refreshKey]);

  // 消えるときに本棚の光を残さない
  useEffect(() => () => setConceptHighlight(null), [setConceptHighlight]);

  if (closed || !prompts.length) return null;
  const p = prompts[i % prompts.length];
  const light = (on) => setConceptHighlight(on ? { color: COLOR, isbns: p.isbns } : null);

  return (
    <div style={s.card} onMouseEnter={() => light(true)} onMouseLeave={() => light(false)} data-no-marquee>
      <span style={s.icon} aria-hidden="true">💭</span>
      <div style={s.body}>
        <div style={s.kicker}>本棚からの問い</div>
        <div style={s.text}>{p.text}</div>
      </div>
      <div style={s.actions}>
        <button style={s.talk} onClick={() => { light(false); onTalk(p); }}>話してみる</button>
        {prompts.length > 1 && (
          <button style={s.next} onClick={() => setI(x => x + 1)} title="ほかの問いにする">ほかの問い ↻</button>
        )}
        <button style={s.close} onClick={() => { light(false); setClosed(true); }} aria-label="閉じる" title="今回は閉じる">✕</button>
      </div>
    </div>
  );
}

const s = {
  card: {
    position: "sticky", top: 0, zIndex: 30, display: "flex", alignItems: "center", gap: 12,
    margin: "0 auto 10px", maxWidth: 820, boxSizing: "border-box",
    padding: "10px 12px 10px 14px", borderRadius: 14,
    background: "rgba(246,249,255,0.97)", border: `1px solid #cfdcf3`,
    boxShadow: "0 4px 16px rgba(40,60,110,0.12)",
  },
  icon: { fontSize: 20, flexShrink: 0 },
  body: { flex: 1, minWidth: 0 },
  kicker: { fontSize: 11, fontWeight: 700, color: "#5b7bc0" },
  text: { fontSize: 14, color: "#24324d", lineHeight: 1.5, fontFamily: "serif", fontWeight: 600 },
  actions: { display: "flex", alignItems: "center", gap: 6, flexShrink: 0, flexWrap: "wrap", justifyContent: "flex-end" },
  talk: {
    padding: "7px 14px", borderRadius: 999, border: "none", background: "#5b7bc0", color: "#fff",
    fontSize: 12.5, fontWeight: 700, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  next: {
    padding: "6px 10px", borderRadius: 999, border: "1px solid #cfdcf3", background: "#fff", color: "#5b7bc0",
    fontSize: 12, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  close: {
    width: 26, height: 26, borderRadius: "50%", border: "none", background: "#e6ecf8", color: "#5b7bc0",
    cursor: "pointer", fontSize: 11,
  },
};
