# Agora for VSCode

在 VSCode 側邊欄管理 Agora：

- **AI 與模型**：勾選這個專案要讓哪些 AI（Claude Code、Antigravity、Codex）參與討論與接手工作，每個 AI 卡片內可收合設定「討論時用的模型」（模型與思考深度／推理強度）與「接手工作時用的模型」（輕量／標準／重度），以及自動派工比例；同時顯示各自的剩餘額度。設定存在 `<專案>/.agora/config.json`，與 `agora parties` 指令共用。
- **討論串**：列出專案的討論串與分派狀態；可新增討論串、發言、讓 AI 自動討論、分派工作、查看進度、收回。點一下開啟逐字稿預覽，AI 回覆時會即時更新。
- **內建子代理**：每個 AI 的卡片可以設定被 Agora 呼叫時能否啟動自己的內建子代理（Claude 禁用 Task 工具、Antigravity 由 hook 擋下、Codex 只能在提示中要求）。
- **安裝狀態**：面板依 `agora install --status` 顯示此專案缺少或過期的項目，並提供「安裝到此專案」或「更新」。
- **編輯器上下文**：發言或輸入工作單時，可附上目前編輯器的上下文：相對路徑、選取的行號與內容（沒有選取時為整份檔案）、語言、文件版本、是否未儲存，以及選取範圍優先的診斷（最多 10 筆）。
  沒有選取而檔案太大時，會請你先選取範圍，或只附路徑與診斷，不會默默截斷。
- **總結**：討論串右鍵「產出討論總結」，選一方開新的對話讀完整逐字稿，產出共識、取捨、異議與工作單（`summary.md`）。
  分派工作時可選「使用總結的工作單」；總結後有新訊息或相關檔案變了，會先警告再讓你確認。
- **檢視分派期間的變更**：分派時會替工作區拍快照（不動你的暫存區與工作區）；右鍵「檢視分派期間的變更」選檔案，以「分派基準 ↔ 目前」開啟 diff。分派完成的通知也有「檢視變更」。期間任何人的修改都會列出。
- **清理**：標題列的垃圾桶列出不再需要的討論串（閒置過久、未標記保留、沒有未完成的分派），勾選確認後刪除，並一併刪除各 AI CLI 的對話紀錄；右鍵可標記保留或刪除單一討論串。
- **進行中**：討論串顯示誰正在回覆（例如「Codex 回覆中 3 分鐘」），狀態列顯示進行中的討論與分派數量，完成或中斷時通知。
  討論在背景執行，關閉視窗也會繼續；進度通知按取消只是停止等待，要停止討論請在討論串上按右鍵「停止討論」。
- **即時回覆**：AI 回覆或接手工作時，討論串上的「開啟即時回覆」按鈕會開啟進行中的內容（文字與讀檔、執行指令等動作），完成後才正式寫進逐字稿；進度通知也會顯示目前的動作。
- **工作區信任與受限模式**：VS Code 處於 Restricted Mode 時，Agora 面板停用 CLI 指令，可用「管理工作區信任」調整。Agora 也會在執行專案設定的命令或套用受保護權限前檢查自己的信任紀錄。既有工作區升級後須由使用者本人核准，受保護設定變更後須重新核准。收到 Agora 的信任提示時，按「審閱並信任（agora trust）」開啟整合終端，審閱設定後輸入 `y`。指令結束後，擴充套件會重新查詢信任狀態。
- **版本**：面板底部顯示 Agora 核心與擴充套件版本，方便確認目前使用的版本。
- **狀態列**：顯示參與中 AI 的剩餘額度，低於門檻時變色。
  額度面板列出 AGY 模型額度池、目前模型、剩餘百分比與更新時間。按「更新模型與額度」可重新取得清單。「此專案近 7 天用量」取自 Agora 觀測紀錄。

## 安裝

使用內建核心需要 Python 3.9 以上。

第一次安裝：下載並安裝 [GitHub Releases](https://github.com/richardjheng/agora/releases) 最新的 `.vsix`（Antigravity 等 VSCode 分支把 `code` 換成它們自己的指令）。

```powershell
# Windows PowerShell
$a = (irm https://api.github.com/repos/richardjheng/agora/releases/latest).assets | ? name -like '*.vsix' | select -First 1
iwr $a.browser_download_url -OutFile "$env:TEMP\$($a.name)"; code --install-extension "$env:TEMP\$($a.name)"
```

```bash
# macOS / Linux / Git Bash
url=$(curl -fsSL https://api.github.com/repos/richardjheng/agora/releases/latest | grep -o 'https://[^"]*\.vsix' | head -1)
curl -fsSL "$url" -o /tmp/agora.vsix && code --install-extension /tmp/agora.vsix
```

## 更新與修復

- **定期檢查更新**：擴充套件預設在啟動後與每 6 小時檢查 GitHub Releases，有新版便會下載、驗證與安裝，完成後提示重新載入視窗。`agora.autoUpdate` 可設為 `notify`（只通知）或 `off`（關閉定期檢查）。也可從指令面板執行「Agora: 檢查擴充套件更新」。從原始碼載入時停用定期檢查和這項指令。
- **更新 Agora**：面板的一鍵更新會在安裝新版擴充套件後自動重新載入視窗，再同步內建核心、執行 `agora install` 更新此專案的 skills、hook 與權限，並以 `agora install --status` 驗收。若沒有新版，會直接補齊專案檔案。有討論或分派進行時，可以選擇等工作結束再更新。若面板使用其他版本的核心，例如透過 `pip install -e` 安裝的開發版，會先詢問要切換到內建核心或繼續使用目前核心。
- **重新下載修復**：從面板或指令面板執行，可重新下載並安裝同版 VSIX，再補齊專案檔案。
- **VSIX 驗證**：上述流程透過擴充套件下載 VSIX 時，GitHub Release 的 `.vsix` 資產須提供有效的 SHA-256 `digest`，且須與下載檔案相符，通過後才交由 VS Code 安裝。缺少有效 digest 或比對不符時會中止，並提供開啟 Releases 頁面的選項。發佈新版時，Release 標籤採 `v<版本>` 並附上 `agora-<版本>.vsix`。

## 核心與執行檔

設定 `agora.pythonPath` 保持預設的 `python` 時，擴充套件會自動尋找 Python：PATH 上的 Python（略過 Microsoft Store 的佔位程式）→ 常見安裝位置 → `py` 啟動器。
都找不到時面板會說明找不到 Python；可以在設定中填入 `python.exe` 的完整路徑。

擴充套件內建 Agora 核心（`agora.py`、`agoralib`、skills），啟動時同步到 `~/.agora/core`。
用固定位置而不是擴充套件資料夾，是因為擴充套件資料夾的名稱含版本號、每次更新都會變，
專案裡 skills 與 Antigravity 權限記錄的指令路徑就會失效。擴充套件更新後，核心會自動換成新版。

執行 Agora 的方式依序為：

1. 設定 `agora.root` 指定的資料夾（含 `agora.py`）
2. 可信 PATH 上的 `agora` 指令（在 Agora 原始碼資料夾執行 `pip install -e .`，適合修改 Agora 本身時使用）
3. 內建的核心（`~/.agora/core`）

擴充套件從 PATH 尋找 `agora` 或 Git 時會排除相對路徑及工作區與分派 worktree 內的執行檔。若需指定 Python，請在使用者設定填入可信安裝的完整路徑。核心也會驗證 `CLAUDE_PATH`、`CODEX_PATH` 和 `AGY_PATH` 指向工作區外可執行的絕對路徑。Windows 上取消等待時，擴充套件會從 System32 呼叫 `taskkill.exe` 終止用於等待的程序樹，無法呼叫時會改為終止直接啟動的程序。

自己打包：

```bash
cd <Agora 資料夾>/vscode
npm run package          # 先把核心複製進 core/，再產生 agora-<版本>.vsix
```

## 設定

| 設定 | 預設 | 說明 |
|---|---|---|
| `agora.root` | （空白） | 含 `agora.py` 的資料夾；**僅讀取使用者層（application / `globalValue`）設定，`.vscode/settings.json` 無法覆寫**。留空時使用 PATH 上的 `agora` 或內建核心 |
| `agora.pythonPath` | `python` | 執行 agora.py 的 Python；**僅讀取使用者層（application / `globalValue`）設定，`.vscode/settings.json` 無法覆寫** |
| `agora.quotaRefreshMinutes` | 10 | 狀態列額度更新間隔，0 表示不自動更新 |
| `agora.autoUpdate` | `auto` | 從 GitHub Releases 更新擴充套件：`auto` 自動安裝、`notify` 只通知、`off` 不自動檢查 |

多資料夾工作區只會使用第一個資料夾。
