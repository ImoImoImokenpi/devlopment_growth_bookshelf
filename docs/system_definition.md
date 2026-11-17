# 育つ本棚 実装の定義（スキーマ・知識グラフ・意味づけ・推薦）

2026-11-13 時点の実装をまとめたもの。コードと食い違うときはコードが正。
決めるまでの経緯は [knowledge_graph_schema.md](knowledge_graph_schema.md)（6章）と
[meaning_method.md](meaning_method.md)（7・8章）にある。

- **第1部 スキーマ定義**: ノード・関係・プロパティ・制約・守る決まり
- **第2部 知識グラフ定義**: 層の考え方、データの入り方、データベースの分け方、読み書きの関数
- **第3部 意味づけ定義**: 意味づけの種類、取り出しから確認・統合・拡張の提案までの流れ、設定・ログ・API
- **第4部 推薦定義**: 候補生成・得点づけ・LLM による選択と検証・仮置き・反応

コードの場所（`backend/` から）:

| 何 | どこ |
|---|---|
| 型（Pydantic） | `graph/kg/models.py` |
| 制約・インデックス | `graph/kg/migrate.py`、`scripts/kg_migrate.py` |
| リポジトリ層（1つの関数で Cypher は1つ） | `graph/kg/repository.py` |
| 書誌の取り込み（NDL） | `graph/kg/ndl.py` |
| アプリとの同期（書誌・配置） | `graph/kg/sync.py` |
| 対話の記録 | `graph/kg/dialogue_meaning.py` |
| 意味づけの反映 | `graph/kg/meaning_service.py`、`routers/meanings.py` |
| 推薦 | `graph/kg/recommender.py`、`routers/recommendations.py`、画面は `frontend/src/components/recommend/Provisional.js` |
| 埋め込み・LLM の出力の検証・設定 | `graph/kg/embedding.py`、`graph/kg/llm_json.py`、`graph/kg/config.py`、`config/*.json` |

---

# 第1部 スキーマ定義

## 1.1 ノード

太字は一意キー（一意制約あり）。日時はすべて UTC の datetime。

### 書誌層（全利用者で共有）

| ノード | プロパティ | 説明 |
|---|---|---|
| `Book` | **isbn**, title, ndl_bib_id, pub_date, edition, pages | ndl_bib_id は NDL の NDLBibID。pub_date は日付（「2013.12」→ 2013-12-01）か、直せなければ文字列 |
| `Person` | **ndl_auth_id**, name, yomi, wikidata_id | 著者・寄与者。典拠 ID がなければ `name:名前`（表記ゆれをそろえた名前） |
| `Subject` | **ndl_auth_id**, label, embedding | 件名（NDLSH・NDLNA）。典拠 ID がなければ `label:件名`。embedding はテーマとの照合で使う |
| `NDC` | **code**, label, level | 分類。level は 1〜4（913.6 → 9・91・913・913.6） |
| `Publisher` | ndl_auth_id, name | 出版者。ndl_auth_id が MERGE のキー（典拠がないので `name:出版者名`。一意制約ではなくインデックス） |
| `Series` | **id**, title | 作品のシリーズ（上・下巻、1〜6巻など）。id は `title:シリーズ名`。叢書名（講談社文庫など）は入れない |

### 配置層

| ノード | プロパティ | 説明 |
|---|---|---|
| `User` | **id**, condition | 利用者 = 本棚。id は本棚のスコープID（P00-S3 など）。condition は実験条件（baseline / proposed） |
| `Shelf` | **id**, name | 本棚（1人1つ。id は User と同じ） |
| `Group` | **id**, label | 本のまとまり（今のアプリでは作っていない） |

### 意味づけ層

| ノード | プロパティ | 説明 |
|---|---|---|
| `Session` | **id**, started_at, ended_at, condition | 対話。condition は利用者から写す |
| `Utterance` | **id**, speaker, type, text, turn, created_at | 発話。speaker は user / system。type は speech（話した）/ selection（選択肢を選んだ。選んだ文が text）/ edit（自由記述で直した）。turn は対話の中の順番（1から） |
| `Meaning` | **id**, kind, status, polarity, reason_text, theme_label, theme_kind, quote_text, confidence, valid_from, invalid_at, created_at, decided_at | 意味づけ（第3部）。status は本ごとの状態から決まる |
| `Theme` | **id**, label, kind, embedding | 持ち主の言葉から生まれた概念。id は UUID。kind は period / event / emotion / value / taste |
| `MeaningEvent` | id, at, user_id, session_id, action, meaning_id, kind, isbn, result, choice, similarity, round, shown, accepted, declined, deferred, elapsed_ms, detail | 意味づけの操作の記録（評価用） |

### 推薦

| ノード | プロパティ |
|---|---|
| `Recommendation` | **id**, rank, score, reason_text, quoted_text, condition, created_at, grounding_relation_ids, paths, response, rating_interest, rating_convincing, responded_at |
| `QuestionCue` | **id**, kind（accepted / moved）, isbns, created_at, used_at, used_in |
| `RecommendationRun` | **id**, condition, status（ok / none_valid / no_seeds / no_candidates / llm_error / error）, error, created_at, trace（JSON の文字列） |

- `grounding_relation_ids`: 理由の根拠にした関係 ID（第4部 4.1）。`paths`: 候補に至った経路（JSON の文字列。評価用）
- rating_interest・rating_convincing は使っていない（評価は質問紙で別にとる）
- `QuestionCue`: 次の対話の最初の問いの候補。推薦の本を棚に加えた・別の場所に置いたときに作る

## 1.2 関係

| 層 | 関係 | プロパティ | 説明 |
|---|---|---|---|
| 書誌 | `(Book)-[:WRITTEN_BY]->(Person)` | order | 著者。order は書誌に載っている順（0から） |
| | `(Book)-[:CONTRIBUTED_BY]->(Person)` | role, order | 訳・編・絵など（translator / editor / illustrator / supervisor / other） |
| | `(Book)-[:HAS_SUBJECT]->(Subject)` | | |
| | `(Book)-[:CLASSIFIED_AS]->(NDC)` | | いちばん細かい分類につなぐ |
| | `(NDC)-[:BROADER]->(NDC)` | | 下位 → 上位 |
| | `(Book)-[:PUBLISHED_BY]->(Publisher)` | pub_date | |
| | `(Book)-[:PART_OF_SERIES]->(Series)` | ordinal | 巻（上=1・中=2・下=3、数字はその数） |
| 配置 | `(User)-[:OWNS]->(Book)` | since, removed_at | 所持（本棚にある本） |
| | `(User)-[:HAS_SHELF]->(Shelf)` | | |
| | `(Book)-[:PLACED_IN]->(Shelf)` | tier, position, valid_from, valid_to | 段（0から）と位置（0から） |
| | `(Book)-[:ADJACENT_TO]->(Book)` | shelf_id, valid_from, valid_to | 同じ段で隣のマス。ISBN の小さい方 → 大きい方の片方向だけ |
| | `(Book)-[:IN_GROUP]->(Group)` | shelf_id, valid_from, valid_to | |
| 意味づけ | `(Session)-[:HELD_BY]->(User)`、`(Meaning)-[:HELD_BY]->(User)` | | |
| | `(Utterance)-[:SAID_IN]->(Session)` | | |
| | `(Session)-[:ASKED_ABOUT]->(Book)` | explainability | |
| | `(Meaning)-[:ABOUT_BOOK]->(Book)` | status, decided_at | 本ごとの確認状態（proposed / confirmed / rejected） |
| | `(Meaning)-[:EXPRESSES]->(Theme)` | | |
| | `(Meaning)-[:ALIGNED_WITH]->(Subject)` | | テーマが件名と一致したとき（Theme は作らない） |
| | `(Meaning)-[:DERIVED_FROM]->(Utterance)` | | 根拠の発話（持ち主の発話だけ。1本以上） |
| | `(Meaning)-[:SUPERSEDES]->(Meaning)` | at, isbn | 新 → 旧。isbn があれば「その本についての置き換え」 |
| | `(Meaning)-[:EXTENSION_PROPOSED]->(Book)` | round, proposed_at, score, result, decided_at | 拡張の提案。result は accepted / declined / deferred（答えるまで空） |
| 推薦 | `(Recommendation)-[:FOR_USER]->(User)`、`[:RECOMMENDS]->(Book)`、`[:ANCHORED_AT]->(Book)` | | ANCHORED_AT は仮置きする隣の本（経路の起点） |
| 次の問いの候補 | `(QuestionCue)-[:FOR_USER]->(User)`、`[:ABOUT_BOOK]->(Book)`、`[:FROM_RECOMMENDATION]->(Recommendation)` | | |
| 推薦の記録 | `(RecommendationRun)-[:FOR_USER]->(User)`、`(Recommendation)-[:IN_RUN]->(RecommendationRun)` | | 研究者用（第4部 4.9） |
| | `(Recommendation)-[:GROUNDED_IN]->(Meaning)` | | |
| | `(Recommendation)-[:VIA]->(Subject / Person / NDC / Series)` | | |

## 1.3 制約とインデックス（`graph/kg/migrate.py`、名前はすべて `kg_` で始まる）

- 一意制約: Book.isbn、Person.ndl_auth_id、Subject.ndl_auth_id、NDC.code、Series.id、User.id、Shelf.id、Group.id、
  Session.id、Utterance.id、Meaning.id、Theme.id、Recommendation.id
- インデックス: Meaning.status、Meaning.kind、Publisher.ndl_auth_id、ADJACENT_TO.valid_to、PLACED_IN.valid_to、IN_GROUP.valid_to

## 1.4 守る決まり

1. **削除しない**。配置の関係は valid_to、Meaning は invalid_at、所持は removed_at を付ける。リポジトリ層に削除の関数はない
2. **Meaning は DERIVED_FROM を1本以上持つ**。根拠は、その利用者の対話の持ち主の発話（speaker = user）だけ
3. **kind ごとの本・テーマの数**を検証する（第3部の表）
4. **直すときは新しい Meaning を作る**。SUPERSEDES で古い方につなぎ、古い方（またはその本の ABOUT_BOOK）を無効にする
5. **推薦の根拠にできるのは** status = confirmed で invalid_at が null の Meaning だけ。no_meaning は使わない
6. **ADJACENT_TO は片方向だけ**保存し、検索では向きを無視する
7. **本棚の更新は差分だけ**。なくなった PLACED_IN / ADJACENT_TO / IN_GROUP に valid_to を付け、新しいものを作り、変わらないものは触らない
8. **書誌ノードは一意キーで MERGE**。典拠 ID がなければ仮のキー（`name:`・`label:`・`title:`）
9. **日時はすべて UTC の datetime**。タイムゾーンのない日時は受け付けない
10. **利用者をまたがない**。本と書誌ノード（著者・件名・分類など）は全員で共有するが、意味づけ・テーマ・並びはその対話・本棚の持ち主のもの。
    意味づけ・テーマ・隣どうしをたどるクエリは、必ず HELD_BY・HAS_SHELF で本人に絞る（推薦の経路・強さ・根拠、拡張の提案の隣の本）。
    テーマは人ごとで、ほかの利用者の意味づけが表しているテーマにはつなげない（ForeignThemeError）。テストは `tests/kg/test_user_isolation.py`

---

# 第2部 知識グラフ定義

## 2.1 層

| 層 | 中身 | 誰のものか | どこから来るか |
|---|---|---|---|
| 書誌層 | 本・著者・件名・分類・出版者・シリーズ | 全利用者で共有 | 国立国会図書館（NDL）の書誌と典拠 |
| 配置層 | 所持・本棚・段と位置・隣どうし | 利用者ごと | アプリの本棚（SQLite の shelf_layouts）を写す |
| 意味づけ層 | 対話・発話・意味づけ・テーマ | 利用者ごと | 対話から LLM が取り出し、持ち主が確かめたもの |
| 推薦 | 推薦の記録と反応 | 利用者ごと | 意味づけ層から始まる経路で NDL から見つけた本（第4部） |

時間は**有効な期間**で持つ。配置は `[valid_from, valid_to)`、所持は `[since, removed_at)`、意味づけは `[valid_from, invalid_at)`。
`get_graph_as_of(利用者, 時点)` で、その時点の所持・並び・まとまり・意味づけ（その時点の status）を取り出せる。

## 2.2 データベース

同じ Neo4j サーバー（Enterprise 版）の中で、用途ごとにデータベースを分けている。

| データベース | 中身 |
|---|---|
| `bookshelf` | **確定スキーマ（この文書）**。アプリが書誌・配置・対話・意味づけを書く（環境変数 KG_DATABASE で変更可） |
| `neo4j` | 今のアプリの以前のスキーマ（Concept・SHELF_NEXT など）。おすすめと対話の材料がまだここを読む |
| `bookshelftest` | テスト用（テストのたびに空にする） |
| `bookshelfsample` | サンプルデータ（`scripts/kg_seed_sample.py`） |
| `bookshelfscenario` | 意味づけの反映のシナリオ（`scripts/kg_seed_meaning_scenario.py`） |

本番のデータベース（`neo4j`）にはスクリプトもテストも `--production` を付けない限り書き込めない（`graph/kg/db.py`）。

## 2.3 書誌の取り込み（`graph/kg/ndl.py`）

1. ISBN で NDL サーチ SRU（dcndl 形式）を引く。問い合わせは3秒以上あけ、429・時間切れは待ってやり直す（10→30→60秒）
2. 返ってきた書誌のうち **NDL 自身の書誌（R100000002）だけ**を使う（NII 由来の書誌には典拠 ID がない）
3. 取り出すもの:
   - title ← dcterms:title、ndl_bib_id ← NDLBibID、pub_date ← dcterms:date（なければ issued）、edition ← dcndl:edition、pages ← extent（「294p」→ 294）
   - 著者: dcterms:creator の典拠（ID・名前・読み）と、dc:creator の表記（「岸見一郎, 古賀史健 著」）を名前で突き合わせ、
     役割と順番は dc:creator に従う。訳・編・絵などは CONTRIBUTED_BY
   - 件名: dcterms:subject の典拠つきのもの（NDLSH・NDLNA）
   - 分類: NDC9 → なければ NDC10 → なければ NDC8
   - シリーズ: dcndl:volume があれば dc:title の値をシリーズ名にし、巻を ordinal に。なければ書名から（「深夜特急 5」）
4. NDL に書誌がない・NDL が答えないときは、アプリが登録した書誌（SQLite の registered_books）から作る。
   その著者は、同じ名前で典拠 ID を持つ人がいればその人につなぐ
5. 著者名の前処理（`graph/main_kg/book_features.py`）: 役割の語（著・訳・編・絵・監修 など）を外す、
   1文字の作・文・画・絵・述・談は空白かかっこで区切られているときだけ役割とみなす、日本語の字の間の空白を消す

## 2.4 アプリとの同期（`graph/kg/sync.py`）

SQLite の今の本棚を正として、まるごと合わせ直す（`sync_participant`）:

1. User（condition は `bookshelves.condition`）と Shelf
2. 本棚にある本の書誌（まだ入っていない本だけ。2.3）
3. 所持: 本棚にある本 = 所持。なくなった本は removed_at
4. 並び: 段 = shelf_index、位置 = order_index。`update_shelf_state` で差分だけ

並べ替えの保存・本を外す・手元から加える・本棚の移動のあとに、バックグラウンドで実行する（KG_SYNC=0 で停止）。
対話を始めるときにも実行する。最初の取り込みは `scripts/kg_import_app.py`、
SQLite との突き合わせは `scripts/kg_verify_import.py`。

## 2.5 リポジトリ層の関数（`graph/kg/repository.py`）

| 区分 | 関数 |
|---|---|
| 利用者・所持 | `upsert_user`、`upsert_shelf`、`add_ownership`、`end_ownership`、`owned_isbns` |
| 書誌 | `upsert_book`、`existing_isbns`、`find_person_keys_by_name`、`get_book_detail` |
| 配置 | `update_shelf_state`、`shelf_books` |
| 対話 | `create_session`、`end_session`、`add_utterance`、`session_utterances`、`session_user` |
| 意味づけ | `create_meaning`、`confirm_meaning`、`reject_meaning`、`decide_books`、`replace_for_book`、`revise_meaning`、`add_book_to_meaning`、`get_meaning`、`list_meanings`、`meaning_session`、`meaning_utterances` |
| テーマ | `user_themes`、`subjects`、`set_subject_embeddings`、`attach_theme` |
| 拡張の提案 | `extension_context`、`record_extension_proposals`、`decide_extension`、`deferred_extensions` |
| 問いの対象 | `find_question_targets`（今隣り合う組を、同じ著者×3＋同じ件名×2＋同じシリーズ×3 の低い順に。確認済みの connection・no_meaning がある組は外す。重みは `config/question_weights.json`） |
| 推薦 | `recommend_meaning_seeds`、`recommend_bib_seeds`、`recommend_exclusions`、`save_recommendation`、`record_response`、`pending_recommendations`、`get_recommendation`（`find_candidates` は古い版。アプリでは使っていない） |
| 次の問いの候補 | `create_question_cue`、`take_question_cue` |
| 時点指定・ログ | `get_graph_as_of`、`log_event`、`list_events` |

## 2.6 画面での使われ方

- 本の詳細パネルの書誌（書名・著者と役割・出版社・発行・版・シリーズ・ページ・分類・件名）は `bookshelf` から読む
  （`GET /knowledge_graph/book/{isbn}/bibliographic`）。表紙・高さ・ジャンル・内容紹介は SQLite
- 対話の発話は、今のグラフと `bookshelf` の両方に残す。意味づけの反映は `bookshelf` に書く
- 対話の中で本を足す機能（「本を入れて」）はなくした。頼まれても本は加えず、本棚の話に戻す

---

# 第3部 意味づけ定義

## 3.1 意味づけの種類（Meaning.kind）

| kind | 何を表すか | 本 | テーマ | 例 |
|---|---|---|---|---|
| connection | 2冊の間のつながり | 2冊 | なし | 「この2冊は同じ頃に読んだ」 |
| evocation | 1冊が持ち主にとって何か・何を思い出させるか | 1冊 | 1つ | 『深夜特急』→「逃げたくなったとき」 |
| group | 2冊以上のまとまり | 2冊以上 | 1つ | 3冊 →「就活で落ち込んだ時期の支え」 |
| value | 本を離れた好み・大事にしていること | なし | 1つ | 「自分の価値は他人の評価で決まらない」 |
| no_meaning | 「特に理由はない」の記録 | 2冊以上 | なし | 『広辞苑』と『夜と霧』 |

- テーマは、確かめる前は `theme_label`・`theme_kind` に持ち、確かめたあとに Theme（EXPRESSES）か Subject（ALIGNED_WITH）につなぐ
- polarity: 否定（「〜ではない」「〜は置かない」）は -1、それ以外は 1
- no_meaning は推薦の根拠に使わず、問いの対象からその組を外すのに使う

## 3.2 状態

- **本ごと**（ABOUT_BOOK.status）: proposed → confirmed（当てはまる）/ rejected（外した本の a〜d）
- **Meaning.status** は本ごとの状態から決める: 1冊でも confirmed → confirmed、確認待ちがなく confirmed もない → rejected（invalid_at を付ける）
- 本のない value は「合っている／合っていない」で confirmed / rejected

## 3.3 流れ

```
対話の締めくくり
  └→ 抽出（LLM）………………………… proposed の意味づけ
       └→ 確認（本ごとのチェック。最初から全部チェック済み）
            ├ チェックした本 → confirmed
            └ 外した本 → a 言葉が少し違う / b 理由が違う / c 特に理由はない / d 答えたくない
       └→ confirmed になった直後: テーマの統合 → 拡張の提案（最大2回）
```

### 抽出（`extract`、LLM）
- 入力: 本棚の本（B1… と段・位置）と、対話の発話（持ち主の発話に U1…）
- 出力（JSON）: kind・polarity・books・theme（label・kind）・reason・utterances・quote・confidence
- 決まり: まとまりの中で1冊だけ違う理由が語られたら、その本は group から外して別の evocation にする。ラベルと理由は持ち主の言葉で20字以内。
  根拠は持ち主の発話の ID を必ず付ける
- 検証: JSON をスキーマで検証（本棚にない本・持ち主の発話でない ID・kind ごとの数）。不正なら最大2回出し直させる
- 根拠の照合: quote が指した発話に含まれるか（空白・記号は無視）。違っていても quote を含む持ち主の発話があればそちらに寄せる。
  見つからない候補は残さない

### 確認（`confirm`）
- 確認の文（テンプレート。持ち主の言葉をそのまま使う）:
  - group「この本たちは『〜』でまとまっている、で合っていますか？当てはまる本にチェックしてください」
  - evocation「この本は『〜』の本、で合っていますか？」、connection「この2冊は『〜』でつながっている、で合っていますか？…」
  - value「『〜』を大事にしている、で合っていますか？」（否定は「〜ではない」の形）

### 外した本（`resolve`）

| 選択 | すること |
|---|---|
| a 言葉が少し違う | 言い直しの候補（LLM が2〜3個。話した内容から離れず表現だけ変える）から選ぶか、自分で入力する。選んだ文を Utterance（selection、入力なら edit）に残し、その本1冊の evocation を confirmed で作る。SUPERSEDES {isbn} で元につなぎ、元のその本は rejected |
| b 理由が違う | 短い問い（「『〜』は、どんな理由でここに置きましたか？」）に答える。答えを Utterance（speech）に残し、その本について取り出し直す（proposed）。元のその本は rejected |
| c 特に理由はない | 元のその本は rejected。その本とまとまりの残りの本で no_meaning を confirmed で作る |
| d 答えたくない | 元のその本は rejected。それ以上は何も作らない |

隣り合う本などの組について直接「特に理由はない」を選ぶこともできる（`no_meaning`）。

### テーマの統合（confirmed になった直後）
1. 件名と一致: 正規化して同じ文字、または埋め込みの類似度が `subject_align_threshold` 以上 → ALIGNED_WITH（Theme は作らない）
2. 同じ利用者の既存のテーマとの類似度が `theme_merge_threshold` 以上 → そのテーマに EXPRESSES
3. どちらでもない → 新しい Theme（UUID、ラベルの埋め込みつき）

### 拡張の提案（confirmed になった直後。group・connection・evocation）
- 候補: 所持している本のうち、この意味づけにまだない・これまでに提案していない本（LLM は使わない）
- 点数: その本につながるほかの確定した意味づけのテーマとの類似度の最大値 ＋ ボーナス
  （別の段にある、またはこの意味づけの本と隣り合っていなければ `extension_bonus`）
- `extension_threshold` 以上の上位を `extension_max_books` 冊まで提示する。なければ提案しない
- 提案文（テンプレート）「『〜』に、ほかにも当てはまる本はありますか？」。チェックボックス（最初はチェックなし）と「あとで答える」
- チェックした本: accepted。ABOUT_BOOK を confirmed で足し、選んだ操作を Utterance（selection）にして DERIVED_FROM でつなぐ
- チェックしなかった本: declined（この意味づけでは二度と提案しない）。「あとで」: deferred（次の対話の最初に出す）
- 1つの意味づけで最大 `extension_max_rounds` 回。2回目は1回目に accepted があったときだけ

## 3.4 設定（`backend/config/meaning.json`）

| 項目 | 値 | 仕様の値 |
|---|---|---|
| embedding_model | sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2（手元で動かす。外部に送らない） | |
| subject_align_threshold | 0.95 | 0.85 |
| theme_merge_threshold | 0.80 | 0.85 |
| extension_threshold | 0.6 | 0.6 |
| extension_bonus | 0.1 | 0.1 |
| extension_max_books / extension_max_rounds | 5 / 2 | 3〜5 / 2 |
| label_max_chars / llm_retries | 20 / 2 | |

閾値は、手元のモデルでテーマらしいラベルを15組ほど測って決めた（理由は meaning_method.md の8章）。
テストとシナリオは仕様の値で動く（`graph/kg/scenario.py`）。

## 3.5 評価のログ（MeaningEvent）

| action | 記録すること |
|---|---|
| extract | 取り出した数（shown）と種類 |
| extract_ungrounded / extract_failed | 根拠が見つからず外した候補・残せなかった候補 |
| confirm_book | 本ごとの確認の結果（confirmed / rejected / a / b / c / d）、a のときは choice（selection / edit） |
| no_meaning | 組について「特に理由はない」 |
| theme_integration | 統合の結果（subject_exact / subject_embedding / existing_theme / new）と類似度 |
| extension_round | 提案の回（round）・提示した冊数（shown）・本と点数 |
| extension_answer | 回・提示した冊数・accepted / declined / deferred の冊数 |

どれも at（UTC）と elapsed_ms（画面に出してから答えるまでの時間）を持つ。`scripts/export_meaning_events.py` で CSV に書き出す。

## 3.6 API（`routers/meanings.py`）

| API | 中身 |
|---|---|
| `POST /meanings/extract` | 対話から意味づけを取り出す（session_id） |
| `GET /meanings?session_id=…` | その対話の意味づけ（確認の情報つき） |
| `GET /meanings/{id}/confirmation` | 確認の文と本の一覧 |
| `POST /meanings/{id}/confirm` | 本ごとのチェック（checks）、value は applies |
| `POST /meanings/{id}/books/{isbn}/rephrase-options` | 言い直しの候補 |
| `POST /meanings/{id}/books/{isbn}/resolve` | 外した本の a〜d（text・source） |
| `GET /meanings/{id}/extension` | 拡張の提案の候補（なければ null） |
| `POST /meanings/{id}/extension` | 拡張の提案への答え（accepted・deferred） |
| `POST /meanings/no-meaning` | 組について「特に理由はない」 |
| `GET /meanings/deferred` | 「あとで」にした拡張の提案 |

どの API も elapsed_ms を受け取り、その意味づけ・対話が今開いている本棚のものかを確かめる。
`POST /dialogue/start` の返事には `deferred_extension`（「あとで」にした提案）が含まれる。

画面の部品は `frontend/src/components/dialogue/MeaningReview.js`（確認・言い直し・拡張の提案）。

## 3.7 今のアプリ（"neo4j" データベース）との関係

- 確かめた肯定の group・evocation・connection は、今のグラフの Concept にも書く（対話の材料「これまでの意味づけ」がまだそこを読むため）
- 今のアプリのおすすめ（`routers/recommend.py`、今のグラフの Concept を読む）は、画面からは呼ばなくなった（第4部の推薦に置き換えた）
- 否定の意味づけ・value・no_meaning は Concept にしない

---

# 第4部 推薦定義

`graph/kg/recommender.py`（段階A〜C）と `routers/recommendations.py`（段階D・E）。設定は `backend/config/recommend.json`。

## 4.1 経路と関係 ID

推薦の候補は、必ず**意味づけ層から始まる経路**を持つ（proposed の利用者）。

| 起点 | 経路 |
|---|---|
| テーマ | `[User -value-> ]Theme <-evocation/group- 手持ちのBook -(WRITTEN_BY｜HAS_SUBJECT｜CLASSIFIED_AS)-> 書誌ノード <- 候補のBook` |
| つながり | `手持ちのBook1 -connection- 手持ちのBook2`、2冊が**共通して持つ**書誌ノード `<- 候補のBook` |
| テーマの言葉 | `手持ちのBook -evocation/group- Theme -HAS_WORD- 言葉 <-TITLE_HAS- 候補のBook`（言葉はテーマのラベルの漢字・カタカナの語。起点の本と同じ分類の中で、2010年以降の本） |

- 意味づけは、status = confirmed・invalid_at が空・polarity = 1 で、本ごとの状態（ABOUT_BOOK.status）も confirmed、かつ所持中の本だけ
- value（本のない好み）は、同じテーマの evocation・group があるときに経路の先頭に付く（User → Theme）
- 関係 ID: 意味づけの関係は **Meaning の id**、書誌の関係は **`種類:ISBN:キー`**（例 `WRITTEN_BY:9784…:00104237`）。
  テーマの言葉は `HAS_WORD:テーマのid:言葉` と `TITLE_HAS:ISBN:言葉`
- 小説には NDL の件名がほとんど付かず、分類も 913.6 だけなので、著者以外のつながりはテーマの言葉の道から出る
- 経路は候補ごとにすべて残し、推薦を記録するときに `Recommendation.paths` に JSON で保存する

baseline の利用者（実験条件）は、意味づけを使わず、手持ちの本の書誌ノードだけを起点にする（`Book -> 書誌ノード <- 候補`）。

## 4.2 段階A 候補生成

1. 起点の経路を集め、書誌ノードごとにまとめて強い順に並べる。著者・件名を先に探し、分類（NDC）は、それまでの候補が
   `ndc_only_when_fewer_than`（20）冊に満たないときだけ探す（分類は広く当たり、NDL は書名順に返すため）。全部で `max_seed_nodes`（8）個まで
2. その書誌ノードで NDL を探す（`ndl.search_books`。著者名 `creator=`・件名 `subject=`・分類 `ndc=`、1つにつき `search_per_node` 冊。NDL 自身の書誌で ISBN のあるものだけ。同じ問い合わせは1日使い回す）
3. 見つかった本が、本当にその書誌ノードを持つかを確かめる（訳者として当たった本などは除く）。テーマの言葉は、書名か件名にその言葉がそのまま含まれる本だけ
   - 探す順は、言葉・著者・件名を強い順のまま交互にする。1人の著者から残す候補は `max_per_author`（3）冊まで
   - NDL は書名の五十音順でしか返さず、先頭の500件までしか取れない。言葉で探すときは、その500件の中の日ごとに変わる位置から取る（同じ日なら同じ結果）
4. 除く本: 所持したことのある本・「いらない」と答えた本・仮置き中の本・手持ちと同じ書名の本。同じ書名の別の版は1冊にまとめる

NDL は問い合わせの間隔を3秒以上空けるので、1回の推薦に30秒ほどかかる。

## 4.3 段階B 得点づけ

```
score = w1 × 意味づけの強さ + w2 × 書誌的な近さ − w3 × 重複ペナルティ
```

| 項 | 決め方 |
|---|---|
| 意味づけの強さ | 同じテーマを表す確認済みの意味づけの確信度を合わせたもの（1 − Π(1 − 確信度)）。value があれば `value_bonus` を足す（上限1）。それに 0.5^(最後に語られてからの日数 / `half_life_days`) を掛ける。つながりは connection の確信度 × 減衰。baseline はその書誌ノードを持つ手持ちの本の数（最大で1） |
| 書誌的な近さ | 0.5 × min(1, 3 / 経路長) ＋ 0.5 × min(1, 起点の本と重なる書誌ノードの数 / 3) |
| 重複ペナルティ | すでに上に選んだ本との似かたの最大値（同じ著者なら1、同じ NDC だけなら0.5。MMR のように1冊ずつ選ぶ） |

候補が複数の経路を持つときは、いちばんよい経路で強さと近さを決める。
上位10件には同じ著者を `max_same_author_top10`（2）冊までしか並べない（著者の違う候補が尽きたときだけ越える）。上位 `top_n`（20）件を段階Cに渡す。

| 設定（`config/recommend.json`） | 値 |
|---|---|
| w1・w2・w3 | 1.0・0.6・0.3 |
| half_life_days | 30 |
| value_bonus | 0.2 |
| max_seed_nodes・search_per_node・ndc_only_when_fewer_than | 8・10・20 |
| max_per_author・theme_words_per_theme・word_from_year | 3・2・2010 |
| top_n・max_same_author_top10・pick | 20・2・3 |
| llm_retries・reason_max_chars | 2・80 |

## 4.4 段階C 再ランキングと理由（LLM、設計書 5.4）

候補（book_id = ISBN・書名・著者・件名・分類・得点）と、候補ごとの部分グラフ（経路と、経路上の関係: relation_id・種類・from・to・reason・confirmed・根拠の発話）を JSON にして渡し、3冊を選ばせる。

検証（1つでも通らない推薦は捨てる）:

| 検証 | proposed | baseline |
|---|---|---|
| book_id が候補にある | ○ | ○ |
| anchor_book_id がその候補の経路の起点 | ○ | ○ |
| 根拠の関係 ID がその候補の部分グラフにある | ○ | ○ |
| 根拠の関係が confirmed = true（確認済みの意味づけ） | ○ | 書誌の関係だけ |
| 理由の「」の中が、根拠の関係のもとの発話にそのまま含まれる（空白・全角半角はそろえて比べる）。quoted_text も同じ | ○（「」は必須） | 「」を使わない |
| 理由に起点の本の書名がある・80字以内・売り込みの言葉（きっと・気に入・必ず など）がない | ○ | ○ |

捨てた分は、選んだ本と捨てた本を除いた残りの候補で、LLM に選び直させて補う（最大 `llm_retries` 回）。足りなければ少ないまま返す（0件のこともある）。
LLM の出力が JSON として読めないときは1回出し直させ、それでもだめなら何も保存しない。**根拠のない理由は保存も表示もしない。**

通った推薦は、候補の本を書誌層に取り込んでから `save_recommendation` で記録する（GROUNDED_IN は根拠にした Meaning、VIA は経路の書誌ノード、ANCHORED_AT は起点の本）。
`save_recommendation` は、根拠の Meaning がない推薦を baseline の利用者のときだけ受け付ける。

## 4.5 段階D 仮置き

- 推薦した本を、起点の本の**右隣**に置く（グリッドの本棚の挿入の決まり。行のグループを崩さない）。1位が起点のすぐ右に来る
- 本棚（SQLite の shelflayout）の `provisional = 1`・`recommendation_id` の行。画面では半透明・点線の枠・「仮置き」の札で描く
- 仮置きの本は持ち主の本ではないので、知識グラフ（今のグラフ・確定スキーマ）・対話の材料・評価の並び・本棚の冊数には含めない
- 仮置きの本を選ぶと、理由のカードが出る（理由・起点の本・3つの操作）

## 4.6 段階E 反応（評価は質問紙で別にとるので、画面では聞かない）

| 操作 | すること | Recommendation.response | 次の問いの候補 |
|---|---|---|---|
| 棚に加える | 仮置きの印を外し、持ち主の本にする（今のグラフ・確定スキーマにも写す） | accepted | 起点の本と、この本の組 |
| いらない | 本棚から外す。次からの推薦に出さない | rejected | なし |
| 別の場所に置く | カードを閉じ、置きたい場所へドラッグしてもらう。並べ替えの保存のときに、持ち主がドラッグして位置が変わった仮置きの本を持ち主の本にする | moved | 新しい場所の左隣・この本・右隣 |

本棚の「外す」で仮置きの本を外したときも「いらない」と同じに扱う。
次の対話を始めるとき（持ち主が本や問いを選んで始めたときを除く）、まだ使っていない次の問いの候補をいちばん古いものから1つ取り出し、最初のひと言でその並びについてたずねるよう LLM に伝える（`take_question_cue`。対象の本をもう持っていなければ飛ばす）。

## 4.7 いつ推薦するか

- 対話の締めくくりで取り出した意味づけをすべて確かめ終え、1件でも確かめたものがあれば、自動で推薦を作る（対話パネル）
- 作る前に確定スキーマの知識グラフを今の本棚に合わせる

## 4.8 API（`routers/recommendations.py`）

| メソッド | パス | すること |
|---|---|---|
| POST | `/recommendations/generate` | 段階A〜C で推薦を作り、仮置きする。起点がなければ 404（「推薦の起点になる、確かめた意味づけがまだありません」） |
| GET | `/recommendations/pending` | 仮置き中の推薦（理由・起点の本・本棚の行 id） |
| POST | `/recommendations/{id}/accept` | 棚に加える |
| POST | `/recommendations/{id}/reject` | いらない |
| （`/bookshelf/sync-layout`） | | 仮置きの本をドラッグして保存すると moved として棚に加える。応答の `moved_recommendations` |

| GET | `/recommendations/runs?user_id=` ・ `/runs/users` ・ `/runs/{run_id}` ・ `/{id}/run` | 研究者用: 推薦の記録（4.9） |

## 4.9 推薦の記録と、研究者用の画面

1回の推薦ごとに `RecommendationRun` を残す（うまくいかなかった回も、status と error つきで残す）。trace の中身:

| キー | 中身 |
|---|---|
| settings | その回の設定（config/recommend.json） |
| exclusions | 除外に使った本の数（所持・いらない・仮置き中） |
| seed_path_count・seed_nodes | 起点の経路の数と、書誌ノードごとの強さ・経路の数・起点の本・意味づけ・探したか・NDL の件数・残した数・失敗 |
| dropped・found・merged_same_title | 除いた本の数（理由ごと）・見つかった候補の数・同じ書名でまとめた数 |
| ranked | 上位の候補: 順位・強さ・近さ・重複・score と、その内訳（w1×強さ・w2×近さ・w3×重複）・すべての経路 |
| meanings | 経路に出てくる意味づけ（種類・理由・確信度・確認済みか・根拠の発話） |
| rounds | LLM にたずねた回ごとの、渡した候補・提案・検証の結果（採用 / 捨てた（理由つき）/ 重複 / 見ていない） |
| labels | 経路のノードの表示名（テーマ・本・著者など） |
| chosen | 記録した推薦 |

画面: `/research/recommendations`（`frontend/src/pages/RecommendationTrace.js`）。本棚の上の「推薦のロジック ↗」と、仮置きの本のカードの
「この推薦のロジックを見る（研究者用）↗」から新しいタブで開く（`?rec=推薦の id` でその回を開き、その推薦を強調する）。
利用者を切り替えて、ほかの本棚の記録も見られる。参加者に見せないときは `frontend/src/config/features.js` の `researchLinks` を false にする。

テスト: `tests/kg/test_recommender.py`（段階A〜C。わざと壊した LLM の出力を含む）、`tests/kg/test_recommendations_api.py`（段階D・E と推薦の記録）。

## 4.10 実験の開始（研究者用。`routers/research.py`）

練習で付いた履歴に影響されずに、実験の状況を何度でも再現するための区切り。**何も削除しない。**
研究者用ページ（`/research/recommendations`）の「この本棚で実験を始める」から行う（もう一度押すと、その時刻から始め直す）。

| どこ | 開始のときにすること | 開始より後に見ないもの |
|---|---|---|
| 確定スキーマ（`start_experiment`） | `User.experiment_started_at` を記録。今の並び（PLACED_IN・ADJACENT_TO・IN_GROUP）を開始時刻で終え、同じ並びを開始時刻からの最初の配置として作り直す。有効な意味づけを開始時刻で終える（`invalid_at`・`ended_by = "experiment_start"`）。答えていない推薦を取り下げる（`withdrawn_at`）。使っていない次の問いの候補を使ったことにする | 推薦の起点（練習の意味づけ）、テーマの統合（練習のテーマ）、推薦の除外（練習の「いらない」・練習中に手放した本）、研究者用ページの記録（「練習の記録も表示」で全部） |
| 本棚（SQLite） | 仮置きの本を外す | — |
| 今のアプリのグラフ（`graph/dialogue/store.py`） | `Participant.experimentStartedAt` を記録し、前回の対話からの移動（pendingMoves）を空にする | 対話の材料: これまでの意味づけ（Concept）、これまでの対話、前回の対話からの変化（開始後の最初の対話は「はじめての対話」） |

開始の操作は MeaningEvent（`action = "experiment_start"`）にも残す。`get_graph_as_of(利用者, 開始の直後)` で、開始した時点の状態（今の並びだけ・有効な意味づけなし）を取り出せる。
テスト: `tests/kg/test_experiment_start.py`。


# 第4部 推薦定義（改訂版）

`graph/kg/recommender.py`（段階A〜C）と `routers/recommendations.py`（段階D・E）。設定は `backend/config/recommend.json`。
読了状態は `routers/shelf.py` と `graph/kg/schema.py`。

> 改訂の要点
> - **読了状態**（読んだ／読んでない）を本棚の本ごとに持つ。推薦を受け入れた本は「読んでない」で棚に入る（4.0）
> - 意味づけの**中身**から候補を探す経路を足す。意味づけを、起点の本を選ぶためだけに使わない（4.1・4.2）
> - つながりの経路は、2冊に**共通する**書誌ノードを条件にしない（4.1）
> - 候補の**内容紹介**を取り、意味づけと内容が合うかを点数と検証に入れる。内容に触れる理由は、内容紹介の文で裏づける（4.3・4.4）

## 4.0 読了状態

### 持ち方

| 場所 | 項目 | 値 |
|---|---|---|
| 本棚（SQLite の shelflayout） | `read_status` | `read`（読んだ）・`unread`（読んでない） |
| | `read_status_at` | 最後に変えた日時 |
| | `acquired_via` | `manual`（自分で置いた）・`recommendation`（推薦から入れた） |
| 知識グラフ | `(:User)-[:OWNS {read_status, read_status_at, acquired_via}]->(:Book)` | 本棚と同じ値を写す |
| 知識グラフ | `Meaning.basis` | `experience`（読んだ本についての意味づけ）・`expectation`（読んでない本についての意味づけ） |

- OWNS は「この人の本棚にある」という意味で使う。実際に持っているかどうかは扱わない
- 自分で置いた本の初期値は `read`。置くときのダイアログに「まだ読んでない」の切り替えを出す
- 推薦から入れた本（4.6 の「棚に加える」）は、必ず `unread` で入る
- 画面では、読んでない本に「未読」の小さな札を付ける。仮置き（点線・半透明）とは見た目を分ける。本を選んだときのメニューで「読んだ／まだ読んでない」を切り替えられる

### 意味づけの basis

- 意味づけを取り出すとき、その意味づけの**対象の本のどれかが `unread`** なら `basis = expectation`、すべて `read` なら `experience` にする
- 読んでない本についての問いかけは、期待をたずねる形にする（設計書 5.1 に追記）。
  例：「まだ読んでいない『○○』を、『△△』の隣に置いたのはどんな期待からですか？」
- 推薦の起点・根拠には **`experience` の意味づけだけ**を使う（4.1）。`expectation` の意味づけは、推薦に使わず保存だけしておく

### 読んだに変わったとき

- `unread` → `read` に変わったら、次の問いの候補に `read_completed`（その本）を入れる（4.6 の `take_question_cue` で使う）。
  問いかけ：「『○○』を読み終えたんですね。読む前は『（期待の意味づけの要約）』とのことでしたが、読んでみてどうでしたか？」
- 答えから取り出した意味づけは `experience` として確かめる。期待の意味づけは、既存の「改める（revise）」の流れで、残すか、書き換えるか、取り下げるかを本人に選んでもらう
- `read` → `unread` に戻したとき（誤操作など）は、その本を起点にしないだけにする。すでにある `experience` の意味づけは消さない
- 状態を変えるたびにログ（`read_status_log`：利用者・本・変更前・変更後・日時）を残す。評価で、推薦した本が読まれたかどうかを見るのにも使う

## 4.1 経路と関係 ID

推薦の候補は、必ず**意味づけ層から始まる経路**を持つ（proposed の利用者）。

| 起点 | 経路 | 種類 |
|---|---|---|
| テーマ（書誌） | `[User -value->]Theme <-evocation/group- 起点のBook -(WRITTEN_BY｜HAS_SUBJECT｜CLASSIFIED_AS)-> 書誌ノード <- 候補` | 書誌 |
| テーマ（件名） | `Theme <-EXPRESSES- Meaning -ALIGNED_WITH-> Subject（NDLSH）<-HAS_SUBJECT- 候補` | 意味 |
| テーマ（検索語） | `Theme <-EXPRESSES- Meaning -HAS_TERM-> 検索語 ～ 候補`（候補の書名・件名・内容紹介に検索語が含まれる） | 意味 |
| つながり（書誌） | `Book1 -connection- Book2`、**どちらか一方**の書誌ノード `<- 候補` | 書誌 |
| つながり（件名・検索語） | connection の Meaning `-ALIGNED_WITH->` Subject、または `-HAS_TERM->` 検索語 `～ 候補` | 意味 |

### 起点にできる意味づけ

status = confirmed・invalid_at が空・polarity = 1・ABOUT_BOOK.status = confirmed・**basis = experience**、かつ本棚にあって `read_status = read` の本についての意味づけ。
つながりの場合は、2冊とも `read` であること。

### 件名と検索語（意味づけの中身から作る）

意味づけが確かめられたときに、裏で一度だけ作って保存する。推薦のときには作らない。

1. LLM に、意味づけの理由の文・テーマのラベル・根拠の発話を渡す。そこから NDLSH の件名の候補を最大3つ、検索語を最大5つ作らせる（プロンプトは設計書 5.6 として追加）
2. 件名は、Web NDL Authorities で**見出し語が完全に一致したものだけ**残す。残ったものを `(:Meaning)-[:ALIGNED_WITH {source:'llm', confirmed:false}]->(:Subject)` とする
3. 検索語は、2文字以上の語だけを残す。1文字の漢字や「本」「話」のような語は捨てる。残ったものを `(:Meaning)-[:HAS_TERM {source:'llm', confirmed:false}]->(:Term {text})` とする
4. 件名と検索語は、システムが推し量った関係なので **confirmed = false**。経路には使うが、推薦理由の「」の根拠にはしない（4.4）
5. 意味づけが改められたり取り下げられたりしたら、件名と検索語も作り直すか、無効にする（invalid_at）

旧版の「テーマの言葉（ラベルの漢字・カタカナの語を書名と照合）」は、この検索語に置き換える。

### 関係 ID

| 関係 | ID |
|---|---|
| 意味づけ | Meaning の id |
| 書誌 | `種類:ISBN:キー`（例 `WRITTEN_BY:9784…:00104237`） |
| 件名（意味づけから） | `ALIGNED_WITH:MeaningのID:件名のID` |
| 検索語 | `HAS_TERM:MeaningのID:語` と、候補側の `MATCHES:ISBN:語:場所`（場所は title・subject・description のどれか） |
| 内容紹介 | `DESCRIPTION:ISBN`（4.3 で取得したもの） |

- 経路は候補ごとにすべて残し、推薦を記録するときに `Recommendation.paths` に JSON で保存する。経路の種類（書誌・意味）も保存する
- baseline の利用者（実験条件）は従来どおり、意味づけを使わず、手持ちの本の書誌ノードだけを起点にする（`Book -> 書誌ノード <- 候補`）。読了状態は baseline でも同じように持つ。起点は `read` の本だけにして、条件をそろえる

## 4.2 段階A 候補生成

1. 起点を集める。書誌ノード・件名・検索語ごとにまとめ、意味づけの強さの順に並べる。
   書誌の経路（著者・件名）と意味の経路（件名・検索語）を**交互に**取る。分類（NDC）は、それまでの候補が `ndc_only_when_fewer_than`（20）冊に満たないときだけ探す。全部で `max_seed_nodes`（10）個まで
2. NDL を探す（`ndl.search_books`）。書誌ノードは従来どおり。意味の件名は `subject=`、検索語は `title=` と `subject=` で探す。1つにつき `search_per_node`（30）件まで取り、**出版年の新しい順に並べ替えてから** 10冊に絞る（NDL が五十音順で返す偏りを減らすため）
3. 見つかった本が、本当にその書誌ノードを持つかを確かめる（訳者として当たった本などは除く）。検索語の経路は、書名か件名にその語がそのまま含まれる本だけ残す（内容紹介との照合は 4.3 で行う）
   - 1人の著者から残す候補は `max_per_author`（3）冊まで
4. 除く本: 本棚にある本（読んだ・読んでないとも）・本棚にあったことのある本・「いらない」と答えた本・仮置き中の本・手持ちと同じ書名の本。同じ書名の別の版は1冊にまとめる

NDL は問い合わせの間隔を3秒以上空ける。待ち時間を減らすため、意味づけが確かめられた時点で、裏で段階A を先に走らせて候補を貯めておく（`candidate_cache`、1日有効）。推薦のときは、貯めた候補に、そのあと変わった分だけを足す。

## 4.3 段階B 内容紹介と得点づけ

### 内容紹介の取得

得点づけの前に、候補ごとに内容紹介を取る。

1. openBD（ISBN で引く。版元が登録した内容紹介）
2. なければ Google Books API の description
3. どちらにもなければ `description = null`

取った内容紹介は `Book.description` と `Book.description_source` に保存する（取れなかったことも記録し、7日間は取りに行かない）。

### 得点

```
score = w1 × 意味づけの強さ + w2 × 書誌的な近さ + w4 × 内容の合い方 − w3 × 重複ペナルティ
```

| 項 | 決め方 |
|---|---|
| 意味づけの強さ | 従来どおり（同じテーマの確認済みの意味づけの確信度を合わせ、value があれば `value_bonus` を足し、減衰を掛ける）。つながりは connection の確信度 × 減衰。baseline はその書誌ノードを持つ手持ちの本の数 ÷ 3（最大1） |
| 書誌的な近さ | 0.5 × min(1, 2 / 書誌部分の長さ) ＋ 0.5 × min(1, 起点の本と重なる書誌ノードの数 / 3)。書誌部分の長さは「起点の本 → 書誌ノード → 候補」の部分だけで数える（value や Theme の段は数えない）。意味の経路は 0 |
| 内容の合い方 | 意味づけの文（理由・テーマのラベル・根拠の発話）と内容紹介の埋め込みのコサイン類似度を 0〜1 にならしたもの。テーマ統合と同じ埋め込みを使う。内容紹介がなければ 0。baseline では、起点の本の内容紹介と候補の内容紹介の類似度を使う（条件をそろえるため） |
| 重複ペナルティ | 従来どおり（MMR のように1冊ずつ選ぶ） |

### 落とす候補

- **意味の経路（件名・検索語）だけで来た候補**は、内容紹介があり、内容の合い方が `min_fit`（0.30、予備実験で調整）以上のときだけ残す。書名の一語が当たっただけの本はここで落ちる
- 書誌の経路を持つ候補は、内容紹介がなくても残す。ただし理由は書誌のつながりだけで書く（4.4）

上位10件には同じ著者を `max_same_author_top10`（2）冊までしか並べない。上位 `top_n`（20）件を段階C に渡す。

| 設定（`config/recommend.json`） | 値 |
|---|---|
| w1・w2・w3・w4 | 1.0・0.6・0.3・0.8 |
| half_life_days | 30 |
| value_bonus | 0.2 |
| max_seed_nodes・search_per_node・ndc_only_when_fewer_than | 10・30・20 |
| max_per_author・subjects_per_meaning・terms_per_meaning | 3・3・5 |
| min_fit | 0.30 |
| top_n・max_same_author_top10・pick | 20・2・3 |
| llm_retries・reason_max_chars・min_quote_chars | 2・80・6 |
| description_retry_days・candidate_cache_hours | 7・24 |

## 4.4 段階C 再ランキングと理由（LLM、設計書 5.4）

候補ごとに、次を JSON にして渡す。

- book_id（ISBN）・書名・著者・件名・分類・得点
- **内容紹介**（ないときは null）
- 部分グラフ：経路と、経路上の関係（relation_id・種類・from・to・reason・confirmed・根拠の発話）

LLM には3冊を選ばせ、1冊ごとに次を出させる。

| 出力 | 中身 |
|---|---|
| `book_id`・`anchor_book_id` | 推薦する本と起点の本 |
| `link_type` | `bibliographic`（書誌のつながりで説明する）か `content`（内容で説明する） |
| `grounding_relation_ids` | 根拠にした関係 |
| `quoted_text` | 理由に引く、本人の発話（proposed） |
| `evidence_text` | `link_type = content` のとき、内容紹介から抜き出した、意味づけに合う部分（20〜60字） |
| `reason` | 80字以内の理由 |

プロンプトに加える指示：

- 内容紹介に書かれていないことを、本の内容として書かない。内容紹介が null の本は `link_type = bibliographic` にし、内容には触れない
- 3冊は著者が異なり、起点の本は2冊まで同じでよい

### 検証（1つでも通らない推薦は捨てる）

| 検証 | proposed | baseline |
|---|---|---|
| book_id が候補にある | ○ | ○ |
| anchor_book_id がその候補の経路の起点で、`read` の本 | ○ | ○ |
| 根拠の関係 ID がその候補の部分グラフにある | ○ | ○ |
| 根拠の関係に、confirmed = true かつ basis = experience の意味づけが**1つ以上**ある（ALIGNED_WITH・HAS_TERM は confirmed = false なので、それだけでは通らない） | ○ | 書誌の関係だけ |
| 理由の「」の中が、confirmed の意味づけのもとの発話にそのまま含まれ、`min_quote_chars`（6）字以上。quoted_text も同じ | ○（「」は必須） | 「」を使わない |
| `link_type = content` なら、evidence_text が内容紹介にそのまま含まれる（空白・全角半角はそろえて比べる） | ○ | ○ |
| `link_type = content` なら、内容紹介があり、内容の合い方が `min_fit` 以上 | ○ | ○ |
| `link_type = bibliographic` なら、根拠の関係に書誌の関係（WRITTEN_BY など）がある | ○ | ○ |
| 3冊の中で著者が重ならない。同じ起点は2冊まで | ○ | ○ |
| 理由に起点の本の書名がある・80字以内・売り込みの言葉（きっと・気に入・必ず など）がない | ○ | ○ |

捨てた分は、選んだ本と捨てた本を除いた残りの候補で、LLM に選び直させて補う（最大 `llm_retries` 回）。足りなければ少ないまま返す（0件のこともある）。
LLM の出力が JSON として読めないときは1回出し直させ、それでもだめなら何も保存しない。**根拠のない理由は保存も表示もしない。**
捨てた推薦は、どの検証で落ちたかを `recommendation_rejections`（利用者・条件・book_id・落ちた検証・日時）に残す。

通った推薦は、候補の本を書誌層に取り込んでから `save_recommendation` で記録する（GROUNDED_IN は根拠にした Meaning、VIA は経路の書誌ノード・件名・検索語、ANCHORED_AT は起点の本）。
`link_type` と `evidence_text` も Recommendation に保存する。
`save_recommendation` は、根拠の Meaning がない推薦を baseline の利用者のときだけ受け付ける。

## 4.5 段階D 仮置き

- 推薦した本を、起点の本の**右隣**に置く（グリッドの本棚の挿入の決まり。行のグループを崩さない）。1位が起点のすぐ右に来る
- 本棚（SQLite の shelflayout）の `provisional = 1`・`recommendation_id` の行。画面では半透明・点線の枠・「仮置き」の札で描く
- 仮置きの本は本棚の本ではないので、知識グラフ（今のグラフ・確定スキーマ）・対話の材料・評価の並び・本棚の冊数には含めない
- 仮置きの本を選ぶと、理由のカードが出る（理由・起点の本・`link_type = content` のときは内容紹介の該当部分・3つの操作）

## 4.6 段階E 反応（評価は質問紙で別にとるので、画面では聞かない）

| 操作 | すること | Recommendation.response | 次の問いの候補 |
|---|---|---|---|
| 棚に加える | 仮置きの印を外し、本棚の本にする。**`read_status = unread`・`acquired_via = recommendation`**。今のグラフ・確定スキーマにも写す | accepted | 起点の本と、この本の組（読んでない本なので、期待をたずねる問いになる） |
| いらない | 本棚から外す。次からの推薦に出さない。その推薦の経路を `rejected_paths` に記録し、同じ経路（同じ起点と同じ書誌ノード・件名・検索語）の得点を次から `rejected_path_penalty`（0.5）倍にする | rejected | なし |
| 別の場所に置く | カードを閉じ、置きたい場所へドラッグしてもらう。**ドラッグしただけでは本棚の本にしない**。置いたあと、もう一度カードを出して「棚に加える／いらない」を選んでもらう | moved（場所を記録）→ そのあと accepted か rejected | 棚に加えたら、新しい場所の左隣・この本・右隣 |

- 本棚の「外す」で仮置きの本を外したときも「いらない」と同じに扱う
- 次の対話を始めるとき（持ち主が本や問いを選んで始めたときを除く）、まだ使っていない次の問いの候補をいちばん古いものから1つ取り出し、最初のひと言でその並びについてたずねるよう LLM に伝える（`take_question_cue`）。
  候補の種類は `placement`（並びについて）と `read_completed`（読み終えた本について、4.0）。`read_completed` を先に取る。対象の本がもう本棚になければ飛ばす

## 4.7 いつ推薦するか

- 対話の締めくくりで、取り出した意味づけをすべて確かめ終え、`experience` の意味づけを1件でも確かめていれば、自動で推薦を作る（対話パネル）。baseline の利用者も同じタイミングで作る
- 作る前に、確定スキーマの知識グラフを今の本棚（読了状態を含む）に合わせる
- `expectation` の意味づけしか確かめなかった対話では、推薦を作らない

## 4.8 評価で追加して見るもの

| 指標 | 取り方 |
|---|---|
| 推薦の件数 | 条件ごとの、1回あたりの推薦数（0件の回も数える） |
| 落ちた理由の内訳 | `recommendation_rejections` |
| 経路の種類 | 通った推薦のうち、意味の経路（件名・検索語）を含むものの割合 |
| link_type の内訳 | content と bibliographic の割合 |
| 読了 | 推薦から入れた本のうち、実験期間中に `read` になったもの（`read_status_log`） |

アブレーション（できれば）：proposed から意味の経路（件名・検索語）を外した条件を加え、意味づけの中身が候補に効いているかを確かめる。

## 4.9 実装メモ（改訂版で決めたこと）

仕様に書かれていない細部は、次のように実装した。

| 項目 | 実装 |
|---|---|
| 内容の合い方のならし方 | コサイン類似度の 0 未満を 0 にする（`max(0, cos)`）。(cos+1)/2 だと合わない本も 0.5 前後になり、`min_fit` が効かないため |
| 意味づけの文 | 理由の文・テーマのラベル・根拠の発話をつないだもの。候補の経路ごとに測り、いちばん高い値を候補の内容の合い方にする |
| 出版年の順と10冊 | 30件を出版年の新しい順に並べ、そのノードを本当に持つ本（訳者などを除いたもの）を `keep_per_node`（10）冊まで残す |
| 著者の上限 | `max_per_author` は全ノードを通した、1人の著者の候補の数 |
| つながりの起点 | 書誌ノード・件名・検索語を持つ方の本を起点（anchor）にし、経路はもう1冊から connection を通って始まる。件名・検索語は2冊それぞれを起点にした経路を作る |
| 内容紹介の保存 | まだ知識グラフにない候補の分は `(:BookDescription {isbn, text, source, checked_at})` に持ち、推薦した本を取り込んだときに `Book.description`・`description_source` に写す。取れなかったことも `checked_at` で残す |
| 外部 API | openBD はまとめて1回、Google Books は1冊ずつ（環境変数 `GOOGLE_BOOKS_API_KEY` があれば使う）。どちらも1秒以上あける。落ちていても推薦は書誌の経路で続ける |
| 関係 ID | 内容紹介は `DESCRIPTION:ISBN`。部分グラフでは ALIGNED_WITH・HAS_TERM・MATCHES を `confirmed: false`、書誌と内容紹介を `confirmed: null` で渡す |
| 検証で落ちた記録 | `(:RecommendationRejection {condition, book_id, check, problem, run_id, created_at})-[:FOR_USER]->(:User)`。check は `not_candidate`・`anchor_not_origin`・`anchor_unread`・`no_grounding`・`relation_not_in_subgraph`・`no_confirmed_meaning`・`baseline_non_bib_relation`・`reason_too_long`・`pushy`・`reason_no_title`・`quote_missing`・`quote_too_short`・`quote_not_in_utterance`・`baseline_quote`・`bad_link_type`・`content_without_description`・`content_low_fit`・`evidence_not_in_description`・`bibliographic_without_bib_relation`・`author_overlap`・`anchor_over_limit` |
| 「いらない」の経路 | `Recommendation.rejected_paths` に「起点のISBN\|候補の1つ手前のノード」を残し、`recommend_exclusions` が集める（実験開始より前の分は数えない） |
| 別の場所に置く | ドラッグを保存すると `Recommendation.moved_at`・`moved_neighbors`（左隣・右隣）・`move_count` を記録し、response は空のまま。画面がカードを出し直し、「棚に加える」で accepted（問いの候補は今の場所の左隣・この本・右隣）、「いらない」で rejected |
| 問いの候補 | `QuestionCue.kind` は `placement`（`source` が accepted か moved）と `read_completed`。前の版の kind accepted・moved は placement として読む |
| 自動の推薦（4.7） | 確認の結果に `basis` を載せ、対話パネルは experience の確認だけを数える |
| 先回りの検索 | 意味づけの件名・検索語を作り終えたあと、同じ裏の処理で `Recommender.prefetch` を呼ぶ（分類を除くノードを、推薦と同じ順に探して使い回しの結果に入れる） |
| 評価の集計（4.8） | `python scripts/recommendation_metrics.py [--practice] [--json 出力]` |

テスト: `tests/kg/test_recommender.py`（段階A〜C）、`tests/kg/test_recommendations_api.py`（段階D・E）、
`tests/kg/test_description.py`（内容紹介）、`tests/test_recommendation_metrics.py`（4.8 の集計）。

---

# 付録 実装用プロンプト（Claude Code に渡す）

```
あなたは「育つ本棚」のバックエンド（Python・FastAPI・Neo4j 5・SQLite）を改修します。
添付の「第4部 推薦定義（改訂版）」が仕様です。仕様と既存コードが食い違うときは仕様に従い、迷ったところは実装前に質問してください。

## やること（この順で）
1. 読了状態（4.0）
   - shelflayout に read_status（'read'|'unread'、既定 'read'）・read_status_at・acquired_via（'manual'|'recommendation'、既定 'manual'）を追加するマイグレーション。既存の行は read・manual にする
   - read_status_log テーブル
   - OWNS 関係に同じ3つの属性を写す（graph/kg/schema.py の同期処理）
   - API: PATCH /shelf/books/{isbn}/read_status {read_status}。変更時にログを書き、unread→read なら question_cues に read_completed を追加
   - Meaning に basis（'experience'|'expectation'）を追加。意味づけ抽出時に対象の本の読了状態から決める。既存の Meaning は experience にする
   - 問いかけのプロンプト（設計書 5.1）に、読んでない本は期待をたずねる指示を追加。read_completed 用の問いかけを追加
   - フロント: 未読の札、本のメニューの切り替え、本を置くダイアログの「まだ読んでない」
2. 意味づけの中身からの件名・検索語（4.1）
   - 意味づけが confirmed になったときに非同期で実行するジョブ。LLM で件名候補（最大3）と検索語（最大5）を作り、件名は Web NDL Authorities で見出し語の完全一致だけ残す
   - ALIGNED_WITH {source:'llm', confirmed:false}・HAS_TERM {source:'llm', confirmed:false}・Term ノード。意味づけの revise / reject で作り直しか invalid_at
3. 候補生成（4.2）: 経路の追加、つながりは片方の書誌ノード、search_per_node 30 件を出版年順に並べて 10 冊、candidate_cache
4. 内容紹介と得点（4.3）: openBD → Google Books の順に取得して Book に保存、内容の合い方、書誌部分の長さ、min_fit で落とす、baseline の強さを ÷3 に
5. 段階C（4.4）: 入力に内容紹介、出力に link_type・evidence_text、検証表のとおりに検証、recommendation_rejections
6. 段階E（4.6）: 棚に加える＝unread で入れる、moved はドラッグ後に再度カード、rejected_paths と得点の減衰、take_question_cue の種類
7. 評価用の集計（4.8）を scripts/ に

## 守ること
- confirmed=false の関係（ALIGNED_WITH・HAS_TERM）を、推薦理由の「」の根拠にしない
- 内容紹介にない内容を理由に書かせない。evidence_text は内容紹介の部分文字列であることを検証する
- 推薦の起点・根拠は basis=experience かつ read の本だけ
- baseline の利用者では、意味づけ由来の経路（件名・検索語・テーマ）を一切使わない
- 外部 API（NDL・Web NDL Authorities・openBD・Google Books）の呼び出しは間隔を守り、結果をキャッシュする
- 設定値はすべて config/recommend.json に置く

## テスト
- 読了状態: 推薦から入れた本が unread になる／unread の本についての意味づけが expectation になり、推薦の起点にならない／unread→read で read_completed の問いが出る
- 書誌で説明できないつながり（共通の書誌ノードなし）の2冊から、つながりの検索語経路で候補が出る
- 書名に検索語が含まれるが内容紹介が合わない本が、min_fit で落ちる
- 内容紹介にない文を evidence_text にした出力が検証で落ちる
- 内容紹介が null の本で link_type=content を出した出力が落ちる
- 「」の中が6字未満の出力が落ちる
- 3冊の著者が重なる出力が落ちる
- ドラッグしただけの仮置きの本が本棚の本にならない
- baseline の利用者で意味の経路が使われない
外部 API はテストではモックにしてください。
```
---

# まだないもの

| 項目 | 状況 |
|---|---|
| 推薦の確認 | 実際の LLM（Claude）・実際の NDL・openBD・Google Books での推薦と、画面（仮置き・理由のカードの内容紹介・別の場所に置いたあとのカード）のブラウザでの確認 |
| min_fit・w4 | 予備実験で調整する（今は 0.30・0.8）。実際の埋め込みでの内容の合い方の分布はまだ見ていない |
| 問いの対象 | `find_question_targets` はあるが、アプリの対話のきっかけ選びには使っていない（今のグラフの「並びのずれ」と、推薦から作った次の問いの候補を使う） |
| 「グループに寄せる」 | 拡張の提案で選んだ本を本棚で寄せる任意の機能は入れていない |
| Work・Genre | 作っていない |
| 埋め込みの閾値 | 少ない例で決めた値。実験のデータで見直す |
| 確認していないこと | 意味づけの画面のブラウザでの見た目、実際の LLM（Claude）での抽出・言い直し |
