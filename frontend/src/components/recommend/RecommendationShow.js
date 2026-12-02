// 対話のあとの推薦（docs/育つ本棚_実装定義.md 第4部 4.5・4.7）。対話パネルを閉じたあと、本棚の上で見せる。
//   1. 対話パネルのあった右側から、本棚へ種が飛んでいく
//   2. 本棚の下の札で、本を探す進み具合を 100% まで見せる（/recommendations/generate。recFx の seeking）
//   3. 1冊ずつ: 起点の本の右隣に配置し、推薦のもとになった本からツタが伸びて本が育つ（/recommendations/{id}/present）
//      → 育ち終えたら本の詳細のモーダル（表紙・書名・著者・出版者・出版年・ページ数・シリーズ・件名・内容紹介）を出し、
//      アンケート（理由を見る前）への回答を促す →「理由を見る」で同じモーダルに理由を出し（reason_shown_at を残す）、
//      アンケート（理由を見たあと）への回答を促す →「閉じる」で次のツタが伸びる。これを推薦の数（最大3回）くり返す。
//      理由の前と後の反応を分けて聞き取る（第6部 6.3）
//   4. 見せ終えたら（0冊でも）アンケートの案内を出し、「閉じる」で終わる
import { useContext, useEffect, useRef, useState } from "react";
import { MyBookshelfContext } from "../../context/MyBookshelfContext";
import { useShelfWorkspace } from "../../context/ShelfWorkspaceContext";
import { FEATURES } from "../../config/features";
import { GROW_MS, createRecommendations, markReasonShown, showRecommendation } from "./Provisional";
import BookCover from "../BookCover";

const SEEDS = 9;
const SEED_MS = 1300;

export default function RecommendationShow({ sessionId, onDone }) {
  const { myBookshelf, fetchBookshelf } = useContext(MyBookshelfContext);
  const { flushLayoutSync, setRecFx, setHighlightIsbns } = useShelfWorkspace();
  // step: seeking（探し中）/ growing（1冊を育てている）/ card（本を見せている）/ end / error
  // card の view: detail（本の詳細とアンケートの案内）→ reason（理由とアンケートの案内）
  const [state, setState] = useState({ step: "seeking", recs: [], index: 0 });
  const [seeds, setSeeds] = useState(true);
  const startedRef = useRef(false);
  const reasonRef = useRef(null);

  const titleOf = (isbn) => {
    for (const sh of myBookshelf?.shelves || []) {
      const b = (sh.books || []).find(x => x.isbn === isbn);
      if (b) return b.title;
    }
    return null;
  };

  const present = async (recs, index) => {
    if (index >= recs.length) { setState({ step: "end", recs, index }); return; }
    setState({ step: "growing", recs, index });
    try {
      await showRecommendation(recs[index], { fetchBookshelf, setRecFx, setHighlightIsbns });
      await new Promise(r => setTimeout(r, GROW_MS));
      setState({ step: "card", recs, index, view: "detail" });
    } catch (err) {
      setState({ step: "error", recs, index, error: err.message });
    }
  };

  useEffect(() => {
    if (startedRef.current) return;   // StrictMode の二重実行で2回作らないように
    startedRef.current = true;
    const t = setTimeout(() => setSeeds(false), SEED_MS + 400);
    (async () => {
      try {
        const recs = await createRecommendations({ sessionId, flushLayoutSync, setRecFx });
        await present(recs, 0);
      } catch (err) {
        setState({ step: "error", recs: [], index: 0, error: err.message });
      }
    })();
    return () => clearTimeout(t);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const close = () => {
    setHighlightIsbns([]);
    onDone();
  };

  const { step, recs, index, view } = state;
  const reasonShown = view === "reason";
  // 理由は詳細の下に出るので、出したらそこまでスクロールする
  useEffect(() => {
    if (reasonShown) reasonRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  }, [reasonShown, index]);
  const showReason = async () => {
    setState(st => ({ ...st, view: "reason" }));
    try { await markReasonShown(recs[index].id); } catch (err) { console.error(err); }
  };
  const rec = recs[index];
  return (
    <>
      {seeds && <SeedFlight />}
      {step === "card" && rec && (
        <Modal>
          <div style={s.label}>おすすめ {index + 1} / {recs.length}</div>
          <div style={s.bookRow}>
            <BookCover isbn={rec.isbn} cover={rec.cover} title={rec.title} style={s.cover} emptyStyle={s.coverNone} chars={10} />
            <div>
              <div style={s.title}>『{rec.title}』</div>
              {rec.authors?.length > 0 && <div style={s.meta}>{rec.authors.filter(Boolean).join("、")}</div>}
            </div>
          </div>
          <BookDetail rec={rec} />
          {view === "detail" && (
            <>
              <div style={s.survey}>
                アンケート（<b>理由を見る前</b>）に、この本について回答してください。<br />
                回答が終わったら「理由を見る」を押してください。
              </div>
              <div style={s.actions}>
                <button style={s.primary} onClick={showReason}>回答したので、理由を見る</button>
              </div>
            </>
          )}
          {reasonShown && (
            <>
              <div style={s.head} ref={reasonRef}>理由</div>
              {rec.favorite_note && <div style={s.favorite}>{rec.favorite_note}</div>}
              <div style={s.reason}>{rec.reason_text}</div>
              {rec.link_type === "content" && rec.evidence_text && (
                <>
                  <div style={s.head}>内容紹介より</div>
                  <div style={s.evidence}>…{rec.evidence_text}…</div>
                </>
              )}
              {/* 理由とは別の欄（4.4.6）: どちらもサーバーが記録と書誌から作る */}
              {rec.role_note && (
                <>
                  <div style={s.head}>この本の位置づけ</div>
                  <div style={s.note}>{rec.role_note}</div>
                </>
              )}
              {rec.search_note && (
                <>
                  <div style={s.head}>どうやって見つけたか</div>
                  <div style={s.note}>{rec.search_note}</div>
                </>
              )}
              <div style={s.meta}>
                『{titleOf(rec.anchor_isbn) || "起点の本"}』の右隣に置きました。「未読」の本として入っています。
              </div>
            </>
          )}
          {reasonShown && FEATURES.researchLinks && (
            <a style={s.research} href={`/research/recommendations?rec=${rec.id}`} target="_blank" rel="noopener noreferrer">
              この推薦のロジックを見る（研究者用）↗
            </a>
          )}
          {reasonShown && (
            <div style={s.survey}>
              理由を読んだうえで、アンケート（<b>理由を見たあと</b>）に回答してください。<br />
              回答が終わったら「閉じる」を押してください。
            </div>
          )}
          {reasonShown && (
            <div style={s.actions}>
              <button style={s.primary} onClick={() => present(recs, index + 1)}>
                閉じる
              </button>
            </div>
          )}
        </Modal>
      )}
      {(step === "end" || step === "error") && (
        <Modal>
          <div style={s.title}>{recs.length ? "おすすめは以上です" : "今回は、おすすめできる本が見つかりませんでした"}</div>
          {step === "error" && <div style={s.error}>推薦を作れませんでした（{state.error}）</div>}
          <div style={s.meta}>アンケートに進んでください。</div>
          <div style={s.actions}>
            <button style={s.primary} onClick={close}>閉じる</button>
          </div>
        </Modal>
      )}
    </>
  );
}

// 理由の前に見せる本の詳細（書誌と内容紹介。どれもなければ出さない）
function BookDetail({ rec }) {
  const year = (rec.pub_date || "").slice(0, 4);
  const others = (rec.contributors || []).map(c => `${c.name}（${ROLE[c.role] || c.role}）`);
  const rows = [
    ["出版者", rec.publisher],
    ["出版年", year && `${year}年`],
    ["ページ数", rec.pages && `${rec.pages}ページ`],
    ["シリーズ", rec.series && `${rec.series.title}${rec.series.ordinal ? `（${rec.series.ordinal}）` : ""}`],
    ["訳者など", others.length > 0 && others.join("、")],
    ["件名", rec.subjects?.length > 0 && rec.subjects.join("、")],
  ].filter(([, v]) => v);
  return (
    <>
      <div style={s.head}>詳細</div>
      {rows.length > 0 && (
        <dl style={s.dl}>
          {rows.map(([k, v]) => (
            <div key={k} style={s.dlRow}><dt style={s.dt}>{k}</dt><dd style={s.dd}>{v}</dd></div>
          ))}
        </dl>
      )}
      <div style={s.head}>内容紹介</div>
      <div style={s.description}>{rec.description || "内容紹介はありません。"}</div>
    </>
  );
}

const ROLE = { translator: "訳", editor: "編", illustrator: "絵", supervisor: "監修" };

function Modal({ children }) {
  return (
    <div style={s.overlay} data-no-marquee>
      <div style={s.card} role="dialog" aria-label="おすすめ">{children}</div>
    </div>
  );
}

// 右側（閉じた対話パネルのあたり）から、本棚へ種が飛んでいく演出
function SeedFlight() {
  const refs = useRef([]);
  useEffect(() => {
    const w = window.innerWidth, h = window.innerHeight;
    refs.current.forEach((el, i) => {
      if (!el) return;
      const sx = w - 120 - Math.random() * 80, sy = h * (0.35 + Math.random() * 0.3);
      const ex = w * (0.12 + Math.random() * 0.5), ey = h * (0.25 + Math.random() * 0.5);
      const mx = (sx + ex) / 2, my = Math.min(sy, ey) - 120 - Math.random() * 80;   // 弧を描いて飛ぶ
      el.animate([
        { transform: `translate(${sx}px, ${sy}px) rotate(0deg) scale(0.6)`, opacity: 0 },
        { transform: `translate(${mx}px, ${my}px) rotate(200deg) scale(1)`, opacity: 1, offset: 0.5 },
        { transform: `translate(${ex}px, ${ey}px) rotate(360deg) scale(0.8)`, opacity: 0 },
      ], { duration: SEED_MS, delay: i * 70, easing: "ease-in-out", fill: "forwards" });
    });
  }, []);
  return (
    <div style={s.seedLayer} aria-hidden="true">
      {Array.from({ length: SEEDS }, (_, i) => (
        <span key={i} ref={el => { refs.current[i] = el; }} style={s.seed} />
      ))}
    </div>
  );
}

const s = {
  overlay: {
    position: "fixed", inset: 0, zIndex: 3000, background: "rgba(30,20,10,0.22)",
    display: "flex", alignItems: "center", justifyContent: "center", padding: 16,
  },
  card: {
    position: "relative", width: "min(440px, 100%)", boxSizing: "border-box", padding: "22px 22px 18px",
    maxHeight: "calc(100vh - 32px)", overflowY: "auto",
    borderRadius: 16, background: "#fffdf7", boxShadow: "0 18px 40px rgba(60,40,10,0.25)", color: "#2a1f0e",
  },
  label: { fontSize: 11.5, fontWeight: 700, color: "#7a9a5a", marginBottom: 6 },
  title: { fontSize: 16, fontWeight: 700, lineHeight: 1.45 },
  head: { fontSize: 11.5, fontWeight: 700, color: "#8a7a5a", marginTop: 14 },
  bookRow: { display: "flex", gap: 14, alignItems: "flex-start", margin: "6px 0 4px" },
  cover: { width: 72, height: 104, objectFit: "cover", borderRadius: 4, boxShadow: "0 2px 6px rgba(0,0,0,0.2)", flexShrink: 0 },
  coverNone: { display: "flex", alignItems: "center", justifyContent: "center", padding: 6, fontSize: 11,
               background: "#e8e0cc", color: "#6b5a3e", textAlign: "center" },
  reason: { fontSize: 14, lineHeight: 1.7, marginTop: 4, padding: "10px 12px", borderRadius: 10, background: "#f4efe2" },
  // 好きな順の本をもとにした推薦の一文（サーバーが本人の確かめた順位から作る）
  favorite: { fontSize: 13, lineHeight: 1.6, marginTop: 4, color: "#8a6a20", fontWeight: 700 },
  note: { fontSize: 13, lineHeight: 1.6, marginTop: 4, color: "#5a4a30" },
  evidence: {
    fontSize: 13, lineHeight: 1.7, marginTop: 4, padding: "8px 12px", borderLeft: "3px solid #c9b98a",
    color: "#5a4a32", background: "#faf6ea",
  },
  meta: { fontSize: 12, color: "#8a7a5a", marginTop: 10, lineHeight: 1.6 },
  dl: { margin: "4px 0 0", fontSize: 12.5, lineHeight: 1.6 },
  dlRow: { display: "flex", gap: 10 },
  dt: { flex: "0 0 64px", color: "#8a7a5a" },
  dd: { margin: 0, flex: 1 },
  description: {
    fontSize: 13, lineHeight: 1.7, marginTop: 4, padding: "8px 12px", borderRadius: 10, background: "#faf6ea",
    maxHeight: 180, overflowY: "auto", whiteSpace: "pre-wrap",
  },
  survey: {
    fontSize: 13, lineHeight: 1.7, marginTop: 14, padding: "10px 12px", borderRadius: 10,
    background: "#eef4e6", border: "1px solid #b9cf9c", color: "#3d5a24",
  },
  error: { fontSize: 12, color: "#b3261e", marginTop: 8 },
  research: { display: "inline-block", marginTop: 10, fontSize: 11.5, color: "#8a7a5a" },
  actions: { display: "flex", justifyContent: "flex-end", marginTop: 16 },
  primary: {
    padding: "9px 18px", borderRadius: 999, border: "none", background: "#c9a84c", color: "#fff",
    fontWeight: 700, fontSize: 13, cursor: "pointer",
  },
  seedLayer: { position: "fixed", inset: 0, zIndex: 2500, pointerEvents: "none" },
  seed: {
    position: "absolute", left: 0, top: 0, width: 12, height: 8, borderRadius: "50% 50% 50% 50% / 60% 60% 40% 40%",
    background: "radial-gradient(circle at 35% 35%, #c9b26a, #7a5a2a)", opacity: 0,
    boxShadow: "0 1px 3px rgba(60,40,10,0.35)",
  },
};
