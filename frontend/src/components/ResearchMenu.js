// ナビバーの「研究者用」メニュー（AppNavbar の切り替えの並びの中）。研究者が使うものをここにまとめる（2026-12-02）。
//   育ちを見る      : 本棚の育ちの振り返り（GrowthReplay）を開く（本棚の画面 /?growth=1 へ移って開く）
//   推薦のロジック  : /research/recommendations を新しいタブで開く（FEATURES.researchLinks が false なら出さない）
// 外を押すか Esc で閉じる。
import { useEffect, useRef, useState } from "react";
import { FEATURES } from "../config/features";

export default function ResearchMenu({ onOpenGrowth, variant }) {
  const nav = variant === "nav";
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e) => { if (wrapRef.current && !wrapRef.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div ref={wrapRef} style={s.wrap}>
      <button
        style={nav ? { ...s.navBtn, ...(open ? s.navBtnOpen : {}) } : { ...s.btn, ...(open ? s.btnOpen : {}) }}
        onClick={() => setOpen(o => !o)}
        aria-haspopup="menu"
        aria-expanded={open}
        title="研究者用の画面"
      >
        {nav && (
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M9 3h6" /><path d="M10 3v6l-5 9a2 2 0 0 0 1.7 3h10.6a2 2 0 0 0 1.7-3l-5-9V3" />
          </svg>
        )}
        研究者用
        <span style={s.caret} aria-hidden="true">▾</span>
      </button>
      {open && (
        <div style={nav ? { ...s.menu, ...s.menuNav } : s.menu} role="menu">
          <button style={s.item} role="menuitem" onClick={() => { setOpen(false); onOpenGrowth(); }}>
            <span style={s.icon} aria-hidden="true">🌱</span>
            <span style={s.itemText}>
              <span style={s.itemTitle}>育ちを見る</span>
              <span style={s.itemDesc}>本棚がどう育ってきたかを振り返る</span>
            </span>
          </button>
          {FEATURES.researchLinks && (
            <a style={s.item} role="menuitem" href="/research/recommendations" target="_blank" rel="noopener noreferrer"
               onClick={() => setOpen(false)}>
              <span style={s.icon} aria-hidden="true">↗</span>
              <span style={s.itemText}>
                <span style={s.itemTitle}>推薦のロジック</span>
                <span style={s.itemDesc}>推薦がどう選ばれたかを見る（新しいタブ）</span>
              </span>
            </a>
          )}
        </div>
      )}
    </div>
  );
}

const s = {
  wrap: { position: "relative" },
  btn: {
    display: "inline-flex", alignItems: "center", gap: 6,
    height: 40, padding: "0 14px", borderRadius: 10, border: "1px solid #dedbd1", background: "#fff",
    color: "#3d3d3a", fontSize: 13, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  btnOpen: { background: "#f0eee6" },
  // ナビバーの切り替え（AppNavbar の link）と同じ形
  navBtn: {
    display: "inline-flex", alignItems: "center", gap: 6,
    padding: "7px 18px", borderRadius: 999, border: "none", background: "transparent",
    color: "#73726c", fontSize: 13, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  navBtnOpen: { background: "#fff", color: "#1f1e1d", boxShadow: "0 1px 4px rgba(0,0,0,0.10)" },
  menuNav: { left: "50%", right: "auto", transform: "translateX(-50%)", top: "calc(100% + 10px)" },
  caret: { fontSize: 10, color: "#8f8d86" },
  menu: {
    position: "absolute", top: "calc(100% + 6px)", right: 0, zIndex: 1200, minWidth: 260,
    padding: 6, borderRadius: 12, background: "#fff", border: "1px solid #e6e3da",
    boxShadow: "0 4px 24px rgba(0,0,0,0.10)",
  },
  item: {
    display: "flex", alignItems: "flex-start", gap: 10, width: "100%", boxSizing: "border-box",
    padding: "9px 10px", borderRadius: 8, border: "none", background: "transparent", cursor: "pointer",
    textAlign: "left", textDecoration: "none", fontFamily: "inherit", color: "#1f1e1d",
  },
  icon: { width: 18, flexShrink: 0, textAlign: "center", fontSize: 14, lineHeight: "20px", color: "#5e5d59" },
  itemText: { display: "flex", flexDirection: "column", gap: 1, minWidth: 0 },
  itemTitle: { fontSize: 13, fontWeight: 600 },
  itemDesc: { fontSize: 11.5, color: "#8f8d86" },
};
