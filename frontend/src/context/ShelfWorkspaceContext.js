// 育つ本棚（Home）の本棚・右パネル（本の詳細／対話）で共有する状態。
//
//   - どの本を選んでいるか（focusIsbn）     → 右パネルの本の詳細
//   - どの本を強調するか                     → 対話で話題にした本・意味づけの候補を本棚で光らせる
//   - 冊数などの育ち具合（growth）           → 見出しの冊数
//   - 本棚の大きさ（shelfWidthPct）          → 棚の設定
//   - 並べ替えの即時保存・進行中の対話のID  → 対話の開始時と、対話中の移動の記録
//
// これらをどれか一つのコンポーネントに持たせると、他から触れなくなる。
import { createContext, useContext, useCallback, useEffect, useMemo, useRef, useState } from "react";

const API = "http://localhost:8000";

export const ShelfWorkspaceContext = createContext(null);

export function useShelfWorkspace() {
  const ctx = useContext(ShelfWorkspaceContext);
  if (!ctx) throw new Error("ShelfWorkspaceProvider の外で useShelfWorkspace が呼ばれました");
  return ctx;
}

// つながりの種類。意味づけは持ち主が付けたものなので最初から出し、
// 分類・年代は広く当たりやすいので、最初は消しておく（凡例で切り替えられる）。
const CONCEPT_COLORS = ["#ff9d3d", "#e8577e", "#a26be0", "#d9c43a"];
const KIND_STYLE = {
  keywords: { label: "概要のキーワード", color: "#2bb3a6", on: true },
  author:   { label: "同じ著者", color: "#4a9ae8", on: true },
  year:     { label: "近い年代", color: "#c79a5b", on: false },
  ndc:      { label: "同じ分類", color: "#6cc070", on: false },
};

function buildConnections(data, prev) {
  // 同じ本を開き直したときは、凡例のオン・オフをそのまま残す
  const wasOn = {};
  (prev?.kinds || []).forEach(k => { wasOn[k.key] = k.on; });
  const kinds = [];
  (data.concepts || []).forEach((c, i) => {
    kinds.push({
      key: `concept:${c.concept_id}`, label: `「${c.text}」`, color: CONCEPT_COLORS[i % CONCEPT_COLORS.length],
      on: true, concept: true,
      items: (c.books || []).map(b => ({ isbn: b.isbn, note: `意味づけ「${c.text}」` })),
    });
  });
  const add = (key, items) => kinds.push({ key, ...KIND_STYLE[key], items });
  add("keywords", (data.shared_keywords || []).map(b => ({ isbn: b.isbn, note: `キーワード: ${b.keywords.join("・")}` })));
  add("author", (data.same_author || []).map(b => ({ isbn: b.isbn, note: `同じ著者: ${(b.authors || []).join("・")}` })));
  add("year", (data.close_year || []).map(b => ({
    isbn: b.isbn, note: `${b.year}年${b.diff ? `（${b.diff}年差）` : "（同じ年）"}`,
  })));
  add("ndc", (data.same_ndc || []).filter(b => b.level >= 2).map(b => ({ isbn: b.isbn, note: `分類 ${b.ndc}` })));
  kinds.forEach(k => { if (data.isbn === prev?.isbn && k.key in wasOn) k.on = wasOn[k.key]; });
  return { isbn: data.isbn, title: data.title, year: data.year, kinds: kinds.filter(k => k.items.length || k.concept) };
}

export function ShelfWorkspaceProvider({ children }) {
  // 1冊タップで右パネルに詳細を出す本
  const [focusIsbn, setFocusIsbn] = useState(null);

  // 対話で話題にした本（オレンジの破線で光らせる）
  const [highlightIsbns, setHighlightIsbns] = useState([]);

  // 対話の「本棚で選んで話す」: active のあいだ、本を押すと選ぶ（詳細は開かない）。isbns は選んだ順
  const [talkPick, setTalkPick] = useState({ active: false, isbns: [] });
  const setTalkPickActive = useCallback((active) => setTalkPick(p => (
    p.active === active ? p : { active, isbns: active ? p.isbns : [] })), []);
  const toggleTalkPick = useCallback((isbn) => setTalkPick(p => (
    { ...p, isbns: p.isbns.includes(isbn) ? p.isbns.filter(i => i !== isbn) : [...p.isbns, isbn] })), []);
  const clearTalkPick = useCallback(() => setTalkPick(p => ({ ...p, isbns: [] })), []);

  // 意味づけ単位の強調（対話の「本棚に反映しますか？」で項目にマウスを乗せたとき）。
  // { [key]: { color, isbns } }。今はキー "hover" だけを使う。
  const [conceptHighlights, setConceptHighlights] = useState({});
  const setConceptHighlight = useCallback((entry) => {
    setConceptHighlights(prev => {
      if (!entry) {
        if (!("hover" in prev)) return prev;
        const next = { ...prev };
        delete next.hover;
        return next;
      }
      return { ...prev, hover: entry };
    });
  }, []);

  // 「つながりを棚で見る」: 1冊を中心に、知識グラフ上でつながる本を棚の上に線で示す。
  // { isbn, title, kinds: [{key, label, color, on, items: [{isbn, note}]}] } または null。
  // 作るのは本の詳細パネル、描くのは GridShelfView。
  const [connections, setConnections] = useState(null);
  const connectionsReqRef = useRef(0);
  const showConnections = useCallback(async (isbn) => {
    const req = ++connectionsReqRef.current;
    try {
      const res = await fetch(`${API}/knowledge_graph/book/${isbn}/related`);
      if (!res.ok) throw new Error(`つながりを読み込めませんでした（${res.status}）`);
      const data = await res.json();
      if (req !== connectionsReqRef.current) return; // 途中で別の本に切り替わった
      setConnections(prev => buildConnections(data, prev));
    } catch (err) {
      console.error(err);
      if (req === connectionsReqRef.current) setConnections(null);
    }
  }, []);
  const clearConnections = useCallback(() => { connectionsReqRef.current++; setConnections(null); }, []);
  const toggleConnectionKind = useCallback((key) => {
    setConnections(prev => prev && {
      ...prev,
      kinds: prev.kinds.map(k => (k.key === key ? { ...k, on: !k.on } : k)),
    });
  }, []);

  // おすすめの本を探している途中と、加わった直後の演出。作るのは対話パネル、描くのは GridShelfView。
  //   探し中: { id, phase: "seeking", pct, next, label, basisIsbns }
  //   加わる: { id, phase: "growing", basisIsbns, newIsbn }（根拠の本から芽が伸びて、新しい本が育つ）
  // おすすめは1冊ずつ置くので、同時に1つだけ持つ。
  const [recFx, setRecFx] = useState(null);

  // 冊数など（/knowledge_graph/growth）
  const [growth, setGrowth] = useState({ level: 0 });
  const refreshGrowth = useCallback(async () => {
    try {
      const res = await fetch(`${API}/knowledge_graph/growth`);
      if (!res.ok) return;
      setGrowth(await res.json());
    } catch (err) {
      console.error("育成度の取得に失敗しました", err);
    }
  }, []);
  useEffect(() => { refreshGrowth(); }, [refreshGrowth]);

  // 画面幅に対する本棚の割合（棚の設定の「本棚サイズの調整」、30〜50）
  const [shelfWidthPct, setShelfWidthPct] = useState(40);
  // グリッドの本棚の大きさ（使える幅に対する割合、50〜100）。本棚の上の「大きさ」で変える。
  // 表紙の大きさは幅に合わせて変わる。ブラウザに覚えさせる（読めなければ100%）
  const [gridSizePct, setGridSizePctState] = useState(() => {
    try {
      const v = Number(window.localStorage.getItem("gridSizePct"));
      return v >= 50 && v <= 100 ? v : 100;
    } catch {
      return 100;
    }
  });
  const setGridSizePct = useCallback((v) => {
    setGridSizePctState(v);
    try { window.localStorage.setItem("gridSizePct", String(v)); } catch { /* 保存できなくても動く */ }
  }, []);

  // ── 並べ替えの即時保存 ──
  // 本棚は並べ替えを10秒待ってからまとめて保存する。対話を始めるときは
  // その待ちを飛ばして今すぐ保存し、知識グラフに最新の並びを反映させてから
  // LLMに読ませる必要がある。SpineShelfView が保存関数をここに登録する。
  const flushLayoutSyncRef = useRef(null);
  const flushLayoutSync = useCallback(async () => {
    if (flushLayoutSyncRef.current) await flushLayoutSyncRef.current();
  }, []);

  // 対話パネルで進行中の対話のID（なければ null）。並べ替えの保存に添えて送り、
  // 対話中の移動だけを移動履歴として残す（対話の外の移動は履歴に残さない）。
  // 保存処理は描画と無関係に読むので、state ではなく ref で持つ。
  const dialogueSessionIdRef = useRef(null);

  const value = useMemo(() => ({
    focusIsbn, setFocusIsbn,
    highlightIsbns, setHighlightIsbns,
    talkPick, setTalkPickActive, toggleTalkPick, clearTalkPick,
    conceptHighlights, setConceptHighlight,
    connections, showConnections, clearConnections, toggleConnectionKind,
    recFx, setRecFx,
    growth, refreshGrowth,
    shelfWidthPct, setShelfWidthPct,
    gridSizePct, setGridSizePct,
    flushLayoutSyncRef, flushLayoutSync, dialogueSessionIdRef,
  }), [
    focusIsbn, highlightIsbns, conceptHighlights, setConceptHighlight,
    talkPick, setTalkPickActive, toggleTalkPick, clearTalkPick,
    connections, showConnections, clearConnections, toggleConnectionKind, recFx,
    growth, refreshGrowth, shelfWidthPct, gridSizePct, setGridSizePct, flushLayoutSync,
  ]);

  return (
    <ShelfWorkspaceContext.Provider value={value}>
      {children}
    </ShelfWorkspaceContext.Provider>
  );
}
