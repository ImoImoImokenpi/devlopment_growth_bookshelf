// 試しの機能のスイッチ。false にすると画面から消える（ほかの動きは変わらない）。
export const FEATURES = {
  // 本棚からの問いかけ（本棚の上に短い問いを出し、押すとその問いから対話が始まる）。
  // 中身: components/prompts/ShelfPrompt.js、サーバーは routers/prompts.py・graph/prompts/
  // 2026-11-13 にやめた（画面から消した）。サーバーの API はそのまま残っている
  shelfPrompts: false,
  // 研究者用の「推薦のロジック」へのリンク（見出しの「研究者用」メニューと、推薦の本の理由のカード）。新しいタブで
  // /research/recommendations を開く。実験で参加者に見せないときは false にする（ページ自体は残る）
  researchLinks: true,
};
