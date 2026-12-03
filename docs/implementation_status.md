# 育つ本棚 実装状況

2026-12-02 時点。仕様は `docs/育つ本棚_実装定義.md`（2026-12-02 の見直しまで実装済み）。

凡例: ✅ 動いている / 🟡 一部・制限あり / ⏸ コードはあるが画面から外している / ❌ まだない

---

## 1. 全体の作り

| 層 | 中身 |
|---|---|
| 画面 | React（`frontend/`）。ページは「育つ本棚」(`/`)・「本を探す」(`/Search`)（ギャラリーは外した） |
| API | FastAPI（`backend/main.py`、`backend/routers/`） |
| 本棚の並び・書誌 | SQLite（`backend/bookshelf.db`。ShelfLayout・RegisteredBook・MyHand・ShelfDesign・Bookshelf など） |
| 知識グラフ | Neo4j（`backend/graph/`）。システムの中心。確定スキーマ（`bookshelf`。意味づけ・対話・推薦）と今のアプリのグラフ（`neo4j`）の2つ（2.7） |
| LLM | Claude（`backend/utils/claude_client.py`、モデル `claude-opus-5-5`）。`LLM_MODE` = off / mock / live で切り替え（開発は mock） |
| 外部 | 国立国会図書館（NDL SRU・Web NDL Authorities）、openBD・Google Books（内容紹介・書影） |

データは「本棚ごと」に分かれる。持ち主（例: P00）は本棚を複数持て、2つ目以降の本棚は `P00-S2`, `P00-S3` … のIDで、
並び・知識グラフ・対話・おすすめがすべて別になる（画面からは `X-Shelf-Id` ヘッダで送る）。


---

## 2. 機能ごとの状況

### 2.1 本棚（メイン画面）

| 機能 | 状況 | メモ |
|---|---|---|
| グリッドの本棚（表紙を格子に並べ、どのマスへも動かせる） | ✅ | `GridShelfView.js`。行の間に棚板 |
| 動かすと押しのける | ✅ | 1冊でも何冊でも同じ決まり（`placeGroup`）。変わるのは落とした行だけで、近い空きへ向けて間の本をずらす。行に空きが足りなければ、あふれた本をすぐ下に足した新しい行へ並べる（下の行には押し込まない）。本を全部持ち出して空になった行は詰める |
| まとめて選んで動かす | ✅ | 選べるのは1つの段の中だけ。本のない所からなぞって囲む（Shift/Ctrl/⌘ を押しながらで足していく）か、Shift/Ctrl/⌘ を押しながらクリック。まとめて外すも可。「まとめて選ぶ」ボタンは外した |
| 1行の冊数を変える（4〜12） | ✅ | 減らすとき、はみ出す本があれば確認して下の行へ折り返す |
| ゴミ箱に落として外す | ✅ | 外すと Neo4j からも外れる（所有・位置・意味づけ・テーマ。隣のつながりは「今は隣ではない」にする） |
| 推薦で加わった本の「新」の印 | ✅ | 次の対話が終わるまで。選ぶと理由のカードを出す |
| 「未読」の印 | ✅ | 本の詳細で「読んだ／まだ読んでいない」を切り替え |
| 「つながりを棚で見る」 | ✅ | 本の詳細のボタン。同じ意味づけ・概要のキーワード・同じ著者・近い年代・同じ分類の本へ線を引く。凡例は下に浮かぶ札、本にマウスを乗せると理由が出る |
| 並べ替えの保存 | ✅ | 10秒待ってまとめて保存。対話の開始時は即保存。本棚の上に「保存待ち…／並びを保存しました ✓」を出す |
| 元に戻す | ✅ | 動かした・外した直後に画面の下へ10秒出す。外すのは、それが消えてから本当に外す（確認のダイアログはなくした） |
| 本棚が空のときの入口 | ✅ | 本棚の真ん中に、書名を入れる欄と「本を探す」。入れた言葉で「本を探す」がすぐ検索する（`/Search?q=…`）。手元に本があれば「手元の本 N冊を並べる」も出す |
| 使い方の案内 | ✅ | 見出しの「？ 使い方」。初めて開いたときは自動で1回出す（`HelpGuide.js`、ブラウザの保存領域に既読を残す） |
| 背表紙の本棚（高さ・背の色で描く旧型） | ⏸ | `SpineShelfView.js` と棚の設定メニューを残してある。`Home.js` の `SHELF_VIEW` と `shelf_geometry.py` の `SHELF_MODE` を "spine" に戻すと復活。新しい機能（つながり・未読の印など）はグリッドにしか入れていない |
| グルーピングパネル | ⏸ | 部品は残っているが画面から外している |
| 「過去の本棚」 | ⏸ | API は period を受けるが、画面は "present" 固定 |

### 2.2 本棚を複数持つ

| 機能 | 状況 |
|---|---|
| 本棚の作成・名前の変更・切り替え（見出しのドロップダウン） | ✅ |
| 本棚の削除（本が1冊もない本棚だけ。本棚が1つだけのときは消せない） | ✅ 最初の本棚は中身（これまでのデータ）を残して一覧から外す。本棚が1つもなくなると戻る |
| 利用者（P00・P01…）の切り替え・利用者を加える（研究者用） | ✅ 見出しの本棚メニューの「利用者」。研究者の合言葉（`RESEARCH_KEY`）を毎回入れたときだけ一覧（`GET /research/participants`）が出て、開く・新しい ID を加える（`POST /research/participants`。最初の本棚だけをつくる）ができる。合言葉はブラウザに覚えない。切り替える前に保存待ちの並びを保存し、その利用者が前に開いていた本棚を開く。使い方の案内は利用者ごとに初回に出る |
| 本を別の本棚へ移す（1冊・まとめて） | ⏸ 画面から外した（本の詳細の欄・まとめて選んだときのメニュー）。API（`POST /shelves/move-book`）と `ShelvesContext.moveBookToShelf` は残してある |

### 2.3 本を集める

| 機能 | 状況 | メモ |
|---|---|---|
| 本を探す（書名・著者・キーワード・ISBN） | ✅ | 国会図書館 SRU と Google Books をまとめて表示。棚にある・手もとにあるを表示 |
| 本棚に加える | ✅ | 「本を探す」の「本棚に加える」で1回で並ぶ（裏で登録 → 手元 → 本棚）。すぐ並べない本は「手元に置く」で取っておき、「本を探す」の右か見出しの「手元の本」からまとめて加える（確認のダイアログなし、表紙で表示） |
| 書影の取得 | ✅ | 取り方を1つに統一（国会図書館 → Google Books、ISBN一致を確認） |
| ギャラリー（登録済みの本の一覧） | ⏸ | ナビバーから外した。`/Gallery` は本棚へ転送。`pages/Gallery.js` は残してある |
| 旧・登録ページ（背表紙の撮影） | ⏸ | `RegisterLegacy.js` として残してある。`/Register` は `/Search` へ転送 |

### 2.4 本の詳細パネル

| 機能 | 状況 |
|---|---|
| 書誌（出版社・年・寸法・分類・ジャンル・内容紹介） | ✅ |
| 本の概要（LLMが作った約80字＋キーワード、出どころのリンク） | ✅ |
| おすすめで加わった理由 | ✅ |
| 読んだ／まだ読んでいない | ✅ |
| 感想（追記型で履歴が残る） | ✅ |
| つながりを棚で見る | ✅ |

### 2.5 本棚との対話（2段階。実験では1回だけ）

仕様は `docs/育つ本棚_実装定義.md` 第5部。進行は `graph/kg/dialogue_flow.py`、まとまりの決め方は `graph/kg/dialogue_plan.py`、API は `routers/dialogue.py`、画面は `DialoguePanel.js`。

| 機能 | 状況 | メモ |
|---|---|---|
| 第1段階: 問いのきっかけ（7つの型） | ✅ | 浮いているもの・変わり目・興味に関する並び・本の密度・デザインとしての並び（表紙の色）・ジャンル・著者でそろえる、を本棚のデータから決まった手順で見つける（同じ本棚なら同じ一覧）。焦点が重なるものは整理し、どの焦点にも入らない本は両隣と一緒に足す（全部の本に届く）。聞く順は型の優先 → 本棚の読み順 |
| 隣どうしの決め方 | ✅ | 知識グラフに保存してある「隣り合う」（ADJACENT_TO。今の並び）で決める。空きマスや眠っている本を挟んだところで並びが切れ、両側は別の並びとして聞く。「本の密度」だけは離れた本もまとめる |
| 最初の問いはサーバーが作る | ✅ | 「『A』『B』『C』と並んでいますね。この並びについて教えてください。」など決まった形（本の密度は「『A』『B』『C』など、○冊の本について、聞かせてください。」）。型の言葉は出さない。LLM はつなぎの一言と開いた深掘りだけ |
| 問いの検証 | ✅ | 禁止語（浮い・ジャンル・著者・作家・色・まとめ・多く集め・たくさん並 など。「多い」は外した）・『』の書名・問いは1つ・理由の候補を示さない・字数。禁止語は例外の語（色々・景色 など `allowed_words`）を除いてから調べ、深掘りでは直前の持ち主の発話にあった語は使ってよい。通らなければ1回出し直し、だめなら決まった文（question_fallback） |
| 飛ばす・終わる | ✅ | 焦点の本がすべて答えありのきっかけは飛ばす。全部の本に答えが出るか、20分（対話の開始から。確認の時間を含む。`config/dialogue.json`）か、聞くきっかけがなくなったら第2段階へ |
| 並べ方そのものの答え | ✅ | 意味づけによる分類を、明確な分類（名前のあるまとまり「ホラー」「同じ作家」「大学時代の本」「お気に入り」→ group／evocation、順番「好きな順」→ arrangement の preference）と、曖昧な並べ方（なんとなく・色や大きさ → arrangement の other・design）に分けて取り出す（2026-12-02。以前は作家・ジャンルも arrangement だった）。ジャンル・作家の名前そのもののテーマは theme kind = category。arrangement は答えありに数えるが、推薦には使わない。答えが並べ方の説明だけで往復が残っていれば、本そのものについて1回深掘りする（プロンプトの指示）。並べ方の説明だけで閉じた本は型ごとに数える（`scripts/cue_metrics.py`） |
| 1つのきっかけの深掘り | ✅ | 2往復まで。「特に意味はない」で次へ。LLM には今のきっかけの本・残りの往復・その会話だけを渡す（型は渡さない） |
| きっかけごとの意味づけの確認 | ✅ | まとまりを閉じるたびに取り出し（`/meanings/extract` の cluster_id）、カードで本ごとに確かめる（`MeaningReview.js`）。「言葉を直す」で、本のチェックはそのままにラベルの言い方だけを直せる。外した本の「理由が違う」は1冊につき1回まで（2回目は「特に理由はない」「答えたくない」だけ）。「完了」で次の問いへ |
| 意味づけの basis | ✅ | 本ごと（ABOUT_BOOK.basis。読んだ本は experience・読んでない本は expectation）。混ざった意味づけは mixed で、推薦には読んだ本の部分だけを使う（connection は2冊とも読んだときだけ） |
| 本棚で選んで話す | ✅ | 標準では「対話する」を押すと最初からこの段階で始まる（system_cues = false。読み終えた本の問いだけ先に聞く）。第1段階のあと、持ち主が本棚の本を押して選び「この本について話す」で話す段階を入れた（何冊でも・段をまたいでも。何度でも。「対話を終える」で思い入れの本を1回たずねてから推薦へ）。細かい分類・大きいまとまりはここで扱い、確認カードの「分ける」画面はなくした（2026-12-02） |
| まとまりで聞く | ✅ | 問いのきっかけは、空きで区切ったまとまり（なければ段まるごと）だけ。確かめたまとまりに「この中で、さらに細かく分けられるまとまりはありますか？」と出し、持ち主が本を選んで名前を付けると小さいまとまりができる（入れ子。何段でも）。分けたあとに本が残れば「残りの『D』『E』は、どうですか？」と出し、［名前を付けて分ける］［なんとなく並べている］（arrangement・other。推薦には使わない）［このままでよい］のボタンで答えてもらう。「これで終わり」で次の問いへ。まとまりごとの深掘りでは、印象に残った本は聞かない（第2段階で聞く）。7つの型は問いに使わず、意味づけの解釈に使う: 型に合う道の経路を強め（pattern_route_bonus。仮）、Meaning.patterns に残す（2026-12-02） |
| 分け直し | ✅ | 確かめた意味づけのカードで「同じ分類の本を足す」（本棚のどの本でも）と「もっと細かく分ける」（まとまりの一部の本に名前を付ける。もとは残し、REFINES でつなぐ）ができる（2026-12-02）。対話の中の確認のときだけ |
| 拡張の提案 | ✅ | group と evocation だけ（connection はしない）。evocation はもとを変えずに、もとの本とチェックした本で新しい group を作る（EXTENDS。次の提案は group に）。点数は、ほかの意味づけのテーマとの類似度と、テーマのラベルと本の書名・件名・内容紹介の類似度の大きい方（意味づけのない本も出る） |
| 読み終えた本を先に聞く | ✅ | 次の問いの候補 read_completed があれば、その本を最初に1冊だけ聞く（読む前の期待と比べて） |
| 第2段階: 思い入れの本 | ✅ | 決まった文でたずねる（候補は上の段の読んだ本から3冊）。何冊でも選び、本ごとに書く。理由・引用は書いた文のまま、LLM が作った短いラベルだけを1回確かめる（「合っている」か「直す」）。「特にない」も選べる |
| 「終わる」で推薦へ | ✅ | パネルを閉じ、本棚の上で推薦を見せる（2.6） |
| 進み具合 | ✅ | ヘッダーに「きっかけ n / 全体」 |
| 発話の記録 | ✅ | 確定スキーマ（Utterance、まとまりの id つき）と今のグラフ（DialogueTurn）の両方に同じ ID で残す |
| 前の版の自由な対話（締めくくり・もう少し話す・本や問いを選んで始める・前回からの変化・並びのずれ） | ❌ | 2段階の対話に置き換えてなくした |
| 対話中に「本を入れて」と頼む | ❌ | なくした（頼まれても本は加えず、並びの話に戻す） |

### 2.6 推薦

仕様は第4部（2026-11-19 の改訂）。コードは `graph/kg/recommender.py`（段階A〜C）・`graph/kg/facets.py`（観点）・`routers/recommendations.py`（作る・見せる・記録）、画面は `recommend/RecommendationShow.js`。

| 機能 | 状況 | メモ |
|---|---|---|
| 観点（Facet） | ✅ | 意味づけを確かめた直後に裏で作る。本人の発話に根ざさない観点・NDL の典拠に完全一致しない件名は捨てる。改訂より前の意味づけには `scripts/backfill_facets.py` で作る（本番は未実行） |
| 候補を集める | ✅ | 書誌の道（起点の本の著者・件名・シリーズ・分類。ノードごとに新しい順に10冊）と意味の道（観点ごとに8冊）。分類は候補が20冊未満のときだけ。1人の著者は3冊まで |
| 候補から外す本 | ✅ | 本棚にある・あった本、「いらない」と答えた本、手持ちと同じ書名の本、続きの巻（下巻・中巻・2巻目以降で、同じシリーズのそれより前の巻を持っていない本。巻は NDL の巻、なければ書名から） |
| 照合（本人の言葉 × 内容紹介） | ✅ | 意味の道だけで来た候補に、第1段（埋め込みの最大値）→ 第2段（LLM の「あり／なし」を ID つきで）。判定は FitJudgment に残して使い回す |
| 内容紹介 | ✅ | openBD → Google Books（`graph/kg/description.py`）。BookDescription に残す |
| 理由とは別の欄 | ✅ | 理由の下に「この本の位置づけ」（続き・ステップアップ・入門。書名・内容紹介の言葉と、読んだ本・持っている巻から決める）と「どうやって見つけたか」（意味づけと、探した言葉・件名・著者など）を出す。どちらもサーバーが作り、LLM には書かせない |
| 好きな順 | ✅ | 本人が「好きな順に並べた」と語ると arrangement（preference）として取り出し、確かめるときに向き（左／右の本ほど好き）を選んでもらって順位を残す。同じ段のほかの本も拡張の提案で示し、段全体を1つの順位にする。推薦では順位の高い本を起点にした経路の強さに足し（preference_bonus 0.2。1位で満額）、理由の見出しの下に「好きな順の○番目の『A』をもとに選びました」を出す（サーバーが順位から作る） |
| 点数 | ✅ | 意味づけの強さ（テーマの冊数 ÷ 3。好きな順の上位の本を起点にした経路は加算）・書誌の近さ（共有ノードの idf の合計。NDL の総件数から）・内容の合い方を正規化して同じ重みで平均。内容紹介のない本の合い方は、その回の中央値で補う（imputed） |
| 選び方 | ✅ | 意味の道（観点から探して照合を通った）候補を、書誌の道だけの候補より必ず先に選ぶ（meaning_path_priority）。そのうえで MMR（似かたは同じ NDC 0.5＋共有する件名 0.5）と制約（著者の重なり・同じ起点2冊まで・思い入れの起点1冊まで）で機械的に3冊。LLM には選ばせない |
| テーマの網羅 | ✅ | 3冊の枠を上位のテーマに1冊ずつ配る（最も強いテーマから3冊とも出ないように）。テーマが3つ未満ならサント・ラグ式で配る。テーマは選んだ経路の意味づけから（Theme・件名に統合したテーマ（source が exact か embedding）・connection・それ以外は意味づけ1つ）、重みは支える本の冊数（読んだ本だけ。強さと同じ定義）。制約で選べなくなったテーマの枠は配り直す。baseline は使わない。`theme_coverage: false` で MMR だけに戻せる |
| 理由 | ✅ | 2部構成（①あなたの言葉 ②この本の根拠）。引用（第2段の判定の utterance_id。なければ、観点から探した本は観点の言葉を含む単位、それ以外は起点の意味づけの quote_text と重なる単位、それもなければ最初の単位）・②（判定が「あり」の内容紹介の40字以内の単位、なければ書誌の事実: 2冊に共通する書誌は「同じ〜」、観点の件名・検索語で見つけた本は「件名「〜」が付いた本」「書名に「〜」が入った本」）・根拠の関係はサーバーが決め、LLM は2つをつなぐ言葉だけを位置の印つきで書く（2026-12-02）。理由は②で終える。つなぎの検証（印・結び・売り込み・『』「」・人名・字数）に書き直しても落ちたら、本は外さずテンプレートの理由で出す（reason_source = template）。①か②が作れない本だけ次の本に入れ替える（網羅のときは同じテーマの次の本、なければ配り直し）。80字はプロンプトで頼む目安で、超えても捨てない |
| 表紙のない本 | ✅ | 表紙（NDL → Google Books）を取れない本は推薦せず、次の本にする（裏の3条件も同じ） |
| 速さ | ✅ | NDL の検索（3本ずつ。間隔は3秒のまま）・照合の判定と理由（4つずつ）・表紙を同時に動かす。結果と記録の順は順番に動かしたときと同じ。段階ごとの秒数を trace.timings とログに残す |
| 見せ方 | ✅ | 「終わる」のあと、種が飛んで 100% になり、1冊ずつ起点の本の右隣に置く。推薦のもとの本からツタが伸びて本が育ったら、本の詳細（表紙・書名・著者・出版者・出版年・ページ数・シリーズ・訳者など・件名・内容紹介）のモーダルでアンケート（理由の前。手書き）への回答を促し、「理由を見る」で同じモーダルに理由を出してアンケート（理由のあと）への回答を促し、「閉じる」で次のツタへ（reason_shown_at を残す。3回）。作るとき（`/generate`）は置かず、見せるとき（`/{id}/present`）に置く。詳細は `/generate` の応答に足す |
| 推薦の本の扱い | ✅ | 未読・acquired_via = recommendation で入り、読み終えるまで対話・意味づけ・推薦の材料にしない（眠っている本）。「新」の札が付いているあいだ、選ぶと理由のカードを出す |
| 4条件 | ✅ | proposed（見せる）と、裏で作る baseline・no_facets・no_content_check。同じ候補の検索結果を使い回す。baseline の起点は、聞いたきっかけの焦点の読んだ本 |
| 前の版のおすすめ（`/recommend/auto`・concept・対話中の「本を入れて」・仮置き） | ⏸ | API（`routers/recommend.py`）は残っているが、画面からは呼ばない |

### 2.7 知識グラフ（Neo4j）

| データベース | 中身 |
|---|---|
| `bookshelf`（確定スキーマ。`graph/kg/`） | 書誌（Book・Person・Subject・NDC・Series・Publisher）、所持と配置（OWNS・PLACED_IN・ADJACENT_TO）、対話（Session・Utterance・Cue（以前の TargetCluster））、意味づけ（Meaning・Theme・Facet・CHERISHES）、推薦（Recommendation・RecommendationRun・FitJudgment・RecommendationRejection・BookDescription）、ログ（MeaningEvent）。スキーマは `docs/knowledge_graph_schema.md`、制約は `scripts/kg_migrate.py` |
| `neo4j`（今のアプリのグラフ。`graph/main_kg/` など） | 本の特徴・概要（BookSummary）・前の版の意味づけ（Concept）・対話の記録（DialogueSession・Turn）・評価の前後の記録 |
| `bookshelftest` | テスト用（毎回空にする） |

| 機能 | 状況 |
|---|---|
| 書誌の取り込み（NDL SRU・Web NDL Authorities、著者の役割つき） | ✅ `graph/kg/ndl.py` |
| 埋め込み（テーマの統合・照合の第1段） | ✅ 手元で計算（`graph/kg/embedding.py`）。MiniLM（既定）と Ruri v3 130m・310m を設定で切り替え。Theme・Subject の埋め込みはモデルごとのプロパティ（`embedding_minilm` など） |
| 時点指定（ある時刻の並び・意味づけ） | ✅ `get_graph_as_of` |
| 実験の開始 | ✅ `/research/experiment/start`。開始より前の意味づけ・推薦は使わない |
| 本番の移行 | ✅ 2026-11-20 に `bookshelf` へ `scripts/kg_migrate.py` を実行（Cue・Facet の制約、以前の TargetCluster 63件を Cue に） |

### 2.8 評価のための記録

| 機能 | 状況 | メモ |
|---|---|---|
| 推薦の回の記録（trace） | ✅ | 候補・観点・照合の判定と通過数・点数・MMR の順・テーマの網羅（theme_coverage・theme_keys・allocation）・理由の書き直し・重みの感度分析（網羅を外したときの3冊も）・段階ごとの秒数（`RecommendationRun.trace`）。推薦ごとに theme_key も残す |
| 研究者用の推薦の記録の画面 | ✅ | `/research/recommendations`（`pages/RecommendationTrace.js`）。合言葉（環境変数 `RESEARCH_KEY`、ヘッダ `X-Research-Key`）で守る。前の版の記録は推薦した本と設定だけ出す |
| 対話のログ | ✅ | MeaningEvent の cue_start（型・焦点の本）・cue_end・cue_skipped・question_fallback・phase_end・cherish_choice・cherish_none・written_meaning・confirm_book と、意味づけの確認の操作 |
| 評価の集計 | ✅ | `scripts/recommendation_metrics.py`: 書誌的な距離・条件どうしの重なり・本1冊あたりの往復数・照合の通過率・重みの感度分析・テーマの網羅（使われたテーマの数・推薦に出たテーマの割合）。`scripts/cue_metrics.py`: 問いのきっかけの型ごと |
| 第三者判定用の CSV | ✅ | `scripts/export_judgement_csv.py`（条件名を伏せ、ランダムな順。キーは別ファイル） |
| 埋め込みモデルの比較 | ✅ | `scripts/make_labeling_sheet.py`（判定データの表）→ 研究者が label を埋める → `scripts/compare_embeddings.py`（AUC・分布・しきい値の候補・時間） |
| 対話の始まりと終わりの状態・育ちの振り返り | ✅ | 前の版からのもの（`graph/evaluation/`、`/evaluation/*`、見出しの「🌱 育ちを見る」） |
| 本棚からの問いかけ（試し） | ⏸ | 2026-11-13 にやめた（`frontend/src/config/features.js` の `shelfPrompts: false`）。サーバーの API は残っている |

### 2.9 LLM を使っているところ

| 場所 | 中身 |
|---|---|
| 対話の第1段階 | つなぎの一言と深掘り（`{message, move_on}`）。最初の問いはサーバーが作る |
| 対話の第2段階 | 書いた思い入れの短いラベル |
| 意味づけ | まとまりの発話からの取り出し・外した本の言い直しの候補 |
| 観点 | 意味づけごとの観点・件名・検索語 |
| 照合の第2段 | 本人の言葉と内容紹介の「あり／なし」 |
| 推薦の理由 | ①と②をつなぐ言葉だけ（本・引用・根拠は選ばせない） |
| 本の概要 | 前の版からのもの |

モデルは `claude-opus-5-5`（環境変数 `LLM_CLAUDE_MODEL` で変更可）。`LLM_MODE` = off / mock / live。開発では mock（`utils/llm_modes.py` の決まった応答）で動かす。

---

## 3. まだないもの・制限

| 項目 | 状況 |
|---|---|
| 改訂より前の意味づけの観点 | ❌ 意味の道の優先は、観点がないと効かない（P00-S5 の13件・P00-S3 の1件）。 未作成（`scripts/backfill_facets.py --apply`。実際の LLM を呼ぶ）。作るまで、それらの意味づけからの推薦は書誌の道だけ |
| 照合のしきい値（stage1_floor）・テーマの統合のしきい値 | 🟡 MiniLM 用の値のまま。判定データ（`backend/evaluation_exports/fit_labels.csv`、50組）の label を埋めて、モデルと一緒に決める |
| 照合の第2段の温度 | 🟡 指定できる LLM なら 0 を送る口を作った。今の Claude（思考が常に有効）は指定できないので既定のままで、FitJudgment.temperature は null |
| 2026-12-02 の移行 | ❌ 本番の知識グラフ（`bookshelf`）に `scripts/kg_migrate.py --database bookshelf` をまだ流していない（テーマの統合の件名の source・本ごとの basis を写す） |
| 対話の設定の仮の値 | 🟡 explainable_threshold・color_delta_e・本の密度のしきい値・20分・allowed_words（禁止語の例外）は予備実験で決める |
| 好きな順の重み | 🟡 preference_bonus（0.2）は仮の値。好きな順の一文が納得感に与える影響は、一文の有無で分けて見る（`Recommendation.favorite_note`） |
| 拡張の提案のしきい値 | 🟡 点数に「ラベルと本の文の類似度」を足したので、extension_threshold は予備実験で測り直す |
| 推薦の仮の値 | 🟡 stage1_floor・stage1_keep・mmr_lambda・flat_range・idf_corpus_size と、同時に動かす数（parallel_search 3・parallel_llm 4）は予備実験で決める |
| 表紙の色 | 🟡 2026-11-20 に計算済み（57冊のうち56冊。1冊は書影がない）。本を加えたら `scripts/compute_cover_lab.py --apply` をもう一度 |
| 続きの巻の判定 | 🟡 書名から巻を読む決まり（「三体2」なども拾う）を使うので、末尾が数字の書名で巻ではない本も外れることがある |
| 実際の LLM・ブラウザでの通しの確認 | 🟡 自動テストは偽物の LLM で通っている。対話の画面・推薦のモーダル（詳細・アンケートの案内）・研究者用の画面の見た目と、推薦の速さは実際の LLM・NDL・ブラウザで未確認 |
| 意味づけを育てる（合わせる・分ける・名前を変える） | ❌ 見送り |

---

## 4. テストとスクリプト

テスト: `backend/tests/`（unittest。271件）。`cd backend && ./venv/Scripts/python.exe -m unittest discover -s tests -t .`。
知識グラフのテストは Neo4j の `bookshelftest` を使い、LLM と外部 API は偽物。

| スクリプト（`backend/scripts/`） | 用途 |
|---|---|
| `kg_migrate.py` | 確定スキーマの制約・インデックスを入れ、以前の TargetCluster を Cue として読めるようにする（本番は `--production`） |
| `compute_cover_lab.py` | 表紙の平均色（Lab）を計算して SQLite に入れる（`--apply`） |
| `cue_metrics.py` | 問いのきっかけの型ごとの集計 |
| `backfill_facets.py` | 観点のない意味づけに観点を作る（引数なしで数えるだけ、`--apply` で作る） |
| `reembed.py` | 指定したモデルで Theme・Subject の埋め込みを計算し直す（ほかのモデルの分は消さない） |
| `make_labeling_sheet.py` | 照合の判定データの表を書き出す（推薦の記録から（意味づけ・本）の組をランダムに） |
| `compare_embeddings.py` | 埋め込みモデルを比べる |
| `recommendation_metrics.py` | 推薦の評価の集計 |
| `export_judgement_csv.py` | 第三者判定用の CSV |
| `export_meaning_events.py` | 意味づけ・対話のログを CSV に |
| `export_evaluation.py` | 前の版の評価の記録を CSV / JSON に |
| `kg_import_app.py`・`kg_verify_import.py` | 今のアプリのデータを確定スキーマに取り込む・確かめる |
| `kg_seed_sample.py`・`kg_seed_meaning_scenario.py` | サンプルデータ |
| `summarize_books.py`・`backfill_*.py`・`migrate_*.py` | 前の版からの概要づくり・埋め直し・移行 |

## 5. バックアップ（`backend/`）

データを消す・書き換える前に残したもの（`neo4j_backup_*.json`・`sqlite_backup_*.json`・`shelf_layout_backup_spine_20261105.json`）。
2026-11-13・14 のもの: 著者のそろえの前（`authors_before_unify`）・意味づけと未読の前（`meanings_and_unread`）・持ち主のいない著者（`orphan_authors`）・配置の履歴（`placement_history`）。

## 6. 主なファイル

| 何 | どこ |
|---|---|
| メイン画面 | `frontend/src/pages/Home.js` |
| グリッドの本棚 | `frontend/src/components/GridShelfView.js` |
| 本の詳細 | `frontend/src/components/companion/BookFocusPanel.js` |
| 対話パネル・意味づけの確認 | `frontend/src/components/dialogue/DialoguePanel.js`、`MeaningReview.js` |
| 推薦のモーダル・理由のカード | `frontend/src/components/recommend/RecommendationShow.js`、`Provisional.js`、`RecProgress.js` |
| 研究者用の推薦の記録 | `frontend/src/pages/RecommendationTrace.js` |
| 本を探す | `frontend/src/pages/Search.js` |
| 本棚の切り替え | `frontend/src/components/shelves/ShelfSwitcher.js`、`context/ShelvesContext.js` |
| 本棚の共有状態（選んだ本・強調・つながり） | `frontend/src/context/ShelfWorkspaceContext.js` |
| 本棚 API | `backend/routers/bookshelf.py`、`routers/shelves.py` |
| 対話 | `backend/routers/dialogue.py`、`graph/kg/dialogue_flow.py`（進行・問いの検証）、`graph/kg/dialogue_plan.py`（問いのきっかけ） |
| 意味づけ | `backend/routers/meanings.py`、`graph/kg/meaning_service.py`、`graph/kg/facets.py`（観点） |
| 推薦 | `backend/routers/recommendations.py`、`graph/kg/recommender.py`（段階A〜C・テーマの網羅）、`graph/kg/description.py`、`graph/kg/ndl.py` |
| 表紙の色 | `backend/graph/kg/cover_color.py`、`scripts/compute_cover_lab.py` |
| 確定スキーマの読み書き | `backend/graph/kg/repository.py`（1関数1クエリ）、`models.py`、`migrate.py` |
| 設定 | `backend/config/dialogue.json`・`meaning.json`・`recommend.json`・`question_weights.json` |
| 研究者用 | `backend/routers/research.py`（実験の開始）、`backend/researcher.py`（合言葉） |
| 前の版のおすすめ（画面からは呼ばない） | `backend/routers/recommend.py`、`graph/recommendation/store.py` |
| 今のアプリのグラフ（`neo4j`）の読み書き | `backend/graph/main_kg/neo4j_crud.py` |
| 本の特徴・関係する本・概要・読んだかどうか | `backend/graph/main_kg/book_features.py`、`related.py`、`summarize.py`、`summaries.py`、`reading.py` |
| 本棚の形（グリッド／背表紙） | `backend/utils/shelf_geometry.py` |
| 本棚ごとのデータの分け方 | `backend/participant.py` |
