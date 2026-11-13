// おすすめの本を探している途中の「本を探し中」の表示（対話パネルと本棚の両方で使う）。
//
// サーバーは段階ごとの割合（pct）と次の段階の割合（next）しか返さないので、
// 画面では pct から next の少し手前まで、ゆっくり進めて見せる（止まって見えないように）。
// 100% は呼び出しが返ったときだけ付く。そこで一気に満ちてから、本が本棚に加わる。
import { useEffect, useRef, useState } from "react";

export const SEEK_GREEN = "#5aa64a";

export function useCreepingPct(pct, next) {
  const [shown, setShown] = useState(pct || 0);
  const targetRef = useRef({ pct: pct || 0, next: next || 0 });
  targetRef.current = { pct: pct || 0, next: next || pct || 0 };
  useEffect(() => {
    const id = setInterval(() => {
      setShown(prev => {
        const { pct: p, next: n } = targetRef.current;
        if (p >= 100) return prev >= 99.5 ? 100 : prev + (100 - prev) * 0.35;
        if (prev < p) return prev + (p - prev) * 0.3;            // 次の段階に入ったら追いつく
        const cap = Math.max(p, n - 2);
        return prev < cap ? prev + (cap - prev) * 0.025 : prev;  // 段階の中ではゆっくり進む（戻らない）
      });
    }, 100);
    return () => clearInterval(id);
  }, []);
  return Math.min(100, shown);
}

// 丸い進み具合の中に、本と虫めがね（探し中）／芽（見つかった）を描く
export function SeekRing({ pct, size = 38 }) {
  const r = size / 2 - 3;
  const c = 2 * Math.PI * r;
  const found = pct >= 100;
  return (
    <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} style={{ flexShrink: 0 }} aria-hidden="true">
      <circle cx={size / 2} cy={size / 2} r={r} fill="#fff" stroke="#e7efe0" strokeWidth={3} />
      <circle
        cx={size / 2} cy={size / 2} r={r} fill="none" stroke={SEEK_GREEN} strokeWidth={3} strokeLinecap="round"
        strokeDasharray={c} strokeDashoffset={c * (1 - pct / 100)}
        transform={`rotate(-90 ${size / 2} ${size / 2})`}
        style={{ transition: "stroke-dashoffset 0.15s linear" }}
      />
      <g transform={`translate(${size / 2 - 9} ${size / 2 - 9})`}>
        {found ? (
          // 芽
          <g className="rec-sprout-icon" stroke={SEEK_GREEN} strokeWidth="1.8" strokeLinecap="round" fill="none">
            <path d="M9 16V8" />
            <path d="M9 10c0-3-2.5-5-6-5 0 3.5 2.5 5 6 5z" fill="#cfe8c4" />
            <path d="M9 8c0-3 2.5-5 6-5 0 3.5-2.5 5-6 5z" fill="#cfe8c4" />
          </g>
        ) : (
          // 本と虫めがね（虫めがねがゆっくり動く）
          <g fill="none" strokeLinecap="round" strokeLinejoin="round">
            <path d="M2 4h5.5a1.5 1.5 0 0 1 1.5 1.5V15a1.2 1.2 0 0 0-1.2-1.2H2z" stroke="#b8963a" strokeWidth="1.5" fill="#fbf3dc" />
            <path d="M16 4h-5.5A1.5 1.5 0 0 0 9 5.5V15a1.2 1.2 0 0 1 1.2-1.2H16z" stroke="#b8963a" strokeWidth="1.5" fill="#fbf3dc" />
            <g className="rec-seek-glass">
              <circle cx="12.5" cy="9.5" r="3" stroke={SEEK_GREEN} strokeWidth="1.8" fill="rgba(255,255,255,0.85)" />
              <path d="M14.7 11.7l2.3 2.3" stroke={SEEK_GREEN} strokeWidth="2" />
            </g>
          </g>
        )}
      </g>
    </svg>
  );
}

// アイコンの動き（どちらの画面でも1回だけ読み込めばよいが、重なっても害はない）
export const REC_PROGRESS_CSS = `
  @keyframes recSeekGlass {
    0%, 100% { transform: translate(0, 0); }
    25% { transform: translate(-3px, 1px); }
    50% { transform: translate(-1px, 3px); }
    75% { transform: translate(1px, 0); }
  }
  .rec-seek-glass { animation: recSeekGlass 1.8s ease-in-out infinite; }
  @keyframes recSproutPop { 0% { transform: scale(0.3); } 70% { transform: scale(1.15); } 100% { transform: scale(1); } }
  .rec-sprout-icon { transform-box: fill-box; transform-origin: 50% 100%; animation: recSproutPop 0.5s ease-out; }
`;

// 対話パネル用の横長の表示：輪・言葉・割合・細い棒
export function SeekProgress({ pct, next, label }) {
  const shown = useCreepingPct(pct, next);
  const done = shown >= 100;
  return (
    <div style={st.box}>
      <style>{REC_PROGRESS_CSS}</style>
      <SeekRing pct={shown} />
      <div style={st.body}>
        <div style={st.head}>
          <span style={st.title}>{done ? "見つかりました" : "本を探し中"}</span>
          <span style={st.pct}>{Math.floor(shown)}%</span>
        </div>
        <div style={st.bar}><div style={{ ...st.fill, width: `${shown}%` }} /></div>
        <div style={st.label}>{done ? "本棚に加えます" : label || "準備しています"}</div>
      </div>
    </div>
  );
}

const st = {
  box: {
    display: "flex", alignItems: "center", gap: 10, padding: "8px 10px",
    borderRadius: 10, background: "#f6faf2", border: "1px solid #dcebd2",
  },
  body: { flex: 1, minWidth: 0 },
  head: { display: "flex", alignItems: "baseline", justifyContent: "space-between", gap: 8 },
  title: { fontSize: 13, fontWeight: 700, color: "#3f6e34" },
  pct: { fontSize: 12, fontWeight: 700, color: SEEK_GREEN, fontVariantNumeric: "tabular-nums" },
  bar: { height: 5, borderRadius: 999, background: "#e3eedb", overflow: "hidden", margin: "5px 0 4px" },
  fill: { height: "100%", borderRadius: 999, background: SEEK_GREEN, transition: "width 0.15s linear" },
  label: { fontSize: 11.5, color: "#7d8f72" },
};
