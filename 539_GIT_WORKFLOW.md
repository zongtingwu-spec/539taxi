# 539 派遣系統 Git 工作流程

## 目標

用本機 Git 管住程式碼歷史，避免 Claude、Codex、人工修改互相覆蓋。  
DB、錄音、密鑰、備份包不進 Git。

如果只是要告訴 AI「部署哪個 session 做的東西」，優先讀 `539_AI_HANDOFF.md`，裡面有固定資料夾對照和短口令。

## 分支

- `main`: 正式穩定版，只放已部署或準備部署的版本。
- `hotfix/*`: 緊急修 bug，從 `main` 開出，修完後合回 `main`。
- `feature/*`: 新功能或優化，從 `main` 開出，完成後進 staging 測試。
- `staging/*`: 整合測試用，不直接當正式版來源。

## 基本規則

1. 改前一定先看：

```bash
git status
git branch --show-current
```

2. 不直接在 `main` 上改功能。

3. 每次完成一個小段落就 commit：

```bash
git add <files>
git commit -m "簡短描述做了什麼"
```

4. 部署前必看：

```bash
git diff main..HEAD
python -m py_compile main.py database.py dialogue.py asterisk_handler.py
```

5. 如果 Claude 和 Codex 同時做事，各自用不同 worktree，不共用同一個資料夾。

## 建議 worktree 配置

```bash
git worktree add ../539taxi-codex-hotfix -b hotfix/<name> main
git worktree add ../539taxi-claude-feature -b feature/<name> main
git worktree add ../539taxi-staging -b staging/<name> main
```

## 目前本機資料夾用途

目前這台 Windows 上的 Git / worktree 分工如下：

- `C:\Users\zongt\Desktop\539taxi_git`
  - 分支：`main`
  - 用途：正式主線與乾淨基準。原則上不要直接在這裡做功能開發。
  - 部署規則：只有確認可上線的版本才合回 `main`，正式部署優先從這裡出。

- `C:\Users\zongt\Desktop\539taxi_worktrees\codex-hotfix`
  - 分支：`agent/codex`
  - 用途：給 Codex 做緊急修復、線上問題排查或高優先 bug。
  - 合併規則：修好並測過後，優先合回 `main`，再部署。

- `C:\Users\zongt\Desktop\539taxi_worktrees\codex-small-change`
  - 分支：`codex/small-change`
  - 用途：給 Codex 做小修改、小功能、低風險調整。
  - 合併規則：完成後看 diff、測試，沒問題再合回 `main` 或先進 staging。

- `C:\Users\zongt\Desktop\539taxi_worktrees\claude-feature`
  - 分支：`agent/claude`
  - 用途：給 Claude 做新功能、較大的改動，或和 Codex 分工處理不同任務。
  - 合併規則：完成後先和最新 `main` 對齊，再進 staging 測試。

- `C:\Users\zongt\Desktop\539taxi_worktrees\staging`
  - 分支：`staging/integration`
  - 用途：整合測試區，把 Codex / Claude 做完的候選改動合在一起驗證。
  - 部署規則：staging 是測試用，不直接當正式部署來源；正式部署仍以 `main` 為準。

判斷最新版不要看資料夾時間，要看分支和 commit：

```bash
git worktree list
git branch -vv
git log --oneline --decorate --graph --all -10
```

## 緊急 bug 流程

```bash
git switch main
git status
git switch -c hotfix/<bug-name>
# 修改、測試
git add <files>
git commit -m "hotfix: <bug-name>"
git switch main
git merge --no-ff hotfix/<bug-name>
```

合併後才部署。部署前先備份正式檔，部署後監控 `/health`、`taxi.service`、log。

## 新功能流程

```bash
git switch main
git switch -c feature/<feature-name>
# 修改、測試
git add <files>
git commit -m "feature: <feature-name>"
```

功能完成後先合到 staging 測試，確認沒問題再合回 `main`。

## 不進 Git 的資料

已由 `.gitignore` 排除：

- `.env`、密鑰
- `taxi.db`、所有 SQLite DB/WAL/SHM
- 錄音、音檔、影片、log
- `539mirror_*.tgz`
- `*.bak*`
- Codex 附件與臨時部署資料夾

## 救回檔案

看歷史：

```bash
git log --oneline -- <file>
```

看某次改了什麼：

```bash
git show <commit> -- <file>
```

救回某個檔案到指定版本：

```bash
git checkout <commit> -- <file>
```

救回後仍要測試再 commit。
