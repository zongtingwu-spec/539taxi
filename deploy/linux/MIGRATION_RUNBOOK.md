# 539taxi PC 遷移 SOP

此 SOP 的前提是：現在 Mac 不動，新 PC 先完整裝好、測好，再用 5 到 15 分鐘窗口切正式。

## Phase 0：Windows 先準備

已完成：

- 建乾淨 Git repo：`C:\Users\zongt\Desktop\539taxi_git`
- 建 worktree：Codex / Claude / staging
- 排除 DB、env、錄音、備份檔

接下來只要把這個 repo 複製到新 PC 的 `/opt/539taxi/app`。

## Phase 1：Ubuntu Server 初裝

1. 安裝 Ubuntu Server 24.04 LTS。
2. hostname 設 `539taxi`。
3. 建 sudo 使用者，先能 SSH 進去。
4. 跑：

```bash
sudo bash /opt/539taxi/app/deploy/linux/install_base_ubuntu2404.sh
```

若當時 repo 還沒放到 PC，先手動建立 `/opt/539taxi`，之後再跑腳本也可以。

## Phase 2：Tailscale

```bash
sudo bash /opt/539taxi/app/deploy/linux/scripts/install_tailscale.sh
sudo tailscale ip -4
tailscale status
```

Tailscale 後台把這台命名為 `539taxi`，並建議關閉 key expiry，避免無人主機過期掉線。

## Phase 3：程式部署

```bash
cd /opt/539taxi/app
python3 -m venv .venv
.venv/bin/pip install -U pip wheel
.venv/bin/pip install -r requirements.txt
cp deploy/linux/env.production.example /opt/539taxi/.env
sudo chown taxi:taxi /opt/539taxi/.env
sudo chmod 600 /opt/539taxi/.env
```

把 `.env` 補齊後，先不接正式 DB，跑語法檢查：

```bash
/opt/539taxi/app/.venv/bin/python -m py_compile main.py database.py dialogue.py asterisk_handler.py stt.py tts.py radio_bridge.py radio_tx.py
```

## Phase 4：DB dry-run

正式切換前，先從 Mac 拿一份 DB 副本測。

```bash
sudo install -d -o taxi -g taxi /opt/539taxi/data
sudo cp /tmp/taxi.db.testcopy /opt/539taxi/data/taxi.db
sudo chown taxi:taxi /opt/539taxi/data/taxi.db
sudo -u taxi ln -sfn /opt/539taxi/data/taxi.db /opt/539taxi/app/taxi.db
sqlite3 /opt/539taxi/data/taxi.db 'PRAGMA integrity_check;'
```

測試期間不要讓這份測試 DB 回寫 Mac。

## Phase 5：systemd 測試

```bash
sudo cp /opt/539taxi/app/deploy/linux/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable taxi.service
sudo systemctl start taxi.service
curl -fsS http://127.0.0.1:8000/health
```

確認前端：

```bash
curl -I http://127.0.0.1:8000/driver_app.html
curl -I http://127.0.0.1:8000/admin_app.html
```

## Phase 6：Asterisk + HT813

照 `asterisk/HT813_ASTERISK_CHECKLIST.md`。

驗證順序：

1. SIP 軟體電話打到 Asterisk。
2. Asterisk 進 `asterisk_handler.py`。
3. HT813 FXO 接市話進線。
4. 來電號碼能寫進 DB。
5. AG03 / 無線電只做監聽，不先開自動 PTT。

## Phase 7：AG03 + V71 + *7

照 `radio/V71_AG03_PTT.md`。

順序：

1. Linux 看得到 AG03。
2. Linux 看得到 USB serial / DigiRig serial。
3. RTS/DTR 測試只接燈或萬用表。
4. 確認 V71 pinout。
5. 才接 PTT transistor/opto。
6. 最後測 `*7` 接掛電話。

## Phase 8：Cloudflare Tunnel

用公司帳號登入 Cloudflare 後：

```bash
sudo bash /opt/539taxi/app/deploy/linux/scripts/install_cloudflared_ubuntu2404.sh
cloudflared tunnel login
cloudflared tunnel create 539taxi-pc
```

把 `cloudflared-config.yml.example` 改成正式 `/etc/cloudflared/config.yml`，再：

```bash
sudo cloudflared service install --config /etc/cloudflared/config.yml
sudo systemctl enable --now cloudflared
```

正式切換前不要把 `539taxi.jinti.studio` 指到 PC，先用測試 hostname 或 Tailscale 測。

## Phase 9：正式切換窗口

1. 通知現場進入切換，暫停新的部署。
2. Mac 上做 DB 備份與最後同步。
3. 停 Mac `taxi.service`，避免兩邊同寫。
4. 複製最新 `taxi.db` 到 PC `/opt/539taxi/data/taxi.db`。
5. PC 啟動 `taxi.service`、Asterisk、handler。
6. Cloudflare hostname 切到 PC tunnel。
7. 手機開司機端、班長端、後台確認。
8. 打一通市話測 AI 建單、催車、電話號碼、錄音。
9. 開始 PC -> Mac Litestream。

## Phase 10：備援與回切

平時：

```text
PC = 主寫入 + 電話硬體
Mac = App 備援 + DB replica
```

PC 掛掉：

1. 確認 PC 無法寫入。
2. Mac restore 最新 DB。
3. Mac 啟動 app。
4. Cloudflare 切到 Mac tunnel。
5. 電話由老闆安排電信無應答轉接或人工接。

PC 修好：

1. 停 PC app。
2. 把 Mac 最新 DB 回灌 PC。
3. 啟動 PC app。
4. Cloudflare 切回 PC。
5. Litestream 改回 PC -> Mac。

