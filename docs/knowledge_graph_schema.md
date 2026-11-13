# 育つ本棚 知識グラフのスキーマとデータ元

1〜5章は、今のアプリが使っているスキーマ（2026-11-12 時点。コードから読み取った内容）。
6章は、これから移る「確定スキーマ」（2026-11-13 に決定。`backend/graph/kg/`）。
確定スキーマはまだテスト用のデータベースにしか入っておらず、今のアプリは1〜5章のまま動いている。

---

## データ元の一覧

| 記号 | データ元 | 何を取るか |
|---|---|---|
| **NDL** | 国立国会図書館サーチ SRU（`ndlsearch.ndl.go.jp/api/sru`、dcndl 形式） | 書名・著者・出版社・発行年・NDC・ページ数・高さ |
| **NDL書影** | 国立国会図書館サーチの書影（`/thumbnail/{isbn}.jpg`） | 表紙画像（最初に試す） |
| **GB** | Google Books API | 検索結果の書誌、表紙（NDL書影がないとき）、内容紹介（OpenBD にないとき） |
| **OpenBD** | OpenBD | 内容紹介（最初に試す） |
| **Web** | Claude のウェブ検索 | 内容紹介がないときに紹介ページを探す（概要づくり用） |
| **LLM** | Claude（`claude-opus-5-5`、`LLM_CLAUDE_MODEL` で変更可） | 概要・意味づけの候補・おすすめの理由と置き場所 |
| **計算** | コードの決まり（LLM は使わない） | 判型・厚さ・著者の役割・シリーズ名・隣どうし など |
| **画面** | 持ち主の操作 | 並べ替え・対話の発言・採用・感想・既読 など |
| **画像** | 背表紙の写真（旧登録画面）＋ colorthief | 背の色（今のグリッドの本棚では使っていない） |

---

## 1. 書誌層（全参加者で共有）

### Neo4j のノード

| ノード | プロパティ | データ元 |
|---|---|---|
| `Book {isbn}` | `title` | NDL `dcterms:title`（なければ GB） |
| | `publisher` | NDL `dcterms:publisher/foaf:name` |
| | `published_year` | NDL `dcterms:issued` |
| | `pages`・`height_mm` | NDL `dcterms:extent` から計算（cm×10）。なければ既定値 200・180 |
| | `cover` | NDL書影 → GB（ISBN が一致するものだけ） |
| | `description` | OpenBD → GB → 概要づくりのときの Web |
| | `size_label`・`spine_image`・`spine_color` | 旧登録画面（画像）。今はほぼ空 |
| | `format`（文庫・新書・単行本・大型本） | 計算（高さから） |
| | `thickness`（薄い・ふつう・厚い） | 計算（ページ数から） |
| | `isTranslation` | 計算（訳者がいるか） |
| | `ndcLabel` | 計算（NDC の1桁目から） |
| | `seriesName`・`volume` | 計算（書名から） |
| | `updatedAt` | 登録した時刻 |
| | `firstPublishedYear` | 項目はあるが、まだどの本にも入っていない |
| `Author {name}` | `name`（役割の語を外した名前）、`canonicalName` | NDL `dc:creator` から計算（「村上春樹 [著]」→「村上春樹」）。`canonicalName` は配置分析で付けたもの |
| `Publisher {name}` | `name` | NDL |
| `NDC {code}` | `code`、`level`（1〜4） | NDL の NDC（ndc9）を1桁・2桁・3桁・全体に分けたもの |
| `BookSummary` | `isbn`・`summary`（約80字）・`keywords`（最大5つ）・`insufficient`・`model`・`source`（`openbd`／`google_books`／`web_search`／`none`）・`sourceUrls`・`createdAt` | LLM。材料は内容紹介（OpenBD → GB → Web） |

### Neo4j の関係

| 関係 | プロパティ | データ元 |
|---|---|---|
| `(Book)-[:WRITTEN_BY]->(Author)` | `role`（`author`・`translator`・`editor`・`illustrator`）、`order`（書誌に載っている順、0から） | NDL `dc:creator` から計算（著者名に付いた「著・訳・編・絵」と並び順） |
| `(Book)-[:PUBLISHED_BY]->(Publisher)` | なし | NDL |
| `(Book)-[:CLASSIFIED_AS]->(NDC)` | なし | NDL |
| `(NDC)-[:BROADER]->(NDC)` | なし | 計算（下の桁から上の桁へ） |
| `(BookSummary)-[:SUMMARIZES]->(Book)` | なし | LLM |
| `(Author)-[:ALIAS_OF]->(Author)` | なし | 配置分析（今は止めている） |

### 著者の持ち方

Neo4j では著者を `(Book)-[:WRITTEN_BY {role, order}]->(Author {name})` だけで持つ。
`Book.authors`（文字列）は持たない（2026-11-13 にそろえた）。

- 書くのは `neo4j_crud.link_book_creators` だけ
- 書誌の文字列は `book_features.split_creators` で前処理してから入れる
  - 名前の後ろの役割の語（著・訳・編・絵・監修・原作 など。`[著]`・`（訳）` のかっこつきも）を外して `role` にする
  - 役割の付いていない名前は、すぐ後ろの名前の役割にそろえる（「岡本明, 野島久雄 訳」→ 2人とも訳）。最後まで無ければ著
  - 1文字の 作・文・画・絵・述・談 は、空白かかっこで区切られているときだけ役割とみなす（「山田理絵」は名前のまま）
  - 文字幅をそろえ（NFKC）、日本語の字どうしの間の空白を消す（「大石　哲之」→「大石哲之」。英字の名前の空白は残す）
  - テスト: `backend/tests/main_kg/test_book_features.py`
- 読むときは `graph/main_kg/authors.py` の `AUTHOR_NAMES`／`AUTHOR_LIST` で `order` の順に集める
- 書誌の生の著者文字列（「村上春樹 [著]」のまま）は SQLite の `registered_books.authors` にある
- 既存のデータは `scripts/migrate_authors_to_written_by.py` でそろえる（`--apply` で書き換える。既定は見るだけ）

### SQLite

| テーブル | 列 | データ元 |
|---|---|---|
| `registered_books` | `isbn`・`title`・`publisher`・`published_year`・`ndc`・`pages`・`height_mm`・`cover`・`description` | Neo4j の Book と同じ（Neo4j の Book はここから作る） |
| | `authors`（「, 」区切り、役割の語つきの生の文字列） | NDL `dc:creator`。Neo4j では Author と WRITTEN_BY に分けて持つ |
| | `height_source`（`ndl_extent`／`manual`）・`spine_color_source` | NDL か、手で直したか |
| | `registered_at` | 登録した時刻 |
| `genre_tags` | `participant_id`・`isbn`・`tag`・`origin`（`ndc_auto`／`manual`） | NDC から自動、または手で付けたもの |

### 書き込むコード

- 書誌の取得: `routers/search.py`（NDL・GB・OpenBD・書影）、`routers/register.py`（ISBN で NDL から取得・保存）、`routers/recommend.py` の `_search_ndl`／`_search_google`／`_ensure_registered`
- Neo4j への登録: `graph/main_kg/neo4j_crud.py` の `add_book_with_meaning`、`link_book_creators`
- 計算で決まる特徴: `graph/main_kg/book_features.py`（`scripts/backfill_book_features.py` で付け直し）
- 概要: `graph/main_kg/summarize.py`（`scripts/summarize_books.py`）

---

## 2. 所有（参加者ごと）

| 関係・テーブル | プロパティ | データ元 |
|---|---|---|
| `(Participant)-[:OWNS]->(Book)` | `addedAt`・`possessedSince` | 本棚に加えた時刻 |
| | `addedBy`（`recommendation`）・`recommendedFor`（根拠の名前） | おすすめで加わったとき |
| | `readStatus`・`readStatusAt` | 画面（読んだ／まだ読んでいない）。おすすめで加わった本は最初「まだ」 |
| `Participant {participantId}` | `createdAt`・`pendingMoves`・`recommendCheckpoint` | 画面の操作と、おすすめを出すきまり |
| SQLite `my_hand` | `participant_id`・`registered_book_id` | 画面（「手元に置く」） |

参加者 ID は本棚の ID と同じ（P00、P00-S2、P00-S3 …）。

本を外すと `OWNS` を消す（`neo4j_crud.remove_book_ownership`）。

---

## 3. 配置層（参加者ごと）

### SQLite（画面の本棚。並びはこちらが正）

| テーブル | 列 | データ元 |
|---|---|---|
| `shelf_layouts` | `participant_id`・`period`（今は `present` だけ）・`isbn`・`shelf_index`（行）・`order_index`（列）・`x_pos`、表示用に `height_mm`・`pages`・`cover`・`size_label` | 画面の並べ替え（10秒待ってまとめて保存） |
| `shelf_designs` | `grid_cols`（1行の冊数 4〜12）・`shelf_size`・`total_shelves`・`last_forced_concept_count` | 画面 |
| `bookshelves` | `participant_id`（持ち主）・`scope_id`（本棚 ID）・`name`・`sort_order`・`is_trial`・`created_at` | 画面（本棚の管理） |

### Neo4j（SQLite の並びを写したもの）

| ノード・関係 | プロパティ | データ元 |
|---|---|---|
| `ShelfPosition {posId}` | `participantId`・`shelfIndex`・`columnIndex`・`xPos`・`isEdge`・`isIsolated`・`memoryWeight`・`updatedAt`、配置分析で付けた `heightBucket` | 計算（保存した並びから） |
| `(ShelfPosition)-[:LOCATES]->(Book)` | なし（今の位置だけを持つ） | 同上 |
| `(Book)-[:SHELF_NEXT]->(Book)` | `participantId`・`shelf_index`・`isCurrent`・`coOccurrenceCount`・`firstSeenAt`・`formedAt`・`lastSeenAt`・`separatedAt`、配置分析で付けた `heightSimilar` | 計算（同じ行で隣のマス。間に空きがあれば隣ではない） |
| `PlacementEvent` | `eventId`・`participantId`・`direct`・`timestamp`・`createdAt` | 画面（対話の中で持ち主が直接動かした本だけ） |
| 　関係 | `PLACED_BY`→Participant、`PLACED_BOOK`→Book、`PLACED_AT`→今の位置、`PREVIOUS_POSITION`→前の位置、`DURING_DIALOGUE`→DialogueSession | 同上 |

- 対話の外で動かした本は記録を残さず、`Participant.pendingMoves` に「isbn|元の行|元の列」の形で1冊1件だけためる。
- `SHELF_NEXT` は1組の本につき1本。離れたら `isCurrent=false`・`separatedAt` を付け、また隣になったら
  同じ関係を開き直す（`coOccurrenceCount` +1、`formedAt` を新しくする）。最初の対話の開始時に、
  それまでの整理中に積み上がった履歴を消して数え直す（`graph/dialogue/store.py` の `reset_adjacency_history`）。

書き込むコード: `graph/main_kg/neo4j_crud.py` の `update_shelf_layout_chain`、`routers/bookshelf.py`

---

## 4. 意味づけ層（参加者ごと）

| ノード・関係 | プロパティ | データ元 |
|---|---|---|
| `Concept {conceptId}` | `participantId`・`text`・`createdAt` | LLM が対話から取り出した候補、または持ち主が採用・修正したもの。同じ参加者で同じ文言なら同じノードを使う |
| `(Book)-[:CONCEPT]->(Concept)` | `participantId`・`edgeId`・`createdAt` | 同上 |
| | `origin`（`dialogue`／`recommendation`／`user_initiated`／`legacy_meaning_migration`） | どこから来たか |
| | `confidence`（`confirmed`=持ち主が採用、`auto`=締めくくりで自動、`suggested`=おすすめで加わった本） | 同上 |
| | `strength`・`reinforceCount`・`lastReinforcedAt` | 計算（同じ意味づけを再び付けると +0.2、上限 1.0） |
| `DialogueSession {sessionId}` | `participantId`・`status`・`startedAt`・`endedAt`・`createdAt`・`changesText`・`historyText` | 画面（対話の開始・終了）と計算（前回からの変化） |
| | `startTrigger`・`startSelectedIsbn`・`startPrompt`・`llmMode`・`bookRequestCount`・`closedBy` | 評価用の記録 |
| 　関係 | `HELD_BY`→Participant、`DISCUSSED_BOOK`→Book、`OPENED_WITH`→Book | 同上 |
| `DialogueTurn {turnId}` | `participantId`・`role`（`user`／`assistant`）・`text`・`index`・`isWrapUp`・`createdAt` | 持ち主の発言（画面）と LLM の返事 |
| 　関係 | `(DialogueSession)-[:HAS_TURN]->(DialogueTurn)` | 同上 |
| `MeaningProposal {proposalId}` | `participantId`・`text`・`reason`・`quote`（根拠にした持ち主の発言の抜き出し）・`isbns`・`kind`（`new`／`extend`）・`targetConceptId`・`createdAt` | LLM（締めくくりで取り出した候補） |
| | `status`（`pending`／`accepted`／`rejected`／`ungrounded`／`superseded`）・`finalText`・`finalIsbns`・`resolvedAt` | 画面（持ち主の採用・却下）と計算（`quote` が発言に見つかるかの照合） |
| 　関係 | `PROPOSED_IN`→DialogueSession、`FROM_TURN`→DialogueTurn（締めくくりの発言）、`SUGGESTS`→Book、`BECAME`→Concept | 同上 |
| `Impression {impressionId}` | `participantId`・`text`・`createdAt`（追記型で履歴が残る） | 画面（本の詳細の感想） |
| 　関係 | `(Book)-[:HAS_IMPRESSION]->(Impression)`、`CommentEvent`（`ABOUT_BOOK`・`ABOUT_IMPRESSION`・`COMMENTED_BY`） | 同上 |
| `Theme {participantId, name}`・`(Book)-[:HAS_THEME]->(Theme)` | `name` | 以前 LLM があらすじから作った内容のテーマ。**今は書き込むコードがなく、読むだけ**（対話の材料・おすすめの根拠・本を外すときの片づけ） |

- 意味づけの出どころの発話は、関係には持っていない。`MeaningProposal` → `FROM_TURN` でたどれるが、
  その先は締めくくりの発話（LLM の発言）になる。持ち主の発言は `quote` に抜き出してある。
- 本を外すと、その本の `CONCEPT`・`HAS_THEME` を消す（`neo4j_crud.remove_book_ownership`）。

書き込むコード: `graph/main_kg/neo4j_crud.py` の `save_concept`・`save_book_impression`、
`graph/dialogue/store.py`、`routers/dialogue.py`

---

## 5. 周りの記録（おすすめ・評価）

| ノード | プロパティ | データ元 |
|---|---|---|
| `Recommendation {recommendationId}` | `participantId`・`trigger`（`concept`／`request`）・`basisKind`（`concept`／`theme`／`book`）・`wish`・`aim`・`reason`・`placementReason`・`side`・`queries`・`candidateCount`・`status`（`placed`／`removed`）・`removedAt`・`createdAt` | LLM（探す言葉・選んだ理由・置き場所）、NDL と GB（候補）、画面（外したか） |
| 　関係 | `FROM_CONCEPT`／`FROM_THEME`／`FROM_BOOK`→根拠、`RECOMMENDS`→Book、`RECOMMENDED_TO`→Participant、`NEXT_TO`→隣の本、`DURING_DIALOGUE`→DialogueSession | 同上 |
| `EvaluationSnapshot {snapshotId}` | `participantId`・`sessionId`・`phase`（`start`／`end`）・`closedBy`・`takenAt`・`schemaVersion`・`state`（JSON）・`metrics`（JSON） | 計算（対話の始まりと終わりの状態を丸ごと） |
| 　関係 | `(EvaluationSnapshot)-[:SNAPSHOT_OF]->(DialogueSession)` | 同上 |
| `PlacementProfile`・`DesignEvidence` | 配置分析の結果 | 計算。**今は止めている**（グリッドの本棚では計算しない） |

書き込むコード: `graph/recommendation/store.py`、`routers/recommend.py`、`graph/evaluation/snapshot.py`、
`graph/placement_analysis/`

---

## 6. 確定スキーマ（`backend/graph/kg/`）

2026-11-13 に決めたスキーマ。進め方は「まず別に作ってテストし、あとで今のアプリを移す」。
今はテスト用のデータベース（`bookshelftest`・`bookshelfsample`）にだけ入っていて、本番の `neo4j` データベースには入れていない。

### ノード

| 層 | ノード（一意キー） | プロパティ |
|---|---|---|
| 書誌 | `Book (isbn)` | title, ndl_bib_id, pub_date, edition, pages |
| | `Person (ndl_auth_id)` | name, yomi, wikidata_id |
| | `Subject (ndl_auth_id)` | label（NDLSH） |
| | `NDC (code)` | label, level（1〜4） |
| | `Publisher` | ndl_auth_id（MERGE のキー。一意制約ではなくインデックス）, name |
| | `Series (id)` | title |
| 配置 | `User (id)` | condition（`baseline`／`proposed`） |
| | `Shelf (id)` | name |
| | `Group (id)` | label（null 可） |
| 意味づけ | `Session (id)` | started_at, ended_at, condition |
| | `Utterance (id)` | speaker（`user`／`system`）, text, turn（1から）, created_at |
| | `Meaning (id)` | kind（`connection`／`evocation`／`value`）, reason_text, polarity（+1／-1）, confidence（0〜1）, status（`proposed`／`confirmed`／`rejected`）, valid_from, invalid_at, created_at, decided_at |
| | `Theme (id)` | label, kind（`period`／`event`／`emotion`／`value`／`taste`）, embedding |
| 推薦 | `Recommendation (id)` | rank, score, reason_text, quoted_text, condition, created_at, response（null／`accepted`／`rejected`／`moved`）, rating_interest, rating_convincing（1〜5）, responded_at |

Work・Genre は今回は作らない。

### 関係

| 層 | 関係 | プロパティ |
|---|---|---|
| 書誌 | `(Book)-[:WRITTEN_BY]->(Person)` | order |
| | `(Book)-[:CONTRIBUTED_BY]->(Person)` | role（`translator`／`editor`／`illustrator`／`supervisor`／`other`）, order |
| | `(Book)-[:HAS_SUBJECT]->(Subject)` | |
| | `(Book)-[:CLASSIFIED_AS]->(NDC)`・`(NDC)-[:BROADER]->(NDC)` | |
| | `(Book)-[:PUBLISHED_BY]->(Publisher)` | pub_date |
| | `(Book)-[:PART_OF_SERIES]->(Series)` | ordinal |
| 配置 | `(User)-[:OWNS]->(Book)` | since, removed_at |
| | `(User)-[:HAS_SHELF]->(Shelf)` | |
| | `(Book)-[:PLACED_IN]->(Shelf)` | tier, position, valid_from, valid_to |
| | `(Book)-[:ADJACENT_TO]->(Book)` | shelf_id, valid_from, valid_to（ISBN の小さい方 → 大きい方の片方向だけ） |
| | `(Book)-[:IN_GROUP]->(Group)` | shelf_id, valid_from, valid_to |
| 意味づけ | `(Meaning)-[:HELD_BY]->(User)`・`(Session)-[:HELD_BY]->(User)` | |
| | `(Meaning)-[:ABOUT_BOOK]->(Book)` | connection は2本、evocation は1本、value は0本 |
| | `(Meaning)-[:EXPRESSES]->(Theme)` | evocation と value で1本 |
| | `(Meaning)-[:DERIVED_FROM]->(Utterance)` | 1本以上（必須） |
| | `(Meaning)-[:SUPERSEDES]->(Meaning)` | at |
| | `(Utterance)-[:SAID_IN]->(Session)` | |
| | `(Session)-[:ASKED_ABOUT]->(Book)` | explainability |
| 推薦 | `(Recommendation)-[:FOR_USER]->(User)`・`[:RECOMMENDS]->(Book)`・`[:ANCHORED_AT]->(Book)` | |
| | `(Recommendation)-[:GROUNDED_IN]->(Meaning)` | 確認済みで有効な Meaning だけ |
| | `(Recommendation)-[:VIA]->(Subject／Person／NDC／Series)` | |

### 守る決まり

1. 削除しない。配置層の関係は valid_to、Meaning は invalid_at、所持は removed_at を設定する。削除の関数はない。
2. Meaning は DERIVED_FROM を1本以上持つ。発話IDが空なら例外。ほかの利用者の対話の発話も使えない。
3. kind ごとの本・テーマの数を検証する（connection 2・0／evocation 1・1／value 0・1）。
4. 本人の修正は新しい Meaning を作り、SUPERSEDES で古い方につなぎ、古い方に invalid_at（新しい方は既定で confirmed）。
5. 推薦の根拠にできるのは status=`confirmed` かつ invalid_at が null の Meaning だけ。
6. ADJACENT_TO は片方向だけ保存し、検索では向きを無視する。
7. 本棚の更新は差分だけ（なくなったものに valid_to、新しいものを作る、変わらないものは触らない）。
8. 書誌ノードは一意キーで MERGE する。典拠 ID がなければ仮のキー（`name:名前`・`label:件名`・`title:シリーズ名`。表記ゆれをそろえてから付ける）。
9. 日時はすべて UTC の datetime。

### 仕様に足したもの

仕様に書かれていないが、動かすために足したもの。
- `(Session)-[:HELD_BY]->(User)`：対話がどの利用者のものか（発話の持ち主の確認に使う）
- `WRITTEN_BY.order`・`CONTRIBUTED_BY.order`：書誌に載っている著者の順
- `IN_GROUP.shelf_id`：どの本棚のまとまりか
- `Meaning.decided_at`：確認・却下した時刻（時点指定でその時点の status を出すため）
- `Recommendation.responded_at`：反応を記録した時刻
- `Meaning.quote_text`：根拠の発話からの抜き出し（推薦理由の引用に使う）
- `Theme.kind` は空でもよい（テーマの扱いは保留。docs/meaning_method.md の6）
- `DERIVED_FROM` は持ち主の発言（`Utterance.speaker = "user"`）だけ
- 意味づけの反映（docs/meaning_method.md の8章）で足したもの:
  - `Meaning.kind` に group（本2冊以上・テーマ1）・no_meaning（本2冊以上・テーマ0）
  - `Meaning.theme_label`・`theme_kind`（確かめる前のテーマ。確かめたあとに Theme か Subject につなぐ）
  - `ABOUT_BOOK.status`（proposed / confirmed / rejected）・`decided_at`。`Meaning.status` は本ごとの状態から決める
  - `Utterance.type`（speech / selection / edit）
  - `(Meaning)-[:ALIGNED_WITH]->(Subject)`、`(Meaning)-[:EXTENSION_PROPOSED {round, proposed_at, score, result, decided_at}]->(Book)`
  - `SUPERSEDES.isbn`（その本についての置き換え）、`Subject.embedding`、`Theme` の ID は UUID
  - `MeaningEvent`（評価のログ）
- 所持の関数 `add_ownership`・`end_ownership`、利用者・本棚の `upsert_user`・`upsert_shelf`、`end_session`

### 今のアプリ（1〜5章）からの対応

| 確定スキーマ | 今のアプリ |
|---|---|
| User（id = 本棚 ID。例 P00-S3） | `Participant {participantId}` |
| Person・WRITTEN_BY・CONTRIBUTED_BY | `Author {name}`・`WRITTEN_BY {role, order}` |
| Subject・Series | なし（Series は今 `Book.seriesName`） |
| PLACED_IN | `ShelfPosition`・`LOCATES`（今の位置だけ） |
| ADJACENT_TO | `SHELF_NEXT`（1組1本で開け閉めする） |
| Session・Utterance・SAID_IN | `DialogueSession`・`DialogueTurn`・`HAS_TURN` |
| Meaning・Theme | `Concept`・`(Book)-[:CONCEPT {confidence}]->(Concept)`・`MeaningProposal` |
| Recommendation | `Recommendation`（status placed／removed） |

今のアプリを移すとき（次の段階）に決めたこと:
- 締めくくりで加える意味づけは `proposed` にし、持ち主が確認したら `confirmed`（画面に確認の手順が要る）
- condition は本棚ごとに持たせ（SQLite の `bookshelves` に列を足す）、Session・Recommendation は作るときに写す
- 今の意味づけ（Concept）は Theme にして本ごとに evocation の Meaning を作る。`MeaningProposal.quote` に一致する持ち主の発話が見つからないものは移さない
- NDL の書誌は、NDL 自身の書誌（`R100000002`）から著者の典拠 ID（`id.ndl.go.jp/auth/entity/…`）・読み・件名の典拠 ID を取る。
  NII 由来の書誌（`R100000136`）には典拠 ID がないので使わない。NDL にない本は仮のキーになる
- NDL の `dcndl:seriesTitle` は「講談社文庫」のような叢書名。作品のシリーズ（上・下巻など）をどちらで表すかは、取り込みを作るときに決める

### ファイル

| 何 | どこ |
|---|---|
| 型（Pydantic） | `backend/graph/kg/models.py` |
| 制約・インデックス | `backend/graph/kg/migrate.py`、`backend/scripts/kg_migrate.py` |
| リポジトリ層 | `backend/graph/kg/repository.py`（1つの関数で Cypher は1つ） |
| 説明可能度の重み | `backend/config/question_weights.json`（著者3・件名2・シリーズ3） |
| 接続 | `backend/graph/kg/db.py`（本番の `neo4j` へは `--production` を付けたときだけ書き込める） |
| サンプルデータ | `backend/scripts/kg_seed_sample.py` |
| テスト | `backend/tests/kg/`（テスト用データベース `bookshelftest` を作って使う） |
