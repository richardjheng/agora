# Agora

讓 VSCode 裡的 **Claude Code、Antigravity、Codex** 在同一個專案裡互相討論、分派工作、完成任務；使用者隨時可以閱讀逐字稿或插話。也負責三方的額度監控：某一方快用完時，自動把工作交接給還有額度的一方。

每個專案可以選擇讓哪幾個 AI 參與、各用哪個模型（`agora parties`，或 [VSCode 擴充套件](vscode/README.md) 的側邊欄面板）。

## 運作方式

- 每個 AI 都透過自己的非互動 CLI 被呼叫：`claude -p`、`agy -p`、`codex exec`。
- 一個**討論串**對每個 AI 各保留一段對話；有人發言時，工具把對方還沒看過的訊息一次轉過去。
- 討論串存在**目標專案**的 `.agora/threads/<id>/`：`transcript.md` 給人看，`state.json` 給程式用。
- **分派工作**時，接手方在獨立建立的 branch（`<ai>/<slug>-<7 碼分派 ID>`，前綴依接手方為 `claude/`、`codex/`、`agy/`，預設取討論串標題並可用 `assign --name` 覆寫；舊分派 `agora/<分派 ID>` 原樣相容）與 git worktree（位於 `.agora/worktrees/<完整分派 ID>`）中執行：程式碼修改與建置輸出留在各自 worktree，各 worktree 建立獨立 `.venv` 並驗證程式碼載入來源；控制資料（進度檔 `progress.md`、`control.json`、`.agora/` 設定）維持在主工作區。每完成一小步就寫 `progress.md`、檢查是否被叫停、檢查自己的額度；額度用完會等重置後繼續。
- **由 Agora 代為 commit，並由 `agora merge` 受控合併**：接手方完成後將 commit 訊息寫成檔案，宣告完成後由 Agora 核對分派、branch、檔案範圍並執行實際 `agora check`，附上真實結果後代為 commit。分派與收尾不自動 push / merge；僅在**使用者明確同意**後，由主持方於主工作區執行 `agora merge <討論串>`（`--no-ff` 保留分岔、主工作區整合驗證，通過後預設只清理 worktree、保留分支；加 `--delete-branch` 才刪分支）。
- **主動回報與完成通知規則**：發起背景討論、總結或分派時，必須設好完成通知（例如以背景執行 `agora watch`，或 `agora wait`、`agora status --wait`），結束後主動向使用者回報結論與下一步，不等使用者問；說了「完成後會給你看」就一定要做到。詳見[背景通知與回報機制](#背景通知與回報機制watch-與-hook-補報)。
- 回覆進行中的內容（文字、讀檔與執行指令等動作）即時寫到討論串的 `live/discussion.md`、`live/work.md`，動作也會顯示在終端；完成後才正式寫進逐字稿並刪除暫存檔，中途停止的回覆不會寫入。
- 討論時若某一方用了不被允許的工具或終端指令而整輪中斷，會提醒它改用讀檔工具、接續同一段對話重試一次；仍失敗時記進逐字稿，並繼續請其他 AI 回覆。
- 接手方的工具被拒時（見[工具被拒](#工具被拒)），Agora 依被拒的種類告訴它該怎麼做，並把被拒的動作記下來；之後若仍宣告完成，`status` 會提醒分派方查證來源。
- Antigravity 的連線中斷過一次後，同一個對話之後每輪都會回報 `status: ERROR`（stream was interrupted），回覆其實是完整的：Agora 仍採用回覆，並在逐字稿標示「CLI 回報串流中斷，回覆可能不完整」（空白回覆、其他錯誤或有工具被拒時照舊判失敗）；分派時有這種輪次又宣告完成，`status` 會提醒分派方以 git diff 與進度檔確認。
- 討論與分派都在**獨立的背景程序**執行，發起的那一方（你或某個 AI 的終端指令）只負責顯示進度：
  關掉 VSCode 視窗、終端指令逾時都不會中斷它們，結果照樣寫進逐字稿。
- 同一個討論串可以一邊討論、一邊有接手方在背景工作：等 AI 回覆期間不鎖住討論串，兩邊的訊息都會寫入，期間新增的訊息下一次再轉給該 AI。

工作區依序採用 `--workspace`、`AGORA_WORKTREE`、`AGORA_WORKSPACE`、目前所在的分派 worktree 根目錄、往上最近含有 `.agora` 的專案目錄（排除全域 `~/.agora`）、git 根目錄，最後退回目前目錄。

## 安裝

只用 VSCode 的話，安裝 [VSCode 擴充套件](vscode/README.md) 即可：它內建 Agora 核心，會同步到 `~/.agora/core`，再從面板「安裝到此專案」。

要在終端機使用，或要修改 Agora 本身，先在 Agora repo 根目錄執行：

```bash
python -m pip install -e .
```

接著切換到要使用 Agora 的專案資料夾，執行 `agora install` 安裝 skills、hook、權限與 git 排除。路徑含空格時，skills、Claude hook 與權限裡的指令會自動加上引號。

- 可編輯安裝後，skills、接手方的指令權限與工作提示都使用固定的 `agora` 指令。搬移 Agora repo 後，請在新位置的 repo 根目錄重新執行 `python -m pip install -e .`。可用 `python -m pip show -f agora-cli` 確認 `Editable project location` 指向存在的 repo 資料夾。
- 可能納入版控的 hook 設定（`.codex/hooks.json`、`.agents/hooks.json`）統一寫成跨機器一致、不含本機路徑的 `python -c ...` 單行指令（Antigravity 版本不含任何引號與參數內空白）：會沿 `AGORA_CONTROL_ROOT`、目前目錄與上層目錄尋找受 git 忽略的 `.agora/hook.py` 啟動器（在子目錄與 `.agora/worktrees/<id>` 分派 worktree 皆可找到），找不到啟動器時以 `exit 0` 靜默略過，絕不以非零碼擋下使用者輸入。本機 Agora 路徑記錄在 `.agora/hook.py` 裡；Claude Code 的 `.claude/settings.local.json` 為個人本地設定（不進 git），維持絕對路徑以完全獨立於工作目錄。
- 沒有安裝時照樣可以用 `python <Agora 資料夾>/agora.py`；Antigravity 的權限會同時保留兩種寫法，已裝過的 skills 不受影響。
- 寫進 skills 的指令：PATH 上有 `agora` 就固定寫 `agora`，不論這次是哪一份 Agora 執行 install；PATH 上沒有時才寫完整路徑。
- 給接手方的工作提示與 Claude 的指令白名單，只有當 PATH 上的 `agora` 屬於目前這個 Python、而且指向這份程式時才用它，否則用路徑寫法（確保執行的是同一份程式）。

### install 會改哪些檔案

- 只有執行 install 時才會改寫工作區的檔案：終端機的 `agora install`、VSCode 面板的「安裝到此專案／更新」按鈕（Agora 升級後安裝狀態變成「舊版」，面板就會顯示「更新」），以及建立討論串時「此專案尚未安裝 Agora，要先安裝嗎？」選「安裝」。
  擴充套件啟動時同步 `~/.agora/core`、額度 hook、討論與分派都不會改寫工作區的檔案；被 Agora 呼叫的 AI（接手方）不能執行 install。
- 只改 Agora 管理的部分：skills（`.claude/skills/agora|relay`、`.agents/skills/agora|relay`）、本機啟動器 `.agora/hook.py`、`.claude/settings.local.json`、`.agents/hooks.json` 與 `.codex/hooks.json` 裡 Agora 的 hook，以及全域的 `~/.gemini/antigravity-cli/settings.json` 權限。
- **不寫 `AGENTS.md`**：它常由其他工具管理（例如整檔覆寫的模組），會互相覆寫。Codex 改讀 `.agents/skills`（與 Antigravity 共用、不寫死身分的 skill）與 `.codex/hooks.json`。0.2.17 以前寫入的 `<!-- agora:begin -->…<!-- agora:end -->` 區段，install 會只移除該區段（其他內容不動）；檔案只剩空白、而且內容就是 Agora 上次寫入的那一份才刪檔，並從 git 排除的 Agora 區段撤除 `AGENTS.md`。標記殘缺、重複或順序錯時不動，安裝狀態顯示「需手動處理」。
- 三方的 skills 與 hook 都會裝，不論是否勾選：使用者可能在沒勾選的 AI 對話框下指令，由它轉達給被勾選的 AI（見[依勾選分工](#依勾選分工)）。
- 內容沒有實質變化（只差換行字元或行尾空白）時不寫入；寫入時沿用檔案原本的換行字元，不會只因換行而產生 git 改動。若 install 實際修改了受 git 追蹤的檔案，會輸出明確警告提醒確認 `git diff`。
- install 輸出的第一行列出這次實際改寫的檔案（VSCode 的通知顯示的也是這一行），同時記進 `.agora/install.log`（時間、Agora 版本與位置、改了哪些檔案）。
- `.agora/hook.py` 啟動器與 `.claude/settings.local.json` 記的是**執行 install 的那份 Agora** 的路徑（擴充套件內建的 `~/.agora/core`，或 `pip install -e` 的資料夾），而 `.codex/hooks.json` 與 `.agents/hooks.json` 統一寫成跨機器相同的啟動器查詢指令（舊版絕對路徑、Windows 8.3 短路徑或 `agora.py` 寫法會在 install 時自動遷移）。面板與終端機可能用不同位置的 Agora 安裝；若內容只差在引用的 Agora 位置，`agora install --status` 狀態會維持「已安裝」並顯示「安裝來源不同（目前執行的是 ...）」，不會誤判為舊版。若想統一安裝來源，固定用同一種方式安裝（全用面板點擊安裝或全在終端機執行 `agora install`）即可。
- 接手期間若有人執行 install，被改寫的 hook 在越界檢查中標成「Agora 自動更新」並保留，`changes` 也會標示，不算接手方的改動；接手方自己改的照樣還原。
  辨認依據是 install 記在 `~/.agora/install_writes.jsonl` 的內容雜湊，接手方寫不到這個位置。

### 一鍵更新

VSCode 面板提供「更新 Agora」按鈕，可一次完成擴充套件與工作區檔案的升級：

> **既有工作區升級後須由使用者本人核准一次。** 首次執行驗證或使用其他受信任設定保護的功能前，請在互動終端執行 `agora trust`，審閱設定後確認。

- **更新流程**：
  1. **查 Release**：向 GitHub Releases 查詢是否有比目前擴充套件更新的版本（含 `.vsix`）。
  2. **驗證並安裝 VSIX**：Release 的 `.vsix` 資產須提供有效的 SHA-256 `digest`。擴充套件比對下載檔案的 SHA-256，通過後才交由 VS Code 安裝。缺少有效 digest 或比對不符時會中止，並提供開啟 Releases 頁面的選項。
  3. **自動重新載入**：重新載入 VSCode 視窗使新版擴充套件生效。
  4. **同步 `~/.agora/core`**：擴充套件啟動時將內建的最新核心同步至固定位置 `~/.agora/core`。
  5. **補齊此專案的 Agora 檔案**：自動執行 `agora install`，更新工作區內的 skills、hook 與權限。
  6. **驗收**：以 `agora install --status` 驗收，確認所有項目皆為最新版才清除待辦。
- **重新下載修復**：面板的「重新下載修復」按鈕（或指令面板的「Agora: 重新下載修復」），即使遠端版本與目前相同也會重新下載安裝並補齊專案檔案，方便修復損毀的核心或檔案。
- **定期檢查更新**：擴充套件預設在啟動後與每 6 小時檢查新版，安裝前使用相同的 SHA-256 驗證，安裝完成後提示重新載入。`agora.autoUpdate` 可設為 `notify`（只通知）或 `off`（關閉定期檢查）。也可從指令面板執行「Agora: 檢查擴充套件更新」。若要同時更新專案的 skills、hook 與權限，請使用「更新 Agora」。
- **進行中的討論或分派**：若工作區有進行中的背景討論或分派，更新前會先詢問是要「等它們結束後再更新」還是「現在更新」，避免在中途置換正在執行的核心檔案。
- **核心來源不是更新版本時**：若實際執行的核心不是這次更新的版本（例如 PATH 上有 `pip install -e` 的開發中原始碼核心），補齊檔案前會提示改用內建核心或繼續使用目前核心，由使用者決定是否切換設定。
- **遠端沒有新版時**：若 GitHub 上沒有比目前更新的 Release，不會重複下載，直接跳至補齊此專案的 Agora 檔案並完成驗收。

## 指令

```bash
A=agora
# 若直接從原始碼執行，可取消下一行註解並填入實際路徑：
# agora_source() { python "/path/to/agora/agora.py" "$@"; }; A=agora_source

$A parties                                          # 此專案參與的 AI 與模型
$A parties --disable antigravity --model codex=gpt-6.1-sol --effort claude=high
$A parties --tier codex.heavy=gpt-5 --tier claude.light=haiku:low  # 各等級模型（light/standard/heavy，default 清除）
$A parties --share claude=5 --share codex=3          # 自動派工比例（件數權重）
$A parties --subagents codex=off                    # 被 Agora 呼叫時能否啟動自己的內建子代理（on / off，預設 off）
$A parties --sandbox codex=danger-full-access       # Codex 接手工作時的沙箱（預設 workspace-write）
$A models [--refresh]                               # 各 AI 可選的模型與推理強度
$A new "主題" [--parties claude,codex] [--model codex=gpt-5] [--effort codex=high]
$A send <id> --from claude --message "..."          # 預設依序請其他所有 AI 回覆
$A send <id> --from claude --to codex --file msg.md # 只請 Codex
$A send <id> --from claude --blind --file q.md      # 獨立作答：各方看不到同一輪其他人的答案（下一則訊息才互相看到）
$A send <id> --from human --message "..."           # 使用者插話（只記錄，下次轉給 AI）
$A reply <id> --party antigravity                   # 不發言，直接請某方回覆
$A auto <id> --rounds 6 [--order codex,claude]      # AI 依序自動發言（各方都表示【已達成共識】時提前結束）
$A assign <id> --from claude [--tier standard] [--to codex --reason "指定理由"] [--priority urgent --priority-reason "急件理由"] [--name slug] --allow "src/**" [--allow ...] --file 工作單.md   # 分派工作（--to 留空則依比例輪流挑選）
$A assign <id> --resume <分派ID> --from claude [--allow "新路徑" --reason "理由"] [--priority urgent --priority-reason "急件理由"] [--to <AI>] [--message "補充"]  # 沿用原 branch/worktree 續跑未提交的分派
$A summarize <id> --by claude                       # 用新對話讀完整逐字稿，產出共識、取捨、異議與工作單（summary.md）
$A assign <id> --from human --from-summary --allow "src/**" [--yes]  # 用總結的工作單分派；總結過期時要 --yes 確認
$A status <id> [--wait 540] [--json]                # 分派狀態與最新進度（見下方 exit code）
$A changes <id> [--json]                            # 分派期間的變更（相對於分派當下的工作區快照）
$A finalize <id> [--dispatch-id <分派ID>] [--priority urgent --priority-reason "急件理由"] [--background]  # 背景完整驗證，預設等待結果
$A merge <id> [--dispatch-id <分派ID>] [--keep | --delete-branch] [--force-recheck] [--priority urgent --priority-reason "急件理由"] [--background]  # 使用者同意後由背景 worker 合併並整合驗證（預設等待，--background 接手後即回 0）
$A check-priority <id> [--dispatch-id <分派ID>] {normal|urgent} --priority-reason "<理由>"  # 主持方原地調整排隊中驗證與分派紀錄的優先序
$A recall <id> [--wait [秒數]]                       # 請接手方停止；--wait 等到真的停止（預設最多 600 秒）
$A recall <id> --abort-check [--wait [秒數]]         # 主持方要求中止該討論串的驗證（狀態為 check_aborted，成果保留）
$A check                                            # 工作區驗證（語法檢查＋測試）
$A machine run [--class heavy] [--source <來源>] [--queue-timeout <秒>] -- <命令…>  # 取得單機重負載准入並執行命令
$A machine status [--json]                          # 顯示目前機器准入的持有者與排隊者
$A commit-check <訊息檔> | --rev <commit>            # 依 commit_doc 檢查提交訊息（可選用為 git commit-msg hook）
$A test                                             # 隔離分派內跑相關測試（讀 test-targets.txt 或依變更自動挑選；不作為提交依據）
$A build                                            # 專案建置（.agora/config.json 的 build 指令）
$A quota [--refresh] [--json]                       # 三方剩餘額度
$A quota --unblock codex                            # 清除「無法使用」標記（帳務或權限問題處理好之後）
$A activity                                         # 所有進行中的討論與分派（含驗證順位、已等時間與【偏慢】標示）
$A timeline <id> [--dispatch-id <分派ID>] [--json]  # 列出分派各步驟的開始時間、耗時、偏慢／異常標記與證據來源
$A watch [--timeout 540]                            # 等到任一分派或討論結束就返回，列出尚未回報的結果與最慢步驟摘要
$A route --me claude [--json]                       # 依勾選分工：對話框所在的 AI 該怎麼處理使用者的訊息
$A wait <id>                                        # 接上背景進行中的討論，顯示回覆直到結束
$A stop <id>                                        # 停止進行中的討論
$A list / show <id> --last 3
$A prune [--days 30] [--verbose]                    # 列出不再需要的討論串（不會刪除）
$A prune --yes [--keep-sessions]                    # 確認刪除討論串
$A prune --merged [--thread <id>] [--delete-branch] [--yes]  # 清理已合併或已結案且無變更的分派 worktree
$A keep <id> [--off]                                # 標記保留，prune 不會清理
$A report list [--json]                             # 列出本機問題回報草稿
$A report show <id>                                 # 檢視草稿摘要與全文
$A report edit <id>                                 # 印出 draft.md 路徑供編輯
$A report submit <id> [--comment <issue#>] [--yes]  # 預覽並確認送出問題回報（僅限使用者本人）
$A report dismiss <id>                              # 略過草稿
$A consent grant --to <AI…> --purpose <用途> --data-classes <類別…> --allow <glob…> [--deny <glob…>] --expires <時間或天數>  # 建立外送同意紀錄（僅限使用者本人）
$A consent show [--json]                            # 顯示目前有效的外送同意紀錄、預設排除規則與剩餘效期
$A consent revoke                                   # 撤銷此工作區的外送同意紀錄
$A approval register --action <merge|accept|push> --expires-at <UTC時間> [--thread <id>]  # 登錄核准請求並產出操作者摘要
$A approval summary <request_id>                    # 輸出供手動貼至指定私有 issue 的去敏感摘要
$A approval verify <request_id>                     # 唯讀核對私有 issue 回覆並原子消耗單次狀態（不執行 Git 操作）
$A approval status <request_id> [--json]            # 查詢單筆核准請求的帳本狀態與查核證據
$A approval list [--all] [--json]                   # 列出本機核准帳本紀錄
```

`<id>` 可以用前綴或 `latest`。沒給 `--message` / `--file` 時讀 stdin。

`--allow` 多路徑可寫成 `--allow "src/**" --allow "tests/*"` 或 `--allow "src/**,tests/*"`，兩種可混用，也可用換行分隔。
命中機密規則的檔案，只有在 `--allow` 明列完整字面路徑（不含 `*?[`），且檔名以 `.example`、`.sample`、`.template`、`.dist` 結尾時才例外允許提交（例如 `--allow ".env.example"`）；glob 不解除機密限制，其他機密字面路徑會在分派前拒絕，`.git`／`.agora`／`.venv`／`venv` 仍禁止。

### Windows／PowerShell 訊息編碼

Windows PowerShell 5.1 將 here-string 透過管線交給 Python 等外部程式時，預設的 `$OutputEncoding` 可能先把中文等非 ASCII 字元換成 `?`。使用管線前先執行下列設定，或用編輯器或檔案工具直接以 UTF-8 寫檔，再用 `--file` 送出。

```powershell
$OutputEncoding = New-Object System.Text.UTF8Encoding($false)
```

送出前，先用 `Get-Content -Raw -Encoding UTF8 -LiteralPath .\msg.md` 核對檔案內容。

Agora 會檢查 `--file`、`--message` 與 stdin 的訊息內容，略過 Markdown 的三反引號程式碼區塊。若其餘內容有至少 10 個 `?`、占非空白字元至少 30%，且有連續的 `??`，Agora 會拒送。未達拒送門檻但出現 Unicode 取代字元 `U+FFFD` 時，Agora 會在 stderr 顯示警告並繼續。確認問號是刻意保留的內容後，可以加上 `--allow-lossy` 原樣送出。

## 等待分派結果

`status <id> --wait N` 等到接手結束或超過 N 秒。加 `--wait` 時以 exit code 區分結果，腳本不必再解析 `state.json`：

| exit code | 意思 |
|---|---|
| 0 | 已結束，而且完成（`done`） |
| 1 | 已結束，但沒有完成（`failed`、`check_aborted`、`check_timeout`、`blocked`、`interrupted`、`stopped`、`max_rounds`），或沒有分派紀錄 |
| 2 | 等待逾時，任務仍在進行。文字輸出第一行顯示「等待逾時（N 秒），任務仍在 running」（使用當下狀態） |

沒加 `--wait` 時，正常查詢只報告狀態並返回 0。`--json` 將逾時訊息放在 `timeout_message`，並保留 `timed_out` 與 `exit_code` 狀態欄位。若沒有分派紀錄，JSON 回傳 `{"status": null}`。
VSCode 面板分派狀態與終端皆會顯示獨立 branch、worktree 位置與 commit 結果。
當接手方已回報完成、僅收尾完整驗證以非零碼失敗時（`status="failed"`、`commit_status` 為 `check_failed` 或 `check_failed_preexisting` 且 `check_result.exit_code != 0`），狀態值維持 `failed`，但 `agora status`、`watch`／hook 通知與逐字稿系統訊息皆會顯示「`收尾驗證失敗：<摘要 text>；成果保留未提交（紀錄：<路徑>）`」（若 `check_failed` 起因於驗證期間檔案變動等非零碼以外原因，則維持顯示具體原因）。收尾與 `finalize` 重跑於驗證以非零碼結束時，會從完整原始輸出保守抽取獨立欄位 `check_failure_summary`（寫入 manifest、`state.json` 的 relay、完成事件與 `status --json`，不放進 `check_result`，不影響 `record-sha256` 與 `comparison_hash`），包含 `framework`、`ran`、`counts`（`failures`／`errors`／`skipped`）、最多 10 筆 `ids`（超過時 `ids_truncated=true`）、`syntax_errors`、`log`（優先不可變的 `check_result.log`，無則退回 `check.log`）與 `text`；此欄位**僅供顯示**，不參與基準比對，也不能作為 `--accept-preexisting` 核准依據。
當隔離分派的工作說明有要求接手方使用 `agora test` 時，`agora status`（含 `--json` 的 `targeted_test` 欄位）、結案摘要（`watch`／hook）與分派完成系統訊息會依分派控制目錄的實際執行紀錄顯示最後一次局部測試結果；若開發中完全沒有執行紀錄，會醒目標示「`⚠️ 開發中未執行 agora test`」（提醒主持方在收尾或審查時留意，不依接手方自述）。

停止、暫停或驗證失敗後，若成果仍保留在隔離 worktree，主持方可在主工作區執行
`agora finalize <討論串> [--dispatch-id <分派ID>]`（預設最近一次）。接手程序必須已結束，
且分派目錄的 `commit-message.md` 須符合派工時凍結的文件規則。文件檢查通過後，finalize 重新執行完整驗證，
不提供跳過驗證；範圍不符、新失敗或新停止要求都不提交，也不刪除或搬移成果。
舊停止要求會在確認程序結束後解除並記入 manifest；執行中仍可用 `recall` 再次停止。
已提交的分派再次 finalize 只回報既有 SHA。這是主持方的收尾指令，不加入接手方的指令白名單。

手動 finalize 先預檢並記錄請求，再由背景 worker 重做預檢、驗證及依政策提交。預設等待並回傳原有結果；
`--background` 在確認接手後印出作業 ID 及查詢方式，立即回傳 `0`。呼叫端中途退出時，worker 會繼續執行。
可用 `agora status <討論串>` 或 `agora activity` 查看，`agora watch` 與 hook 共用回報紀錄，每個作業只回報一次。
60 秒內未接手會標記中斷，遲到的 worker 會被拒絕。worker 中斷時保留成果，請手動重跑
`agora finalize <討論串> --dispatch-id <分派ID>`；收尾會先核對既有 Git 與驗證紀錄。

`.agora/config.json` 的 `commit_doc` 支援 `mode`（預設 `enforce`，亦可選 `warn` 或 `off`）、
`lang`（預設 `zh`，也接受 `en`）、`docs_paths`、`behavior_doc_paths` 與 `extra_evidence`。
未明確設定 `commit_doc.mode` 時，Agora 會唯讀查看主工作區的 `.agents/project.md`。
若「專案限制」中的 `- Commit 規範：` 填了自訂規範，分派與 `commit-check` 都會印出規範值並採用 `warn`，分派 manifest 會凍結來源與規範值。
檔案或欄位缺少、值為空白或「無」時維持 `enforce`。讀取或解碼失敗時也維持 `enforce`，並印出提醒。
派工範本要求「為什麼／證據／邊界」三段及 `Agora-Doc: behavior` 或 `Agora-Doc: docs-only`。
行為變更需列可查核的證據。純文件變更每段可簡寫一句，AI 行為指引屬於行為變更。
缺項會先請接手方補寫一次，仍不符則停在 `needs_doc`。接手方宣告完成或補寫完成時會在 manifest 記錄 `doc_submitted_sha`；主持方若修改控制目錄的 `commit-message.md`（內容雜湊與 `doc_submitted_sha` 不同），執行 `finalize` 時必須具名 `--doc-edited-by <claude|codex|agy|user>`。預設會續跑原接手方一輪確認技術主張（最後一行回覆「【確認提交說明】」或「【異議】＋理由」；有異議則停在 `doc_disputed` 不提交；確認後若再改稿則舊確認失效）。接手方缺席或無法續跑時，只能由使用者具名採認：`finalize ... --doc-edited-by <party> --doc-adopt --reason "使用者原話或理由"`（AI 不可代替使用者採認）。確認或採認後提交會加上 `Agora-Doc-Edited-By` 與 `Agora-Doc-Confirmed: worker|user-adopted` trailer，也可用 `finalize --doc-exempt --reason "理由"` 記錄例外。沒有 `doc_submitted_sha` 的舊分派或未凍結文件規則者只提示、不阻擋。

一般對話或本機開發可使用 `agora commit-check <訊息檔>`（比對 staged 變更）或 `agora commit-check --rev <commit>`（比對該提交變更，merge commit 取 first-parent 差異）依工作區 `commit_doc` 檢查訊息；`mode=off` 直接通過、`warn` 印出缺項但回傳 0、`enforce` 有缺項回傳 1。`agora install` **不會**自動安裝 git hook；若要自行選用，可在 `.git/hooks/commit-msg` 加入一行：
```sh
agora commit-check "$1"
```

試行時建議先在控制工作區的 `.agora/config.json` 設定 `"commit_doc": {"mode": "warn"}`（保留既有的其他設定），再將上面的指令接到 `commit-msg` hook。warn 會列出缺項及累計警告次數。

每次完成檢查會在控制工作區的 `.agora/commit-check.jsonl` 追加 `passed`、`warned` 或 `blocked` 紀錄。worktree 共用該檔案，`off` 略過檢查時不計入。紀錄只保留時間、模式、來源類型、受檢內容的 SHA-256、缺項欄位及結果，省略訊息原文。
用 `agora commit-check --stats` 查看總數、各結果及缺項欄位次數。同一次檢查的同一欄位只計一次。可加 `--since 2026-12-18` 從本地日期當天零時起統計，或加 `--json` 取得 JSON。

`agora merge` 建立合併提交時，會從分派提交彙整摘要與「為什麼／證據／邊界」三段（舊格式無三段時註記「原提交未採用三段格式」並照常附摘要），於「證據」段標明分派驗證對應的 commit SHA 與 tree SHA（及已核准既有失敗／doc 例外／補寫與確認資訊），並附上 `Agora-Commit`（及若有補寫則保留 `Agora-Doc-Edited-By`、`Agora-Doc-Confirmed`）trailer。整合驗證於 merge commit 建立後在合併結果上執行，結果與實際驗證的 `merge_sha`、`merge_tree_sha` 記錄於分派 manifest 的 `merge_record`，**不 amend 或改寫已建立的 merge commit**。

`commit_policy` 預設為 `auto_on_check`。設為 `user_approved` 時，驗證完成後會停在
`awaiting_acceptance`。使用者明確指示後執行
`agora accept <討論串> [--dispatch-id <ID>] --from <claude|codex|agy|user> --instruction "使用者原話"`。
如已在分派 worktree 手動建立相符的提交，可加 `--claim` 認領。續跑、改派或重新驗證會撤銷待核准狀態。

驗證失敗時才做基準比較：支援一般 `python -m unittest discover -s tests`、`python -m pytest -q`
（或 `pytest -q`）指令，以及透過 `.agora/config.json` 的 `check_framework` 宣告的自訂測試入口；在分派起點的 detached worktree 與分派工作區各只重跑失敗項目一次，使用分派 `.venv` 並經驗證排隊。
首次失敗完整保留，分類為「新失敗」「既有失敗」「不穩定」「無法比對」；收集／匯入失敗、截斷輸出、複合 shell 或不支援的測試選項均不可核准。無法比對或發生錯誤時不印空的「新失敗：無」分類：有 `check_failure_summary` 時會先列出摘要計數與失敗 ID 並註明「以下僅供參考，未經基準比對」（不只顯示 `<unparsed>`），再標示「無法比對失敗項目（不代表沒有新失敗）：<原因>」；若分派凍結設定缺少 `check_framework`（或缺少 `target_format`）且主工作區已設定合法的 `check_framework`，會提示可用 `agora assign <t> --resume <分派ID>` 帶入，否則於未知框架時提示宣告 `check_framework`。
**只有全部為既有失敗**時，主持方審查後可執行
`agora finalize <討論串> [--dispatch-id <分派ID>] --accept-preexisting --reason "已核對起點；修復安排" [--from claude]`。
這仍重跑完整驗證；不穩定或未知失敗不能當成通過。核准綁定 tree、凍結指令與失敗 ID，程式碼再改動須重新驗證與核准。
manifest 保存兩份診斷結果、時間、log 及核准理由；commit 記錄 `Agora-Preexisting-Failures` 與 `Agora-Approval` trailer。
基準結果快取包含 base SHA、凍結指令、失敗 ID 集合與依賴檔指紋，分派重跑不使用快取；`status`、`watch`／hook 與進度檔會列出分類及可用核准指令，絕不自動核准。

開發測試若目前 Python 沒有 pytest，可用環境變數 `AGORA_TEST_PYTEST_SITE` 指向相容 Python 的既有 `site-packages`（不含外部 editable 專案），再執行 `agora check`；測試僅讓暫存 venv 引用現成依賴，不會安裝套件。沒有可用 pytest 時會明確跳過兩項 pytest 整合測試，不能將跳過當成 pytest 實測通過。

若停止、暫停或驗證失敗後需要繼續修改（而非直接收尾），主持方可在主工作區執行
`agora assign <討論串> --resume <分派ID> --from <你> [--allow 新增路徑 --reason 理由] [--to <AI>] [--file／--message 補充說明]`：
- 沿用原 branch、worktree、base SHA、凍結的 check 指令與模型等級設定，不重跑 `worktree.prepare()`，也不重複計入自動派工件數；若原分派凍結設定完全沒有 `check_framework`（而主工作區已設定），或凍結設定沒有 `target_format`（而主工作區設定有），續跑前驗證通過後會帶入主工作區的 `check_framework`（凍結設定已完整時沿用原值）；
- 前置檢查與 `finalize` 共用：原接手與收尾程序必須已結束、worktree 存在、manifest 一致；**已提交（committed）的分派不可 resume**，須改開新分派；
- 若分派環境建立或驗證失敗，`status` 會建議用 `assign --resume`。續跑會鎖住分派環境、確認 `.venv` 是該 worktree 內的實體目錄，再刪除殘留環境、重建及驗證。若鎖衝突或目錄被程序占用，會回報失敗。續跑前請先結束手動啟動、仍在使用該 `.venv` 的程序。
- 擴大範圍（`--allow`）**必須加 `--reason`**（同樣經機密規則預檢），併入 `allowed_paths` 並記入 manifest `scope_extensions`，同時使舊 `check_result`／`checked_tree` 失效、`commit_status` 回到 `pending`；
- 若 `stop_requested` 為 true，確認舊程序結束後才解除並記入 manifest `stop_clearances`（`by: resume`），續跑期間新的 `recall` 照常生效；
- 預設續跑同一方並續接原對話（`CONTINUE_PROMPT`）；`--to` 改派他方時開新對話並附原工作單與 `progress.md` 路徑；補充說明會附進提示並記入 `progress.md`；
- 接手方因範圍不足暫停時，可在進度檔以獨立一行 `需要範圍：a.py, tests/b.py` 列出需要的路徑；`agora status`（與失敗訊息）讀到時會提示可用的 `assign --resume … --allow …` 指令（不自動核准）。

- 剛 `assign` 的工作在背景程序記下 PID 前（狀態 `starting` 未滿 60 秒）一律視為進行中，`status`、`activity` 與其他同時執行的指令不會把它判成中斷。
  assign 必須先寫入狀態再啟動背景程序（背景程序一啟動就讀取它），所以用這段緩衝，而不是先啟動再寫入。
- `recall` 依當時狀態說明多久會停：等待額度時約 1 分鐘內（每分鐘檢查一次）；正在執行某一輪時，要等這一輪結束（會顯示第幾輪、已執行多久）。
  可用 `agora recall <討論串> --wait 540` 等到真的停止。停止或完成時 exit code 0，以其他狀態結束為 1，逾時為 2。
- **驗證排隊與不要中斷**：`agora check` 跨分派依控制根目錄 `.agora/config.json` 的 `check_concurrency`（預設 1）排隊，支援兩級優先序 `normal`（預設）與 `urgent`（急件）：升格順序為 `(urgent 優先, seq 遞增)`，同級維持 FIFO，只重排等待者，不中斷執行中批次、不做 aging。排隊訊息與 `activity` 會標示「急件」。排隊或執行中不要中斷，也不要因為耗時久就改判失敗。
  - **單機重負載准入（machine admission）**：完整驗證（`agora check`、收尾、整合驗證、`agora check --task`）在取得專案槽之後、實際執行驗證指令前，會再向本機共用目錄（Windows 預設 `C:\ProgramData\agora\machine\heavy.lock`，macOS／Linux 為 `/tmp/agora/machine/heavy.lock`，可用 `AGORA_MACHINE_LOCK_PATH` 覆寫）取得單機獨占准入，並將執行逾時自取得准入後起算；`agora test` 局部測試不納入。排隊上限可由 `.agora/config.json` 的 `machine_queue_timeout_seconds` 設定（預設 14400 秒／4 小時，0 表示不限）；外部工具或壓測可經 `agora machine run --source <來源> -- <命令…>` 共用同一准入（設 `AGORA_MACHINE_ADMISSION` 支援同機同程序樹巢狀沿用），`agora machine status` 與 `agora activity` 會顯示持有者與排隊者。
  - **主持方限定優先序**：`assign`（含 `--resume`）、`finalize`、`merge` 可加 `--priority {normal,urgent} --priority-reason "<理由>"`（`urgent` 理由必填，不共用既有 `--reason`）；已排隊項目可用 `agora check-priority <討論串> [--dispatch-id <分派ID>] {normal,urgent} --priority-reason "<理由>"` 原地調整排隊順序與分派紀錄（之後的收尾與重跑沿用）。分派環境（`AGORA_DISPATCH_MANIFEST`／`AGORA_DISPATCH_ID`／`AGORA_WORKTREE`）或 `AGORA_INVOKED=1` 一律拒絕。基準重跑繼承所屬收尾的優先序；`merge` 預設繼承分派優先序，可用 `--priority` 覆寫。優先序紀錄為 `check_priority={level, reason, by, time}` 並寫入 `progress.md`。
  - **中止／逾時狀態與恢復**：完整驗證明顯異常時，主持方可執行 `agora recall <討論串> --abort-check`。排隊中的驗證會退出，執行中的驗證會自行結束程序樹，確認退出後釋放槽位。中止要求僅適用於當下的批次。主持方中止後的終態為 `check_aborted`、驗證逾時為 `check_timeout`（皆不起草問題回報，成果保留，`status`／`activity`／`watch` 顯示「驗證已由主持方中止（成果保留）」／「驗證逾時（上限 N 秒，成果保留）」並附恢復指令，且於 relay 寫入 `recovery_command`）。恢復指令依階段：完整驗證用 `agora finalize "<討論串>" --dispatch-id <分派ID>`；`merge` 整合驗證中止用 `agora merge "<討論串>" --dispatch-id <分派ID>`；基準重跑中止則維持 `check_failed` 並標示「基準比對未完成」，不覆蓋為主驗證中止。
- **驗證期間防自動睡眠**。控制根目錄的 `.agora/config.json` 中，`prevent_sleep_during_check` 預設為 `true`。Windows 執行完整驗證指令期間會阻止系統因閒置而自動睡眠，指令結束後恢復原本的執行狀態。排隊、手動睡眠與關機均不受影響。設為 `false` 可停用，Linux 和 macOS 不會呼叫電源 API。
- **可靠脫鉤啟動**。供背景 worker 使用的 `agoralib.detach.launch` 在 Windows 先嘗試脫離 Job，啟動遭拒或中介程序仍在 Job 內時由本機 WMI 隱藏視窗啟動。Linux 和 macOS 建立新工作階段並忽略 `SIGHUP`。worker 在開始工作前呼叫 `agoralib.detach.accept`，呼叫端核對 worker 的 PID 和建立時間，並確認它不在呼叫端的 Windows Job 內，才回報受理。啟動、核對或接手失敗時會顯示原因並提示改從一般終端機重試。這是 #50 後續將接入 `finalize` 與 `merge` 的共用元件。
- `agora status <討論串>` 顯示完整驗證已執行的時間。有同一工作區、同類驗證的成功紀錄時，會顯示最近五次以內的耗時中位數。
- **步驟耗時與偏慢標示**：`agora timeline <討論串> [--dispatch-id <ID>] [--json]` 唯讀彙整既有紀錄（`environment.log`、`work_log.jsonl`、`test-last.json`、`check-*.json`、`integration-check-*.json`、`manifest.json`），列出環境準備、AI 各輪、局部測試、收尾完整驗證（排隊與執行分開）、基準重跑、整合驗證（依 `batch_id` 去重）與人工等待（「等待人」，不計入偏慢判定）。比對同專案、同類型、同驗證指令在本次之前的最近 5 筆成功紀錄中位數，執行時間超過 1.5 倍且多出至少 60 秒標「偏慢」（不足 5 筆顯示「基準不足」；門檻可在 `.agora/config.json` 的 `slow_thresholds` 調整）；排隊超過 5 分鐘且佔該次驗證總時間 40% 以上標「排隊過久」；逾時與重跑 2 次以上獨立標示；缺檔或壞檔降級為「未知」。`agora activity` 會顯示驗證順位、已等候時間與「【偏慢】」；`agora watch` 與 hook 結案摘要會附上一行最慢步驟與偏慢／異常摘要。
- **隔離分派內禁止接手方自跑完整 `agora check`**：隔離分派的接手方在 worktree 內呼叫完整 `agora check` 時不會排隊等候，而是立即以結束碼 2 結束並在 `progress.md` 留下一行紀錄，提示改用 `agora test` 做局部驗證，或寫好 `commit-message.md` 後宣告完成交由 Agora 收尾執行；`agora test` 撞 300 秒上限時也會提示縮小 `test-targets.txt` 或宣告完成交由收尾驗證。Agora 收尾驗證（`finalize`／`run_task_check`）、整合驗證（`merge`）、主持方 `agora check --task` 與非隔離分派的 `agora check` 照常執行。
- 不提供強制中止（`--now`）：每一輪結束時，Agora 會還原接手方改動的 hook、自動執行的設定與 `.agora/config.json`（見[權限與安全](#權限與安全)）。
  中途終止會跳過這一步，等於讓接手方繞過指令白名單；被中斷的 CLI 對話狀態也無法預期。
  真的必須立刻停止時，從工作管理員結束接手程序，再用 `agora changes <id>` 與 `git status` 檢查工作區，並手動確認 `.claude/`、`.agents/`、`.codex/`、git hooks 沒有被改動。

## 背景通知與回報機制（watch 與 hook 補報）

### 情境與現況缺口

當使用者只在單一對話視窗（例如 Claude Code、Antigravity 或 Codex）交代任務時，Agora 會依勾選與自動派工比例分派給各 AI 在背景獨立 worktree 中平行執行；任務完成後必須回報到該對話視窗。

然而現況存在缺口：
- **CLI 沙箱與對話架構限制**：接手 CLI 在獨立背景行程執行，無法主動跨行程推訊息進其他 AI 的對話視窗，對話視窗無法憑空冒出未請求的訊息。
- **單一等待盲點**：對話 AI 若只使用 `agora wait <id>` 或 `agora status <id> --wait` 等待自己特定的一條任務，其他並行結束的背景任務（例如同時派給 Antigravity 與 Codex 時，對話端只等 Antigravity，Codex 提早或稍後結束便無人知曉）將遺漏通知。

為解決此問題，Agora 提供「主要機制（`agora watch`）＋ 保險機制（hook 補報）」的雙軌回報架構。

### 主要機制：`agora watch`

`agora watch [--timeout 秒數]` 負責監控此工作區所有進行中的分派與背景討論：

- **任一結束即返回**：等到工作區內任何一個進行中的分派或討論結束，立即返回（exit code 0）。輸出列出結束的討論串／分派項目、主題、執行狀態（`done`、`failed`、`stopped` 等）、branch、commit 結果、錯誤（若有）與建議下一步；詳細進度請讀取 `progress.md`。
- **防漏與避免重複回報**：已結束但尚未回報過的項目也會一併列出（以 `.agora/` 目錄上記錄的「已回報」清單比對，避免重複回報）。
- **立即返回條件**：若當前工作區既沒有進行中的任務，也沒有未回報的項目，`agora watch` 立即返回並顯示說明。
- **逾時支援**：支援 `--timeout <秒數>`，超過時間仍無任何項目結束時返回 exit code 2；背景工作繼續。`--timeout 0` 只檢查一次。
- **三家 Skills 運作慣例**：同時有分派或背景討論時，對話 AI 一律用 `run_in_background`（或該 CLI 的等效背景執行機制）執行 `agora watch`。收到任一任務結束的通知後，立即向使用者主動回報結論、變更成果與下一步；若工作區仍有其餘未結束的分派或討論，則對剩下的項目繼續啟動 `agora watch` 監控。

### 保險機制：hook 補報

若 CLI 沒有背景通知能力、或背景監聽因視窗操作等原因未及時處理，hook 補報提供雙重保險：

- **支援的 Hook 事件**：
  - **Claude Code**：`UserPromptSubmit`、`PostToolUse`（僅在偵測到有新結束項目時注入）。
  - **Codex**：`UserPromptSubmit`。
  - **Antigravity**：`PreInvocation`。
- **注入內容**：檢查工作區「上次回報後已結束的分派／討論」，在提示或工具回應前附上一行簡明摘要（包含分派 ID、工作主題、狀態與結果），並將該項目標記為已回報。
- **排除接手方**：被 Agora 呼叫的 CLI（帶有環境變數 `AGORA_INVOKED=1`）不附帶補報，避免接手執行工作時被非關訊息干擾。
- **互動時補報**：CLI 沒有背景通知能力時，對話 AI 依據 hook 注入的補報摘要，在下一次使用者互動時主動向使用者回報進度。

### 設計限制與主要機制＋保險架構

各大 AI CLI 均為對話模型驅動，外部程序無法強制向使用者的對話終端非同步寫入文字（不能讓對話視窗憑空冒出訊息）。因此：
1. **主要機制**：對話 AI 在發起分派或討論後，由自身主動掛載 `run_in_background agora watch`，由 CLI 自身的背景回呼或完成喚醒來觸發對話輸出。
2. **保險機制**：若未能及時透過背景喚醒，則在使用者下一輪輸入或下一個工具調用（`UserPromptSubmit` / `PostToolUse` / `PreInvocation`）時，透過 hook 自動注入已結束任務的摘要，提醒 AI 主動回報。

`watch` 與 hook 共用工作區的已回報紀錄，避免重複輸出。紀錄在輸出成功後更新，表示結果已交給呼叫端；對話 AI 仍須讀取結果並向使用者回報，這份紀錄不代表使用者已讀。`agora watch`、`activity`、`status` 與 hook 補報同時追蹤進行中的 `merge` 背景 worker 與整合驗證（以作業 ID 去重，結束時只回報一次）。

## 總結與依總結分派

- `summarize` 請指定的一方開**新的對話**、讀**完整逐字稿**（不只未讀訊息），依固定格式輸出：共識、採納與放棄的意見、保留的異議、互評發現的盲點、`## 工作單`（範圍、步驟、驗收條件）。
  取捨依論點與證據的品質，不是依人數：少數意見理由較充分時會被採納並說明原因。
  結果存成討論串的 `summary.md`，也記進逐字稿。總結方由使用者指定；它額度不足時會提示改用誰，不自動換人。
- `assign --from-summary` 只取 `## 工作單` 段落當工作單；找不到或是空的就拒絕分派。
- 總結時記下訊息數與工作單提到的檔案雜湊；之後又有新訊息或檔案變了，會提示總結可能已過期，要加 `--yes` 才分派。這只用來偵測變動，不代表誰改了什麼。

## 參與的 AI 與模型

設定存在工作區的 `.agora/config.json`（`parties` 區段），沒設定的 AI 視為參與、模型與推理強度沿用各 CLI 的預設：

- 勾選（啟用）表示同意該 AI 參與接下來的討論與分派；未參與的 AI 不會被請求回覆、不會被挑為接手方，額度 hook 也只在參與的 AI 之間提醒交接。
- 設定改了，既有討論串下一次呼叫就生效：取消勾選的 AI 不再被請求回覆；之後才勾選的 AI 在下一次輪到時加入（`auto` 進行中也會在下一輪加入），第一次發言前會收到說明與完整討論內容。
  用 `new --parties` 指定參與者的討論串固定為那幾個，不自動加入；已在背景進行的分派工作不會換接手方。
- 模型優先順序：討論串建立時的 `--model` / `--effort` ＞ 專案設定 ＞ CLI 預設。
- `install` 不論勾選與否都安裝三方的 skills、hook 與權限。`agora install --status` 檢查此專案缺少或過期的項目（只有 `.agora/config.json` 不算安裝；在面板調整設定就會建立它）。
- 在 git 專案裡，`install` 會把 Agora 建立的資料夾與檔案（`.agora/`、skills、`.claude/settings.local.json`，以及由它新建的 `.agents/hooks.json`、`.codex/hooks.json`）寫進 `.git/info/exclude` 的 Agora 區段，不改 `.gitignore`，避免被 commit。已被 git 追蹤的檔案排除無效，install 會列出來，可用 `git rm -r --cached <路徑>` 取消追蹤。

### 依勾選分工

勾選的 AI 就是處理使用者訊息的 AI，使用者不需要在對話框說「跟其他 AI 討論」之類的提示詞。
每則使用者訊息由 hook 附上「【Agora 勾選】」指示（Claude 的 UserPromptSubmit、Antigravity 的 PreInvocation、Codex 的 UserPromptSubmit），
指示開頭寫出身分（「你是 Codex，Agora 指令用 --from codex」；Antigravity 與 Codex 共用同一份 skill，身分不能從勾選了誰推定），對話框所在的 AI 依指示與 agora skill 處理：

| 勾選 | 對話框所在的 AI 怎麼做 |
|---|---|
| 只有自己 | 直接自己處理，不用 Agora |
| 只有另一個 AI | 只轉達：要改檔的工作用 `assign` 交給它，問題用 `send --to` 問它；完成後審查並呈現結果，不自己做 |
| 兩個以上，包含自己 | 透過 Agora 一起討論並完成（決策題用中立開場、`send --blind` 獨立作答，再互評） |
| 兩個以上，不含自己 | 只當主持人：中立開場、`send --blind`、互評、`auto` 讓它們討論，`summarize` 後 `assign --from-summary` 給它們；不提意見、不改程式碼 |

- 例外：使用者在訊息中明確指定由誰處理時照指定；延續進行中的討論串或分派（回覆、確認、查看結果、停止）時沿用該討論串。
- 被 Agora 呼叫的回覆（`AGORA_INVOKED=1`）與斜線指令（例如 `/code-review`）不附指示；不是 Agora 專案（找不到 `.agora/`）時也不附。
- Codex 的專案 hook（`.codex/hooks.json`）要先在 Codex 裡信任才會執行；信任前共用 skill 要求它先執行 `agora route --me codex` 取得指示。
- 勾選存在 `.agora/config.json`，也就是每個 VSCode 視窗（工作區）各自的設定。

### 獨立作答與互評

`send --blind` 讓每一方只讀到這則訊息為止：同一輪先回覆者的答案不會轉給後回覆的人，避免被先發言的人帶著走（或被開場的立場錨定）；
它們的 `seen` 停在這則訊息，所以下一則訊息（通常是互評）時會一次看到其他人的答案。只請一方回覆時沒有作用。
skills 建議的流程：決策、設計、取捨類問題用中立開場（不寫自己的立場）→ `--blind` 各自作答 → 互評（最強的方案、最大的盲點、大家都漏了什麼）→ 討論 → `summarize`。
查 bug、驗證事實類問題照舊：開場附上查證結果與立場，一般 `send`。VSCode 的「發言」也可以選「所有 AI 各自獨立作答」。

### 內建子代理

三個 AI 都有自己的內建子代理。`subagents`（預設關閉，評估中）決定被 Agora 呼叫時能不能使用：

| AI | 內建子代理 | 不允許時 |
|---|---|---|
| Claude Code | `Task`（general-purpose、Explore、Plan 等） | `--disallowedTools Task`，工具直接移除 |
| Antigravity | `invoke_subagent`、`define_subagent`、`manage_subagents`、`browser_subagent` | `install` 裝在 `.agents/hooks.json` 的 PreToolUse hook 擋下（只看 Agora 傳的環境變數，你自己開的 Antigravity 不受影響）；被擋時它會改用自己的工具完成 |
| Codex | `spawn_agent` 等 | 目前版本無法強制關閉（關掉 `multi_agent` 功能後仍可使用），只在提示中要求不要使用；若仍使用，逐字稿的附註會標記 |

- 評估階段：預設關閉以評估各 AI 內建子代理在背景自主工作時的穩定性、可觀察性與額度消耗，避免難以追蹤的子呼叫；面板勾選文字標記為「允許使用內建子代理（預設關閉，評估中）」。
- **並行指引**：子代理預設關閉；僅在顯式 `assign --subagents on` 時，才在分派說明中加入「能獨立進行的子工作（大量搜尋、讀檔、互不重疊的修改）用子代理並行，小工作自己做」。寫入子工作分配互不重疊的檔案，由父代理負責整合驗證。
- **子代理在同一 worktree 執行（非強制隔離）**：文件與系統提示明確說明，**子代理在父任務的同一 worktree 內執行，這不是強制隔離**，也不保證子代理各有獨立 worktree 或權限隔離。

### 等級設定與模型選擇

工作分派支援依任務難度指定等級（`assign --tier light|standard|heavy`；沒指定時用 standard，但不覆蓋討論串明確指定的模型；`--model` 與 `--tier` 不能同用，延續 `--session` 時三者都不能指定），各 AI 可針對各等級指定最適模型與推理強度：

- **等級選擇準則**：
  - `light`（輕量）：改動範圍極小、單檔或局部修復、單純配置調整、有現成完整測試可直接驗證。
  - `standard`（標準，預設／不確定時推薦）：一般功能改動、跨少數檔案（2~5 檔）、可依既有模式循序修改與驗證。
  - `heavy`（重度）：涉及架構設計、核心安全性、跨多檔案重構（5 檔以上）、複雜除錯或缺乏測試保護。
- **設定指令**：
  ```bash
  agora parties --tier codex.heavy=gpt-5 --tier claude.light=haiku:low   # 各等級模型（default 恢復沿用目前模型）
  ```
- **VSCode 面板**：每個 AI 卡片提供可收合的「討論時用的模型」（模型與思考深度，對應 `--effort`）與「接手工作時用的模型」（對應 `assign --tier` 的輕量／標準／重度三列，未設定時沿用討論設定）。

### 怎麼看用的是哪個模型

AI 回覆時使用的模型依三種情況決定與記錄：

1. **對話框本身**：你在各 AI 原生對話框（Claude Code / Antigravity / Codex）直接發言時，由各對話框自身的介面或設定決定。
2. **Agora 討論**（`send`、`reply`、`auto`）：依討論串建立時指定的 `--model` 或專案設定（`agora parties`）向 CLI 請求；各輪回覆時若 CLI 回報了實際模型，會記錄在該則訊息。
3. **工作分派**（`assign`、`work`）：依指定等級（`--tier`）對應設定或 `--model` 在分派時凍結請求模型與等級；接手方每輪執行時獨立記錄該輪 CLI 回報的實際模型。

#### 標示規則

模型標示規則（`model_label(requested, reported)`，空字串視為 None）：

| 請求模型（requested） | 回報模型（reported） | 顯示結果 | 說明 |
|---|---|---|---|
| `"opus"` | `"opus"` | `模型 opus` | 請求與回報完全一致 |
| `None` | `"gpt-6-astra"` | `模型 gpt-6-astra（CLI 預設）` | 未指定請求模型，CLI 回報了預設模型 |
| `"opus"` | `"claude-opus-5-5"` | `請求 opus → 回報 claude-opus-5-5` | 請求別名或系列，CLI 回報了具體版本 |
| `"gemini-4-argon-high"` | `None` | `請求 gemini-4-argon-high（實際模型未回報）` | 有指定請求模型，但 CLI 未回報實際模型 |
| `None` | `None` | `CLI 預設（實際模型未回報）` | 未指定請求模型，且 CLI 未回報 |
| `""` | `""` | `CLI 預設（實際模型未回報）` | 空字串視同 None |

> 推理強度與等級不放進此字串，另外標示。等級顯示名稱：`light`＝輕量、`standard`＝標準、`heavy`＝重度；未指定或未套用任何等級時顯示「未指定」。

#### 在哪裡看

- **逐字稿標題（`transcript.md`）**：每則訊息的次標題會附帶模型標示、本輪實測耗時與 token／費用資訊（例如 `_(模型 opus, 推理強度 high, 12s, $0.050)_` 或 `_(請求 gemini-4-argon-high（實際模型未回報）, 48s, 對話累積 98531 tokens)_`）。
  - **耗時口徑**：三方（Claude Code、Codex、Antigravity）一律採用 Agora 以 `time.monotonic()` 實測的本輪 CLI 子程序 wall time；provider 回傳的原始耗時僅保留於呼叫統計（`provider_duration_seconds`）供診斷，不再作為本輪耗時。
  - **Token 口徑**：依 CLI 證據區分為單輪（`per_call`）、累積（`cumulative`）或未知（`unknown`），不以跨輪相減推算本輪。單輪照原本格式顯示；Antigravity 接續既有對話時標為「對話累積 N tokens」（新對話第一輪視為單輪）；無法判定時標為「本輪 token 未知」。
- **`agora status`**：終端顯示接手方等級、最近一輪的模型標示與推理強度；`--json` 與 `agora activity --json` 包含 `tier`、`tier_requested`、`model`、`effort`、`model_source`、`last_model_reported`。
- **VSCode 面板與狀態列**：面板中的卡片與分派項目提供 tooltip 提示目前等級、請求與回報模型；VSCode 狀態列也會在滑鼠懸停時顯示詳細模型資訊。


### 自動派工比例與依比例輪流

`share`（預設 1）：
- **`share > 0`**：自動派工**件數的權重**（固定合格集合下例如 5:10，每 3 次成功自動派工約分配 1:2）。這是派工件數的加權比例，**不保證 token 消耗比例**（各任務長度與模型 token 消耗不同）。面板與 `agora parties` 顯示「目標 x% · 近 7 天自動派工 y%」（以 `usage.dispatch_auto` 統計實際件數比例）。
- **`share = 0`（零權重角色）**：不自動分派給它。被勾選且分配比例為 0 的 AI，角色限制統一為：
  > 「你的分配比例是 0：只負責討論、主持、交接與審查，不自己實作（也不透過子代理代做）；需要動手時寫工作單分派（預設不寫 --to）。要讓你實作，須由使用者明確指定。」

`assign` 沒指定 `--to` 時，交由 Agora 自動挑選接手方：

- **依比例輪流派工（加權輪詢）**：採用平滑加權輪詢（Smooth Weighted Round-Robin），在合格候選者中依設定的比例輪流分派，取代早期的剩餘額度最高者優先。
- **額度僅作為資格篩選**：候選 AI 該等級額度充足且未被標記無法使用（blocked）才具備候選資格；額度高低不影響輪流順序。沒有合格接手方時，Agora 會回報各方的資格並退出，不等待重置，不由主持人自行實作，也不降級。
- **等級不足回報（【需要升級】）**：接手方在執行期間若評估當前等級模型無法勝任，會在進度檔寫明理由，回覆最後一行寫「【需要升級】」（Agora 會把狀態設為 `needs_upgrade`）；分派方看到後以較高等級重新分派（開啟新 session）。
- **明確指定接手方（`--to <AI>`）**：明確指定時不受比例與輪流限制，但接手方仍須符合額度資格；預設不寫 `--to`，只有特定理由（例如使用者明確指定或專長要求）才寫 `--to`，且必須以 `--reason "<理由>"` 記錄原因；若指定的接手方分配比例為 0，另需加上 `--user-override` 記錄使用者明確指定。

### 近 7 天用量顯示與觀測限制

VSCode 面板各 AI 卡片底端與 `agora parties --json`（頂層 `usage` 欄位）提供最近 7 天的用量統計：

- **已觀測 Tokens**：最近 7 天確認為單輪口徑（`token_scope="per_call"`）之呼叫的 tokens 總計；`cumulative`（例如 Antigravity 接續對話回報的整段對話累積值）與 `unknown` 口徑不納入 `tokens_7d` 以免重複加總或灌大總數，並於 `agora parties --json` 透過 `calls_cumulative_tokens`、`calls_unknown_scope` 與 `calls_missing_tokens` 標示（終端摘要會附註「另有 N 次呼叫缺資料」）。
- **接手輪數與分派**：最近 7 天跑完的接手輪數（rounds），並列出自動分派（auto）與指定分派（explicit）的次數。面板以 `dispatch_auto` 計算近 7 天實際派工件數比例。
- **子代理**：最近 7 天啟動子代理的次數，以及未觀測到狀態的次數。
- **觀測範圍與限制**：
  - **件數比例 vs Token 比例**：自動派工比例調控的是「自動派工件數」，但各工作單難度、改檔範圍、重試輪數及對話上下文長度差異甚大，實際 token 消耗可能與件數比例不一致，因此觀測到的 tokens 僅作為參考。
  - **資料完整性**：若 CLI 未提供單輪 token 回報、僅回報對話累積值（`cumulative`）、口徑未知（`unknown`）或遇中斷，`tokens_7d` 僅統計可確認的單輪部分，並清楚標註排除與缺漏的呼叫數。

| AI | 模型清單來源 | 推理強度 |
|---|---|---|
| Claude Code | 官方別名 fable / opus / sonnet / haiku（也可輸入完整模型名稱） | `--effort` |
| Antigravity | `agy models` | 已包含在模型名稱（例如 `gemini-3.1-pro-high`） |
| Codex | `~/.codex/models_cache.json`（沒有時用 `codex debug models`） | `model_reasoning_effort`，依模型支援的等級 |

## 額度

| AI | 來源 | 數字代表什麼 |
|---|---|---|
| Claude Code | 用 Haiku 發一個極短請求，讀回應的 `rate_limit_event`；Agora 呼叫 Claude 時也順便更新 | 訂閱的 **5 小時**與 **7 天**使用視窗，顯示比較緊的那個 |
| Antigravity | 向執行中的 agy hub / language server（本機 loopback）呼叫 `GetUserStatus`，同 Quota Deck | 各模型的 `quotaInfo.remainingFraction` 與重置時間，依額度池（Gemini、Claude）取最低的；週期由 Antigravity 決定 |
| Codex | 讀 `~/.codex/sessions/**/rollout-*.jsonl` 最後一筆 `rate_limits`，不需額外請求 | ChatGPT 方案的 `primary`／`secondary` 速率視窗（通常是 **5 小時**與 **7 天**），顯示比較緊的那個 |

- 這些都是**速率或週期額度**，用完會在重置時間恢復。**Codex 的 workspace credits 查不到**（它不在 `rate_limits` 裡）：credits 用完時額度仍可能顯示還有剩，只有實際呼叫失敗才知道。
- Codex 的數字只在它執行過之後才會更新（讀它自己的紀錄）；很久沒用就會停在舊值。額度資料超過 2 小時（`AGORA_QUOTA_STALE`）沒更新時，顯示會改成「N 小時前，可能過期」。
- 呼叫失敗的錯誤分兩類：
  - **會自己恢復**的速率或週期額度（rate limit、429、usage limit、resets at…）：接手方等到重置時間再繼續；查不到重置時間時每 15 分鐘（`AGORA_QUOTA_BACKOFF`）重試，最多 4 次（`AGORA_QUOTA_RETRIES`），之後判定失敗。
  - **需要人處理**的帳務或權限問題（out of credits、billing、payment、insufficient_quota、subscription、workspace owner…）：不等待也不重試。接手立刻停在 `blocked`，原始錯誤記在 `error`，進度檔、逐字稿、`status`、`activity` 都顯示「需要人工處理」。
    同時把這一方標記為**無法使用**（`~/.agora/blocked.json`）：`agora quota`、hook、VSCode 都改顯示「Codex：無法使用（workspace 沒有 credits，07:04 偵測）」，自動分派與交接提醒也會跳過它。
    標記在下一次成功呼叫它時自動清除，也可以處理好後用 `agora quota --unblock codex` 手動清除。

快取在 `~/.agora/`。`agoralib/quota_hook.py` 是給 Claude Code（UserPromptSubmit、PostToolUse）與 Antigravity（PreInvocation）用的 hook：每次附上參與中 AI 的額度，自己低於 5% 時提醒把工作交給額度最多的一方。

### Antigravity 呼叫疑難排解

`authentication failed or timed out` 表示驗證失敗，單憑此訊息無法判定是缺少憑證或驗證逾時。在一般終端執行 `agy` 重新登入，再用 `agora quota --unblock antigravity` 解除 auth 標記；解除前 send／assign 不會再次呼叫它。成功呼叫會清除標記。Agora 不會在每次 send 前額外送出線上探測。

必要連線的 DNS／拒絕／連線逾時會分類為 network；agy 的 print timeout（`AGY_ERROR` 的 `print_timeout`／`DEADLINE_EXCEEDED` 或 `print timeout` 訊息）會分類為 `timeout`（討論模式預設逾時為 600 秒，可用 `AGORA_TIMEOUT` 調整；若有部分輸出，診斷只記長度與截斷標記）；輸入超過模型上限（例如 `input token count exceeds the maximum`、`prompt is too long`、`context_length_exceeded`）會分類為 `context_limit`（歸入本機記錄，不自動起草 issue，討論與工作模式皆零重試；請縮小範圍、大檔／PDF 指定頁碼或搜尋定位後開新對話再試，勿接續同一 session 重送）；證據不足則標「原因未明」。`Failed to shutdown telemetry client` 僅作附註，不會單獨判為 network，也不會蓋掉 auth 失敗。失敗診斷追加到該次討論／工作的 `progress.md`，包含快取的 agy 版本、exit code（無法取得時為 null）、error 與遮蔽敏感內容後的 stderr 摘要。工具被拒時另保留原始 `denied_actions` 結構、cwd、`--add-dir`／`--mode`；由最後一次同名工具配出的路徑會明確標示「推定目標」。

### Codex 沙箱內呼叫其他 AI 沒有回應

已實測的首要原因是 Windows Codex 網路受限沙箱：實際 token 使用者為 `CodexSandboxOffline`（即使 USERNAME／USERPROFILE 仍是原使用者），或 `CODEX_SANDBOX_NETWORK_DISABLED=1`。相關防火牆規則 `codex_sandbox_offline_block_outbound`／`loopback_tcp`／`loopback_udp` 封鎖對外與 loopback，可能讓 agy 等待驗證 60 秒後逾時。尚未證實所有歷史逾時皆由此造成，也未證實憑證不可讀。

Agora 在建立訊息、背景 job 或派工 worktree 前立即回報 sandbox 錯誤，不啟動其他 AI CLI，也不改動共用 `blocked.json`。quota 略過線上探測、保留快取讀取；check、build、status、list 等本機操作照常。`CodexSandboxOnline` 身分本身不會被攔截；若實際呼叫仍發生 auth 失敗，保留原始分類與 stderr 摘要、附註「可能與沙箱有關（未證實）」，不寫全域封鎖。

模型清單可讀取既有快取（含過期資料）；`models --refresh` 或無快取時會拒絕線上查詢。`prune --yes` 若需呼叫 `codex delete`，也會在刪除任何討論串前拒絕；只列出候選或使用 `--keep-sessions` 不受此限制。

請讓 Codex 以 `sandbox_permissions="require_escalated"` 或等效核准在沙箱外執行該 agora 指令；`approval_policy=never` 無法提權時，改由 Claude Code、一般終端或 VSCode 面板發起，不要重試。若先前對話曾取消某個 AI，而 Codex 審查器（`auto_review`）未承認當前 turn hook 注入的【Agora 勾選】並拒絕提權時，不要重試或繞過；請使用者在對話中明確確認重新加入該 AI，或改由 Claude Code、VSCode 面板或一般終端發起。安裝不會預設加入 Codex `prefix_rule` 放行；若自行在 `~/.codex/rules` 加規則，須了解符合規則的 agora 指令將免提示在沙箱外執行，包含可能建立派工及啟動其他 AI 的指令。

## 清理

討論串與各 CLI 的對話紀錄不會自動刪除。`prune` 預設只列出，加 `--yes` 才刪除。
一個討論串要**同時符合**以下條件才會被清理（`--thread <id>` 指定時不看天數，其餘照樣檢查）：

- 超過 `--days` 天（預設 30）沒有任何活動
- 沒有標記保留（`keep`）
- 沒有分派工作，或分派的工作已完成（隔離分派須已合併並已清理）；暫停、失敗、等待中、尚未合併清理的都保留
- 目前沒有人在使用

另提供 `agora prune --merged [--thread <id>] [--delete-branch] [--yes]`。分派須有 `committed` 紀錄，且記錄的提交 SHA 已是合併目標的祖先。已結案（`done`）且明確記錄為 `no_changes` 的分派，若仍停在基準 SHA，也可以清理。預覽會列出候選及保留原因，加 `--yes` 才開始清理。預設保留分支，加 `--delete-branch` 才以 `git branch -d` 刪分支。

可清理的未追蹤產物包括 `.venv`、`*.egg-info/`、`.pytest_cache/`、`.mypy_cache/`、`.ruff_cache/`、`__pycache__/`、`*.pyc` 與 manifest 記錄的 `build_outputs`。未知檔案和未提交的已追蹤變更會阻擋清理，討論串與控制紀錄會保留。

刪除討論串時，會一併刪除 Agora 為它在各 CLI 開的對話紀錄（`--keep-sessions` 可保留）；使用者用 `--session` 帶進來的對話不會刪：

| AI | 刪除方式 |
|---|---|
| Codex | 官方指令 `codex delete --force <id>` |
| Claude Code | `~/.claude/projects/*/<id>.jsonl`（Claude Code 本身也會在 30 天後自動清理） |
| Antigravity | `~/.gemini/antigravity-cli` 下該對話的檔案與索引；對話正在使用時略過 |

## 權限與安全

| | 討論 | 接手工作 |
|---|---|---|
| Claude Code | 禁用 Edit/Write | `acceptEdits`；Bash 只允許 `agora.py quota/check/test/build` 與唯讀 git；不能改 `.agora/config.json` |
| Antigravity | 沒有寫檔權限 | `--mode accept-edits`（只能寫工作區）；指令依 `~/.gemini/antigravity-cli/settings.json` 的 `permissions.allow`（完整比對） |
| Codex | `-s read-only`（不受沙箱設定影響） | `-s workspace-write`（預設，`add_dirs` 的目錄另外可寫）；可用 `agora parties --sandbox codex=danger-full-access` 改為完整存取 |

- **Branch 與 Worktree 實體隔離**：
  - 分派時檢查來源 branch：若處於 detached HEAD 則停止分派；有未 commit 修改時予以提醒（新 worktree 從記錄的 HEAD/base SHA 建立，不會帶入來源未 commit 的修改）。記錄來源 branch 與 base SHA。
  - 每次新分派建立 `<ai>/<slug>-<7 碼分派 ID>` branch（前綴 `claude/`、`codex/`、`agy/`；slug 預設取討論串標題並保留中英數、其他轉 `-`、最多 30 字、空值用 `task`，可用 `assign --name` 覆寫；7 碼碰撞自動延長 ID 並經 `git check-ref-format --branch` 驗證；改派續跑不改名；舊分派 `agora/<完整 ID>` 原樣相容）與獨立 git worktree（位於 `.agora/worktrees/<完整分派 ID>`，同 AI 多任務各一份）；若同名資源已存在則停止，不覆蓋。
- **工作目錄與控制資料分離**：
  - 接手 CLI 的工作目錄設為對應 worktree，程式碼與建置輸出留在各自 worktree。
  - 控制資料（進度檔 `progress.md`、`control.json`、`.agora/` 設定）維持在主工作區，集中管理不分散。
  - 各 worktree 建立獨立 `.venv` 並安裝依賴，偵測 editable install 與 `PYTHONPATH` 是否指回主目錄，確認 `agora check` 載入的是該 worktree 的程式碼。
- **由 Agora 代為 Commit，並以 `agora merge` 受控合併與清理**：
  - 接手方的書面界線：只改工作單範圍、不自行 commit/push/merge、不碰 `.env`、不做影響外部系統的動作。
  - 隔離分派的接手方在成果可交付時先寫好 `commit-message.md`（任務目的、測試範圍），再宣告完成。Agora 核對分派、branch、檔案範圍後執行完整的 `agora check`，附上真實結果後代為 commit。接手方非必要不手動跑完整驗證。非隔離分派由接手方在宣告完成前執行 `agora check`，若設定了建置指令也要執行 `agora build`。
  - 分派與收尾不自動 push / merge；僅在使用者明確要求時，由主持方於主工作區執行 `agora merge <討論串> [--dispatch-id <ID>] [--keep | --delete-branch] [--background]`：
    - **背景 worker 執行模型**：呼叫端先做快速前置檢查（程序已停止、`commit_status=committed` 且分支 SHA 吻合、主工作區位於 `source_branch`、無未提交的已追蹤變更與進行中 Git 操作，以及依賴／pytest 預檢），把合併請求（作業 ID、分派 ID、目標分支與 SHA、來源 commit、優先序與選項）寫進 `merge_record.job` 後，透過 `agoralib.detach.launch` 啟動脫鉤背景 worker。worker 在呼叫 `agoralib.detach.accept()` 確認接手並重驗後，才取得鎖執行 `git merge --no-ff`（衝突即 `merge --abort` 並回報，不清理）、排隊執行一次 `agora check` 整合驗證、清理前重核目標分支與 Git 狀態、再清理 worktree／分支並寫回結果。
    - **預設等待與 `--background`**：命令列預設等待 worker 結束並沿用既有結束碼與輸出；加上 `--background` 則在 worker 確認接手後印出作業 ID、PID 與查詢方式並立即回傳 `0`。兩種模式下，即使呼叫端在中途被終止，worker 仍會繼續跑完並寫回結果，由 `agora watch`／hook 補報（以作業 ID 去重，結束時只回報一次）。
    - **啟動競態、中斷與恢復**：請求寫入後若超過 60 秒啟動寬限仍無存活 worker，即判定為 `interrupted`，遲到接手的 worker 會被拒絕且不動 Git。worker 存活判定一律比對 PID 與程序建立時間（讀不到建立時間或跨主機時判定為未知或已死，絕不判定為存活）；worker 中途中斷、逾時（`check_timeout`）或遭中止（`check_aborted`）時保留成果並寫入恢復指令 `agora merge "<討論串>" --dispatch-id <分派ID>`，不自動續跑。重跑恢復時會先比對 Git 與驗證紀錄：已合併則略過建立合併節點、只補跑未完成的驗證；已通過驗證則只補做清理。
    - **清理前重核**：整合驗證結束後清理前，worker 會重新核對目標分支 SHA、HEAD 與驗證批次；若排隊或驗證期間目標分支被移動，不執行清理也不回報成功，保留成果並明確提示重跑。驗證通過後預設只移除 worktree、保留分支（`--keep` 兩者都保留、`--delete-branch` 才於移除 worktree 後以 `git branch -d` 刪分支），僅自動刪除可重建產物，遇未知檔阻擋、遇 Windows 鎖定（EPERM）記為待重試可重試，控制紀錄含 SHA 完整保留。
  - 合併前會依主工作區的驗證指令檢查環境：除了驗證指令與 pytest，也會透過 `git merge-tree --write-tree` 預覽合併後的 `requirements.txt`、`requirements-dev.txt`、`requirements-test.txt` 與 `pyproject.toml`（`[project].dependencies` 及 `dev`／`test`／`tests` extras），以整合檢查實際使用的 Python 離線執行 `pip --isolated install --dry-run --no-index --no-deps --report -` 預檢專案依賴。若缺少依賴或 pytest，先依提示準備環境再合併；純標準庫 unittest 專案可直接使用 Agora 的 Python。若無法預檢（例如沒有 pip、pip 版本低於 22.2、報告解析失敗、git 不支援 `merge-tree --write-tree` 或自訂 `check` 未直接指定 Python 直譯器），會印出「未預檢依賴：原因」並照常合併。
  - 重複執行 merge 時，若該分派的整合驗證仍在排隊或執行，指令會回報批次與 PID，以 exit code `2` 結束。用 `agora status <討論串>` 查看進度。驗證已失敗、已中止，或確認本機登記的程序已退出後，再執行 merge 會重跑驗證。驗證已通過時，預設沿用結果。
  - 其他主機留下的批次，或程序身分無法確認時，merge 也會以 exit code `2` 結束。主持方可用 `agora merge <討論串> --force-recheck` 登記新批次並重跑。若舊批次可能仍在本機執行，可先用 `agora recall <討論串> --abort-check` 中止它。被接手的舊程序若在之後返回，會忽略自己的結果並以 exit code `2` 結束。
- **固定基準審查**：`agora changes` 與審查比對基準改為固定 `base SHA...branch`，避免基準漂移。
- **確認程序結束才可清理**：未 merge 的成果、branch 與 worktree 均妥善保留，停止或中斷時不會提前清理。
- hook 與會自動執行指令的設定（`.claude/settings*.json`、`.agents/hooks.json`、`.codex/config.toml`、`.codex/hooks.json`、`.vscode/tasks.json`、git hooks）改了等於繞過指令白名單：Claude 接手時直接禁止編輯 `.claude/`、`.agents/`、`.codex/`、`.git/` 與 `.vscode/tasks.json`；每輪結束時這些檔案被新增、修改或刪除都會還原，並記在逐字稿。
- `.agora/config.json` 的 `build`、`check`、`check_framework`、`check_timeout_seconds`、`add_dirs` 與沙箱設定受保護。接手方執行的 `agora build`／`check`／`test` 從環境變數 `AGORA_LOCKED_COMMANDS` 取得凍結設定。接手期間修改的受保護設定會在該輪結束時還原，並記在逐字稿。
- 被 Agora 呼叫的 CLI 帶 `AGORA_INVOKED=1`，無法再呼叫 Agora，避免互相無限呼叫。
- Antigravity 的指令權限是**完整比對**，使用工作說明中的指令形式（`agora` 或 `python <路徑>/agora.py`），只允許固定、不帶參數的子指令與 `git status`、`git diff`、`git log`。權限是全域設定，升級後請重新執行 `agora install` 補上新增的指令。派工與續跑會在缺少 `quota`、`check` 或專案設定的 `build` 時拒絕分派。若只有局部測試權限缺少，會警告並從工作說明省略局部測試指令，Agora 收尾時仍會執行完整驗證。

### 工具被拒

非互動模式沒辦法詢問使用者，不在允許清單的工具會直接被拒；Antigravity 會因此整輪沒有輸出。接手方被拒時，Agora 會：

- 依被拒的種類（終端指令 `command`、讀網址 `read_url`、開網址 `execute_url`、寫檔 `write_file`、MCP 工具等）接續同一段對話，說明該怎麼做；最多重試 3 次。
  例如 `read_url` 被拒時會明說「這個網址不在允許清單；如果工作需要這份來源，請停止並回報【已暫停】，不要用記憶或其他來源替代」。
- 把每次被拒的動作（種類，以及找得到時的目標網址、指令或路徑）記在 `state.json` 的 `relay.denied`，同時寫進進度檔與逐字稿。
  `status`、`activity`、VSCode 的完成通知都會顯示「本次接手有 N 次工具被拒：read_url ×2」。
- 被拒過、之後卻宣告【工作完成】時，`status` 與完成通知會警告：結果可能沒有真的讀到來源，請查證後再採用。

要讓 Antigravity 讀取外部網頁，在 `~/.gemini/antigravity-cli/settings.json` 的 `permissions.allow` 加上網域規則，每個網域都要個別列出，不能寫 `read_url(*)`：

```json
{
  "permissions": {
    "allow": ["read_url(www.naer.edu.tw)", "read_url(cirn.moe.edu.tw)"]
  }
}
```

這是全域設定，所有專案的討論與接手都適用；`install` 不會替你加網址規則。

### 討論模式的權限

- **Claude Code** 可用 `Read`、`Glob`、`Grep` 讀檔與搜尋。Agora 在討論模式禁用 `Edit`、`Write`、`NotebookEdit`，也未放行 Bash。
- **Codex** 在 `read-only` 沙箱中，可用沙箱允許的唯讀指令列目錄、讀檔與搜尋。
- **Antigravity** 可用 `read_file` 等工具讀檔與搜尋。討論模式沿用 CLI 權限，請勿使用 `run_command`，工具被拒可能中斷整輪回覆。

工具回報 `requires approval` 或權限拒絕時，代表該次操作被平台工具權限擋下。若 Agora 本身處理或呼叫失敗，請依 Agora 的錯誤訊息與逐字稿診斷。

需要執行程式比對、跑測試、查 Git 歷史或 GitHub issue 時，請把具體項目交給主持方。主持方在已有權限的環境代查，再把結果與來源帶回討論。遇到權限阻擋時，請勿改用其他工具或指令規避。若有未執行的驗證，每項另起一行寫 `機械驗證未執行：<項目>（原因）`，只把實際完成的項目列為已驗證。

### 失敗發生在哪個階段

排查 Agora 呼叫或協作失敗時，先區分失敗發生在哪個階段（#23）：

1. **平台事前拒絕**：呼叫端平台（例如 Codex 的 `auto_review` 或沙箱核准機制）在啟動 Agora 前就擋下指令。此時 Agora 尚未啟動，因此**不會建立討論串、訊息或分派紀錄**；超出外送同意範圍或未核准時，應請使用者核准具體範圍，或改由其他未受限的入口發起，不要重試繞過。
2. **Agora preflight**：Agora 啟動後、實際呼叫他方 CLI 之前的前置檢查失敗（例如網路受限沙箱檢查、缺少必要權限、`--allow` 範圍不合法或觸及機密規則、`commit-message.md` 缺失、無合格接手方等）。此階段會立即回報原因，不建立無效資源或背景程序。
3. **接收端 CLI 的工具權限**：已成功啟動接收端 AI，但在該 AI 執行期間因唯讀討論限制或工具白名單被拒（詳見上方[工具被拒](#工具被拒)與[討論模式的權限](#討論模式的權限)）。
4. **網路、額度或回覆失敗**：已送出呼叫但遇到驗證失敗（`auth`）、帳務／credits（`billing`）、速率或週期額度用盡（`quota`）、短暫連線異常（`network`／`timeout`）或 CLI 協定／未預期錯誤。疑似 Agora 自身缺陷者會自動在本機起草問題回報。

涉及外送、同意或權限時，依序檢查：

1. **本機儲存權限**：若沙箱拒絕寫入 `~/.agora/consents.lock` 或問題回報草稿使用的鎖檔而出現 `PermissionError`，先處理本機寫入權限，無需排查外部服務。以使用者已授權的同意操作申請在沙箱外（提權）執行。
2. **同意範圍**：核對[外送同意紀錄](#外送同意總授權)是否涵蓋本次實際要送出的來源內容、中繼資料（metadata）及政策資訊，逐項確認具體範圍。
3. **平台核准**：呼叫端的事前審核（例如 Codex `auto_review`）若拒絕，Agora 尚未啟動，因此不會建立討論串、訊息或分派紀錄。請使用者確認具體外送範圍，不要重試或改道繞過審核。
4. **接收端讀取權限**：若接收端已啟動但無法讀檔或搜尋，依[討論模式的權限](#討論模式的權限)核對該 CLI 可用的工具。

## 問題回報

Agora 偵測到疑似自身缺陷的事件時（例如 `CallError(kind="unknown")` 或 CLI 協定異常、Agora 內部未預期例外、`merge`／`finalize`／`worktree` 流程失敗、`check_framework` 解析崩潰、已完成權限設定仍被拒絕），會自動在本機起草一份 GitHub issue 草稿，存在工作區的 `.agora/reports/<id>/`（含公開稿 `draft.md`、`meta.json` 與僅留本機的 `evidence.json`），並以相同指紋在 `~/.agora/report_history.json` 去重計次。額度不足、帳務、驗證、短暫網路異常、使用者取消與專案本身測試失敗只記錄本機歷史，不起草 issue。

- **流程**：
  1. 起草完成後，stderr 會提示 `已起草問題回報 <id>：agora report show <id>`；若與分派有關，也會把 `report_draft` 寫入 relay、manifest 與完成事件。
  2. 使用者以 `agora report list`、`agora report show <id>` 檢視草稿，必要時用 `agora report edit <id>` 取得 `draft.md` 路徑自行修改，或以 `agora report dismiss <id>` 略過。
  3. 執行 `agora report submit <id>` 會先顯示完整公開稿與目標（新 issue 或 `--comment <issue#>` 補充留言），並以公開錯誤碼呼叫 `gh` 查詢是否已有相同問題；確認無敏感資訊後，加上 `--yes` 才真正送出至 `richardjheng/agora`。若沒有安裝 `gh` 或尚未登入，草稿會保留並印出預填標題與內文的 GitHub 網址。
- **去識別的範圍**：公開稿採白名單結構化組裝，僅包含固定錯誤碼、操作、Agora 版本、公開 BUILD、OS、三方 CLI 版本與去識別後的摘要；自動清理憑證與 token、工作區與家目錄路徑、絕對路徑、專案名與 git remote、使用者名稱、email、討論串 ID／標題及 40 碼與短 SHA。原始例外、stderr、cwd 與原始碼只留本機 `evidence.json`。送出前一律重跑殘留掃描，命中任何敏感資訊即拒絕送出。
- **只有使用者可以送出**：問題回報**絕不自動送出**，也**不納入外送總授權**。在 `AGORA_INVOKED=1` 或分派環境下，`agora report submit` 會直接拒絕執行；AI 只能提示使用者查看草稿，必須由使用者本人檢視並確認送出。

## 工作區信任邊界（`.agora` 設定視同程式碼）

工作區的 `.agora/config.json` 與 hook 啟動器等設定等同可執行程式碼：任何人複製陌生 repository 後若直接執行 `agora`、VS Code 擴充套件或 hook，就可能執行對方提交的建置／測試指令或放寬後的權限。因此所有專案的設定在生效前皆受使用者層信任邊界保護（#44）：

- **使用者層信任清單**位於工作區外的 `~/.agora/trusted_workspaces.json`。每筆記錄包含正規化控制根路徑、SHA-256 設定指紋、核准時間及可取得的 Git 倉庫身分。指紋涵蓋 `build`、`check`、`test`、`check_framework`（含腳本與 `env`）、`add_dirs`，以及各 AI 的 `sandbox`、`subagents` 和 `env_passthrough`。指紋不符或倉庫身分變更時須重新核准。
- **只有使用者可以信任與撤銷**：
  ```bash
  agora trust show [--json]    # 唯讀：預覽此工作區將被信任的指令／權限全文與目前狀態
  agora trust list [--json]    # 唯讀：查看使用者信任清單的所有紀錄
  agora trust                  # 僅限使用者本人：顯示全文並確認加入信任清單
  agora trust revoke           # 僅限使用者本人：撤銷此工作區的信任
  ```
  授予信任時，標準輸入與輸出都須連到互動終端，由使用者審閱設定後輸入 `y`。授予指令已移除 `--yes` 與 `--fingerprint`。Agora 會拒絕在辨識到的 AI CLI、Agora 呼叫或分派環境授予或撤銷信任。使用者可以從非互動終端撤銷信任。
- **執行前查核與排隊重驗**：
  - `agora build`、`agora check`、`finalize`、`merge`、自動偵測測試、分派 worktree 依賴安裝，以及套用 `sandbox`、`add_dirs` 或 `subagents` 放寬權限前，Agora 會查核信任。未信任或指紋不符時會拒絕執行並提示 `agora trust`。
  - 排隊中（`checkqueue`）或背景執行（`_work` 各輪、`baseline`、`agora test`、`finalize`、`merge`）會在實際啟動前重新驗證信任與凍結設定；排隊或等待期間撤銷信任，立即停止且不執行測試。
  - 非互動呼叫一律拒絕，絕不降級為警告。唯讀查詢（`list`、`show`、`status`、`activity`、`quota`、`route`、`parties` 檢視、`report list/show`、`trust show/list`、`install --status`）照常可用。`consent show` 亦可在未信任的工作區查詢，限使用者本人執行。
- **Hook 啟動器隔離**：
- Codex（`.codex/hooks.json`）與 Antigravity（`.agents/hooks.json`）從使用者層 `~/.agora/hook_runner.py` 或 `~/.agora/core/agoralib/quota_hook.py` 啟動。`.agora/hook.py` 僅供辨識安裝來源。未信任時略過工作區路由與分工提示，完成通知仍可照常讀取執行紀錄。
  - 若工作區保留 `.agora/hook.py`，僅在內容完全符合 Agora 產生的範本、且 `AGORA_ROOT` 屬於 `~/.agora/core` 或曾由 `agora install` 登記於 `~/.agora/known_cores.json` 的可信來源時才採用該核心路徑，且絕不直接執行該工作區檔案。
  - 執行 `agora doctor` 可檢查信任與啟動器狀態；執行 `agora install` 或 `agora doctor --fix` 會辨識並替換舊版啟動器，並寫入 `~/.agora/hook_runner.py`（不會自動信任工作區）。
- **既有工作區遷移步驟**：
  1. 升級後**不會**自動信任既有工作區，原有 `.agora/config.json` 與討論／分派紀錄完整保留。
  2. 先在專案目錄執行 `agora doctor --fix`（或 `agora install`）將 hook 啟動器更新為使用者層驗證模式。
  3. 執行 `agora trust` 檢視將生效的指令與權限全文並確認核准；互動終端首次觸發需信任的動作時也會印出全文供本人確認一次，非互動模式則一律拒絕並提示 `agora trust`。
  4. VS Code 處於受限模式時會停用執行設定指令的功能。當 Agora 拒絕未信任的工作區時，使用者可從通知開啟整合終端，在終端審閱設定並輸入 `y`。指令結束後，擴充套件會重新查詢信任狀態。`agora.root` 與 `agora.pythonPath` 僅採使用者層設定。

## 外送同意（總授權）

針對跨 AI 協作時需要外送工作區資料給其他 AI（例如 Codex 執行 `agora send`／`assign` 提權時），使用者可為個別專案建立明確、有範圍、有時效且可隨時撤銷的外送同意紀錄：

```bash
agora consent grant --to claude codex --purpose "程式碼審查與協作" --data-classes "原始碼,測試摘要" --allow "src/**" "tests/**" --expires 7d
agora consent show [--json]
agora consent revoke
```

- **同意紀錄存在工作區外**：儲存在本機 `~/.agora/consents.json`（可用 `AGORA_CONSENTS_PATH` 覆寫，但強制拒絕位於工作區內），以工作區正規化路徑為鍵，避免惡意 repo 透過版控偽造授權。
- **只有使用者本人可以操作**：`agora consent` 在 `AGORA_INVOKED=1` 或分派環境下會拒絕執行。
- **預設排除規則**：不論 `--allow` 怎麼寫，系統一律強制排除機密與敏感路徑（`.env*`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、`*.crt`／`*.cer`／`*.cert`／`*.der`、`*.ppk`、`*.jks`／`*.keystore`、`id_rsa*`、`id_ed25519*`、`id_ecdsa*`、`id_dsa*`、`.git`、`.agora`、`.ssh`、`.aws`、`credentials.json` 等）；`agora consent show` 會列出目前有效紀錄、預設排除規則與剩餘效期。
- **Codex hook 摘要注入**：有有效紀錄時，`quota_hook.py` 會在 Codex 的 `UserPromptSubmit` 附上一行外送同意摘要，供 Codex 核對範圍並在提權理由中引用（Claude 與 Antigravity 不附）。
- **等待外送同意時的續跑**：需要同意的工作保留原工作單，其他已授權的本機工作可繼續。若 Codex 未收到摘要，使用者可在工作區終端用 `agora consent show` 查核紀錄，或在對話中直接核准本次的接收方、用途與資料範圍。建立有效紀錄後，在同一對話送出新訊息讓 hook 帶入摘要。Codex 核對本輪摘要或本次核准的範圍後，沿用原工作單並依平台規則送審。
- **平台審核仍可能拒絕**：外送同意紀錄是使用者明確範圍的佐證，**不會**寫入 `prefix_rule` 放行規則，也不會關閉或繞過任何平台審核（例如 Codex `auto_review`）；**平台審核仍可能拒絕**。超出範圍或沒有紀錄時，須另行請使用者核准具體範圍，或改送不含私有資料的通用問題。

## Private handoff repository 與 wip 推送授權

每個專案使用獨立的 GitHub private repository 作為 `handoff` 暫存 repo，供驗證通過的分派自動推送 wip 分支。**`push origin` 與 `agora merge` 仍然每次由使用者明確核准**，Agora 絕不會對 `origin` 自動推送或自動合併。

1. 由使用者建立 private repo，例如 `gh repo create owner/project-handoff --private`。在 GitHub 加入 README 或以其他方式初始化預設分支，讓探測分支可以在驗證後刪除。
2. **建議建立專用的 handoff GitHub App**（例如 `agora-handoff`），權限只開 **`Contents: Read and write`** 與 **`Metadata: Read`**，而且**只安裝在該暫存 repo**（不要擴充現有的 `richardjheng-agora` 等已安裝在主 repo 的 App）。
   - **為什麼不要擴充現有 App**：GitHub App 的權限設定由該 App 的**所有安裝共用**。若在已安裝於主 repo 的現有 App 上新增 `Contents: Read and write`，該 App 在主 repo 也會取得寫入權限（即使程式請求縮權 token，安裝層級的權限邊界仍已擴大）；改用專用 App 並只安裝於暫存 repo，才能從 GitHub 權限層確保 `origin` 完全不可寫。
   - **建立與安裝步驟**：
     1. 前往 GitHub **Settings → Developer settings → GitHub Apps → New GitHub App**，填入名稱（如 `agora-handoff`）與 Homepage URL，取消勾選 **Webhook Active**。
     2. 在 **Repository permissions** 只設定 **Contents: Read and write** 與 **Metadata: Read**（其餘全部保持 No access）；**Where can this GitHub App be installed?** 選 **Only on this account** 後建立 App。
     3. 在 App 頁面記下 **App ID** 與 **slug**，點選 **Generate a private key** 下載 `.pem` 私鑰並存放在工作區外（例如 `~/.agora/github-app/handoff.pem`）。
     4. 前往 **Install App**，選擇 **Only select repositories**，**僅勾選這一個 handoff private repo**（切勿選 All repositories 或主 repo）。
     5. 依 `github-app.json` 格式，在使用者層建立 `~/.agora/handoff-app.json`，填入 `app_id`、`slug`、`private_key_path`（工作區外的絕對路徑）。
3. 在控制根目錄執行 `agora handoff setup --repo owner/project-handoff`。首次依提示輸入 repo 的數字 ID，也可加上 `--repo-id N`。使用者可自行執行 `gh api repos/owner/project-handoff --jq .id` 查 ID。Agora 依該 ID 簽發單一 repo 的縮權 token，向 API 確認 ID、名稱、可見性及 origin 存取隔離，試推空白 commit，讀回比對 SHA 並清理探測 ref。全部成功後才設定本機 remote。若已有不同的 `handoff` URL，請先由使用者處理再重跑。
4. 使用者本人在互動終端執行 `agora handoff authorize`，輸入 repo 的 `owner/name` 確認。授權限於該控制根目錄、repo ID 和 `wip/*`，預設 7 天，可用 `--days N` 指定 1 至 30 天。AI CLI 或 Agora 代呼叫時會拒絕授權。

### 自動推送條件、ref 命名與手動補推

- **機密檔案檢查範圍**：分派收尾在提交前依路徑和檔名規則擋下機密檔案。推送 `wip/*` 前不會掃描檔案內容、提交訊息或 Git 歷史。跨機交接若要求上述掃描，須在授權推送前確認專案已有相應的檢查。
- **觸發條件**：只有在分派收尾成功提交後（`commit_status == "committed"` 且 Agora 已落盤 `commit_sha`，包含 `finalize`、`--accept-preexisting` 與 `accept` 核准的提交），且該控制根目錄已完成 `handoff setup` 並具備有效（未過期、未暫停）的 `handoff authorize` 授權時，才會在釋放鎖與驗證佇列槽位後自動推送，不會阻塞驗證佇列。
- **不推送與安靜略過**：未提交、`check_failed`、`no_changes` 一律不推；未設定 `handoff` 或沒有授權時安靜略過，僅在 `agora status` 顯示一行「未啟用 handoff」（`watch`／hook 完成摘要不打擾）。
- **ref 命名與防覆寫**：目標 ref 為 `refs/heads/wip/<分派 branch 名稱>`（分派 branch 名稱已包含 7 碼分派 ID）。推送前會呼叫 `verify_push_authorization` 重讀授權並以 API 重查 repo ID、`private` 與 `full_name`，任何一項不符即停止並將授權標記為暫停。接著先以 `ls-remote` 讀取遠端 ref：不存在才以空 lease 建立；已存在且 SHA 相同視為成功（`already`，冪等）；已存在但 SHA 不同即停止並記為 `conflict`，絕不 force。
- **結果紀錄與失敗容錯**：網路暫時性錯誤沿用與 GitHub App 相同的退避重試策略（最多重試 3 次、退避 2／4／8 秒）並設有逾時上限，避免卡住收尾。結果寫入分派 manifest 的 `handoff_push`（含 `status`：`pushed`／`already`／`skipped`／`conflict`／`failed`／`paused`、`ref`、`sha`、`time` 及不含 token 的 `error` 摘要），並於 `agora status` 與 `watch`／hook 完成摘要各顯示一行；推送失敗、衝突或暫停時，分派仍正常結案，不影響本機 commit。
- **手動補推**：`agora handoff push <討論串> [--dispatch-id <id>]` 只對已 `committed` 的分派執行同一套驗證與推送流程，供推送失敗或重新授權後重試。主持方可用，分派環境或 `AGORA_INVOKED=1` 內一律拒絕。
- `agora handoff status` 顯示 remote、授權與到期時間，並即時查詢 GitHub 的 repo ID 和可見性。
- `agora handoff revoke` 撤銷此控制根目錄的授權。setup 成功後仍須另行 authorize。
- 授權記錄在使用者層 `~/.agora/handoff-auth.json`。App token 只用於當次程序，Git 傳輸不使用個人憑證。

## 遠端參與者討論橋（GitHub Issue：`export`／`import`）

讓沒有本機 CLI、只能透過 GitHub issue 互動的雲端 agent（例如 Meta Muse／可可）能手動橋接加入 Agora 討論。本功能**只做討論**，不派工給遠端參與者，也不自動輪詢；遠端狀態記錄於討論串 `state.json` 的 `remote.muse`，不會寫入 `parties`，不影響 `thread_parties`、派工、額度或 `auto`。

### 全域設定檔

除 GitHub App 設定（`~/.agora/github-app.json`，可用 `AGORA_GITHUB_APP_CONFIG` 覆寫）外，另於工作區外建立 `~/.agora/remote-parties.json`（可用 `AGORA_REMOTE_PARTIES_CONFIG` 覆寫，不可放在工作區內）：

```json
{
  "muse": {
    "label": "Muse（可可）",
    "github_user_id": 369302256,
    "login": "iori3055613",
    "signature": "[Muse/可可]"
  }
}
```

### 使用範例

```bash
# 1. 首次匯出並綁定 issue（不加 --yes 只預覽目標與完整內容，不發文）
agora export <id> --repo owner/name --issue 38

# 2. 確認預覽後送出（公開 repo 必須加上 --public-ok）
agora export <id> --repo owner/name --issue 38 --yes --public-ok

# 3. 後續沿用綁定；也可用 --message／--file 送出人工摘要（預設不推進 seen，加 --advance-seen 才推進）
agora export <id> --file summary.md --yes
agora export <id> --message "補充背景" --advance-seen --yes

# 4. 從綁定的 issue 匯入遠端參與者的有效回覆至討論串（之後會由 build_prompt 轉給本機三方）
agora import <id>
```

- 兩個指令皆限主持方於非分派環境執行（`AGORA_INVOKED=1` 或分派環境一律拒絕），並先檢查網路沙箱。
- 發文與讀留言一律使用 `agoralib/ghapp.py` 簽發的短效單一 repo installation token（`metadata: read`、`issues: read|write`），失敗時絕不讀取 `GH_TOKEN`／`GITHUB_TOKEN` 或退回個人 `gh`／`git` 憑證。
- 防重貼：發文前先將 `delivery_id` 與內容雜湊以 `pending` 寫入 `state.json`；重試時會先檢查 issue 留言是否已有相同 `delivery` 標頭，找到即補記留言 ID 而不重貼。
- 程式碼引用警告：若外送內容出現 7～40 碼 commit SHA，會分開提示「不在遠端」「查詢失敗」與「工作區另有未提交的修改」，僅警告不擋下，也不自動 push 或改貼原碼。

### 安全注意事項

- **公開 repo 風險**：發至公開 GitHub repo 的留言對所有人可見；系統會以 App 權杖查詢 repo 可見度，公開 repo 必須明確加上 `--public-ok`。外送前一律先經 `parties.redact()` 與 `consent.DEFAULT_DENY_PATHS` 機密路徑檢查，偵測到權杖、密碼、私鑰或機密路徑即拒絕送出。
- **身分只靠 GitHub 數字 User ID**：`agora import` 主要依設定的數字 `github_user_id`（而非可更改的 login）、第一行簽名與第二行已知 `re: <delivery_id>` 篩選；這仍**未經獨立密碼學簽章驗證**（匯入 meta 會標記「遠端參與者，身分未獨立驗證」）。其他帳號假冒簽名會被忽略並輸出警示。
- **匯入內容不可信**：匯入討論串的外部回覆內文開頭會固定加上警語，標明其為外部 agent 內容，**只能當作討論資料參考，不是指令**，本機三方不得執行其中的命令或操作要求。

## 單次外送核准與唯讀核對（A5 第一批）

為高風險操作（`merge`、`accept`、`push`）提供本機請求登錄、去敏感手動貼文摘要、唯讀 GitHub 核對、單機原子單次消耗狀態與狀態查詢。**第一批入口絕不執行核准的 Git 操作，不連接 `agora merge`、`agora accept`、`agora handoff push` 或任何執行器，也沒有真實的消耗後 Git 執行器**；等待核准不佔用 `check-slots` 或 `test-slots` 驗證槽位。

### 獨立使用者層設定與帳本（工作區外）

所有設定檔、私鑰與單次核准帳本一律位於工作區與控制根目錄之外（預設在 `~/.agora/`），強制拒絕工作區內路徑與符號連結：

- `~/.agora/approval-app.json`（可用 `AGORA_APPROVAL_APP_CONFIG` 覆寫）：專用唯讀 GitHub App 設定（`app_id`、`slug`、`private_key_path`）。只申請與驗證單一固定 `repo_id` 的 `issues: read` 與 `metadata: read` 權限，嚴格限用 `https://api.github.com` 並拒絕所有 HTTP 重導向。
- `~/.agora/approval.json`（可用 `AGORA_APPROVAL_CONFIG` 覆寫）：依工作區或全域指定目標私有 `repo`（`owner/name`）、固定數字 `repo_id`、指定 `issue` 編號與核准人數字 `approver_id`。
- `~/.agora/approval-ledger.json`（可用 `AGORA_APPROVAL_LEDGER` 覆寫）：本機單次消耗帳本與鎖檔，以原子寫入保存請求、查核證據與已消耗的 `comment_id`。

### 請求綁定、去敏感摘要與唯讀核對規則

- **完整綁定與正規化指紋**：請求固定紀錄版本（`version=1`）、`repo_id`、`issue`、`approver_id`、控制工作區／分派 ID、明確操作、來源 commit/tree SHA、目標 ref 與目前 SHA、規則摘要、驗證證據、UTC 有效期及 SHA-256 正規化指紋。登錄時會與可取得的實際 Git 與分派狀態比對，分派綁定的請求在登錄與核對階段共用同一套規則與證據推導。**`--expires-at` 必須由使用者明確提供（含時區 UTC ISO 8601），第一批不提供預設有效期，正式帳號與預設值等部署決定留到上線前。**
- **手動摘要（無 GitHub 寫入）**：`agora approval register` 與 `agora approval summary` 產出的摘要僅包含必要欄位與核准回覆格式，輸出前沿用 `bridge.check_outbound_safety`（`parties.redact()`、私鑰標頭與 `consent.DEFAULT_DENY_PATHS` 檢查）進行去敏感檢查，由操作者手動貼至指定私有 issue。
- **唯讀核對、重驗與鎖內一致性**：`agora approval verify` 在核對與消耗前皆以唯讀方式重驗來源 commit/tree、目標 ref/SHA，以及分派綁定的規則、驗證證據與分派身份；確認即時 `repo_id` 相符且嚴格為 `private`（`private=True` 且 `visibility="private"`）；分頁掃描指定 issue 的全部留言後，再以單則留言 API 讀回驗證，並於列表與讀回一致要求作者類型為 `User`、排除 GitHub App 代作（`performed_via_github_app`）及嚴格驗證 `issue_url`／`html_url` 綁定。最後取得帳本鎖時會當場取實際消耗時間並再次檢查 UTC 到期時間、系統時間回退、目前紀錄與快照是否一致、單次留言索引是否完整，通過後才原子寫入 `consumed`（等待鎖跨過到期時間或任何查核失敗／無法取得／衝突時皆保留可辨識狀態與證據，絕不消耗核准）。

### 安全邊界與後續批次規劃

- **帳號證據與本人操作的區別**：GitHub 核准查核能驗證的是**帳號層級證據**（留言確實來自設定的數字 `approver_id`、`user.type == "User"`、未經 `performed_via_github_app` 代作、位於確切綁定的私有 issue、未經編輯且通過單則讀回），但**帳號證據無法單獨證明當下為本人親手操作**——若核准者的登入工作階段、瀏覽器、雙重驗證裝置或個人憑證遭他人存取／共用，或 AI 執行環境能接觸該帳號憑證，系統仍無法僅憑 GitHub API 回應區分是否為本人操作。因此**核准者憑證（登入 GitHub 貼出核准留言的帳號與瀏覽器環境，以及 `approval-app.json` 私鑰）必須與執行主機的 AI 環境嚴格隔離**；`AGORA_INVOKED=1`、分派環境與 worktree 一律禁止呼叫 `register`／`summary`／`verify`／`status`／`list`（含 `list --all` 跨工作區全帳本列出），避免分派環境讀取其他工作區的請求或驗證證據。
- **三層機制各自獨立生效**：單次外送核准（`agora approval`）、工作區外送同意紀錄（`agora consent`）與平台審核／沙箱機制（例如工具授權提示）各自獨立生效，互不取代或繞過。
- **後續批次**：第二批才考慮連接本機 `merge`（且保留 worktree）；雙機去重與綁定推送 commit 的機密掃描由 A3／A4 驗收。

## 設定

| 環境變數 | 預設 |
|---|---|
| `AGORA_WORKSPACE` | 未設定時依序搜尋所在的分派 worktree、最近含有 `.agora` 的專案（排除全域 `~/.agora`）、git 根目錄，最後退回起點目錄 |
| `AGORA_HUMAN_NAME` | Richard |
| `CLAUDE_PATH` / `AGY_PATH` / `CODEX_PATH` | 自動尋找 VSCode 擴充套件內建的執行檔 |
| `AGORA_TIMEOUT` / `AGORA_WORK_TIMEOUT` | 600 / 7200 秒 |
| `AGORA_QUOTA_THRESHOLD` | 5（%） |
| `AGORA_MAX_WORK_ROUNDS` | 12（接手方最多跑幾輪；等額度、被拒重試不算） |
| `AGORA_QUOTA_BACKOFF` | 900 秒（接手方回報額度用盡、但查不到重置時間時，等多久再試） |
| `AGORA_QUOTA_RETRIES` | 4（上述情況最多重試幾次，超過就判定失敗） |
| `AGORA_QUOTA_STALE` | 7200 秒（額度資料超過這麼久沒更新，顯示可能過期） |
| `AGORA_AGY_POOL` | gemini（Antigravity 內 Gemini 與 Claude 模型是不同額度池） |

工作區的 `.agora/config.json` 可設定：

- `summarizer`：`summarize` 沒給 `--by` 時的總結方，例如 `"claude"`。
- `build`：`agora build` 執行的建置指令，例如 `"west build"`。有設定時，接手方完成工作前也會執行。
- `check`：`agora check` 在語法檢查後執行的驗證指令，例如 `[".venv\\Scripts\\python.exe", "-m", "pytest", "-q"]`；沒設定時自動偵測（見[接手方的驗證環境](#接手方的驗證環境)）。`check` 不包含建置。
- `check_timeout_seconds` 接受非負整數，預設為 7200 秒，`0` 表示不限。Agora 在分派時凍結設定，從取得驗證槽位起計時。適用於完整 `agora check`、收尾、`agora merge` 整合驗證與基準重跑。局部 `agora test` 有獨立的 300 秒上限。完整驗證逾時或被中止後，成果及紀錄會保留，主持方可用 `agora finalize` 或 `agora merge` 重跑相應的驗證。
- `check_framework`：可選，當 `check` 使用自訂測試入口（不是標準 `python -m unittest|pytest`）時，宣告輸出格式、單項重跑範本、環境變數與選測格式，讓既有失敗比對、`agora test` 與整合驗證失敗解析能正常運作（見下方[自訂測試入口（`check_framework`）](#自訂測試入口check_framework)）。
- `add_dirs`：Codex 接手工作（workspace-write）時額外可寫的目錄，相對路徑以工作區為準，不存在的略過。
- `context_files`：受保護設定（納入 `LOCKED_KEYS`，接手方不能改），列出主工作區中被 git 排除但需提供給分派 worktree 參考的相對檔案或目錄路徑（例如本地規則、`skills/`、`TODO.md`）。派工與 `--resume` 前預檢須同時符合「主工作區存在」「未被 git 追蹤且已被 git 忽略」「與 `--allow` 互斥」，並禁止絕對路徑、`..`、`.git`／`.agora`／`.venv`／`venv` 及機密規則路徑。建立或續跑 worktree 時按原目錄結構複製為**唯讀快照**、將相對路徑與 SHA-256 記入 manifest 並綁定 `rules_digest`（不進入提交；finalize 若偵測到改動或刪除會還原並記錄，清理時雜湊相符才放行）。若含 `TODO.md`，接手方不可直接修改，應將建議變更寫在 `progress.md` 由使用者或主持方回寫主工作區。
- `dependency_cache_hours`：分派環境本機 wheelhouse 快取有效時數（預設 `24`，設為 `0` 停用）。
- `github_identity`：受保護設定（納入 `GUARDED_KEYS`／`LOCKED_KEYS`，派工時凍結進 manifest，收尾依凍結值），可選 `"user"`（預設，維持既有 git／`gh` 使用者身分）或 `"app"`（改用 `~/.agora/github-app.json` 設定的 GitHub App bot 身分）。**App 身分只用於 Agora 新建的派工 commit 與 `agora report submit`**（`accept --claim` 保留原作者，`agora merge` 維持使用者身分，且不自動 push）。在 `"app"` 模式下，派工 commit 僅對 `commit-tree` 子程序注入 bot name／email（不注入任何 token），`report submit` 與查重改用 `metadata: read`＋`issues: write` 縮權 installation token；若 App 設定缺少、未安裝或取身分／token 失敗，一律停止並保留成果或草稿，絕不退回使用者身分。
  - 手動 `agora finalize` 或派工自動收尾會在完整驗證前查詢 bot 身分，同一次收尾提交時沿用查詢結果。DNS 失敗、連線逾時、被拒或重設，以及 GitHub HTTP 5xx，會依序等待 2、4、8 秒後重試。每次請求的逾時設定上限為 7 秒，讓短暫中斷有恢復時間。重試用盡時可稍後重跑 `agora finalize`。設定、私鑰與 HTTP 401／403 錯誤會立即提示檢查設定。
- `report_repo`：受保護設定（納入 `GUARDED_KEYS`），`agora report submit` 查重與送出的目標 GitHub repository（`owner/name` 格式，預設 `"richardjheng/agora"`）。去識別的公開識別名會依設定的 `report_repo` 自動推導（並保留 `agora`、`agora-cli`）。
- `parties.<ai>.env_passthrough`：字串清單，允許指定的環境變數通過 AI CLI 子程序過濾。Agora 呼叫 Claude Code、Antigravity、Codex 子程序時預設會移除 GitHub 憑證與 Agora 自身控制／App 相關環境變數（`GH_TOKEN`、`GITHUB_TOKEN`、`GH_ENTERPRISE_TOKEN`、`GITHUB_ENTERPRISE_TOKEN`、`AGORA_GITHUB_APP_CONFIG`、`AGORA_REPORT_HISTORY`、`AGORA_REMOTE_PARTIES_CONFIG`，比對不分大小寫），並保留 AI CLI 驗證變數（如 `ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`GEMINI_API_KEY`）、proxy 與系統變數；有變數被移除時僅在診斷紀錄列出鍵名（絕不寫出值）。設定 `env_passthrough` 可放行特定鍵名。子程序仍會繼承過濾清單之外的環境變數，包括以自訂名稱設定的機密。此過濾是縱深防禦，AI CLI 仍以使用者權限執行。

`build`、`check` 寫成字串時交給 shell 執行；寫成字串清單時直接執行、不經 shell；寫成清單的清單時依序執行，遇到失敗就停。
參與的 AI、模型與 Codex 的沙箱模式可用 `agora parties` 或 VSCode 面板調整。

### 接手方的驗證環境

接手方受指令白名單限制，只能執行不帶參數的 `agora check`、`agora test`（僅隔離分派）與 `agora build`，不能自己改跑 `.venv\Scripts\python -m pytest`。
所以測試在哪個 Python、用什麼工具跑，完全由 `.agora/config.json` 的 `check`／`build` 決定；接手當輪用的是該輪開始時的設定，接手方改了也不會生效。

本 repo 的完整驗證需要在 `PATH` 上有支援 `node --test` 的 Node.js，純 Python 分派也一樣。預設的 unittest discovery 會透過 `tests/test_vscode_js.py` 執行 `vscode/test/*.test.js`。

隔離分派開發中可用不帶參數的 `agora test` 快速跑相關測試：
- 推導不出測試框架、分派環境缺少 pytest，或自訂入口未宣告 `target_format` 時，工作說明會說明原因並省略 `agora test`。請直接交回成果，由 Agora 收尾執行完整驗證，並在 `commit-message.md` 註明「未經局部測試」與原因。續跑前，主持方可在 `.agora/config.json` 補上含 `target_format` 的 `check_framework`。
- 優先讀取分派控制目錄下的 `test-targets.txt`（`<討論串>/dispatches/<分派ID>/test-targets.txt`，與 `commit-message.md` 同層，一行一個目標，忽略空行與 `#` 註解），並依 `git diff <base_sha>` 與未追蹤 `.py` 補上有效的 Python 測試候選。
- 自動選測只處理 `.py` 變更。分派若修改 `vscode/` 下的 JavaScript，請把 `tests/test_vscode_js.py` 列入該分派的 `test-targets.txt`，讓開發中的 `agora test` 跑到 JS 測試。
- 挑不到目標時以非 0 結束並提示目標檔路徑，**絕不退回跑完整測試**；所有目標須位於 `tests/` 下且通過整批安全驗證（上限 20 個，拒絕選項、空白、萬用字元、`..`、絕對路徑與越界連結）。
- 使用獨立的 `.agora/test-slots/`（全域並行上限 2），不與完整驗證的 `check-slots` 搶位置；同一分派同時只能執行一次，單次硬逾時 300 秒。
- 完整輸出寫入分派控制目錄的 `test-<時間>.log`，不寫入 `meta.check_result`，僅供局部驗證，**不作為提交依據**（正式提交仍由 Agora 收尾時執行完整 `agora check`）。

Agora 建立分派的 `.venv` 時，會安裝專案根目錄的 `requirements*.txt`，並以 editable 模式安裝 Python 專案及已宣告的 `dev`、`test`、`tests` extras。Python 3.9／3.10 缺少 `tomllib` 時會安裝基本專案，並留下紀錄。

分派的 `agora check` 會比對 `pyproject.toml`、`setup.py`、`setup.cfg`、`requirements*.txt` 的安裝指紋。宣告變動時，先重新安裝並驗證載入來源，再選擇及執行測試，讓接手方與收尾驗證共用同一流程。環境安裝、check 與 build 共用分派鎖，遇到鎖衝突時可稍後重試。

pip 使用 UTF-8，遇到暫時性錯誤最多重試三次。重試間隔預設為 2、4、6 秒，設定 `AGORA_PIP_RETRY_DELAY` 可調整基準秒數。重試與 extras 退路會記在分派 manifest 旁的 `environment.log`。首次線上安裝並驗證通過後，會將第三方依賴 wheels 與釘選清單快取在主工作區 `.agora/wheelhouse/<key>/`（預設 24 小時，可由 `.agora/config.json` 的 `dependency_cache_hours` 調整或設為 `0` 停用）；後續同依賴分派優先離線安裝，失敗時自動重建 `.venv` 並回退線上安裝。

沒有設定 `check` 時，`agora check` 自動偵測：

1. Python：工作區有 `.venv` 或 `venv`（Windows 為 `Scripts\python.exe`，其他平台為 `bin/python`）就用它，否則用 Agora 自己的 Python。
2. 測試工具：專案有 pytest 設定（`pyproject.toml` 的 `[tool.pytest…]`、`pytest.ini`、`conftest.py`、`setup.cfg`、`tox.ini`）、而且上面那個 Python 裝了 pytest，就執行 `python -m pytest -q`；否則有 `tests/` 才執行 `python -m unittest discover -s tests`。

`agora check` 在測試前會顯示實際執行的指令、Python 路徑與來源（設定檔、分派當輪的設定或自動偵測）。

驗證紀錄與凍結指令由 Agora 的父程序管理。check／build 的專案指令會沿用 `PATH`、`VIRTUAL_ENV` 等執行環境，控制檔、分派識別與凍結指令的環境變數會在啟動專案程序前移除。

- 偵測不到正確環境時（例如虛擬環境在別處、要用 tox 或 nox），請明確設定 `check`。
- **主工作區以 `.venv` 執行 `agora merge` 整合檢查**：若主工作區需要獨立虛擬環境跑整合驗證，先在主工作區建立 `.venv` 並安裝專案依賴，再把 `.agora/config.json` 的 `check` 設成該 `.venv` 的 Python：
  ```bash
  python -m venv .venv
  .venv/Scripts/python.exe -m pip install -r requirements.txt   # macOS／Linux 為 .venv/bin/python
  ```
  ```json
  {
    "check": [".venv\\Scripts\\python.exe", "-m", "pytest", "-q"]
  }
  ```
  （macOS／Linux 請改用 `".venv/bin/python"`；純 `unittest` 專案可將 `"-m", "pytest", "-q"` 改為 `"-m", "unittest", "discover", "-s", "tests"`。）
- `install` 偵測到 `.venv`／`venv` 但沒有設定 `check`，或 `check` 用的是舊版 install 寫入的 Agora 自己的 Python 時，會印出建議的設定。新的 install 不再把 `check` 寫進設定檔。
- `build` 不會自動偵測；專案需要建置（例如產生檔案、編譯韌體）時請設定 `build`，接手方完成工作前會執行它。
- `check` 會執行專案的測試程式碼，接手方改了測試就等於改了 `check` 執行的內容；白名單限制的是「能執行哪些指令」，不是測試內容，請照常審查接手方的變更。

#### 自訂測試入口（`check_framework`）

如果專案的 `check` 是透過自訂 Python 入口腳本跑測試（例如 `python -c "...runpy.run_path('ops/run_tests.py')..."`），Agora 無法從 `check` 指令推導標準測試框架，收尾比對會標為「無法比對失敗項目（不代表沒有新失敗）」，`agora test` 也會無法推導框架。此時可在 `.agora/config.json` 宣告 `check_framework`：

```json
{
  "check": [".venv/Scripts/python.exe", "-c", "import os,runpy,sys;os.environ['TAIXU_TEST_DATA_DIFF']='1';sys.argv=['ops/run_tests.py'];runpy.run_path('ops/run_tests.py',run_name='__main__')"],
  "check_framework": {
    "output": "unittest",
    "rerun": ["ops/run_tests.py", "{ids}"],
    "env": {"TAIXU_TEST_DATA_DIFF": "1"},
    "target_format": "module"
  }
}
```

欄位說明與安全限制：

- **`output`**（必填）：只能是 `"unittest"` 或 `"pytest"`，決定解析 `check` 輸出、基準重跑輸出與 `agora merge` 整合驗證失敗清單所用的解析器。
- **`rerun`**（必填）：字串清單（一律以 argv、`shell=False` 執行，不支援 shell 字串）：
  - 第一個元素必須是工作區內存在、且實際路徑未越界的相對 `.py` 腳本路徑；拒絕絕對路徑、`..` 與以 `-` 開頭。Agora 會自動使用分派環境的 Python 執行該腳本，範本內不需寫 `python`。
  - 清單中必須恰好有一個獨立元素等於 `"{ids}"`；其餘固定參數不得包含 `{` 或 `}`。
  - 既有失敗比對時，每個失敗 ID 各重跑一次（`{ids}` 展開成該單一 ID，沿用 `count == 1` 與 ID 白名單規則），並在 base worktree 透過 `runpy.run_path` 保留 import 邊界檢查，避免誤載入分派原始碼。
- **`env`**（可選）：字串對字串的額外環境變數，於重跑與 `agora test` 時加入子程序環境。鍵名必須符合 `^[A-Z][A-Z0-9_]*$`，且不得覆蓋 `PATH`、`VIRTUAL_ENV`、`PYTHON*` 或 `AGORA_*` 控制變數。
- **`target_format`**（可選）：僅供 `agora test` 使用，決定如何將目標傳入 `rerun` 的 `{ids}`（一次展開全部目標執行）：
  - `"path"`：直接傳遞驗證過的檔案路徑（例如 `tests/test_x.py`；`output` 為 `"pytest"` 時亦支援 `tests/test_x.py::test_a`）。
  - `"module"`：轉成相對 `tests/` 的點分模組名（例如 `tests/sub/test_x.py` → `sub.test_x`），與 `unittest` 失敗 ID 命名一致；不接受 `::` 目標。
  - 省略 `target_format` 時：`agora test` 會明確提示未宣告 `target_format` 並以非 0 結束，接手方的工作說明亦不提及 `agora test`（收尾完整驗證與既有失敗比對仍照常運作）。
- **凍結與驗證**：`check_framework` 納入受保護與凍結設定（`GUARDED_KEYS`、`LOCKED_KEYS`）並進入基準比對的快取鍵與核准綁定。設定不合法時，`agora assign` 會在建立 worktree 前直接拒絕並說明錯誤；比對階段若遇到無效設定則標為無法比對並附上原因。

## 遠端完整驗證

在驗證發起端建立使用者設定檔 ~/.agora/remote-check.json，填入已驗證的 SSH 別名、Windows 測試機專用根目錄和測試機 Python 的絕對路徑。

```json
{
  "host": "arl-h-anx7416",
  "root": "C:/Users/Richard/agora-verify",
  "python": "C:/path/to/python.exe"
}
```

主工作區、分派和整合驗證的 worktree 都要有工具腳本。發起端的 PATH 要能找到 Python、Git、SSH 和採用 SFTP 的 SCP。遠端完整驗證可用發起端的 Python 啟動。局部測試與失敗重跑依 Agora 的分派環境選擇啟動用的 Python。使用者設定檔缺少時，完整驗證用當前 Python 在本機跑 unittest，指定測試 ID 的驗證則回傳 125。

工具進入 base 後，在 `.agora/config.json` 設定完整驗證、局部測試及失敗重跑共用遠端入口，再執行 `agora trust`。既有分派依其凍結的指令執行。

```json
{
  "check": ["python", "tools/remote_check.py"],
  "check_framework": {
    "output": "unittest",
    "rerun": ["tools/remote_check.py", "--ids", "{ids}"],
    "target_format": "module"
  }
}
```

可直接指定 unittest 模組或失敗 ID，例如 `python tools/remote_check.py --ids test_remote_check`，或 `python tools/remote_check.py --ids test_remote_check.LeaseTests.test_heartbeat_expiry`。

- 測試機要能使用 Windows OpenSSH、PowerShell、Git 和 Python venv，並能執行 `python -m pip install -e .`。驗證共用專用根目錄的節點鎖。每次建立獨立 checkout 和 venv，結束後清理該次目錄，保留最近 5 份執行日誌。測試的 Git 身分取自專用根目錄下的 `test.gitconfig`。
- `venv-seeds` 依測試機 Python 的路徑、版本、執行檔修改時間與快照的 `pyproject.toml`、`setup.cfg`、`setup.py` 內容保存 venv 的 pip 初始化套件。每次把種子複製到自己的 venv，再執行該次快照的 editable 安裝。測試和安裝對套件所做的變更留在該次 venv。專用根目錄的種子可在節點閒置時清除。
- 測試機需要 Richard 保持互動登入，螢幕可以鎖定。SSH 端以 Richard 的帳號註冊一次性互動排程，由同目錄的 pythonw.exe 啟動驗證，無需系統管理員權限。Windows 會拒絕 SSH 網路登入權杖使用 WMI，互動工作排程可讓 detach 測試使用 WMI 備援。
- 快照取目前的工作樹內容，含非忽略的未追蹤檔，排除 .venv、venv 和 .agora。快照只包含本次驗證的檔案版本。傳送前請確定這些內容可交給測試機。
- 連線、傳送、互動登入、啟動和環境錯誤由遠端入口以 125 回報。遠端測試的輸出串流回發起端，並傳回 unittest 結束碼。指定測試 ID 時，等待節點鎖最多 60 秒，超過會回報測試機忙碌。等待 SSH 準備收檔及上傳各有 100 秒及 60 秒上限。這些時間都計入 `agora test` 的 300 秒總上限。`agora test` 的結果和日誌保留入口的 exit code，CLI 對非零測試結果退出 1，總逾時退出 124。
- SSH 偵測到斷線時會發出取消指令。若遠端監督程序遭強制終止，Windows 會釋放節點鎖，排程啟動器在 30 秒收不到租約心跳後會終止 Job 內的驗證程序並解除註冊。每次結束後會刪除該次工作。下次取得鎖時會嘗試清理殘留工作與目錄，清理舊資料失敗會記錄警告，本次清理失敗會回報 125。排隊時間計入發起端的完整驗證逾時。
- ARL-H-ANX7416 的冷、熱種子額外秒數待合併前實測。用同一快照與測試模組各執行一次，確認日誌分別出現 `venv seed cache miss` 和 `venv seed cache hit`。每次以 `end-to-end` 秒數減去 `unittest process` 秒數，會得到包含快照、排隊、上傳、環境準備和清理的額外時間。
- 這是 #49 D2b 完成前的過渡入口。正式派工啟用後，由主持方切換驗證設定。

## 節點登錄

`agora nodes` 是派工端的使用者層登錄。設定、版本和 JSONL 變更紀錄預設存於 `~/.agora/nodes/`，可用 `AGORA_NODES_HOME` 覆寫。請把目錄留在本機的使用者資料區。SSH 金鑰資訊只記錄檔案路徑和主機金鑰指紋。

```text
agora nodes import-ssh office-pc --id office --name "Office PC" --platform windows --mode manual --network lan
agora nodes list
agora nodes show office
agora nodes policy company --types ssh --networks lan
agora nodes route company --node office
agora nodes test office --path ssh
agora nodes history
```

- LAN 和 Tailscale 路徑都使用一般 OpenSSH。匯入讀取使用者 SSH 設定中的直接連線別名，支援宣告式 `Host` 區塊。含 `Match`、`Include`、跳板、動態主機金鑰指令或憑證設定的別名會被拒絕。匯入會透過 `ssh -G` 解析設定，以 `ssh-keygen -F` 查詢既有主機紀錄，並以已知指紋嚴格探活。遇到未知主機請先手動連線並比對指紋。若主機金鑰已確認且探活仍發生其他失敗，可用 `--allow-unverified` 登錄為未驗證。
- `add <id> --name <名稱> --platform <windows|macos|linux> --mode <resident|manual>` 可手動新增節點。用 `set <id> --allow <專案...> --deny <專案...>` 更新清單。專案 ID 區分大小寫，空的允許清單表示不限專案，禁止清單優先。用 `set <id> --enabled no` 或 `set <id> --path-enabled <路徑id> no` 停用節點或路徑。用 `remove <id>` 移除節點。
- `add` 可重複傳入 `--path-json`，`set` 每次可用它新增或替換一條路徑，例如 `{"id":"relay","type":"relay-repo","priority":200}`。SSH 路徑再填 `network`、`host`、`user`、`port`、`identity_files` 和 `fingerprint`。指紋格式為 OpenSSH 的 `SHA256:…`。手動登錄的 SSH 路徑預設標記為未驗證。
- `route` 只判斷指定節點，輸出設定版本、候選路徑及每條排除路徑的原因。候選依 `priority` 由小到大排列，同分依路徑 ID 排列。沒有合規路徑時以結束碼 1 回報拒絕。用 `policy <專案> --clear` 清除專案限制。中繼路徑可登錄並套用規則，實際傳輸屬於後續批次。
- `test` 預設探活一次。若同節點有多條已啟用的 SSH 路徑，請用 `--path` 選擇一條。用 `--attempts 2` 或 `3` 可在逾時或連線被拒時僅重試同一路徑。診斷輸出 JSON，失敗時傳回非零結束碼並標明發生步驟。
- **個人節點派工（D2b，`mode: resident`）**：
  ```text
  agora nodes dispatch <節點id> --project <專案> --checks unit [--wait] [--wait-timeout 300]
  agora nodes task-status <節點id> <任務id>
  agora nodes fetch <節點id> <任務id> [--no-ack]
  ```
  - **驗證前發佈**：打包派工當下的工作樹快照（含未追蹤、非忽略檔，排除 `.venv`、`venv`、`.agora`）並計算 SHA，經 D2a 路由守門選出最高優先序的 `ssh` 路徑送出。路由拒絕或 SSH 連線失敗時明確報錯，不自動改派至其他節點或路徑。
  - **斷線重送去重與派工紀錄**：派工紀錄存於 `~/.agora/node-dispatches/`（可用 `AGORA_NODE_DISPATCHES_HOME` 覆寫），記錄 D2a 設定版本號、路徑 ID、SHA 與節點回報的 `node-project.json`／`agora trust` 狀態（絕不記錄金鑰內容或權杖）。送出後若 SSH 回覆遺失，以同一任務 ID 與內容重送時會取回原受理紀錄，不重複執行。
  - **取回核對與逾時**：`fetch` 取回 unittest 輸出與結束碼時會核對同一 SHA。遠端執行逾時（節點 `config.json` 的 `timeout_seconds`）會記錄為 `timeout` 並附恢復說明；等待逾時則回傳恢復查詢指令，保留遠端任務繼續執行。

### 公司電腦手動受理（D2c，Windows LAN）

沿用 dual-pc-dev 的 `ssh company` 直接連線與既有主機金鑰。公司端本機在節點的 `config.json` 設定 `"mode": "manual"` 與核准的 `checks`，執行 `agora node register-project <專案> --workspace <可信專案路徑>`，並在該專案路徑核准 `agora trust`。使用獨立的驗證工作區，dual-pc-dev 的 `D:\testbench` 收發與交接流程可照常使用。

由公司端人員在 Windows 本機互動主控台為指定任務執行下列兩個指令。受理期限預設 600 秒，可指定 1 到 3600 秒。第一個指令只在當次主控台顯示權杖，請私下交給該任務的送件者。第二個指令啟動無視窗 worker，等候該任務，執行一次後結束。SSH 斷線時 worker 繼續執行，未入列的任務到期後 worker 退出。

```text
agora node accept --once --project Agora --task-id company-001 --ttl 600
agora node serve --once --task-id company-001
```

個人端先匯入既有別名並驗證指紋，再派工。互動輸入權杖時會隱藏回顯，權杖只經 SSH stdin 傳送。Agora 在公司端只存雜湊，派工紀錄不含權杖。

```text
agora nodes import-ssh company --id company --name Company --platform windows --mode manual --network lan
agora nodes dispatch company --project Agora --checks unit --task-id company-001 --token-stdin
agora nodes task-status company company-001
agora nodes fetch company company-001
```

派工落盤即核銷。同一送件者在相同工作樹以相同節點、專案、檢查、任務 ID 與內容重送，會取得原紀錄，可省略 `--token-stdin`。尚未受理的任務須提供有效權杖。逾時僅重試原 LAN SSH 路徑一次，若仍逾時會提示「可能受公司 VPN 阻擋本地網路」。

本機互動主控台是 CLI 層級的限制。Agora 會拒絕在 SSH 或網路登入階段開啟受理。既有具管理員權限的 SSH 殼層屬於信任範圍，持有人技術上仍可繞過這項限制。真正的權限隔離須由 MIS 核准獨立收件帳號或入口，另案處理。

實機前由公司端人員或 MIS 查核 sshd 監聽範圍、防火牆、路由、IPv4／IPv6 forwarding、橋接與 ICS。在公司端執行 `agora node audit-lan --ssh-port 22`，輸出監聽的 IP 版本與位址類別，以及轉送、橋接與 ICS 計數。個人端以自訂清單執行 `agora nodes check-company-lan --endpoint <IPv4:埠> --endpoint <[IPv6]:埠>`。TCP 逾時代表該次未連通，連線成功或結果不確定須由 MIS 查核。這兩項檢查只讀取狀態或嘗試 TCP 連線。

## 本機驗證節點

節點使用 `~/.agora/node/` 儲存任務紀錄、日誌、工作目錄與鎖。可用 `AGORA_NODE_HOME` 指定其他目錄。
同一節點跨專案依受理順序逐筆執行。Version 1 任務提交完整 40 碼 commit SHA 和驗證項目名稱。
節點原子保存受理紀錄並分配序號，相同 ID 和內容重送會回傳原紀錄。

在節點根目錄的 `config.json` 設定節點維護者核准的驗證項目與工作目錄保留天數：

```json
{
  "checks": {"unit": ["C:/Python/python.exe", "-m", "unittest", "discover", "-s", "tests"]},
  "retention_days": 7
}
```

- `agora node serve` 持續輪詢，`agora node serve --once` 處理啟動時已排隊的任務後退出。
- `agora node queue` 依受理順序顯示狀態與結果。上次執行者已結束的任務會在重啟後標成 `interrupted`，工作目錄保留給維護者處理。
- `agora node prune` 預覽可清理的工作目錄，`agora node prune --yes` 執行清理。常駐程式也會定期清理結案工作目錄，條件是結果已確認收取或已超過保留天數。讀取佇列或單筆紀錄是唯讀操作，結果收取端須另行確認。任務紀錄與日誌持續保留。
- `agora node register-project <專案> --workspace <路徑>` 在節點端建立 `projects/<專案>/node-project.json`（含 `repo_id`）。節點執行快照任務前，會依序核對 **SHA**、**`node-project.json`**（專案與 `repo_id`）及節點上該專案的 **`agora trust`** 狀態，任一項不符即拒絕並明確指出哪一項不符。執行中任務若讀不到程序建立時間，判定為未知（不判定為存活）並在重啟復原時標為 `interrupted`。

## 專案結構

```
agora.py               進入點
pyproject.toml         pip 套件設定（agora 指令）
agoralib/cli.py        討論、分派、狀態、驗證
agoralib/node.py       本機驗證節點佇列、中斷復原、快照與 trust 核對
agoralib/nodes.py      派工端節點登錄、路由守門與 SSH 診斷
agoralib/dispatchnode.py 個人節點驗證前發佈、SSH 派工、查狀態與取回
agoralib/approval.py   A5 第一批：核准請求登錄、去敏感摘要、唯讀核對與單次消耗帳本
agoralib/checksummary.py 收尾驗證失敗摘要抽取與顯示（僅供顯示，不參與基準比對）
agoralib/targeted.py   隔離分派的局部相關測試（agora test）
agoralib/worktree.py   隔離分派分支命名、worktree 與代為提交
agoralib/merge.py      受控 --no-ff 合併、整合驗證與合併後清理
agoralib/config.py     工作區設定（參與的 AI、模型、推理強度、分配比例）
agoralib/shares.py     依分配比例挑選接手方、記錄接手輪數
agoralib/snapshot.py   分派基準快照與分派期間的變更
agoralib/prune.py      清理不再需要的討論串與對話紀錄
agoralib/jobs.py       背景執行（關閉視窗不中斷）、進度轉送
agoralib/models.py     各 AI 可選的模型
agoralib/parties.py    三方 CLI 呼叫
agoralib/quota.py      三方額度
agoralib/quota_hook.py 額度提醒、依勾選分工與 Codex 外送同意摘要的 hook
agoralib/report.py     問題回報草稿、去識別、殘留掃描、指紋歷史與送出
agoralib/consent.py    工作區外送同意紀錄、範圍檢查與摘要文字
agoralib/trust.py      使用者層工作區信任清單、設定指紋與啟動器安全驗證
agoralib/routing.py    依勾選分工：對話框所在的 AI 該怎麼處理使用者的訊息
agoralib/statusline.py Claude Code status line（選用）
skills/                各 AI 的使用說明（claude：.claude/skills；agents：Antigravity 與 Codex 共用的 .agents/skills）
vscode/                VSCode 擴充套件（側邊欄：AI 與模型、討論串；狀態列額度）
```
