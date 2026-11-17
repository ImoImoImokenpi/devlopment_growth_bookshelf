// 育つ本棚の「グリッドの本棚」。格子状のマスに1冊ずつ表紙を置き、どのマスへも自由に動かせる。
//
//   - 本をドラッグして空いたマスに落とすと移動、ほかの本のマスに落とすとその本を押しのけて入る
//   - 下のゴミ箱に落とすと本棚から外す
//   - 動かした・外した直後は、画面の下に「元に戻す」が出る（外すのは、それが消えてから本当に外す）
//   - 並べ替えは自動で保存する。保存待ち・保存したかは本棚の上に小さく出す
//   - クリックすると右パネルに本の詳細。詳細の「つながりを棚で見る」で、知識グラフ上で
//     つながる本（同じ意味づけ・概要のキーワード・同じ著者・近い年代・同じ分類）へ線を引く
//   - 本のない所からマウスでなぞると、囲んだ本をまとめて選べる（Shift/Ctrl/⌘ を押しながらなぞると足していく）。
//     Shift/Ctrl/⌘ を押しながらクリックでも1冊ずつ選べる。選べるのは1つの段の中だけ。選んだ本はまとめて動かせる。
//     選んだ本のどれかをドラッグすると、落としたマスから読む順のひと続きで入れる（置き方は placeGroup）。
//     選んだ本は、まとめて外すこともできる
//   - いちばん下には常に空いた行を1つ出しておき、そこへ置けば行が増える
//
// 保存の形は背表紙の本棚（SpineShelfView.js、今は使っていないが残してある）と同じ ShelfLayout:
//   行 = shelf_index、列 = order_index、x_pos = 列を本棚の幅に割り付けた値。
// 知識グラフの「隣」（SHELF_NEXT）は、同じ行で隣り合うマスの本どうし
// （backend/graph/main_kg/neo4j_crud.py、SHELF_MODE="grid" のとき）。
// 1行のマス数は持ち主ごとに変えられる（本棚の上の「1行の冊数」。保存先は ShelfDesign.grid_cols）。
// 寸法は backend/utils/shelf_geometry.py の GRID_COLS・GRID_MIN_COLS・GRID_MAX_COLS・grid_x と合わせること。
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { REC_PROGRESS_CSS, SEEK_GREEN, SeekRing, useCreepingPct } from "./recommend/RecProgress";
import { useNavigate } from "react-router-dom";
import { MyBookshelfContext } from "../context/MyBookshelfContext";
import { MyHandContext } from "../context/MyHandContext";
import { useShelfWorkspace } from "../context/ShelfWorkspaceContext";
import ShelfSizeAdjuster from "./ShelfSizeAdjuster";
import { FEATURES } from "../config/features";
import ProvisionalCard, {
  MoveHint, PROVISIONAL_BADGE, PROVISIONAL_TILE,
  fetchPendingRecommendations, respondRecommendation,
} from "./recommend/Provisional";

const API = "http://localhost:8000";
export const GRID_COLS = 8;               // 1行のマス数の既定値
const GRID_MIN_COLS = 4;
const GRID_MAX_COLS = 12;
const INNER_X = (400 - 40) / 1.2;         // 本棚の幅（x_pos の単位）
const SYNC_DELAY_MS = 10_000;            // 並べ替えは少し待ってからまとめて保存する（背表紙の本棚と同じ）
const ARRIVAL_GLOW_MS = 6_000;            // 新しく加わった本を光らせておく時間
const UNDO_MS = 10_000;                   // 動かした・外したあと「元に戻す」を出しておく時間

const PALETTES = [
  { bg: "#1a1a2e", text: "#e8d5a3" }, { bg: "#2d1b33", text: "#f0e6d3" },
  { bg: "#0d2137", text: "#cce5f0" }, { bg: "#1e3a2f", text: "#d4edd8" },
  { bg: "#3b1f0e", text: "#f5dfc5" }, { bg: "#1f2d3d", text: "#d8e4ec" },
  { bg: "#3d1f1f", text: "#f5d5d5" }, { bg: "#f5f0e8", text: "#2a2018" },
];
const RECOMMENDED = { badge: "#b8923a" };

function hashCode(str) {
  let h = 0;
  for (let i = 0; i < str.length; i++) h = (Math.imul(31, h) + str.charCodeAt(i)) | 0;
  return Math.abs(h);
}
const gridX = (col, cols) => Math.round(col * INNER_X / cols * 100) / 100;
const key = (row, col) => `${row}:${col}`;

// 保存されている位置をマスに割り当てる。範囲外・重なりがあれば次の空きマスへ（表示上の保険）
function assignCells(books, cols) {
  const taken = new Set();
  const placed = {};
  const sorted = [...books].sort((a, b) =>
    (a.shelf_index ?? 0) - (b.shelf_index ?? 0) || (a.order_index ?? 0) - (b.order_index ?? 0));
  sorted.forEach(b => {
    let row = Math.max(0, b.shelf_index ?? 0);
    let col = b.order_index ?? 0;
    if (col < 0 || col >= cols) col = 0;
    while (taken.has(key(row, col))) {
      col += 1;
      if (col >= cols) { col = 0; row += 1; }
    }
    taken.add(key(row, col));
    placed[b.id] = { row, col };
  });
  return placed;
}

// 本 id の並び ids を、(row, col) から読む順のひと続きで入れた並びを返す（元の cells は変えない）。
// 1冊でも何冊でも同じ決まりで、変わるのは落とした行だけ（あふれたときは、そのすぐ下に新しい行を足す）。
//   1. 動かす本を元のマスから抜く（元のマスも空きとして使える）
//   2. 落とした行に、入れる冊数ぶんの空きがあれば:
//      落としたマスに近い空きから順に使う。右の空きを使うときは間の本を右へ、
//      左の空きを使うときは間の本を左へ1マスずつずらす（ずれる本が少ないほうを先に使う）。
//      ほかの行は動かない
//   3. 空きが足りなければ: その行の本を左から詰めて並べ、入れた本を挟み、
//      行からあふれた本（右端のほう）は、すぐ下に足した新しい行へ左から並べる。下の行はそのぶん下がる
//   4. 動かした本を全部持ち出して空になった行は詰める（落としたときだけ）
function placeGroup(cells, ids, row, col, cols, collapse = true) {
  const moving = new Set(ids.map(String));
  const next = {};
  Object.entries(cells).forEach(([id, c]) => { if (!moving.has(id)) next[id] = c; });

  // 落とした行の並び（空きは null）
  const line = Array(cols).fill(null);
  Object.entries(next).forEach(([id, c]) => { if (c.row === row && c.col < cols) line[c.col] = id; });
  const left = line.slice(0, col);
  const right = line.slice(col);
  const k = ids.length;
  const free = line.filter(x => x == null).length;

  let rowSeq;
  let overflow = [];
  if (free >= k) {
    // 近い空きから使う。右の空き j を使うとずれるのは j-col 冊、左の空き i なら col-1-i 冊
    const rightFree = right.map((x, j) => (x == null ? j : -1)).filter(j => j >= 0);           // 近い順
    const leftFree = left.map((x, i) => (x == null ? i : -1)).filter(i => i >= 0).reverse();   // 近い順
    const useRight = new Set();
    const useLeft = new Set();
    let a = 0, b = 0;
    for (let n = 0; n < k; n++) {
      const costR = a < rightFree.length ? rightFree[a] : Infinity;
      const costL = b < leftFree.length ? col - 1 - leftFree[b] : Infinity;
      if (costR <= costL) useRight.add(rightFree[a++]); else useLeft.add(leftFree[b++]);
    }
    rowSeq = [
      ...left.filter((_, i) => !useLeft.has(i)),
      ...ids.map(String),
      ...right.filter((_, j) => !useRight.has(j)),
    ];
  } else {
    const all = [...left.filter(x => x != null), ...ids.map(String), ...right.filter(x => x != null)];
    rowSeq = all.slice(0, cols);
    overflow = all.slice(cols);
  }

  const added = Math.ceil(overflow.length / cols); // 足す行の数
  const out = {};
  Object.entries(next).forEach(([id, c]) => {
    if (c.row === row) return;
    out[id] = { row: c.row > row ? c.row + added : c.row, col: c.col };
  });
  rowSeq.forEach((id, x) => { if (id != null) out[id] = { row, col: x }; });
  overflow.forEach((id, i) => { out[id] = { row: row + 1 + Math.floor(i / cols), col: i % cols }; });

  // 動かした本を全部持ち出して空になった行は詰める（下の行を1つずつ上げる）。
  // ドラッグ中の見本では詰めない（行が上がるとマウスの下のマスが変わって、見本がちらつくため）
  if (!collapse) return out;
  const shift = (r) => (r > row ? r + added : r);
  const used = new Set(Object.values(out).map(c => c.row));
  const emptied = [...new Set(ids.map(id => cells[id]).filter(Boolean).map(c => shift(c.row)))]
    .filter(r => !used.has(r))
    .sort((x, y) => y - x);
  emptied.forEach(r => Object.values(out).forEach(c => { if (c.row > r) c.row -= 1; }));
  return out;
}

// 読む順（上の行から、左から）に並べる
const readingOrder = (cells) => (a, b) =>
  (cells[a].row - cells[b].row) || (cells[a].col - cells[b].col);

export default function GridShelfView() {
  const { myBookshelf, fetchBookshelf, removeBook, period } = useContext(MyBookshelfContext);
  const {
    focusIsbn, setFocusIsbn,
    highlightIsbns, conceptHighlights,
    connections, toggleConnectionKind, clearConnections,
    flushLayoutSyncRef, dialogueSessionIdRef, recFx,
    gridSizePct, setGridSizePct,
  } = useShelfWorkspace();
  const shelfRef = useRef(null);

  // ── 推薦の仮置き（recommend/Provisional.js・routers/recommendations.py） ──
  // 半透明の本を選ぶと理由のカードを出す。「別の場所に置く」を選んだら、ドラッグで置いてもらう
  const [pendingRecs, setPendingRecs] = useState({});   // { recommendation_id: 推薦（理由つき） }
  const [openRecBook, setOpenRecBook] = useState(null);  // 理由を出している仮置きの本
  const [moveRecBook, setMoveRecBook] = useState(null);  // 「別の場所に置く」を選んだ本
  const [reopenRecId, setReopenRecId] = useState(null);  // 別の場所に置いた推薦（もう一度カードを出す）
  const hasProvisional = useMemo(
    () => (myBookshelf?.shelves || []).some(sh => (sh.books || []).some(b => b.provisional)),
    [myBookshelf]
  );
  useEffect(() => {
    if (!hasProvisional) { setPendingRecs({}); return undefined; }
    let alive = true;
    fetchPendingRecommendations().then(p => { if (alive) setPendingRecs(p); });
    return () => { alive = false; };
  }, [myBookshelf, hasProvisional]);
  // つながりの表示中にマウスを乗せている本（その本への線を太くし、理由を横に出す）
  const [hoverIsbn, setHoverIsbn] = useState(null);
  useEffect(() => { if (!connections) setHoverIsbn(null); }, [connections]);

  const books = useMemo(
    () => (myBookshelf?.shelves || []).flatMap(s => s.books || []),
    [myBookshelf]
  );
  // 別の場所に置いた仮置きの本は、まだ本棚の本ではない。置いた場所でもう一度カードを出し、棚に加えるかをたずねる
  useEffect(() => {
    if (!reopenRecId) return undefined;
    const b = books.find(x => x.provisional && x.recommendation_id === reopenRecId);
    if (!b) return undefined;
    let alive = true;
    fetchPendingRecommendations().then(p => {
      if (!alive) return;
      setPendingRecs(p);
      setMoveRecBook(null);
      setOpenRecBook(b);
      setReopenRecId(null);
    });
    return () => { alive = false; };
  }, [reopenRecId, books]);
  const cols = myBookshelf?.grid_cols || GRID_COLS;
  const [changingCols, setChangingCols] = useState(false);

  // 画面上の位置 { [ShelfLayoutの行id]: {row, col} }。同じ本が2冊あっても行idで区別する
  const [cells, setCells] = useState({});
  const [deletedIds, setDeletedIds] = useState(new Set());
  const [dragId, setDragId] = useState(null);
  const [overCell, setOverCell] = useState(null);
  const [overTrash, setOverTrash] = useState(false);
  // まとめて動かすために選んだ本（ShelfLayoutの行id）。「まとめて選ぶ」がオンならクリックで選ぶ
  const [selectedIds, setSelectedIds] = useState(new Set());
  // なぞって選んでいる範囲（本棚の外枠 wrap からの位置）。{ x, y, w, h } または null
  const [marquee, setMarquee] = useState(null);
  const wrapRef = useRef(null);

  // 画面を開いてから本棚に現れた本（行id）。しばらく光らせて、どこに加わったかを見せる
  const seenIdsRef = useRef(null);
  const [arrivedIds, setArrivedIds] = useState(new Set());
  const arrivalTimersRef = useRef([]);
  const syncTimerRef = useRef(null);
  const pendingLayoutRef = useRef(null);
  const movedIsbnsRef = useRef(new Set());

  useEffect(() => { fetchBookshelf(); }, [fetchBookshelf]);
  useEffect(() => { setDeletedIds(new Set()); seenIdsRef.current = null; }, [period]);
  useEffect(() => {
    const ids = books.map(b => b.id);
    if (seenIdsRef.current === null) {
      // 最初の読み込みで並んでいた本は光らせない
      if (books.length) seenIdsRef.current = new Set(ids);
      return;
    }
    const fresh = ids.filter(id => !seenIdsRef.current.has(id));
    ids.forEach(id => seenIdsRef.current.add(id));
    if (!fresh.length) return;
    setArrivedIds(prev => new Set([...prev, ...fresh]));
    // 取り直しが続いても消し忘れないよう、タイマーは画面を閉じるときにだけ止める
    arrivalTimersRef.current.push(setTimeout(() => {
      setArrivedIds(prev => new Set([...prev].filter(id => !fresh.includes(id))));
    }, ARRIVAL_GLOW_MS));
  }, [books]);
  useEffect(() => () => arrivalTimersRef.current.forEach(clearTimeout), []);
  useEffect(() => { setCells(assignCells(books, cols)); }, [books, cols]);
  // 本棚を取り直したら、もう本棚にない本は選択から外す
  useEffect(() => {
    const ids = new Set(books.map(b => b.id));
    setSelectedIds(prev => {
      const kept = [...prev].filter(id => ids.has(id));
      return kept.length === prev.size ? prev : new Set(kept);
    });
  }, [books]);
  // Esc で選択をやめる
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape") setSelectedIds(new Set()); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  useEffect(() => () => { if (syncTimerRef.current) clearTimeout(syncTimerRef.current); }, []);

  const dragGroup = useMemo(() => {
    if (dragId == null || !cells[dragId]) return [];
    if (!selectedIds.has(dragId) || selectedIds.size < 2) return [dragId];
    return [...selectedIds].filter(id => cells[id]).sort(readingOrder(cells));
  }, [dragId, selectedIds, cells]);

  // ドラッグ中は、落としたらどう押しのけるかを先に見せる
  const shownCells = useMemo(() => {
    if (!dragGroup.length || overCell == null) return cells;
    const [r, c] = overCell.split(":").map(Number);
    return placeGroup(cells, dragGroup, r, c, cols, false);
  }, [cells, dragGroup, overCell, cols]);

  const visibleBooks = useMemo(
    () => books.filter(b => !deletedIds.has(b.id) && cells[b.id]),
    [books, deletedIds, cells]
  );
  const byCell = useMemo(() => {
    const m = {};
    visibleBooks.forEach(b => {
      const c = shownCells[b.id];
      if (c) m[key(c.row, c.col)] = b;
    });
    return m;
  }, [visibleBooks, shownCells]);
  // 本のある最後の行の下に、空いた行を1つ足しておく
  const rowCount = useMemo(
    () => Math.max(2, visibleBooks.reduce((m, b) => Math.max(m, ((shownCells[b.id] || cells[b.id]).row) + 1), 0) + 1),
    [visibleBooks, shownCells, cells]
  );

  // ── 保存 ──
  // 並べ替えの保存の状態（本棚の上に出す）: null | "pending" | "saving" | "saved" | "error"
  const [saveState, setSaveState] = useState(null);
  const savedTimerRef = useRef(null);
  const handleSyncLayout = useCallback(async (layoutData) => {
    const movedIsbns = [...movedIsbnsRef.current];
    movedIsbnsRef.current = new Set();
    pendingLayoutRef.current = null;
    setSaveState("saving");
    try {
      const res = await fetch(`${API}/bookshelf/sync-layout?period=${period}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          layout: layoutData,
          moved_isbns: movedIsbns,
          dialogue_session_id: dialogueSessionIdRef.current,
        }),
      });
      // 仮置きの本を別の場所に置いた → 場所が記録された（まだ仮置きのまま）。本棚を取り直し、カードをもう一度出す
      const saved = await res.json().catch(() => ({}));
      if (saved.moved_recommendations?.length) {
        setReopenRecId(saved.moved_recommendations[0]);
        fetchBookshelf();
      }
      setSaveState("saved");
      clearTimeout(savedTimerRef.current);
      savedTimerRef.current = setTimeout(() => setSaveState(st => (st === "saved" ? null : st)), 4000);
    } catch (err) {
      console.error("Sync failed", err);
      setSaveState("error");
    }
  }, [period, dialogueSessionIdRef, fetchBookshelf]);
  useEffect(() => () => clearTimeout(savedTimerRef.current), []);

  // 対話の開始時などに、待ち中の並べ替えを今すぐ保存する
  useEffect(() => {
    flushLayoutSyncRef.current = async () => {
      if (!syncTimerRef.current) return;
      clearTimeout(syncTimerRef.current);
      syncTimerRef.current = null;
      if (pendingLayoutRef.current) await handleSyncLayout(pendingLayoutRef.current);
    };
    return () => { flushLayoutSyncRef.current = null; };
  }, [flushLayoutSyncRef, handleSyncLayout]);

  const scheduleSync = (nextCells) => {
    const layout = books
      .filter(b => !deletedIds.has(b.id) && nextCells[b.id])
      .map(b => ({
        id: b.id, isbn: b.isbn,
        shelf_index: nextCells[b.id].row,
        order_index: nextCells[b.id].col,
        x_pos: gridX(nextCells[b.id].col, cols),
      }));
    pendingLayoutRef.current = layout;
    setSaveState("pending");
    if (syncTimerRef.current) clearTimeout(syncTimerRef.current);
    syncTimerRef.current = setTimeout(() => {
      syncTimerRef.current = null;
      handleSyncLayout(layout);
    }, SYNC_DELAY_MS);
  };

  // ── 1行の冊数 ──
  // 減らすときは、なくなる右端の列に本がないか確かめる。本があれば、下の行へ
  // 折り返してよいかを持ち主に聞き、よいと言われたときだけ減らす。
  const changeCols = async (nextCols) => {
    if (changingCols || nextCols < GRID_MIN_COLS || nextCols > GRID_MAX_COLS) return;
    let allowWrap = false;
    if (nextCols < cols) {
      const inRemoved = visibleBooks.filter(b => cells[b.id] && cells[b.id].col >= nextCols);
      if (inRemoved.length) {
        const names = inRemoved.slice(0, 5).map(b => `『${b.title}』`).join("、");
        const more = inRemoved.length > 5 ? ` ほか${inRemoved.length - 5}冊` : "";
        const ok = window.confirm(
          `右端の列に本が${inRemoved.length}冊あります（${names}${more}）。\n` +
          `1行を${nextCols}冊にすると、これらの本はすぐ下の行へ折り返します。よろしいですか？`
        );
        if (!ok) return;
        allowWrap = true;
      }
    }
    setChangingCols(true);
    try {
      if (flushLayoutSyncRef.current) await flushLayoutSyncRef.current();
      const res = await fetch(`${API}/bookshelf/grid-cols?period=${period}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cols: nextCols, allow_wrap: allowWrap }),
      });
      if (res.status === 409) {
        // 画面の表示より新しい並び（おすすめが加わった等）で、なくなる列に本があった
        window.alert("右端の列に本があるため、1行の冊数を減らせませんでした。本棚を読み込み直します。");
      }
      await fetchBookshelf();
    } catch (err) {
      console.error("1行の冊数を変えられませんでした", err);
    } finally {
      setChangingCols(false);
    }
  };

  // ── ドラッグ ──
  const endDrag = () => { setDragId(null); setOverCell(null); setOverTrash(false); };

  // 仮置きの本への答え（accept: 棚に加える / reject: いらない）
  const respondRec = async (action) => {
    const b = openRecBook;
    await respondRecommendation(b.recommendation_id, action);
    setOpenRecBook(null);
    await fetchBookshelf();
  };

  const dropOnCell = (row, col) => {
    const group = dragGroup;
    endDrag();
    if (!group.length) return;
    const from = cells[group[0]];
    if (group.length === 1 && from.row === row && from.col === col) return;
    const next = placeGroup(cells, group, row, col, cols); // ふさがっていれば押しのける
    const before = { cells, moved: new Set(movedIsbnsRef.current) };
    setCells(next);
    // 記録するのは持ち主が動かした本だけ（まとめて動かした本はすべて）
    group.forEach(id => {
      const moved = books.find(b => b.id === id);
      if (moved) movedIsbnsRef.current.add(moved.isbn);
    });
    if (moveRecBook && group.includes(moveRecBook.id)) setMoveRecBook(null);
    scheduleSync(next);
    showUndo({
      text: group.length > 1 ? `${group.length}冊を動かしました` : "本を動かしました",
      undo: () => {
        setCells(before.cells);
        movedIsbnsRef.current = before.moved;
        scheduleSync(before.cells);
      },
    });
  };

  // ── 元に戻す ──
  // 動かしたあと・外したあとに、画面の下へ出す。外すときは、これが消えてから本当に外す
  // （元に戻すなら何もしない）。次の操作をしたら、前の「外す」はその場で確定させる。
  const [undoInfo, setUndoInfo] = useState(null); // { id, text, undo, commit }
  const undoRef = useRef(null);
  const undoTimerRef = useRef(null);
  const settleUndo = useCallback(() => {
    clearTimeout(undoTimerRef.current);
    const cur = undoRef.current;
    undoRef.current = null;
    setUndoInfo(null);
    if (cur?.commit) cur.commit();
  }, []);
  const showUndo = (info) => {
    settleUndo();
    const item = { ...info, id: Date.now() };
    undoRef.current = item;
    setUndoInfo(item);
    undoTimerRef.current = setTimeout(settleUndo, UNDO_MS);
  };
  const runUndo = () => {
    clearTimeout(undoTimerRef.current);
    const cur = undoRef.current;
    undoRef.current = null;
    setUndoInfo(null);
    if (cur) cur.undo();
  };
  // 画面を離れるときは、待っている「外す」を確定させる
  useEffect(() => () => settleUndo(), [settleUndo]);

  // 本棚から外す（何冊でも）。すぐ見えなくして「元に戻す」を出し、それが消えたら本当に外す。
  // 外すと本棚を取り直すので、まだ保存していない並べ替えを先に保存する
  const removeIds = (ids) => {
    setDeletedIds(prev => new Set([...prev, ...ids]));
    setSelectedIds(new Set());
    showUndo({
      text: ids.length > 1 ? `${ids.length}冊を本棚から外しました` : "本を本棚から外しました",
      undo: () => setDeletedIds(prev => new Set([...prev].filter(id => !ids.includes(id)))),
      commit: async () => {
        if (flushLayoutSyncRef.current) await flushLayoutSyncRef.current();
        for (const id of ids) await removeBook(id);
      },
    });
  };

  const dropOnTrash = () => {
    const group = dragGroup;
    endDrag();
    if (group.length) removeIds(group);
  };

  // ── 選んだ本をまとめて扱う ──
  // 選べるのは1つの段の中だけ。別の段の本を足そうとしたら、その本から選び直す
  const toggleSelect = (id) => setSelectedIds(prev => {
    const row = cells[id]?.row;
    const sameRow = [...prev].every(x => cells[x]?.row === row);
    const next = new Set(sameRow ? prev : []);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  const clearSelection = () => setSelectedIds(new Set());

  // 本のない所から押してなぞると、囲んだ本（少しでも重なった本）を選ぶ。
  // 選べるのは、なぞり始めた段（段の外から始めたら、いちばん近い段）の本だけ。枠もその段の高さに収める。
  // 動かさずに離したら、ただのクリックとして選択を解く。
  const startMarquee = (e) => {
    if (e.button !== 0 || dragId != null) return;
    if (e.target.closest("[data-isbn], button, select, input, textarea, a, [data-no-marquee]")) return;
    const wrap = wrapRef.current;
    if (!wrap) return;
    e.preventDefault(); // 文字が選択されないように
    const x0 = e.clientX, y0 = e.clientY;
    // なぞり始めた段
    let rowEl = null;
    let best = Infinity;
    wrap.querySelectorAll("[data-row]").forEach(el => {
      const rr = el.getBoundingClientRect();
      const d = y0 < rr.top ? rr.top - y0 : y0 > rr.bottom ? y0 - rr.bottom : 0;
      if (d < best) { best = d; rowEl = el; }
    });
    if (!rowEl) return;
    const row = Number(rowEl.dataset.row);
    const additive = e.shiftKey || e.ctrlKey || e.metaKey;
    // 足していくのは、今の選択が同じ段のときだけ
    const keep = additive && [...selectedIds].every(id => cells[id]?.row === row);
    const base = keep ? new Set(selectedIds) : new Set();
    let moved = false;
    const onMove = (ev) => {
      const l = Math.min(x0, ev.clientX), r = Math.max(x0, ev.clientX);
      if (!moved && r - l < 5 && Math.abs(ev.clientY - y0) < 5) return;
      moved = true;
      const rr = rowEl.getBoundingClientRect();
      const t = rr.top, b = rr.bottom;
      const wb = wrap.getBoundingClientRect();
      setMarquee({ x: l - wb.left, y: t - wb.top, w: r - l, h: b - t });
      const next = new Set(base);
      rowEl.querySelectorAll("[data-layout-id]").forEach(el => {
        const tr = el.getBoundingClientRect();
        const id = Number(el.dataset.layoutId);
        if (tr.right > l && tr.left < r && cells[id]?.row === row) next.add(id);
      });
      setSelectedIds(next);
    };
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      setMarquee(null);
      if (!moved && !additive) setSelectedIds(new Set());
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  };
  const selectedBooks = visibleBooks.filter(b => selectedIds.has(b.id));

  const removeSelected = () => {
    if (!selectedBooks.length) return;
    removeIds(selectedBooks.map(b => b.id));
  };

  // ── つながり（本の詳細の「つながりを棚で見る」）──
  // 凡例でオンにした種類だけ、{ [isbn]: [{key, color, note}] }
  const connLinks = useMemo(() => {
    if (!connections) return null;
    const m = {};
    connections.kinds.filter(k => k.on).forEach(k => k.items.forEach(it => {
      if (it.isbn === connections.isbn) return;
      (m[it.isbn] = m[it.isbn] || []).push({ key: k.key, color: k.color, note: it.note });
    }));
    return m;
  }, [connections]);

  // 線を引くために、中心の本とつながる本の表紙の位置を測る（本棚の枠からの位置）
  const [lineGeom, setLineGeom] = useState(null);
  const [measureTick, setMeasureTick] = useState(0);
  useEffect(() => {
    const el = shelfRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => setMeasureTick(t => t + 1));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  useLayoutEffect(() => {
    const el = shelfRef.current;
    if (!connections || !connLinks || !el || dragId != null) { setLineGeom(null); return; }
    // 線の SVG は枠（左右の側板）の内側に置くので、枠の太さの分をずらす
    const box = el.getBoundingClientRect();
    const base = { left: box.left + el.clientLeft, top: box.top + el.clientTop, width: el.clientWidth, height: el.clientHeight };
    const at = (isbn) => {
      const t = el.querySelector(`[data-isbn="${isbn}"]`);
      if (!t) return null;
      const r = t.getBoundingClientRect();
      return { x: r.left - base.left + r.width / 2, y: r.top - base.top + r.height / 2 };
    };
    const center = at(connections.isbn);
    if (!center) { setLineGeom(null); return; }
    const lines = [];
    const pos = {};
    Object.entries(connLinks).forEach(([isbn, links]) => {
      const p = at(isbn);
      if (!p) return;
      pos[isbn] = p;
      links.forEach((l, i) => lines.push({ id: `${isbn}:${l.key}`, isbn, to: p, color: l.color, bend: i - (links.length - 1) / 2 }));
    });
    setLineGeom({ w: base.width, h: base.height, center, lines, pos });
  }, [connections, connLinks, shownCells, cols, visibleBooks, dragId, measureTick]);

  // ── おすすめの本が加わるときの演出 ──
  // 探し中は根拠の本をうっすら緑に光らせ、見つかったら根拠の本から新しい本へ芽（つる）を伸ばし、
  // 新しい本がその先で育つように現れる。
  const seedIsbns = useMemo(() => new Set(recFx?.basisIsbns || []), [recFx]);
  // 芽から育った本。いつもの「加わった本」の光り方の代わりに、育つ動きにする（光っている間ずっと）
  const sproutedRef = useRef(new Set());
  if (recFx?.phase === "growing" && recFx.newIsbn) sproutedRef.current.add(recFx.newIsbn);
  const [growGeom, setGrowGeom] = useState(null);
  const scrolledFxRef = useRef(null);
  useLayoutEffect(() => {
    const el = shelfRef.current;
    if (recFx?.phase !== "growing" || !el || dragId != null) { setGrowGeom(null); return; }
    const box = el.getBoundingClientRect();
    const base = { left: box.left + el.clientLeft, top: box.top + el.clientTop };
    // 育つ本は縮んだところから大きくなるので、本そのものではなく入っているマスを測る
    const at = (isbn, cell) => {
      const t = el.querySelector(`[data-isbn="${isbn}"]`);
      const r = t && (cell ? t.parentElement : t).getBoundingClientRect();
      return r ? { x: r.left - base.left + r.width / 2, y: r.top - base.top + r.height / 2, el: t } : null;
    };
    const target = at(recFx.newIsbn, true);
    if (!target) { setGrowGeom(null); return; }
    if (scrolledFxRef.current !== recFx.id) {
      scrolledFxRef.current = recFx.id;
      target.el.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    // 根拠の本が多いときは、近い本から8冊まで
    const roots = (recFx.basisIsbns || [])
      .filter(i => i !== recFx.newIsbn)
      .map(i => ({ isbn: i, p: at(i, false) }))
      .filter(r => r.p)
      .sort((a, b) => Math.hypot(a.p.x - target.x, a.p.y - target.y) - Math.hypot(b.p.x - target.x, b.p.y - target.y))
      .slice(0, 8);
    setGrowGeom({ w: el.clientWidth, h: el.clientHeight, target, roots });
  }, [recFx, shownCells, cols, visibleBooks, dragId, measureTick]);

  const tileFx = (isbn, arrived) => {
    if (sproutedRef.current.has(isbn) && (arrived || recFx?.newIsbn === isbn)) return "sprout";
    if (seedIsbns.has(isbn)) return recFx?.phase === "growing" ? "root" : "seed";
    return null;
  };

  // ── 強調（背表紙の本棚と同じ決まり）──
  // 意味づけの強調があればそれだけを光らせてほかを沈める。次に、つながりの表示中なら
  // 中心の本とつながる本を光らせてほかを沈める。どちらもなければ
  // 詳細を開いている本 → 対話で話題にした本 の順に印を付ける。
  const { marks, dimOthers } = useMemo(() => {
    const layers = Object.values(conceptHighlights || {});
    if (layers.length) {
      const m = {};
      layers.forEach(l => (l.isbns || []).forEach(i => { if (!m[i]) m[i] = { color: l.color, dashed: false, width: 3 }; }));
      return { marks: m, dimOthers: true };
    }
    if (connections && connLinks) {
      const m = { [connections.isbn]: { color: "#fff", dashed: false, width: 3, center: true } };
      Object.entries(connLinks).forEach(([i, links]) => {
        m[i] = { color: links[0].color, dashed: false, width: 3, note: links.map(l => l.note).join("\n") };
      });
      return { marks: m, dimOthers: true };
    }
    if (focusIsbn) return { marks: { [focusIsbn]: { color: "#ff9d3d", dashed: false, width: 2 } }, dimOthers: false };
    const m = {};
    (highlightIsbns || []).forEach(i => { m[i] = { color: "#ff9d3d", dashed: true, width: 3 }; });
    return { marks: m, dimOthers: false };
  }, [conceptHighlights, connections, connLinks, focusIsbn, highlightIsbns]);

  // 1行ずつ、マスの並びの下に棚板を敷く
  const rowsView = [];
  for (let row = 0; row < rowCount; row++) {
    const cellsGrid = [];
    for (let col = 0; col < cols; col++) {
      const k = key(row, col);
      const book = byCell[k];
      const isOver = overCell === k && dragId != null;
      const dragged = dragId != null ? books.find(b => b.id === dragId) : null;
      const origin = dragged && cells[dragId] && key(cells[dragId].row, cells[dragId].col) === k ? dragged : null;
      const tiles = [];
      if (book && book.id !== dragId) tiles.push({ b: book, ghost: false });
      if (origin) tiles.push({ b: origin, ghost: true });
      cellsGrid.push(
        <div
          key={k}
          style={{ ...s.cell, ...(isOver ? s.cellOver : {}) }}
          onDragOver={e => { if (dragId != null) { e.preventDefault(); if (overCell !== k) setOverCell(k); } }}
          onDrop={e => { e.preventDefault(); dropOnCell(row, col); }}
        >
          {tiles.map(({ b: tb, ghost }) => (
            <BookTile
              key={tb.id}
              book={tb}
              mark={marks[tb.isbn]}
              dimmed={dimOthers && !marks[tb.isbn]}
              dragging={ghost}
              arrived={arrivedIds.has(tb.id)}
              fx={tileFx(tb.isbn, arrivedIds.has(tb.id))}
              hidden={(ghost && tiles.length > 1) || !!recFx?.waitingIsbns?.includes(tb.isbn)}
              selected={selectedIds.has(tb.id)}
              onHover={connections ? (on) => setHoverIsbn(on ? tb.isbn : (h => (h === tb.isbn ? null : h))) : undefined}
              onClick={(e) => {
                if (tb.provisional) setOpenRecBook(tb);   // 仮置きの本は理由を出す
                else if (e.shiftKey || e.ctrlKey || e.metaKey) toggleSelect(tb.id);
                else setFocusIsbn(tb.isbn);
              }}
              onDragStart={e => {
                e.dataTransfer.effectAllowed = "move";
                e.dataTransfer.setData("text/plain", String(tb.id));
                setDragId(tb.id);
              }}
              onDragEnd={endDrag}
            />
          ))}
        </div>
      );
    }
    rowsView.push(
      <div key={`row-${row}`} style={s.row} data-row={row}>
        <div style={{ ...s.grid, gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }}>{cellsGrid}</div>
        <div style={s.board} />
      </div>
    );
  }

  return (
    <div ref={wrapRef} style={{ ...s.wrap, maxWidth: Math.min(1100, cols * 112 + 40) }} onMouseDown={startMarquee}>
      {marquee && (
        <div style={{ ...s.marquee, left: marquee.x, top: marquee.y, width: marquee.w, height: marquee.h }} />
      )}
      <style>{`
        @keyframes gridBookArrive {
          0%   { transform: scale(0.6); box-shadow: 0 0 0 0 rgba(255,190,70,0.95); }
          25%  { transform: scale(1.06); box-shadow: 0 0 0 6px rgba(255,190,70,0.75); }
          100% { transform: scale(1); box-shadow: 0 0 14px 4px rgba(255,190,70,0.55); }
        }
        @keyframes gridBookGlow {
          0%, 100% { box-shadow: 0 0 14px 4px rgba(255,190,70,0.55); }
          50%      { box-shadow: 0 0 4px 1px rgba(255,190,70,0.25); }
        }
        .grid-book-arrived {
          animation: gridBookArrive 0.7s ease-out, gridBookGlow 1.4s ease-in-out 0.7s infinite;
        }
        ${REC_PROGRESS_CSS}
        /* 探し中: 根拠の本がうっすら緑に脈打つ */
        @keyframes gridSeed {
          0%, 100% { box-shadow: 0 0 0 2px rgba(120,200,90,0.55), 0 0 8px 2px rgba(120,200,90,0.25); }
          50%      { box-shadow: 0 0 0 3px rgba(150,220,110,0.95), 0 0 18px 6px rgba(120,200,90,0.55); }
        }
        .grid-book-seed { animation: gridSeed 1.6s ease-in-out infinite; }
        /* 見つかった: 根拠の本から芽が出る瞬間に、根元が一度強く光る */
        @keyframes gridRoot {
          0%   { box-shadow: 0 0 0 3px rgba(150,220,110,1), 0 0 22px 8px rgba(120,200,90,0.7); }
          100% { box-shadow: 0 0 0 0 rgba(120,200,90,0), 0 0 0 0 rgba(120,200,90,0); }
        }
        .grid-book-root { animation: gridRoot 2.4s ease-out both; }
        /* 芽の先で、新しい本が下から育つ（つるが届くまでは見せない） */
        @keyframes gridSprout {
          0%   { transform: scale(0.05, 0.1); opacity: 0; box-shadow: 0 0 0 0 rgba(120,200,90,0.9); }
          45%  { transform: scale(0.55, 0.75); opacity: 1; }
          75%  { transform: scale(1.08); box-shadow: 0 0 0 7px rgba(140,210,100,0.55); }
          100% { transform: scale(1); box-shadow: 0 0 14px 4px rgba(255,190,70,0.55); }
        }
        .grid-book-sprout {
          transform-origin: 50% 100%;
          animation: gridSprout 1.1s cubic-bezier(.25,.8,.3,1.15) 1.05s both, gridBookGlow 1.4s ease-in-out 2.15s infinite;
        }
        @keyframes gridVineDraw { from { stroke-dashoffset: 1; } to { stroke-dashoffset: 0; } }
        @keyframes gridVineFade { to { opacity: 0; } }
        .grid-vines { animation: gridVineFade 0.8s ease-in 2.6s forwards; }
        .grid-vine { stroke-dasharray: 1; stroke-dashoffset: 1; animation: gridVineDraw 1.1s cubic-bezier(.4,0,.2,1) forwards; }
        @keyframes gridLeaf { from { transform: scale(0); } to { transform: scale(1); } }
        .grid-leaf { transform-box: fill-box; transform-origin: 0% 50%; transform: scale(0); animation: gridLeaf 0.35s ease-out forwards; }
        @keyframes gridBurst { 0% { r: 4; opacity: 0.9; } 100% { r: 46; opacity: 0; } }
        .grid-burst { opacity: 0; animation: gridBurst 0.9s ease-out 1.0s forwards; }
        @keyframes gridUndoBar { from { transform: scaleX(1); } to { transform: scaleX(0); } }
        .grid-undo-bar { transform-origin: left; animation: gridUndoBar ${UNDO_MS}ms linear forwards; }
        @keyframes gridConnDraw { from { stroke-dashoffset: 1; } to { stroke-dashoffset: 0; } }
        .grid-conn-line {
          stroke-dasharray: 1; stroke-dashoffset: 0;
          animation: gridConnDraw 0.6s ease-out;
        }
      `}</style>
      <div style={s.toolbar} data-no-marquee>
        {selectedBooks.length === 0 && visibleBooks.length > 1 && (
          <span style={s.selectHint}>本のない所から横になぞると、同じ段の本をまとめて選べます</span>
        )}
        {selectedBooks.length > 0 && (
          <div style={s.bulkBar}>
            <span style={s.bulkCount}>{selectedBooks.length}冊を選択中</span>
            <span style={s.bulkHint}>選んだ本をドラッグすると、まとめて動きます</span>
            <button style={s.bulkBtn} onClick={removeSelected}>外す</button>
            <button style={s.bulkBtn} onClick={clearSelection}>選択を解除</button>
          </div>
        )}
        <span style={{ flex: 1 }} />
        {period === "present" && FEATURES.researchLinks && (
          <a style={s.researchLink} href="/research/recommendations" target="_blank" rel="noopener noreferrer"
             title="推薦がどのロジックで選ばれたかを見る（研究者用・新しいタブ）">推薦のロジック ↗</a>
        )}
        {saveState && (
          <span style={{ ...s.saveState, ...(saveState === "error" ? s.saveStateError : {}) }} title="並べ替えは自動で保存されます">
            {{ pending: "保存待ち…", saving: "保存しています…", saved: "並びを保存しました ✓", error: "保存できませんでした" }[saveState]}
          </span>
        )}
        <span style={s.toolLabel}>大きさ</span>
        <ShelfSizeAdjuster value={gridSizePct} onChange={setGridSizePct} min={50} max={100} step={10} />
        <span style={s.toolLabel}>1行の冊数</span>
        <button
          style={{ ...s.stepBtn, ...(cols <= GRID_MIN_COLS || changingCols ? s.stepBtnOff : {}) }}
          onClick={() => changeCols(cols - 1)}
          disabled={cols <= GRID_MIN_COLS || changingCols}
          title="1行の冊数を減らす（はみ出した本は下の行へ折り返します）"
          aria-label="1行の冊数を減らす"
        >−</button>
        <span style={s.colsValue}>{cols}冊</span>
        <button
          style={{ ...s.stepBtn, ...(cols >= GRID_MAX_COLS || changingCols ? s.stepBtnOff : {}) }}
          onClick={() => changeCols(cols + 1)}
          disabled={cols >= GRID_MAX_COLS || changingCols}
          title="1行の冊数を増やす"
          aria-label="1行の冊数を増やす"
        >＋</button>
      </div>
      <div ref={shelfRef} style={{ ...s.shelf, width: `${gridSizePct}%`, margin: "0 auto", boxSizing: "border-box" }}>
        {rowsView}
        {myBookshelf && visibleBooks.length === 0 && <EmptyShelf />}
        {openRecBook && (
          <ProvisionalCard
            book={openRecBook}
            rec={pendingRecs[openRecBook.recommendation_id]}
            anchorTitle={books.find(b => b.isbn === pendingRecs[openRecBook.recommendation_id]?.anchor_isbn)?.title}
            onAccept={() => respondRec("accept")}
            onReject={() => respondRec("reject")}
            onMove={() => { setMoveRecBook(openRecBook); setOpenRecBook(null); }}
            onClose={() => setOpenRecBook(null)}
          />
        )}
        {moveRecBook && <MoveHint title={moveRecBook.title} onCancel={() => setMoveRecBook(null)} />}
        {lineGeom && (
          <svg style={s.lines} width={lineGeom.w} height={lineGeom.h} aria-hidden="true">
            {/* マウスを乗せた本への線は最後に描いて、いちばん上に出す */}
            {[...lineGeom.lines].sort((a, b) => (a.isbn === hoverIsbn) - (b.isbn === hoverIsbn)).map(l => {
              const hot = hoverIsbn && l.isbn === hoverIsbn;
              const cold = hoverIsbn && hoverIsbn !== connections?.isbn && !hot;
              const { x: x1, y: y1 } = lineGeom.center;
              const { x: x2, y: y2 } = l.to;
              // 同じ本へ何種類もつながるときは、少しずつ曲げて重ならないようにする
              const dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1;
              const off = 18 + l.bend * 26;
              const cx = (x1 + x2) / 2 - (dy / len) * off;
              const cy = (y1 + y2) / 2 + (dx / len) * off;
              return (
                <g key={l.id} style={{ opacity: cold ? 0.18 : 1, transition: "opacity 0.15s" }}>
                  <path d={`M${x1},${y1} Q${cx},${cy} ${x2},${y2}`} fill="none" stroke="rgba(0,0,0,0.45)" strokeWidth={hot ? 8 : 5} strokeLinecap="round" />
                  <path d={`M${x1},${y1} Q${cx},${cy} ${x2},${y2}`} fill="none" stroke={l.color} strokeWidth={hot ? 4.5 : 2.5} strokeLinecap="round" pathLength={1} className="grid-conn-line" />
                  <circle cx={x2} cy={y2} r={hot ? 6 : 4.5} fill={l.color} stroke="#fff" strokeWidth={1.5} />
                </g>
              );
            })}
            <circle cx={lineGeom.center.x} cy={lineGeom.center.y} r={6} fill="#fff" stroke="#ff9d3d" strokeWidth={2.5} />
          </svg>
        )}
        {growGeom && <GrowVines key={recFx?.id} geom={growGeom} />}
        {lineGeom && hoverIsbn && lineGeom.pos[hoverIsbn] && connLinks?.[hoverIsbn] && (
          <ConnectionTip
            pos={lineGeom.pos[hoverIsbn]}
            shelfWidth={lineGeom.w}
            title={visibleBooks.find(b => b.isbn === hoverIsbn)?.title}
            links={connLinks[hoverIsbn]}
          />
        )}
      </div>
      {recFx?.phase === "seeking" && dragId == null && (
        <SeekingBadge fx={recFx} raised={!!connections} />
      )}
      {connections && dragId == null && (
        <ConnectionLegend connections={connections} onToggle={toggleConnectionKind} onClose={clearConnections} />
      )}

      {undoInfo && (
        <div key={undoInfo.id} style={s.undo} role="status" data-no-marquee>
          <span>{undoInfo.text}</span>
          <button style={s.undoBtn} onClick={runUndo}>元に戻す</button>
          <span style={s.undoBar} className="grid-undo-bar" />
        </div>
      )}

      {/* ゴミ箱（ドラッグ中だけ出す） */}
      <div
        style={{
          ...s.trash,
          opacity: dragId != null ? 1 : 0,
          pointerEvents: dragId != null ? "auto" : "none",
          ...(overTrash ? s.trashOver : {}),
        }}
        onDragOver={e => { e.preventDefault(); setOverTrash(true); if (overCell) setOverCell(null); }}
        onDragLeave={() => setOverTrash(false)}
        onDrop={e => { e.preventDefault(); dropOnTrash(); }}
        title="ここに落とすと本棚から外します"
      >
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
          <polyline points="3 6 5 6 21 6"/>
          <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>
          <path d="M10 11v6M14 11v6"/>
          <path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>
        </svg>
      </div>
    </div>
  );
}

// 本棚が空のとき、真ん中に出す入口。書名を入れればそのまま「本を探す」で結果が出る。
// 手元に取っておいた本があれば、ここからまとめて並べられる
function EmptyShelf() {
  const navigate = useNavigate();
  const { myHand, refreshMyHand } = useContext(MyHandContext);
  const { fetchBookshelf, period } = useContext(MyBookshelfContext);
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const go = (e) => {
    e.preventDefault();
    navigate(q.trim() ? `/Search?q=${encodeURIComponent(q.trim())}` : "/Search");
  };
  const shelveHand = async () => {
    if (busy || !myHand.length) return;
    setBusy(true);
    try {
      await fetch(`${API}/books/add_from_hand?period=${period}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ isbns: myHand.map(b => b.isbn) }),
      });
      await Promise.all([fetchBookshelf(), refreshMyHand()]);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div style={s.emptyWrap} data-no-marquee>
      <div style={s.emptyCard}>
        <div style={s.emptyIcon}>📚</div>
        <div style={s.emptyTitle}>まだ本がありません</div>
        <div style={s.emptyText}>好きな本を入れて、本棚を育てはじめましょう</div>
        <form onSubmit={go} style={s.emptyForm}>
          <input
            style={s.emptyInput}
            value={q}
            onChange={e => setQ(e.target.value)}
            placeholder="本の名前・著者・ISBN"
            autoFocus
          />
          <button type="submit" style={s.emptyBtn}>本を探す</button>
        </form>
        {myHand.length > 0 && (
          <button style={s.emptyHandBtn} onClick={shelveHand} disabled={busy}>
            {busy ? "並べています…" : `手元の本 ${myHand.length}冊を並べる`}
          </button>
        )}
      </div>
    </div>
  );
}

// 根拠の本から新しい本へ伸びるつる。少し曲げて伸ばし、途中に葉を付け、届いたところで光が弾ける
function GrowVines({ geom }) {
  const { w, h, target, roots } = geom;
  return (
    <svg style={s.lines} width={w} height={h} aria-hidden="true">
      <g className="grid-vines">
        {roots.map((r, i) => {
          const { x: x1, y: y1 } = r.p;
          const { x: x2, y: y2 } = target;
          const dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1;
          const off = Math.min(60, len * 0.28) * (i % 2 ? -1 : 1);
          const cx = (x1 + x2) / 2 - (dy / len) * off;
          const cy = (y1 + y2) / 2 + (dx / len) * off;
          const d = `M${x1},${y1} Q${cx},${cy} ${x2},${y2}`;
          // 2次ベジェの途中の点と向き（葉を付ける）
          const leaf = (t, side) => {
            const px = (1 - t) ** 2 * x1 + 2 * (1 - t) * t * cx + t * t * x2;
            const py = (1 - t) ** 2 * y1 + 2 * (1 - t) * t * cy + t * t * y2;
            const tx = 2 * (1 - t) * (cx - x1) + 2 * t * (x2 - cx);
            const ty = 2 * (1 - t) * (cy - y1) + 2 * t * (y2 - cy);
            const ang = (Math.atan2(ty, tx) * 180) / Math.PI + side * 50;
            return { px, py, ang };
          };
          const delay = i * 0.08;
          return (
            <g key={r.isbn}>
              <path d={d} fill="none" stroke="rgba(20,40,10,0.5)" strokeWidth={6} strokeLinecap="round" pathLength={1}
                className="grid-vine" style={{ animationDelay: `${delay}s` }} />
              <path d={d} fill="none" stroke={SEEK_GREEN} strokeWidth={3} strokeLinecap="round" pathLength={1}
                className="grid-vine" style={{ animationDelay: `${delay}s` }} />
              {[[0.38, 1], [0.66, -1]].map(([t, side]) => {
                const { px, py, ang } = leaf(t, side);
                return (
                  <g key={t} transform={`translate(${px} ${py}) rotate(${ang})`}>
                    <path d="M0,0 Q6,-6 13,0 Q6,6 0,0" fill="#8fd16f" stroke="#3f7d2e" strokeWidth={1}
                      className="grid-leaf" style={{ animationDelay: `${delay + 0.3 + t * 0.7}s` }} />
                  </g>
                );
              })}
              <circle cx={x1} cy={y1} r={4.5} fill={SEEK_GREEN} stroke="#fff" strokeWidth={1.5} />
            </g>
          );
        })}
        <circle cx={target.x} cy={target.y} r={4} fill="none" stroke="#b6ea8f" strokeWidth={3} className="grid-burst" />
      </g>
    </svg>
  );
}

// おすすめの本を探している間、本棚の下に浮かべる「本を探し中」の札
function SeekingBadge({ fx, raised }) {
  const shown = useCreepingPct(fx.pct, fx.next);
  const done = shown >= 100;
  return (
    <div style={{ ...s.seek, ...(raised ? { bottom: 78 } : {}) }} role="status" data-no-marquee>
      <SeekRing pct={shown} size={40} />
      <div style={s.seekBody}>
        <div style={s.seekHead}>
          <span style={s.seekTitle}>{done ? "見つかりました" : "本を探し中"}</span>
          <span style={s.seekPct}>{Math.floor(shown)}%</span>
        </div>
        <div style={s.seekBar}><div style={{ ...s.seekFill, width: `${shown}%` }} /></div>
        <div style={s.seekLabel}>
          {done ? "根拠の本から育てます" : fx.label}
          {!done && fx.basis ? `（${fx.basis}から）` : ""}
        </div>
      </div>
    </div>
  );
}

// つながっている本にマウスを乗せたときの、つながりの理由の札（本の横に出す）
function ConnectionTip({ pos, shelfWidth, title, links }) {
  const right = pos.x > shelfWidth * 0.6; // 右寄りの本は左側に出す
  return (
    <div
      style={{
        ...s.tip,
        top: pos.y,
        ...(right ? { right: shelfWidth - pos.x + 46 } : { left: pos.x + 46 }),
      }}
    >
      {title && <div style={s.tipTitle}>{title}</div>}
      {links.map(l => (
        <div key={l.key} style={s.tipRow}>
          <span style={{ ...s.legendDot, background: l.color, borderColor: l.color }} />
          {l.note}
        </div>
      ))}
    </div>
  );
}

// 「つながりを棚で見る」の凡例。本棚を押し下げないよう、画面の下に小さく浮かべておき、
// マウスを乗せると種類の一覧が開く。種類ごとに押すと線を出したり消したりできる
function ConnectionLegend({ connections, onToggle, onClose }) {
  const [open, setOpen] = useState(false);
  const total = new Set(connections.kinds.flatMap(k => k.items.map(i => i.isbn))).size;
  return (
    <div style={s.legend} data-no-marquee onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}>
      {open && (
        <>
          <div style={s.legendChips}>
            {connections.kinds.map(k => (
              <button
                key={k.key}
                onClick={() => onToggle(k.key)}
                style={{ ...s.legendChip, ...(k.on ? { borderColor: k.color } : s.legendChipOff) }}
                title={k.on ? "押すと線を消します" : "押すと線を出します"}
              >
                <span style={{ ...s.legendDot, background: k.on ? k.color : "transparent", borderColor: k.color }} />
                {k.concept ? <><span style={s.legendKind}>意味づけ</span>{k.label}</> : k.label}
                <span style={s.legendNum}>{k.items.length ? `${k.items.length}冊` : "この本だけ"}</span>
              </button>
            ))}
          </div>
          {!connections.kinds.some(k => k.concept) && (
            <div style={s.legendHint}>この本にはまだ意味づけがありません。対話で話すと、意味づけのつながりが増えます。</div>
          )}
        </>
      )}
      <div style={s.legendHead}>
        <span style={s.legendDots}>
          {connections.kinds.filter(k => k.on && k.items.length).map(k => (
            <span key={k.key} style={{ ...s.legendDot, background: k.color, borderColor: k.color }} />
          ))}
        </span>
        <span style={s.legendTitle}>『{connections.title}』のつながり</span>
        <span style={s.legendCount}>{total ? `${total}冊` : "つながりなし"}</span>
        {!open && <span style={s.legendMore}>種類を選ぶ ▴</span>}
        <button style={s.legendClose} onClick={onClose} aria-label="つながりを閉じる">✕</button>
      </div>
    </div>
  );
}

// 1冊の表紙。表紙が取れなければ書名入りの札にする
// fx: おすすめの演出。"seed"（探し中の根拠の本）/ "root"（芽が出る根拠の本）/ "sprout"（芽から育つ新しい本）
function BookTile({ book, mark, dimmed, dragging, hidden, arrived, fx, selected, onHover, onClick, onDragStart, onDragEnd }) {
  const proxy = `${API}/register/cover/${book.isbn}`;
  const [src, setSrc] = useState(book.cover || proxy);
  const [failed, setFailed] = useState(false);
  useEffect(() => { setSrc(book.cover || proxy); setFailed(false); }, [book.cover, proxy]);

  const p = PALETTES[hashCode(book.isbn || "") % PALETTES.length];
  const tip = book.provisional ? `おすすめ（仮置き）：${book.title}　選ぶと理由が出ます` : (book.is_new ? "【新しく加わった本】" : "") + (book.recommended
    ? `おすすめ：${book.title}${book.recommended_for ? `（${book.recommended_for}から）` : ""}`
    : book.title);

  return (
    <div
      draggable
      data-isbn={book.isbn}
      data-layout-id={book.id}
      onMouseEnter={onHover && (() => onHover(true))}
      onMouseLeave={onHover && (() => onHover(false))}
      className={
        fx === "sprout" ? "grid-book-sprout"
          : arrived ? "grid-book-arrived"
          : fx ? `grid-book-${fx}` : undefined
      }
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      onClick={onClick}
      title={onHover ? undefined : tip}
      style={{
        ...s.tile,
        opacity: hidden ? 0 : dragging ? 0.35 : dimmed ? 0.22 : 1,
        ...(book.provisional && !hidden && !dragging ? PROVISIONAL_TILE : {}),
        ...(mark ? {
          outline: `${mark.width}px ${mark.dashed ? "dashed" : "solid"} ${mark.color}`,
          outlineOffset: 3,
          boxShadow: mark.center ? "0 0 0 6px #ff9d3d, 0 0 22px 6px rgba(255,157,61,0.8)" : `0 0 10px ${mark.color}99`,
        } : {}),
        ...(selected ? s.tileSelected : {}),
      }}
    >
      {!failed ? (
        <img
          src={src}
          alt={book.title}
          draggable={false}
          style={s.cover}
          onError={() => { if (src !== proxy) setSrc(proxy); else setFailed(true); }}
        />
      ) : (
        <div style={{ ...s.card, background: p.bg, color: p.text }}>{book.title}</div>
      )}
      {book.recommended && <span style={s.badge}>✦</span>}
      {book.provisional && <span style={PROVISIONAL_BADGE}>仮置き</span>}
      {book.is_new && <span style={s.newBadge}>新</span>}
      {book.unread && <span style={s.unreadBadge} title="まだ読んでいない本">未読</span>}
      {selected && <span style={s.checkBadge}>✓</span>}
    </div>
  );
}

const s = {
  wrap: { position: "relative", width: "100%", margin: "0 auto", padding: "4px 4px 96px", boxSizing: "border-box" },
  toolbar: {
    display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap",
    margin: "0 0 10px",
  },
  saveState: { fontSize: 11.5, color: "#8a9a7a", marginRight: 6, whiteSpace: "nowrap" },
  researchLink: { fontSize: 11.5, color: "#6b5a3e", marginRight: 8, whiteSpace: "nowrap" },
  saveStateError: { color: "#b3261e" },
  undo: {
    position: "fixed", left: "50%", bottom: 28, transform: "translateX(-50%)", zIndex: 2500,
    display: "flex", alignItems: "center", gap: 14, padding: "10px 12px 10px 18px", overflow: "hidden",
    borderRadius: 12, background: "#3a2f22", color: "#fff", fontSize: 13.5,
    boxShadow: "0 8px 28px rgba(0,0,0,0.3)", whiteSpace: "nowrap",
  },
  undoBtn: {
    padding: "5px 14px", borderRadius: 999, border: "none", background: "#f1d98a", color: "#3a2f22",
    fontSize: 12.5, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
  undoBar: { position: "absolute", left: 0, bottom: 0, height: 3, width: "100%", background: "#f1d98a" },
  selectHint: { fontSize: 11.5, color: "#a08a66" },
  marquee: {
    position: "absolute", zIndex: 20, pointerEvents: "none",
    border: "1.5px solid #3a7bd5", background: "rgba(58,123,213,0.12)", borderRadius: 4,
  },
  bulkBar: {
    display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap",
    padding: "4px 6px 4px 12px", borderRadius: 999, background: "#eaf2fd", border: "1px solid #c7dbf7",
  },
  bulkCount: { fontSize: 12, fontWeight: 700, color: "#2a5ea8" },
  bulkHint: { fontSize: 11, color: "#5a7fb5" },
  bulkBtn: {
    height: 26, padding: "0 10px", borderRadius: 999, border: "1px solid #c7dbf7", background: "#fff",
    color: "#2a5ea8", fontSize: 12, fontWeight: 600, cursor: "pointer", fontFamily: "inherit",
  },
  tileSelected: {
    outline: "3px solid #3a7bd5", outlineOffset: 2, boxShadow: "0 0 12px rgba(58,123,213,0.6)",
  },
  checkBadge: {
    position: "absolute", bottom: 4, right: 4, width: 18, height: 18, borderRadius: "50%",
    background: "#3a7bd5", color: "#fff", fontSize: 11, fontWeight: 700, lineHeight: "18px", textAlign: "center",
    boxShadow: "0 1px 3px rgba(0,0,0,0.4)", pointerEvents: "none",
  },
  toolLabel: { fontSize: 12, fontWeight: 700, color: "#8a7030", marginRight: 2 },
  stepBtn: {
    width: 28, height: 28, borderRadius: "50%", border: "1px solid #e0d8c0",
    background: "#fff", color: "#6b5a3e", fontSize: 15, fontWeight: 700, lineHeight: 1,
    cursor: "pointer", fontFamily: "inherit", padding: 0,
  },
  stepBtnOff: { opacity: 0.4, cursor: "default" },
  colsValue: { minWidth: 34, textAlign: "center", fontSize: 13, fontWeight: 700, color: "#4a3728" },
  emptyWrap: {
    position: "absolute", inset: 0, zIndex: 8, display: "flex", alignItems: "center", justifyContent: "center",
    padding: 16, boxSizing: "border-box",
  },
  emptyCard: {
    width: "min(420px, 100%)", boxSizing: "border-box", padding: "24px 24px 20px", borderRadius: 18,
    background: "rgba(253,250,242,0.97)", boxShadow: "0 12px 36px rgba(0,0,0,0.35)", textAlign: "center",
  },
  emptyIcon: { fontSize: 30, marginBottom: 6 },
  emptyTitle: { fontFamily: "serif", fontSize: 18, fontWeight: 700, color: "#2a1f0e" },
  emptyText: { fontSize: 13, color: "#8a7a5a", margin: "4px 0 16px" },
  emptyForm: { display: "flex", gap: 8 },
  emptyInput: {
    flex: 1, minWidth: 0, padding: "11px 14px", borderRadius: 999, border: "1px solid #d0c4a8",
    fontSize: 14, background: "#fff", outline: "none", fontFamily: "inherit",
  },
  emptyBtn: {
    padding: "11px 20px", borderRadius: 999, border: "none", background: "#c9a84c", color: "#fff",
    fontSize: 14, fontWeight: 700, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  emptyHandBtn: {
    marginTop: 12, padding: "8px 16px", borderRadius: 999, border: "1px solid #e0d8c0", background: "#fff",
    color: "#6b5a3e", fontSize: 13, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
  // 本棚の外枠（暗い奥板と左右の側板）。中の行ごとに棚板で仕切る
  // 画面の下に浮かべる（ドラッグ中はゴミ箱が同じ場所に出るので隠す）
  legend: {
    position: "sticky", bottom: 22, zIndex: 1500, margin: "14px auto 0", width: "fit-content",
    maxWidth: "min(720px, 100%)", boxSizing: "border-box",
    padding: "8px 10px 8px 14px", borderRadius: 18,
    background: "rgba(255,250,242,0.96)", border: "1px solid #f0d9b5",
    boxShadow: "0 6px 24px rgba(60,40,10,0.22)", backdropFilter: "blur(6px)",
  },
  legendHead: { display: "flex", alignItems: "center", gap: 10, whiteSpace: "nowrap" },
  legendDots: { display: "inline-flex", gap: 3 },
  legendMore: { fontSize: 11, color: "#b8963a" },
  legendTitle: {
    fontFamily: "serif", fontSize: 13.5, fontWeight: 700, color: "#4a3728",
    overflow: "hidden", textOverflow: "ellipsis", minWidth: 0,
  },
  tip: {
    position: "absolute", transform: "translateY(-50%)", zIndex: 6, pointerEvents: "none",
    maxWidth: 260, padding: "8px 11px", borderRadius: 10,
    background: "rgba(255,252,246,0.97)", boxShadow: "0 6px 20px rgba(0,0,0,0.35)",
    fontSize: 12, color: "#3d3020", lineHeight: 1.6,
  },
  tipTitle: { fontFamily: "serif", fontWeight: 700, fontSize: 13, color: "#2a1f0e", marginBottom: 4 },
  tipRow: { display: "flex", alignItems: "flex-start", gap: 6 },
  legendCount: { fontSize: 12, color: "#9a7a52" },
  legendClose: {
    width: 24, height: 24, borderRadius: "50%", border: "none", background: "#f2e6d2",
    color: "#6b5a3e", cursor: "pointer", fontSize: 11, lineHeight: 1,
  },
  legendChips: { display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 },
  legendChip: {
    display: "inline-flex", alignItems: "center", gap: 6, height: 28, padding: "0 10px",
    borderRadius: 999, border: "2px solid", background: "#fff", color: "#4a3728",
    fontSize: 12, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", maxWidth: "100%",
  },
  legendChipOff: { borderColor: "#e5ded0", color: "#a99c86" },
  legendDot: { width: 10, height: 10, borderRadius: "50%", border: "2px solid", flexShrink: 0 },
  legendKind: { fontSize: 10.5, color: "#9a7a52", fontWeight: 700 },
  legendNum: { fontSize: 11, color: "#9a8b76", fontWeight: 500 },
  legendHint: { fontSize: 11.5, color: "#9a7a52", marginBottom: 8 },
  seek: {
    position: "sticky", bottom: 22, zIndex: 1500, margin: "14px auto 0", width: "min(360px, 100%)",
    display: "flex", alignItems: "center", gap: 10, boxSizing: "border-box",
    padding: "8px 14px 8px 8px", borderRadius: 18,
    background: "rgba(248,252,244,0.97)", border: "1px solid #cfe5c2",
    boxShadow: "0 6px 24px rgba(40,70,20,0.22)", backdropFilter: "blur(6px)",
  },
  seekBody: { flex: 1, minWidth: 0 },
  seekHead: { display: "flex", alignItems: "baseline", justifyContent: "space-between", gap: 8 },
  seekTitle: { fontSize: 13, fontWeight: 700, color: "#3f6e34" },
  seekPct: { fontSize: 12.5, fontWeight: 700, color: SEEK_GREEN, fontVariantNumeric: "tabular-nums" },
  seekBar: { height: 5, borderRadius: 999, background: "#e3eedb", overflow: "hidden", margin: "5px 0 4px" },
  seekFill: { height: "100%", borderRadius: 999, background: SEEK_GREEN, transition: "width 0.15s linear" },
  seekLabel: { fontSize: 11.5, color: "#7d8f72", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" },
  lines: { position: "absolute", left: 0, top: 0, pointerEvents: "none", zIndex: 5, overflow: "visible" },
  shelf: {
    position: "relative",
    padding: "14px 0 0", borderRadius: 6, overflow: "visible", // つながりの理由の札を枠の外まで出す
    background: "linear-gradient(rgba(0,0,0,0.28), rgba(0,0,0,0.28)), url(/sources/dark_wood_texture.jpg) center / 500px",
    borderLeft: "14px solid #8a6238", borderRight: "14px solid #8a6238",
    boxShadow: "0 14px 30px rgba(60,40,10,0.22)",
  },
  row: { display: "flex", flexDirection: "column" },
  grid: {
    display: "grid", gap: 10,
    padding: "0 14px",
  },
  // 棚板（本はこの上に立つ）
  board: {
    height: 16, marginBottom: 14,
    background: "url(/sources/wood_texture.jpg) center / 300px, #a07443",
    boxShadow: "0 4px 6px rgba(0,0,0,0.35), inset 0 2px 0 rgba(255,255,255,0.18)",
  },
  cell: {
    aspectRatio: "2 / 3", borderRadius: 6,
    background: "rgba(255,255,255,0.04)",
    boxSizing: "border-box", position: "relative",
    transition: "background 0.12s, border-color 0.12s",
  },
  cellOver: { background: "rgba(100,180,255,0.18)", boxShadow: "inset 0 0 0 2px rgba(70,150,230,0.8)" },
  tile: {
    position: "absolute", inset: 0, borderRadius: 5, overflow: "hidden",
    cursor: "grab", background: "#fff",
    boxShadow: "0 3px 8px rgba(60,40,10,0.22)",
    transition: "opacity 0.15s",
  },
  cover: { width: "100%", height: "100%", objectFit: "cover", display: "block", pointerEvents: "none" },
  card: {
    width: "100%", height: "100%", padding: 6, boxSizing: "border-box",
    fontFamily: "serif", fontWeight: 600, fontSize: 11, lineHeight: 1.3,
    display: "flex", alignItems: "center", justifyContent: "center", textAlign: "center",
    overflow: "hidden", wordBreak: "break-all",
  },
  // 前回の対話より後に加わった本の印（次の対話が始まると消える）
  newBadge: {
    position: "absolute", top: 3, left: 3, padding: "1px 5px", borderRadius: 999,
    background: "#e0533d", color: "#fff", fontSize: 10, fontWeight: 700, lineHeight: 1.4,
    boxShadow: "0 1px 3px rgba(0,0,0,0.35)", pointerEvents: "none",
  },
  // まだ読んでいない本の印（本の詳細で「読んだ」にすると消える）
  unreadBadge: {
    position: "absolute", bottom: 3, left: 3, padding: "1px 5px", borderRadius: 999,
    background: "rgba(40,30,20,0.72)", color: "#f5ead6", fontSize: 9.5, fontWeight: 700, lineHeight: 1.4,
    pointerEvents: "none",
  },
  badge: {
    position: "absolute", top: 3, right: 4, fontSize: 12, color: RECOMMENDED.badge,
    textShadow: "0 0 3px #fff, 0 0 3px #fff", pointerEvents: "none",
  },
  trash: {
    position: "fixed", bottom: 30, left: "50%", transform: "translateX(-50%)",
    width: 64, height: 64, borderRadius: "50%",
    border: "2px dashed #bbb", backgroundColor: "rgba(255,255,255,0.92)",
    display: "flex", alignItems: "center", justifyContent: "center", color: "#aaa",
    transition: "opacity 0.15s, background-color 0.15s, border-color 0.15s, transform 0.15s, color 0.15s",
    zIndex: 2000, backdropFilter: "blur(6px)", boxShadow: "0 4px 20px rgba(0,0,0,0.12)",
  },
  trashOver: {
    backgroundColor: "rgba(220,50,50,0.15)", borderColor: "#e53935", color: "#e53935",
    transform: "translateX(-50%) scale(1.18)",
  },
};
