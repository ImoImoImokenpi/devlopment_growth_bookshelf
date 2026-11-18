// 本の表紙。本棚（GridShelfView の BookTile）と同じ取り方:
//   1. 本の cover（登録したときの表紙の URL）
//   2. なければ・読み込めなければ、サーバー経由の表紙 /register/cover/{isbn}
//   3. それも読み込めなければ、書名の札
// 手元パネル（HandPanel）・対話パネル（DialoguePanel の思い入れの本）で使う。
import { useEffect, useState } from "react";

const API = "http://localhost:8000";

export default function BookCover({ isbn, cover, title, style, emptyStyle, chars = 14 }) {
  const proxy = `${API}/register/cover/${isbn}`;
  const [src, setSrc] = useState(cover || proxy);
  const [failed, setFailed] = useState(false);
  useEffect(() => { setSrc(cover || proxy); setFailed(false); }, [cover, proxy]);
  if (failed) return <div style={{ ...style, ...emptyStyle }}>{(title || "").slice(0, chars)}</div>;
  return (
    <img
      src={src}
      alt=""
      style={style}
      loading="lazy"
      onError={() => { if (src !== proxy) setSrc(proxy); else setFailed(true); }}
    />
  );
}
