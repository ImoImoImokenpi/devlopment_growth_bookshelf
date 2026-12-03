// 推薦のロジック（研究者用）。1回の推薦（RecommendationRun）が、どの意味づけから、どの経路で、
// どんな得点で選ばれ、LLM の提案がどう検証されたかを、段階A〜D の順に見せる。
// 新しいタブで開く: /research/recommendations?user=P00-S3&run=…（rec=推薦の id でも開ける）
// データは /recommendations/runs（routers/recommendations.py）、中身は graph/kg/recommender.py の trace。
import { Fragment, useCallback, useEffect, useMemo, useState } from "react";

const API = "http://localhost:8000";

const STATUS = {
  ok: { label: "推薦あり", color: "#3d7a2a" },
  none_valid: { label: "検証を通った推薦なし", color: "#a46a00" },
  no_seeds: { label: "起点の意味づけなし", color: "#8a7a5a" },
  no_candidates: { label: "候補なし", color: "#8a7a5a" },
  llm_error: { label: "LLM の出力エラー", color: "#b3261e" },
  error: { label: "エラー", color: "#b3261e" },
};
const REL = {
  VALUES: "価値観（value）", EVOKES: "思い起こす（evocation）", GROUPED_AS: "まとまり（group）",
  CONNECTED_BECAUSE: "つながり（connection）", WRITTEN_BY: "著者", HAS_SUBJECT: "件名", CLASSIFIED_AS: "分類",
  HAS_WORD: "テーマの言葉", TITLE_HAS: "書名に含む",
  ALIGNED_WITH: "観点の件名（推定）", HAS_TERM: "観点の検索語（推定）", MATCHES: "検索語を含む",
  HAS_FACET: "観点（推定）", PART_OF_SERIES: "シリーズ",
  DESCRIPTION: "内容紹介",
};
const NODE = {
  User: { label: "利用者", color: "#e08a2e" }, Theme: { label: "テーマ", color: "#8a5cc8" },
  Book: { label: "本", color: "#8a6238" }, Person: { label: "著者", color: "#3b78c4" },
  Subject: { label: "件名", color: "#2a9a8e" }, NDC: { label: "分類", color: "#4f9a3a" },
  Word: { label: "言葉", color: "#c0508a" }, Term: { label: "検索語", color: "#c0508a" },
  Facet: { label: "観点", color: "#d08a2e" }, Series: { label: "シリーズ", color: "#6a7a3a" },
};
const RESPONSE = { accepted: "棚に加えた", rejected: "いらない", moved: "別の場所に置いた" };
const SKIP_SELECT = {
  author_overlap: "著者が重なる", same_anchor: "同じ起点が多い", cherished_anchor: "思い入れの起点が多い",
  not_reached: "選ばなかった",
};
const RESULT = {
  accepted: { label: "採用", color: "#3d7a2a" }, discarded: { label: "捨てた", color: "#b3261e" },
  duplicate: { label: "重複", color: "#8a7a5a" }, not_evaluated: { label: "数が足りたので見ていない", color: "#8a7a5a" },
  template: { label: "テンプレートで出した", color: "#6b5aa6" },
};
const SKIPPED = {
  max_seed_nodes: "探していない（数の上限）",
  enough_without_ndc: "探していない（著者・件名で足りた）",
};
const DROPPED = {
  owned: "所持したことがある", rejected: "「いらない」と答えた", pending: "推薦した本（答えを待つ）",
  same_title_as_owned: "手持ちと同じ書名", lacks_node: "その書誌ノード・言葉を持っていない（訳者など）",
  author_cap: "同じ著者の上限を超えた",
  over_keep_per_node: "1つのノードで残す冊数を超えた（古い本）",
  low_fit: "意味の経路だけで、内容紹介が意味づけに合わない（min_fit 未満）",
  over_keep: "1つのノード・観点から残す冊数を超えた（古い本）",
};

// 研究者用の API は合言葉（ヘッダ X-Research-Key。backend/researcher.py）が要る。
// 最初に一度だけ入力してもらい、このタブの間だけ覚えておく（sessionStorage）。違っていたら（403）入力し直してもらう。
// ブラウザに残すと、同じブラウザを使う参加者が研究者用ページやほかの人の本棚を開けてしまうので、localStorage には置かない
const KEY_STORE = "researchKey";
try { localStorage.removeItem(KEY_STORE); } catch { /* 前の版が localStorage に残した合言葉を消す */ }
function researchKey(ask) {
  let k = null;
  try { k = sessionStorage.getItem(KEY_STORE); } catch { /* 覚えられなくても、その場で入力してもらう */ }
  if (!k || ask) {
    k = window.prompt("研究者用の合言葉を入力してください") || "";
    try { sessionStorage.setItem(KEY_STORE, k); } catch { /* 同上 */ }
  }
  return k;
}

async function call(path, init, failText, retry = true) {
  const res = await fetch(`${API}${path}`, {
    // ヘッダには ISO-8859-1 の文字しか入らないので、日本語の合言葉も通るように URL エンコードして送る
    ...init, headers: { ...(init.headers || {}), "X-Research-Key": encodeURIComponent(researchKey(false)) },
  });
  if (res.status === 403 && retry) {
    researchKey(true);
    return call(path, init, failText, false);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `${failText} (${res.status})`);
  return data;
}

function postJson(path, body) {
  return call(path, { method: "POST", headers: { "Content-Type": "application/json" },
                      body: JSON.stringify(body ?? {}) }, "できませんでした");
}

function getJson(path) {
  return call(path, {}, "読み込めませんでした");
}

const fmt = (v, d = 3) => (typeof v === "number" ? (Math.abs(v) < 0.5 * 10 ** -d ? 0 : v).toFixed(d) : "—");
const when = (iso) => (iso ? new Date(iso).toLocaleString("ja-JP") : "");

export default function RecommendationTrace() {
  const params = useMemo(() => new URLSearchParams(window.location.search), []);
  const [users, setUsers] = useState([]);
  const [user, setUser] = useState(params.get("user") || "");
  const [runs, setRuns] = useState([]);
  const [runId, setRunId] = useState(params.get("run") || null);
  const [run, setRun] = useState(null);
  const [error, setError] = useState(null);
  const [startedAt, setStartedAt] = useState(null);       // この利用者の実験開始の時刻（なければ null）
  const [includePractice, setIncludePractice] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startNote, setStartNote] = useState(null);
  const focusRec = params.get("rec");

  useEffect(() => { document.title = "推薦のロジック（研究者用）"; }, []);
  const loadUsers = useCallback(() => {
    getJson("/research/users").then(d => setUsers(d.users || [])).catch(() => {});
  }, []);
  useEffect(() => { loadUsers(); }, [loadUsers]);

  // rec=推薦の id で開いたときは、その推薦の回を開く
  useEffect(() => {
    if (!focusRec || runId) return;
    getJson(`/recommendations/${focusRec}/run`).then(d => setRunId(d.run_id)).catch(e => setError(e.message));
  }, [focusRec, runId]);

  const loadRuns = useCallback(async () => {
    try {
      const q = new URLSearchParams({ ...(user ? { user_id: user } : {}), ...(includePractice ? { include_practice: "true" } : {}) });
      const d = await getJson(`/recommendations/runs?${q}`);
      setRuns(d.runs || []);
      setStartedAt(d.experiment_started_at || null);
      if (!user) setUser(d.user_id);
      setRunId(prev => prev || d.runs?.[0]?.id || null);
    } catch (e) {
      setError(e.message);
    }
  }, [user, includePractice]);
  useEffect(() => { loadRuns(); }, [loadRuns]);

  // 「この本棚で実験を始める」（routers/research.py）。何も消さずに、今の並びだけの状態から始め直す
  const startExperiment = async () => {
    const ok = window.confirm([
      `${user} の実験を、今から始めます。`,
      "",
      "・今の本棚の並びを、実験の最初の配置として記録し直します（それまでの並びは履歴として残ります）",
      "・これまでの意味づけ・対話・推薦は練習として扱い、対話の材料・推薦・この画面の一覧には使いません",
      "・前の版の仮置きの本が本棚に残っていれば外します",
      "",
      "何も削除しません。もう一度押すと、その時刻から始め直します。始めますか？",
    ].join("\n"));
    if (!ok) return;
    setStarting(true); setStartNote(null); setError(null);
    try {
      const r = await postJson("/research/experiment/start", { user_id: user });
      setStartNote(`実験を始めました（並び ${r.placed}冊を記録し直し、練習の意味づけ ${r.meanings}件・推薦 ${r.withdrawn}件を練習として区切りました）`);
      setRunId(null);
      loadUsers();
      await loadRuns();
    } catch (e) {
      setError(e.message);
    } finally {
      setStarting(false);
    }
  };

  useEffect(() => {
    if (!runId) { setRun(null); return; }
    setRun(null);
    getJson(`/recommendations/runs/${runId}`).then(setRun).catch(e => setError(e.message));
    const q = new URLSearchParams({ ...(user ? { user } : {}), run: runId });
    window.history.replaceState(null, "", `?${q}`);
  }, [runId, user]);

  return (
    <div style={s.page}>
      <header style={s.header}>
        <div>
          <div style={s.h1}>推薦のロジック <span style={s.tag}>研究者用</span></div>
          <div style={s.sub}>1回の推薦が、どの意味づけから、どの経路で、どんな得点で選ばれ、LLM の提案がどう検証されたか</div>
        </div>
        <label style={s.userPick}>
          利用者
          <select style={s.select} value={user} onChange={e => { setUser(e.target.value); setRunId(null); }}>
            {[...new Set([user, ...users.map(u => u.user_id)])].filter(Boolean).map(u => {
              const info = users.find(x => x.user_id === u);
              return <option key={u} value={u}>{u}{info ? `（${info.condition}・${info.experiment_started_at ? "実験中" : "未開始"}）` : ""}</option>;
            })}
          </select>
        </label>
      </header>
      <div style={s.expBar}>
        <span>
          実験開始: {startedAt ? <b>{when(startedAt)}</b> : <span style={s.muted}>まだ始めていません（記録はすべて表示しています）</span>}
        </span>
        <label style={s.practice}>
          <input type="checkbox" checked={includePractice} onChange={e => setIncludePractice(e.target.checked)} disabled={!startedAt} />
          練習の記録も表示
        </label>
        <button style={s.startBtn} onClick={startExperiment} disabled={!user || starting}>
          {starting ? "始めています…" : startedAt ? "実験を始め直す" : "この本棚で実験を始める"}
        </button>
      </div>
      {startNote && <div style={s.okNote}>{startNote}</div>}
      {error && <div style={s.error}>{error}</div>}
      <div style={s.body}>
        <nav style={s.side}>
          <div style={s.sideHead}>推薦の回（新しい順）</div>
          {runs.length === 0 && <div style={s.muted}>まだ推薦の記録がありません</div>}
          {runs.map(r => {
            const st = STATUS[r.status] || { label: r.status, color: "#555" };
            const practice = startedAt && new Date(r.created_at) < new Date(startedAt);
            return (
              <button key={r.id} style={{ ...s.runItem, ...(r.id === runId ? s.runItemOn : {}), ...(practice ? s.runPractice : {}) }}
                onClick={() => setRunId(r.id)}>
                <div style={s.runWhen}>{when(r.created_at)}{practice && <span style={s.practiceTag}>練習</span>}</div>
                <div style={s.runMeta}>
                  <span style={{ ...s.dot, background: st.color }} />{st.label}・{r.recommendations}冊
                  <span style={s.cond}>{r.condition}</span>
                </div>
              </button>
            );
          })}
        </nav>
        <main style={s.main}>
          {!runId && <div style={s.muted}>左から推薦の回を選んでください</div>}
          {runId && !run && !error && <div style={s.muted}>読み込んでいます…</div>}
          {run && <RunView run={run} focusRec={focusRec} />}
        </main>
      </div>
    </div>
  );
}

// ------------------------------------------------------------ 1回分
function RunView({ run, focusRec }) {
  const t = run.trace || {};
  const labels = t.labels || {};
  const meanings = t.meanings || {};
  const ranked = t.ranked || [];
  const rounds = t.rounds || [];
  const settings = t.settings || {};
  const st = STATUS[run.status] || { label: run.status, color: "#555" };
  const legacy = !t.candidates && (t.seed_nodes || t.rounds?.some(r => r.proposals));   // 2026-11-19 より前の記録
  const cand = t.candidates || {};
  const nodes = cand.nodes || [];
  const facets = t.facets || [];
  const match = t.match || {};
  const judgments = t.judgments || [];
  const dropped = Object.values(cand.dropped || {}).reduce((a, b) => a + b, 0);
  const sens = t.sensitivity || {};
  const titleOf = (isbn) => labels[`Book:${isbn}`] || isbn;

  const steps = [
    { name: "A 起点", main: `${(t.seeds || []).length} 冊`, note: `観点 ${facets.length} 個` },
    { name: "A 候補", main: `${(cand.found ?? 0) - (cand.merged_same_title ?? 0)} 冊`, note: `除いた ${dropped} 件・同じ書名をまとめた ${cand.merged_same_title ?? 0} 件` },
    { name: "B 照合", main: match.skipped ? "しない" : `${match.stage2_pass ?? 0} / ${match.meaning_only ?? 0} 冊`,
      note: match.skipped ? `条件 ${match.skipped}` : `意味の道だけの候補: 第1段 ${match.stage1_pass ?? 0} 冊 → 第2段「あり」${match.stage2_pass ?? 0} 冊` },
    { name: "C 選択", main: `${(t.mmr_order || []).length} 冊に順番`, note: `関連度 = 正規化した項の平均・MMR λ=${settings.mmr_lambda}` },
    { name: "C 理由", main: `${rounds.filter(r => r.result === "accepted").length} 冊`, note: `書かせた ${rounds.filter(r => r.attempt).length} 回・入れ替え ${rounds.filter(r => r.result === "replaced").length} 冊` },
    { name: "D 配置", main: `${run.recommendations.length} 冊`, note: "検証を通った推薦だけ" },
  ];

  return (
    <>
      <section style={s.card}>
        <div style={s.runTitle}>
          {when(run.created_at)}　<span style={{ ...s.badge, background: st.color }}>{st.label}</span>
          <span style={s.cond}>条件 {run.condition}</span>
          <span style={s.mono}>{run.id}</span>
        </div>
        {run.error && <div style={s.error}>{run.error}</div>}
        {legacy
          ? <div style={s.note}>前の版（2026-11-19 の改訂より前）の記録です。推薦した本と設定だけを出します。</div>
          : (
            <div style={s.flow}>
              {steps.map((x, i) => (
                <Fragment key={x.name}>
                  {i > 0 && <div style={s.flowArrow}>→</div>}
                  <div style={s.flowStep}>
                    <div style={s.flowName}>{x.name}</div>
                    <div style={s.flowMain}>{x.main}</div>
                    <div style={s.flowNote}>{x.note}</div>
                  </div>
                </Fragment>
              ))}
            </div>
          )}
      </section>

      <section style={s.card}>
        <h2 style={s.h2}>推薦した本と、その根拠</h2>
        {run.recommendations.length === 0 && <div style={s.muted}>この回は推薦がありません</div>}
        {run.recommendations.map(r => {
          const c = ranked.find(x => x.isbn === r.isbn);
          const path = c?.paths.find(p => p.anchor_isbn === r.anchor_isbn && r.grounding.some(g => p.relations.includes(g)))
            || c?.paths.find(p => p.anchor_isbn === r.anchor_isbn) || c?.paths[0];
          return (
            <div key={r.id} style={{ ...s.rec, ...(r.id === focusRec ? s.recFocus : {}) }}>
              <div style={s.recHead}>
                <span style={s.rank}>{r.rank}</span>
                <span style={s.recTitle}>『{r.title}』</span>
                <span style={s.muted}>{c?.authors?.join("、")}</span>
                <span style={{ ...s.badge, background: r.response ? "#6b5a3e" : "#b5a98a" }}>
                  {r.response ? RESPONSE[r.response] || r.response : "配置した"}
                </span>
              </div>
              <div style={s.reason}><Highlight text={r.reason_text} quote={r.quoted_text} /></div>
              <div style={s.label}>起点: 『{titleOf(r.anchor_isbn)}』の右隣に配置</div>
              {path && <><div style={s.label}>経路</div><PathChain path={path} labels={labels} meanings={meanings} grounding={r.grounding} /></>}
              <div style={s.label}>根拠にした関係（LLM が示し、サーバーが検証した）</div>
              {r.grounding.map(g => <Grounding key={g} id={g} meaning={meanings[g]} quote={r.quoted_text} />)}
              {c?.normalized && <><div style={s.label}>得点</div><ScoreBar c={c} /></>}
            </div>
          );
        })}
      </section>

      {!legacy && (
        <>
          <section style={s.card}>
            <h2 style={s.h2}>段階A 書誌の道（起点の本の書誌ノード）</h2>
            <div style={s.note}>ノードごとに NDL を探し、そのノードを本当に持つ本を出版年の新しい順に {settings.keep_per_node} 冊まで残す。分類は候補が {settings.ndc_only_when_fewer_than} 冊に満たないときだけ。NDL の総件数は書誌的な近さの idf に使う。</div>
            <table style={s.table}>
              <thead><tr>{["書誌ノード", "起点の本", "NDL の総件数", "取った", "残した"].map(h => <th key={h} style={s.th}>{h}</th>)}</tr></thead>
              <tbody>
                {nodes.map(n => (
                  <tr key={n.node} style={n.searched ? undefined : s.rowOff}>
                    <td style={s.td}><NodeChip id={n.node} labels={labels} /></td>
                    <td style={s.td}>{(n.anchors || []).map(a => `『${titleOf(a)}』`).join(" ")}</td>
                    <td style={s.tdNum}>{n.total ?? "—"}</td>
                    <td style={s.tdNum}>{n.searched ? (n.error ? <span style={s.err}>失敗</span> : `${n.hits}件`) : (SKIPPED[n.skipped] || "探していない")}</td>
                    <td style={s.tdNum}>{n.searched ? n.kept : ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {dropped > 0 && (
              <div style={s.chips}>
                除いた本: {Object.entries(cand.dropped).filter(([, v]) => v).map(([k, v]) => <span key={k} style={s.chip}>{DROPPED[k] || k} {v}件</span>)}
              </div>
            )}
          </section>

          <section style={s.card}>
            <h2 style={s.h2}>段階A 意味の道（観点ごと）</h2>
            <div style={s.note}>観点は本人が確認していない（候補探しにだけ使い、理由の根拠と得点には使わない）。1つの観点から {settings.per_facet_k} 冊まで残す。</div>
            {facets.length === 0 && <div style={s.muted}>観点がありません</div>}
            {facets.map(f => (
              <div key={f.facet} style={s.round}>
                <div style={s.roundHead}>{f.label || f.facet}　残した {f.kept} 冊</div>
                {f.queries.map((q, i) => (
                  <div key={i} style={s.muted}>
                    <NodeChip id={q.node} labels={labels} /> {q.index === "Title" ? "書名" : "件名"}で探した: {q.error ? <span style={s.err}>失敗</span> : `${q.hits}件（総件数 ${q.total ?? "—"}）`}
                  </div>
                ))}
              </div>
            ))}
          </section>

          <section style={s.card}>
            <h2 style={s.h2}>段階B 照合（本人の言葉と内容紹介）</h2>
            <div style={s.note}>意味の道だけで来た候補は、第1段（埋め込み。下限 {settings.stage1_floor}・意味づけごとに上位 {settings.stage1_keep} 冊）と第2段（LLM の判定）を通ったものだけ残す。判定は得点に入れない。</div>
            {judgments.length === 0 && <div style={s.muted}>{match.skipped ? `この条件（${match.skipped}）では照合しない` : "判定した候補はありません"}</div>}
            {judgments.length > 0 && (
              <table style={s.table}>
                <thead><tr>{["本", "意味づけ", "第1段", "第2段", "本人の言葉", "内容紹介", "なぜ"].map(h => <th key={h} style={s.th}>{h}</th>)}</tr></thead>
                <tbody>
                  {judgments.map((j, i) => (
                    <tr key={i}>
                      <td style={s.td}>『{titleOf(j.isbn)}』</td>
                      <td style={s.td}><MeaningChip m={meanings[j.meaning_id]} id={j.meaning_id} /></td>
                      <td style={s.tdNum}>{fmt(j.stage1)}</td>
                      <td style={s.tdNum}>{j.relation ?? "未判定"}{j.reused ? "（使い回し）" : ""}</td>
                      <td style={s.td}><code style={s.code}>{j.utterance_id || ""}</code></td>
                      <td style={s.td}><code style={s.code}>{j.evidence_id || ""}</code></td>
                      <td style={s.td}>{j.why}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          <section style={s.card}>
            <h2 style={s.h2}>段階C 得点と選択（上位 {ranked.length} 冊）</h2>
            <div style={s.note}>
              項を候補全体で min-max 正規化（差が {settings.flat_range} 未満の項は 0.5）し、ある項だけを等しい重みで平均したものが関連度。
              書誌的な近さ = 起点の本と共有する書誌ノードの idf の合計。3冊は MMR（λ={settings.mmr_lambda}）と制約（著者の重なり・同じ起点 {settings.max_same_anchor} 冊・思い入れの起点 {settings.max_cherished_anchor} 冊）で選ぶ。行を押すと経路が出ます。
            </div>
            <table style={s.table}>
              <thead><tr>{["#", "本", "強さ", "近さ", "内容", "関連度", "MMR", "選択"].map(h => <th key={h} style={s.th}>{h}</th>)}</tr></thead>
              <tbody>
                {ranked.map(c => <CandidateRow key={c.isbn} c={c} labels={labels} meanings={meanings} />)}
              </tbody>
            </table>
          </section>

          <section style={s.card}>
            <h2 style={s.h2}>段階C 理由（部品はサーバーが決め、LLM はつなぎだけを書く。落ちたらテンプレート）</h2>
            {rounds.length === 0 && <div style={s.muted}>理由を書かせていません</div>}
            {rounds.map((r, i) => {
              if (r.result === "replaced") return <div key={i} style={s.muted}>『{titleOf(r.isbn)}』は理由が通らなかったので、MMR の順で次の本に入れ替えた</div>;
              const res = RESULT[r.result] || { label: r.result, color: "#555" };
              return (
                <div key={i} style={s.proposal}>
                  <span style={{ ...s.badge, background: res.color }}>{res.label}</span>
                  <span style={s.propTitle}>『{titleOf(r.isbn)}』</span>
                  <span style={s.muted}>{r.attempt === "template" ? "テンプレート" : r.attempt === 0 ? "部品" : `${r.attempt}回目`}</span>
                  {r.assembled && <div style={s.propReason}>{r.assembled}</div>}
                  {r.output && r.output.reason_frame && <div style={s.muted}>LLM のつなぎ: <code style={s.code}>{r.output.reason_frame}</code></div>}
                  {(r.link_type || r.output) && (() => {
                    // 2026-12-02 から部品はサーバーが決める（r.link_type・r.grounding）。前の版は LLM の出力（r.output）にある
                    const link = r.link_type || (r.output && r.output.link_type);
                    const grounding = r.grounding || (r.output && r.output.grounding_relation_ids) || [];
                    return <div style={s.muted}>link_type {link || "—"}{r.output && r.output.quote_id !== undefined ? <>・quote_id <code style={s.code}>{r.output.quote_id || "—"}</code></> : null}{r.quote_source ? `・引用の決め方 ${{ judgment: "判定の utterance_id", facet: "観点の言葉を含む単位", meaning_quote: "意味づけの抜き出しと重なる単位" }[r.quote_source] || "起点の意味づけの最初の単位"}` : ""}・根拠の関係: {grounding.map(g => <code key={g} style={s.code}>{shortRel(g, meanings)}</code>)}</div>;
                  })()}
                  {r.problem && <div style={s.err}>検証で落ちた理由（{r.check}）: {r.problem}</div>}
                </div>
              );
            })}
          </section>

          {sens.equal && (
            <section style={s.card}>
              <h2 style={s.h2}>重みの感度分析</h2>
              <div style={s.note}>同じ候補で、②以前の手で決めた重み・③RRF にしたときの上位 {settings.trace_top_n} 冊と選ばれる3冊を、①等しい重み（本番）と比べた。</div>
              <table style={s.table}>
                <thead><tr>{["方式", "上位の Jaccard", "上位の Kendall τ", "3冊の Jaccard", "選ばれる3冊"].map(h => <th key={h} style={s.th}>{h}</th>)}</tr></thead>
                <tbody>
                  <tr><td style={s.td}>① 等しい重み</td><td style={s.tdNum}>—</td><td style={s.tdNum}>—</td><td style={s.tdNum}>—</td>
                    <td style={s.td}>{sens.equal.picked.map(i => `『${titleOf(i)}』`).join(" ")}</td></tr>
                  {["legacy", "rrf"].filter(k => sens[k]).map(k => (
                    <tr key={k}>
                      <td style={s.td}>{k === "legacy" ? "② 以前の重み" : "③ RRF"}</td>
                      <td style={s.tdNum}>{fmt(sens[k].jaccard_top)}</td>
                      <td style={s.tdNum}>{fmt(sens[k].kendall_tau_top)}</td>
                      <td style={s.tdNum}>{fmt(sens[k].jaccard_picked)}</td>
                      <td style={s.td}>{sens[k].picked.map(i => `『${titleOf(i)}』`).join(" ")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
        </>
      )}

      <details style={s.card}>
        <summary style={s.summary}>設定（config/recommend.json）</summary>
        <pre style={s.pre}>{JSON.stringify(settings, null, 2)}</pre>
      </details>
    </>
  );
}

// ------------------------------------------------------------ 部品
function CandidateRow({ c, labels, meanings }) {
  const [open, setOpen] = useState(false);
  const t = c.terms || {};
  const sel = c.picked ? { label: "選んだ", color: "#3d7a2a" }
    : c.skipped ? { label: SKIP_SELECT[c.skipped] || c.skipped, color: "#b5a98a" } : { label: "選ばなかった", color: "#b5a98a" };
  return (
    <>
      <tr style={s.clickRow} onClick={() => setOpen(o => !o)}>
        <td style={s.tdNum}>{c.rank}</td>
        <td style={s.td}>『{c.title}』<div style={s.muted}>{c.authors.join("、")}{c.ndc ? `・${c.ndc}` : ""}</div></td>
        <td style={s.tdNum}>{fmt(t.strength)}</td>
        <td style={s.tdNum}>{fmt(t.closeness, 2)}</td>
        <td style={s.tdNum}>{t.fit == null ? "欠損" : fmt(t.fit)}</td>
        <td style={{ ...s.tdNum, fontWeight: 700 }}>{fmt(c.relevance)}</td>
        <td style={s.tdNum}>{fmt(c.mmr)}</td>
        <td style={s.td}><span style={{ ...s.badge, background: sel.color }}>{sel.label}</span></td>
      </tr>
      {open && (
        <tr><td colSpan={8} style={s.expand}>
          <ScoreBar c={c} />
          {c.paths.map((p, i) => (
            <div key={i} style={s.pathRow}>
              <span style={s.muted}>経路{i + 1}（{p.kind === "meaning" ? "意味の道" : "書誌の道"}・関連度 {fmt(p.relevance)}）</span>
              <PathChain path={p} labels={labels} meanings={meanings} />
            </div>
          ))}
        </td></tr>
      )}
    </>
  );
}

function PathChain({ path, labels, meanings, grounding = [] }) {
  return (
    <div style={s.chain}>
      {path.nodes.map((n, i) => (
        <Fragment key={i}>
          {i > 0 && <RelArrow id={path.relations[i - 1]} meanings={meanings} on={grounding.includes(path.relations[i - 1])} />}
          <NodeChip id={n} labels={labels} />
        </Fragment>
      ))}
    </div>
  );
}

function NodeChip({ id, labels }) {
  const kind = id.split(":")[0];
  const k = NODE[kind] || { label: kind, color: "#555" };
  return (
    <span style={{ ...s.node, borderColor: k.color }} title={id}>
      <span style={{ ...s.nodeKind, background: k.color }}>{k.label}</span>
      {labels[id] || id.slice(kind.length + 1)}
    </span>
  );
}

function RelArrow({ id, meanings, on }) {
  const m = meanings[id];
  const type = m ? m.type : id.split(":")[0];
  return (
    <span style={{ ...s.rel, ...(m ? s.relMeaning : {}), ...(on ? s.relOn : {}) }} title={id}>
      <span>{REL[type] || type}</span>
      {m?.reason && <span style={s.relReason}>「{m.reason}」</span>}
      <span style={s.relArrow}>――</span>
    </span>
  );
}

function MeaningChip({ m, id }) {
  if (!m) return <code style={s.code}>{id.slice(0, 8)}</code>;
  const why = m.reason || m.theme_label;
  return <span style={s.meaningChip} title={id}>{REL[m.type] || m.type}{why ? `「${why}」` : ""} 確信度 {fmt(m.confidence, 2)}</span>;
}

function Grounding({ id, meaning, quote }) {
  if (!meaning) return <div style={s.ground}><code style={s.code}>{id}</code>（書誌の関係）</div>;
  return (
    <div style={s.ground}>
      <div><MeaningChip m={meaning} id={id} /> <span style={meaning.confirmed ? s.ok : s.err}>{meaning.confirmed ? "✓ 確認済み" : "✗ 未確認"}</span></div>
      {meaning.utterances.map(u => (
        <div key={u.id} style={s.utter}>持ち主の発話: <Highlight text={u.text} quote={quote} /></div>
      ))}
    </div>
  );
}

// 引用した言葉に印を付ける（理由・発話の両方）
function Highlight({ text, quote }) {
  if (!text) return null;
  if (!quote || !text.includes(quote)) return <>{text}</>;
  const i = text.indexOf(quote);
  return <>{text.slice(0, i)}<mark style={s.mark}>{quote}</mark>{text.slice(i + quote.length)}</>;
}

// 得点の内訳（正規化した項の等しい重みの平均 = 関連度。欠損の項は入れない）
function ScoreBar({ c }) {
  const n = c.normalized || {};
  const items = [["strength", "強さ", "#8a5cc8"], ["closeness", "近さ", "#3b78c4"], ["fit", "内容", "#2a9a8e"]]
    .filter(([k]) => n[k] != null);
  return (
    <div style={s.score}>
      <div style={s.scoreBar}>
        {items.map(([k, label, color]) => (
          <div key={k} style={{ ...s.seg, width: `${(100 / Math.max(1, items.length)) * n[k]}%`, background: color }} title={label} />
        ))}
      </div>
      <span style={s.scoreText}>
        平均（{items.map(([k, label, color]) => <b key={k} style={{ color }}>{label} {fmt(n[k])} </b>)}）= <b>{fmt(c.relevance)}</b>
        {(c.missing || []).length > 0 && <span style={s.muted}>　欠損: {c.missing.join("・")}</span>}
      </span>
    </div>
  );
}

function shortRel(id, meanings) {
  const m = meanings[id];
  if (m) return `${REL[m.type] || m.type}${m.reason ? `「${m.reason.slice(0, 16)}」` : ""}`;
  const [type, , key] = id.split(":");
  return `${REL[type] || type}:${key}`;
}

const s = {
  page: { minHeight: "100vh", background: "#f6f2e8", color: "#2a1f0e", fontFamily: "system-ui, sans-serif" },
  header: {
    display: "flex", alignItems: "flex-end", justifyContent: "space-between", gap: 16, flexWrap: "wrap",
    padding: "18px 24px", borderBottom: "1px solid #e4dccb", background: "#fffdf7",
  },
  h1: { fontSize: 20, fontWeight: 800 },
  tag: { fontSize: 11, fontWeight: 700, padding: "2px 8px", borderRadius: 999, background: "#2f3a24", color: "#fff", verticalAlign: "middle" },
  sub: { fontSize: 12.5, color: "#8a7a5a", marginTop: 4 },
  userPick: { fontSize: 12.5, color: "#6b5a3e", display: "flex", alignItems: "center", gap: 8 },
  select: { padding: "5px 8px", borderRadius: 8, border: "1px solid #d8ccb0", fontSize: 13 },
  expBar: {
    display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap", padding: "10px 24px",
    background: "#f1f6ea", borderBottom: "1px solid #dfe8d2", fontSize: 13, color: "#2f3a24",
  },
  practice: { display: "flex", alignItems: "center", gap: 6, fontSize: 12.5, color: "#4a5a3a" },
  startBtn: {
    marginLeft: "auto", padding: "6px 14px", borderRadius: 10, border: "none", background: "#3d7a2a",
    color: "#fff", fontWeight: 700, fontSize: 13, cursor: "pointer",
  },
  okNote: { margin: "12px 16px 0", padding: "8px 12px", borderRadius: 10, background: "#eaf5e4", color: "#2e6b1f", fontSize: 13 },
  runPractice: { opacity: 0.6 },
  practiceTag: { marginLeft: 6, fontSize: 10, padding: "0 6px", borderRadius: 999, background: "#e4dccb", color: "#6b5a3e" },
  body: { display: "flex", alignItems: "flex-start", gap: 16, padding: 16 },
  side: { width: 230, flexShrink: 0, position: "sticky", top: 16, display: "flex", flexDirection: "column", gap: 6 },
  sideHead: { fontSize: 12, fontWeight: 700, color: "#8a7a5a", margin: "2px 4px 4px" },
  runItem: { textAlign: "left", padding: "8px 10px", borderRadius: 10, border: "1px solid #e4dccb", background: "#fff", cursor: "pointer" },
  runItemOn: { borderColor: "#c9a84c", boxShadow: "0 0 0 2px #f1e3b5" },
  runWhen: { fontSize: 12.5, fontWeight: 700 },
  runMeta: { fontSize: 11.5, color: "#6b5a3e", marginTop: 2, display: "flex", alignItems: "center", gap: 4 },
  dot: { width: 8, height: 8, borderRadius: "50%", display: "inline-block" },
  cond: { marginLeft: "auto", fontSize: 10.5, padding: "1px 6px", borderRadius: 999, background: "#efe8d6", color: "#6b5a3e" },
  main: { flex: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: 14 },
  card: { background: "#fff", borderRadius: 14, padding: "16px 18px", border: "1px solid #ebe3d0" },
  h2: { fontSize: 15, margin: "0 0 10px" },
  note: { fontSize: 12, color: "#8a7a5a", marginBottom: 10, lineHeight: 1.6 },
  runTitle: { display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", fontWeight: 700 },
  mono: { fontFamily: "monospace", fontSize: 11, color: "#a89a7a", marginLeft: "auto" },
  badge: { display: "inline-block", fontSize: 11, fontWeight: 700, color: "#fff", padding: "2px 8px", borderRadius: 999, whiteSpace: "nowrap" },
  flow: { display: "flex", alignItems: "stretch", gap: 6, marginTop: 14, flexWrap: "wrap" },
  flowStep: { flex: "1 1 140px", padding: "10px 12px", borderRadius: 10, background: "#f6f2e8" },
  flowName: { fontSize: 11, fontWeight: 700, color: "#8a7a5a" },
  flowMain: { fontSize: 17, fontWeight: 800, margin: "2px 0" },
  flowNote: { fontSize: 11, color: "#8a7a5a", lineHeight: 1.5 },
  flowArrow: { alignSelf: "center", color: "#c9a84c", fontWeight: 800 },
  rec: { border: "1px solid #ebe3d0", borderRadius: 12, padding: "12px 14px", marginBottom: 10 },
  recFocus: { borderColor: "#c9a84c", boxShadow: "0 0 0 3px #f1e3b5" },
  recHead: { display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" },
  rank: { width: 22, height: 22, borderRadius: "50%", background: "#c9a84c", color: "#fff", fontSize: 12, fontWeight: 800, display: "inline-flex", alignItems: "center", justifyContent: "center" },
  recTitle: { fontWeight: 800, fontSize: 15 },
  reason: { margin: "8px 0", padding: "10px 12px", borderRadius: 10, background: "#f4efe2", fontSize: 14, lineHeight: 1.7 },
  label: { fontSize: 11.5, fontWeight: 700, color: "#8a7a5a", margin: "10px 0 4px" },
  chain: { display: "flex", alignItems: "center", flexWrap: "wrap", gap: 4 },
  node: { display: "inline-flex", alignItems: "center", gap: 6, padding: "3px 10px 3px 3px", borderRadius: 999, border: "1.5px solid", background: "#fff", fontSize: 12.5 },
  nodeKind: { fontSize: 10, fontWeight: 700, color: "#fff", padding: "1px 6px", borderRadius: 999 },
  rel: { display: "inline-flex", alignItems: "center", gap: 3, fontSize: 11, color: "#8a7a5a", padding: "0 2px" },
  relMeaning: { color: "#8a5cc8", fontWeight: 700 },
  relOn: { background: "#fff3c4", borderRadius: 6, padding: "1px 4px" },
  relReason: { fontWeight: 400 },
  relArrow: { letterSpacing: -2 },
  ground: { padding: "6px 10px", borderLeft: "3px solid #8a5cc8", margin: "4px 0", fontSize: 12.5 },
  utter: { marginTop: 4, color: "#4a3728" },
  mark: { background: "#ffe48a", padding: "0 2px" },
  meaningChip: { display: "inline-block", fontSize: 11.5, padding: "1px 8px", borderRadius: 8, background: "#f1eafb", color: "#5d3a9a", margin: "1px 4px 1px 0" },
  ok: { color: "#3d7a2a", fontWeight: 700, fontSize: 12 },
  err: { color: "#b3261e", fontSize: 12 },
  score: { display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" },
  scoreBar: { display: "flex", width: 160, height: 10, borderRadius: 5, overflow: "hidden", background: "#eee" },
  seg: { height: "100%" },
  scoreText: { fontSize: 12.5 },
  table: { width: "100%", borderCollapse: "collapse", fontSize: 12.5 },
  th: { textAlign: "left", fontSize: 11.5, color: "#8a7a5a", padding: "6px 8px", borderBottom: "1px solid #e4dccb", whiteSpace: "nowrap" },
  td: { padding: "6px 8px", borderBottom: "1px solid #f1ebdc", verticalAlign: "top" },
  tdNum: { padding: "6px 8px", borderBottom: "1px solid #f1ebdc", verticalAlign: "top", fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" },
  rowOff: { opacity: 0.5 },
  clickRow: { cursor: "pointer" },
  expand: { padding: "8px 12px 12px", background: "#faf7ef", borderBottom: "1px solid #e4dccb" },
  pathRow: { marginTop: 8 },
  chips: { marginTop: 10, fontSize: 12, color: "#6b5a3e", display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" },
  chip: { padding: "2px 8px", borderRadius: 999, background: "#f6f2e8" },
  round: { borderTop: "1px solid #f1ebdc", paddingTop: 8, marginTop: 8 },
  roundHead: { fontSize: 12.5, fontWeight: 700, marginBottom: 6 },
  proposal: { padding: "6px 0 8px 4px", display: "flex", flexWrap: "wrap", gap: "4px 8px", alignItems: "baseline", borderBottom: "1px dashed #efe8d6" },
  propTitle: { fontWeight: 700, fontSize: 13 },
  propReason: { width: "100%", fontSize: 13, lineHeight: 1.6 },
  code: { fontFamily: "monospace", fontSize: 11, background: "#f6f2e8", padding: "0 4px", borderRadius: 4, marginRight: 4 },
  summary: { cursor: "pointer", fontWeight: 700, fontSize: 13 },
  pre: { fontSize: 12, background: "#f6f2e8", padding: 10, borderRadius: 8, overflowX: "auto" },
  muted: { fontSize: 12, color: "#8a7a5a" },
  error: { margin: "12px 16px 0", padding: "8px 12px", borderRadius: 10, background: "#fdecea", color: "#b3261e", fontSize: 13 },
};
