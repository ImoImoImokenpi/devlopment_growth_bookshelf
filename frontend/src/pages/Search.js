// 本を探す画面（/Search）。書名・著者・キーワード、またはISBNで本を探し、
// 「本棚に加える」で1回で本棚に並べる（手元を通すのは裏側だけ）。
// 「手元に置く」「手元の本」は画面からなくした（2026-12-02。サーバーの API は残っている）。
//
// 使うAPIはすでにあるもの:
//   探す       GET  /books/search?q=…   … 国会図書館 SRU と Google Books（おすすめと同じ検索）
//   書誌の取得 GET  /register/fetch/{isbn} … 国会図書館の詳しい書誌（高さ・ページ数・分類・内容）
//   登録       POST /register/save        … 書誌を保存する（手元に加えるには登録が要る）
//   手元に置く  POST /books/add_to_hand
//   本棚に加える POST /books/add_from_hand（手元に置いてから呼ぶ）
//
// 以前の「本の登録」画面（背表紙の写真とISBNで登録）は pages/RegisterLegacy.js に残してある。
import { useContext, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import axios from "axios";
import PageHeader from "../components/PageHeader";
import NavRightPortal from "../components/NavRightPortal";
import ShelfSwitcher from "../components/shelves/ShelfSwitcher";
import { ShelvesProvider } from "../context/ShelvesContext";
import { MyHandContext } from "../context/MyHandContext";
import { MyBookshelfContext } from "../context/MyBookshelfContext";

const API = "http://localhost:8000";

export default function Search() {
  const { refreshMyHand } = useContext(MyHandContext);
  const { fetchBookshelf, period } = useContext(MyBookshelfContext);
  // 本棚が空のときの入口などから ?q=… で来たら、その言葉ですぐ探す
  const [params] = useSearchParams();
  const [query, setQuery] = useState(params.get("q") || "");
  const [searched, setSearched] = useState(null);   // 探した言葉
  const [results, setResults] = useState([]);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState(null);
  // 本ごとの処理の状態 { [isbn]: "adding" | "shelved" | "handed" | エラー文 }
  const [adding, setAdding] = useState({});
  // 本棚に置く本を「まだ読んでない」にする（読了状態。backend/read_status.py）
  const [placeUnread, setPlaceUnread] = useState(false);

  const search = async (e, text) => {
    e?.preventDefault();
    const q = (text ?? query).trim();
    if (!q || searching) return;
    setSearching(true);
    setError(null);
    try {
      const res = await axios.get(`${API}/books/search`, { params: { q } });
      setResults(res.data.results || []);
      setSearched(res.data.query);
      setAdding({});
    } catch (err) {
      setError(err.response?.data?.detail || "本を探せませんでした。少し待ってからもう一度お試しください。");
    } finally {
      setSearching(false);
    }
  };

  const autoSearchedRef = useRef(false);
  const queryRef = useRef(null);

  // 「/」でいつでも検索欄に移る（入力中は除く）
  useEffect(() => {
    const onKey = (e) => {
      const tag = (e.target.tagName || "").toLowerCase();
      if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey || tag === "input" || tag === "textarea" || e.target.isContentEditable) return;
      e.preventDefault();
      queryRef.current?.focus();
      queryRef.current?.select();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  useEffect(() => {
    const q = params.get("q");
    if (q && !autoSearchedRef.current) {
      autoSearchedRef.current = true;
      search(null, q);
    }
  }, [params]); // eslint-disable-line react-hooks/exhaustive-deps

  // 本棚に加える（toShelf）／手元に置く。未登録なら書誌を登録してから（国会図書館の詳しい書誌があればそちらを使う）
  const addBook = async (book, toShelf) => {
    setAdding(prev => ({ ...prev, [book.isbn]: "adding" }));
    try {
      if (!book.registered) {
        let detail = null;
        try {
          detail = (await axios.get(`${API}/register/fetch/${book.isbn}`)).data;
        } catch {
          // 国会図書館に詳しい書誌がない本は、検索で見つかった書誌で登録する
        }
        const data = detail || {
          isbn: book.isbn,
          title: book.title,
          authors: (book.authors || []).join(","),
          publisher: book.publisher,
          published_year: book.published_year,
          ndc_full: book.ndc,
          pages: book.pages,
          height_mm: book.height_mm,
          description: book.description,
        };
        const form = new FormData();
        form.append("book_data", JSON.stringify({ ...data, isbn: book.isbn }));
        await axios.post(`${API}/register/save`, form, { headers: { "Content-Type": "multipart/form-data" } });
      }
      if (!book.in_hand) await axios.post(`${API}/books/add_to_hand`, { isbn: book.isbn });
      if (toShelf) {
        const res = await axios.post(`${API}/books/add_from_hand?period=${period}`, {
          isbns: [book.isbn], unread_isbns: placeUnread ? [book.isbn] : [],
        });
        if (!(res.data.added || []).includes(book.isbn)) throw new Error("本棚に加えられませんでした");
        await fetchBookshelf();
      }
      await refreshMyHand();
      setResults(prev => prev.map(b => (b.isbn === book.isbn
        ? { ...b, registered: true, in_hand: !toShelf, on_shelf: toShelf || b.on_shelf } : b)));
      setAdding(prev => ({ ...prev, [book.isbn]: toShelf ? "shelved" : "handed" }));
    } catch (err) {
      const what = toShelf ? "本棚に加えられませんでした" : "手元に置けませんでした";
      setAdding(prev => ({ ...prev, [book.isbn]: err.response?.data?.detail || err.message || what }));
    }
  };

  return (
    <div style={s.page}>
      {/* 本棚の切り替えはナビバーの右上（どの本棚に加えるかがわかるように、ここでも出す） */}
      <ShelvesProvider><NavRightPortal><ShelfSwitcher compact /></NavRightPortal></ShelvesProvider>
      <PageHeader title="本を探す" sub="書名・著者・ISBNで探して、「本棚に加える」を押すと本棚に並びます" />

      <div style={s.columns}>
        <div style={s.mainCol}>
          <form onSubmit={search} style={s.searchRow}>
            <input
              ref={queryRef}
              style={s.searchInput}
              type="search"
              placeholder="例: ノルウェイの森 / 夏川草介 猫 / 978-4-06-123456-7"
              value={query}
              onChange={e => setQuery(e.target.value)}
              autoFocus
            />
            <button type="submit" style={{ ...s.btnPrimary, ...(!query.trim() || searching ? s.btnOff : {}) }} disabled={!query.trim() || searching}>
              {searching ? "探しています…" : "探す"}
            </button>
          </form>
          <p style={s.hint}>空白で区切ると、すべての言葉を含む本を探します。国会図書館と Google Books から探します。<kbd>/</kbd> でいつでもここに戻れます。</p>

          {error && <div style={s.errorBox}>{error}</div>}

          {searched != null && !searching && (
            <div style={s.resultHead}>
              「{searched}」の検索結果 {results.length}件
            </div>
          )}
          {searched != null && !searching && results.length === 0 && !error && (
            <div style={s.empty}>見つかりませんでした。言葉を変えるか、ISBNで探してみてください。</div>
          )}

          {results.length > 0 && (
            <label style={s.unreadToggle}>
              <input type="checkbox" checked={placeUnread} onChange={e => setPlaceUnread(e.target.checked)} />
              まだ読んでない本として本棚に置く
            </label>
          )}
          <div style={s.results}>
            {results.map(book => (
              <ResultCard
                key={book.isbn}
                book={book}
                state={adding[book.isbn]}
                onShelf={() => addBook(book, true)}
              />
            ))}
          </div>
        </div>

      </div>
    </div>
  );
}

function ResultCard({ book, state, onShelf }) {
  const meta = [
    (book.authors || []).join("、"),
    book.publisher,
    book.published_year,
    book.pages ? `${book.pages}ページ` : null,
  ].filter(Boolean).join(" ・ ");
  const failed = state && !["adding", "shelved", "handed"].includes(state);

  let action;
  if (book.on_shelf) {
    action = <span style={{ ...s.badge, ...s.badgeShelf }}>{state === "shelved" ? "本棚に加えました ✓" : "本棚にあります"}</span>;
  } else if (state === "adding") {
    action = <button style={{ ...s.addBtn, ...s.btnOff }} disabled>加えています…</button>;
  } else {
    action = (
      <button style={s.addBtn} onClick={onShelf}>本棚に加える</button>
    );
  }

  return (
    <div style={s.card}>
      <Cover isbn={book.isbn} title={book.title} />
      <div style={s.cardBody}>
        <div style={s.cardTitle}>{book.title}</div>
        {meta && <div style={s.cardMeta}>{meta}</div>}
        <div style={s.cardIsbn}>ISBN {book.isbn}</div>
        {book.description && <div style={s.cardDesc}>{book.description}</div>}
        <div style={s.cardFoot}>
          <span style={{ flex: 1 }} />
          {action}
        </div>
        {failed && <div style={s.cardError}>{state}</div>}
      </div>
    </div>
  );
}

// 表紙（取れなければ書名の札）。表紙は登録と同じ取り方（/register/cover）で取る
function Cover({ isbn, cover, title, small }) {
  const [src, setSrc] = useState(cover || `${API}/register/cover/${isbn}`);
  const [failed, setFailed] = useState(false);
  const box = small ? s.coverSmall : s.cover;
  if (failed) return <div style={{ ...box, ...s.coverEmpty }}>{small ? "" : (title || "").slice(0, 18)}</div>;
  return (
    <img
      src={src}
      alt=""
      style={box}
      loading="lazy"
      onError={() => {
        const proxy = `${API}/register/cover/${isbn}`;
        if (src !== proxy) setSrc(proxy); else setFailed(true);
      }}
    />
  );
}

const s = {
  unreadToggle: { display: "flex", alignItems: "center", gap: 6, fontSize: 12.5, color: "#5e5d59", margin: "6px 0 10px", cursor: "pointer" },
  page: {},
  columns: { maxWidth: 1080 },
  mainCol: { background: "#fff", border: "1px solid #e6e3da", borderRadius: 16, padding: "22px 24px 26px", minWidth: 0 },
  searchRow: { display: "flex", gap: 8 },
  searchInput: {
    flex: 1, minWidth: 0, padding: "12px 14px", borderRadius: 10, border: "1px solid #d4d1c7",
    fontSize: 15, backgroundColor: "#faf9f5", outline: "none", fontFamily: "inherit",
  },
  btnPrimary: {
    padding: "12px 22px", backgroundColor: "#d97757", color: "#fff", border: "none", borderRadius: 10,
    fontSize: 14, fontWeight: 700, cursor: "pointer", whiteSpace: "nowrap", fontFamily: "inherit",
  },
  btnOff: { opacity: 0.5, cursor: "default" },
  hint: { fontSize: 12, color: "#aaa", margin: "8px 0 0", lineHeight: 1.6 },
  errorBox: {
    marginTop: 16, padding: "12px 16px", backgroundColor: "#fff0f0", borderRadius: 10,
    color: "#c94040", fontSize: 13, border: "1px solid #f5c6c6",
  },
  resultHead: { marginTop: 22, fontSize: 13, fontWeight: 700, color: "#5e5d59" },
  empty: { marginTop: 12, fontSize: 13, color: "#8f8d86" },
  results: { marginTop: 12, display: "flex", flexDirection: "column", gap: 10 },
  card: {
    display: "flex", gap: 16, padding: "14px 16px", border: "1px solid #e6e3da", borderRadius: 12,
    background: "#fff", alignItems: "flex-start",
  },
  cover: { width: 64, height: 92, objectFit: "cover", borderRadius: 4, flexShrink: 0, background: "#f0eee6", boxShadow: "0 2px 6px rgba(60,40,10,0.15)" },
  coverSmall: { width: 34, height: 48, objectFit: "cover", borderRadius: 3, flexShrink: 0, background: "#f0eee6" },
  coverEmpty: {
    display: "flex", alignItems: "center", justifyContent: "center", textAlign: "center",
    fontSize: 10, color: "#8f8d86", padding: 4, boxSizing: "border-box", fontFamily: "serif",
  },
  cardBody: { flex: 1, minWidth: 0 },
  cardTitle: { fontSize: 15, fontWeight: 700, color: "#1f1e1d", fontFamily: "serif", lineHeight: 1.4 },
  cardMeta: { fontSize: 12.5, color: "#73726c", marginTop: 4 },
  cardIsbn: { fontSize: 11, color: "#bbb", marginTop: 2, fontFamily: "monospace" },
  cardDesc: {
    fontSize: 12, color: "#888", marginTop: 6, lineHeight: 1.6,
    display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical", overflow: "hidden",
  },
  cardFoot: { display: "flex", alignItems: "center", gap: 8, marginTop: 10, flexWrap: "wrap" },
  cardError: { fontSize: 12, color: "#c94040", marginTop: 6 },
  addBtn: {
    padding: "8px 16px", borderRadius: 10, border: "none", background: "#d97757", color: "#fff",
    fontSize: 13, fontWeight: 700, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  subBtn: {
    padding: "7px 14px", borderRadius: 999, border: "1px solid #dedbd1", background: "#fff", color: "#5e5d59",
    fontSize: 12.5, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  handShelveBtn: {
    width: "100%", padding: "9px 12px", marginBottom: 12, borderRadius: 10, border: "none",
    background: "#d97757", color: "#fff", fontSize: 13, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
  handMsg: { fontSize: 12, color: "#2e7d32", margin: "-4px 0 10px" },
  badge: { fontSize: 12, fontWeight: 700, borderRadius: 999, padding: "5px 12px", whiteSpace: "nowrap" },
  badgeHand: { background: "#e8f5e9", color: "#2e7d32" },
  badgeShelf: { background: "#f0eee6", color: "#5e5d59" },
  handCol: { background: "#f0eee6", borderRadius: 16, padding: "20px 18px", position: "sticky", top: 16 },
  handTitle: { fontSize: 13, fontWeight: 700, color: "#1f1e1d", letterSpacing: "0.05em" },
  handNote: { fontSize: 12, color: "#73726c", lineHeight: 1.6, margin: "6px 0 12px" },
  handEmpty: { fontSize: 12.5, color: "#8f8d86" },
  handList: { display: "flex", flexDirection: "column", gap: 8, maxHeight: "60vh", overflowY: "auto" },
  handItem: { display: "flex", gap: 10, alignItems: "center", background: "#fff", borderRadius: 10, padding: "8px 10px", border: "1px solid #e6e3da" },
  handText: { minWidth: 0 },
  handBookTitle: { fontSize: 12.5, fontWeight: 700, color: "#1f1e1d", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
  handAuthors: { fontSize: 11, color: "#8f8d86", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
};
