# cubercard-agent

Cuber Card 的 agent kit：命令列工具 `cubercard`、給 AI agent 載入的 [`SKILL.md`](SKILL.md)、[API 合約](docs/api.md) 與 [manifest 範例](examples/)。卡片由 agent 透過 API 建立與維護；複習在 Cuber Card iPhone app 上做。

## 安裝

需要：

- Python 3.12 以上
- [uv](https://docs.astral.sh/uv/)
- ffmpeg（統一音量、切片；macOS 可用 `brew install ffmpeg`）

```sh
git clone https://github.com/cuberlab/cubercard-agent.git
cd cubercard-agent
uv tool install .
cubercard --version
```

更新：`git pull && uv tool install --reinstall .`。不想裝成全域指令時，在 repo 內用 `uv run cubercard …`。

## 拿 API key

1. 在 iPhone 打開 Cuber Card，登入。
2. 進「設定」→「API key」→「產生」，取個名字（例如 `openclaw`）。
3. key（`ck_live_` 開頭）只顯示這一次，複製下來。
4. 在要跑 agent 的電腦執行 `cubercard auth`，貼上（輸入不會顯示）。

key 存在 `~/.config/cubercard/credentials`（權限 600，有設 `XDG_CONFIG_HOME` 時改用該目錄）。也可以不存檔，改用環境變數 `CUBERCARD_API_KEY`（與選用的 `CUBERCARD_API_BASE`）；環境變數優先。key 外流時到同一頁撤銷再產生新的。

## 指令

每個指令都有 `--help`。server 回錯誤時，CLI 原文印出 `error` 代碼與 `detail`，結束碼 1；本機檔案或參數錯誤結束碼 2。

匯入預覽、牌組與媒體名稱的文字顯示、`create` 印出的 `batch_id`、`external_key` 與卡片 id，以及本機與 server 的錯誤訊息，會把控制字元、換行和雙向文字控制符號顯示為 `\uXXXX`。例如名稱中的換行會顯示為 `\u000a`。人類可讀輸出會先截短再跳脫控制字元：名稱、表格欄位、預覽列與本機錯誤訊息最多保留 2,048 個字元，截掉時結尾加 `…`（匯入預覽的欄位與模板名稱最多 512 個字元，中間以 `...` 省略；server 錯誤的代碼、`detail` 與附加資料的每一行各自計算）。檔名、API 傳值和 `--json` 的資料保留原值。

### `auth`：存 key

```sh
cubercard auth                       # 互動輸入
echo "$KEY" | cubercard auth         # 非互動從 stdin 讀
cubercard auth --base http://127.0.0.1:8787   # 對本機開發 server
```

會打 `GET /v1/me` 驗證，成功才存檔並印出帳號 email。

### `status`：帳號、牌組、儲存用量

```sh
cubercard status
```

### `decks`：牌組樹

牌組是一棵樹（每個牌組有 `parent`，最多 5 層）。名字只寫自己這一層，不能含 `::`；每日新卡上限只管該牌組自己的卡，不蓋子牌組。

```sh
cubercard decks                                   # 平的列表，含 parent（同 decks list；--json 原始資料）
cubercard decks tree                              # 樹狀縮排：自己的卡數、含子牌組的卡數、每日新卡
cubercard decks create "🇬🇧 English" --id english
cubercard decks create "Grace" --id grace --parent english --new-per-day 15
cubercard decks rename grace "Grace 2"
cubercard decks move grace --to turkish           # 子牌組跟著走；移到最上層用 --top-level
cubercard decks set english --new-per-day 10 --apply-to-subdecks
cubercard decks delete grace                      # 牌組＋子牌組＋所有卡進垃圾桶，7 天內可復原
cubercard decks restore grace
cubercard decks delete grace --purge              # 永久刪除，無法復原
```

### `create`：依 manifest 建卡

```sh
cubercard create --manifest examples/text-card.json --dry-run
cubercard create --manifest batch.json --media-dir clips/
```

- 先在本機驗證整份 manifest（規則見 [docs/api.md](docs/api.md) 與 [SKILL.md](SKILL.md)）。
- cloze 的 `text` 最多 10,000 個 UTF-16 單位，建卡和改卡都會檢查。省略 `index` 時，CLI 在展開前檢查所有挖空編號，只要有一個超出 1–99 就拒絕整份 manifest。manifest 與 Anki 匯入各自對本次自動展開的 cloze 卡片採用 256 MiB 的保守大小估算，包含附加欄位；超過額度會停止匯入。自行展開時，每張卡的 `index` 必須在 1–99 內且對應到文字中的挖空。
- 媒體 block 寫 `filename`（相對 `--media-dir`，預設 manifest 所在目錄）；CLI 算 SHA-256，`POST /v1/media/check` 只上傳缺的，送給 server 的 block 只帶 `sha256`。
- 超過 500 張（或單批超過約 1.9 MB）自動切成 `<batch_id>:part001`、`part002`…依序送；某批失敗就停下並印出是哪一批，前面的批次已寫入，修好後整份重跑即可（已寫入的批次會 replay）。
- 每張卡印 `created` 或 `existing`。同一份 manifest 重跑不會重複建卡。
- manifest 旁有 `decks.json`（或用 `--decks PATH` 指定）時，先由上到下建缺的牌組再建卡；已存在的牌組跳過，名字或上層和 server 不同只印 `warning:`、不改。
- `--dry-run` 只驗證與規劃；有 key 時另外查牌組是否存在（含 `decks.json` 會建哪些）、哪些媒體要上傳（唯讀）。

### `cards`：查卡、改卡、搬卡、刪卡、暫停

```sh
cubercard cards list --deck french                  # 一頁 100 張；--all 自動翻頁；--json 原始資料
cubercard cards list --deck french --external-key anki:1690000000000:0
cubercard cards get c_0123456789abcdef0123456789abcdef
cubercard cards update c_0123… --manifest-card fix.json --media-dir clips/
cubercard cards suspend c_0123… --reason too_easy   # too_easy | too_hard | not_interested | agent | import
cubercard cards unsuspend c_0123…
cubercard cards move c_0123… --to grace             # 搬到別的牌組，card id 不變
cubercard cards delete c_0123…                      # 進垃圾桶，7 天內可復原
cubercard cards restore c_0123…
cubercard cards delete c_0123… --purge              # 永久刪除，進度與複習紀錄一起刪，無法復原
```

暫停和刪除不同：暫停是卡沒錯、使用者暫時不想看，理由（`too_easy` 等）留著給 agent 參考；刪除是卡本身錯了（建錯、重複、要重做）。

`update` 的檔案是一張 manifest 卡裡要改的欄位，例如 `{"definition": "短暫的", "back": [...]}`；`pos`、`template`、`lang`、`direction` 可明確填 `null` 清空。CLI 先讀目前的 `content_version` 再送，新媒體一樣先上傳。不能改 `kind`、`external_key`。

### `trash`：垃圾桶

```sh
cubercard trash list            # 被刪的牌組（只列根，附子牌組數與卡數）與單獨刪的卡，各附 purge_at；--json 原始資料
cubercard trash empty           # 全部永久刪除，無法復原
```

刪卡、刪牌組預設都進垃圾桶，保留 7 天後由 server 清掉；`--purge` 與 `trash empty` 才是立刻永久刪除。

### `schedule`：改一張卡的排程

```sh
cubercard schedule c_0123… --due 2026-12-01T09:00:00+08:00   # 複習卡提前／延後
cubercard schedule c_0123… --new-position 0                   # 新卡排到最前面
cubercard schedule c_0123… --reset                            # 忘掉進度，變回新卡
```

CLI 先讀卡片的 `state_version` 當 `based_on_version`。手機剛好同步改過時 server 回 409，CLI 印出 server 目前的狀態，重新判斷後再跑。

### `apkg-to-manifest`：Anki 匯入

```sh
cubercard apkg-to-manifest ~/Downloads/French.apkg --out french-import/ --preview
cubercard apkg-to-manifest ~/Downloads/French.apkg --out french-import/ --mapping examples/mapping.json
cubercard create --manifest french-import/manifest.json --dry-run    # 多個牌組時是 manifest-<deck id>.json，每份各跑一次
cubercard create --manifest french-import/manifest.json
```

- Anki 的牌組樹變成 `--out/decks.json`：`A::B::C` 拆成三個牌組，由上到下 `[{"id", "name", "parent"}]`，`name` 只存最後一段。Anki 有 deck id 的牌組用 `anki-<deck id>`，Anki 沒有紀錄的中間層用 `anki-path-<完整路徑 A::B 的 SHA-256 前 12 hex>`。
- 每個有可匯入卡片的 Anki 牌組輸出一份 manifest，`deck_id` 是卡所在的牌組。只有一個時寫 `manifest.json`，多個時寫 `manifest-<deck id>.json`（`batch_id` 加上 `:<deck id>`）。`create` 會先依旁邊的 `decks.json` 建牌組。篩選牌組裡的卡算回原本的牌組。
- `--deck <id>`：全部卡放進這個既有牌組，只寫一份 `manifest.json`、不寫 `decks.json`；輸出目錄若已有 `decks.json` 會在寫入前拒絕，改用新的 `--out`。預設 `batch_id` 包含目標牌組，同檔同牌組重跑仍冪等，明確指定的 `--batch-id` 保持原值。
- 重新送出原本的 manifest 可安全重試。升級轉檔器或修改 mapping 後重新轉同一份 `.apkg`，卡面可能改變；0.2.2 修正的輸入答案與 cloze 正反面會出現這種差異。既有卡的不同內容仍回 `content_conflict`，保留進度；先比對差異，再用 `cards update` 修改指定卡片。
- 讀 `.apkg` 內的 `collection.anki21b`（新版 zstd 格式）、`collection.anki21` 或 `collection.anki2`。只讀一般資料表：`notes`、`cards`、`revlog` 與存放 note type、牌組的資料表若是 view、virtual table，或含 generated／hidden 欄位，CLI 會停止轉換並回傳結束碼 2。整份 collection 的讀取合計上限是 1,000,000 列、1 GiB 查詢結果（以記憶體中的大小計）和 1 億個 SQLite VM 指令，超過同樣停止。
- 每個欄位變成文字 block：預設第一個欄位當 `term`／`title`、第二個當 `definition`／`translation`、其餘 `text`；正反面依卡片模板引用了哪些欄位決定。`[sound:x]` 變 `audio`（影片副檔名變 `video`）、`<img src>` 變 `image`，其他 HTML 去掉。
- Cloze note 的 `{{cN::答案}}` 每個不同的編號各產生一張 `kind: cloze` 卡，`external_key` 為 `anki:<note_id>:c<N>`。只展開 1–99 的編號，超出範圍的編號會略過並警告。若整段 cloze 文字超過 10,000 個 UTF-16 單位，則略過整筆 note 並警告。附加欄位讓 cloze 卡任一面超過 50 個 block 時，轉換會在寫檔前停止。Cloze note type 的欄位名稱重複時也會停止。
- 挖空內換行轉成空格，額外提示與媒體依模板或 mapping 的正反面配置。一般卡的 `external_key` 為 `anki:<note_id>:<ord>`。輸入答案卡型的正面略過輸入框，背面保留答案。
- 每張卡的 revlog 變成 `history[]`，並用 FSRS-5（與 app 相同參數）重播出 `state`；新卡維持新卡，順序沿用 Anki；Anki 暫停的卡匯入後也是暫停。
- 媒體解到 `--out/media/`（所有 manifest 共用）。用 `--preview` 可先看欄位對應、卡數、牌組和警告，不寫檔。警告（含媒體以外的）合計最多保留 50 則，每則最多 2,048 個字元，其餘只計數，在結尾印 `… N more warnings`。整份都沒有可匯入的卡片時，轉換會在寫檔前停止，保留原有的 manifest。
- ZIP 只支援 stored 和 deflate。collection 或媒體索引使用其他壓縮方式或解壓出錯時，CLI 會停止轉換並回傳結束碼 2。個別媒體解壓出錯、格式不支援、內容為空或解壓後超過 20 MiB 時，會略過該檔，列入 `missing media (dropped)` 與警告。若一般卡因此有一面空白，會略過該卡，僅該卡使用的附件也不會寫出。
- 媒體預檢與寫檔各有 8 GiB 解碼工作額度。預檢以 ZIP 項目去重，寫檔前會按每個檔名加總工作量。ZIP 讀取計入壓縮輸入與解壓輸出兩者的較大值，deflate 另預留解碼器讀取區塊的空間。內層 zstd 另計，讀取失敗也扣額。預檢或預估寫檔工作量超限時會在寫檔前停止。
- `--mapping` 指定欄位對應，格式見 [examples/mapping.json](examples/mapping.json)：每個 note type 可設 `term`、`definition`、`context`（欄位名）、`kind`、`lang`、`source`、`blocks`（欄位 → `title`／`text`／`translation`／`quote`／`source`／`skip`）、`front`／`back`（欄位清單）或 `templates`（依模板名稱或 ord 分別設 `front`／`back`）、`skip`。
- 不做音量正規化；做法見 SKILL.md「音量」。

## 範例

| 檔案 | 內容 |
|---|---|
| [`examples/video-card.json`](examples/video-card.json) | Podcast 影片卡：正面影片片段，背面字詞、中文、原句、出處 |
| [`examples/sentence-two-way.json`](examples/sentence-two-way.json) | 句型雙向卡：目標語言→中文、中文→目標語言各一張 |
| [`examples/alphabet-card.json`](examples/alphabet-card.json) | 字母卡：正面字母，背面發音與例字 |
| [`examples/text-card.json`](examples/text-card.json) | 純文字卡（不需要媒體） |
| [`examples/cloze-card.json`](examples/cloze-card.json) | cloze：一個 note 自動展開成 c1、c2，以及一張已展開的 cloze 卡 |
| [`examples/mapping.json`](examples/mapping.json) | `apkg-to-manifest --mapping` 的欄位對應 |

範例裡的媒體檔名只是示意，repo 不附檔案；實際使用時換成自己的檔案並用 `--media-dir` 指到所在目錄。

## 開發

```sh
uv sync
uv run pytest
CUBERCARD_SERVER_DIR=/path/to/cuber-card/server scripts/e2e.sh   # 對本機 wrangler dev 跑完整流程
```

`tests/fixtures/fsrs_vectors.json` 是 iPhone app 與 CLI 共用的 64 組 FSRS 向量，兩邊都必須全過。
