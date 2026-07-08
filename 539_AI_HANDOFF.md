# 539 AI Session Handoff

這份文件給 Codex、Claude、人工操作共同使用。目標是讓使用者不用每次重講 Git / worktree 規則。

新 session 的常駐入口是 `AGENTS.md`（Codex / 通用 agent）和 `CLAUDE.md`（Claude）。那兩份文件只放短規則，詳細分工以本文件為準。

入口檔目前放兩處：

- `C:\Users\zongt\Desktop\539taxi_git\AGENTS.md` / `CLAUDE.md`：給 main / 總控 session。
- `C:\Users\zongt\Desktop\539taxi_worktrees\AGENTS.md` / `CLAUDE.md`：給所有 worktree session。

## 固定資料夾與用途

| 簡稱 | 資料夾 | 分支 | 用途 |
| --- | --- | --- | --- |
| `main` / `總控` | `C:\Users\zongt\Desktop\539taxi_git` | `main` | 正式主線、合併、部署前確認 |
| `codex-small-change` / `小修改` | `C:\Users\zongt\Desktop\539taxi_worktrees\codex-small-change` | `codex/small-change` | Codex 小功能、小修正、文件整理 |
| `codex-hotfix` / `緊急修復` | `C:\Users\zongt\Desktop\539taxi_worktrees\codex-hotfix` | `agent/codex` | Codex 線上問題、緊急 bug、小範圍修復 |
| `claude-feature` / `新功能` | `C:\Users\zongt\Desktop\539taxi_worktrees\claude-feature` | `agent/claude` | Claude 新功能、較大改動 |
| `staging` / `整合測試` | `C:\Users\zongt\Desktop\539taxi_worktrees\staging` | `staging/integration` | 整合候選分支並測試，不直接正式部署 |

## 目前 session 名稱對照

使用者目前用這些中文名稱開 session：

| 畫面名稱 | 對應用途 | 對應分支 / 資料夾 |
| --- | --- | --- |
| `小修改` | 小功能、小修正、低風險調整 | `codex/small-change` / `codex-small-change` |
| `流程整理` | Git / worktree / AI 協作規則整理；只改文件與流程規則，不部署 | 優先讀本文件；若要改程式，改用 `小修改` 或 `緊急修復` |
| `整合測試` | 整合候選改動、測 conflict、跑測試 | `staging/integration` / `staging` |
| `緊急修復` | 線上故障優先恢復、緊急 bug、小範圍修復 | `agent/codex` / `codex-hotfix` |
| `總控部署` | main 狀態檢查、合併、正式部署前確認 | `main` / `539taxi_git` |

如果使用者直接說「部署小修改」、「部署緊急修復」、「進整合測試」、「交給總控部署」，請用這張表判斷，不要要求使用者重貼完整路徑。

## Demo 測試流程

Demo 測試分兩種：

1. 快速 demo：在來源 session 自己跑，適合小修改還沒完成前先看畫面。
2. 驗收 demo：把已完成候選改動合到 `整合測試`，在 staging 跑，適合給使用者確認能不能進 `main`。

不要用正式 `taxi.db` 跑 demo。demo 一律設定：

```powershell
$env:DEMO_MODE="1"
$env:TAXI_DB="$PWD\_demos\taxi-demo.db"
New-Item -ItemType Directory -Force .\_demos
```

建議 port：

- `小修改` 快速 demo：`8011`
- `緊急修復` 快速 demo：`8012`
- `整合測試` 驗收 demo：`8020`

啟動指令：

```powershell
python -m uvicorn main:app --host 127.0.0.1 --port <port>
```

常看頁面：

- `http://127.0.0.1:<port>/health`
- `http://127.0.0.1:<port>/admin`
- `http://127.0.0.1:<port>/driver`
- `http://127.0.0.1:<port>/line-demo`

如果使用者說「跑小修改 demo」，在 `小修改` session 使用 port `8011`。如果使用者說「跑整合 demo」或「驗收 demo」，在 `整合測試` session 使用 port `8020`。

## 使用者可以這樣下指令

使用者不用貼完整 Git 指令，可以用下面這種短句：

```text
部署小修改做的東西。
```

```text
部署 codex-small-change 做的東西。
```

```text
檢查緊急修復能不能先合回 main。
```

```text
檢查 codex-hotfix 能不能先合回 main。
```

```text
把小修改的改動整合到整合測試。
```

```text
把 claude-feature 的改動整合到 staging 測試。
```

```text
看一下現在小修改、緊急修復、整合測試、總控部署哪邊有改動。
```

```text
跑小修改 demo。
```

```text
把小修改進整合測試後跑驗收 demo。
```

AI 看到這類短句時，請依照本文件的資料夾和分支對照表判斷來源，不要要求使用者重貼長版說明。

## 總控部署 session 規則

當使用者說「部署某個 session 做的東西」時，總控 session 應該這樣處理：

1. 先把 session 簡稱對應到正確分支，例如 `codex-small-change` 對應 `codex/small-change`。
2. 檢查來源 worktree 是否乾淨：

```bash
git -C <source-folder> status -sb
```

3. 如果來源 worktree 有未提交修改，停止部署，請使用者回到該 session 先 commit 或確認要怎麼處理。
4. 檢查 main 是否乾淨：

```bash
git status -sb
```

5. 看來源分支相對於 main 的改動：

```bash
git diff --stat main...<source-branch>
git diff main...<source-branch>
git log --oneline --decorate main..<source-branch>
```

6. 跑必要測試。此專案部署前至少檢查：

```bash
python -m py_compile main.py database.py dialogue.py asterisk_handler.py
```

7. 合併前先回報：
   - 來源分支
   - 即將合併的 commit hash
   - diff 摘要
   - 測試結果
   - 是否有風險或 conflict

8. 只有使用者明確確認後，才可以 merge / deploy。

## 緊急修復優先規則

緊急修復分兩種，先判斷等級：

- `P0 線上恢復`：正式電話、派車、後台、司機端或主機服務卡住/掛掉。目標是先恢復營運。
- `P1 程式 hotfix`：服務還能跑，但需要修 bug、補邏輯、準備合併部署。

### P0 線上恢復

如果是 P0，`緊急修復` session 有優先處置權，可以先做低風險營運恢復動作，不必等完整 Git 流程：

- 看服務狀態、log、health check。
- 重啟卡住的服務。
- 回滾到最後已知可運作版本。
- 備份後套最小設定修補。
- 先讓電話/派車/後台恢復運作。

P0 仍然要守住底線：

- 不刪正式 DB。
- 不重建正式 DB。
- 不清空正式資料。
- 不做大重構。
- 不把舊分支直接 merge 回 `main`。
- 任何正式檔案覆蓋前，先備份原檔。

P0 完成後，必須回報：

- 發生什麼問題。
- 做了哪些指令/動作。
- 是否有備份檔。
- 現在服務是否恢復。
- 事後需要補進 Git 的改動是什麼。

P0 的原則：先救營運，後補 Git；但不能破壞資料，也不能讓未追蹤改動失蹤。

### P1 程式 hotfix / 防止回朔

如果不是服務掛掉，而是要修改程式、準備合併、準備部署，才套用下面規則。

緊急修復最容易出錯的情境：`緊急修復` 分支落後 `main`，但仍直接改檔或合回 `main`，導致昨天已部署的改動看起來被倒掉。

`緊急修復` session 開始改之前，必須先確認：

```bash
git status -sb
git log --oneline --decorate --graph -8
```

如果工作區乾淨，先追上最新 `main`：

```bash
git merge --ff-only main
```

如果工作區已經有未提交修改，不要直接 merge，也不要直接丟掉。先保護現場：

```bash
git diff --output=<safe-backup-path>.patch
git stash push -m "rescue hotfix before syncing main"
git merge --ff-only main
git stash apply "stash@{0}"
```

總控部署 session 準備合併 `緊急修復` 前，必須確認 hotfix 分支沒有落後 `main`。如果 hotfix 是舊底，先停止並要求同步，不要合併。

## 重要規則

- 不要用資料夾修改時間判斷最新版；一律看 branch 和 commit。
- `main` 是正式部署來源，不直接做功能開發。
- `staging` 只做整合測試，不直接正式部署。
- 不要把未提交的 worktree 當成可部署版本。
- 若來源分支和 `main` 有 conflict，停止並回報，不要硬解。
- Mac / 遠端正式環境不會自動同步；部署必須是明確指令。

## 最短安全口令

給 main / 總控 session：

```text
請先讀 539_AI_HANDOFF.md。這個 session 是總控部署。我要部署小修改做的東西。請依照文件檢查來源分支、diff、測試與 commit hash，部署前先回報並等我確認。
```

給小修改 session：

```text
請先讀 539_AI_HANDOFF.md。這個 session 是 codex-small-change，只做小修改，不改 main，不部署。完成後請回報 diff、測試結果，並問我要不要 commit。
```

給流程整理 session：

```text
請先讀 539_AI_HANDOFF.md。這個 session 是流程整理，只整理 Git / worktree / AI 協作規則文件，不改業務程式，不部署。若任務變成程式修改，請提醒我改用小修改或緊急修復 session。
```

給緊急修復 session：

```text
請先讀 539_AI_HANDOFF.md。這個 session 是 codex-hotfix，只做緊急修復，不做新功能，不部署。完成後請回報 diff、測試結果，並問我要不要 commit。
```

給 Claude 新功能 session：

```text
請先讀 539_AI_HANDOFF.md。這個 session 是 claude-feature，只做新功能或較大改動，不改 main，不部署。完成後請回報 diff、測試結果，並問我要不要 commit。
```
