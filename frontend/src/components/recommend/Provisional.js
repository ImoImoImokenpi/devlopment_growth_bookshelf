// 推薦の配置（routers/recommendations.py。docs/system_definition.md 第4部 改訂版 4.5）。
// 推薦した本は、起点の本の右隣にそのまま本棚の本として置かれる（仮置きはしない。「未読」で入る）。
// 「新」の札が付いているあいだ（次の対話が終わるまで）、本を選ぶとこのカードで理由を出す（理由を見るだけ）。
// 理由を内容紹介から書いた推薦（link_type = content）は、内容紹介の該当部分（evidence_text）も出す。
// 読み終えるまでは、対話・意味づけの材料にしない。評価（興味・納得）は質問紙でとるので、ここでは聞かない。
import { FEATURES } from "../../config/features";

const API = "http://localhost:8000";

async function post(path) {
  const res = await fetch(`${API}${path}`, { method: "POST" });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `エラーが発生しました (${res.status})`);
  return data;
}

// 推薦を作る（まだ配置しない。4.7）。戻り値は見せる推薦の一覧（順位の順。0件のこともある）
export async function generateRecommendations(progressId, sessionId) {
  const q = new URLSearchParams();
  if (progressId) q.set("progress_id", progressId);
  if (sessionId) q.set("session_id", sessionId);
  return (await post(`/recommendations/generate?${q}`)).recommendations || [];
}

// 推薦を1冊、起点の本の右隣に配置して見せる（4.5。見せた順番と時刻はサーバーが残す）
export function presentRecommendation(id) {
  return post(`/recommendations/${id}/present`);
}

// カードの「理由を見る」を押した時刻を残す（4.5。本 → 理由の順に見せる）
export function markReasonShown(id) {
  return post(`/recommendations/${id}/reason_shown`);
}

// ── 推薦の演出（本棚 GridShelfView が recFx を描く） ──
//   探し中: 本棚の下に「本を探し中」の札（％）を出し、根拠の本をうっすら緑に光らせる
//   見せる: 1冊ずつ、根拠の本からツタを伸ばして新しい本を育てる
const POLL_MS = 600;   // 進み具合を読みに行く間隔
const FILL_MS = 700;   // 100% まで満ちるのを見せる時間
export const GROW_MS = 3400;  // 1冊が育つ演出の長さ
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// 推薦を作る（演出つき）。onProgress はパネルにも進み具合を出すときに渡す
export async function createRecommendations({ sessionId, flushLayoutSync, setRecFx, onProgress }) {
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
  let recs;
  try {
    if (flushLayoutSync) await flushLayoutSync();
    recs = await generateRecommendations(id, sessionId);
  } finally {
    alive = false;
    clearInterval(poll);
  }
  show({ pct: 100, next: 100, label: recs.length ? "見つかりました" : "今回は見つかりませんでした" });
  await sleep(FILL_MS);
  setRecFx(fx => (fx?.id === id ? null : fx));
  return recs;
}

// 1冊を配置し、根拠の本からツタを伸ばして育てる演出を出す
export async function showRecommendation(rec, { fetchBookshelf, setRecFx, setHighlightIsbns }) {
  const placed = await presentRecommendation(rec.id);
  const id = `grow-${rec.id}`;
  setRecFx({ id, phase: "growing", basisIsbns: rec.basis_isbns || [rec.anchor_isbn], newIsbn: rec.isbn,
             waitingIsbns: [] });
  await fetchBookshelf();
  setHighlightIsbns?.([rec.isbn]);
  sleep(GROW_MS).then(() => setRecFx(fx => (fx?.id === id ? null : fx)));
  return placed;
}

// 本棚にある推薦の本の理由を { recommendation_id: 推薦 } で返す
export async function fetchShelfRecommendations() {
  const res = await fetch(`${API}/recommendations/pending`);
  if (!res.ok) return {};
  const data = await res.json();
  return Object.fromEntries((data.recommendations || []).map(r => [r.id, r]));
}

export default function RecommendationCard({ book, rec, anchorTitle, onClose }) {
  return (
    <div style={s.overlay} onMouseDown={onClose} data-no-marquee>
      <div style={s.card} onMouseDown={e => e.stopPropagation()} role="dialog" aria-label="おすすめで加わった本">
        <div style={s.label}>おすすめで加わった本</div>
        <div style={s.title}>『{book.title}』</div>
        {book.authors?.length > 0 && <div style={s.meta}>{book.authors.filter(Boolean).join("、")}</div>}
        {rec ? (
          <>
            <div style={s.reasonHead}>理由</div>
            {rec.favorite_note && <div style={s.favorite}>{rec.favorite_note}</div>}
            <div style={s.reason}>{rec.reason_text}</div>
            {rec.link_type === "content" && rec.evidence_text && (
              <>
                <div style={s.reasonHead}>内容紹介より</div>
                <div style={s.evidence}>…{rec.evidence_text}…</div>
              </>
            )}
            {rec.role_note && (
              <>
                <div style={s.reasonHead}>この本の位置づけ</div>
                <div style={s.note}>{rec.role_note}</div>
              </>
            )}
            {rec.search_note && (
              <>
                <div style={s.reasonHead}>どうやって見つけたか</div>
                <div style={s.note}>{rec.search_note}</div>
              </>
            )}
            {anchorTitle && <div style={s.meta}>『{anchorTitle}』の右隣に置きました。</div>}
            <div style={s.meta}>「未読」の本として入っています。読み終えたら、本のメニューで「読んだ」にしてください。</div>
          </>
        ) : (
          <div style={s.meta}>理由を読み込んでいます…</div>
        )}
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
  favorite: { fontSize: 13, lineHeight: 1.6, marginTop: 4, color: "#8a6a20", fontWeight: 700 },
  note: { fontSize: 13, lineHeight: 1.6, marginTop: 4, color: "#5a4a30" },
  evidence: {
    fontSize: 13, lineHeight: 1.7, marginTop: 4, padding: "8px 12px", borderLeft: "3px solid #c9b98a",
    color: "#5a4a32", background: "#faf6ea",
  },
  research: { display: "inline-block", marginTop: 12, fontSize: 11.5, color: "#8a7a5a" },
  close: {
    position: "absolute", top: 10, right: 10, width: 28, height: 28, borderRadius: "50%",
    border: "none", background: "#f2e6d2", color: "#4a3728", cursor: "pointer",
  },
};
