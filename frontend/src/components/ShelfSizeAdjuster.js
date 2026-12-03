// 本棚ペインの幅（画面に対する割合）の調整。My本棚の設定ボタン
// （ShelfSettingsMenu）と、みんなの本棚の個別画面（ExploreShelf）の
// 両方から使う共通パーツ。値の保持自体は呼び出し側に任せる。
export const SHELF_WIDTH_MIN  = 30;
export const SHELF_WIDTH_MAX  = 50;
export const SHELF_WIDTH_STEP = 5;

// min / max / step を渡せば、グリッドの本棚の「大きさ」（50〜100%）にも使える
export default function ShelfSizeAdjuster({
  value, onChange, min = SHELF_WIDTH_MIN, max = SHELF_WIDTH_MAX, step = SHELF_WIDTH_STEP,
}) {
  return (
    <div style={s.sizeRow}>
      <button
        onClick={() => onChange(Math.max(min, value - step))}
        style={{ ...s.sizeBtn, ...(value <= min ? s.sizeBtnDisabled : {}) }}
        disabled={value <= min}
        title="本棚を小さくする（圧迫感を減らす）"
      >
        －
      </button>
      <span style={s.sizeValue}>{value}%</span>
      <button
        onClick={() => onChange(Math.min(max, value + step))}
        style={{ ...s.sizeBtn, ...(value >= max ? s.sizeBtnDisabled : {}) }}
        disabled={value >= max}
        title="本棚を大きくする"
      >
        ＋
      </button>
    </div>
  );
}

const s = {
  sizeRow: {
    display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px",
  },
  sizeBtn: {
    width: "28px", height: "28px", borderRadius: "8px",
    border: "1px solid #e0d5b8", background: "#fff",
    color: "#3d3d3a", fontSize: "15px", fontWeight: "700",
    cursor: "pointer", lineHeight: 1,
    display: "flex", alignItems: "center", justifyContent: "center",
  },
  sizeBtnDisabled: {
    opacity: 0.4, cursor: "not-allowed",
  },
  sizeValue: {
    fontSize: "13px", fontWeight: "700", color: "#1f1e1d",
    minWidth: "36px", textAlign: "center",
  },
};
