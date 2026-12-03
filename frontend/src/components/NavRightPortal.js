// ナビバーの右上（AppNavbar の #nav-right-slot）に、画面の中から部品を出す。
// 本棚の切り替え（ShelfSwitcher）は画面ごとの状態（本棚の作業スペース）を使うので、各画面の中で描いてここへ移す。
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";

export const NAV_RIGHT_SLOT_ID = "nav-right-slot";

export default function NavRightPortal({ children }) {
  const [el, setEl] = useState(null);
  useEffect(() => { setEl(document.getElementById(NAV_RIGHT_SLOT_ID)); }, []);
  return el ? createPortal(children, el) : null;
}
