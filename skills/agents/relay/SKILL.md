---
name: relay
description: 額度快用完時把工作交接給還有額度的 AI、回來後收回並同步（Antigravity 與 Codex 共用）。當額度提醒（【額度】或 ⚠️ 額度低於 5%）出現、使用者要求「交接給其他 AI」「收回工作」時使用。
---

# Relay：額度交接

這份 skill 由 Antigravity 與 Codex 共用，指令裡的 `<你>` 換成你自己：**Antigravity 用 `antigravity`，Codex 用 `codex`**（以 hook 附上的「你是 …」為準；沒有時依你實際是哪個 CLI 判斷）。

每次對話開始時，hook 會注入一行【額度】（Claude、Antigravity、Codex 的剩餘量與重置時間）；
額度低於 5% 時會加上 ⚠️ 指示。隨時可執行 `python D:/github/agora/agora.py quota` 查詢。

## A. 自己不足、其他 AI 足夠：交接

1. 停下目前的小步驟，不要開始新的大改動。
2. 寫交接單（存成暫存檔），要讓沒有上下文的人也能接手：
   - 目標與目前進度（做完什麼、還剩什麼，依序列出）
   - **範圍**：允許修改的檔案或資料夾；明確寫出不能碰的部分
   - 關鍵決定與理由、已知的坑
   - 如何驗證（要跑的測試指令）
3. 交接（若目前沒有相關討論串，先 `python D:/github/agora/agora.py new "主題"`）：
   ```powershell
   python D:/github/agora/agora.py assign <thread> --from <你> --trigger relay --allow "<交接範圍的路徑或 glob>" --file <交接單路徑>
   ```
   分派預設不寫 `--to`，交由 Agora 進行額度篩選後依比例輪流挑選合格接手方；若有特殊理由指定 `--to <AI>`，須加 `--reason "<理由>"`，零權重接手方另需 `--user-override`。
4. 你無法自己排程喚醒，所以要告訴 Richard：交接給誰、討論串路徑、你的額度幾點重置，請他屆時叫你依本 skill 的 C 段收回。然後停止工作。

## B. 所有 AI 都不足

- 沒有合格接手方時 agora 會回報退出；告知使用者目前狀況，把目前進度寫進討論串（`python D:/github/agora/agora.py send <thread> --from <你> --to none --file <進度檔>`），告訴 Richard 你的重置時間，然後停止。

## C. 回來後收回

1. `python D:/github/agora/agora.py recall <thread>`
2. `python D:/github/agora/agora.py status <thread> --wait 540`，等接手方停在檢查點。
3. 讀 `.agora/threads/<thread>/progress.md` 和 `git diff`（比對 base SHA...branch，只含已 commit 的成果）；提前收回時接手方可能還沒 commit，另外在任務 worktree 執行 `git status` 與 `git diff` 查看未提交與未追蹤的修改，**逐項查證**接手方的改動：
   - 有沒有超出交接範圍
   - 測試是否通過
4. 向 Richard 簡短回報接手期間的進度與問題，主動說明結論與下一步，再從進度檔的「下一步」繼續。

## 注意

- `agora handoff authorize` 僅能由使用者本人在互動終端執行，AI 不得代為執行。
- 接手方的界線：在獨立 worktree 內只改交接範圍、不自行 commit/push/merge、不碰 .env、不跑 main.py 或下單；完成後由 Agora 代做 commit。
- 狀態 `failed`：讀 `.agora/threads/<thread>/worker.log` 找原因，主動回報 Richard。
- 若交接或收尾因工作區未信任被拒，不要代為執行 `agora trust`，請提示使用者本人執行 `agora trust` 確認後再繼續。
