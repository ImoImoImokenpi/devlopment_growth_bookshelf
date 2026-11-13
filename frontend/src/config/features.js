// 試しの機能のスイッチ。false にすると画面から消える（ほかの動きは変わらない）。
export const FEATURES = {
  // 本棚からの問いかけ（本棚の上に短い問いを出し、押すとその問いから対話が始まる）。
  // 中身: components/prompts/ShelfPrompt.js、サーバーは routers/prompts.py・graph/prompts/
  shelfPrompts: true,
};
