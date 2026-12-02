// 「使い方」の案内。育つ本棚の見出しの「？ 使い方」で開く。初めて開いたときは自動で1回出す。
// 覚えることを少なくするため、できることを「入れる・並べる・話す・見る」の4つにまとめ、短い言葉で1画面に収める。
import { useEffect, useState } from "react";
import { getParticipantId } from "../utils/participant";

// 利用者ごとに覚える（同じブラウザで利用者を切り替えても、新しい被験者には初回に案内が出る）。
// P00 はこれまでのキーのまま（もう見た案内をまた出さない）
const SEEN_KEY_BASE = "growth_bookshelf_help_seen_v1";
const seenKey = () => {
  const pid = getParticipantId();
  return pid === "P00" ? SEEN_KEY_BASE : `${SEEN_KEY_BASE}.${pid}`;
};

const SECTIONS = [
  {
    icon: "📚",
    title: "本を入れる",
    items: [
      "「本を探す」で本の名前を入れて、「本棚に加える」を押す",
      "あとで入れたい本は「手元に置く」",
    ],
  },
  {
    icon: "✋",
    title: "並べる",
    items: [
      "表紙をつかんで、好きな場所へ動かす",
      "すき間から横になぞると、何冊かまとめて動かせる",
      "いらない本は、下に出るゴミ箱へ",
      "まちがえたら「元に戻す」",
    ],
  },
  {
    icon: "💬",
    title: "話す",
    items: [
      "「対話する」を押すと、本棚が話しかけてくる",
      "思ったことを、そのまま書けばOK",
      "話すほど本棚が育って、おすすめの本も届く",
    ],
  },
  {
    icon: "🔍",
    title: "見る",
    items: [
      "表紙を押すと、本のくわしい情報が出る",
      "「つながりを棚で見る」で、関係のある本がわかる",
    ],
  },
];

export function useFirstVisitHelp() {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    try {
      if (!localStorage.getItem(seenKey())) setOpen(true);
    } catch { /* 保存できない環境では自動では出さない */ }
  }, []);
  const close = () => {
    setOpen(false);
    try { localStorage.setItem(seenKey(), "1"); } catch { /* 保存できなくても閉じる */ }
  };
  return [open, () => setOpen(true), close];
}

export default function HelpGuide({ open, onClose }) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);
  if (!open) return null;
  return (
    <div style={s.overlay} onClick={onClose}>
      <div style={s.box} role="dialog" aria-label="使い方" onClick={e => e.stopPropagation()}>
        <div style={s.head}>
          <div>
            <div style={s.title}>育つ本棚の使い方</div>
            <div style={s.sub}>本を並べて、本棚と話す。それだけで本棚が育ちます</div>
          </div>
          <button style={s.close} onClick={onClose} aria-label="閉じる">✕</button>
        </div>
        <div style={s.grid}>
          {SECTIONS.map(sec => (
            <div key={sec.title} style={s.card}>
              <div style={s.cardTitle}><span style={s.icon}>{sec.icon}</span>{sec.title}</div>
              <ul style={s.list}>
                {sec.items.map(t => <li key={t} style={s.item}>{t}</li>)}
              </ul>
            </div>
          ))}
        </div>
        <div style={s.foot}>
          <span style={s.footNote}>右上の「？ 使い方」で、いつでも見られます</span>
          <button style={s.ok} onClick={onClose}>はじめる</button>
        </div>
      </div>
    </div>
  );
}

const s = {
  overlay: {
    position: "fixed", inset: 0, zIndex: 9000, background: "rgba(40,30,15,0.4)",
    display: "flex", alignItems: "center", justifyContent: "center", padding: 16,
  },
  box: {
    width: "min(760px, 100%)", maxHeight: "calc(100vh - 32px)", overflowY: "auto", boxSizing: "border-box",
    background: "#fdfcf8", borderRadius: 18, padding: "22px 24px 18px",
    boxShadow: "0 20px 60px rgba(0,0,0,0.3)",
  },
  head: { display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12, marginBottom: 16 },
  title: { fontFamily: "serif", fontSize: 20, fontWeight: 700, color: "#2a1f0e" },
  sub: { fontSize: 13, color: "#8a7a5a", marginTop: 4 },
  close: {
    width: 32, height: 32, flexShrink: 0, borderRadius: "50%", border: "1px solid #e0d8c0",
    background: "#fff", color: "#888", cursor: "pointer", fontSize: 14,
  },
  grid: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(300px, 1fr))", gap: 12 },
  card: { background: "#fff", border: "1px solid #ede8da", borderRadius: 12, padding: "12px 14px" },
  cardTitle: { display: "flex", alignItems: "center", gap: 8, fontSize: 14.5, fontWeight: 700, color: "#2a1f0e", marginBottom: 6 },
  icon: { fontSize: 16 },
  list: { margin: 0, paddingLeft: 18 },
  item: { fontSize: 13.5, color: "#4a3c28", lineHeight: 1.7, marginBottom: 2 },
  foot: { display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, marginTop: 16, flexWrap: "wrap" },
  footNote: { fontSize: 12, color: "#9a8b76" },
  ok: {
    padding: "9px 26px", borderRadius: 999, border: "none", background: "#c9a84c", color: "#fff",
    fontSize: 14, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
};
