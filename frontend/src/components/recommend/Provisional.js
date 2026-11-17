// 推薦の仮置き（routers/recommendations.py）。本棚に半透明で置かれた推薦の本を選ぶと、このカードで理由を出し、
// 「棚に加える」「いらない」「別の場所に置く」を選んでもらう。
//   棚に加える     → 持ち主の本になる（「まだ読んでない」で入る。起点の本との関係が、次の対話の問いの候補になる）
//   いらない       → 本棚から外す（次からの推薦には出ない）
//   別の場所に置く → カードを閉じて、置きたい場所へドラッグしてもらう。ドラッグしただけでは本棚の本にしない。
//                    置いたらもう一度このカードを出し、「棚に加える／いらない」を選んでもらう（第4部 改訂版 4.6）
// 理由を内容紹介から書いた推薦（link_type = content）は、内容紹介の該当部分（evidence_text）も出す。
// 評価（興味・納得）は質問紙でとるので、ここでは聞かない。
import { useState } from "react";
import { FEATURES } from "../../config/features";

const API = "http://localhost:8000";

async function post(path) {
  const res = await fetch(`${API}${path}`, { method: "POST" });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `エラーが発生しました (${res.status})`);
  return data;
}

// 推薦を作り、起点の本の右隣に仮置きする。戻り値は置いた推薦の一覧（0件のこともある）
export async function generateRecommendations(progressId) {
  const q = progressId ? `?progress_id=${encodeURIComponent(progressId)}` : "";
  return (await post(`/recommendations/generate${q}`)).recommendations || [];
}

// ── 推薦の演出（本棚 GridShelfView が recFx を描く） ──
//   探し中: 本棚の下に「本を探し中」の札（％）を出し、根拠の本をうっすら緑に光らせる
//   見つかった: 100% まで満たしてから、1冊ずつ、根拠の本からツタを伸ばして新しい本を育てる
//   （まだ育っていない本は見せない）
const POLL_MS = 600;   // 進み具合を読みに行く間隔
const FILL_MS = 700;   // 100% まで満ちるのを見せる時間
const GROW_MS = 3400;  // 1冊が育つ演出の長さ
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// 推薦を作って、演出つきで本棚に仮置きする。onProgress はパネルにも進み具合を出すときに渡す
export async function runRecommendations({ flushLayoutSync, fetchBookshelf, setRecFx, setHighlightIsbns, onProgress }) {
  const id = `rec-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  let alive = true;
  let basis = [];
  const show = (p) => {
    onProgress?.(p);
    setRecFx({ id, phase: "seeking", pct: p.pct, next: p.next, label: p.label, basisIsbns: basis });
  };
  show({ pct: 1, next: 8, label: "本棚を知識グラフに合わせています" });
  const poll = setInterval(async () => {
    try {
      const res = await fetch(`${API}/recommendations/progress/${id}`);
      const p = res.ok ? await res.json() : null;
      if (!alive || p?.pct == null) return;
      if (p.basis_isbns?.length) basis = p.basis_isbns;
      show(p);
    } catch { /* 進み具合が読めなくても、推薦は続ける */ }
  }, POLL_MS);
  let placed;
  try {
    if (flushLayoutSync) await flushLayoutSync();
    placed = await generateRecommendations(id);
  } catch (err) {
    setRecFx(fx => (fx?.id === id ? null : fx));
    throw err;
  } finally {
    alive = false;
    clearInterval(poll);
  }
  show({ pct: 100, next: 100, label: placed.length ? "見つかりました" : "今回は見つかりませんでした" });
  await sleep(FILL_MS);
  if (!placed.length) {
    setRecFx(fx => (fx?.id === id ? null : fx));
    return placed;
  }
  // 1冊ずつ、根拠の本からツタを伸ばして育てる。本棚を取り直す前に「育つ本」を知らせておく
  const isbns = placed.map(r => r.isbn);
  for (let i = 0; i < placed.length; i++) {
    const r = placed[i];
    setRecFx({
      id: `${id}-${i}`, phase: "growing", basisIsbns: r.basis_isbns || [r.anchor_isbn], newIsbn: r.isbn,
      waitingIsbns: isbns.slice(i + 1),
    });
    if (i === 0) await fetchBookshelf();
    await sleep(GROW_MS);
  }
  setRecFx(fx => (fx && String(fx.id).startsWith(id) ? null : fx));
  setHighlightIsbns?.(isbns);
  return placed;
}

// 仮置き中の推薦（理由つき）を { recommendation_id: 推薦 } で返す
export async function fetchPendingRecommendations() {
  const res = await fetch(`${API}/recommendations/pending`);
  if (!res.ok) return {};
  const data = await res.json();
  return Object.fromEntries((data.recommendations || []).map(r => [r.id, r]));
}

export function respondRecommendation(id, action) {
  return post(`/recommendations/${id}/${action}`);
}

export default function ProvisionalCard({ book, rec, anchorTitle, onAccept, onReject, onMove, onClose }) {
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);
  const run = async (key, fn) => {
    setBusy(key);
    setError(null);
    try {
      await fn();
    } catch (err) {
      setError(err.message);
      setBusy(null);
    }
  };
  return (
    <div style={s.overlay} onMouseDown={onClose} data-no-marquee>
      <div style={s.card} onMouseDown={e => e.stopPropagation()} role="dialog" aria-label="推薦の本">
        <div style={s.label}>おすすめの本（仮置き中）</div>
        <div style={s.title}>『{book.title}』</div>
        {book.authors?.length > 0 && <div style={s.meta}>{book.authors.filter(Boolean).join("、")}</div>}
        {rec ? (
          <>
            <div style={s.reasonHead}>理由</div>
            <div style={s.reason}>{rec.reason_text}</div>
            {rec.link_type === "content" && rec.evidence_text && (
              <>
                <div style={s.reasonHead}>内容紹介より</div>
                <div style={s.evidence}>…{rec.evidence_text}…</div>
              </>
            )}
            {rec.moved_at
              ? <div style={s.meta}>選んだ場所に仮に置いています。棚に加えるか、いらないかを選んでください。</div>
              : anchorTitle && <div style={s.meta}>『{anchorTitle}』の右隣に仮に置いています。</div>}
            <div style={s.meta}>棚に加えると「未読」の本として入ります。</div>
          </>
        ) : (
          <div style={s.meta}>理由を読み込んでいます…</div>
        )}
        {error && <div style={s.error}>{error}</div>}
        <div style={s.actions}>
          <button style={s.primary} disabled={!!busy || !rec} onClick={() => run("accept", onAccept)}>
            {busy === "accept" ? "加えています…" : "棚に加える"}
          </button>
          <button style={s.secondary} disabled={!!busy || !rec} onClick={onMove}>別の場所に置く</button>
          <button style={s.secondary} disabled={!!busy || !rec} onClick={() => run("reject", onReject)}>
            {busy === "reject" ? "外しています…" : "いらない"}
          </button>
        </div>
        {FEATURES.researchLinks && rec && (
          <a style={s.research} href={`/research/recommendations?rec=${rec.id}`} target="_blank" rel="noopener noreferrer">
            この推薦のロジックを見る（研究者用）↗
          </a>
        )}
        <button style={s.close} onClick={onClose} aria-label="閉じる">✕</button>
      </div>
    </div>
  );
}

// 「別の場所に置く」を選んだあとに本棚の下に出す案内
export function MoveHint({ title, onCancel }) {
  return (
    <div style={s.hint} data-no-marquee>
      『{title}』を、置きたい場所へドラッグしてください。置いたら、棚に加えるかどうかをもう一度たずねます。
      <button style={s.hintBtn} onClick={onCancel}>やめる</button>
    </div>
  );
}

// 仮置きの本の見た目（BookTile に重ねる）
export const PROVISIONAL_TILE = { opacity: 0.5, outline: "2px dashed #7a9a5a", outlineOffset: 2 };
export const PROVISIONAL_BADGE = {
  position: "absolute", left: 3, top: 3, padding: "1px 5px", borderRadius: 6,
  background: "#7a9a5a", color: "#fff", fontSize: 10, fontWeight: 700, lineHeight: 1.5,
};

const s = {
  overlay: {
    position: "fixed", inset: 0, zIndex: 3000, background: "rgba(30,20,10,0.28)",
    display: "flex", alignItems: "center", justifyContent: "center", padding: 16,
  },
  card: {
    position: "relative", width: "min(420px, 100%)", boxSizing: "border-box", padding: "22px 22px 18px",
    borderRadius: 16, background: "#fffdf7", boxShadow: "0 18px 40px rgba(60,40,10,0.25)", color: "#2a1f0e",
  },
  label: { fontSize: 11.5, fontWeight: 700, color: "#7a9a5a", marginBottom: 6 },
  title: { fontSize: 16, fontWeight: 700, lineHeight: 1.45 },
  meta: { fontSize: 12, color: "#8a7a5a", marginTop: 4 },
  reasonHead: { fontSize: 11.5, fontWeight: 700, color: "#8a7a5a", marginTop: 14 },
  reason: { fontSize: 14, lineHeight: 1.7, marginTop: 4, padding: "10px 12px", borderRadius: 10, background: "#f4efe2" },
  evidence: {
    fontSize: 13, lineHeight: 1.7, marginTop: 4, padding: "8px 12px", borderLeft: "3px solid #c9b98a",
    color: "#5a4a32", background: "#faf6ea",
  },
  error: { fontSize: 12, color: "#b3261e", marginTop: 10 },
  actions: { display: "flex", gap: 8, marginTop: 16, flexWrap: "wrap" },
  primary: {
    padding: "8px 14px", borderRadius: 10, border: "none", background: "#c9a84c", color: "#fff",
    fontWeight: 700, fontSize: 13, cursor: "pointer",
  },
  secondary: {
    padding: "8px 14px", borderRadius: 10, border: "1px solid #e0d5b8", background: "#fff", color: "#4a3728",
    fontWeight: 600, fontSize: 13, cursor: "pointer",
  },
  research: { display: "inline-block", marginTop: 12, fontSize: 11.5, color: "#8a7a5a" },
  close: {
    position: "absolute", top: 10, right: 10, width: 28, height: 28, borderRadius: "50%",
    border: "none", background: "#f2e6d2", color: "#4a3728", cursor: "pointer",
  },
  hint: {
    position: "sticky", bottom: 22, zIndex: 1500, margin: "14px auto 0", width: "fit-content", maxWidth: "100%",
    padding: "10px 14px", borderRadius: 12, background: "#2f3a24", color: "#fff", fontSize: 13,
    display: "flex", alignItems: "center", gap: 12, boxShadow: "0 8px 20px rgba(0,0,0,0.25)",
  },
  hintBtn: {
    padding: "4px 10px", borderRadius: 8, border: "1px solid rgba(255,255,255,0.5)", background: "transparent",
    color: "#fff", fontSize: 12, cursor: "pointer",
  },
};
