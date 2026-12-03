// 育つ本棚の見出し列に置く「本棚の切り替え」と「本棚の管理」。
//
//   - 今開いている本棚の名前を押すと一覧が開き、別の本棚を開ける
//   - 「＋ 新しい本棚」で名前を付けて本棚をつくり、そのまま開く
//   - 「試し用」の本棚は名前の横に印を出す。試し用の本棚での対話は評価の書き出しから外す
//   - 「本棚の管理」で名前の変更・試し用の切り替え・削除ができる（削除できるのは本が1冊もない本棚だけ。
//     最初の本棚は中身を残して一覧から外す。本棚が1つだけのときは消せない）
//   - 「利用者」で、ほかの利用者（被験者）の本棚へ切り替える・利用者を加える。研究者の合言葉
//     （RESEARCH_KEY）を毎回入れたときだけ使える（被験者が触ってもほかの人の本棚は開けない）
//
// 切り替えると画面を読み込み直すので、その前に保存待ちの並びを保存する。
import { useContext, useState } from "react";
import { createPortal } from "react-dom";
import { useShelves } from "../../context/ShelvesContext";
import { ShelfWorkspaceContext } from "../../context/ShelfWorkspaceContext";
import { getParticipantId, switchParticipant } from "../../utils/participant";

const API = "http://localhost:8000";

// 画面を読み込み直す前に、保存待ちの並びを保存する（10秒待ってまとめて保存しているため）
function useSaveThen() {
  // 本棚の画面の外（本を探す）では、保存待ちの並びはないのでそのまま進む
  const flushLayoutSync = useContext(ShelfWorkspaceContext)?.flushLayoutSync;
  return async (go) => {
    try { if (flushLayoutSync) await flushLayoutSync(); } catch (err) { console.error("並びを保存できませんでした", err); }
    go();
  };
}

export default function ShelfSwitcher({ compact = false }) {
  const { shelves, activeShelf, activeScopeId, createShelf, openShelf: openNow } = useShelves();
  const saveThen = useSaveThen();
  const openShelf = (scopeId) => saveThen(() => openNow(scopeId));
  const participantId = getParticipantId();
  const [open, setOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [managing, setManaging] = useState(false);
  const [switchingUser, setSwitchingUser] = useState(false);
  const [draft, setDraft] = useState("");
  const [draftTrial, setDraftTrial] = useState(false);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const close = () => { setOpen(false); setCreating(false); setDraft(""); setDraftTrial(false); setError(null); };

  const submitCreate = async (e) => {
    e.preventDefault();
    if (!draft.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const shelf = await createShelf(draft, draftTrial);
      openShelf(shelf.scope_id); // つくった本棚をそのまま開く
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  };

  return (
    <div style={s.wrap}>
      <button style={{ ...s.current, ...(compact ? s.currentCompact : {}), ...(open ? s.currentOpen : {}) }} onClick={() => (open ? close() : setOpen(true))} title="本棚を切り替える">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
          <rect x="3" y="3" width="18" height="18" rx="2" /><line x1="3" y1="9" x2="21" y2="9" /><line x1="3" y1="15" x2="21" y2="15" />
        </svg>
        <span style={s.userTag} title="今の利用者">{participantId}</span>
        <span style={s.currentName}>{activeShelf?.name || "本棚"}</span>
        {activeShelf?.is_trial && <span style={s.trialTag} title="試し用の本棚。ここでの対話は評価の記録から外します">試し用</span>}
        <span style={s.caret}>▾</span>
      </button>

      {/* ナビバー（すりガラスの効果で固定配置の基準になる）の外に出すため、body に描く */}
      {open && createPortal(<div style={s.backdrop} onClick={close} />, document.body)}
      {open && (
        <div style={s.menu}>
          <div style={s.sectionTitle}>本棚</div>
          {shelves.map(shelf => {
            const active = shelf.scope_id === activeScopeId;
            return (
              <button
                key={shelf.id}
                style={{ ...s.item, ...(active ? s.itemActive : {}) }}
                onClick={() => { if (!active) openShelf(shelf.scope_id); else close(); }}
              >
                <span style={s.check}>{active ? "✓" : ""}</span>
                <span style={s.itemName}>{shelf.name}</span>
                {shelf.is_trial && <span style={s.trialTag}>試し用</span>}
                <span style={s.count}>{shelf.book_count}冊</span>
              </button>
            );
          })}

          <div style={s.divider} />
          {creating ? (
            <form onSubmit={submitCreate} style={s.createForm}>
              <input
                autoFocus
                value={draft}
                onChange={e => setDraft(e.target.value)}
                placeholder="本棚の名前（例: 書斎の本棚）"
                maxLength={30}
                style={s.input}
              />
              <label style={s.trialCheck}>
                <input type="checkbox" checked={draftTrial} onChange={e => setDraftTrial(e.target.checked)} />
                試し用にする（評価の記録に入れない）
              </label>
              <div style={s.formRow}>
                <button type="button" style={s.ghostBtn} onClick={() => { setCreating(false); setDraft(""); setError(null); }}>やめる</button>
                <button type="submit" style={{ ...s.primaryBtn, ...(!draft.trim() || busy ? s.btnOff : {}) }} disabled={!draft.trim() || busy}>
                  {busy ? "つくっています…" : "つくって開く"}
                </button>
              </div>
              {error && <div style={s.error}>{error}</div>}
            </form>
          ) : (
            <button style={s.action} onClick={() => setCreating(true)}>＋ 新しい本棚</button>
          )}
          <button style={s.action} onClick={() => { close(); setManaging(true); }}>本棚の管理…</button>

          <div style={s.divider} />
          <div style={s.sectionTitle}>利用者</div>
          <button style={s.action} onClick={() => { close(); setSwitchingUser(true); }} title="研究者用（合言葉が要ります）">
            {participantId} ・ 利用者を切り替える…
          </button>
        </div>
      )}

      {managing && createPortal(<ShelfManager onClose={() => setManaging(false)} />, document.body)}
      {switchingUser && createPortal(<ParticipantSwitcher onClose={() => setSwitchingUser(false)} />, document.body)}
    </div>
  );
}

// 本棚の管理（名前の変更・削除・開く）
function ShelfManager({ onClose }) {
  const { shelves, activeScopeId, renameShelf, setShelfTrial, deleteShelf, openShelf: openNow } = useShelves();
  const saveThen = useSaveThen();
  const openShelf = (scopeId) => saveThen(() => openNow(scopeId));
  const [editingId, setEditingId] = useState(null);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState(null);
  const [busyId, setBusyId] = useState(null);

  const startEdit = (shelf) => { setEditingId(shelf.id); setDraft(shelf.name); setError(null); };

  const saveName = async (e, shelf) => {
    e.preventDefault();
    if (!draft.trim()) return;
    setBusyId(shelf.id);
    try {
      await renameShelf(shelf.id, draft);
      setEditingId(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  const toggleTrial = async (shelf) => {
    setBusyId(shelf.id);
    setError(null);
    try {
      await setShelfTrial(shelf.id, !shelf.is_trial);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  const remove = async (shelf) => {
    const ok = window.confirm(shelf.is_default
      ? `「${shelf.name}」を一覧から消します。よろしいですか？`
      : `「${shelf.name}」を消します。\n` +
        "この本棚でした対話・意味づけ・おすすめの記録も一緒に消え、元に戻せません。よろしいですか？"
    );
    if (!ok) return;
    setBusyId(shelf.id);
    setError(null);
    try {
      await deleteShelf(shelf.id);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div style={s.overlay} onClick={onClose}>
      <div style={s.modal} onClick={e => e.stopPropagation()} role="dialog" aria-label="本棚の管理">
        <div style={s.modalHead}>
          <div style={s.modalTitle}>本棚の管理</div>
          <button style={s.closeBtn} onClick={onClose} aria-label="閉じる">×</button>
        </div>
        <p style={s.note}>
          本棚ごとに、本の並び・意味づけ・対話・おすすめが分かれています。
          消せるのは、本が1冊もない本棚だけです。
          「試し用」にした本棚での対話は、評価の記録に入れません（練習や動作の確認に使ってください）。
        </p>

        <div style={s.list}>
          {shelves.map(shelf => {
            const active = shelf.scope_id === activeScopeId;
            const canDelete = shelf.book_count === 0 && shelves.length > 1;
            const deleteTip = shelf.book_count > 0
              ? "本が残っている本棚は消せません。先に本をすべて外してください"
              : shelves.length <= 1 ? "本棚が1つだけのときは消せません" : "この本棚を消す";
            return (
              <div key={shelf.id} style={{ ...s.row, ...(active ? s.rowActive : {}) }}>
                {editingId === shelf.id ? (
                  <form onSubmit={e => saveName(e, shelf)} style={s.rowForm}>
                    <input autoFocus value={draft} onChange={e => setDraft(e.target.value)} maxLength={30} style={s.input} />
                    <button type="button" style={s.ghostBtn} onClick={() => setEditingId(null)}>やめる</button>
                    <button type="submit" style={{ ...s.primaryBtn, ...(!draft.trim() ? s.btnOff : {}) }} disabled={!draft.trim() || busyId === shelf.id}>保存</button>
                  </form>
                ) : (
                  <>
                    <div style={s.rowMain}>
                      <div style={s.rowName}>
                        {shelf.name}
                        {active && <span style={s.tag}>開いている本棚</span>}
                        {shelf.is_trial && <span style={s.trialTag}>試し用</span>}
                      </div>
                      <div style={s.rowMeta}>
                        {shelf.book_count}冊
                        {shelf.created_at ? ` ・ ${shelf.created_at.slice(0, 10)}につくった` : ""}
                      </div>
                    </div>
                    <div style={s.rowActions}>
                      {!active && <button style={s.smallBtn} onClick={() => openShelf(shelf.scope_id)}>開く</button>}
                      <button style={s.smallBtn} onClick={() => startEdit(shelf)}>名前を変える</button>
                      <button
                        style={{ ...s.smallBtn, ...(busyId === shelf.id ? s.btnOff : {}) }}
                        onClick={() => toggleTrial(shelf)}
                        disabled={busyId === shelf.id}
                        title={shelf.is_trial ? "実験の本棚に戻す（これからの対話を評価の記録に入れる）" : "試し用にする（ここでの対話を評価の記録に入れない）"}
                      >{shelf.is_trial ? "試し用をやめる" : "試し用にする"}</button>
                      <button
                        style={{ ...s.smallBtn, ...s.dangerBtn, ...(!canDelete || busyId === shelf.id ? s.btnOff : {}) }}
                        onClick={() => canDelete && remove(shelf)}
                        disabled={!canDelete || busyId === shelf.id}
                        title={deleteTip}
                      >消す</button>
                    </div>
                  </>
                )}
              </div>
            );
          })}
        </div>
        {error && <div style={s.error}>{error}</div>}
      </div>
    </div>
  );
}

// 利用者の切り替え（研究者用）。合言葉はこのブラウザに覚えない（被験者が続けて切り替えられないように）。
async function researchCall(key, path, init = {}) {
  const res = await fetch(`${API}${path}`, {
    ...init,
    // ヘッダには ISO-8859-1 の文字しか入らないので、日本語の合言葉も通るように URL エンコードして送る
    headers: { "Content-Type": "application/json", "X-Research-Key": encodeURIComponent(key) },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `うまくいきませんでした (${res.status})`);
  return data;
}

function ParticipantSwitcher({ onClose }) {
  const saveThen = useSaveThen();
  const current = getParticipantId();
  const [key, setKey] = useState("");
  const [people, setPeople] = useState(null);   // 合言葉が通るまでは null
  const [draft, setDraft] = useState("");
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const run = async (fn) => {
    setBusy(true);
    setError(null);
    try { await fn(); } catch (err) { setError(err.message); } finally { setBusy(false); }
  };

  const unlock = (e) => {
    e.preventDefault();
    if (!key || busy) return;
    run(async () => setPeople((await researchCall(key, "/research/participants")).participants || []));
  };

  const go = (pid) => {
    if (pid === current) return onClose();
    saveThen(() => {
      try { switchParticipant(pid); } catch (err) { setError(err.message); }
    });
  };

  const add = (e) => {
    e.preventDefault();
    if (!draft.trim() || busy) return;
    run(async () => {
      const p = await researchCall(key, "/research/participants", {
        method: "POST", body: JSON.stringify({ participant_id: draft }),
      });
      go(p.participant_id);   // 加えた利用者の本棚をそのまま開く
    });
  };

  return (
    <div style={s.overlay} onClick={onClose}>
      <div style={s.modal} onClick={e => e.stopPropagation()} role="dialog" aria-label="利用者の切り替え">
        <div style={s.modalHead}>
          <div style={s.modalTitle}>利用者の切り替え（研究者用）</div>
          <button style={s.closeBtn} onClick={onClose} aria-label="閉じる">×</button>
        </div>
        <p style={s.note}>
          今の利用者は <b>{current}</b> です。利用者ごとに、本棚・意味づけ・対話・おすすめが分かれています。
          切り替えると、その利用者が前に開いていた本棚を開きます。
        </p>

        {people === null ? (
          <form onSubmit={unlock} style={s.rowForm}>
            <input
              autoFocus type="password" value={key} onChange={e => setKey(e.target.value)}
              placeholder="研究者用の合言葉" style={s.input} autoComplete="off"
            />
            <button type="submit" style={{ ...s.primaryBtn, ...(!key || busy ? s.btnOff : {}) }} disabled={!key || busy}>
              {busy ? "確かめています…" : "確かめる"}
            </button>
          </form>
        ) : (
          <>
            <div style={s.list}>
              {people.map(p => {
                const active = p.participant_id === current;
                return (
                  <div key={p.participant_id} style={{ ...s.row, ...(active ? s.rowActive : {}) }}>
                    <div style={s.rowMain}>
                      <div style={s.rowName}>
                        {p.participant_id}
                        {active && <span style={s.tag}>今の利用者</span>}
                      </div>
                      <div style={s.rowMeta}>
                        本棚 {p.shelves.length || 1}つ ・ {p.book_count}冊
                        {p.shelves.length > 0 && ` ・ ${p.shelves.map(sh => sh.name + (sh.is_trial ? "（試し用）" : "")).join("、")}`}
                      </div>
                    </div>
                    <div style={s.rowActions}>
                      {!active && <button style={s.smallBtn} onClick={() => go(p.participant_id)}>開く</button>}
                    </div>
                  </div>
                );
              })}
            </div>
            <form onSubmit={add} style={{ ...s.rowForm, marginTop: 14 }}>
              <input
                value={draft} onChange={e => setDraft(e.target.value)} maxLength={32}
                placeholder="新しい利用者のID（例: P05）" style={s.input}
              />
              <button type="submit" style={{ ...s.primaryBtn, ...(!draft.trim() || busy ? s.btnOff : {}) }} disabled={!draft.trim() || busy}>
                加えて開く
              </button>
            </form>
          </>
        )}
        {error && <div style={s.error}>{error}</div>}
      </div>
    </div>
  );
}

const s = {
  userTag: {
    flexShrink: 0, padding: "1px 8px", borderRadius: 999, background: "#f0eee6", color: "#5e5d59",
    fontSize: 11, fontWeight: 700, whiteSpace: "nowrap",
  },
  trialTag: {
    flexShrink: 0, padding: "1px 8px", borderRadius: 999, background: "#e8f0fb", color: "#3b6fb6",
    fontSize: 11, fontWeight: 700, whiteSpace: "nowrap",
  },
  trialCheck: { display: "flex", alignItems: "center", gap: 6, fontSize: 12, color: "#5e5d59", margin: "8px 0 2px" },
  wrap: { position: "relative" },
  current: {
    display: "inline-flex", alignItems: "center", gap: 8, height: 40, padding: "0 14px",
    borderRadius: 10, border: "1px solid #dedbd1", background: "#fff", color: "#3d3d3a",
    fontSize: 13.5, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", maxWidth: 240,
  },
  currentOpen: { background: "#f0eee6", color: "#5e5d59" },
  currentName: { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
  caret: { fontSize: 10, color: "#8f8d86" },
  backdrop: { position: "fixed", inset: 0, zIndex: 999 },
  currentCompact: { height: 34, fontSize: 13, padding: "0 12px" },
  menu: {
    position: "absolute", top: "calc(100% + 8px)", right: 0, zIndex: 1000, minWidth: 260,
    background: "#faf9f5", border: "1px solid #e6e3da", borderRadius: 14, padding: "12px",
    boxShadow: "0 8px 32px rgba(0,0,0,0.12)", display: "flex", flexDirection: "column", gap: 2,
  },
  sectionTitle: { fontSize: 10, fontWeight: 700, color: "#8f8d86", letterSpacing: "0.1em", margin: "0 0 4px 6px" },
  item: {
    display: "flex", alignItems: "center", gap: 8, width: "100%", padding: "8px 10px",
    border: "none", borderRadius: 8, background: "transparent", color: "#3d3d3a",
    fontSize: 13, fontWeight: 600, cursor: "pointer", textAlign: "left", fontFamily: "inherit",
  },
  itemActive: { background: "#f0eee6" },
  check: { width: 14, color: "#5e5d59", fontWeight: 700 },
  itemName: { flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" },
  count: { fontSize: 11.5, color: "#8f8d86", fontWeight: 500 },
  divider: { height: 1, background: "#e6e3da", margin: "8px 0" },
  action: {
    width: "100%", padding: "8px 10px", border: "none", borderRadius: 8, background: "transparent",
    color: "#5e5d59", fontSize: 13, fontWeight: 700, cursor: "pointer", textAlign: "left", fontFamily: "inherit",
  },
  createForm: { display: "flex", flexDirection: "column", gap: 8, padding: "4px 4px 6px" },
  formRow: { display: "flex", justifyContent: "flex-end", gap: 6 },
  input: {
    flex: 1, minWidth: 0, padding: "8px 10px", borderRadius: 8, border: "1px solid #dedbd1",
    fontSize: 13, fontFamily: "inherit", background: "#fff", color: "#3d3d3a",
  },
  primaryBtn: {
    padding: "7px 14px", borderRadius: 10, border: "none", background: "#d97757", color: "#fff",
    fontSize: 12.5, fontWeight: 700, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  ghostBtn: {
    padding: "7px 12px", borderRadius: 999, border: "1px solid #dedbd1", background: "#fff", color: "#5e5d59",
    fontSize: 12.5, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  btnOff: { opacity: 0.45, cursor: "default" },
  error: { color: "#c9506a", fontSize: 12, marginTop: 8 },
  overlay: {
    position: "fixed", inset: 0, zIndex: 3000, background: "rgba(40,30,15,0.35)",
    display: "flex", alignItems: "center", justifyContent: "center", padding: 16,
  },
  modal: {
    width: "min(560px, 100%)", maxHeight: "80vh", overflowY: "auto", boxSizing: "border-box",
    background: "#faf9f5", borderRadius: 16, padding: "20px 22px", boxShadow: "0 16px 48px rgba(0,0,0,0.25)",
  },
  modalHead: { display: "flex", alignItems: "center", justifyContent: "space-between" },
  modalTitle: { fontSize: 16, fontWeight: 700, color: "#3d3d3a" },
  closeBtn: { border: "none", background: "transparent", fontSize: 22, color: "#8f8d86", cursor: "pointer", lineHeight: 1 },
  note: { fontSize: 12.5, color: "#73726c", lineHeight: 1.6, margin: "8px 0 14px" },
  list: { display: "flex", flexDirection: "column", gap: 8 },
  row: {
    display: "flex", alignItems: "center", gap: 12, padding: "12px 14px",
    border: "1px solid #e6e3da", borderRadius: 12, background: "#fff", flexWrap: "wrap",
  },
  rowActive: { borderColor: "#dedbd1", background: "#faf9f5" },
  rowMain: { flex: 1, minWidth: 140 },
  rowName: { fontSize: 14, fontWeight: 700, color: "#3d3d3a", display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" },
  rowMeta: { fontSize: 11.5, color: "#8f8d86", marginTop: 2 },
  tag: { fontSize: 10.5, fontWeight: 700, color: "#5e5d59", background: "#f0eee6", borderRadius: 999, padding: "2px 8px" },
  rowActions: { display: "flex", gap: 6, flexWrap: "wrap" },
  rowForm: { display: "flex", gap: 6, width: "100%", alignItems: "center" },
  smallBtn: {
    padding: "6px 12px", borderRadius: 999, border: "1px solid #dedbd1", background: "#fff", color: "#5e5d59",
    fontSize: 12, fontWeight: 600, cursor: "pointer", fontFamily: "inherit", whiteSpace: "nowrap",
  },
  dangerBtn: { color: "#c9506a", borderColor: "#f0c8d0" },
};
