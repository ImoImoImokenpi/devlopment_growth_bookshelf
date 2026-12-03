// 右ペイン「本の詳細」。本棚で1冊タップすると表示される。
//
// 上から: 表紙・書名・著者 → （おすすめで加わった本なら）おすすめの理由
//        → 出版社 / 年 / 寸法（高さ×ページ数）/ 分類 / ジャンル / 内容 → 感想
// 書誌（書名・著者・出版社・発行・版・ページ・分類・件名・シリーズ）は、確定スキーマの知識グラフ
// （/knowledge_graph/book/{isbn}/bibliographic。国立国会図書館の書誌）から取る。
// まだ知識グラフに入っていない本（加えた直後など）は、登録データ（/register/{isbn}）の値を出す。
// 表紙・高さ・ジャンル・内容紹介は知識グラフにないので、登録データから取る。
// 高さは対話のLLMも使うので、寸法の横の「編集」で直せるようにしている。
import { useCallback, useContext, useEffect, useState } from "react";
import { NDC_L1 } from "../../utils/ndc";
import { useShelfWorkspace } from "../../context/ShelfWorkspaceContext";
import { MyBookshelfContext } from "../../context/MyBookshelfContext";

const API = "http://localhost:8000";
const DESCRIPTION_PREVIEW_CHARS = 120;
// 著者の役割（知識グラフの CONTRIBUTED_BY.role）を名前の後ろに添える
const ROLE_SUFFIX = { translator: "訳", editor: "編", illustrator: "絵", supervisor: "監修" };

// 発行日（知識グラフは "2013-12-01" のような日付。NDL の書誌は月までなので年月で出す）
function formatPubDate(v) {
  if (!v) return null;
  const m = /^(\d{4})-(\d{2})-\d{2}$/.exec(v);
  return m ? `${m[1]}年${Number(m[2])}月` : v;
}

export default function BookFocusPanel() {
  const {
    focusIsbn, setFocusIsbn, refreshGrowth,
    connections, showConnections, clearConnections,
  } = useShelfWorkspace();
  const connectionsOn = !!connections;

  // つながりを表示中に別の本を開いたら、その本のつながりに切り替える。詳細を閉じたら消す
  useEffect(() => {
    if (!focusIsbn) { clearConnections(); return; }
    if (connectionsOn && connections.isbn !== focusIsbn) showConnections(focusIsbn);
  }, [focusIsbn]); // eslint-disable-line react-hooks/exhaustive-deps

  const [book, setBook] = useState(null);
  // 確定スキーマの知識グラフの書誌（なければ null で、登録データの値を出す）
  const [bib, setBib] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [coverFailed, setCoverFailed] = useState(false);
  const [showFullDescription, setShowFullDescription] = useState(false);

  const [heightDraft, setHeightDraft] = useState("");
  const [editingHeight, setEditingHeight] = useState(false);
  const [newTag, setNewTag] = useState("");
  const [busy, setBusy] = useState(false);

  const [impression, setImpression] = useState("");
  // 意味づけからのおすすめで加わった本なら、その記録（意味づけ・理由・置き場所）
  const [recommendation, setRecommendation] = useState(null);
  // 本の概要（LLMが書誌の内容紹介文からまとめたもの。持ち主の意味づけとは別に持つ）
  const [summary, setSummary] = useState(null);
  // 読んだ（"read"）・まだ読んでいない（"unread"）。まだ読んでいない本はおすすめの根拠にしない
  const [readStatus, setReadStatus] = useState(null);
  const { fetchBookshelf } = useContext(MyBookshelfContext);
  const [isSaving, setIsSaving] = useState(false);
  const [isSaved, setIsSaved] = useState(false);

  const fetchBook = useCallback(() => {
    if (!focusIsbn) return Promise.resolve();
    return fetch(`${API}/register/${focusIsbn}`)
      .then(res => (res.ok ? res.json() : Promise.reject(new Error("読み込みに失敗しました"))))
      .then(setBook)
      .catch(err => setError(err.message));
  }, [focusIsbn]);

  useEffect(() => {
    if (!focusIsbn) return;
    setBook(null);
    setBib(null);
    setError(null);
    setCoverFailed(false);
    setShowFullDescription(false);
    setEditingHeight(false);
    setNewTag("");
    setIsSaved(false);
    setImpression("");
    setRecommendation(null);
    setSummary(null);
    setReadStatus(null);
    setLoading(true);
    fetchBook().finally(() => setLoading(false));

    let cancelled = false;
    fetch(`${API}/knowledge_graph/book/${focusIsbn}/bibliographic`)
      .then(res => (res.ok ? res.json() : null))
      .then(data => { if (!cancelled) setBib(data); })
      .catch(() => {});
    fetch(`${API}/knowledge_graph/book/${focusIsbn}/basic`)
      .then(res => (res.ok ? res.json() : null))
      .then(basic => {
        if (cancelled) return;
        setImpression(basic?.impression || "");
        setRecommendation(basic?.recommendation || null);
        setSummary(basic?.summary || null);
        setReadStatus(basic?.read_status || null);
      })
      .catch(err => console.error(err));
    return () => { cancelled = true; };
  }, [focusIsbn, fetchBook]);

  const saveHeight = useCallback(async () => {
    const mm = parseInt(heightDraft, 10);
    if (!mm || mm <= 0) return;
    setBusy(true);
    try {
      const res = await fetch(`${API}/register/${focusIsbn}/height`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ height_mm: mm }),
      });
      if (res.ok) { setEditingHeight(false); await fetchBook(); }
    } finally {
      setBusy(false);
    }
  }, [focusIsbn, heightDraft, fetchBook]);

  const addTag = useCallback(async () => {
    const tag = newTag.trim();
    if (!tag) return;
    setBusy(true);
    try {
      const res = await fetch(`${API}/register/${focusIsbn}/genre-tags`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tag }),
      });
      if (res.ok) { setNewTag(""); await fetchBook(); }
    } finally {
      setBusy(false);
    }
  }, [focusIsbn, newTag, fetchBook]);

  const removeTag = useCallback(async (tag) => {
    setBusy(true);
    try {
      const res = await fetch(`${API}/register/${focusIsbn}/genre-tags/${encodeURIComponent(tag)}`, {
        method: "DELETE",
      });
      if (res.ok) await fetchBook();
    } finally {
      setBusy(false);
    }
  }, [focusIsbn, fetchBook]);

  const changeReadStatus = useCallback(async (status) => {
    const before = readStatus;
    setReadStatus(status);
    try {
      const res = await fetch(`${API}/knowledge_graph/book/${focusIsbn}/read-status`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status }),
      });
      if (!res.ok) throw new Error("読んだかどうかを保存できませんでした");
      fetchBookshelf(); // 本棚の「未読」の印を更新する
    } catch (err) {
      setReadStatus(before);
      setError(err.message);
    }
  }, [focusIsbn, readStatus, fetchBookshelf]);

  const saveImpression = useCallback(async () => {
    setIsSaving(true);
    setIsSaved(false);
    try {
      const res = await fetch(`${API}/knowledge_graph/book/${focusIsbn}/impression`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: impression.trim() }),
      });
      if (!res.ok) throw new Error("保存に失敗しました");
      setIsSaved(true);
      refreshGrowth();
    } catch (err) {
      setError(err.message);
    } finally {
      setIsSaving(false);
    }
  }, [focusIsbn, impression, refreshGrowth]);

  if (!focusIsbn) return null;

  const title = bib?.title || book?.title;
  const authors = bib
    ? bib.creators.map(c => (ROLE_SUFFIX[c.role] ? `${c.name}（${ROLE_SUFFIX[c.role]}）` : c.name))
    : (book?.authors || []);
  const publisher = bib ? bib.publisher : book?.publisher;
  const published = bib ? formatPubDate(bib.pub_date) : book?.published_year;
  const pages = bib?.pages || book?.pages;
  const ndc = (bib ? bib.ndc : book?.ndc) || "";
  const ndcLabel = ndc ? NDC_L1[ndc[0]] : null;
  const description = book?.description || "";
  const longDescription = description.length > DESCRIPTION_PREVIEW_CHARS;
  const coverSrc = book?.cover || `${API}/register/cover/${focusIsbn}`;

  return (
    <div style={s.wrap}>
      <div style={s.head}>
        <button style={s.closeBtn} onClick={() => setFocusIsbn(null)} aria-label="閉じる">✕</button>
      </div>

      {loading && !book && <div style={s.status}>読み込み中…</div>}
      {error && <div style={s.statusError}>{error}</div>}

      {book && (
        <div style={s.body}>
          <div style={s.top}>
            {!coverFailed ? (
              <img
                src={coverSrc}
                alt=""
                style={s.cover}
                onError={e => {
                  if (!e.target.dataset.fallback && book.cover) {
                    e.target.dataset.fallback = "1";
                    e.target.src = `${API}/register/cover/${focusIsbn}`;
                  } else {
                    setCoverFailed(true);
                  }
                }}
              />
            ) : (
              <div style={{ ...s.cover, ...s.coverEmpty }}>表紙なし</div>
            )}
            <div style={s.titleBlock}>
              <div style={s.title}>{title || "（書名不明）"}</div>
              {authors.length > 0 && <div style={s.authors}>{authors.join("、")}</div>}
              <button
                style={{ ...s.connBtn, ...(connectionsOn ? s.connBtnOn : {}) }}
                onClick={() => (connectionsOn ? clearConnections() : showConnections(focusIsbn))}
                title="知識グラフの上でこの本とつながっている本を、本棚の上に線で示します"
              >
                {connectionsOn ? "つながりを閉じる" : "つながりを棚で見る"}
              </button>
            </div>
          </div>

          {readStatus && (
            <div style={s.readRow}>
              <div style={s.readSeg} role="group" aria-label="読んだかどうか">
                {[["read", "読んだ"], ["unread", "まだ読んでいない"]].map(([v, label]) => (
                  <button
                    key={v}
                    style={{ ...s.readBtn, ...(readStatus === v ? s.readBtnOn : {}) }}
                    onClick={() => readStatus !== v && changeReadStatus(v)}
                    aria-pressed={readStatus === v}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {readStatus === "unread" && <div style={s.readHint}>まだ読んでいない本は、おすすめの手がかりにしません</div>}
            </div>
          )}

          {recommendation && <RecommendationNote rec={recommendation} />}
          {summary && <SummaryNote summary={summary} />}

          <dl style={s.rows}>
            <Row label="出版社">{publisher || "—"}</Row>
            <Row label="発行">{published || "—"}{bib?.edition ? `　${bib.edition}` : ""}</Row>
            {bib?.series_title && <Row label="シリーズ">{bib.series_title}</Row>}
            <Row label="寸法">
              {editingHeight ? (
                <span style={s.inline}>
                  <input
                    style={s.heightInput}
                    type="number"
                    autoFocus
                    value={heightDraft}
                    onChange={e => setHeightDraft(e.target.value)}
                    onKeyDown={e => e.key === "Enter" && saveHeight()}
                  />
                  mm
                  <button style={s.smallBtn} onClick={saveHeight} disabled={busy}>保存</button>
                  <button style={s.linkBtn} onClick={() => setEditingHeight(false)}>取消</button>
                </span>
              ) : (
                <span style={s.inline}>
                  {book.height_mm ? `${book.height_mm}mm` : "—"} × {pages ? `${pages}ページ` : "—"}
                  <button
                    style={s.linkBtn}
                    onClick={() => { setHeightDraft(String(book.height_mm || "")); setEditingHeight(true); }}
                  >
                    編集
                  </button>
                </span>
              )}
            </Row>
            <Row label="分類">{ndc ? `${ndc}${ndcLabel ? `（${ndcLabel}）` : ""}` : "—"}</Row>
            {bib?.subjects?.length > 0 && <Row label="件名">{bib.subjects.map(x => x.label).join("、")}</Row>}
            <Row label="ジャンル">
              <span style={s.tags}>
                {(book.genre_tags || []).map(g => (
                  <span key={g.tag} style={s.tag}>
                    {g.tag}
                    <button style={s.tagRemove} onClick={() => removeTag(g.tag)} aria-label={`${g.tag}を外す`}>✕</button>
                  </span>
                ))}
                <input
                  style={s.tagInput}
                  placeholder="+ 追加"
                  value={newTag}
                  onChange={e => setNewTag(e.target.value)}
                  onKeyDown={e => e.key === "Enter" && !e.nativeEvent.isComposing && addTag()}
                />
              </span>
            </Row>
            <Row label="内容">
              {description ? (
                <span>
                  {showFullDescription || !longDescription
                    ? description
                    : `${description.slice(0, DESCRIPTION_PREVIEW_CHARS)}…`}
                  {longDescription && (
                    <button style={s.linkBtn} onClick={() => setShowFullDescription(v => !v)}>
                      {showFullDescription ? "閉じる" : "続き"}
                    </button>
                  )}
                </span>
              ) : "—"}
            </Row>
          </dl>
          <div style={s.bibSource}>
            {bib?.ndl_url ? (
              <>書誌: <a href={bib.ndl_url} target="_blank" rel="noreferrer" style={s.bibLink}>国立国会図書館</a></>
            ) : bib ? "書誌: 登録データ（国立国会図書館に書誌がない本）" : "書誌: 登録データ（知識グラフへの取り込み待ち）"}
          </div>

          <div style={s.sectionTitle}>感想</div>
          <textarea
            style={s.textarea}
            value={impression}
            onChange={e => { setImpression(e.target.value); setIsSaved(false); }}
          />
          <div style={s.saveRow}>
            {isSaved && <span style={s.savedHint}>保存しました</span>}
            <button style={s.saveBtn} onClick={saveImpression} disabled={isSaving}>
              {isSaving ? "保存中…" : "保存"}
            </button>
          </div>

        </div>
      )}
    </div>
  );
}

// 本の概要。自動でまとめたものだと分かるように、持ち主の意味づけ・感想とは見た目を分ける
function SummaryNote({ summary }) {
  const from = {
    bibliographic: "書誌の内容紹介", openbd: "openBD の内容紹介", google_books: "Google Books の内容紹介",
    web_search: "ウェブ検索で見つけた紹介ページ",
  }[summary.source];
  return (
    <div style={s.summary}>
      <div style={s.summaryHead}>
        概要<span style={s.summaryAuto}>自動でまとめたもの</span>
      </div>
      {summary.insufficient ? (
        <div style={s.summaryEmpty}>内容紹介の情報が足りず、まとめられませんでした。</div>
      ) : (
        <>
          <div style={s.summaryText}>{summary.summary}</div>
          {summary.keywords?.length > 0 && (
            <div style={s.summaryKeywords}>
              {summary.keywords.map(k => <span key={k} style={s.summaryKeyword}>{k}</span>)}
            </div>
          )}
        </>
      )}
      {from && <div style={s.summaryFrom}>{from}からまとめました</div>}
      {summary.source_urls?.length > 0 && (
        <div style={s.summaryFrom}>
          {summary.source_urls.map((u, i) => {
            let host = u;
            try { host = new URL(u).hostname; } catch { /* URLとして読めなければそのまま出す */ }
            return <a key={u} href={u} target="_blank" rel="noreferrer" style={s.summaryLink}>{i > 0 ? "・" : ""}{host}</a>;
          })}
        </div>
      )}
    </div>
  );
}

// おすすめで加わった本の「おすすめされた理由」
function RecommendationNote({ rec }) {
  const place = rec.anchor_title
    ? `『${rec.anchor_title}』の${rec.side === "left" ? "左" : "右"}`
    : null;
  return (
    <div style={s.rec}>
      <div style={s.recHead}>
        <span style={s.recMark}>✦</span>おすすめで加わった本
        {rec.created_at && <span style={s.recDate}>{rec.created_at}</span>}
      </div>
      {rec.trigger === "request" && (
        <div style={s.recPlace}>対話でのお願い{rec.wish ? `「${rec.wish}」` : ""}に応えて</div>
      )}
      <div style={s.recConcept}>{rec.basis}から</div>
      {rec.aim && <div style={s.recPlace}>{rec.aim}</div>}
      {rec.reason && <div style={s.recReason}>{rec.reason}</div>}
      {(place || rec.placement_reason) && (
        <div style={s.recPlace}>
          置き場所: {place || "—"}{rec.placement_reason ? `。${rec.placement_reason}` : ""}
        </div>
      )}
    </div>
  );
}

function Row({ label, children }) {
  return (
    <div style={s.row}>
      <dt style={s.rowLabel}>{label}</dt>
      <dd style={s.rowValue}>{children}</dd>
    </div>
  );
}

const s = {
  summary: {
    margin: "12px 0 4px", padding: "10px 12px", borderRadius: 10,
    background: "#f6f7f9", border: "1px solid #e6e9ee",
  },
  summaryHead: { fontSize: 12, fontWeight: 700, color: "#5a6270", display: "flex", alignItems: "center", gap: 8 },
  summaryAuto: {
    fontSize: 10.5, fontWeight: 600, color: "#7d8695", background: "#e9ecf1", borderRadius: 999, padding: "1px 8px",
  },
  summaryText: { fontSize: 12.5, color: "#3a3f48", lineHeight: 1.7, marginTop: 6 },
  summaryEmpty: { fontSize: 12, color: "#8a919c", marginTop: 6 },
  summaryKeywords: { display: "flex", flexWrap: "wrap", gap: 4, marginTop: 8 },
  summaryKeyword: { fontSize: 11, color: "#4f5a6a", background: "#fff", border: "1px solid #dfe3ea", borderRadius: 999, padding: "1px 8px" },
  summaryFrom: { fontSize: 10.5, color: "#9aa1ac", marginTop: 6 },
  summaryLink: { color: "#7d8695", textDecoration: "underline" },
  // 右ペイン全体が1つのスクロールになっている（CompanionPanel を参照）
  wrap: { background: "#fff", flexShrink: 0 },
  head: { display: "flex", justifyContent: "flex-end", padding: "12px 14px 0" },
  closeBtn: {
    width: 26, height: 26, borderRadius: "50%", border: "none",
    background: "#f0eee6", color: "#3d3d3a", cursor: "pointer", fontSize: 12, lineHeight: 1,
  },
  body: { padding: "4px 20px 20px" },
  status: { fontSize: 13, color: "#8f8d86", textAlign: "center", padding: "24px 10px" },
  statusError: { fontSize: 13, color: "#c9506a", textAlign: "center", padding: "12px 10px" },

  top: { display: "flex", gap: 16, alignItems: "flex-start", marginBottom: 18 },
  cover: {
    width: 110, height: 156, objectFit: "cover", borderRadius: 6, flexShrink: 0,
    background: "#f0eee6", boxShadow: "0 6px 18px rgba(60,40,10,0.22)",
  },
  coverEmpty: {
    display: "flex", alignItems: "center", justifyContent: "center",
    fontSize: 12, color: "#a3a199", boxShadow: "none",
  },
  titleBlock: { minWidth: 0, paddingTop: 2 },
  title: { fontFamily: "serif", fontSize: 17, fontWeight: 700, color: "#1f1e1d", lineHeight: 1.5 },
  authors: { fontSize: 13, color: "#5e5d59", marginTop: 6, lineHeight: 1.6 },
  connBtn: {
    marginTop: 12, padding: "6px 14px", borderRadius: 999, border: "1px solid #e8b57a",
    background: "#fff7ec", color: "#a8622a", fontSize: 12.5, fontWeight: 700, cursor: "pointer", fontFamily: "inherit",
  },
  connBtnOn: { background: "#ff9d3d", borderColor: "#ff9d3d", color: "#fff" },
  readRow: { margin: "0 0 14px" },
  readSeg: { display: "inline-flex", borderRadius: 999, background: "#f0eee6", padding: 3, gap: 2 },
  readBtn: {
    padding: "5px 14px", borderRadius: 999, border: "none", background: "transparent",
    color: "#73726c", fontSize: 12.5, fontWeight: 600, cursor: "pointer", fontFamily: "inherit",
  },
  readBtnOn: { background: "#fff", color: "#3d3d3a", boxShadow: "0 1px 3px rgba(60,40,10,0.18)" },
  readHint: { fontSize: 11.5, color: "#8f8d86", marginTop: 6 },

  rec: {
    margin: "0 0 16px", padding: "10px 12px", borderRadius: 8,
    background: "#faf9f5", border: "1px dashed #b8923a",
  },
  recHead: {
    display: "flex", alignItems: "center", gap: 5,
    fontSize: 12.5, fontWeight: 700, color: "#8a6a24",
  },
  recMark: { fontSize: 11 },
  recDate: { marginLeft: "auto", fontSize: 11.5, fontWeight: 400, color: "#8f8d86" },
  recConcept: { fontSize: 13, fontWeight: 700, color: "#1f1e1d", marginTop: 6 },
  recReason: { fontSize: 13.5, color: "#3d3d3a", lineHeight: 1.75, marginTop: 4 },
  recPlace: { fontSize: 12, color: "#73726c", lineHeight: 1.6, marginTop: 6 },

  rows: { margin: 0 },
  row: {
    display: "grid", gridTemplateColumns: "64px 1fr", gap: 10,
    padding: "9px 0", borderTop: "1px solid #f0eee6",
  },
  rowLabel: { fontSize: 12.5, color: "#8f8d86", fontWeight: 600, paddingTop: 1 },
  rowValue: { margin: 0, fontSize: 13.5, color: "#1f1e1d", lineHeight: 1.7, minWidth: 0 },
  inline: { display: "inline-flex", alignItems: "center", gap: 6, flexWrap: "wrap" },
  heightInput: {
    width: 64, padding: "3px 6px", borderRadius: 6, border: "1px solid #e6e3da", fontSize: 13,
  },
  smallBtn: {
    padding: "3px 10px", background: "#d97757", color: "#fff",
    border: "none", borderRadius: 6, cursor: "pointer", fontSize: 12,
  },
  linkBtn: {
    marginLeft: 6, fontSize: 12, color: "#73726c", background: "none",
    border: "none", cursor: "pointer", padding: 0, textDecoration: "underline",
  },
  bibSource: { fontSize: 11, color: "#8f8d86", marginTop: 6, textAlign: "right" },
  bibLink: { color: "#8f8d86" },
  tags: { display: "flex", flexWrap: "wrap", gap: 5, alignItems: "center" },
  tag: {
    display: "inline-flex", alignItems: "center", gap: 4,
    fontSize: 12.5, borderRadius: 12, padding: "2px 8px 2px 10px",
    background: "#f0eee6", color: "#5e5d59",
  },
  tagRemove: {
    border: "none", background: "none", cursor: "pointer",
    fontSize: 10, color: "inherit", opacity: 0.6, padding: 0, lineHeight: 1,
  },
  tagInput: {
    fontSize: 12.5, border: "1px dashed #e6e3da", borderRadius: 10,
    padding: "2px 8px", width: 72, outline: "none",
  },

  sectionTitle: { fontSize: 12.5, fontWeight: 600, color: "#8f8d86", margin: "16px 0 6px" },
  textarea: {
    width: "100%", minHeight: 72, padding: 10, borderRadius: 8, border: "1px solid #e6e3da",
    fontSize: 13.5, lineHeight: 1.7, fontFamily: "inherit", resize: "vertical", boxSizing: "border-box",
  },
  saveRow: { display: "flex", justifyContent: "flex-end", alignItems: "center", gap: 10, marginTop: 8 },
  savedHint: { fontSize: 12, color: "#7ab893" },
  saveBtn: {
    padding: "6px 16px", background: "#d97757", color: "#fff",
    border: "none", borderRadius: 999, cursor: "pointer", fontSize: 13, fontWeight: 700,
  },
};
