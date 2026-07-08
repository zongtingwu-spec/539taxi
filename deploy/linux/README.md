# 539taxi Linux 主機部署包

目標主機：Ubuntu Server 24.04 LTS，hostname `539taxi`，正式路徑 `/opt/539taxi`。

這包只負責新 PC 的部署準備，不會碰現在 Mac 正式機。正式切換前，Mac 繼續跑線上服務；新 PC 先用 Tailscale、區網與測試通話驗證。

## 目錄

- `install_base_ubuntu2404.sh`：新 Ubuntu 基礎套件、目錄、服務帳號。
- `env.production.example`：正式 `.env` 範本，不含密鑰。
- `systemd/`：FastAPI、Asterisk handler、radio bridge、Litestream 的 systemd 範本。
- `scripts/`：Tailscale、Cloudflare Tunnel、Litestream 安裝與健檢腳本。
- `asterisk/HT813_ASTERISK_CHECKLIST.md`：HT813 + Asterisk 設定檢查表。
- `radio/V71_AG03_PTT.md`：V71 + AG03 + RTS/DTR PTT 接線與測試。
- `MIGRATION_RUNBOOK.md`：從 Mac 切到 PC 的階段 SOP。

## 重要原則

1. Git 只管程式碼，不管 `taxi.db`、`.env`、錄音、token。
2. SQLite 只允許一台主機寫入。平時 PC 寫入，Mac 用 Litestream 追備份。
3. Mac 備援接手前，必須確認 PC 不再寫 DB，避免 split-brain。
4. 電話線、HT813、Asterisk 實體在 PC；Mac 沒電話硬體時，電話備援靠電信端無應答轉接或人工流程。
5. V71 DATA port 以 `Pin 3 = PKS/PTT`、`Pin 2 = GND` 為準；舊文件若寫 `Pin 2 = PTT` 是過期/錯誤。

## 新 PC 上的標準路徑

```text
/opt/539taxi/
  app/        # git repo checkout
  data/       # taxi.db, recordings, runtime data
  backups/    # local snapshots before cutover/failover
  logs/       # optional app-side logs
  .env        # production env, chmod 600
```

`taxi.db` 建議放在 `/opt/539taxi/data/taxi.db`，再在 app 目錄建立 symlink：

```bash
ln -sfn /opt/539taxi/data/taxi.db /opt/539taxi/app/taxi.db
```

這樣現有程式仍從工作目錄看到 `taxi.db`，備份/同步也有乾淨位置可抓。

