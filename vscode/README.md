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
- **工作區信任與受限模式**：`.agora` 設定視同程式碼。VS Code 處於 Restricted Mode 時，擴充套件會停用執行設定指令與啟動任務的功能。當 Agora 拒絕未信任的工作區時，可按「審閱並信任（agora trust）」開啟整合終端，在終端審閱設定並輸入 `y`。指令結束後，擴充套件會重新查詢信任狀態。
- **版本**：面板底部顯示 Agora 核心與擴充套件的版本；兩者不一致時提示重新打包安裝擴充套件。
- **狀態列**：顯示參與中 AI 的剩餘額度，低於門檻時變色。

所有動作都透過 `agora.py` 執行，擴充套件本身不保存任何設定。

## 安裝

v0.2.24：額度面板直接列出所有 AGY 模型額度池，標示目前模型、剩餘百分比小數與更新時間。按「更新模型與額度」可重新取得清單；「此專案近 7 天用量」僅包含 Agora 觀測紀錄，不代表帳號總用量。

只需要 Python 3.9 以上與這個擴充套件：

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

之後由擴充套件自己更新：用 `.vsix` 安裝的擴充套件不在擴充套件商店上，VSCode 本身的自動更新不會更新它，
所以 Agora 啟動後與每 6 小時查一次 GitHub 最新的 Release，有新版就下載安裝，重新載入視窗後生效。
設定 `agora.autoUpdate` 可改成只通知（`notify`）或關閉（`off`）；隨時可以執行「Agora: 檢查擴充套件更新」。
從原始碼載入（開發模式）時不檢查更新。發佈新版時，Release 的 tag 要是 `v<版本>`，並附上 `agora-<版本>.vsix`。

設定 `agora.pythonPath` 保持預設的 `python` 時，擴充套件會自動尋找 Python：PATH 上的 Python（略過 Microsoft Store 的佔位程式）→ 常見安裝位置 → `py` 啟動器。
都找不到時面板會說明找不到 Python；可以在設定中填入 `python.exe` 的完整路徑。

擴充套件內建 Agora 核心（`agora.py`、`agoralib`、skills），啟動時同步到 `~/.agora/core`。
用固定位置而不是擴充套件資料夾，是因為擴充套件資料夾的名稱含版本號、每次更新都會變，
專案裡 skills 與 Antigravity 權限記錄的指令路徑就會失效。擴充套件更新後，核心會自動換成新版。

執行 Agora 的方式依序為：

1. 設定 `agora.root` 指定的資料夾（含 `agora.py`）
2. PATH 上的 `agora` 指令（在 Agora 原始碼資料夾執行 `pip install -e .`，適合修改 Agora 本身時使用）
3. 內建的核心（`~/.agora/core`）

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
