import React from "react";
import { BrowserRouter as Router, Routes, Route, Navigate } from "react-router-dom";

import { MyHandProvider } from "./context/MyHandContext";
import { MyBookshelfProvider } from "./context/MyBookshelfContext";

import Layout from "./components/Layout";
import Home from "./pages/Home";
import Search from "./pages/Search";
import RecommendationTrace from "./pages/RecommendationTrace";

// 育つ本棚の2画面。上部のナビバー(Layout)から行き来する。
//   /          育つ本棚（本棚の高さを画面に合わせるため Layout を fill で使う）
//   /Search    本を探す（以前の /Register「本の登録」はここへ移す）
//   /research/recommendations  推薦のロジック（研究者用。新しいタブで開く。ナビバーなし）
function App() {
  return (
    <MyHandProvider>
      <MyBookshelfProvider>
        <Router>
          <Routes>
            <Route path="/" element={<Layout fill><Home /></Layout>} />
            {/* ギャラリーは外した（pages/Gallery.js は残してある）。古いリンクは本棚へ */}
            <Route path="/Gallery" element={<Navigate to="/" replace />} />
            <Route path="/Search" element={<Layout><Search /></Layout>} />
            <Route path="/Register" element={<Navigate to="/Search" replace />} />
            <Route path="/research/recommendations" element={<RecommendationTrace />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Router>
      </MyBookshelfProvider>
    </MyHandProvider>
  );
}

export default App;
