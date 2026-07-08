# 539go 外部支援司機 PWA — 實作計畫（Codex 照做版）

> 寫給 Codex 直接施工。所有路徑/檔名/函式名/欄位名/端點都具體。
> **基準程式碼 = 539 派遣系統最新鏡像（2026-06-30）**，不是 6/23 也不是 `_prod_work`(6/25)。見 §2。
> 鐵律：**共用同一個 `order_id`，不複製訂單**；外部司機帳號獨立在 `external_drivers` 表；接單鎖硬化成單句 atomic；內部司機 App 溢單池要顯示「支援車輛前往中」。

---

## ✅ 使用者最終拍板（2026-06-30）— 覆蓋下方 §18 的 v1 預設

1. ✅ **確定由 Codex 實作**，開工基準 = 6/30 最新鏡像（見 §0/§2）。
2. ✅ **子網域 = `go.539taxi.jinti.studio`**（Cloudflare Tunnel 加子網域，同一 backend/同 process，host 級隔離；加子網域做法見 ops-map）。
3. **外部司機敬老 = 共用同一個資料庫，但不併入 539 公司政府月結 CSV**：外部司機的 `elder_trips` 用 `gx-` driver_id 寫進同一套原生敬老表；539 公司官方 CSV 匯出**要過濾掉 `gx-` 開頭的 trip**（只算內部）；539go 內另提供「**列印本月敬老報表**」給外部司機自己印（只含他本人當月 trip）。
4. **派遣費 = 老闆親自向外部司機收**：系統只記帳（`go_fees`）＋「我的」頁顯示本月應繳 ＋ 後台可手動標欠費；**完全不做自動扣款/線上付款**。
5. **退回率自動停權 = v1 不設門檻**：只累計每位外部司機的退回/空車次數 ＋ 後台手動停權。⏳ **未來功能（待使用者給門檻數字）**：退回率超過 X 自動停權 —— 此項先記錄，提醒使用者「有這件事、之後看情況再給數字」。
6. **`GO_OPEN_SEC`（進池 120 秒才對外開放）與 `GO_COOLDOWN_SEC`（接單後冷卻秒數）= 後台可調**：存進 `settings` 表（沿用現有 `set_*`/設定機制），**不要寫死常數**；後台管理頁加這兩個可調欄位。
7. **同一人不可同時是內部＋外部司機**：開通外部司機帳號時**強制檢查該手機/車牌不存在於內部 `drivers` 表**（反之內部也不可重複到 `external_drivers`）；一人擇一。**移除**「不同 cookie 共存」的 v1 預設。

---

## ✅✅ v2 拍板（2026-07-04）— 覆蓋前述，實作以此為準

1. **接單可見性（重要，最終定義）**：
   - **外部司機（539go）**：接單頁只看得到「**未接單區**」= 進池滿 `GO_OPEN_SEC` 秒、還沒被任何人接走的溢單；**看不到彼此誰接走了**（別的外部司機一接走，那張單就從清單消失）；只看得到「自己接走、進行中」的那張（去載客用）。→ 已符合 §5 `get_go_orders`，維持。
   - **內部一般司機**：外部接走的溢單顯示「🚗 **支援司機前往中**」（**不露代號、不露姓名**，純告知「有支援車去接了、你們不用接」）。
   - **內部管理員（is_admin）**：顯示「🚗 **支援司機 {代號} 前往中**」（露**代號**、不露真名/手機）。
   - 同一個 `#overflow` 螢幕，前端用 `me.is_admin` 分流（見 §14.2 需改：原本一律顯示 taker_name → 改成 admin 顯示代號、一般司機不顯示身份）。
2. **代號（新增欄位）**：`external_drivers` 加 `code TEXT`（短代號，如 `支A3`/`外001`）。**後台開帳號時手動填**（不自動流水號；外部司機註冊給資料時我們幫他建代號）。內部管理員溢單顯示、後台列表、539go「個人」頁都用這個代號。`go_add_driver` 加 `code` 參數、後台新增表單加「代號」欄、`admin_app` 列表顯示代號。
3. **頁籤命名**：539go 三頁籤 = 「**接單區**」（原「接單」，畫面同溢單池）/「**敬老紀錄**」/「**個人**」（原「我的」）。
4. **上線目標 = 正式（當 DEMO 用）**：直接部署到正式 backend + `go.539taxi.jinti.studio`。因**尚無任何外部司機帳號**、且接單需 `review_status='approved'`，整套在正式上是**休眠**的（不影響內部派車），等使用者自己開一個測試外部帳號才會活起來 → 風險可控、可當 DEMO 自測。分階段部署、每階段驗證。

---

## 0. 施工前必讀：哪份才是真源頭（重要落差）

我探勘了三份程式：

| 來源 | 路徑 | 日期 | 狀態 |
|---|---|---|---|
| 6/23 鏡像 | `C:\Users\zongt\Desktop\539taxi\_mac_inspect\` | 6/22-6/23 | **過舊**，敬老還是 iframe、無單一裝置、`_conn` 未修連線洩漏 |
| `_prod_work` | `D:\taxi\v3\_prod_work\` | 6/25-6/26 | **半新**，敬老仍是 iframe（無原生表）、有部分硬化 |
| **最新鏡像** | `D:\taxi\v3\539mirror_0630j.tgz`（解開後）| **6/30 今天** | ✅ **真源頭**：原生敬老、單一裝置、`_conn` closing contextmanager 全到位 |

**結論：Codex 必須以 `539mirror_0630j.tgz` 解開的 `main.py` / `database.py` / `driver_app.html` / `admin_app.html` 為基準。**
- `database.py` 6/30 = 166KB（`_prod_work` 只有 144KB）
- `main.py` 6/30 = 86KB（`_prod_work` 只有 73KB）
- 任務描述「二、現有系統事實」是用 6/23 寫的，多數仍對，但**敬老、單一裝置、`_conn`、溢單 sweep** 這幾項以 6/30 為準（見 §2 差異註記）。

**正式部署環境**（從鏡像 `_d3.sh` 確認）：
- 伺服器 = Mac（Tailscale `SERVER_TAILSCALE_IP`），App 目錄 `~/539taxi/`
- 服務 = `taxi.service`（systemd），重啟 `sudo systemctl restart taxi.service`
- 部署流程：先 `python3 -m py_compile database.py main.py` 語法檢查 → 過了才重啟 → 起不來自動 `cp` 備份還原（照 `_d3.sh` 模式）
- DB：`DB_PATH = Path(os.getenv("TAXI_DB", str(Path(__file__).parent / "taxi.db")))` → 單一 `taxi.db` + WAL。**539go 與內部系統共用同一個 process、同一個 DB、同一個 FastAPI app**（不是另一個服務）。

---

## 1. 總覽與基準

**539go 是什麼**：一個給「外部支援司機」用的獨立 PWA。539 訂單先走內部派遣；流標掉進溢單池（設 `overflow_at`）；**從進溢單池起算 120 秒**仍無內部人接 → 才開放給外部司機在 539go 看到 → 外部司機搶 → 後端 atomic 鎖判唯一得主 → 接單成功才露全碼電話 + 一鍵撥出 → 所有 539go 派出的單標「**照表收費**」。**訂單共用同一個 `order_id`，絕不複製**（外部接走後 `dispatch_orders.status='dispatched'`，多一個 `taker_type='external'` + `external_taker_id` 標記是外部接走）。

**技術基準（照搬現有慣例，不要自創）**：
- **單體 FastAPI**：HTTP 路由/權限閘/遮罩在 `main.py`；業務邏輯與 schema 在 `database.py`。539go 沿用：**新路由寫進 `main.py`、新表/新函式寫進 `database.py`**。不要新增獨立服務或 ORM。
- **HTML 服務方式**：整份 HTML 讀進記憶體字串 → `str.replace("{{XXX}}", ...)` 注入 → `HTMLResponse`。無模板引擎、無 `StaticFiles`、CSS/JS 全 inline。539go 新頁 `539go.html` 照這個慣例。
- **連線慣例**：一律用 `with db._conn() as conn:`（已是 `@contextmanager`，`yield`→`commit`→`except rollback`→`finally close`，見 `database.py:172-183`）。**借用連線**用 `_use_conn(conn)`（`database.py:186-193`）。新查詢函式簽名照現有：`def foo(..., conn=None)`，內部 `with _use_conn(conn) as conn:`。
- **`DEMO_MODE` 正式必為 0**（`main.py:48`）。權限閘只有 `DEMO_MODE=0` 才嚴格把關，539go 上線即 0。
- **司機/訂單狀態值是中文字串**（`排班中`/`出班`/`下馬`），散落大量 SQL。539go 新增的「車輛狀態」沿用中文字串慣例；但 `dispatch_orders.status` 維持英文枚舉（`needs_human_review`/`dispatched`/`completed`/`cancelled`）不要動既有值。
- **時間**：`db._now()` = `datetime.now().isoformat()`（本地時間字串）。所有 `created_at`/`at`/`overflow_at` 都用這個，比較用 `datetime.fromisoformat()`。
- **id 慣例**：訂單 `str(uuid.uuid4())`；子表用前綴 + `uuid.uuid4().hex[:N]`（如敬老 `et-`、派遣費自增）。539go 外部司機用 `gx-` 前綴、device 用 `gd-`、claim log 自增。

---

## 2. 與 6/23 的差異／對齊註記（我查 `539mirror_0630j` 的結果）

> 任務描述的「現有系統事實」用 6/23 寫，下列四項已被 6/27-6/30 改版，**以下為 6/30 真實狀態，539go 對齊它**。

### 2.1 ✅ 原生敬老（決定 3）— 已是原生，**不是** iframe 了
6/23 與 `_prod_work`(6/25) 敬老都還是 `eldercard.jinti.studio` iframe。**6/27 改成原生寫進派遣系統**，6/30 鏡像完整存在：

- **資料表**（`database.py:585-588`，寫在 init_db 的 ALTER/CREATE 清單裡）：
  - `elder_trips(id, driver_id, year, month, seq_in_month, trip_date, pickup_time, dropoff_time, category, pickup_address, pickup_place, pickup_lat, pickup_lon, pickup_source, dropoff_address, dropoff_place, dropoff_lat, dropoff_lon, dropoff_source, stopovers, fare, note, client_id, status DEFAULT 'OK', created_at, updated_at, UNIQUE(driver_id,year,month,seq_in_month))`
  - `idx_elder_trips_dym`、`idx_elder_trips_client`
  - `elder_filing(year, month, generated_at, data, PRIMARY KEY(year,month))`
- **`category`（卡別）枚舉**：`_ELDER_CATS = ("敬老","愛心","其他","現金")`（`database.py:1575`）
- **後端函式**（`database.py`）：`save_elder_trip(driver_id, dd)`(1577)、`get_elder_trips(driver_id, month=None)`(1618)、`update_elder_trip(driver_id, tid, dd)`(1633)、`delete_elder_trip(driver_id, tid)`(1650 軟刪 `status='DELETED'`)、`get_elder_rates()`(1657)、`set_elder_rates(dd)`(1673)、`elder_filing(month=None)`(1683 月結算)、`elder_export_csv(month, kind)`(1728 政府 CSV)。
- **司機端端點**（`main.py:781-799`，免 PIN、走本人權限閘）：
  - `POST /api/driver/{id}/elder-trip` → `save_elder_trip`
  - `GET  /api/driver/{id}/elder-trips?month=YYYY-MM` → `{ok, trips}`
  - `PATCH /api/driver/{id}/elder-trip/{tid}` → `update_elder_trip`
  - `DELETE /api/driver/{id}/elder-trip/{tid}` → `delete_elder_trip`
- **管理端端點**（`main.py:1437+`）：`GET /api/admin/elder/filing`、`GET/POST /api/admin/elder/rates`（還有 export CSV，照 `elder_export_csv`）。
- **前端**（`driver_app.html`）：`renderElder()`(1604) 先判 `lastMe.elder_native` → 真就 `renderElderNative(box)`(1620) 走原生填單 UI（卡別按鈕 `敬老/愛心/其他/現金`、車資、備註、上/下車、中途點、本月補助進度、紀錄清單）；假（舊司機 `elder_native=0`）才走 jinti iframe（一字不改保留）。
- **遷移旗標**：`drivers.elder_native INTEGER NOT NULL DEFAULT 0`（`database.py:584`）；`add_driver` 新司機一律設 `elder_native=1`（`database.py:1536`）。**現有舊司機 = 0 還走 iframe**。
- **補助結算規則**（`elder_filing`，`database.py:1683-1725`，這就是 MEMORY 說「卡關待使用者給」的規則，現已實作）：補助 = 敬老+愛心 ≥ `min_trips`(預設50) → `min(elig, max_trips=100) × subsidy_per_trip=$50`，否則 0；刷卡車資 = 敬老+愛心+其他（現金不算）；抽成 `fee=round(刷卡×6%)`、悠遊卡 `round(×2.8%)`、公司淨 = fee−悠遊卡；司機月領 = 刷卡×94% + 補助 − 行政費。費率後台可調（`get_elder_rates`）。

→ **539go 敬老頁直接共用同一套原生表 + 同一批 `/api/driver/{id}/elder-trip(s)` 端點**（外部司機 id 走 `external_drivers`，端點與權限閘要能認外部身分，見 §11）。**不複製敬老程式碼。**

### 2.2 ✅ 單一裝置登入 — 已實作（記憶體版）
- `ACTIVE_DEVICE: dict[str,str] = {}`（`main.py:79`）driver_id → 目前有效 token。
- `_make_session(driver_id)`（`main.py:432-436`）：發新 token → `AUTH_SESSIONS[tok]=driver_id` + `ACTIVE_DEVICE[driver_id]=tok`（舊 token 自動失效）。
- 權限閘（`main.py:189-192`）：`seg=='driver'` 時若 `ACTIVE_DEVICE.get(driver_id)` 不是當前 token → 回 `409 {"ok":false,"error":"device-superseded","superseded":true}`。
- 登入**不再** `set_online(False)`（`main.py:539` 註解）→ 換手機保留上線 + 排班順序。
- 前端 `showSuperseded()`（`driver_app.html:864`）：全屏「這支手機已停用」遮罩 + 重新登入鈕；`post()`/`refresh()` 收到 409 就呼叫它（`driver_app.html:865, 1321`）。
- ⚠️ **限制**：`ACTIVE_DEVICE` 是純記憶體，**process 重啟就清空**（重啟後所有手機暫時都「有效」直到下次登入）。**539go 改用持久化 `go_devices` 表**（任務要求記 device id/登入時間/最後使用/是否有效），比內部版更完整；同時仍保留記憶體快取做快速 gate（見 §8）。

### 2.3 ✅ 連線洩漏修法 — 已修
- `_conn()` 已是 `@contextmanager`（`database.py:172-183`）：`connect(timeout=30)` → `yield` → `commit` →`except: rollback; raise` → `finally: close`。**不再有裸 `sqlite3.connect` 不關的洞**。
- `driver_stats` 的 `if conn is None:` 護欄：本版用 `_use_conn(conn)` 包裝（`database.py:186-193`）達同效果。
- → **539go 所有新查詢一律 `with _conn() as conn:` 或 `with _use_conn(conn) as conn:`，絕不裸 `sqlite3.connect`。**

### 2.4 ✅ `dispatch_orders` / 溢單 / `assign_order` 結構
- `dispatch_orders` 欄位與 6/23 描述一致，且 **`overflow_at` 已存在**（`database.py:552`）。多了：`note`(582)、`tip`、`callback_at`、`payment_type`、`line_*`、`dropoff_*`、`ai_confidence`/`ai_transcript`/`flagged_inaccurate`、`pickup_changed` 等。`status` 枚舉不變。
- 溢單入口：`sweep_expired_broadcasts()`（`database.py:984`，廣播逾時 `BROADCAST_WINDOW_SEC=7` 無人報名 → `status='needs_human_review'` + `overflow_at=COALESCE(overflow_at, now)`，見 :978）。
- `get_overflow_orders(viewer_id=None, conn=None, is_admin=False)`（`database.py:2829`）：回 `overflow_at IS NOT NULL AND status IN('needs_human_review','dispatched')`，`ORDER BY overflow_at`，**JOIN `drivers d ON o.assigned_driver_id=d.id` 取 `taker_name`**（⚠️ 只認內部 drivers，外部接走者名字抓不到 → §5/§14 要補）；算 `red`(進池≥300s 未承接)、遮罩電話（露 source∈ai/line/phone 的單）。
- `overflow_is_red(order_id)`（`database.py:2866`）= 進池 ≥ 300 秒。
- `assign_order(order_id, driver_id, by_leader=None, as_rush=False)`（`database.py:1257`）：⚠️ **現在仍是兩步鎖**：`SELECT id FROM dispatch_orders WHERE id=? AND status IN('broadcasting','needs_human_review')`（:1263）→ 後面才 `UPDATE`（:1290）→ **TOCTOU 風險，決定 4 要改 atomic**。接單即 `_log_dispatch_fee`(:1296) 記派遣費、`fee_at`/`fee_driver_id` 用 `COALESCE` 鎖定不退。
- 溢單自動銷單 `sweep_expired_overflow()` **存在**（`main.py:604` 呼叫；`overflow_cancel_min` 預設 20 分，測試模式 10 分）。→ MEMORY 提的「main.py 呼叫被刪的 sweep_expired_overflow / feed 噴 500」**6/30 已修好**，不用擔心。
- 派遣費流水帳：`dispatch_fee_log(id, order_id, driver_id, at, voided_at)`（`database.py:571`）+ `idx_fee_log_driver`；`_log_dispatch_fee`(2507)/`_void_dispatch_fee`(2513)/`_void_to_comp`(2519)。**539go 的 `go_fees` 照這個流水帳 + 軟退（voided_at）模式做。**

---

## 3. 檔案地圖

### 3.1 新增檔
| 檔 | 放哪 | 內容 |
|---|---|---|
| `539go.html` | `~/539taxi/539go.html`（與 `driver_app.html` 同層）| 外部司機 PWA 單頁：登入頁 + 三頁籤（接單/敬老紀錄/我的）。CSS/JS 全 inline，照 `driver_app.html` 風格。`const DID="{{GO_DRIVER_ID}}"` 注入。 |
| （可選）`go_login.html` | 同層 | 若不想重用 `_login_html`，獨立一個 539go 登入頁。**建議：直接重用 `_login_html("go")`**（見 §8/§9），不另開檔。 |
| `icon-go-192.png` / `icon-go-512.png` | 同層 | 539go 專用 icon（綠底，跟內部黃色區隔）。沒有就先複用既有 `icon-192/512.png`，標 TODO 換圖。 |

> **不新增 `go.py` 模組**。維持單體慣例：539go 後端函式全部寫進 `database.py`（新區塊，見 §3.3），路由全部寫進 `main.py`（新區塊，見 §3.2）。理由：現有就是單體、`_conn`/`_now`/`get_setting` 等都在 `database.py` 內，拆檔反而要大量 import、易踩循環 import。

### 3.2 改 `main.py`（HTTP 層）
新增區塊（建議放在敬老端點 `main.py:799` 之後，新開一段 `# ── 🚗 539go 外部支援司機 ──`）：
1. **PWA**：`_GO_MANIFEST` dict、`GET /go/manifest.json`、`GET /go/sw.js`（可複用 `_SW_JS`）、`GET /go/icon-192.png` `/go/icon-512.png`。
2. **頁面**：`GET /go`（未登入→`/go/login`；已登入→注入 `539go.html`）、`GET /go/login`（`HTMLResponse(_login_html("go"))`）。
3. **登入/裝置**：`POST /api/go/auth/login`、`POST /api/go/auth/logout`、`POST /api/go/{gid}/heartbeat`。
4. **接單**：`GET /api/go/{gid}/feed`、`POST /api/go/{gid}/claim`、`POST /api/go/{gid}/complete`、`POST /api/go/{gid}/return`、`POST /api/go/{gid}/no-car`、`POST /api/go/{gid}/dialed`、`POST /api/go/{gid}/report`。
5. **我的**：`GET /api/go/{gid}/me`（姓名/手機/車牌/審核/帳務/本月接單數/應繳/登出）。
6. **敬老**：4 條 `/api/go/{gid}/elder-trip(s)`（薄包一層轉呼叫同一批 `db.save_elder_trip` 等，見 §11）。
7. **權限閘**：在 `_api_auth_gate` 加 `seg=='go'` 分類 + `_GO_SELF_ACTIONS`（見 §8）。
8. **後台 admin**：`GET/POST /api/admin/go/drivers`（列表/新增）、`POST /api/admin/go/drivers/{gid}/review`（審核/停權/恢復）、`GET /api/admin/go/fees?month=`、`GET /api/admin/go/claims`、`GET /api/admin/go/returns`、`POST /api/admin/go/fees/{fee_id}/void`。
9. **記憶體**：頂部加 `GO_ACTIVE_DEVICE: dict[str,str] = {}`、`GO_AUTH_SESSIONS: dict[str,str] = {}`（或共用 `AUTH_SESSIONS` 但加前綴標記，見 §8 抉擇 → 用獨立 dict 較乾淨）。

### 3.3 改 `database.py`（業務層）
1. **migration**：在 init_db 的 ALTER/CREATE 清單**尾端**（`database.py:588` 那個 `CREATE TABLE ... elder_filing` 之後、`]:` 之前，line 589）追加 `dispatch_orders` 新欄位 + 新 CREATE TABLE（見 §4）。沿用既有 try/except duplicate-column 機制（:590-594）。
2. **新函式區**（建議放 `get_overflow_orders` 之後，`database.py:2876` 附近，新開 `# ── 🚗 539go ──`）：
   - 外部司機：`go_auth_login(plate, password)`、`go_get_driver(gid)`、`go_add_driver(...)`、`go_set_review(gid, status)`、`go_set_billing(gid, status)`、`go_list_drivers()`。
   - 裝置：`go_register_device(gid, device_token, ua)`、`go_device_is_active(gid, token)`、`go_touch_device(gid, token)`、`go_heartbeat(gid)`。
   - 開放邏輯：`overflow_is_public(order_id, conn=None)`、`get_go_orders(external_driver_id, conn=None)`。
   - 搶單鎖：`go_claim_order(order_id, gid, conn=None)`（atomic，§6）。
   - 狀態動作：`go_complete(order_id, gid)`、`go_return(order_id, gid, reason)`、`go_no_car(order_id, gid, reason)`、`go_log_dial(order_id, gid)`、`go_report(order_id, gid, text)`。
   - 費用：`_go_log_fee(conn, order_id, gid, at)`、`go_void_fee(fee_id)` / `go_void_fee_by_order(order_id, gid)`、`go_month_fees(month=None)`、`go_my_billing(gid, month=None)`。
   - 紀錄查詢：`go_claims(month=None)`、`go_returns(month=None)`。
3. **改既有 `get_overflow_orders`**（`database.py:2829`）：補「外部接走者名字 + 標記」（最小改動，§5/§14）。
4. **共用常數**：`GO_BASE_FEE = 500`、`GO_PER_CLAIM = 15`、`GO_OPEN_SEC = 120`、`GO_COOLDOWN_SEC = 60`、`GO_HEARTBEAT_STALE_SEC = 120` 放 `database.py` 頂部常數區（`DISPATCH_FEE` 附近，:37）。

### 3.4 改 `driver_app.html`（內部司機 App — 決定 2，最小改動）
**只改溢單池渲染 1 處**（`driver_app.html:1136-1147` 區塊）讓外部接走的單顯示「🚗 支援車輛前往中」。詳見 §14.2（標明改哪幾行）。

### 3.5 改 `admin_app.html`（後台）
新增「🚗 539go 外部司機」分頁/面板：外部司機列表 + 審核/停權鈕、本月派遣費表、退回/空車原因清單。詳見 §14.3。
> 注意：**後台的溢單池不在 `admin_app.html`**——管理員是看 `driver_app.html` 的 `#overflow` 螢幕（admin 也是 driver、`is_admin=1`）。所以決定 2 的「支援車輛前往中」**只改 `driver_app.html` 一處就同時涵蓋內部司機 + 管理員**。

---

## 4. 資料庫

> 全部寫進 `database.py` init_db 的 ALTER/CREATE 清單**尾端**（line 588 之後、589 `]:` 之前），沿用 `try/except sqlite3.OperationalError`（吞 duplicate column）。`CREATE TABLE IF NOT EXISTS` 與 `CREATE INDEX IF NOT EXISTS` 本身冪等。

### 4.1 `dispatch_orders` 加欄位（ALTER，跨來源接單者）
```sql
ALTER TABLE dispatch_orders ADD COLUMN taker_type TEXT;          -- NULL/'internal'=內部drivers; 'external'=539go external_drivers
ALTER TABLE dispatch_orders ADD COLUMN external_taker_id TEXT;   -- 外部接走者 = external_drivers.id（taker_type='external' 時有值）
ALTER TABLE dispatch_orders ADD COLUMN go_claimed_at DATETIME;   -- 539go 接單成功時間（=計費點時間）
```
> 不需要新增 `go_open_at`：開放時間用既有 `overflow_at + 120s` 算（§5）。
> 內部接單時 `taker_type` 維持 NULL（等同 'internal'），不必回填既有單；`assigned_driver_id` 照舊指向 `drivers.id`。外部接單時：`assigned_driver_id` 也寫成 `external_taker_id`（讓既有以 `assigned_driver_id` 判定「接走那張單本人露全碼」的邏輯 §5 能直接套），但**真正判斷來源看 `taker_type`/`external_taker_id`**。

### 4.2 `external_drivers`（獨立外部司機表）
```sql
CREATE TABLE IF NOT EXISTS external_drivers (
  id TEXT PRIMARY KEY,                 -- 'gx-' + uuid hex[:12]
  name TEXT NOT NULL,                  -- 姓名
  phone TEXT,                          -- 手機
  plate TEXT,                          -- 車牌（正規化大寫，登入帳號）
  plate_norm TEXT,                     -- 末段正規化（登入比對；照 _norm_plate）
  vehicle TEXT,                        -- 車輛資料（廠牌/顏色/年份，自由文字）
  password_hash TEXT,                  -- pbkdf2（照 _hash_pw；不開放自助註冊，後台開帳號時設預設 0000）
  review_status TEXT NOT NULL DEFAULT 'pending',  -- pending=待審核 / approved=已通過 / suspended=停權 / rejected=拒絕
  billing_status TEXT NOT NULL DEFAULT 'normal',  -- normal=正常 / owing=欠費 / blocked=封鎖接單
  agreed_terms INTEGER NOT NULL DEFAULT 0,        -- 是否同意規則
  return_count INTEGER NOT NULL DEFAULT 0,        -- 累計退回次數（過高後台可停權）
  last_login_at DATETIME,             -- 最後登入
  last_claim_at DATETIME,             -- 最後接單（cooldown 也讀這個）
  last_seen_at DATETIME,              -- heartbeat 最後在線
  active_device TEXT,                 -- 目前有效裝置 token（持久化單一裝置；記憶體 GO_ACTIVE_DEVICE 為快取）
  created_at DATETIME NOT NULL,
  updated_at DATETIME
);
CREATE INDEX IF NOT EXISTS idx_extdrv_plate ON external_drivers(plate_norm);
```
**可接單條件（硬規則，§6 claim 與 §8 gate 都檢查）**：`review_status='approved' AND billing_status='normal'`。其餘一律擋。

### 4.3 `go_devices`（持久化單一裝置 / 設備紀錄）
```sql
CREATE TABLE IF NOT EXISTS go_devices (
  id TEXT PRIMARY KEY,                 -- 'gd-' + uuid hex[:12]
  external_driver_id TEXT NOT NULL,    -- 屬哪個外部司機
  device_token TEXT NOT NULL,          -- = session token（_make_session 那種 token_urlsafe）
  user_agent TEXT,                     -- 設備識別（UA 字串）
  is_active INTEGER NOT NULL DEFAULT 1, -- 是否目前有效設備（新登入把同司機舊列設 0）
  login_at DATETIME NOT NULL,          -- 登入時間
  last_seen_at DATETIME,               -- 最後使用時間（heartbeat 更新）
  created_at DATETIME NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_godev_drv ON go_devices(external_driver_id, is_active);
```

### 4.4 `go_claim_log`（搶單流水：成功+失敗都留）
```sql
CREATE TABLE IF NOT EXISTS go_claim_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id TEXT NOT NULL,
  external_driver_id TEXT NOT NULL,
  result TEXT NOT NULL,                -- 'win'=唯一得主 / 'lost'=已被接走 / 'ineligible'=未審核/欠費/cooldown/已有進行中單
  reason TEXT,                         -- ineligible 細節（如 'cooldown'/'has_active'/'not_public'/'billing'）
  at DATETIME NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goclaim_order ON go_claim_log(order_id);
CREATE INDEX IF NOT EXISTS idx_goclaim_drv ON go_claim_log(external_driver_id, at);
```

### 4.5 `go_fees`（外部司機派遣費流水，per-driver 月結）
```sql
CREATE TABLE IF NOT EXISTS go_fees (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id TEXT NOT NULL,
  external_driver_id TEXT NOT NULL,
  amount INTEGER NOT NULL DEFAULT 15,  -- 每筆成功接單 15（GO_PER_CLAIM）
  at DATETIME NOT NULL,                -- 計費點 = 接單成功時間
  voided_at DATETIME,                  -- 作廢（退回/空車/資料錯/客取消/後台手動）→ 不計
  void_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_gofees_drv ON go_fees(external_driver_id, voided_at);
CREATE INDEX IF NOT EXISTS idx_gofees_order ON go_fees(order_id);
```
> 基本費 500 不進這張表，月結時固定加（§12）。

### 4.6 `go_events`（撥號/退回/空車/完成/回報 等動作留痕）
```sql
CREATE TABLE IF NOT EXISTS go_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id TEXT,
  external_driver_id TEXT NOT NULL,
  kind TEXT NOT NULL,                  -- 'dial'/'return'/'no_car'/'complete'/'report'/'claim_win'/'heartbeat_stale'
  detail TEXT,                         -- 退回/空車原因、回報內容、撥號時間戳等
  at DATETIME NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goevt_order ON go_events(order_id);
CREATE INDEX IF NOT EXISTS idx_goevt_drv ON go_events(external_driver_id, at);
```

> **heartbeat 不另開表**：`external_drivers.last_seen_at` + `go_devices.last_seen_at` 已足夠（v1 只記錄不限制）。若日後要歷史在線曲線再開 `go_heartbeat`，v1 不做。

### 4.7 migration 怎麼加（具體）
在 `database.py` 約 line 588（`"CREATE TABLE IF NOT EXISTS elder_filing (...)",`）之後、line 589（`        ]:`）之前，貼上 §4.1–§4.6 全部 SQL 字串（每條一個逗號結尾的 Python 字串）。**順序**：先 3 條 `ALTER TABLE dispatch_orders ADD COLUMN`，再 5 個 `CREATE TABLE` + 對應 `CREATE INDEX`。重啟 `taxi.service` 即自動建表（init_db 在 import 時跑）。無資料回填需求（外部司機從零開始）。

---

## 5. 120 秒開放邏輯

**規則**：從「進溢單池」(`overflow_at`) 起算 **120 秒**，仍是 `needs_human_review`（沒被任何人接走）才開放給外部司機看到。被接走的單（`status='dispatched'`）不再對其他外部司機開放（但接走者本人仍看得到自己進行中的單）。

新函式（照 `overflow_is_red` 寫，`database.py:2866` 那段複製改 300→120）：
```python
GO_OPEN_SEC = 120  # 放頂部常數區

def overflow_is_public(order_id, conn=None):
    """溢單進池是否已滿 120 秒（外部 539go 可接）。"""
    with _use_conn(conn) as conn:
        r = conn.execute("SELECT overflow_at, status FROM dispatch_orders WHERE id=?", (order_id,)).fetchone()
    if not r or not r["overflow_at"] or r["status"] != "needs_human_review":
        return False
    try:
        return (datetime.now() - datetime.fromisoformat(r["overflow_at"])).total_seconds() >= GO_OPEN_SEC
    except Exception:
        return False
```

外部接單頁清單（新函式，外部只看 ≥120s 未接）：
```python
def get_go_orders(external_driver_id, conn=None):
    """539go 接單頁可承接清單：needs_human_review + overflow_at<=now-120s（外部可搶），
    外加『這位外部司機自己接走、進行中』那張（status=dispatched & external_taker_id=gid）。"""
    cutoff = (datetime.now() - timedelta(seconds=GO_OPEN_SEC)).isoformat()
    with _use_conn(conn) as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT o.*, c.started_at AS call_at, c.caller_number AS _caller
               FROM dispatch_orders o LEFT JOIN calls c ON o.call_id=c.id
               WHERE (o.status='needs_human_review' AND o.overflow_at IS NOT NULL AND o.overflow_at <= ?)
                  OR (o.status='dispatched' AND o.external_taker_id=?)
               ORDER BY o.overflow_at""", (cutoff, external_driver_id)).fetchall()]
    # 遮罩 + 隱私處理在這裡做（§10）：未接(非本人接走) → 模糊地址 + 遮罩電話;
    #   本人已接走那張 → 全碼電話 + 完整地址。
    ...（見 §10 套用 _mask_phone_num / 地址模糊化；本人接走判 o["external_taker_id"]==external_driver_id）
    return rows
```
> 不必新增 `go_open_*` 欄位——120 秒純用 `overflow_at` 算。

---

## 6. 接單鎖（atomic，決定 4）

**單句 atomic 共用鎖**，內部 + 外部共用同一個 SQL 形狀，用 `rowcount==1` 判唯一得主。

### 6.1 內部 `assign_order` 硬化（改 `database.py:1257`）
把現有「先 `SELECT ... WHERE status IN(...)` 後 `UPDATE`」改成**先 atomic 搶鎖、`rowcount` 決定再做後續**。關鍵改動：先對 `dispatch_orders` 下這句（針對溢單池路徑 needs_human_review；廣播路徑保留 broadcasting）：
```sql
UPDATE dispatch_orders
   SET status='dispatched', assigned_driver_id=?, taker_type='internal',
       dispatched_by=?, lead_credit_at=COALESCE(lead_credit_at,?),
       fee_at=COALESCE(fee_at,?), fee_driver_id=COALESCE(fee_driver_id,?), updated_at=?
 WHERE id=? AND assigned_driver_id IS NULL
   AND status IN ('broadcasting','needs_human_review')
```
- `cur.rowcount != 1` → 回 `False`（已被搶走/狀態不符），**不碰司機狀態、不記費**。
- `rowcount == 1` → 才往下：判司機 online、改 `drivers.state`（出班/揹娃娃/衝趟）、`_log_dispatch_fee`、清 signups。
> 這樣內部與外部用同一把「`assigned_driver_id IS NULL AND status=...`」鎖，杜絕 TOCTOU。司機 online/揹娃娃檢查移到搶到鎖之後（搶不到就不用檢查）；若搶到鎖但司機條件不符（極少），回滾這筆 UPDATE（同一個 `with _conn()` 交易內 raise → rollback）。

### 6.2 外部 `go_claim_order`（新，`database.py`）
```python
GO_COOLDOWN_SEC = 60

def go_claim_order(order_id, gid, conn=None):
    """539go 外部司機搶單。回 {ok, win, reason, phone?, ...}。內外共用同一把 atomic 鎖。"""
    now = _now()
    with _conn() as conn:   # 自開交易（搶單一定要獨立 commit）
        d = conn.execute("SELECT * FROM external_drivers WHERE id=?", (gid,)).fetchone()
        # 資格閘（任何一條不過 → 記 ineligible、回 reason，不搶）
        if not d or d["review_status"] != "approved":
            _go_claimlog(conn, order_id, gid, "ineligible", "not_approved", now); return {"ok": False, "reason": "未審核或停權"}
        if d["billing_status"] != "normal":
            _go_claimlog(conn, order_id, gid, "ineligible", "billing", now); return {"ok": False, "reason": "帳務異常(欠費/封鎖)"}
        # 同時只一張進行中
        busy = conn.execute("SELECT 1 FROM dispatch_orders WHERE external_taker_id=? AND status='dispatched' LIMIT 1", (gid,)).fetchone()
        if busy:
            _go_claimlog(conn, order_id, gid, "ineligible", "has_active", now); return {"ok": False, "reason": "你已有一張進行中的單"}
        # cooldown：上次接單後 60 秒內不能再接
        if d["last_claim_at"]:
            try:
                if (datetime.now() - datetime.fromisoformat(d["last_claim_at"])).total_seconds() < GO_COOLDOWN_SEC:
                    _go_claimlog(conn, order_id, gid, "ineligible", "cooldown", now); return {"ok": False, "reason": "剛接過單,請稍候再接"}
            except Exception: pass
        # 必須已開放滿 120 秒（避免外部搶內部還在 120s 內的單）—在 SQL 裡一起鎖
        cutoff = (datetime.now() - timedelta(seconds=GO_OPEN_SEC)).isoformat()
        cur = conn.execute(
            "UPDATE dispatch_orders SET status='dispatched', assigned_driver_id=?, "
            "taker_type='external', external_taker_id=?, go_claimed_at=?, updated_at=? "
            "WHERE id=? AND assigned_driver_id IS NULL AND status='needs_human_review' "
            "AND overflow_at IS NOT NULL AND overflow_at <= ?",
            (gid, gid, now, now, order_id, cutoff))
        if cur.rowcount != 1:
            _go_claimlog(conn, order_id, gid, "lost", None, now); return {"ok": False, "reason": "已被其他司機接走"}
        # 唯一得主：記費（計費點＝現在）、更新 last_claim_at、留痕
        _go_log_fee(conn, order_id, gid, now)                 # go_fees 記一筆 15（§12）
        conn.execute("UPDATE external_drivers SET last_claim_at=?, updated_at=? WHERE id=?", (now, now, gid))
        _go_claimlog(conn, order_id, gid, "win", None, now)
        _go_event(conn, order_id, gid, "claim_win", None, now)
        # 取得全碼電話回前端
        row = conn.execute("SELECT o.*, c.caller_number AS caller FROM dispatch_orders o LEFT JOIN calls c ON o.call_id=c.id WHERE o.id=?", (order_id,)).fetchone()
    full_phone = row["caller"] if (row and (row["source"] or "") in ("ai","line","phone")) else None
    return {"ok": True, "win": True, "order_id": order_id, "phone": full_phone, "pickup": (row["pickup_normalized"] if row else None), "note": (row["note"] if row else None)}
```
**計費點**：`_go_log_fee` 在搶到鎖當下就記（= 接單成功即計費，不必等完成載客）。
**cooldown / 一張進行中單**：在搶鎖前檢查（`external_drivers.last_claim_at`、`dispatch_orders.external_taker_id=? AND status='dispatched'`）。
**前端**：只送 `POST /api/go/{gid}/claim {order_id}` + 顯示「搶單中…」；成敗一律以後端回傳為準（`ok/win`），**前端不得自行顯示成功**。

---

## 7. 狀態機

對齊現有 `dispatch_orders.status`（英文枚舉，不動既有值）+ 新欄位 `taker_type`/`external_taker_id`/`go_claimed_at`。

| 流程狀態（中文） | `status` | 關鍵欄位 | 觸發 |
|---|---|---|---|
| 內部派遣中 | `broadcasting` / `pending_leader` | — | 既有 |
| 進溢單池 | `needs_human_review` | `overflow_at=now` | `sweep_expired_broadcasts`（既有，:978） |
| 溢單池等待(<120s) | `needs_human_review` | `overflow_at` 未滿 120s | 外部**看不到** |
| 539go 可接(≥120s 未接) | `needs_human_review` | `overflow_at<=now-120s` | `overflow_is_public`=True → `get_go_orders` 收得到 |
| 外部司機已接單／支援車輛前往中 | `dispatched` | `taker_type='external'`, `external_taker_id=gid`, `assigned_driver_id=gid`, `go_claimed_at`, `fee` 由 `go_fees` 記 | `go_claim_order` 搶到鎖 |
| 完成載客 | `completed` | — | `go_complete`：`UPDATE ... status='completed', dropoff_at=now`（費用不退） |
| 司機退回 | `needs_human_review`（回池）| 清 `assigned_driver_id/taker_type/external_taker_id/go_claimed_at`、`overflow_at` 保留或刷新 | `go_return`：作廢 `go_fees`（voided_at）+ `external_drivers.return_count+1` + 記原因 |
| 空車（客人沒到）| `cancelled` | 清 taker 欄 | `go_no_car`：作廢 `go_fees` + 記原因（照內部 `report_no_show` 精神，但外部不進空N佇列） |
| 派遣端取消 / 客人取消 | `cancelled` | — | 既有 `cancel_order`（:1370）；若該單已被外部接走 → 一併 `go_void_fee_by_order`（作廢外部費） |
| 系統結案（逾時銷單）| `cancelled` | — | 既有 `sweep_expired_overflow`（只作廢未接走的；已被外部接走的不在此列） |

**轉移 DB 動作（外部）**：
- **接單成功**（`go_claim_order`）：見 §6.2。
- **完成載客**（`go_complete(order_id, gid)`）：
  ```sql
  UPDATE dispatch_orders SET status='completed', dropoff_at=?, updated_at=?
   WHERE id=? AND external_taker_id=? AND status='dispatched'
  ```
  `rowcount==1` 才算成功；費用**不退**（接單成功就計費）；`_go_event(...,'complete')`。完成後外部接單頁該卡消失；溢單池該卡也移除（因 status≠needs_human_review/dispatched）。
- **退回**（`go_return(order_id, gid, reason)`，reason 必填）：
  ```sql
  UPDATE dispatch_orders SET status='needs_human_review', assigned_driver_id=NULL,
       taker_type=NULL, external_taker_id=NULL, go_claimed_at=NULL,
       overflow_at=COALESCE(overflow_at, ?), updated_at=?
   WHERE id=? AND external_taker_id=? AND status='dispatched'
  ```
  + `go_void_fee_by_order(order_id, gid, '退回')` 作廢該筆 `go_fees` + `external_drivers.return_count+1` + `_go_event(...,'return', reason)`。退回後回溢單池（內部/外部都再看得到）。
- **空車**（`go_no_car(order_id, gid, reason)`，reason 必填）：同退回但 `status='cancelled'`（不回池）+ 作廢費 + 記原因 + `_go_event(...,'no_car', reason)`。
- **派遣端／客人取消**：既有 `cancel_order(order_id)`（:1370）內補一段：若 `taker_type='external'` → 呼叫 `go_void_fee_by_order(order_id, external_taker_id, '客取消')`。

---

## 8. 登入 / 單一裝置 / 權限閘

### 8.1 外部司機登入
- 端點 `POST /api/go/auth/login {plate, password}` → `db.go_auth_login(plate, password)`（照 `auth_login` 寫：`_norm_plate` 大寫、pbkdf2 `_verify_pw`，**不開放自助註冊** `allow_register=False` 概念——查無此外部司機就回 401）。
- 驗證通過後**還要**檢查 `review_status` 不是 `rejected`（rejected 直接擋登入；pending/suspended 可登入但接單頁顯示「審核中/已停權」且不能接，§16）。
- 發 session：仿 `_make_session`，但用獨立記憶體 dict：
  ```python
  GO_AUTH_SESSIONS: dict[str,str] = {}   # token -> external_driver_id
  GO_ACTIVE_DEVICE: dict[str,str] = {}   # external_driver_id -> 目前有效 token
  def _go_make_session(gid, ua):
      tok = secrets.token_urlsafe(24)
      GO_AUTH_SESSIONS[tok] = gid
      GO_ACTIVE_DEVICE[gid] = tok
      db.go_register_device(gid, tok, ua)   # 持久化 go_devices：同司機舊列 is_active=0、插新列
      return tok
  ```
  cookie 用**不同名** `gosid`（與內部 `sid` 區隔，避免同瀏覽器互相覆蓋）：`resp.set_cookie("gosid", tok, httponly=True, max_age=86400, samesite="lax")`。
- `db.go_register_device(gid, tok, ua)`：`UPDATE go_devices SET is_active=0 WHERE external_driver_id=?` → `INSERT` 新列 `is_active=1, login_at=now`；同時 `UPDATE external_drivers SET active_device=?, last_login_at=? WHERE id=?`。

### 8.2 單一裝置（持久化 + 記憶體雙保險）
- 記憶體快速 gate：權限閘比對 `GO_ACTIVE_DEVICE.get(gid)`。
- **process 重啟後記憶體空** → fallback 查 DB `external_drivers.active_device`（或 `go_devices.is_active=1`）。建議 gate 邏輯：先查記憶體，記憶體沒有該 gid 就查 DB 補回 `GO_ACTIVE_DEVICE`（lazy rehydrate），再比對。
- 舊手機被取代 → gate 回 `409 {"ok":false,"error":"device-superseded","superseded":true}`；539go.html 照 `showSuperseded` 做全屏遮罩 + 「重新登入這支」。

### 8.3 權限閘（改 `main.py:_api_auth_gate`）
在現有 `seg=='driver'` 區塊**之後**、safe-default 之前，加 `seg=='go'` 分類：
```python
_GO_SELF_ACTIONS = {"feed","claim","complete","return","no-car","dialed","report","heartbeat","me",
                    "elder-trip","elder-trips"}
# 在 DEMO_MODE 之後的嚴格段：
if seg == "go":
    _gtok = request.cookies.get("gosid")
    gid = GO_AUTH_SESSIONS.get(_gtok) if _gtok else None
    # 單一裝置
    if _gtok and gid and _go_active_device(gid) not in (None, _gtok):
        return JSONResponse({"ok": False, "error": "device-superseded", "superseded": True}, status_code=409)
    if action in _GO_SELF_ACTIONS:
        if not gid:
            return _deny(401, "未登入")
        if gid != parts[3]:
            return _deny(403, "只能操作自己的帳號")
    return await call_next(request)
```
- `/api/go/auth/*` 走既有 public 前綴白名單：把 `"/api/go/auth/"` 加進 `_AUTH_PUBLIC_PREFIXES`（`main.py:109`）。
- `/api/admin/go/*` 自動被既有 `seg=='admin'` 規則涵蓋（需 `is_admin`），不用另寫。
- `_go_active_device(gid)`：先 `GO_ACTIVE_DEVICE.get(gid)`；沒有就查 DB `external_drivers.active_device`，補回快取。

---

## 9. PWA

照 `_MANIFEST`/`_SW_JS`/`/manifest.json`（`main.py:449-484`）+ `money` 子應用（`main.py:522-529` 的 `/money/manifest.json`，**獨立 scope 的最佳範本**）做：

```python
_GO_MANIFEST = {
    "name": "539go 支援司機", "short_name": "539go",
    "start_url": "/go", "scope": "/go", "display": "standalone",
    "orientation": "portrait-primary",
    "background_color": "#0E1320", "theme_color": "#06C167",   # 綠色，與內部黃色區隔
    "icons": [
        {"src": "/go/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/go/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}

@app.get("/go/manifest.json")
async def go_manifest(): return JSONResponse(_GO_MANIFEST)

@app.get("/go/sw.js")
async def go_sw(): return Response(_SW_JS, media_type="application/javascript")   # 可複用同一份極簡 SW

@app.get("/go/icon-192.png")
async def go_icon_192(): return FileResponse(Path(__file__).parent / "icon-go-192.png", media_type="image/png")
@app.get("/go/icon-512.png")
async def go_icon_512(): return FileResponse(Path(__file__).parent / "icon-go-512.png", media_type="image/png")
```
- `539go.html` `<head>` 內：`<link rel="manifest" href="/go/manifest.json">` + inline `if('serviceWorker' in navigator) navigator.serviceWorker.register('/go/sw.js');`（注意 SW 在 `/go/sw.js`，scope `/go`）。
- **`539go.html` 結構（三頁籤）**（照 `driver_app.html` 的 `.screen` + 底部 `.navi` 模式）：
  - 底部 nav：`接單`(🎯) / `敬老紀錄`(👴) / `我的`(🙂)
  - `#go-claim`（接單頁）：可承接溢單卡列表 + 進行中單卡。
  - `#go-elder`（敬老頁）：`renderElderNative` 等價 UI，打 `/api/go/{gid}/elder-trip(s)`。可直接從 `driver_app.html:1620 renderElderNative` 抽出共用 JS（複製該函式，把 fetch 路徑 `'/api/driver/'+DID` 改 `'/api/go/'+DID`）。
  - `#go-me`（我的頁）：姓名/手機/車牌/審核/帳務/本月接單數/基本費/每筆/應繳/登出。
  - 頂部 `const DID="{{GO_DRIVER_ID}}"`（注入 external_driver_id），所有 fetch `'/api/go/'+DID+'/...'`，身分靠 `gosid` cookie。
- 頁面路由：
  ```python
  @app.get("/go", response_class=HTMLResponse)
  async def go_root(request):
      gid = GO_AUTH_SESSIONS.get(request.cookies.get("gosid"))
      if not gid: return RedirectResponse("/go/login", status_code=302)
      html = (Path(__file__).parent/"539go.html").read_text(encoding="utf-8").replace("{{GO_DRIVER_ID}}", gid)
      return HTMLResponse(html)
  @app.get("/go/login", response_class=HTMLResponse)
  async def go_login_page(): return HTMLResponse(_login_html("go"))   # 見 §8（_login_html 要支援 kind='go'）
  ```
  > `_login_html(kind)`（`main.py:344`）目前支援 `"driver"/"admin"`。加一個 `kind=="go"` 分支：POST 改打 `/api/go/auth/login`、成功 redirect `/go`、標題改「539go 支援司機登入」、cookie 由後端設 `gosid`。若不想動 `_login_html`，就新增 `go_login.html` 檔，內容照 `_login_html` 結構改路徑。

---

## 10. 遮罩（電話 + 地址隱私）

### 10.1 電話
- **未接單前**：用既有 `db._mask_phone_num(num)`（`database.py:2821`，露前4末3，如 `0917-***-991`）。
- **接單成功後（本人）**：全碼（`go_claim_order` 回傳 `phone`；`get_go_orders` 對 `external_taker_id==gid` 那張回全碼）。
- 只有 `source ∈ ('ai','line','phone')` 的單才有真實來電號碼可露（radio/rush/reservation 沒有 → 顯示「無電話，請依無線電/地址聯絡」）。照 `get_overflow_orders:2849-2862` 的 `_call` 判定邏輯。

### 10.2 地址模糊化（未接單前不可露完整門牌）
**做法（純後端，不需額外 API）**：對 `pickup_normalized` 取「路名/區域」層級，砍掉門牌號。
```python
import re
def _fuzzy_pickup(addr: str | None) -> str:
    if not addr: return "（地址待補）"
    s = str(addr).strip()
    # 1) 取到「路/街/大道/段」為止，砍掉之後的門牌巷弄號
    m = re.search(r'^(.*?(?:路|街|大道)(?:[一二三四五六七八九十百\d]+段)?)', s)
    base = m.group(1) if m else s
    # 2) 去掉開頭縣市贅字保留地區感（可留「花蓮市」「吉安鄉」）
    return base + "附近"
```
- 範例：`花蓮縣花蓮市中山路二段123號` → `花蓮縣花蓮市中山路二段附近`；`花蓮市中華路50巷5號` → `花蓮市中華路附近`；地標型（`門諾醫院`）→ 命中不到「路/街」就回原字串 + 「附近」（`門諾醫院附近`）→ 符合「某醫院附近」的需求。
- 若 `pickup_normalized` 是「（聽無線電報地址）/（電話來電·待補地址）」這類佔位字串 → 直接顯示「上車地點待派遣台告知」。
- **進階（可選 v1.x）**：若有 `pickup_lat/pickup_lng`，用反查到「區級」更準，但需 geocode API（要花錢，MEMORY 強調自費）→ **v1 先用字串裁切法，不打 API**。
- 接單成功後 `get_go_orders` 對本人那張回完整 `pickup_normalized`（不模糊）。

---

## 11. 敬老

**對齊新版原生（§2.1 確認已是原生，非 iframe）。539go 沿用同一套表 + 同一批函式，不複製。**

- 後端：直接呼叫 `db.save_elder_trip(gid, dd)` / `db.get_elder_trips(gid, month)` / `db.update_elder_trip(gid, tid, dd)` / `db.delete_elder_trip(gid, tid)`。這些函式以 `driver_id` 為鍵、不檢查 driver 是否存在於 `drivers` 表（只寫 `elder_trips.driver_id`），**外部司機 id（`gx-...`）直接當 driver_id 寫進去即可**。
- 端點（`main.py`，薄包）：
  ```python
  @app.post("/api/go/{gid}/elder-trip")
  async def go_elder_save(gid, request): return db.save_elder_trip(gid, await _body(request))
  @app.get("/api/go/{gid}/elder-trips")
  async def go_elder_list(gid, month: str|None=None): return {"ok": True, "trips": db.get_elder_trips(gid, month)}
  @app.patch("/api/go/{gid}/elder-trip/{tid}")
  async def go_elder_update(gid, tid, request): return {"ok": db.update_elder_trip(gid, tid, await _body(request))}
  @app.delete("/api/go/{gid}/elder-trip/{tid}")
  async def go_elder_delete(gid, tid): return {"ok": db.delete_elder_trip(gid, tid)}
  ```
- 前端：複製 `driver_app.html:1620 renderElderNative` 那段（含卡別按鈕、車資、上/下車、中途點停等、本月補助進度、紀錄查詢），fetch 路徑改 `/api/go/{DID}/...`。
- **月底報表**：外部司機的敬老趟會自動進 `elder_filing(month)` 月結算（因 `elder_filing` 掃全 `elder_trips` JOIN `drivers`——但外部司機不在 `drivers` 表，`d.name/d.plate` 會是 NULL）。
  - ⚠️ **落差**：`elder_filing` 的 `LEFT JOIN drivers d` 對外部司機抓不到姓名/車牌（顯示成 id）。
  - **v1 處理**：外部司機敬老月結若要顯示姓名，`elder_filing`/`elder_export_csv` 的 JOIN 改成 `LEFT JOIN`（已是）+ 在 Python 端 fallback：name 為空時再查 `external_drivers`。或最簡單——v1 外部司機敬老**只在 539go『我的/敬老』頁自己看自己**（`get_elder_trips(gid)`），政府月結 CSV 是否含外部司機**待使用者確認**（§18）。

---

## 12. 計費

**規則**：基本費 500 + 每筆成功接單 15，無上限。本月應繳 = 500 + 本月有效接單數 × 15。所有 539go 單照表收（不抽趟資，只收派遣費）。

- 常數：`GO_BASE_FEE = 500`、`GO_PER_CLAIM = 15`。
- **計費點**：接單成功（`go_claim_order` 搶到鎖）即 `_go_log_fee(conn, order_id, gid, now)` → `INSERT INTO go_fees (order_id, external_driver_id, amount, at) VALUES (?,?,15,?)`。**不等完成載客。**
- **作廢（不計費）**：退回/空車/派遣資料錯/客人取消/後台手動 → `go_void_fee_by_order(order_id, gid, reason)`：`UPDATE go_fees SET voided_at=?, void_reason=? WHERE order_id=? AND external_driver_id=? AND voided_at IS NULL`。
- **本月有效接單數**：`SELECT COUNT(*) FROM go_fees WHERE external_driver_id=? AND voided_at IS NULL AND substr(at,1,7)=?`（本月，`YYYY-MM`）。
- 我的頁「本月應繳」：
  ```python
  def go_my_billing(gid, month=None):
      mon = month or _now()[:7]
      with _conn() as conn:
          n = conn.execute("SELECT COUNT(*) c FROM go_fees WHERE external_driver_id=? AND voided_at IS NULL AND substr(at,1,7)=?", (gid, mon)).fetchone()["c"]
      return {"month": mon, "claims": n, "base_fee": GO_BASE_FEE, "per_claim": GO_PER_CLAIM, "due": GO_BASE_FEE + n*GO_PER_CLAIM}
  ```
- 後台本月派遣費（全外部司機）：`go_month_fees(month)` → 每司機 `{name, plate, claims, due}` + 總計。

---

## 13. heartbeat / 防濫用

### 13.1 heartbeat
- 端點 `POST /api/go/{gid}/heartbeat` → `db.go_heartbeat(gid)`：`UPDATE external_drivers SET last_seen_at=? WHERE id=?` + `UPDATE go_devices SET last_seen_at=? WHERE external_driver_id=? AND is_active=1`。
- 前端：539go.html 每 20–30 秒打一次（接單頁 feed 輪詢時順便帶）。
- **逾時不活躍**：`now - last_seen_at > GO_HEARTBEAT_STALE_SEC(120)` 視為不活躍。**v1 只記錄、不限制接單**（接單頁可在卡片旁顯示「離線中」灰字提示，但不擋）。

### 13.2 防濫用規則（全部在 `go_claim_order` + 端點檢查）
| 規則 | 實作 |
|---|---|
| 同司機同時只一張進行中 | claim 前查 `dispatch_orders WHERE external_taker_id=? AND status='dispatched'`（§6.2） |
| 接單後 cooldown 不能立刻搶下一張 | `external_drivers.last_claim_at` + `GO_COOLDOWN_SEC=60`（§6.2） |
| 退回要填原因 | `go_return` reason 必填，空→`{"ok":false,"error":"請填退回原因"}` |
| 空車要填原因 | `go_no_car` reason 必填 |
| 退回次數過高後台可停權 | `external_drivers.return_count` 累加；後台看得到、可手動 `review_status='suspended'`（v1 不自動停權，自動停權列 v2） |
| 欠費/未審核/停權不能接單 | `review_status='approved' AND billing_status='normal'`（§6.2 + §8 gate） |
| 全部動作留痕 | claim→`go_claim_log`；dial/return/no_car/complete/report→`go_events`；費用→`go_fees`(含 voided) |

---

## 14. 後台 admin 功能

### 14.1 端點清單（`main.py`，走既有 `seg=='admin'` → 需 is_admin）
| 端點 | 函式 | 用途 |
|---|---|---|
| `GET /api/admin/go/drivers` | `db.go_list_drivers()` | 外部司機列表（含審核/帳務/退回次數/最後登入/在線） |
| `POST /api/admin/go/drivers` | `db.go_add_driver(name,phone,plate,vehicle)` | 新增外部司機（設預設密碼 0000、`review_status='pending'`） |
| `POST /api/admin/go/drivers/{gid}/review` `{status}` | `db.go_set_review(gid,status)` | 審核/停權/恢復/拒絕（approved/suspended/rejected/pending） |
| `POST /api/admin/go/drivers/{gid}/billing` `{status}` | `db.go_set_billing(gid,status)` | 帳務 normal/owing/blocked |
| `GET /api/admin/go/fees?month=` | `db.go_month_fees(month)` | 本月派遣費（每司機 + 總計） |
| `GET /api/admin/go/claims?month=` | `db.go_claims(month)` | 接單紀錄（win/lost/ineligible） |
| `GET /api/admin/go/returns?month=` | `db.go_returns(month)` | 退回 + 空車紀錄（含原因，從 `go_events` kind in return/no_car） |
| `POST /api/admin/go/fees/{fee_id}/void` `{reason}` | `db.go_void_fee(fee_id,reason)` | 手動作廢某筆派遣費 |

### 14.2 內部司機 App 溢單池顯示「支援車輛前往中」（決定 2，最小改動）

**Step A — 後端讓溢單單帶外部接走者資訊**（改 `get_overflow_orders`，`database.py:2829`）：
現有 JOIN 只認內部 `drivers`（`LEFT JOIN drivers d ON o.assigned_driver_id=d.id` 取 `taker_name`）。外部接走者在 `external_drivers`，所以 `taker_name` 會是 NULL。**最小改法**——在 Python 迴圈裡補：
```python
# get_overflow_orders 迴圈內(每筆 o)，在算完 taker_name 後加：
o["is_external"] = (o.get("taker_type") == "external")
if o["is_external"] and not o.get("taker_name") and o.get("external_taker_id"):
    # 補外部接走者名字（一次查；量小，或先抓全 external_drivers 成 dict 再 map）
    with _use_conn(conn) as c2:
        er = c2.execute("SELECT name FROM external_drivers WHERE id=?", (o["external_taker_id"],)).fetchone()
    o["taker_name"] = (er["name"] if er else "支援車輛")
```
> SELECT 已是 `o.*`，故 `taker_type`/`external_taker_id` 自動帶出，不用改 SQL 欄位清單。只在 Python 加 `is_external` 旗標 + 補名字。

**Step B — 前端徽章文案**（改 `driver_app.html`，**只動 3 行**）：
- **第 1136 行**附近，迴圈內已有 `const taken = !!o.taker_name;`，**新增一行**：
  ```js
  const ext = !!o.is_external;   // 🚗 外部支援車輛
  ```
- **第 1140 行**（`aibadge`），把：
  ```js
  <div class="aibadge">${taken?('🚕 '+o.taker_name+' 承接中'):(red?'🔴 逾 5 分待援 · 接走算衝趟':'🎯 溢單 · 待接')}</div>
  ```
  改成：
  ```js
  <div class="aibadge">${taken?(ext?('🚗 支援車輛前往中 · '+o.taker_name):('🚕 '+o.taker_name+' 承接中')):(red?'🔴 逾 5 分待援 · 接走算衝趟':'🎯 溢單 · 待接')}</div>
  ```
- **第 1145 行**（底部承接中註腳），把：
  ```js
  ? `<div ...>由 ${o.taker_name} 承接中 · 司機回程後消失</div>`
  ```
  改成：
  ```js
  ? `<div ...>${ext?'🚗 支援車輛前往中':'由 '+o.taker_name+' 承接中'} · 司機回程後消失</div>`
  ```
> 因管理員(班長/股東)也是看這個 `#overflow` 螢幕，**這一處改動同時涵蓋內部司機 + 後台管理員**。`admin_app.html` 不需改溢單顯示（它沒有溢單螢幕）。

### 14.3 `admin_app.html` 新增「🚗 539go」面板
- 加一個分頁/區塊（照現有 `.panel` 風格）：
  - 外部司機表格：姓名/手機/車牌/審核狀態/帳務/退回次數/最後登入/在線（last_seen 綠燈），每列「通過/停權/恢復/拒絕」鈕 → 打 `/api/admin/go/drivers/{gid}/review`。
  - 「➕ 新增外部司機」表單 → `POST /api/admin/go/drivers`。
  - 本月派遣費表（`/api/admin/go/fees`）+ 每筆「作廢」鈕。
  - 退回/空車原因清單（`/api/admin/go/returns`）。
  - 接單紀錄（`/api/admin/go/claims`，可折疊）。
- 資料載入照 admin_app 既有 fetch 模式（後台 3 秒輪詢或進頁載一次 + 手動刷新）。

---

## 15. 輪詢 / feed

- **539go 接單頁 feed**：`GET /api/go/{gid}/feed` 回：
  ```json
  {
    "ok": true,
    "me": {"name","plate","review_status","billing_status","month_claims","due","elder_native":true},
    "orders": [ /* get_go_orders(gid) 結果：未接=模糊地址+遮罩電話; 本人接走=全碼+完整地址 */ ],
    "active": { /* 這位外部司機進行中那張(若有)，含全碼電話/完整地址/完成載客/退回/空車鈕資料 */ },
    "server_time": "..."
  }
  ```
- **輪詢間隔**：539go 接單頁 **3–5 秒**（`setTimeout(loop, 4000)`），**刻意比內部 driver_app 的 1.5 秒慢**，避免外部司機一起壓垮 DB。heartbeat 搭 feed 一起送（每 2 次 feed 送一次 heartbeat ≈ 8 秒）。
- 接單成敗一律以 `POST /api/go/{gid}/claim` 回傳為準（前端「搶單中」→ 收到 `ok:true,win:true` 才切「已接單」畫面；`ok:false` 顯示 `reason`）。

---

## 16. 第一版驗收清單（逐條對應實作）

| # | 驗收項 | 對應實作 |
|---|---|---|
| 1 | 登入頁 | `GET /go/login` + `_login_html("go")`（§9） |
| 2 | 新手機取代舊機、要重登 | `_go_make_session` 覆寫 `GO_ACTIVE_DEVICE` + `go_devices.is_active`；gate 回 409 + `showSuperseded`（§8） |
| 3 | 接單頁 | `#go-claim` + `GET /api/go/{gid}/feed` + `get_go_orders`（§5,§15） |
| 4 | 敬老頁 | `#go-elder` + 4 條 `/api/go/{gid}/elder-trip(s)` 共用原生 `save_elder_trip` 等（§11） |
| 5 | 我的頁 | `#go-me` + `GET /api/go/{gid}/me` + `go_my_billing`（§12） |
| 6 | 溢單進池 120 秒才開放 | `overflow_is_public` + `get_go_orders` 用 `overflow_at<=now-120s`（§5） |
| 7 | 伺服器搶單鎖 | `go_claim_order` 單句 atomic + `rowcount==1`（§6） |
| 8 | 電話遮罩 | 未接 `_mask_phone_num`；接走本人全碼（§10.1） |
| 9 | 地址隱私遮罩 | `_fuzzy_pickup`（路名/區域 + 附近）（§10.2） |
| 10 | 接單後顯示全碼 | `go_claim_order` 回 `phone`；feed `active` 帶全碼（§6,§15） |
| 11 | 一鍵撥出（記點擊時間）| 前端 `<a href="tel:">` + `POST /api/go/{gid}/dialed` → `go_events kind=dial`（§13.2） |
| 12 | 溢單顯示「支援車輛前往中」 | `get_overflow_orders` 補 `is_external` + `driver_app.html` 改 3 行（§14.2） |
| 13 | 完成載客後結案 | `go_complete` → `status='completed'`，卡消失（§7） |
| 14 | 本月派遣費 | `go_fees` + `go_my_billing`（基本500+每單15）（§12） |
| 15 | 外部司機審核 | `external_drivers.review_status` + 後台 review 端點（§14.1） |
| 16 | 退回與空車不計費/可作廢 | `go_return`/`go_no_car` 作廢 `go_fees`（voided_at）（§7,§12） |
| 17 | 照表收費標示 | 接單頁/接單後都顯示「照表收費」固定字樣（前端寫死，§9 卡片） |
| 18 | 只審核通過+帳務正常可接 | `go_claim_order` 資格閘 + gate（§6.2,§8） |

> 額外（任務「防濫用/後台/heartbeat」）：cooldown(§6.2)、一張進行中(§6.2)、留痕(§13.2)、heartbeat(§13.1)、後台作廢/紀錄(§14.1) 全涵蓋。

---

## 17. 第二版 backlog（**v1 不做**，計畫末標記）

- GPS 附近單排序（需司機定位 + geocode/距離，會花 API 錢）
- 推播通知（FCM/Web Push）
- 外部司機評分系統
- 自動停權（退回率/差評達門檻自動 suspend）
- 線上付款（派遣費自動扣款/儲值）
- 車隊平台化（多車隊、抽成分潤、對外開放註冊）
- 電話代理號碼（不露司機/客人真實號碼，用中介號）
- 更公平搶單窗（排隊輪派/權重，而非純先搶先贏）
- 地址反查到「區級」用 geocode（v1 用字串裁切替代）
- 外部司機敬老月結併入政府 CSV（待結算規則確認，見 §18）

---

## 18. 風險 / 待使用者確認

1. **基準程式碼落差（已處理但需知會）**：任務「現有系統事實」是用 6/23 寫的，但敬老/單一裝置/連線/溢單 sweep 都已在 6/27-6/30 改版。本計畫已對齊 **`539mirror_0630j.tgz`**（6/30 今天）。**請確認 Codex 在 Mac `~/539taxi/` 直接對最新 production 開工**（不是對 `_prod_work` 或 6/23 鏡像）——否則會把已修好的東西改回舊版。`_prod_work` 敬老仍是 iframe，若誤用會做出錯的敬老接法。

2. **外部司機網域**：539go 要掛哪個子網域？（如 `go.539taxi.jinti.studio` 或 `539go.jinti.studio`）。需在 Cloudflare Tunnel 加子網域（照 MEMORY `nanchang-ops-map` 的 3 步）。**目前 `/go` 路徑與內部同一個 FastAPI app 共存**——若要獨立子網域，gate 裡可加 host 判斷（照 `cost.` 子網域模式，`main.py:144`）。請確認網域名 + 是否需要 host 級隔離（像 `cost.` 那樣只放行特定路徑）。

3. **外部司機敬老的法規/結算歸屬**：外部司機刷的敬老卡，補助/抽成是否算進 539（南昌/花蓮）公司的政府月結 CSV？還是外部司機只是自用記錄、結算各自處理？這決定 `elder_filing`/`elder_export_csv` 要不要含外部司機（§11 落差）。**v1 暫定外部司機敬老只在 539go 內自看，不併入政府 CSV**，待您確認。

4. **「照表收費」與派遣費的金流**：外部司機照表向客人收車資（539 不抽車資），只收派遣費（500底+15/單）。派遣費**怎麼向外部司機收**？（月底結帳人工收？還是先記帳 `billing_status='owing'` 欠費擋接單？）v1 只記帳 + 後台看 + 手動標欠費，**不做自動扣款**。請確認收款流程。

5. **退回率自動停權門檻**：`return_count` 多少算「過高」？v1 只累計 + 後台手動停權，自動門檻列 v2。若您要 v1 就自動（如單月退回≥5 自動 suspend），請給數字。

6. **cooldown / 開放秒數可調？**：`GO_OPEN_SEC=120`、`GO_COOLDOWN_SEC=60`、`GO_HEARTBEAT_STALE_SEC=120` 先寫死常數。若要後台可調，改用 `get_setting('go_open_sec', '120')` 模式（照 `broadcast_window_sec`）。請確認 120 秒是否固定。

7. **單一裝置 cookie 共存**：539go 用 `gosid`、內部用 `sid`，同瀏覽器可同時各自登入（一個司機可能同時是內部 + 外部?）。若同一人不該同時兩邊，需額外規則。v1 視為**不同身分、可共存**。

8. **icon / 視覺**：539go 先給綠色 theme（`#06C167`）區隔內部黃色。需要您給 539go logo/icon，否則先複用既有 icon 標 TODO。

9. **外部接走者寫進 `assigned_driver_id`**（§4.1 設計）：為了讓既有「`viewer==assigned_driver_id` 露全碼」「溢單 JOIN」最少改動，外部接單時 `assigned_driver_id` 也寫成 `gx-...`。**風險**：任何既有以 `assigned_driver_id` JOIN `drivers` 的查詢，對外部單會抓不到（顯示空）。Codex 實作時要 `grep -n assigned_driver_id database.py` 全庫逐一驗證。我已先盤點（6/30 鏡像）：

   - ✅ **內部司機派遣費/趟次統計安全**：`driver_stats`（`database.py:2420+`）的 `month_dispatch` 來源是 `dispatch_fee_log`（`WHERE voided_at IS NULL` + `fee_driver_id==did`，line 2447），**不是** `assigned_driver_id`。因此只要 539go 外部接單**只記 `go_fees`、絕不呼叫 `_log_dispatch_fee`**（§12），外部單就不會污染任何內部司機的派遣費/趟次。`trips`/`log_trip`（`database.py:2186`）外部單也不要寫。**這是硬性約束。**
   - ⚠️ **要 audit 的 JOIN（顯示層，外部單 driver_name 會 NULL）**：`database.py:1909/1912`、`2942/2946`、`3059`、`3077`（後台/班長訂單列表、來電歷史等 `LEFT JOIN drivers ON assigned_driver_id`）。這些對外部單會顯示空名字——若要正確顯示，比照 §14.2 在 Python 端 fallback 查 `external_drivers`，或標 TODO（後台訂單列表 v1 可接受顯示 id）。
   - ⚠️ **要確認「載客中/進行中單」helper 不誤判**：`get_active_order`/`driver_is_carrying`/`complete_active_orders` 等（`database.py:2112/2234/2312/2328`）都是 `WHERE assigned_driver_id=? AND status='dispatched'`。傳入的 `?` 是內部 driver_id 時不會撈到外部單（外部單 `assigned_driver_id='gx-...'`），**內部司機安全**；但**不要**讓任何內部流程（如下線自動完成 `complete_active_orders`、`offline`）用空泛條件掃到外部單。外部單的完成/退回一律走 §7 的 `go_*` 函式（都帶 `external_taker_id=?` 條件），不共用內部 helper。
   - Codex 發現任何上述以外的衝突，回報後再決定。
