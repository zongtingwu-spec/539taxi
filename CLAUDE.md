# 539 Taxi Claude Instructions

每個新 session 開始工作前，先讀本專案的 `539_AI_HANDOFF.md`。

如果目前 worktree 還沒有這份文件，請改讀：

```text
C:\Users\zongt\Desktop\539taxi_git\539_AI_HANDOFF.md
```

## 必守規則

- 先確認目前資料夾、branch、git 狀態：

```bash
git branch --show-current
git status -sb
```

- 依照 `539_AI_HANDOFF.md` 判斷這個 session 的用途。
- 不要用資料夾修改時間判斷最新版；一律看 branch 和 commit。
- 不要在 `main` 直接做功能開發。
- 不要在 `staging` 直接正式部署。
- 不要 merge、commit、push 或 deploy，除非使用者明確要求。
- 使用者說「部署某個 session 做的東西」時，先讀 `539_AI_HANDOFF.md`，把 session 簡稱對應到正確 branch，再檢查 diff、測試和 commit hash，部署前先回報並等待確認。
- 緊急修復若是 P0 線上恢復，優先讓正式服務恢復，可先查 log、重啟服務、回滾最後可用版本或套最小設定修補；但不得刪/重建/清空正式 DB，覆蓋正式檔前先備份，事後回報並補 Git。
- 緊急修復若是 P1 程式 hotfix，開始前必須先確認是否落後 `main`。若有未提交修改，先存 patch / stash，再同步 `main`，不可直接合併舊底 hotfix。

## 常用短句理解

- 「部署小修改做的東西」= 檢查並準備合併 `codex/small-change`
- 「部署 codex-small-change 做的東西」= 檢查並準備合併 `codex/small-change`
- 「部署緊急修復做的東西」= 檢查並準備合併 `agent/codex`
- 「部署 codex-hotfix 做的東西」= 檢查並準備合併 `agent/codex`
- 「進整合測試」= 在 `staging/integration` 整合候選分支
- 「把 claude-feature 進 staging」= 在 staging 整合 `agent/claude`
- 「總控部署」= 使用 `main`，只做檢查、合併、部署前確認
- 「流程整理」= 只整理 Git / worktree / AI 協作規則文件，不改業務程式，不部署
- 「跑小修改 demo」= 在 `codex-small-change` 設 `DEMO_MODE=1`、測試 DB、port `8011` 啟動本機 demo
- 「跑整合 demo」或「驗收 demo」= 在 `staging/integration` 設 `DEMO_MODE=1`、測試 DB、port `8020` 啟動本機 demo
- 「看現在誰有改動」= 檢查所有 worktree / branch 狀態
