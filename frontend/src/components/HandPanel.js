// 見出しの「手元の本」で開く右のパネル。「本を探す」で「手元に置く」にした本を、選んで本棚に加える。
// 表紙は本棚（グリッド）と同じ取り方で出す。言葉は「本棚に加える」「手元から外す」にそろえる。
import React, { useContext, useState } from "react";
import axios from "axios";
import { MyHandContext } from "../context/MyHandContext";
import { MyBookshelfContext } from "../context/MyBookshelfContext";

const API = "http://localhost:8000";

function HandPanel({ isOpen, onClose }) {
  const { myHand, setMyHand } = useContext(MyHandContext);
  const { fetchBookshelf, period } = useContext(MyBookshelfContext);
  const [selectedIds, setSelectedIds] = useState([]);
  const [busy, setBusy] = useState(false);
  // 本棚に置く本を「まだ読んでない」にする（backend/read_status.py）
  const [placeUnread, setPlaceUnread] = useState(false);
  const [message, setMessage] = useState(null);

  const allSelected = myHand.length > 0 && myHand.every(b => selectedIds.includes(b.isbn));

  const removeFromHand = async (isbn) => {
    try {
      await axios.delete(`${API}/books/remove_from_hand/${isbn}`);
      setMyHand(prev => prev.filter(b => b.isbn !== isbn));
      setSelectedIds(prev => prev.filter(id => id !== isbn));
    } catch (error) {
      setMessage({ error: true, text: "手元から外せませんでした" });
    }
  };

  const toggleSelect = (isbn) => {
    setSelectedIds(prev => (prev.includes(isbn) ? prev.filter(id => id !== isbn) : [...prev, isbn]));
  };
  const toggleAll = () => setSelectedIds(allSelected ? [] : myHand.map(b => b.isbn));

  // 選んだ本を本棚に加える（確認は出さない。加えた本は本棚で外せる）
  const addSelectedBooks = async () => {
    if (selectedIds.length === 0 || busy) return;
    setBusy(true);
    setMessage(null);
    try {
      const res = await axios.post(`${API}/books/add_from_hand?period=${period}`, {
        isbns: selectedIds, unread_isbns: placeUnread ? selectedIds : [],
      });
      const { added = [], skipped = [] } = res.data;
      setMyHand(prev => prev.filter(b => !added.includes(b.isbn)));
      await fetchBookshelf();
      setSelectedIds([]);
      setMessage({
        error: skipped.length > 0,
        text: `${added.length}冊を本棚に加えました${skipped.length ? `（${skipped.length}冊は加えられませんでした）` : ""}`,
      });
    } catch (error) {
      setMessage({ error: true, text: "本棚に加えられませんでした" });
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {/* オーバーレイ */}
      <div
        onClick={onClose}
        style={{
          ...s.overlay,
          background: isOpen ? "rgba(0,0,0,0.35)" : "transparent",
          pointerEvents: isOpen ? "auto" : "none",
          backdropFilter: isOpen ? "blur(2px)" : "none",
        }}
      />

      <div style={{ ...s.panel, transform: isOpen ? "translateX(0)" : "translateX(100%)" }}>
        <div style={s.header}>
          <div>
            <h3 style={s.title}>手元の本</h3>
            <p style={s.sub}>
              {myHand.length > 0 ? `${myHand.length}冊 ・ 選んで本棚に加えられます` : "「本を探す」で「手元に置く」にした本がここに入ります"}
            </p>
          </div>
          <button onClick={onClose} style={s.closeBtn} aria-label="閉じる">✕</button>
        </div>

        {myHand.length > 0 && (
          <div style={s.bar}>
            <button style={s.linkBtn} onClick={toggleAll}>{allSelected ? "選ぶのをやめる" : "すべて選ぶ"}</button>
            <span style={{ flex: 1 }} />
            <label style={s.unreadToggle} title="読了状態（読んだ／まだ読んでない）。本の詳細であとから変えられます">
              <input type="checkbox" checked={placeUnread} onChange={e => setPlaceUnread(e.target.checked)} />
              まだ読んでない
            </label>
            <button
              onClick={addSelectedBooks}
              disabled={selectedIds.length === 0 || busy}
              style={{ ...s.addBtn, ...(selectedIds.length === 0 || busy ? s.off : {}) }}
            >
              {busy ? "加えています…" : selectedIds.length ? `${selectedIds.length}冊を本棚に加える` : "本を選んでください"}
            </button>
          </div>
        )}
        {message && <div style={{ ...s.message, ...(message.error ? s.messageError : {}) }}>{message.text}</div>}

        <div style={s.list}>
          {myHand.length === 0 ? (
            <div style={s.empty}>手元に本はありません</div>
          ) : (
            myHand.map(b => {
              const checked = selectedIds.includes(b.isbn);
              return (
                <div
                  key={b.isbn}
                  onClick={() => toggleSelect(b.isbn)}
                  style={{ ...s.item, ...(checked ? s.itemOn : {}) }}
                >
                  <div style={{ ...s.check, ...(checked ? s.checkOn : {}) }}>
                    {checked && (
                      <svg width="10" height="10" viewBox="0 0 12 12" fill="none" stroke="#fff" strokeWidth="2.5" strokeLinecap="round">
                        <polyline points="2,6 5,9 10,3" />
                      </svg>
                    )}
                  </div>
                  <Cover isbn={b.isbn} cover={b.cover} title={b.title} />
                  <div style={s.text}>
                    <div style={s.bookTitle}>{b.title}</div>
                    {b.authors && (
                      <div style={s.authors}>{Array.isArray(b.authors) ? b.authors.join("、") : b.authors}</div>
                    )}
                    <button
                      onClick={(e) => { e.stopPropagation(); removeFromHand(b.isbn); }}
                      style={s.removeBtn}
                      title="手元から外す（本棚には加えない）"
                    >
                      手元から外す
                    </button>
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>
    </>
  );
}

// 表紙（取れなければ書名の札）。本棚・本を探すと同じ取り方
function Cover({ isbn, cover, title }) {
  const proxy = `${API}/register/cover/${isbn}`;
  const [src, setSrc] = useState(cover || proxy);
  const [failed, setFailed] = useState(false);
  if (failed) return <div style={{ ...s.cover, ...s.coverEmpty }}>{(title || "").slice(0, 14)}</div>;
  return (
    <img
      src={src}
      alt=""
      style={s.cover}
      loading="lazy"
      onError={() => { if (src !== proxy) setSrc(proxy); else setFailed(true); }}
    />
  );
}

const s = {
  unreadToggle: { display: "flex", alignItems: "center", gap: 4, fontSize: 12, color: "#6b5a3e", marginRight: 8, cursor: "pointer" },
  overlay: {
    position: "fixed", top: 0, left: 0, width: "100%", height: "100%",
    transition: "background 0.3s ease", zIndex: 8000,
  },
  panel: {
    position: "fixed", top: 0, right: 0, width: 400, maxWidth: "100vw", height: "100%",
    background: "#fdfcf8", boxShadow: "-8px 0 40px rgba(0,0,0,0.12)",
    transition: "transform 0.35s cubic-bezier(0.4,0,0.2,1)", zIndex: 8001,
    display: "flex", flexDirection: "column", borderLeft: "1px solid #ede8da",
  },
  header: {
    padding: "24px 24px 18px", borderBottom: "1px solid #ede8da",
    display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12,
  },
  title: { margin: 0, fontSize: 16, fontWeight: 700, fontFamily: "serif", color: "#2a1f0e", letterSpacing: "0.04em" },
  sub: { margin: "4px 0 0", fontSize: 12, color: "#9a8b76", lineHeight: 1.6 },
  closeBtn: {
    width: 32, height: 32, flexShrink: 0, borderRadius: "50%", border: "1px solid #e0d8c0", background: "transparent",
    cursor: "pointer", color: "#888", fontSize: 14,
  },
  bar: {
    padding: "10px 20px", background: "#f5f0e8", borderBottom: "1px solid #ede8da",
    display: "flex", alignItems: "center", gap: 8,
  },
  linkBtn: {
    border: "none", background: "none", padding: "4px 2px", color: "#8a7030",
    fontSize: 12.5, fontWeight: 700, cursor: "pointer", fontFamily: "inherit", textDecoration: "underline",
  },
  addBtn: {
    padding: "7px 16px", borderRadius: 999, border: "none", background: "#c9a84c", color: "#fff",
    fontWeight: 700, cursor: "pointer", fontSize: 12.5, fontFamily: "inherit", whiteSpace: "nowrap",
  },
  off: { opacity: 0.5, cursor: "default" },
  message: { padding: "8px 20px", fontSize: 12.5, color: "#2e7d32", background: "#f1f8ee", borderBottom: "1px solid #e1eedb" },
  messageError: { color: "#b3261e", background: "#fdecea", borderBottomColor: "#f5d0cc" },
  list: { overflowY: "auto", flex: 1, padding: 16 },
  empty: { padding: "60px 0", textAlign: "center", fontSize: 13, color: "#b5a890" },
  item: {
    display: "flex", gap: 12, padding: 12, marginBottom: 8, borderRadius: 12, cursor: "pointer",
    background: "#fff", border: "1px solid #ede8da", alignItems: "flex-start",
    transition: "background 0.15s, border-color 0.15s",
  },
  itemOn: { background: "rgba(201,168,76,0.08)", borderColor: "#c9a84c" },
  check: {
    width: 18, height: 18, borderRadius: 5, flexShrink: 0, marginTop: 2,
    border: "2px solid #d0c4a8", display: "flex", alignItems: "center", justifyContent: "center",
  },
  checkOn: { background: "#c9a84c", borderColor: "#c9a84c" },
  cover: {
    width: 48, height: 68, objectFit: "cover", borderRadius: 3, flexShrink: 0,
    background: "#f5f0e8", boxShadow: "0 2px 6px rgba(60,40,10,0.15)",
  },
  coverEmpty: {
    display: "flex", alignItems: "center", justifyContent: "center", textAlign: "center",
    fontSize: 9, color: "#9a8a6a", padding: 3, boxSizing: "border-box", fontFamily: "serif",
  },
  text: { flex: 1, minWidth: 0 },
  bookTitle: {
    fontSize: 13, fontWeight: 700, lineHeight: 1.5, color: "#2a1f0e", fontFamily: "serif",
    display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical", overflow: "hidden",
  },
  authors: { fontSize: 11, color: "#9a8b76", marginTop: 2 },
  removeBtn: {
    marginTop: 6, padding: "2px 10px", borderRadius: 999, border: "1px solid #e8dfcc", background: "#fff",
    color: "#8a7a5a", fontSize: 11, cursor: "pointer", fontFamily: "inherit",
  },
};

export default HandPanel;
