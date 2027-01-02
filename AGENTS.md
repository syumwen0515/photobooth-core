# AGENTS.md — AI 代理開發指引

本文件供 AI 代理（Claude Code 等）在此專案工作時參考。說明如何執行專案、程式碼慣例、架構決策，以及禁止事項。

安裝與常見操作請先看 [`README.md`](README.md)；正式服務部署見 [`deploy/README.md`](deploy/README.md)；API、設定、備份、安全性與功能細節在 [`docs/`](docs/)。

文件分工：README 只放簡介、快速開始、常見操作與故障排除，細節寫進 `docs/` 對應的檔案，完成的改變寫進 [`CHANGELOG.md`](CHANGELOG.md)，決定的原因寫進本文件的決策表。同一件事只寫在一個地方，其他地方用連結。新增或修改 API、環境變數時，同步更新 `docs/api.md`、`docs/configuration.md`（`tests/test_docs.py` 會檢查）。

## 目錄

- [開發協作（V2.0 試行）](#開發協作v20-試行)
- [技術棧](#技術棧)
- [執行專案與驗證](#執行專案)
- [目錄結構與關鍵檔案](#目錄結構與關鍵檔案)
- [程式碼慣例](#程式碼慣例)
- [安全性規則](#安全性規則)
- [常見工作模式](#常見工作模式)
- [前端修改](#前端修改)
  - [本地第三方 JS](#本地第三方-js)
  - [CSP 外部資源白名單](#csp-外部資源白名單)
  - [CSP Nonce](#csp-nonce)
  - [深色與淺色模式](#深色與淺色模式)
  - [多語系](#多語系-i18n)
  - [視覺語言](#前端視覺語言)
- [架構決策歷史](#架構決策歷史)
- [不需要做的事](#不需要做的事)

---

## 開發協作（V2.0 試行）

本節是所有代理共用的協作規則，只寫在這裡，其他文件用連結。完整的試行規範由專案擁有者保存，不在 repo；本節與它不一致，或規則互相衝突時，暫停受影響的工作，列出衝突請擁有者裁決。兩個試行 PR 都完成後停止新增試行工作並回顧，由擁有者決定是否正式採用。

**可以直接做，事後回報**（都在 Draft PR 內）：合約內的缺陷、必要測試與文件；原因已確認、低風險且不改產品政策的小修正；不放寬斷言的測試修正；同步已核准的基底、解決不改變語義的衝突、重新執行必要檢查。行數少不等於低風險。

**先取得擁有者核准**：
- 授權、MFA、隱私或保存政策；資料格式、還原或退版的語義；重大架構或支出；合約以外的功能；新增依賴
- 新增、放寬或展延漏洞例外；刪除、略過或放寬測試；修改 CI 通過條件或 GitHub 管理設定
- 合併或關閉 PR、部署、公開敏感證據

**合約與審查**：

| | 低風險 | 高風險 |
|---|---|---|
| 開發前 | PR 內一頁合約：目標、非目標、base/head、風險、驗收、已知限制、回退 | 同左，另列入口、狀態、中斷點、平台與版本；先經 ChatGPT 前置審查與擁有者核定 |
| 獨立審查 | 預設 1 輪 | 預設 2 輪，第 2 輪只複核差異與受影響的入口 |

- 優先 200 行內的小 PR；產品程式新增加刪除超過 800 行時評估拆分，不拆要說明理由並申請例外。不因行數減少測試
- 預設輪數後仍有阻擋時，檢討原因、拆分或縮小範圍，不機械式增加輪數；重大新證據不受輪數限制。合約核定後要增加要求，須附證據由擁有者裁決
- Codex、GitHub 自動審查與 CI 是補充證據，不取代獨立驗收；沒有執行的審查寫「未執行」，不寫成 PASS。低風險 PR 預設不需要額外的 Codex 審查，但測試、CI、交付證據與上表的獨立審查都不能因此省略
- Codex 的 PASS 不是合併或部署的授權；`REQUEST_CHANGES` 依嚴重程度、既有授權與合約的退出條件處理。Codex CLI 的重試次數和上表的審查輪數分開計算，也不得因額外審查擴張需求或開啟新的修正循環
- 問題記錄編號、原因、首次出現的 SHA、證據、影響、最小修正、驗收證據與狀態（`OPEN`／`FIXED`／`VERIFIED`／`DEFERRED`／`ACCEPTED`／`UNKNOWN`）。無法確認寫 `UNKNOWN`；`ACCEPTED` 只能由擁有者核准，不等於已修正
- 發現新的 P0／P1 或證據充分的重大安全風險時，暫停受影響的整合與發行並立即通報，不自行擴大產品改動
- CI 第一次失敗的紀錄要保留，不重跑到通過為止

**兩道關卡**，都由擁有者決定：
- Gate A（合併），以下全部符合才算通過：
  - 必要驗收條件都有實際的驗證證據，只說明「已完成」不算
  - 阻擋合併的問題都已修正並驗證（`VERIFIED`）
  - 獨立審查與必要 CI 的證據都對應最終的 commit SHA
  - 剩餘風險與已知限制都已列出
  - 已知失敗要例外接受時，由擁有者針對具體版本、範圍、證據、原因與後續處置裁決；代理不得自行豁免必要檢查，例外也不算檢查通過
- Gate B（正式部署）：所有部署阻擋、漏洞例外與正式主機驗收都達成。通過 Gate A 不代表通過 Gate B，有限期開發例外也不是部署許可，既有部署條件不變；GitHub 的 Windows 虛擬機不等於正式主機

**交付與公開範圍**：交付以 PR 說明為主，不固定附 ZIP、完整 patch 或雜湊清單。repo 是公開的：未修正弱點的細節與重現條件、敏感日誌和任何秘密，不放進 PR、commit、CI 輸出或本文件，只放擁有者授權的非公開文件；不可先提交再刪除。

---

## 技術棧

| 層次 | 技術 |
|------|------|
| Runtime | Python 3.12 以上（CI 測試 3.12 與 3.14；Linux 系統 Python，Windows 可使用內嵌 Python）|
| Web 框架 | FastAPI + Uvicorn |
| 即時通訊 | WebSocket（FastAPI 原生）|
| 檔案監聽 | Watchdog |
| 圖片處理 | Pillow + numpy（Pillow 操作必須用 `run_in_executor` 非同步化；numpy 僅用於模板透明槽位偵測）|
| 外網連線 | pyngrok；Cloudflare Tunnel（cloudflared 子程序）|
| LINE 整合 | line-bot-sdk v3 |
| 前端 | 純 HTML + Axios（本地檔案，無建置工具）；各頁樣式以頁面內 CSS 維護 |

---

## 執行專案

```bash
# Linux — 首次執行會建立 .venv 並安裝依賴
cd /path/to/photobooth-core
./start.sh

# Linux 開發模式（自動重載 + 送出未壓縮的頁面）
source .venv/bin/activate
cd backend
RELOAD_ADMIN_HTML=true python -m uvicorn app.main:app --no-proxy-headers --reload --host 0.0.0.0 --port 8000
```

```powershell
# Windows — 使用內嵌 Python
cd backend
..\python\python.exe -m uvicorn app.main:app --no-proxy-headers --host 0.0.0.0 --port 8000

# 開發模式（自動重載 + 送出未壓縮的頁面）
$env:RELOAD_ADMIN_HTML="true"
..\python\python.exe -m uvicorn app.main:app --no-proxy-headers --reload --host 0.0.0.0 --port 8000

# 生產部署（敏感 Token 透過環境變數注入，不落盤）
$env:PRODUCTION_MODE="true"
$env:SECURE_COOKIES="true"
$env:PUBLIC_BASE_URL="https://photo.example.com"
$env:NGROK_AUTHTOKEN="your_ngrok_token"
$env:LINE_CHANNEL_SECRET="your_line_secret"
$env:LINE_CHANNEL_ACCESS_TOKEN="your_line_token"
..\python\python.exe -m uvicorn app.main:app --no-proxy-headers --host 0.0.0.0 --port 8000
```

`start.sh` / `start.bat` 以 `PORT` 環境變數指定監聽埠（預設 8000）。回歸測試位於 `backend/tests/`，於 `backend/` 下執行 `python -m pytest -q tests`。效能量測在 `backend/benchmarks/`，用法見該資料夾的 README；正式主機的驗收工具見 [`docs/acceptance.md`](docs/acceptance.md)，門檻、最少樣本與案例只寫在 `backend/tools/acceptance_rules.json`，改了之後用 `tools/acceptance.py matrix` 更新手冊裡的表格。

`PRODUCTION_MODE=true` 時啟動必須設定 `SECURE_COOKIES=true`、HTTPS `PUBLIC_BASE_URL` 和單一 worker；此檢查不驗證代理 TLS 或公開網路。多個 worker 與重複啟動在任何模式都會被拒絕（`storage_lock.py`、`lifecycle._require_single_worker()`）。`deploy/` 是 Linux／Windows 服務與營運範本，實際監控、告警、加密備份及定期還原演練須由營運方設定。以 CLI 備份與還原前須停止服務與照片寫入（服務執行中 CLI 還原會被拒絕；後台備份／還原會自行處理）；不自動刪照。

啟動必須停用 Uvicorn 代理標頭處理（`--no-proxy-headers`），以保留原始連線來源供 `get_client_ip()` 判斷；其他部署框架亦不得先改寫 ASGI client。`TRUSTED_PROXY_IPS` 只列明確可信的直接反向代理 IP，代理必須在 `X-Forwarded-For` 覆寫或附加真實來源，服務從右邊往左取第一個非可信代理的位址；多層代理須全部列入 `TRUSTED_PROXY_IPS`。此選項亦停用 `X-Forwarded-Proto`：TLS 終止於代理時應確認絕對 URL／轉址（必要時由代理改寫 `Location`），並啟用 `SECURE_COOKIES`。

語法檢查（不執行應用，只做靜態分析）：
```bash
python -m compileall -q app && echo OK
```

---

## 目錄結構與關鍵檔案

```
backend/app/
├── main.py          ← 只負責組裝：建立 app、掛 middleware、靜態目錄與 routes/ 的路由
├── config.py        ← 所有常數與環境變數的唯一來源
├── environment.py   ← 讀取環境變數：收集所有錯誤後一次列出（ConfigurationError），可容忍的錯誤放進警告
├── routes/          ← API 與頁面路由，一個功能一個檔案（每個檔案提供 router）
│   ├── pages.py  live.py  system.py        ← 頁面／WebSocket／狀態與健康檢查
│   ├── mfa.py                              ← 兩步驟驗證：登入第二步、設定、更換與重設
│   ├── accounts.py  settings.py  logs.py  reset.py  backups.py  ← 後台帳號、參數、日誌、重置、備份還原
│   ├── site.py  gallery.py  incoming.py    ← 網站外觀與內容／公開相簿／拍攝照片
│   ├── stats.py                            ← 活動統計／儲存空間狀態
│   ├── ngrok.py  cloudflare.py  line.py    ← 對外連線
│   └── pickup.py  pickup_admin.py  selfie.py  templates.py  ← 取件／取件授權的狀態、停用、補發與確認／客人自拍／模板管理
├── schemas.py       ← 所有 request body 的 Pydantic 模型
├── route_security.py ← 所有路由的安全分類與執行前的檢查；沒有登記的一律拒絕
├── step_up.py       ← 重要操作的再次驗證：每次驗證 `every_time`、10 分鐘範圍 `within(scope)`
├── web.py           ← 路由共用工具：require_auth()、confirm_password()、讀上傳、get_html()、靜態檔
├── page_minify.py   ← 送出頁面前壓縮混淆（開發模式除外）
├── middleware.py    ← 所有 HTTP middleware；install() 決定執行順序
├── lifecycle.py     ← 啟動／關閉、背景工作、資料夾監聽、正式環境檢查
├── app_state.py     ← 共用執行狀態：日誌、操作紀錄、setting()、備份／還原工作、維護模式
│
├── request_security.py ← 客人真實 IP、可信代理、IP 白名單、Origin、CSRF
├── rate_limits.py   ← IP 速率限制（各用途分開計數）
├── scan_guard.py    ← 掃描探測偵測與暫時封鎖
├── auth.py          ← 密碼雜湊（PBKDF2）、Session、帳號 CRUD；寫入帳號一律經 `edit_accounts()`，撤銷與寫入的先後由 `revocations` 決定
├── auth_errors.py   ← 帳號、鎖與 MFA 例外對應的 HTTP 回應（路由不必各自處理）；422 與錯誤訊息不含敏感內容
├── storage_lock.py  ← storage 的使用權：服務、CLI 備份與還原、清除資料互斥，並擋下重複啟動；鎖的取得順序寫在檔案開頭
├── clear_data.py    ← 清除上一場活動的資料（first_run_setup.bat 只呼叫它，不自己刪檔案）；新增 storage 檔案時要加進 `_GROUPS`
├── account_lock.py  ← 跨程序的帳號檔案鎖（服務、伺服器指令與還原共用）
├── private_dir.py  windows_acl.py ← 受保護資料夾：建立、讀寫與權限檢查（Linux／Windows）
├── master_key.py    ← MFA 主金鑰與驗證器金鑰的加解密
├── mfa_codes.py     ← 驗證碼、復原碼與設定授權碼的計算（不讀寫檔案）
├── mfa_accounts.py  ← 開啟、驗證、更換、關閉與重設；所有會改變帳號的 MFA 規則
├── mfa_limits.py    ← 錯誤次數限制與總覽的安全提醒
├── mfa_tickets.py   ← 登入到一半的憑證、尚未確認的金鑰、復原碼換手機的授權、已通過的再次驗證
├── hash_queue.py    ← 核對復原碼的背景執行緒（一次一個、限制排隊）
│
├── photo_deletion.py ← 後台刪除照片：提交點登記（子帳號的數量限制）、背景刪除檔案
├── photo_library.py ← 照片共用流程：receive()（相機）、save_and_publish()（上傳與自拍）、publish()（取件碼 + 通知）、delete_photos()、列出檔案
├── photo_events.py  ← 新照片通知：同一張照片只通知後台一次
├── pickup_access.py ← 取件授權的目前狀態與每一種變更的寫入順序；所有取件入口都由 locate() 判斷
├── pickup_arrivals.py  ← 照片到達之後、發碼之前的紀錄：重新啟動後仍然知道屬於哪一個場次
├── pickup_clock.py  ← 主機時間有沒有往回調或突然往前跳；期限只能用它的 `read()` 判斷
├── pickup_sessions.py ← 限時場次、移動照片與單張期限：可不可以做、需要哪一種再次驗證
├── file_times.py    ← 檔案最後一次有任何改變的時間（Linux 的 ctime、Windows 的 ChangeTime），以及磁碟支不支援；可直接執行來檢查
├── pickup_data.py   ← 取件授權的資料模型與「現在能不能取件」的規則（不讀寫檔案）
├── gallery_restore.py ← 還原時合併公開相簿的隱藏名單：無法確認的照片先隱藏，關閉中的相簿維持關閉
├── pickup_recovery.py ← 啟動、遺失、損壞、退版與還原時，由手上的檔案決定每筆授權的狀態（只計算）
├── pickup_records.py ← 受保護資料夾裡的確認紀錄與歷史取件碼
├── pickup_revocation.py ← 子帳號停用取件的次數限制（和 photo_deletion 的刪除次數分開）
├── pickup_cli.py    ← 離線指令 prepare-downgrade：退回舊版之前停止所有取件
├── intake_gate.py   ← 收件、發布與授權變更和還原、重置互斥
├── pickup_codes.py  ← 取件碼產生、查詢與猜錯暫停；`code_by_file` 是取件授權的副本，不決定能不能取件
├── photo_stats.py   ← 活動統計：每日張數、取件率、版型使用（不存取件碼）
├── storage_space.py ← 磁碟剩餘空間：過低提醒與暫停自拍的共用判斷
├── watcher.py       ← Watchdog 監聽 incoming/（新增與改名），寫入完成後呼叫 on_photo
├── realtime.py      ← 後台 WebSocket 連線管理（manager、photo_announcer）
├── thumbnails.py    ← 縮圖、浮水印、可快取的圖片回應
├── photo_metadata.py ← 取件下載前移除照片中繼資料（不重新編碼，只重組檔頭）
├── template_store.py ← 自拍模板中繼資料
├── services/        ← 同步 CPU 工作（由路由以 run_in_executor 呼叫）
│   ├── template_service.py   ← 模板 Alpha 透明槽位偵測
│   └── composite_service.py  ← 照片裁切、貼槽位、模板疊合、JPEG 輸出
│
├── site_settings.py ← 公開相簿、公告、自拍開關、首頁文字、字型的設定讀寫（含快取）
├── connection_settings.py ← ngrok、Cloudflare、LINE 的設定讀寫與公開網址
├── runtime_settings.py ← 後台可即時調整的設定（環境變數優先、驗證上下限）
├── settings_record.py ← 上次確認過的系統參數（受保護資料夾）：設定檔損壞或遺失時沿用，不退回較寬鬆的預設值
├── settings_cli.py  ← 伺服器上查看／重設系統參數（被擋在後台外時 reset-access）
├── tunnels.py       ← ngrok 與 Cloudflare 共用的啟動／停止、重開後恢復、中斷重試與狀態（只從這裡操作通道）
├── event_mode.py    ← 活動模式與正常結束紀錄的格式與查核（何時採用由 tunnels.py 決定）
├── leftover_process.py ← 辨認並結束服務當掉後還在執行的通道程序（編號加啟動時間，只處理這份安裝的）
├── ngrok_manager.py ← pyngrok 隧道生命週期（含 Traffic Policy 即時更新、程序存活檢查）
├── ngrok_policy.py  ← 後台編輯的 ngrok Traffic Policy YAML：驗證、儲存、範本
├── cloudflared_manager.py ← Cloudflare Tunnel：cloudflared 子程序、輸出解析（網址／ingress）、下載驗證
├── line_bot.py      ← LINE Webhook handler（stateless，透過 init() 注入依賴）
│
├── backup.py        ← 備份／驗證／還原 CLI（可加密，自動辨識加密檔）
├── backup_outputs.py ← 指令列備份與金鑰的輸出位置：保留位置、覆寫規則、不覆蓋的提交方式；新增 storage 以外的資料夾時要加進 `_reserved`
├── backup_crypto.py ← 備份串流認證加密（AES-256-GCM 分段 STREAM 構造）
├── backup_jobs.py   ← 後台建立加密備份的工作管理：期限內可重複下載、手動或逾時刪除
├── backup_keys.py   ← 每份備份專屬的 .pbkey 金鑰檔格式（伺服器不保存金鑰）
├── storage_jobs.py  ← 備份、還原、重置一次只執行一個的檢查，以及確認後停止備份
├── restore_jobs.py  ← 後台上傳、驗證待還原備份的狀態管理
├── restore_flow.py  ← 後台還原流程：維護模式、替換 storage、重新載入狀態
├── persistence.py   ← JSON 原子寫入，Windows 上替換被拒絕時有限次重試；讀不出來的設定檔記錄在 damaged_files()，原檔保留到重新儲存
├── settings_files.py ← 啟動與還原後讀過每個設定檔，找出壞掉的檔案
├── append_log.py    ← 只增不改的紀錄檔增量讀取（系統日誌與操作紀錄共用，閒置後釋放記憶體）
├── log_store.py     ← 系統日誌檔：寫入前遮蔽敏感值、輪替、後台篩選／分頁／匯出
├── audit_log.py     ← 後台操作紀錄（JSON Lines、輪替、id 游標分頁、CSV 匯出）
├── request_limits.py ← HTTP request body 限制
├── origins.py       ← 來源（scheme://host:port）格式檢查，環境變數與後台設定共用
├── errors.py        ← public_error()：給後台看的錯誤訊息，不含伺服器路徑
└── templates/       ← 純靜態 HTML，第一次讀取後快取於記憶體
    ├── app.html     ← 客戶自拍頁（/app）
    ├── index.html   ← 公開首頁（Hero + Gallery 雙區塊 scroll-snap + 系統公告浮窗）
    ├── admin.html   ← 管理後台外殼，只列出要引用的檔案
    ├── admin/       ← 後台內容：sidebar.html、pages/<頁面 id>.html、css/、js/（載入時併入 admin.html）
    ├── login.html
    ├── download.html
    ├── pickup.html  ← 網頁取件：輸入取件碼（/pickup → POST /api/pickup → /download/{code}）
    ├── partials/mfa_setup.js ← 驗證器 QR code 與復原碼的顯示、下載（登入頁與後台共用）
    ├── partials/web_font.html ← 以腳本加入網頁字型（所有頁面共用）
    ├── partials/storage.html ← `window.pbStore`：瀏覽器禁止儲存時改放記憶體（所有頁面，須在其他腳本之前）
    ├── partials/public_theme.html ← 深淺色模式共用片段（/app、/pickup、/download、/login、封鎖頁）
    └── vendor/      ← 本地第三方 JS（axios 供登入頁與後台、qrcode-generator 供 /app）
```

`storage/` 目錄由程式自動建立，不應納入版本控制（`accounts.json` 含密碼雜湊，`line_config.json` 含 API Token）。

網站圖示存於 `storage/favicon.ico`，由管理員在後台「網站 → 首頁外觀」上傳；`/favicon.ico` 對外提供目前圖示，尚未上傳時回傳 204。上傳接受 PNG（轉成多尺寸 ICO）或有效 ICO，最大 1 MiB；系統重置會移除圖示。iPhone 的 `/apple-touch-icon*.png` 由同一個檔案產生，不另外存檔。

**縮圖快取命名規則：**
- 管理端縮圖：`storage/thumbs/{filename}.thumb.webp`（含原始檔名）
- 公開縮圖（含浮水印）：`storage/thumbs/pub_{md5(filename)}.webp`（hash 命名，避免中文/特殊字元相容問題）
- 新照片寫入完成後由 `lifecycle._handle_watched_photo()` 觸發 `_prewarm_thumbs()`（一次一張）；縮圖一律經 `_write_thumb()` 原子寫入；後台與取件的縮圖用 `ensure_photo_thumb()`，縮圖的修改時間等於照片的才算有效。首頁底圖用 `Cache-Control: no-cache` + ETag，網址不加時間戳

**公開相簿設定：**
- `storage/gallery_config.json` — `{"enabled": false, "watermark_text": "..."}` （預設值定義在 `config.py` 的 `GALLERY_CONFIG_DEFAULTS`）
- 浮水印文字變更時，呼叫 `invalidate_public_thumbs()` 刪除所有 `pub_*.webp`；啟動時 `sync_wm_font_cache()` 比對 `THUMB_DIR/wm_font.marker`，浮水印字型改變也會清快取；`/api/gallery` 回應帶 `wm_version`（`md5(浮水印文字|字型路徑)` 前 8 碼），前端縮圖 URL 帶 `?v={wm_version}` 使瀏覽器快取同步失效

- `storage/gallery_hidden.json` — 不公開的照片檔名；刪除照片時一併移除

- `storage` 旁邊的 `.storage.lock`（使用權）與 `.storage.restoring.json`（替換途中才有）、`.storage.restore-work/`（還原的暫存，啟動時清空）—— 載入模組時不可建立 `storage` 的資料夾，要等服務取得使用權後由 `config.create_storage_dirs()` 建立

- `LOG_DIR` 的 `tunnel-revoked-*.json`（檔名依受保護資料夾的路徑） — 下面的紀錄無法更新時，註明哪一次啟動授權已經結束、活動模式已經結束，或正常結束的紀錄已經用過
- `LOG_DIR` 的 `tunnel-process-*.json` — 下面的紀錄無法更新時，記下執行中的通道程序，服務當掉後才找得到並結束它
- 受保護資料夾的 `tunnel-state.json` — admin 核准啟動的通道、當時設定的指紋、上次的網址、活動模式、正常結束紀錄與通道程序的編號，由 `tunnels.py` 寫入；不在 `storage/` 內，備份帶不走。舊版的 `storage/tunnel_state.json` 只用來提醒，不會據此啟動

**取件授權：** `storage/pickup_access.json`、`storage/photo_codes.json`（副本）與受保護資料夾的 `pickup-guard.json`、`pickup-ledger.json`、`pickup-clock.json`、`pickup-arrivals.json`。各檔案以誰為準、寫入順序與中斷時的處理只寫在 `docs/configuration.md`「取件授權的檔案」

**活動統計：**
- `storage/photo_stats.json` — 各日張數、取件數與版型使用次數；系統重置會清除，刪除照片不會減少已累計的張數

**壞掉的設定檔：**
- 系統參數例外：安全設定不能採用時沿用上次確認過的，見 `runtime_settings.py` 開頭；不可改回「忽略無效的項目」
- 設定檔一律用 `persistence.read_json(path, valid)` 讀取；讀不出來時使用預設值並登記，後台總覽會顯示警告（`/api/admin/storage-status` 的 `damaged_files`）
- 原檔留在原處，直到那項設定重新儲存才移到 `storage/damaged/`；不進備份，系統重置會刪除。新增設定檔時要加進 `settings_files._LOADERS`

**系統公告：**
- `storage/announcement_config.json` — `{"enabled": false, "content": ""}`（預設停用，Markdown 內容最多 800 字）
- 管理 API 為 `/api/admin/announcement-settings`，公開 API `/api/announcement` 僅回傳經 HTML allowlist sanitizer 清理的 Markdown；訪客關閉後，同一則內容不再顯示，內容改變（`version` 不同）才會再出現；重置系統會清除此設定

---

## 程式碼慣例

### 新增路由
1. 路由寫在 `routes/` 對應功能的檔案，用該檔的 `router`；新增檔案時加進 `main.py` 的 `ROUTE_MODULES`。`main.py` 不放功能實作
2. Pydantic 模型定義在 `schemas.py`；需要認證的路由呼叫 `web.require_auth(pb_session)`，回傳 `username`；僅 admin 用 `web.require_super_admin()`
3. 管理員路由路徑前綴為 `API_ADMIN_PREFIX`（`/api/admin`），從 config.py import
4. 回傳型別標註 `Dict[str, Any]` 或具體型別
5. **每個「方法 + 路由」（含公開功能、WebSocket 與靜態目錄）都要在 `route_security.ROUTES` 加一行**，寫明處理函式、帳號權限與再次驗證的類別，並重新產生 `docs/admin-api.md` 的清單（`python -m app.route_security`）。漏了會回 403，`tests/test_route_security.py` 也會失敗
6. 需要再次驗證時接上 `Depends(step_up.every_time)` 或 `Depends(step_up.within(範圍))`，並把得到的 permit（每次驗證的由 `confirm()` 回傳）交給 `web.sensitive_change()` 或 `auth.edit_accounts()`；要不要驗證得看當下狀態時登記為 `DEPENDS`，在寫入時再判斷一次。同時把操作加進 `tests/test_step_up.py` 的表。驗證碼只能用一次，能先檢查的內容要在 `confirm()` 之前檢查完

### 設定值
**所有常數必須定義在 `config.py`**。不允許在路由函數或業務邏輯中寫死數值。數字、開關與選項類的環境變數用 `config.py` 的 `_env`（`environment.Environment`）讀取：空字串視為沒有設定，錯誤會累積後一次說明。

路由與共用模組以 `from app import config` 後用 `config.NAME` 讀取，不要 `from app.config import NAME`：測試與工具只要替換 `config` 一處就會全部生效。

### 模組之間
- 跨模組一律 `from app import 模組`，以 `模組.名稱` 使用；會被重新指派的狀態（例如 `app_state.maintenance_active`、`pickup_codes.code_by_file`）用 `from … import 名稱` 會拿到舊值
- 底線開頭的名稱只在自己的檔案內使用；要給別的模組用就不加底線
- 共用模組不得 import `routes/`；`routes/` 之間也不互相 import，共用邏輯往上移到 `app/`
- 不用 `include_router()`：掃描偵測、操作紀錄與掃描清單防呆會走訪 `app.router.routes`，新版 FastAPI 的 `include_router()` 會讓個別路由看不到（見 `main.py`）

### 照片的新增與刪除
- 相機放入的檔案由 `photo_library.take_in()` 先改成 `new_photo_path()` 的不重複檔名；程式自己寫入 `incoming/` 的檔案也必須用這種「毫秒時間戳_」開頭的檔名，否則會被當成相機照片改名
- 沒有寫完整的相機照片重試約 30 秒後改名為 `.incomplete`，不發取件碼，列在後台總覽
- 新增：檔案寫進 `incoming/` 後呼叫 `photo_library.publish(filename)`，由它指派取件碼並通知後台（相機、後台上傳、自拍共用）
- 刪除：呼叫 `photo_library.delete_photos(paths)`（包含系統重置），縮圖、取件碼與快取一起清；刪不掉的照片保留取件碼並回報檔名。後台的刪除端點之後要呼叫 `realtime.announce_deleted(張數)`，其他管理員的畫面才會更新

### 圖片處理（Pillow）
必須用 `run_in_executor` 包裝，避免阻塞 asyncio 事件迴圈：
```python
loop = asyncio.get_running_loop()
result = await loop.run_in_executor(None, sync_function, arg1, arg2)
```

**讀取圖片時必須用 BytesIO**，不得直接傳路徑給 `Image.open()`，避免中文/Unicode 路徑在部分 Windows 環境下的相容問題：
```python
img = Image.open(io.BytesIO(src_path.read_bytes()))
```

### 檔案安全
所有接受 filename 參數的路由，必須：
1. `validate_filename_safety(filename)` — 拒絕路徑遍歷字元
2. `path.resolve().relative_to(base_dir.resolve())` — 確認最終路徑在允許目錄內

### Session / Cookie
- Session 存在記憶體 dict `_sessions`，服務重啟後失效（設計如此）
- 閒置 8 小時或最長 24 小時失效；只有經認證 HTTP 操作刷新閒置時間，WebSocket 和背景檢查不得刷新
- 登出、改密碼、刪帳號或 Session 到期須終止相關 WebSocket；廣播前也需檢查 Session
- Cookie 名稱從 config 的 `SESSION_COOKIE_NAME`（登入前另有 `MFA_COOKIE_NAME`）取得
- `SECURE_COOKIES` 環境變數控制 Secure flag（ngrok HTTPS 環境需設 `true`）
- 管理端可設定 IP 白名單（`ADMIN_ALLOWED_NETWORKS` 或後台「安全 → 存取限制」，讀值經 `setting("admin_allowed_networks")`）；狀態變更及登入須具備 Cookie 綁定的 CSRF token，若提供 Origin 亦須檢查。非瀏覽器客戶端先呼叫 `/api/auth/csrf`

---

## 架構決策歷史

依日期由新到舊排列；同一天的紀錄也是較新的在上面。新增紀錄時加在表格最上方。

| 日期 | 決策 | 原因 |
|------|------|------|
| 2027-01-01 | Windows 替換檔案遇到錯誤 5、32 時，`persistence.replace()` 只重試替換這一步：最多 4 次、等待合計不超過 0.5 秒，之後照原本的方式失敗。呼叫的人自己會重試時包在 `caller_retries()` 裡（帳號檔），兩層才不會相乘 | 專案擁有者核定（RISK-25）。呼叫的人可能拿著取件授權的鎖，所以等待要有上限；在上層重試會重新執行授權判斷。是什麼程式占用檔案還沒有確認 |
| 2027-01-01 | `private_dir.read_file()` 開啟後發現連結數是 0，最多重新開啟 3 次，每次連資料夾都重新檢查；連結數大於 1、連結、擁有者與權限不符仍然立即拒絕，而且優先於連結數 0 | 專案擁有者核定（RISK-27）。讀取時不拿鎖，另一個執行緒剛好取代檔案時會誤報「有其他硬連結」 |
| 2027-01-01 | 驗收的失敗只有在登記處理之後、得到完整的「通過」才算修正。先後只看登記紀錄，不看時間；別的裝置要先登記處理時才產生的隨機編號（`retest`）。沒有門檻的觀察結果由專案擁有者評估（`review`），見 `rules.CLOSING` | PR 4 的第二輪獨立審查 P1-04、P1-05。原本處理之前的成功也能解除失敗，而且只要「不是未通過」就算修正，樣本不足與無法判定都會解除安全性失敗 |
| 2027-01-01 | 每一台活動電腦各自完成 Standard；Full 由具有代表性的最低配置主機完成，在其他主機是人工確認（F1、F2）。範圍只由 `load_profiles.json` 的 `standard` 決定 | 專案擁有者核定。Full 約 18 小時 40 分，每台都做不符合活動電腦經常更換的情況；門檻與測試能力沒有減少 |
| 2027-01-01 | 正式驗收一定要屬於一個批次（`acceptance_batch.py`）：隨機的主機與批次編號，程式、負載設定與環境改變就要重新開始。報告寫入前先登記；彙整時無效的報告與沒有處理的失敗會擋下「具備送審條件」（`acceptance_summary.py`）。執行位置含「正」的項目不接受測試機的結果 | PR 4 的第一輪獨立審查 P1-01、P1-02。活動電腦不固定，只比對程式與設定時，兩台主機的結果會合成一份「完成」；無效的報告原本只是略過，看不出來 |
| 2027-01-01 | 驗收工具的標記檔不是唯一的安全依據：另外核對實際路徑、檔案識別資料，並和服務的資料夾比對有沒有重疊，無法確認就停止；只刪除自己建立的子資料夾，出錯時保留。報告用允許的欄位清單（`acceptance.admit()`），不用刪除敏感欄位的方式 | 專案擁有者核定（PR 4）。標記檔可能被複製到正式資料夾；漏掉一種敏感欄位時，刪除清單會讓它寫進報告 |
| 2027-01-01 | 照片到達時的場次在發碼之前寫入 `pickup-arrivals.json`；重新啟動後，檔案資訊完全相同才沿用，否則先暫停（`pickup_access._origin()`）。沒有用過期限的主機不寫，行為不變 | PR 3 的第一輪獨立審查 P1-01。啟動時原本套用當下的收件方式，限時的照片會變成不限期限，停用場次的照片會歸到新的場次。檔案時間只比對有沒有改變，不推測場次 |
| 2026-12-31 | 照片歸入檔案**出現**當時的場次（`pickup_access.arrival()`），不是發碼當時的；整場停用另外記入歷史紀錄（`session_entry()`）；開放中斷時，同時指定的期限也還原。處理完之前同一個檔名又出現、收件方式也不同時，照片先暫停（`same_arrival()`） | PR 3 的 Codex 第 1 輪審查。處理照片要幾秒，期間切換場次會歸錯；只停用照片而沒有記下場次時，之後的照片又能取件；中斷後再選一次期限會被忽略 |
| 2026-12-31 | 格式 2 的授權檔結尾有整份內容的檢查碼（`pickup_data.seal()`、`intact()`），不符就當成損壞重建，不逐欄推測 | PR 3 的 Codex 第 2 輪審查。單張期限變成空的、少了還原用的欄位，看起來都是正確的內容，結果卻是不限期限；逐欄檢查一定會漏 |
| 2026-12-31 | 授權檔退回舊副本或無法核對時，每一筆期限都標示為不能相信（`unproven`），開放時重新指定；已停用與過期的場次另外記在確認紀錄（`Guard.ended`） | PR 3 的 Codex 第 3 輪審查。單張期限只在授權檔裡，退回縮短之前時，看起來仍然跟著場次；還原備份得來的期限則照決策 5 保留 |
| 2026-12-31 | 可信的時間在服務執行期間只前進不後退（`pickup_clock._latest`），場次操作和取件判斷使用同一個時間 | PR 3 的 Codex 第 1 輪審查。背景整理之前時間往回校正幾秒，剛剛拒絕的取件碼會又能用 |
| 2026-12-31 | 限時場次的資料改為格式 2，第一次使用期限時才改；無法確認有沒有用過時也是格式 2。舊版拒絕讀取，也不改寫（`pickup_records.file_format()`） | 使用者核定的決策 2。上一版不認得場次的版本、已過期與還原用的期限，照格式 1 讀取會在下一次寫入時丟掉 |
| 2026-12-31 | 「主機有沒有用過期限」記在歷史紀錄、確認紀錄、授權檔與時間紀錄，任何一份說有就是有；無法證明沒有用過時，所有開放入口都要 `admin` 指定 `terms`，沒有預設值（`Data.needs_terms()`） | 使用者核定的決策 1。授權檔遺失後重建的限時照片，原本會在開放時變成不限期限 |
| 2026-12-31 | 期限是否已到分成兩層：`locate()` 依時間立刻拒絕，背景再寫成 `expired`；寫入之前先保存時間（`pickup_access.check_expiry()`） | 使用者核定的決策 6。只靠時間比較，主機時間調回就會恢復取件；每次取件都寫磁碟又太慢 |
| 2026-12-31 | 主機時間異常只暫停有期限的取件，不記為過期，由 `admin` 確認後恢復（`pickup_clock.py`）。Linux 用 `CLOCK_BOOTTIME`，睡眠的時間也算 | 錯誤的時間不應該永久停用客人的照片；`time.monotonic()` 在 Linux 不計睡眠，喚醒會被當成時間往前跳 |
| 2026-12-31 | 放寬期限和開放取件一樣，兩份紀錄都寫入才算數；授權檔先留著原本的期限（`undo_terms`），中斷後還原 | 只寫一份就中斷時，不能因此多出期限。收緊則立刻生效 |
| 2026-12-31 | 照片只依送達時間歸屬場次，不看 EXIF 與檔案修改時間；晚到的由 `admin` 改正 | 使用者核定。相機時間常常不正確，也能任意修改，不能決定授權 |
| 2026-12-31 | 需要哪一種再次驗證由 `pickup_sessions` 依當下的資料決定，執行時變成更嚴格的就回 `409`；延長有自己的範圍 `pickup-extend` | 使用者核定：再次驗證的範圍不可和無關的操作共用。場次可能在核對之後剛好過期 |
| 2026-12-30 | 公告的 HTML 清理改用 nh3，移除 bleach 與 webencodings。規則集中在 `site_settings._ANNOUNCEMENT_POLICY`，nh3 的**每個參數都明確寫出**；保留自己的網址檢查，不允許 `tel:`。nh3 只能用在公告，其他用法由 `tests/test_html_cleaning.py` 與 `tools/package_uses.py` 擋下 | 專案擁有者核准（RISK-22）。nh3 的預設會替連結加上 `rel`、允許所有標籤的 `lang` 與 `title`，而且可能隨版本改變；它也會把 `javascript` 夾零寬字元當成站內位置保留，所以不能只靠它檢查網址 |
| 2026-12-30 | nh3 內含的 Rust 套件另外檢查：`tools/audit_dependencies.py --rust` 讀安裝檔附的元件清單，比對 RustSec 公告，受影響就失敗，不自行判斷「用不到所以沒關係」 | pip-audit 只看 Python 套件，看不到編譯進去的 ammonia。要放行只能由專案擁有者核准，登記在 `RUST_EXCEPTIONS` |
| 2026-12-30 | nh3 0.3.8 內含的 ammonia 4.2.5（RUSTSEC-2026-0716）與 url 2.5.8（RUSTSEC-2026-0592）登記為限時例外 `RUST_EXCEPTIONS`，2027-01-29 21:45:33 UTC 到期。套件、Rust 版本、公告全文、安裝檔與元件清單、平台、nh3 用法、公告清理規則都要和核准時相同；PyPI 出新版 nh3，或出現其他公告時，兩筆一起失效 | 專案擁有者核准，只限開發、測試與 hardening 整合，不包含正式部署，不得自行展延。上游的 Rust 套件已有修正，但沒有可安裝的 nh3 修正版。**清理規則或公告改變而檢查失敗時，要重新評估並取得核准，不可以只更新雜湊** |
| 2027-01-01 | nh3 0.3.8 內含的 ammonia 4.2.5 再登記一筆限時例外 RUSTSEC-2026-0756，核准時間 2027-01-01 17:21:50 UTC，到期時間和前兩筆相同（2027-01-29 21:45:33 UTC）。核對的條件與前兩筆相同，前兩筆的期限與內容沒有改變 | 專案擁有者核准，只限開發、測試與 hardening 整合，不包含正式部署，不得自動展延。ammonia 4.2.9 已修正，但沒有可安裝的 nh3 修正版。目前不會觸發，因為 `filter_style_properties` 是空的，而且 4.2.5 沒有遞迴解析；**只靠「不允許 style 屬性」不夠**，不允許的標籤也會先清理 style。2027-01-15 重新檢查上游，2027-01-22 前提出處理方案 |
| 2026-12-30 | Windows 服務的套件由 `deploy/upgrade-service.ps1` 更新，`start-service.ps1` 只以 `tools/check_environment.py` 核對，不符合就不啟動 | 正式服務啟動時不可以依賴網路；以前沒有移除舊套件的保障。CI 的 `windows-service-upgrade` 以 SYSTEM 執行服務，涵蓋舊環境、失敗與離線啟動 |
| 2026-12-30 | 從鎖檔拿掉的套件要加進 `tools/remove_retired_packages.py` 的 `RETIRED`；`start.sh`、`start.bat`、`first_run_setup.bat` 會執行（前兩個每次啟動都檢查），手動部署時照部署指南執行 | `pip install` 不會移除鎖檔裡已經沒有的套件，原地升級的主機會一直留著停止維護的版本。只移除列出的，不動主機上其他自行安裝的套件。安裝標記存的是裝好的鎖檔內容，不比檔案時間：保留舊時間的部署方式會跳過安裝，移除舊套件後就缺少新套件而無法啟動 |
| 2026-12-29 | 取件縮圖改為 `no-store`，由 `private_no_store` 統一加上；取代 2026-12-26「取件縮圖維持 `THUMB_CACHE_CONTROL`」。公開相簿與後台縮圖不變 | 使用者核定的 PR 2 政策。有了停用之後，瀏覽器保存的縮圖會讓停用看起來沒有生效 |
| 2026-12-29 | 停用沒有保存成功時，API 回 `500` 與說明，不回成功；記憶體維持停用，重送同一個要求會再試著保存。補發沒有保存成功時，原本的取件碼也已經停用，不恢復 | 使用者核定：不可在無法確認保存結果時顯示成功，也不可留下沒有核准的有效取件碼 |
| 2026-12-29 | 停用與補發都帶著畫面上看到的 `pickup_version`；補發的要求重送時回傳已經補發的碼（`Reissue.done`，由 `replaces` 與版本判斷，不另存要求編號），不必再驗證；停用的要求重送時結果相同，但不再改變公開相簿，批次中只有一部分已停用時整批拒絕 | 瀏覽器沒有收到回應而重送時，再產生一個碼會讓剛交給客人的碼失效 |
| 2026-12-29 | 歷史取件碼紀錄寫不進去時，停用的指紋和授權一起保存在 `to_record`，之後補記；還原時備份裡同一筆授權已停用就維持停用，不看版本大小 | PR 2 的 Codex 第 1 輪審查。只留在記憶體時，重新啟動後還原舊備份會忘記它停用過 |
| 2026-12-30 | （已由改用 nh3 取代）bleach 只能用 `bleach.clean()`，新的用法由 `tests/test_html_cleaning.py` 與 `tools/bleach_uses.py`（讀語法樹）擋下 | bleach 2026-06-05 起停止維護，不會再有安全修正；GHSA-g75f-g53v-794x 影響 `linkify(parse_email=True)`，本專案沒有使用 |
| 2026-12-30 | `tools/audit_dependencies.py` 可登記有期限的漏洞例外 `LIMITED_EXCEPTIONS`：公告、套件、版本、使用方式都相同才算，最長 30 天，無法確認就擋下。只管 Python 套件，目前是空的：bleach 6.4.0 的 GHSA-g75f-g53v-794x 已在改用 nh3 時移除。不得自行展延或新增 | 專案擁有者核准，只限開發與 hardening 整合期間，不代表核准正式部署。例外不代表核准正式部署 |
| 2026-12-30 | 還原時公開相簿採「合併目前與備份的隱藏名單，無法確認的照片先隱藏」（`gallery_restore.py`）；沒有採用「還原後整個關閉相簿」 | PR 77 獨立審查 P1-02。以前隱藏名單以備份為準，備份之後下架的照片會重新公開。整個關閉仍會在重新開啟時一次公開所有照片，看不出哪些曾經隱藏 |
| 2026-12-30 | 屬於別份歷史紀錄的永久停用，連同原本的金鑰存進歷史紀錄（`Ledger.others`；寫入之前在 `Data.other_records`） | PR 77 獨立審查 P1-01。指紋離開它的金鑰就認不出來，還原到已有歷史紀錄的主機時原本會遺失 |
| 2026-12-29 | `to_record` 連同它所屬的歷史紀錄金鑰（`record_key`）一起保存；歷史紀錄遺失時用這把金鑰重建，和現有的歷史紀錄不同時暫停取件，不當成已經補記 | PR 2 的 Codex 第 3 輪審查。指紋離開產生它的金鑰就認不出來，重新產生金鑰等於忘記停用過哪些碼 |
| 2026-12-29 | 補發自成一個再次驗證範圍（`step_up.REISSUE`）；已停用或暫停中的補發等於重新開放，每次驗證 | 使用者核定。沿用帳號或連線的範圍時，做別的事通過的驗證也能拿來補發 |
| 2026-12-29 | 退版準備暫停全部有效的取件並清空 `photo_codes.json`，包含沒有期限的；第二版設計原本會保留沒有期限的 | 使用者核定的 P1-D：不支援取件授權的舊版預設停止公開取件 |
| 2026-12-29 | 照片是不是同一個檔案，除了大小與修改時間，再比對檔案系統的改變時間（`file_times.py`）；不同時在取件當下讀那一張核對內容（`pickup_access.check_now()`），平常取件不讀檔。後製仍可直接存回 `incoming/`，由 `admin` 確認 | PR 76 獨立審查 P1-01。修改時間可以由程式改回，光看它會漏掉同大小的替換。沒有改成「發布後由系統另存一份」：照片要占兩倍空間，相機與後製流程也要跟著改，要使用者核定。Windows 的資料夾清單沒有改變時間，逐張查詢太慢，背景檢查不做 |
| 2026-12-29 | 沒有任何授權紀錄的既有照片一律先暫停，由 `admin` 確認一次「第一次升級」才開放（`Data.upgrade`、`pickup_recovery._source()`）。確認前 `photo_codes.json` 繼續留著原本的取件碼 | PR 76 第二輪獨立審查 P1-02。舊版資料沒有任何能證明「從來沒用過」的內容：缺少紀錄、記號或金鑰都可能是遺失後造成的（例如受保護資料夾遺失後重設驗證器，金鑰又會相符）。留著取件碼，還沒確認就退版時不會重新發碼 |
| 2026-12-29 | 新版寫的 `photo_codes.json` 結尾多兩個空格（`PICKUP_CODES_MARK`），只當輔助：有它就知道是資料遺失，不提供「第一次升級」的確認 | PR 76 獨立審查 P1-02。不增加檔案，舊版的 `json.loads` 會忽略空白，仍可退版；任何程式重新寫過都會去掉它，所以沒有它不能推論任何事 |
| 2026-12-29 | 改變時間能不能用，啟動時在照片資料夾實際試一次（`file_times.works_in()`），不看檔案系統的名稱；不能用時只提醒，不擋取件 | PR 76 第二輪獨立審查 P1-01。同一種檔案系統在不同的驅動程式與掛載方式下行為不同；每次取件都檢查會重複寫日誌 |
| 2026-12-29 | 還原別台主機的備份，或確認紀錄不見而無法核對筆數時，歷史取件碼一律標示為不完整，寫在歷史紀錄本身 | PR 76 獨立審查 P1-03。另一台主機停用過哪些碼，這裡不可能知道 |
| 2026-12-29 | 取件授權獨立成資料（`pickup_access.json`），照片、授權、場次各有識別碼；`photo_codes.json` 維持舊格式，只當副本。期限、撤銷與場次的欄位先建立，功能在之後的 PR | 使用者核定的方案 D，PR 1。原本只有「檔名 → 取件碼」，無法表達暫停、停用與期限；改掉舊檔格式會讓舊版拒絕啟動 |
| 2026-12-29 | 不能證明有效就暫停：遺失、損壞、版本不一致、還原無法確認都不放寬，由 `admin` 每次再次驗證後開放。停用次數與收件政策另外記在受保護資料夾 | 使用者核定。只看 `storage/` 分不出最新與舊的副本；備份帶不走受保護資料夾，所以別台主機的備份不能自己證明有效 |
| 2026-12-29 | 停用時先改記憶體再寫檔，開放時最後一份紀錄寫入才算數 | 使用者核定的 P1-C。任何一步中斷，重新啟動都只會比較嚴 |
| 2026-12-29 | 被換掉的照片在授權之外另記 `changed`，授權本身不動；確認前不能取件 | 使用者核定的 P1-B。原授權要保留，已停用或過期的也不能因為檔案改變而恢復 |
| 2026-12-29 | 歷史取件碼只存指紋、不自動清除；不完整或已滿時改發 8 碼並顯示警告 | 使用者核定。以前幾乎都是 6 碼，改用 8 碼不需要知道發過哪些碼 |
| 2026-12-28 | 通道異常結束後預設不恢復（安全模式），`admin` 可開啟最長 24 小時的活動模式；活動模式、正常結束紀錄與啟動授權放在同一個檔案；正常結束紀錄在啟動時先註銷才採用；服務重開時先結束上次留下的通道程序 | 使用者核定方案 C。停止紀錄寫不進磁碟時，重開後分不出手動停止與斷電，原本會重新對外開放。同一個檔案一次寫入，手動停止才能同時結束三者。留下的程序會讓安全模式形同虛設 |
| 2026-12-27 | 服務與 CLI 還原共用一個 storage 使用權（`storage_lock.py`）：作業系統檔案鎖，放在 storage 的上一層，服務持有到程序結束。取得順序是使用權 → 帳號鎖 → `auth.revocations` | P1-01、P1-02。PID 檔與「檔案存在」在當機後會誤判；鎖放在 storage 裡會被還原換掉，放在 `MFA_SECRETS_DIR` 則會因環境變數不同而鎖到不同的檔案。服務關閉時不提早釋放，因為背景執行緒可能還在寫檔 |
| 2026-12-27 | 替換 storage 前先寫下復原紀錄；替換未完成時回到還原前，確認已完成時保留還原後的內容，無法確定時拒絕啟動 | 兩次改名之間斷電時 storage 不存在，原本下次啟動會建立一份空的資料與新的 admin |
| 2026-12-27 | CLI 備份與 `first_run_setup.bat` 的清除也要取得 storage 使用權；服務執行中一律拒絕，不做線上版的 CLI 備份 | PR 74 第二輪審查。批次檔原本直接刪檔案，服務執行中也照刪；檢查後再由批次檔刪除會有空隙，所以刪除改在持有鎖的 Python 程序裡做。線上備份後台已經有 |
| 2026-12-27 | 系統參數有任何一項安全設定無效，就整份不採用，沿用 `verified-settings.json`；沒有這份紀錄時限制後台與對外通道，但不停止拍照與取件 | PR 74 第二輪審查。原本略過無效的項目，IP 白名單可能變成沒有限制。紀錄放在 storage 外，才能分辨首次安裝與設定檔遺失 |
| 2026-12-27 | CLI 備份預設不覆蓋任何檔案；`--overwrite` 只取代逐一比對過 SHA-256 的未加密備份，不能和 `--encrypt` 並用。正式檔名以硬連結（Windows 用改名）放上，已存在就失敗 | P1-07。原本只擋加密備份，未加密備份會蓋掉任何一般檔案，包含金鑰檔與主金鑰。先檢查再 `os.replace` 之間有空隙；失敗時只刪除自己建立的檔案（比對 inode）。`--overwrite`、不支援硬連結的退路與清理仍是先確認再動作，空隙無法完全消除，靠專用資料夾避免 |
| 2026-12-27 | **技術債**：`_require_single_worker()` 以 `gc.get_objects()` 尋找 `UvicornConfig`，暫時保留 | uvicorn 沒有提供 worker 查詢自己設定的公開介面。它只負責提早給出清楚的訊息，資料一致性由 `storage_lock` 的檔案鎖保證，不可只依賴它。限制：只認得同一程序裡的 uvicorn `Config`（gunicorn 等不適用）、沒有使用的多 worker 設定也會誤擋、依賴 CPython 的 gc。升級 uvicorn 或 Python 時必須執行 `tests/test_storage_lock.py` 的重複啟動與多 worker 測試，都要是真正的程序 |
| 2026-12-27 | 多個 worker 時由每個 worker 各自看 uvicorn 實際採用的設定並拒絕啟動 | 只靠使用權會有一個 worker 先開始服務，再跟著其他 worker 一起停掉 |
| 2026-12-27 | 通道的停止紀錄寫不進受保護資料夾時改記在 `LOG_DIR`；自動恢復前先確認紀錄可以寫入。兩處都失敗時照實說明可能再次啟動 | P1-03。斷電自動恢復需要磁碟上有「正在執行」的紀錄，停止就一定要能改掉它；完全寫不進去、重開後磁碟又正常時，無法分辨斷電與停止。沒有改變使用者核定的自動恢復政策 |
| 2026-12-27 | 子帳號 10 分鐘內合計最多刪除 50 張照片（單張加批次，依 `user_id`），也不能刪除最後一張；超過時整批拒絕。`admin` 不受限制 | 使用者核定。計數只在記憶體，服務重開後重新計算；超過的子帳號不能藉由換裝置或重新登入繼續刪除。沒有為此加入資料庫或完整的角色權限 |
| 2026-12-27 | 刪除照片分成兩步（`photo_deletion.py`）：提交點只登記，檔案在執行緒刪除，取件碼等紀錄回到事件迴圈更新 | 原本刪除期間整個服務都要等：量測刪除 500 張約 0.5 秒，磁碟越慢越久。背景工作不需要撤銷鎖，所以不會互相等待；登記之後才登出的，這一次仍會做完 |
| 2026-12-27 | 通道自動恢復需要 `admin` 的啟動授權：紀錄放在受保護資料夾，附上當時設定的指紋；後台儲存設定時立刻比對、改變即失效，主機上的指令改設定由每 5 秒的檢查發現；恢復前檢查設定檔、兩步驟驗證與本機服務，結果寫入操作紀錄 | 使用者核定。自動恢復沒有人在場，不能由備份、搬移的 `storage` 或改過的設定觸發對外開放。改回原設定也要重新確認 |
| 2026-12-27 | 高影響操作提高門檻：啟動 ngrok／Cloudflare 僅 `admin` 加連線範圍；清空照片與開啟公開相簿僅 `admin` 且每次；批次刪除照片、下載任何備份、刪除已建立的備份每次。停止通道、關閉相簿、刪單張、取消建立中的備份維持原樣 | 使用者第一輪審查 PR 73 的要求。對外公開或大量失去照片的操作不能只靠一個開著的後台；降低風險的操作要在現場能立刻執行 |
| 2026-12-27 | 依當下狀態決定要不要驗證的路由用 `route_security.DEPENDS`，在 `web.sensitive_change()` 裡再判斷一次狀態，和開始時不同就回 409 | 等待期間相簿可能被別人關掉、備份可能剛好完成；沒有驗證過的請求不能因此變成開啟或刪除 |
| 2026-12-27 | `step_up.every_time` 只是接上，通過 `confirm()` 才會得到 `ConfirmedPermit`；標示「每次」的路由沒有通過就送不出成功的回應 | 只宣告 dependency 不代表驗證過。以前可以從 `verification.permit` 直接取得能寫入的 permit |
| 2026-12-27 | 備份下載不支援 Range，中斷後重新驗證並從頭下載 | 一次授權只能用一次。手機瀏覽器可能把下載拆成好幾段，第一段用掉授權後其餘都會失敗；不宣告支援時會改用單一請求 |
| 2026-12-27 | 所有路由集中在 `route_security.ROUTES` 分類，最內層的 middleware 在執行前檢查：沒有登記、處理函式不符或沒有接上再次驗證就拒絕 | 使用者核定的 SEC-02 PR 2。逐一在路由檢查時，漏寫一行不會有任何徵兆。比對的是實際會執行的路由，不從網址猜測；路由裡原有的權限檢查保留，作為第二層 |
| 2026-12-27 | 重要操作的再次驗證分兩類：每次都要，以及同一範圍（帳號管理／連線與防護設定）10 分鐘內免重複。狀態只在伺服器記憶體，綁定登入、`user_id` 與 `auth_version`，期限固定 | 使用者核定的設計。每次都要的操作影響全部資料或防護本身；設定連線時通常要連續儲存幾次。規則見 `docs/security.md`「重要操作的再次驗證」 |
| 2026-12-27 | 備份先 `POST …/download` 驗證，再由瀏覽器 `GET` 下載一次；金鑰檔改為 `POST` | 備份可能有好幾 GB，不能先載入瀏覽器記憶體再存檔，而下載網址不能帶密碼。授權只記在伺服器，不放進網址 |
| 2026-12-26 | 撤銷與寫入共用 `auth.revocations`：變更帶著 `Permit`（登入或登入途中的憑證），在寫入的同一刻確認授權、寫入、作廢憑證並建立新的登入；登出與取消要等進行中的寫入結束。鎖的順序固定是帳號鎖在外、`auth.revocations` 在內 | PR 72 獨立審查 P1-01、P1-02。只多檢查一次仍有空檔；登出不改變 `auth_version`，否則會登出同一帳號的所有裝置，所以必須核對登入本身 |
| 2026-12-26 | 422 只回傳欄位、原因與類型，不含 FastAPI 預設附上的 `input`；錯誤訊息中已設定的憑證會遮蔽（`auth_errors.py`） | PR 72 獨立審查 P2-02。密碼、驗證碼與 Token 可能出現在任何欄位，逐欄列管會漏掉，所以一律不回傳內容 |
| 2026-12-26 | 受保護資料夾不存在時，還原與「建立資料夾」以 `account_lock.hold_creation()` 互斥；帳號已有 `user_id` 卻沒有資料夾時拒絕還原 | 沒有資料夾就沒有鎖檔，但也沒有人能改帳號，所以只要擋住建立。Linux 鎖上一層資料夾本身，Windows 用不共用、關閉即刪除的檔案，兩者都不留下東西，還原也不必建立主金鑰資料夾 |
| 2026-12-26 | 後台兩步驟驗證（TOTP）：`admin` 強制、子帳號自選；首次設定要有主機指令產生的授權碼；帳號以 `user_id` 與 `auth_version` 判斷登入是否仍有效；驗證器金鑰以 storage 外的主金鑰加密。規則見 `docs/security.md`「兩步驟驗證」 | 外部評估 SEC-02，使用者核定設計。沒有使用通行密鑰：它綁定網域，而後台可能從區域網路 IP、ngrok 或臨時網址開啟 |
| 2026-12-26 | 敏感變更以 `web.sensitive_change()` 在帳號鎖內再確認一次登入，寫入期間不能登出 | 核對密碼要花時間，期間登入可能已被撤銷；不在鎖內確認，已撤銷的登入仍能完成變更 |
| 2026-12-26 | 取件頁與取件原圖由 `private_no_store` middleware 統一加上 `PICKUP_NO_STORE_HEADERS`，錯誤回應也包含在內；取件縮圖維持 `THUMB_CACHE_CONTROL` | 外部評估 SEC-01。原本沒有標明快取規則，由瀏覽器與代理自行決定；寫在路由裡會漏掉 429 與維護中的回應。縮圖的取捨見 `docs/security.md` |
| 2026-12-26 | 後台以 `<body class="booting">` 先顯示載入畫面，`loadAccounts()` 成功或失敗後才顯示；CSS 在 10 秒後一律顯示，出錯時不會卡住 | 使用者提議載入畫面。原本選單先畫出全部頁面，程式執行後才藏起來，子帳號會看到不能用的頁面閃過 |
| 2026-12-26 | README 只留簡介、快速開始、常見操作與故障排除；細節移到 `docs/`，歷史移到 `CHANGELOG.md` | 使用者同意。README 有 700 多行，同一件事寫在好幾處，互相矛盾也找不到要的內容 |
| 2026-12-26 | 移除 `ENABLE_API_DOCS` 與 API 文件頁，清單寫在 `docs/api.md` | 使用者同意。文件頁需要外部腳本，會被 CSP 擋下，開啟後也是空白 |
| 2026-12-26 | 環境變數有錯時一次列出全部並停止啟動；`TRUSTED_PROXY_IPS`、非正式環境的 `PUBLIC_BASE_URL` 等可容忍的錯誤只記警告 | 使用者同意。原本要改一個、重開一次才看到下一個，而且只有程式錯誤的長訊息 |
| 2026-12-26 | 壞掉的設定檔保留原檔，重新儲存時移到 `storage/damaged/`，並在總覽說明 | 使用者同意。原本默默改用預設值，下一次儲存就蓋掉原檔，無法救回 |
| 2026-12-26 | 系統日誌與操作紀錄只讀新增的內容，10 分鐘沒有人看就釋放記憶體（`append_log.py`） | 使用者同意。檔案全滿時每次更新要重讀 12 MiB 以上，約 3 秒 |
| 2026-12-26 | 公開的 `/health/ready` 不顯示剩餘空間；HSTS 預設不含子網域，需要時設 `HSTS_INCLUDE_SUBDOMAINS=true` | 使用者同意。對外不必透露主機資訊；同網域的其他網站可能還在用 HTTP，會被瀏覽器擋住 |
| 2026-12-26 | 相機照片收入時完整解碼，沒寫完的重試約 30 秒後改名為 `.incomplete` | 使用者同意。原本會發出取件碼，客人領到一半是灰色的照片 |
| 2026-12-26 | 移除 `pydantic-settings`；Python 低於 3.12 時安裝程式直接說明 | 使用者同意。沒有使用的套件；舊版 Python 會在安裝套件時才出現看不懂的錯誤 |
| 2026-12-26 | 備份檔期限內可重複下載，加上「完成並刪除」；下載途中不清除，下載結束後重新計算期限 | 使用者同意。原本下載一次就刪除，手機或慢速網路中斷後要整份重做。金鑰仍只在記憶體，逾時一起清除 |
| 2026-12-26 | 備份建立中的管理操作：執行成功後才停止備份，被拒絕（4xx）時備份繼續；`admin` 以外的帳號不能停止備份。重置、清空照片、上傳還原在驗證通過後先用 `storage_jobs` 停止備份 | 使用者同意。原本 middleware 先取消備份才檢查密碼與內容，打錯密碼也會毀掉備份，子帳號也能停止管理員的備份 |
| 2026-12-26 | 還原只依 `PendingRestore.deadline` 判斷逾時並記錄原因；空間在進入維護模式前檢查；等進行中的操作超過 15 秒就取消還原並保留已驗證的備份；備份、還原、重置互斥（`storage_jobs.require_idle`） | 使用者同意。原本等待金鑰 30 分鐘就被刪除，與畫面的 60 分鐘不符；等太久仍硬繼續會遺失正在寫入的照片 |
| 2026-12-26 | 備份驗證清單上限 4 MiB 改為 32 MiB，開始寫入前先檢查 | 使用者同意。照片很多時原本要等整份寫完才失敗。格式不變，舊備份仍可還原 |
| 2026-12-25 | 模板新增 `visible`（沒有此欄位視為顯示）；順序就是 `templates.json` 的排列順序，不另存欄位。關閉顯示只影響客人的選單，不擋已經開始的合成 | 使用者同意。原本要暫停一個模板只能刪除；客人拍到一半不應該失敗 |
| 2026-12-25 | 模板編輯器：格子編號改為拍攝順序；數字離開欄位或按 Enter 才檢查；加復原與重做；觸控要先點一下選取相片框才能拖曳，沒選取的地方可捲動頁面 | 使用者同意。原本在手機上無法多選，畫面也常被相片框卡住不能捲動 |
| 2026-12-25 | 後台照片可看大圖、下載原檔、多選刪除與拖曳上傳；拍攝時間用相機的 EXIF，沒有時改顯示收到時間 | 使用者同意。原本只能看縮圖，要一張一張刪除 |
| 2026-12-25 | 首頁相簿的照片從縮圖位置連續放大，關閉時縮回原位；裝置設定減少動態效果時直接顯示 | 使用者要求。原本是直接跳出來，不連貫 |
| 2026-12-25 | 後台每次切換頁面都留下瀏覽紀錄，上一頁回到剛才的頁面；有未儲存的變更先詢問，視窗開著時只關閉視窗 | 使用者同意。原本按上一頁會直接離開後台 |
| 2026-12-25 | 後台資料讀到之前停用該區塊，失敗時顯示「重試」（`setLoadState()`）；所有按鈕先綁好事件才開始讀取 | 使用者同意。原本讀取失敗時畫面是空白預設值，按儲存會蓋掉真正的設定；字型清單讀得慢時按鈕按了沒反應 |
| 2026-12-25 | 刪除類視窗預設停在「取消」，按鈕寫明動作與張數；錯誤訊息保留到手動關閉或重做同一個操作，成功訊息幾秒後消失 | 使用者同意。原本預設停在「確定」，誤按 Enter 就會刪除；錯誤訊息來不及看就消失 |
| 2026-12-25 | 文字、浮水印與模板格數超過上限時拒絕並說明原因（`web.check_length()`、`data-limit`） | 使用者同意。原本默默切掉，使用者不知道內容變了 |
| 2026-12-25 | 新帳號限 2 到 32 個字，只接受中英文、數字與 `_`、`-`、`.`；改密碼與刪除的帳號不放在網址路徑 | 使用者同意。名稱含 `/` 的舊帳號無法從網址刪除 |
| 2026-12-25 | 系統設定的名稱與單位寫在 `SYSTEM_SETTING_SPECS`，錯誤訊息直接使用；測試會檢查名稱和畫面一致 | 使用者同意。原本顯示程式內部的欄位名稱與秒數、位元組 |
| 2026-12-25 | 統一名稱：公開相簿、外網連線（ngrok）／外網連線（Cloudflare）、字型；兩個磁碟門檻改稱「暫停自拍的剩餘空間」與「磁碟空間提醒值」 | 使用者同意。同一件事有好幾個名稱，兩個門檻都叫警戒值 |
| 2026-12-25 | 一般文字至少 13px、對比至少 4.5:1，客人頁面的按鈕與所有手機輸入框 16px；`#b8c5d6` 只當底色與線條，文字改用 `--text-sub`／`--pb-muted`，主要按鈕改深色字。由 `e2e/test_readability.py` 自動測量 | 使用者同意。原本多處只有 8～12px、對比不到 2:1，手機上看不清楚 |
| 2026-12-25 | `/api/gallery` 分批回傳並限制次數；首頁每 60 秒更新，點照片放大仍用有浮水印的縮圖；手機直放改成兩欄 | 使用者同意。一次送出所有檔名會隨照片變多而變慢；放大不能繞過浮水印 |
| 2026-12-25 | 公告帶 `version`，關閉後同一則不再顯示 | 使用者同意。原本每次打開首頁都要再關一次 |
| 2026-12-25 | 登入失效導向 `/login?reason=expired`，網址的 `#` 保留後台頁面，登入後回到該頁；登入頁與後台共用 `pb-theme`，沒有選過時跟隨裝置 | 使用者同意。原本默默跳回登入頁，看不出是逾時還是服務重開 |
| 2026-12-25 | 所有頁面以 `pbStore`（`partials/storage.html`）讀寫瀏覽器儲存 | 使用者同意。瀏覽器禁止儲存時，直接用 `localStorage` 會讓整頁停止運作 |
| 2026-12-25 | 通道操作集中到 `tunnels.py`：停止服務時還在執行就於重開後恢復，手動停止不恢復；意外中斷重試 10 次（約 30 分鐘）後改為總覽警告；進行中的操作未完成前，另一個操作回 409 | 使用者同意。原本斷線或重開後沒人發現，客人就打不開網址；一直重試則會掩蓋真正的問題 |
| 2026-12-25 | Cloudflare 是否已連線改看 cloudflared 的 `/ready`；後台每 30 秒查 `/api/admin/tunnel/status`，此查詢不延長登入時間 | 使用者同意。程序還在不代表連得上；定時查詢若延長登入，後台就永遠不會自動登出 |
| 2026-12-25 | LINE 憑證儲存時向 LINE 驗證：無效不儲存，連不到仍儲存並標示尚未驗證。Channel Secret 只能在收到第一則訊息時確認 | 使用者同意。原本填錯也顯示已設定，要等客人反應才知道 |
| 2026-12-25 | LINE、ngrok、Cloudflare 可在後台清除憑證；由環境變數提供的欄位鎖定並註明來源 | 使用者同意。原本改了後台的值卻不生效，也無法移除已存的憑證 |
| 2026-12-25 | LINE BOT 只查像取件碼的文字（可含空格、連字號、全形）；一對一的其他訊息回說明，群組不回；沒有外網網址時請客人到現場取件頁；出錯只記錄 | 使用者同意。聊天內容原本也會算成查詢失敗，群組會被洗版 |
| 2026-12-25 | ngrok 範本的每分鐘上限由 300 提高到 3000 | 使用者同意。同一場地 Wi-Fi 的客人共用一個 IP，原本的額度幾個人就會用完 |
| 2026-12-25 | 自拍結果頁在平板與電腦顯示成品，手機不顯示；自己的手機先看到下載頁按鈕，共用平板先看到 QR code。手機以 `pb-last-pickup` 記住最近一次取件碼，共用平板不記錄 | 使用者同意。原本重新整理後取件碼就消失；手機放成品會讓這一頁太長，使用者要求不放 |
| 2026-12-25 | 相簿照片可拖曳調整裁切位置：前端送原圖與 `positions`（每張 [x, y]，0～1），仍由 `composite_service.compose` 裁切 | 使用者同意。規則不變（填滿、不留白），只是讓客人事先看到並選擇裁掉哪一邊 |
| 2026-12-25 | 張數與版型不符時 `/composite` 回 409、版型已刪除回 404；自拍頁保留已拍的照片並說明要補拍、拿掉或重選 | 使用者同意。後台中途改版型時，客人原本只看到「合成失敗」，重試也不會成功 |
| 2026-12-25 | 沒有相機功能時仍可從相簿選照片；相機被拒絕時顯示說明與重新開啟，中斷後自動重開；多鏡頭可切換，後鏡頭不翻轉 | 使用者同意。App 內建瀏覽器原本連相簿都不能用 |
| 2026-12-25 | 下載頁開放長按、右鍵與 Ctrl+S 存照片，並以原圖取代縮圖顯示；首頁相簿的縮圖保護不變 | 使用者同意。這頁的目的就是讓客人拿照片；縮圖只有 480px，長按不能存到縮圖 |
| 2026-12-25 | 下載頁預先抓的原圖帶 `prefetch=1`，不計入取件；客人按下載後由 `POST /api/photo/{code}/picked` 計入 | 使用者同意。只打開頁面也被算成已取件，統計偏高 |
| 2026-12-25 | 共用平板的自拍頁有「中 / EN」按鈕，不寫入 `pb-lang`，閒置後恢復預設語言；其他訪客頁面仍無按鈕 | 使用者同意。平板設成中文時，外國客人無法改成英文 |
| 2026-12-25 | 相機放入的照片立刻改成不重複的檔名；同名舊照片若已被蓋掉，舊取件碼失效 | 使用者同意。相機編號重來時，舊取件碼會領到新客人的照片 |
| 2026-12-25 | 後台照片與相機照片接受 WebP（下載時同樣移除 EXIF／XMP）；HEIC、RAW、影片只在總覽提示檔名與原因，不轉檔 | 使用者同意。不支援的檔案原本完全沒有提示；轉 HEIC 需要新套件 |
| 2026-12-25 | 掃描封鎖分成敏感路徑（5 次）與不存在的網址（`SCAN_NOT_FOUND_THRESHOLD`，30 次）；自動索取的圖示不計數；已登入者不受影響；封鎖時顯示說明頁 | 實測兩支 iPhone 自動索取圖示就會讓同一個 Wi-Fi 的所有人被擋 5 分鐘 |
| 2026-12-25 | 取件連結無效或暫停查詢時直接回傳取件頁（`data-notice`），429 以 `X-Limit-Reason` 標明原因 | 原本是沒有樣式的錯誤頁或 JSON，且把人多與輸入錯誤說成同一件事 |
| 2026-12-25 | 重置先刪照片再清取件碼，確認視窗列出還原前保留的資料並可一起刪除 | 照片刪不掉時取件碼已經消失；保留資料裡也有客人照片，重置後仍留在磁碟 |
| 2026-12-25 | 測試以 `PB_TEST_STORAGE_DIR` 使用暫存資料夾，並檢查專案目錄沒有被改動 | 先跑測試再啟動時，測試建立的 admin 帳號密碼沒有人知道，無法登入 |
| 2026-12-24 | 送出頁面前壓縮並混淆（`page_minify.py`，套件 tdewolff-minify）：移除註解與縮排，JS 變數與函式改成短名稱。預設啟用，不看 `PRODUCTION_MODE`；`RELOAD_ADMIN_HTML=true` 時送出原始碼 | 使用者要求 F12 不要直接看到完整原始碼。伺服器在第一次讀取頁面時處理，任何啟動方式都生效，不需要建置步驟。不用字串加密或打亂流程：會變慢、更難除錯，也擋不住有心人。壓縮失敗時記 WARNING 並送出原內容，頁面不會因此打不開 |
| 2026-12-22 | 新增瀏覽器測試 `backend/e2e/`（Playwright，CI 的 `browser` 工作），外部網站一律不回應 | 使用者選定。後端測試不會操作畫面，前端壞掉時抓不到 |
| 2026-12-22 | 所有頁面的 Google Fonts 改由 `partials/web_font.html` 以腳本加入 | 瀏覽器測試發現：字型站沒有回應時，`/`、`/app`、`/pickup`、照片頁會停在空白 |
| 2026-12-22 | CI 以 `tools/audit_dependencies.py` 檢查 Python 鎖檔與本地 JS 的已知漏洞；axios 由 1.16.1 升到 1.22.0 | 使用者選定。首次執行就查出 axios 1.16.1 有 21 則公告。沒有修正版且不影響本服務的漏洞列在 `ACCEPTED_UNTIL_FIXED`（只適用登記的套件），出現修正版後會重新失敗 |
| 2026-12-22 | 終端機／journald 的輸出也經過 `Redactor`；LINE 日誌不寫使用者 ID 與取件網址 | 使用者選定。uvicorn 存取紀錄含完整取件網址，看得到 journald 的人就能開啟照片 |
| 2026-12-22 | 圖片以 `formats=` 限定解碼器；底圖與後台照片加上像素上限；字型核對檔頭 | 使用者選定。Pillow 預設會嘗試所有格式，少用的解碼器只增加攻擊面 |
| 2026-12-22 | `is_direct_local_request()` 也要求網址主機為 loopback 名稱；`CORS_ORIGINS` 環境變數啟動時驗證並拒絕 `*` | 使用者選定。代理漏加轉送標頭時，外部訪客會被當成本機而繞過 IP 白名單；`*` 搭配 cookie 會讓任何網站讀取後台資料 |
| 2026-12-22 | Cloudflare 快速通道失敗時看得到原因並自動重試：cloudflared 結束前印出的裸行（沒有時間與等級，例如 `failed to request quick Tunnel`、`status 429`）以 WARNING 寫進系統日誌；啟動失敗的原因留在 `last_error`，admin 在卡片上可展開「cloudflared 最近輸出」（`recent_output()`，Token 以環境變數傳入不會出現）；trycloudflare 暫時拒絕（429、5xx、回應沒有通道 ID）時等 5、10 秒重試，共 3 次，DNS／網路錯誤不重試 | 使用者在伺服器上啟動快速通道拿不到網址，但原本失敗訊息只出現在幾秒就消失的提示，裸行錯誤也只記在 DEBUG，無桌面的伺服器查不到原因；trycloudflare 對同一出口 IP 有限流，重試能解決偶發拒絕 |
| 2026-12-22 | axios 改放 `templates/vendor/` 隨頁面送出，CSP 移除 `cdn.jsdelivr.net`；Google Fonts 樣式改由腳本加入，不阻擋頁面顯示 | 使用者選定。實測 CDN 連不到時，登入按鈕沒有反應也沒有錯誤訊息 |
| 2026-12-22 | 總覽在空間低於 `LOW_STORAGE_WARNING_BYTES`（預設 2 GiB）時提醒，判斷集中到 `storage_space.status()` | 使用者選定。原本只有 `/health/ready` 看得到，現場要等到自拍失敗才知道 |
| 2026-12-22 | 首頁相簿可逐張隱藏，名單存 `gallery_hidden.json`；名單讀不出來時公開相簿回 503 | 使用者選定。客人要求不公開時，原本只能刪照片或關掉整個相簿；名單損壞時寧可不顯示，也不公開已隱藏的照片 |
| 2026-12-22 | 自拍頁可重拍單張；共用平板以 `?kiosk=1` 啟用閒置返回；顯示隱私告知 | 使用者選定。閒置返回不能套用到客人自己的手機，否則取件碼會在客人存下前消失 |
| 2026-12-22 | 活動統計存 `photo_stats.json`，由 `photo_library.publish()` 與取件下載記錄；不存取件碼，寫入失敗只記日誌 | 使用者選定。照片刪除後統計仍要保留；統計失敗不能影響拍照與取件 |
| 2026-12-22 | `main.py`（4,358 行）拆成 `routes/`（17 個檔案）與共用模組；跨模組使用的名稱去掉開頭底線、設定改以 `config.NAME` 讀取。本文件較早的紀錄已換成新名稱 | 使用者要求。單一檔案已難以維護，修改一處容易漏掉其他地方。拆分時比對過路由、OpenAPI 與 middleware 順序，前後完全相同 |
| 2026-12-22 | `admin.html`（7,333 行）拆成 `templates/admin/` 的頁面、樣式與腳本，伺服器載入時併回一頁 | 使用者要求。送出的內容與拆分前逐位元組相同，沿用 per-request nonce，不需要建置工具，也不增加瀏覽器請求 |
| 2026-12-22 | 照片的發布與刪除集中到 `photo_library`；系統重置改為逐項步驟清單；啟動、還原、重置共用 LINE 重新載入與快取清除 | 相同步驟原本各寫一份（發布 3 處、刪除 2 處），其中一處漏改就會不一致；功能與訊息不變 |
| 2026-12-22 | 公開速率限制改為 `PUBLIC_RATE_LIMIT`（預設 300／分／IP、後台可調），取件與自拍頁版型分開計數；猜錯暫停 10→30 次、自拍合成 6→20 次 | 原本 30 次／分由取件頁、縮圖、下載與每張版型圖片共用；同一個場地 Wi-Fi 的客人共用 IP，實測每分鐘第 8 位取件就被擋、6 個版型的自拍頁開第 5 次就失敗。提高後仍無法暴力猜碼：錯誤另計，30 次即暫停 |
| 2026-12-22 | 後台 WebSocket 斷線會顯示提示，重連後重新載入照片列表；握手被拒時查 `/api/auth/me`（不延長閒置期限），登入已失效就轉到登入頁 | 原本重連後不補抓斷線期間的照片；伺服器重啟後 Session 消失，瀏覽器只拿到 1006，會無止盡重試且畫面沒有任何提示 |
| 2026-12-22 | 新照片通知集中到 `photo_events.PhotoAnnouncer`，同一檔名只通知一次；watcher 加上 `on_moved` | 上傳路由與 Watchdog 各廣播一次，後台張數重複計算；先寫 `.tmp` 再改名的軟體不會觸發 `on_created`，照片直到重啟才有取件碼 |
| 2026-12-22 | 系統重置回傳 `ok`／`failed`，部分失敗時不再顯示完成；未登入者被擋下的登入（403／429）每個來源每分鐘只記一筆操作紀錄；GitHub 沒提供 SHA-256 時拒絕安裝 cloudflared；ngrok 程序意外結束時狀態改為未啟動 | 原本這些情況會顯示錯誤的成功狀態，或讓匿名請求把真正的操作紀錄擠掉 |
| 2026-12-12 | 後台「連線 → Cloudflare Tunnel」：與 ngrok 並列的對外發布方式，快速通道（trycloudflare，免帳號）或具名通道（Token），admin 可從官方 GitHub 下載 cloudflared；與 ngrok 互斥 | 使用者要求可像 ngrok 一樣在網頁設定，且系統要讀到客人真實 IP（不能像修正前的 ngrok 全部是 127.0.0.1）。`cloudflared_manager` 以子程序執行 `cloudflared tunnel --no-autoupdate`，Token 經環境變數 `TUNNEL_TOKEN` 傳入（不在 argv／ps），讀輸出判斷「Registered tunnel connection」、快速通道網址與具名通道下發的 ingress（取公開網域、檢查服務是否指向本機埠）。真實 IP：cloudflared 從 loopback 連入，`X-Forwarded-For` 最後附加客人 IP（Cloudflare 文件、cloudflared issue #1426），所以子程序執行期間 `_is_trusted_proxy()` 信任 loopback，沿用右邊取值；`Cf-Connecting-Ip` 只在可信代理且**沒有** `X-Forwarded-For` 時採用——同機的 ngrok 等轉送者會原樣帶上客人自填的 `Cf-Connecting-Ip`，但一定也帶 `X-Forwarded-For`。`cf-connecting-ip`／`cf-ray` 列入 `DIRECT_LOCAL_PROXY_HEADERS`，經通道的請求不會被當成本機救援。兩個通道同時跑時 QR／Webhook 網址不明確，因此互斥（409）。設定存 `storage/cloudflare_tunnel.json`（列入 `BACKUP_SENSITIVE_FILES`、日誌遮蔽、重置清除；還原後設定變動提示重啟）；下載的執行檔在 `CLOUDFLARED_BIN_DIR`（storage 外），以 GitHub release asset 的 `digest` 驗 SHA-256 |
| 2026-12-11 | 備份範圍檢查：storage 整個目錄都進備份（縮圖除外），後來新增的功能資料都已包含；補三個缺口：① `ngrok_traffic_policy.yml` 列入 `BACKUP_SENSITIVE_FILES`（不含敏感資料的備份不帶它，還原時沿用伺服器目前的版本）② 還原後若 ngrok 執行中，`_reapply_ngrok_after_restore()` 即時套用還原後的 Traffic Policy，網域／Token 改變則提示重啟 ③ 還原的存取限制會擋住執行還原的連線時，`_keep_access_if_restore_locks_out()` 保留還原前的白名單／信任來源／CORS（比照 `_system_settings_guard()`），其餘照備份 | 使用者要求檢查後來的功能是否漏在備份外。Traffic Policy 可放 basic-auth 帳密、OAuth secret 等明文憑證，與 ngrok Token 同組較一致；執行中的隧道原本會繼續用還原前的規則，後台卻顯示還原後的版本；從別的網路做的備份可能把管理員直接鎖在外面，而還原會清除 Session、結果也看不到。日誌、操作紀錄、初始密碼檔、備份工作目錄刻意在 storage 外（不進備份）；前台／後台深淺色與語系偏好只存在瀏覽器 localStorage；取件猜錯暫停、掃描封鎖等是記憶體暫時狀態。`tests/test_backup_scope.py` 會檢查 config 中所有位於 storage 內的路徑都進備份 |
| 2026-12-11 | 模板編輯器改為獨立編輯畫面（使用者選方案 A）：模板卡片可改名；編輯器可拖曳／縮放相片框、吸附對齊、對齊／平均分佈／同尺寸、比例鎖定、拍攝順序、預覽合成、更換底圖；沒有透明區的 PNG 也能上傳 | 槽位新增兩個選填欄位：`layer`（`under` 預設，照片墊在模板下；`over` 照片在模板疊上後才貼，給畫在不透明處的框）與 `photo`（第幾張照片，從 1 起算，同號共用一張）。`photo_groups()` 有 `photo` 時以它分組排序，舊資料沒有時沿用 `mirror_rows`，舊模板行為不變；`mirror_rows` 現在只記錄編輯器的「同一列共用一張」選項。0 個框的模板不會出現在客戶端。更換底圖走 `POST /templates/replace-image`（固定路徑才能套用上傳大小限制），尺寸不同時框依比例縮放，`image_version` +1 讓圖片網址換新避開快取 |
| 2026-12-10 | 後台改為左側選單 + 總覽頁與 15 個單一主題頁面，卡片統一為標題列／內容／動作列，系統參數拆成「防護參數」（安全）與「維運參數」（系統），備份／還原／刪除還原前資料的密碼改用確認視窗 | 使用者反映後台功能越加越多、越來越雜亂。比較過「左側選單 + 總覽」與「上方兩層分頁」，使用者選左側選單：項目變多也不擠，活動當天在總覽一眼看到 ngrok、LINE、自拍狀態。兩組系統參數共用同一支 API，各自儲存時保留另一張卡片尚未儲存的輸入 |
| 2026-12-10 | 後台「安全 → 操作紀錄」：記錄誰、何時、從哪個 IP 做了哪個後台操作，admin 可篩選、翻頁、下載 CSV | 使用者要求。由最外層（GZip 以內）的 `audit_admin_actions` middleware 統一記錄 `/api/admin`、`/api/auth` 底下的非 GET 請求與 `AUDIT_GET_ROUTES`（下載備份／金鑰／日誌／操作紀錄），不必在每條路由加程式碼；操作名稱查 `AUDIT_ACTION_LABELS`（`tests/test_audit_log.py` 檢查每條後台路由都有名稱，**新增後台路由必須補上名稱或列入 `AUDIT_SKIP_ROUTES`**）。操作者在 `call_next` 之前由 Session 取得（登出、改密碼、還原後 Session 會失效）；登入由路由以 `audit_note(actor=…)` 補上輸入的帳號。路由補充說明用 `audit_note()`，它改的是 contextvar 裡的同一個 dict（BaseHTTPMiddleware 在子工作執行路由，重新 set 傳不回來）。被 middleware 擋下、沒進路由的請求自行比對路由以取得名稱與路徑參數。只記已登入者的成功、401／403 與 5xx（維護 503 除外），其餘 4xx 沒有實際執行；未登入請求只記登入。**不記錄 request body**。檔案 `LOG_DIR/audit.log`（JSON Lines，storage 以外：不進備份、不被還原覆蓋或重置清除，因此不需加入 `_reload_state_after_restore()`），依大小輪替，每筆遞增 id（重啟從檔案最後一筆接續），翻頁游標用 id。來自請求的字串去控制字元並截斷；CSV 對 `= + - @` 開頭加 `'` 防公式注入。僅 `SUPER_ADMIN_USERNAME` 可讀；`settings_cli` 等伺服器端指令不經 HTTP，不會出現在操作紀錄 |
| 2026-12-10 | 前台深淺色模式：自拍、取件、照片頁共用 `partials/public_theme.html`，預設跟隨裝置、右上角可手動切換（`pb-public-theme`）；首頁維持原本深色設計不切換 | 使用者要求前台加深色模式。首頁本來就是深色底圖＋遮罩＋雪花，淺色版會讓白色雪花與積雪消失，所以不動；三個淺色頁面改用 CSS token。用一份片段＋佔位符而非各頁複製，避免三頁的切換邏輯日後不同步；片段仍是 inline + nonce，不新增靜態 JS 掛載 |
| 2026-12-10 | 資安檢測 L7、L8：舊 SHA-256 帳號驗證時也跑一次 PBKDF2；登入失敗紀錄 `_failed_logins` 上限 `_FAILED_LOGINS_MAX_ENTRIES`（表滿先清過期，再丟最舊、未達鎖定門檻的紀錄）；公開取件 `GET /api/photo/{code}` 改由 `photo_metadata.plan_clean_photo()` 移除中繼資料後串流 | L7：不存在的帳號早已跑假雜湊，但舊帳號只算 SHA-256，回應時間仍能分辨；帳號名稱可任意填，每小時清理之間沒有上限。L8：相機直接放入的原檔帶機型、序號、GPS，取件下載原樣送出。不重新編碼：JPEG 只重組檔頭（保留 JFIF、ICC、Adobe 與解碼表格，丟棄其他 APPn、COM 與 EOI 後的附加預覽圖），影像資料按位元組串流，畫質不變也不多佔磁碟；原本的 Orientation 另寫成只含該欄位的最小 EXIF，直拍照片不會變橫。PNG 丟 `PHOTO_STRIP_PNG_CHUNKS`。解析失敗改用 Pillow 重新編碼（不帶中繼資料）。`storage/incoming/` 原檔與管理端 `/static/incoming/` 不變。回應為 `StreamingResponse`，不支援 Range |
| 2026-12-10 | 網頁取件 `/pickup`：訪客輸入取件碼後以 JSON `POST /api/pickup` 查詢，成功跳轉既有 `/download/{code}`；首頁加入口。所有公開取件入口（`/api/pickup`、`/download/{code}`、`/api/photo/{code}`、`/thumb`）改走 `resolve_pickup_code()`：先查「猜錯暫停」→ 既有 `check_code_rate_limit` → `_normalize_pickup_code()` 白名單 → 查表 → 確認檔案在 `INCOMING_DIR` 內；失敗一律同一個 404（格式錯、查無、檔案不在都一樣）並計入 `_pickup_fail_log`，達 `pickup_fail_limit` 即暫停該 IP 的取件查詢 `pickup_block_duration_seconds`（後台系統參數可調）。LINE 的 `lookup_code()` 套同一白名單但不做容錯正規化（輸入會原樣放進網址），行為不變 | 使用者希望不一定要透過 LINE 取件，並擔心輸入框成為資安破口。沒有資料庫，查詢是記憶體 dict，不存在 SQL 注入；實際風險是暴力猜碼（32^6 ≈ 10 億組，但照片數多時單 IP 每分鐘 30 次一天可猜 4 萬組），所以加「只算錯誤」的暫停，正常客人看縮圖／下載不累計；成功查詢不重設計數，避免攻擊者夾帶自己的有效碼。只收 JSON 且有 Origin 時須為本站，避免他站讓訪客瀏覽器代猜而害訪客被暫停。暫停只影響取件、不影響其他頁面；與掃描封鎖一樣是單程序記憶體狀態。共用出口 IP（未設 `TRUSTED_PROXY_IPS` 的獨立 ngrok）時，一人猜錯會讓所有人暫停取件 |
| 2026-12-09 | 防爬蟲：`/robots.txt` 全站禁止、所有回應加 `X-Robots-Tag`、各頁加 robots meta；ngrok 範本新增「擋掉搜尋引擎與 AI 爬蟲」 | 使用者要求先防爬蟲、會干擾使用的不做（不做 F12 偵測）。noindex 不影響聊天軟體連結預覽，所以取件連結分享照常；ngrok 範本以 `req.user_agent.contains()` 列舉爬蟲名稱（不用 `is_bot`，它會連 LINE／Facebook 預覽一起擋），並排除 `/api/line/` |
| 2026-12-09 | 後台「連線 → 外網 ngrok」的「ngrok 防護規則」卡片：admin 以 YAML 編輯 ngrok Traffic Policy，啟動 ngrok 時套用、執行中儲存即時更新 | 使用者要求在 ngrok 邊緣加防護（IP 限制、限流、擋掃描）。原始 YAML 存 `storage/ngrok_traffic_policy.yml`（保留註解、重置清除；2026-12-11 起列為高敏感資料，見該列）；`ngrok_policy.parse_policy()` 以 `yaml.safe_load` 解析，只檢查結構（`on_tcp_connect`／`on_http_request`／`on_http_response`、規則 `name`／`expressions`／`actions`、動作 `type`／`config`），拒絕錨點／別名（轉 JSON 會展開）與無法轉 JSON 的值，大小 64 KB、200 條上限；動作細節交給 ngrok，agent 的錯誤原文回傳後台。pyngrok 9 走 agent `/api/endpoints`，`traffic_policy` 以 JSON 物件隨 `connect()` 送出；即時更新用 `PUT /api/endpoints`，agent 會整個取代 endpoint，所以必須帶 name、url、upstream 與建立時的選項（`_tunnel_options`），不帶 `traffic_policy` 即移除。即時更新失敗時檔案仍儲存，提示重新啟動。已儲存的 policy 壞掉時拒絕啟動 ngrok（不默默以無防護上線）。只有 admin 可讀寫（規則可能含管理員 IP），儲存需密碼再確認；救援為 `settings_cli clear-ngrok-policy` + SSH 通道重新啟動 ngrok。`validate` 端點不寫 storage，列入 `BACKUP_GUARD_EXEMPT_PREFIXES` |
| 2026-12-08 | 登入失敗鎖定改以「帳號＋來源 IP（IPv6 /64）」計算；已登入後的密碼再確認（備份、還原、存取設定、重置、清空照片、改密碼）另用 `auth.CONFIRM_SCOPE` 計數；不存在的帳號也跑一次 PBKDF2 | 只以帳號計算時，任何人每 10 分鐘送 5 次錯誤密碼就能把固定名稱的 admin 一直鎖在外面；再確認打錯也不應連帶鎖住登入 |
| 2026-12-08 | 只有 admin 能新增帳號與修改 ngrok Token／網域、LINE 憑證；改密碼（自己或 admin 重設他人）都要輸入操作者自己目前的密碼；一鍵重置與清空所有照片需再次輸入密碼 | 一般帳號 session 被盜用時，不能藉此建立後門帳號、換掉外部憑證或直接改掉密碼；無法復原的刪除比照備份還原的再確認 |
| 2026-12-08 | `X-Forwarded-For` 改從右邊取第一個非可信代理的位址；`TRUSTED_PROXY_IPS` 可寫 CIDR；速率限制與掃描封鎖的 IPv6 計數單位為 /64；LINE Bot 每位使用者每分鐘最多查 10 次取件碼 | 取最左邊的值在代理「附加」模式下可被偽造；一個 IPv6 用戶就有整個 /64 可輪換；LINE 通道原本不經過任何速率限制 |
| 2026-12-08 | 自拍合成改為邊解碼邊縮小：JPEG 以 `draft()` 依槽位尺寸（`COMPOSITE_SLOT_OVERSAMPLE` 倍）縮小解碼，一次處理一張；單張上限放寬到 1.7 億像素，非 JPEG 上限 2,500 萬像素，單一請求像素總和上限 6 億 | 原本所有照片先完整解碼再合成，0.8 MB 的 5,000 萬像素 JPEG 解碼後約 150 MB，4 張實測約 990 MB，未登入即可把服務打到 OOM；改後同情境約 85 MB。自拍頁本來就在手機端縮到 1600px，正常客人不受影響 |
| 2026-12-08 | 自拍合成的開放狀態、速率限制與磁碟空間（`min_free_storage_bytes`）改由 `gate_customer_composite` middleware 在讀取上傳內容前檢查 | FastAPI 會先把整個 multipart（最多約 145 MB）收進暫存檔才執行路由，放在路由裡檢查擋不住頻寬與磁碟消耗 |
| 2026-12-08 | 公開照片集 `GALLERY_CONFIG_DEFAULTS["enabled"]` 預設改為關閉，後台開關旁註明開啟後所有照片（含客人自拍）都會公開 | 照片集開啟時任何人不需取件碼就能看到所有照片的縮圖；營運方實際活動也因隱私考量未開啟。已存在 `gallery_config.json` 的站台維持原設定 |
| 2026-12-08 | 正式模式下，本機直接連線（`is_direct_local_request()`）且網址主機為 `LOOPBACK_HOSTNAMES`（localhost／127.0.0.1／::1）時，`origin_allowed()` 信任該請求自己的 Origin | 撰寫正式部署指南時發現：`PRODUCTION_MODE=true` 不信任請求自身的網址，經 `ssh -L` 通道開 `http://localhost:8000/admin` 登入會被 Origin 檢查以 403 擋下，文件記載的救援方式在正式環境無效。只限 loopback 主機名稱，避免 DNS rebinding 以任意 Host 借用本機例外；經代理／ngrok 的連線帶轉送標頭，不適用 |
| 2026-12-08 | 後台「系統 → 系統日誌」：admin 可檢視、篩選、下載伺服器日誌 | 使用者要求（日誌等級已可在後台調整，卻看不到日誌）。原本日誌只到 stderr（systemd 下是 journald，服務帳號讀不到；Windows 在主控台），因此 `log_store.LogStore` 另以 `RotatingFileHandler` 寫 `LOG_DIR/photobooth.log`（預設 `backend/logs`，在 storage 外：不進備份、不被重置清除；2 MiB × 6 份），掛在 root 與 `uvicorn`、`uvicorn.access`（這兩個不往 root 傳遞）。**寫入時**以 `Redactor` 遮蔽 key=value 形式的密碼／Token／Cookie、`Bearer`、已知憑證值（`_log_secret_values()`：環境變數與 LINE／ngrok 設定檔，快取 30 秒，儲存憑證與還原後 `invalidate_secrets()`）與取件碼路徑；讀取時再遮蔽一次。多行訊息後續行縮排，避免偽造紀錄開頭。IP 於讀取時預設遮蔽成 `a.b.x.x`。分頁游標為「最舊一筆時間戳 + 同時間戳中更早的筆數」，持續寫入時翻頁不重複不遺漏。讀取日誌本身的 access log 不寫檔（避免 5 秒自動更新洗版）；下載以 WARNING 記錄操作者。僅 `SUPER_ADMIN_USERNAME` |
| 2026-12-08 | 後台「安全 → 存取限制」：`ADMIN_ALLOWED_NETWORKS`、`CSRF_TRUSTED_ORIGINS`、`CORS_ORIGINS`、`SCAN_SENSITIVE_PATHS`、`SCAN_NESTED_SENSITIVE_SUFFIXES` 改為可在後台即時調整（B 組，沿用系統參數機制的清單型設定） | 使用者要求。防鎖死：`_system_settings_guard()` 在寫入前檢查目前連線的 IP 仍在白名單內、目前 Origin 仍被信任、掃描清單不會擋到現有路由（路徑參數以 x 代入取樣）；白名單、信任來源與 CORS 變更需重新輸入密碼（`password=True`）。救援通道（使用者部署在無桌面的 Linux 伺服器，只靠本機瀏覽器不夠）：① `python -m app.settings_cli reset-access` 經 SSH 清除白名單／信任網址／CORS，執行中的服務由 `_system_settings_watch_task` 每 5 秒比對設定檔 mtime/size/inode 自動重新載入；② SSH 通道連到服務埠時屬 `is_direct_local_request()`（TCP 來源 loopback 且無 `DIRECT_LOCAL_PROXY_HEADERS` 任一轉送標頭），一律通過白名單；ngrok 與反向代理從本機連入但必帶 `X-Forwarded-For`，因此不適用。CORS 以 `RuntimeCORSMiddleware.is_allowed_origin()` 讀即時設定，後台不接受 `*`。清單型環境變數只要存在（含空字串）即鎖定 |
| 2026-12-08 | 後台「系統」分頁拆成「安全」（帳號管理、系統參數，之後的 IP 白名單）與「維護」（系統效能、加密備份、還原備份、系統重置），共 6 個分頁 | 使用者選擇：系統分頁卡片過多、太長；按「誰能進入、怎麼防護」與「資料維護」分開。維護分頁沿用 `tab-system` id，舊網址 `#system` 仍開啟維護分頁，另加 `#maintenance` 別名。分頁內卡片對目前帳號全部隱藏時，`updateTabVisibility()` 連分頁按鈕一起隱藏（非 admin 看不到「維護」）；新增只有 admin 可見的卡片時，在 `loadAccounts()` 切換 `hidden` 後會自動套用 |
| 2026-12-08 | 後台「安全 → 系統參數」：登入／自拍速率限制、掃描偵測三項、磁碟空間警戒值、還原上傳時限、日誌等級改為可在後台即時調整（僅 admin） | 使用者希望不用改環境變數重啟即可調整。規格集中在 `config.py::SYSTEM_SETTING_SPECS`（環境變數名、預設、上下限、後台顯示單位），`runtime_settings.RuntimeSettings` 負責載入、嚴格驗證（拒絕字串數字與布林）、原子寫入 `storage/system_settings.json`；`main.setting(key)` 讀取即時值，`apply_runtime_settings()` 同步日誌等級與 `RestoreManager.window_seconds`。**優先序：環境變數 > 設定檔 > 預設**，有環境變數時後台唯讀（與 LINE／ngrok 一致，方便部署端強制鎖定）。登入速率限制下限 5，避免把自己鎖在外面。設定檔非敏感，隨一般備份備份；還原後於 `_reload_state_after_restore()` 重新載入，系統重置恢復預設。變更以 WARNING 記錄操作者與新舊值。IP 白名單等會影響能否進入後台的設定（B 組）之後可沿用同一機制，但需加上「儲存前確認目前連線仍在名單內、本機一律可進入」的保護 |
| 2026-12-08 | 備份可取消且建立中受保護；還原上傳加上時限 | 使用者要求：建立中顯示進度並可取消（`DELETE /api/admin/backup/{id}`、`BackupJobManager.cancel_running()`，進度回呼拋出例外中止並刪檔）；建立中其他會改動資料的管理端狀態變更由 `backup_running_guard` middleware 回 409 警告，前端 axios 攔截器以 `confirmAction` 詢問一次，確認後帶 `X-Backup-Cancel-Confirm: 1` 重送，伺服器先取消備份再執行；不影響備份的路徑列在 `BACKUP_GUARD_EXEMPT_PREFIXES`；未登入請求不檢查也不能取消。客戶自拍與 Watchdog 不擋，仍沿用單次讀取雜湊的一致性保證。還原從開始上傳起須在 `BACKUP_RESTORE_WINDOW_SECONDS` 內上傳完備份並送出金鑰，串流中逾時回 408，等待金鑰逾時由每分鐘的 `_backup_housekeeping_task` 刪除（不再只在開啟後台時才清） |
| 2026-12-08 | 改為「一份備份配一把金鑰」：每次建立備份產生新的隨機金鑰，與 `.pbbak` 一起下載成同名 `.pbkey`；還原需同時上傳同一組的兩個檔案；移除伺服器端金鑰（`BACKUP_ENCRYPTION_KEY`、`BACKUP_KEY_FILE` 與後台金鑰管理） | 使用者希望一把金鑰外流只影響一份備份，且伺服器不長期保存金鑰。分析確認原設計 nonce 不會重複（每檔隨機 salt 經 HKDF 衍生獨立金鑰、檔內計數器），也遠低於 GCM 使用量上限，故不改用 GCM-SIV、格式不變（舊備份配當時的金鑰檔仍可還原）。金鑰只存在記憶體：建立後 30 分鐘內可重複下載金鑰檔、備份檔只能下載一次；還原時金鑰隨上傳的備份保存在記憶體，配錯時保留上傳檔讓管理員重選金鑰 |
| 2026-12-08 | 後台「系統 → 還原備份」：上傳 `.pbbak` → 背景完整解密驗證並顯示摘要 → 重新輸入密碼確認 → 維護模式還原 | 上傳以 raw body 串流寫到 storage 外（`BACKUP_RESTORE_MAX_UPLOAD_BYTES` 由 `RequestBodyLimitMiddleware` 與端點雙重限制），只接受加密備份；確認後 `restore_maintenance_gate` 讓其他 HTTP 請求回 503（還原狀態與 `/health/live` 例外），WebSocket 以 1012 關閉、等待進行中請求（最多 15 秒）、停止 Watchdog、等縮圖工作，再以 `restore_backup(require_encrypted=True)` 替換；成功後 `_reload_state_after_restore()` 重載所有記憶體快取、帳號與 LINE，清除所有 Session；失敗時 storage 不變、Session 保留。整個目錄改名失敗（Windows 檔案鎖）時重試後逐項搬移並可復原。解壓時超出清單大小立即中止。還原前資料不自動刪除，後台以密碼確認後手動刪除。ngrok 隧道不重啟（2026-12-11 起執行中會即時套用還原後的 Traffic Policy，見該列） |
| 2026-12-08 | 後台「系統 → 加密備份」：admin 重新輸入密碼後建立 `.pbbak` 加密備份並一次性下載；可選是否含高敏感資料（預設不含） | 使用者希望不用指令即可下載備份，且任何解開、修改或重新壓縮後的檔案都無法還原。採 AES-256-GCM 分段加密（HKDF 每檔獨立金鑰、計數器 nonce、header 與 final 旗標作為 AAD，防截斷／重排），金鑰原本只在 `BACKUP_ENCRYPTION_KEY` 環境變數（之後改為每份備份專屬金鑰，見上）；ZIP 直接串流進加密器，明文不落盤；工作目錄在 storage 外，下載一次即刪除、30 分鐘逾時清除。未暫停 Watchdog：JSON 皆為原子寫入，每檔單次讀取同時雜湊，跨檔案新增照片可由啟動時補發取件碼處理。不含敏感資料的備份還原時沿用目前的帳號與憑證 |
| 2026-12-07 | 管理後台改為 5 個分頁（照片／活動／首頁／連線／系統），移除 Tailwind CDN 改用頁內 CSS；視覺維持原本的和風樣式 | 長期疊加使後台凌亂，按使用情境重新分組；曾試過較柔和／現代化的改版，使用者偏好原本風格而還原。舊分頁名稱由 `TAB_ALIASES` 相容 |
| 2026-12-07 | 管理員可在後台上傳或移除 ICO 網站圖示；未設定時 `/favicon.ico` 回傳 204 | 圖示固定儲存於 `storage/favicon.ico`，上傳時驗證 ICO 格式與 1 MiB 大小上限，管理端狀態變更沿用 Session／CSRF／Origin 保護；favicon 是公開資源，系統重置會一併移除 |
| 2026-12-07 | 系統公告使用獨立 `announcement_config.json`；後台設定開關與最多 800 字 Markdown，首頁顯示可關閉的浮窗 | 公告與 Gallery／首頁標題是不同設定域；Markdown 使用 CommonMark 與表格擴充渲染，公開 API 僅回傳經 HTML allowlist sanitizer 清理的結果；關閉僅存於當次頁面 DOM，重新載入後依管理員設定顯示 |
| 2026-12-01 | 管理端新增選用 IP/CIDR 白名單、CSRF token 與 Origin 驗證；Session 只由認證 HTTP 操作刷新 | 保護管理介面、避免 WebSocket 背景活動延長閒置期限；公開取件、自拍與 LINE webhook 不套管理端檢查 |
| 2026-11-21 | 敏感路徑與異常 404 以 HTTP middleware 按來源 IP 計數，達門檻暫時回傳 429 | 此 middleware 套用於所有 HTTP 路徑（頁面、API、靜態資源）；達門檻後同一來源的所有 HTTP 請求均會暫時回傳 429。來源僅透過 `get_client_ip`；Uvicorn 停用代理標頭處理；直接比對敏感清單，巢狀比對僅限設定的精確結尾（預設 `/.env`、`/.git/config`、`/.git/head`），排除已匹配路由、已掛載靜態目錄及 `/.well-known`；一般 404 僅計入未匹配路由。自訂敏感清單不得列入有效路由。記錄和封鎖為單程序記憶體狀態，隨每小時清理任務移除過期項，重啟清空、多 worker 不共用；共用 IP 可能誤封，WebSocket 不受 HTTP middleware 限制；已在處理中的請求不保證中止 |
| 2026-11-14 | 後台「列印」改為管理員瀏覽器端列印（部分推翻 2026-06-02 移除 printer）：照片卡片的列印按鈕將圖片載入隱藏 `#printArea`，以 `@media print` 僅顯示該圖並呼叫 `window.print()` | 原設計由伺服器直接列印且僅限本機，經 ngrok 的管理員無法使用；使用者決定直接開啟該管理員自己系統的列印視窗；因此移除 `print_service.py`、`print_config.json` 與相關 API，無新增伺服器端點或常數；圖片經已受保護的 `/static/incoming/` 載入，需管理員登入 |
| 2026-11-14 | 後台「相機拍照」採 USB 網路攝影機模式（Sony USB Streaming / Imaging Edge Webcam、Canon EOS Webcam Utility），以瀏覽器 `getUserMedia` 擷取並推入既有上傳佇列 | digiCamControl 對 Sony 僅支援舊 Wi-Fi API；不引入相機 SDK、後端零新依賴；解析度受 UVC 限制；需 localhost 或 HTTPS。**現行程式狀態：** `Permissions-Policy` 僅 `/app` 設為 `camera=(self)`，`/admin` 目前為 `camera=()`；此列原先記載的 `/admin` 放寬已不符合目前實作。**後台相機拍照功能其後已移除**（commit `9f61109`），本列僅為歷史紀錄 |
| 2026-11-14 | 槽位偵測過濾邊緣透明區 | 模板外圍透明留白會被誤判為槽位；若透明區碰到影像邊緣且存在內部透明區則捨棄，全部皆碰邊（滿版槽位）則保留；取捨：混合版型中刻意貼邊的槽位會被丟棄，需調整模板 |
| 2026-11-13 | 合成採「等比例放大填滿槽位、置中裁切」（`ImageOps.fit`），不留白、不變形；`/app` 相簿上傳不在瀏覽器端裁切 | 客戶要求照片直接符合框架；曾試過 `ImageOps.contain`（完整放入、留白）但被否決；相簿照片只在瀏覽器端縮到最長邊 1600px，裁切統一由伺服器處理，避免相機與相簿兩條路徑結果不一致、也避免二次裁切 |
| 2026-11-13 | 模板支援左右對稱 `mirror_rows`：同一列（垂直重疊超過一半）的槽位共用一張照片；上傳時若每列恰好 2 槽位則自動啟用，後台可勾選/取消 | 客戶版型為左右對稱（4 列 × 2 = 8 槽放 4 張）；`template_service.photo_groups()` 是「需要幾張照片」的唯一依據，`/api/v1/customer/templates` 只回傳每組的代表槽位，`customer_composite` 驗證照片數須等於組數；舊模板無此欄位視為 false，行為不變 |
| 2026-11-13 | 後台可刪除誤判槽位（確認後立即儲存，至少保留 1 個）；`/app` 新增「從相簿選取照片」（可多選，依序補滿槽位）；相機被拒絕時仍可用相簿 | 偵測可能誤判；使用者不一定能用相機；HTTPS 檢查失敗（非安全環境）時仍整頁顯示提示，不提供相簿上傳 |
| 2026-11-13 | 合成功能以「選用」形式回歸（部分推翻 2026-06-02 移除 compositor）：模板上傳 + Alpha 槽位偵測 + 客戶自拍頁 `/app` + `/api/v1/customer/*` | 客戶需要自拍並套用版型。破壞性最小設計：**未上傳模板且未開啟 `selfie_config.json` 的 `enabled` 時行為與原本完全相同**；合成結果寫入 `incoming/` 並走既有取件碼、Gallery、縮圖、`protect_static_incoming`，**不新增 `/static/exports`、`/static/qr` 公開路徑**（會繞過取件碼）；偵測用 Pillow + numpy 逐列連續區段 union-find（不引入 OpenCV）；後台沿用 `/api/admin`，僅客戶公開端點使用 `/api/v1/customer`；LINE 沿用「輸入取件碼」流程，**不接受客戶端傳入 LINE userId、不新增 push**；公開端點須通過活動開關、`check_selfie_rate_limit`（IP 維度）、單張 12 MB / 50M 像素上限、`_composite_semaphore` 併發上限；模板 id 由伺服器產生（`tpl_` + 12 hex），路徑經 regex + `relative_to` 驗證；相機控制與列印不在此階段 |
| 2026-11-13 | `/app` 路徑的 `Permissions-Policy` 為 `camera=(self)`，其餘路徑維持 `camera=()` | `getUserMedia` 需要相機權限，原全站 `camera=()` 會直接封鎖；僅對 `SELFIE_PAGE_ROUTE` 放寬到同源，其餘頁面不變；CSP 未改動（`/app` 與其他公開頁一樣 `style-src` nonce-only） |
| 2026-11-12 | ngrok 支援自訂網域（`NGROK_DOMAIN` / 後台「自訂網域」→ `ngrok_config.json` 的 `domain`；`POST /api/admin/ngrok/domain`） | 原 `ngrok.connect(port, "http")` 未帶 `domain`，訂閱用戶只能使用隨機免費網域；`ngrok_manager.normalize_domain()` 驗證並去除協定／路徑，`start_tunnel(..., domain=)` 有值才傳給 pyngrok；環境變數優先序高於 JSON，與 token 一致；token 與 domain 共用同一設定檔，儲存任一項須先讀取再合併（`_read_ngrok_config`），不可覆蓋另一欄位 |
| 2026-11-11 | `admin` 為最高管理者（`config.py::SUPER_ADMIN_USERNAME`）；改密碼僅限本人，刪帳號僅 admin；改自己密碼後前端跳轉 `/login`，後台 axios 401 攔截器導向登入 | 原本任一管理者可改/刪任何帳號；改密碼會銷毀該帳號 session，前端未跳轉導致後續請求 401 才發現；`/api/admin/accounts` 回傳 `current` / `super_admin` 供前端隱藏無權限按鈕，後端仍為權限判斷依據 |
| 2026-11-10 | 浮水印字型變更自動使公開縮圖快取失效（`sync_wm_font_cache()` + `wm_version` 含字型） | 安裝 CJK 字型後，舊的方塊版 `pub_*.webp` 仍留在快取；後台重存「相同」浮水印文字不會觸發 `invalidate_public_thumbs()`（僅文字變更才清），所以純中文一直顯示舊圖，加一個數字（文字改變）才重新產生；啟動時比對 `THUMB_DIR/wm_font.marker` 記錄的字型路徑，不同則清快取；`wm_version` 改為 `md5(文字\|字型路徑)`，使瀏覽器 24 小時快取一併失效 |
| 2026-11-10 | `_wm_font()` 字型清單移至 `config.py::WM_FONT_CANDIDATES`，新增 Linux CJK 字型與 `fc-match` 備援 | Linux 上原清單只剩 DejaVu / Liberation（無 CJK 字形），Windows 路徑不存在，繁中浮水印顯示方塊；清單改為 Windows → Noto Sans CJK → WenQuanYi → Droid Fallback → macOS → 拉丁字型，並以 `fc-match :lang=zh-tw` 補足；結果以 `lru_cache` 快取；Linux 需安裝 `fonts-noto-cjk` 或 `fonts-wqy-zenhei`；更換字型後須重存浮水印文字以觸發 `invalidate_public_thumbs()` |
| 2026-06-06 | Login form 移除 `method="post" action="/api/auth/login"`（撤銷 2026-06-03 決策）| 登入由 JS 攔截並以 JSON POST 提交；2026-12-01 起另外要求 CSRF token 和 Origin 驗證，不依賴 CORS 作為唯一防線 |
| 2026-06-06 | 公開頁面移除 Tailwind Play CDN（admin 的歷史例外已由階段 4 取代） | 當時 `index.html` 先改用 nonce CSS，`admin.html` 暫留 Tailwind CDN 並以 `/admin` 的 `style-src 'unsafe-inline'` 相容；階段 4 已移除 admin CDN、改用本地 CSS，並讓所有路徑統一使用 per-request style nonce。早期模板的 inline `style=""` 亦已改為具名 CSS class。 |
| 2026-06-06 | 動態 `@font-face` 注入改用預埋 `<style nonce>` + CSSOM 修改（`style-src nonce` 修補的必要手段）| `applyFont()` 原本以 `document.createElement('style')` 動態插入 `@font-face`；移除 `style-src 'unsafe-inline'` 後，動態建立的 `<style>` 元素無 nonce，被 CSP 封鎖；解法：HTML 預埋 `<style id="custom-font-style" nonce="__CSP_NONCE__">` 空元素，JS 改為 `document.getElementById('custom-font-style').textContent = "@font-face{...}"`（CSSOM `.textContent` 操作已通過 nonce 審核的元素，不觸發 CSP 重新驗證）；`element.style.property = value`（CSSOM API）亦不受 CSP style-src 管控，可安全使用 |
| 2026-06-04 | `download.html` 照片改用 Canvas 渲染；下載按鈕改為 Web Share API 優先；顯示改用縮圖；下載進度條 | 原 `<img src="/api/photo/{code}">` 在 DOM 暴露圖片 URL，右鍵即可另存；改用 Canvas + blob URL（同 Gallery 做法）避免 URL 暴露。**顯示效率**：Canvas 載入 `/api/photo/{code}/thumb`（480px WebP 縮圖，重用 `{filename}.thumb.webp` 快取，無浮水印）；下載時才 fetch 全尺寸原圖。**下載邏輯**：`_fetchWithProgress()` 以 `ReadableStream` reader 逐塊讀取回應並回報進度；有 `Content-Length` 時顯示 `0%→100%` 百分比進度條，無 `Content-Length` 時改為 `dlSweep` shimmer 動畫 + 已接收 bytes；下載完成後進度條短暫停留再淡出；**Web Share API 僅限觸控設備**（`window.matchMedia('(pointer: coarse)').matches`），桌機即使支援 `navigator.canShare` 也跳過，直接 blob URL 下載；AbortError 視為取消；行動裝置（`pointer: coarse`）且無 Web Share 時顯示 `.mobile-hint`。**照片顯示**：改用 `<img src="/api/photo/{code}/thumb">` 直接顯示縮圖（不用 canvas + blob URL）。Canvas 在 iOS Safari 有 `opacity: 0`（來自 `.anim`）與 `.loading` class 覆蓋 `fadeUp` animation 的衝突，導致元素永遠不可見；加上 iOS Safari 的 blob URL → canvas drawImage 不穩定。download 頁 `{code}` 本身即可見，img src 無額外洩漏。防儲存靠：CSS `-webkit-touch-callout: none`（iOS 長按選單）+ `pointer-events: none` + 覆蓋 overlay div + JS contextmenu/dragstart 攔截。body `overflow-x: hidden` 允許垂直捲動。`dl.loadError` 翻譯鍵供 img.onerror 顯示錯誤提示。**縮圖格式**：`/api/photo/{code}/thumb` 依 `Accept` header 自動選格式 — 含 `image/webp` 回 WebP（`.thumb.webp`），否則回 JPEG（`.thumb.jpg`）；iOS 13 等舊版瀏覽器不帶 `image/webp`，故自動降為 JPEG；`generate_thumbnail` 加 `fmt` 參數（預設 `"WEBP"`，向下相容）；刪除/清除照片時兩種縮圖皆清除。**ngrok 攔截**：預覽圖改為 `fetch()` 載入（而非 `<img src="">` 直接載入），請求帶 `ngrok-skip-browser-warning: 1` header 繞過 ngrok free tier 的瀏覽器警告頁（不帶此 header 時 ngrok 對 `<img>` 子資源請求也可能回傳 HTML 警告頁，觸發 `img.onerror`）；同時帶 `Accept: image/webp,...` 或 `Accept: image/jpeg,...`（由 canvas.toDataURL 偵測 WebP 支援度決定）；`_fetchWithProgress` 也加上同樣的 header，確保下載按鈕在 ngrok 環境也能正常取得原圖 |
| 2026-06-04 | CSP `unsafe-inline` 移除：採用 Nonce 方案 | 備選方案「抽出 .js/.css 靜態檔」須新增 mount 且 JS 與 HTML 緊密耦合，維護負擔大；「靜態 CSP Hash」每次改 inline 內容都要重算 hash，與直接編輯 HTML 的開發流程衝突；Nonce 方案：`add_security_headers` middleware 在 `call_next` 之前生成 `secrets.token_urlsafe(16)` 存入 `request.state.csp_nonce`，路由層呼叫 `apply_nonce(html, nonce)` 替換 `__CSP_NONCE__` 佔位符；4 個 HTML 模板的 `<script>`（無 src）與 `<style>` 標籤均已加 `nonce="__CSP_NONCE__"`；HTML cache 仍有效（快取含佔位符的模板，替換在記憶體進行，開銷遠小於磁碟 I/O） |
| 2026-06-04 | `style-src` 無法與 Tailwind Play CDN 共用 nonce（已由階段 4 取代） | Tailwind Play CDN（`cdn.tailwindcss.com`）會動態插入沒有 nonce 的 `<style>`；當時因此讓 `/admin` 使用 `style-src 'unsafe-inline'`。階段 4 已移除 admin Tailwind CDN，改用本地 CSS，所有頁面現在皆可使用 per-request style nonce。 |
| 2026-06-04 | HTML 模板全面移除 inline event handler（attribute 形式），改用 `addEventListener` | inline event handler（`onclick="…"`、`onchange="…"` 等 attribute 形式）屬於「inline script」；在 `script-src` 含有 `nonce-*` 但不含 `unsafe-inline` 的 CSP Level 3 環境下，瀏覽器對這類 attribute event handler **一律封鎖**，且無法為其附加 nonce（nonce 只對 `<script>` 元素本體有效）；0.4.9 nonce 化完成後，所有頁面的互動按鈕功能全部靜默失效（無 console error，僅 handler 不執行）；修正方式：admin.html 22 個 handler 全部移至 `DOMContentLoaded` 的 `addEventListener` 呼叫，動態生成的重試按鈕改用 `data-uid` + 事件委派；index.html 1 個；login.html 的 hover 效果改為 CSS `:hover`；download.html 無 script，無需修改 |
| 2026-06-04 | `/static/incoming/` 受 `protect_static_incoming` middleware 保護 | 攻擊者可 GET `/api/gallery` 取得所有照片 filename，再直接 GET `/static/incoming/{filename}` 繞過取件碼取得全解析度原圖（浮水印保護完全失效）；middleware 在 auth 失敗時回傳 401，管理員 session 正常通過，不影響後台功能 |
| 2026-06-04 | 登入端點新增 IP 維度速率限制（`check_login_rate_limit`） | 帳號維度鎖定（5 次 / 10 分鐘）可被「帳號噴灑攻擊」規避（每帳號各試 4 次，無限輪流）；IP 維度限制（預設 10 次 / 分鐘，`LOGIN_RATE_LIMIT` 環境變數可調整）為補充防線；記錄在 `login_request_log` 並隨 `_session_cleanup_task` 每小時清理孤兒鍵 |
| 2026-06-04 | `get_client_ip()` 改為僅在 `TRUSTED_PROXY_IPS` 命中時才信任 `X-Forwarded-For` | 原實作無條件信任 `X-Forwarded-For`；攻擊者設定任意假 IP 標頭即可規避取件碼與登入的所有速率限制；改為「信任白名單代理 IP」模式，與業界 nginx / haproxy 搭配的標準做法對齊；獨立部署（無反向代理）則完全不信任 |
| 2026-06-04 | `open_incoming_folder()` 改用 `request.client.host` 做本機判斷 | 原本以 `Host` header 檢查是否為 localhost；`Host` header 是 HTTP 層欄位，用戶端可偽造；透過 ngrok 的外部請求可設 `Host: localhost` 繞過判斷，觸發 `explorer.exe` 開啟資料夾（雖需 admin auth，但資訊洩漏風險）；改用 TCP 連線遠端 IP（`request.client.host`）才能真正確認是本機連線 |
| 2026-06-04 | 字型上傳改為支援多選批次 | 使用者每次只能選一個字型檔上傳，多字型需重複操作；`upload_font` 後端改為 `files: List[UploadFile]`，逐檔驗證（格式 / 大小），全部成功才一次寫入 metadata，部分失敗時仍儲存成功的字型並以 `errors` 陣列回傳失敗清單；前端 `fontFile` input 加 `multiple` 屬性，`uploadFont()` 改用 `files.forEach(f => formData.append('files', f))` 打包；成功後顯示上傳數量，部分失敗時另以 `alert` 列出失敗檔名與原因 |
| 2026-06-04 | ngrok 重置、啟動驗證、Token 狀態提示；Gallery 快取重置；pyngrok in-memory 清理；重置後 Gallery UI 不同步 | **Bug 1（重置未清 ngrok）**：`reset_system()` 未清除 `ngrok_config.json` 也未停止隧道；**Fix**：重置最前面加「停止並清除 ngrok 設定」區塊，`stop_tunnel()` → 刪 `NGROK_CONFIG_FILE` → `conf.get_default().auth_token = None`（清 pyngrok in-memory）。**Bug 2（重啟後 Token 輸入框空白）**：`/api/admin/ngrok/status` 不含 token 是否存在的資訊，UI 無法顯示「已儲存」；**Fix**：`get_ngrok_status()` 新增 `has_token` 欄位；`applyNgrokUI()` 加第三參數，非活動狀態時顯示/隱藏 `#ngrokTokenSaved` 徽章；`loadNgrokStatus()` 傳入 `res.data.has_token`；reset handler 補呼叫 `loadNgrokStatus()`。**Bug 3（pyngrok 快取繞過重置）**：pyngrok 自有 token 快取（`~/.ngrok2/ngrok.yml`），重置後不需 token 即可啟動；**Fix 1（API 層）**：`start_ngrok()` 先驗證 `load_ngrok_token() is not None`，None 則 400；**Fix 2（in-memory）**：重置時呼叫 `conf.get_default().auth_token = None` 清除當前進程的快取。**Bug 4（Gallery 快取未重置）**：`reset_system()` 完全未處理 `gallery_config.json`（未刪除），且即使刪了 `gallery_config_cache` 仍持有舊資料，重置後 gallery 設定不變；`invalidate_public_thumbs()` 也未呼叫導致舊浮水印縮圖仍被服務；**Fix**：重置加「重置 Gallery 設定」區塊，刪 `GALLERY_CONFIG_FILE` → `gallery_config_cache = None` → `invalidate_public_thumbs()`。**Bug 5（重置後 Gallery UI 不同步）**：`resetSystem()` JS handler 呼叫了 `loadIncoming`、`loadNgrokStatus`、`loadLineConfig` 等，但漏掉 `loadGallerySettings()`，導致 Gallery 區塊的浮水印文字等設定在 admin UI 仍顯示舊值，必須手動重新整理才能看到正確狀態；**Fix**：在 reset handler 的更新序列加入 `loadGallerySettings()` |
| 2026-06-04 | 管理員上傳照片用 timestamp 前綴命名 | 上傳檔名可能含中文/空格等不安全字元；以 `{timestamp_ms}_{sanitized_stem}{ext}` 產生安全檔名，並在碰撞時遞增 suffix；比完全隨機 UUID 更容易在磁碟上依時間排序、除錯 |
| 2026-06-04 | `prependIncomingCard` 加冪等檢查 | 上傳端點廣播 WebSocket 後，Watchdog 在 0.5 秒後也會觸發相同廣播；若不檢查，同一張照片會被插入兩次；加上 `getElementById` 存在檢查，第二次廣播直接 return，不重複插卡 |
| 2026-06-04 | 上傳進度用右下角懸浮視窗 + 全域佇列 2 線程並發 | 單次多檔選取後拆成獨立請求依序送出；`_drainUploadQueue` 以最多 2 個 async worker 消化全域 `_uploadQueue` 佇列；後端端點改為單檔（`UploadFile`）接收，讓每個請求都有獨立的 `onUploadProgress` 回調，進度條才能逐檔即時更新；懸浮面板（`#uploadFloatPanel`）固定在右下角，列出每張照片的個別進度條、完成打勾（綠）/ 失敗打叉（紅）；3 秒後所有項目完成則自動關閉，✕ 按鈕可手動關閉 |
| 2026-06-04 | 上傳改用全域佇列；第二次點擊繼續排隊不另開 pool | **舊做法**：`uploadIncomingPhotos` 每次呼叫都 `_runUploadPool(tasks, 4)` 建立全新的 4-worker pool，第二次點擊時與第一批平行跑，互不等待。**新做法**：`_uploadQueue` 是全域陣列，所有批次共享；`uploadIncomingPhotos` 只做 push + 呼叫 `_drainUploadQueue()`；`_drainUploadQueue` 用 `_uploadActiveCount` 計數，已有 2 個進行中時直接 return，新項目靜靜排在佇列等待現有 worker 完成後自動提取；消除了多批次並行導致的連線數爆增，也讓第二次點擊的行為符合直覺（繼續排隊）|
| 2026-06-04 | 上傳取消用 `AbortController` + `_cancelledUids` Set | X 按鈕呼叫 `_onUploadPanelClose()`；若有 `.upload-bar-active` 項目則出現 `confirm` 提示；確認後呼叫 `_cancelAllUploads()`：(1) `_uploadQueue.splice(0)` 清空等待佇列，(2) 查詢所有 `upload-bar-active` 元素，UIDs 加入 `_cancelledUids` 並視覺標記為灰色 `—`，(3) 中止 `_uploadControllers` 中所有 AbortController；`_uploadSingleFile` 在發出請求前先檢查 `_cancelledUids`，已取消則直接 return；axios abort 拋出 `ERR_CANCELED`，`_uploadOneSafe` 的 catch block 判斷後不呼叫 `_setUploadError`（避免覆蓋取消狀態） |
| 2026-06-04 | `_cancelledUids.clear()` 必須在所有 worker 跑完後才能執行 | **Bug**：`closeUploadPanel()` 原本含 `_cancelledUids.clear()`，導致剛標記的取消 UIDs 立刻被清空；worker 再去檢查 `_cancelledUids.has(uid)` 時得到 false，排隊中的請求全部繼續發送。**Fix**：`_cancelledUids.clear()` 移至 `_scheduleUploadAutoClose()` 計時器回調內（`!upload-bar-active` 確認所有 worker 完全跑完後才清空），`closeUploadPanel()` 本身不再碰這個 Set |
| 2026-06-04 | 有失敗項目時不自動關閉懸浮上傳面板 | **Bug**：`_scheduleUploadAutoClose()` 只檢查 `.upload-bar-active`（進行中），所有上傳結束後（無論成功或失敗）3 秒必然自動關閉，失敗項目在用戶來不及注意時就消失，導致漏傳照片。**Fix**：`_setUploadError` 在 item div 加上 `data-upload-failed="1"` 屬性；`_scheduleUploadAutoClose` 同時檢查 `[data-upload-failed]`，有任何未處理的失敗時不關閉；用戶按下重傳按鈕（`_retryUpload`）後移除該屬性；手動按 ✕ 仍可強制關閉 |
| 2026-06-04 | 取件碼改用 `secrets.choice()` 而非 `random.choices()` | `random` 模組使用梅森旋轉演算法，不具密碼學安全性；攻擊者若能觀測足夠多的碼值，可還原內部狀態並預測後續碼；取件碼是照片存取的唯一憑證，必須用 Python 內建 `secrets.choice()` 確保 CSPRNG；`import random` 已移除，`import secrets` 已加入，`_generate_code()` 改為 `"".join(secrets.choice(_CODE_CHARS) for _ in range(length))` |
| 2026-06-04 | LINE 設定新增環境變數優先序（`LINE_CHANNEL_SECRET` / `LINE_CHANNEL_ACCESS_TOKEN`） | ngrok token 已支援 `NGROK_AUTHTOKEN` env var 覆蓋，但 LINE 憑證只能存 JSON 明文；展場部署時 token 一旦落盤即在 `storage/` 下明文可見；`load_line_config()` 改為先讀 `LINE_CHANNEL_SECRET` / `LINE_CHANNEL_ACCESS_TOKEN` 環境變數，有設定時直接回傳且不讀檔，fallback 至 JSON；與 ngrok 的設計模式對齊 |
| 2026-06-04 | `load_gallery_config()` 加 write-through 記憶體快取 | 公開 `/api/gallery` 是熱點端點（每次訪客進頁面或 Gallery 捲動觸發都呼叫），原始實作每次都做 JSON 磁碟讀取；加 `gallery_config_cache` 模組級變數，`load_gallery_config()` 命中快取則直接回傳 `dict(cache)`，miss 時讀磁碟並填充快取；`save_gallery_config()` 寫入後同步更新快取（write-through），確保快取永遠與磁碟一致；`invalidate_public_thumbs()` 不需額外清快取，因為總是在 `save_gallery_config()` 之後呼叫 |
| 2026-06-03 | `_verify_password()` 改用 `hmac.compare_digest()` | 字串 `==` 比較是 short-circuit，長度或前段不同時提前返回，造成 timing side channel；`hmac.compare_digest` 保證恆定時間比較，消除此攻擊面（CWE-697）；即使 PBKDF2 計算時間已主導整體延遲，此變更代價為零，無理由不採用 |
| 2026-06-03 | `delete_bg` / `delete_font` 改用 try-except 而非先 exists() 再 unlink() | 先檢查 exists() 再 unlink() 是 TOCTOU 競態（CWE-367）：另一請求可能在兩者之間刪除該檔案，使 unlink 拋出 `FileNotFoundError`；改為直接 unlink 並捕捉 `FileNotFoundError` 才是原子操作的正確寫法；`webp_path.unlink(missing_ok=True)` 同理消除伴生 WebP 的競態 |
| 2026-06-03 | LINE API 呼叫設定 10 秒 timeout | `MessagingApi.reply_message` 若 LINE 伺服器無回應，預設無 timeout 會讓 worker 永久掛起；10 秒已足夠正常回應，逾時後由 SDK 拋出例外，不影響主事件迴圈（因為 `_handle_text` 不在 async context 中直接等待） |
| 2026-06-03 | Gallery 設定存入 `gallery_config.json`，不拆散到 `index_text.json` | Gallery 啟用狀態與浮水印文字與首頁文字是不同的功能域；分開檔案讓 reset 時可精確選擇是否清除 gallery 設定 |
| 2026-06-03 | 浮水印文字變更後呼叫 `invalidate_public_thumbs()` 清空快取 | 浮水印已 bake 進縮圖 WebP；若不清快取，舊浮水印文字繼續顯示直到永遠（`max-age=86400` 且快取命名只用 filename hash）；強制清除確保下次請求立即重新生成 |
| 2026-06-03 | `/api/gallery` 加入 `enabled` 欄位；index.html 頁面載入時先 fetch 一次 | 原本 gallery lazy-load 在 scroll 25% 時才觸發；disabled 時 scroll-hint 仍可見，誘導用戶嘗試捲動；提早在 `DOMContentLoaded` 後立即 fetch，disabled 則同步隱藏 scroll-hint 與 gallery-section |
| 2026-06-03 | 縮圖 URL 帶 `?v={wm_version}` query 使瀏覽器快取失效 | 公開縮圖帶 `Cache-Control: private, max-age=86400`；伺服器端刪除舊快取後，瀏覽器仍會使用已快取的回應長達 24 小時；`wm_version` 是浮水印文字的 MD5 前 8 碼，浮水印一改 URL 就變，瀏覽器視為新資源強制重新 fetch，無需修改 Cache-Control 設定 |
| 2026-06-03 | Login form 加 `method="post" action="/api/auth/login"`（CWE-598）| 表單未設 method 屬性時預設為 GET；若 JS 停用，帳號密碼會出現在 URL query string，被 server log / browser history 記錄；加上 method/action 確保即使 JS 停用也走 POST |
| 2026-06-03 | CSP header 全面強化 | 原 CSP 只設 3 條（frame-ancestors / object-src / base-uri），ZAP 掃出 4 個 Medium 警告：未定義 form-action（無 fallback）、script-src / style-src / 其他資源指令未設（等同允許所有來源）；補上 default-src / script-src / style-src / font-src / img-src / connect-src / form-action |
| 2026-06-03 | Axios CDN 加 SRI（Subresource Integrity）+ 固定版本 | 直接載入 `npm/axios/dist/axios.min.js` 無版本鎖定，CDN 若被汙染可注入任意 JS；改為 `axios@1.16.1` 並加 `integrity="sha384-..."` + `crossorigin="anonymous"`，瀏覽器驗證 hash 失敗時拒絕執行 |
| 2026-06-03 | 刪除/清除照片時同步清除兩種縮圖快取 | `delete_incoming` 和 `clear_incoming` 原本只刪除管理端縮圖（`{filename}.thumb.webp`），遺漏公開縮圖（`pub_{md5}.webp`），導致 `storage/thumbs/` 累積孤兒快取；修正後呼叫 `pub_thumb_path(filename)` 一併刪除 |
| 2026-06-03 | `list_incoming` / `get_gallery_list` 的 `stat()` 改為逐項 try/except | 兩個函數原先用 list comprehension 呼叫 `p.stat().st_mtime`，若另一請求在 `iterdir()` 與 `stat()` 之間刪除該檔案，會拋出 `FileNotFoundError` 使整個 API 500；改為逐項 try/except 跳過消失的檔案 |
| 2026-06-03 | `photo_download_page` 改用 `get_html()` 快取讀取 `download.html` | 原先每次取件頁面請求都直接 `read_text()` 讀磁碟，未使用與其他頁面一致的記憶體快取；改用 `get_html("download.html")` 後首次後快取在記憶體，後續請求不再觸碰磁碟 |
| 2026-06-03 | `_wm_font()` 新增 `msyh.ttc`（微軟正黑體）與 `simsun.ttc`（新細明體）備援 | 原先只嘗試 meiryo（需日文語言支援）與 msgothic；若未安裝日文語言包，浮水印中文字符渲染失敗（顯示方塊）；加入更常見的繁/簡中文字型優先順序 |
| 2026-06-03 | `_session_cleanup_task` 每小時順帶清理 `code_request_log` 中的孤兒 IP 鍵 | IP 速率限制 dict 的值（timestamp list）會被清空，但鍵本身（IP 字串）永不移除，造成緩慢的記憶體增長；每小時清理一次所有 window 內無有效記錄的 IP 鍵 |
| 2026-06-03 | Gallery 公開照片用 Canvas 渲染而非 `<img>` | `<img src="...">` 在 DOM 暴露圖片 URL，右鍵另存或開發者工具 Elements tab 即可取得；Canvas 不暴露來源 URL，配合 blob URL 立即撤銷（`revokeObjectURL`）讓圖片無法被追蹤 |
| 2026-06-03 | 公開縮圖加 Server-side 浮水印 | DevTools Network tab 無法被前端 JS 阻擋；加浮水印讓即使技術用戶從 Network tab 下載的也只是低解析度的浮水印版本，降低直接可用性 |
| 2026-06-03 | 公開縮圖快取改用 MD5 hash 命名 | `THUMB_DIR / f"{filename}.pub.webp"` 當 filename 為中文時，Windows 的 `Path.exists()` 可能回傳不一致結果；改以 `pub_{md5(filename)}.webp` 確保快取路徑永遠是 ASCII，消除 Unicode 路徑相容問題 |
| 2026-06-03 | Pillow 讀圖改用 BytesIO | `Image.open(unicode_path)` 在部分 Windows 環境（特別是中文路徑）不穩定；改用 `Image.open(io.BytesIO(path.read_bytes()))` 讓 Pillow 只處理 bytes，路徑讀取交給 Python pathlib |
| 2026-06-03 | Gallery 相片卡片進場動畫：opacity 用 `@keyframes`，transform 用 `transition` | 若對同一屬性同時套用 animation fill-mode 與 hover transition，animation 層疊優先級較高，hover 的 transition 會被覆蓋；將 opacity（revealFade animation）與 transform（CSS transition）分屬不同機制，消除衝突：scale 0.96→1 由 transition 負責，opacity 0→1 由 animation 負責，hover 的 scale+translateY 仍可正常 transition |
| 2026-06-03 | 深/淺色模式用 CSS variables + `data-theme` | 無建置工具環境下最輕量；不依賴 Tailwind dark class purge；全域狀態一個 attribute 搞定 |
| 2026-06-03 | i18n 用純 JS TRANSLATIONS 物件 | 不引入外部函式庫，維持零建置工具原則；管理頁面文字量不大，物件方案已足夠 |
| 2026-06-03 | login.html / download.html 移除 Tailwind CDN | 這兩頁邏輯極簡，Tailwind CDN 的額外 JS runtime 不值得；改用純 CSS 同時統一到 frame-corner / vert-label / wa-input 視覺語言 |
| 2026-06-02 | 改密碼改用 Modal + `type="password"` | 原 `prompt()` 以明碼顯示密碼輸入；改為頁內 Modal，提供密碼遮罩、確認欄位與前端驗證 |
| 2026-06-02 | 密碼雜湊升級 SHA-256 → PBKDF2-HMAC-SHA256 | SHA-256 速度太快，容易被 GPU 暴力破解；PBKDF2 以計算成本防禦彩虹表 |
| 2026-06-02 | WebSocket 加入 Session 認證 | 未認證的 WS 端點讓任何人都能監聽展場照片的即時拍攝通知 |
| 2026-06-02 | 取件碼端點加速率限制 | 防止自動化腳本枚舉取件碼竊取照片 |
| 2026-06-02 | API Docs 預設關閉 | `/api/docs` 向任何知道 URL 的人暴露完整 API 結構 |
| 2026-06-02 | PIL 圖片處理改用 run_in_executor | PIL 是 CPU 密集操作，直接在 async 函數呼叫會阻塞整個事件迴圈 |
| 2026-06-02 | WebSocket ConnectionManager 改用 set | list.remove 是 O(n)；set.discard 是 O(1) |
| 2026-06-02 | 設定常數集中至 config.py | main.py 中與邏輯無關的純設定值應統一由 config.py 管理 |
| 2026-06-02 | 移除 compositor.py / printer.py / borders/ | 不需要合成 / 列印功能，直接使用 incoming 原圖 |
| 2026-06-02 | 移除 2×3/2×4 版型功能 | 簡化流程，不需多版型選片 |

---

## 安全性規則

- **不得**使用 SHA-256 / MD5 / SHA-1 做密碼雜湊；必須用 `_hash_password_pbkdf2()`
- **不得**在主金鑰、帳號檔或 MFA 資料有錯時當成「沒有開啟」而略過第二步；**不得**自動改寫權限或蓋掉讀不出來的主金鑰；**不得**在只有密碼時顯示設定金鑰，或提供產生授權碼的 API
- **不得**降低 `route_security.ROUTES` 既有項目的分類，或讓沒有登記的路由可以執行；**不得**採信請求中自稱已驗證的欄位、把再次驗證的狀態交給瀏覽器保存，或在使用時延長期限；**不得**略過 `confirm()` 自己建立 `ConfirmedPermit`；**不得**把密碼、驗證碼或復原碼放進網址
- **不得**讓 `admin` 在兩步驟驗證的資料異常時只靠密碼通過再次驗證；復原碼只能用在登入與變更兩步驟驗證
- **不得**繞過 `auth.edit_accounts()` 寫入帳號檔，或在新增的敏感操作省略 `web.sensitive_change()` — 伺服器指令與還原可能同時修改
- 由網頁發起的帳號變更**必須**把 `Permit` 交給 `edit_accounts()`；建立登入等後續動作放在 `save(then)`。**不得**在 `web.sensitive_change()` 裡使用 `await`，**不得**在持有 `auth.revocations` 時取得帳號鎖，**不得**在事件迴圈直接呼叫會等待這個鎖的函式（登出、取消、開始設定）
- **不得**在 API 的錯誤回應放入使用者送出的內容
- **不得**在事件迴圈直接核對復原碼或設定授權碼 — 經 `hash_queue.run()`，並先檢查格式與錯誤次數
- **不得**以 `photo_codes.json`、`pickup_codes.code_by_file`、檔名或取件碼決定能不能取件或是不是同一張照片，一律經 `pickup_access.locate()`；公開取件入口先 `await pickup_codes.check_photo()` 再 `resolve_pickup_code()`；**不得**讓檔案遺失、損壞或版本不一致放寬取件，或把不明的收件政策當成不限期限
- 會改變照片紀錄或取件授權的工作**必須**從寫入照片檔案起就在同一個 `intake_gate.working()` 裡面做；**不得**在事件迴圈直接寫授權檔。開放取件、批次停用，以及已停用或暫停中的補發**不得**改為 10 分鐘內免重複，**不得**丟棄歷史取件碼
- 停用取件**必須**走 `pickup_access.revoke()`、補發走 `pickup_codes.reissue()`，帶著畫面上的版本；**不得**讓一張照片同時有兩個有效的取件碼、把停用的取件碼改回有效，或在 `Revoked.problem` 有內容時回報成功；**不得**讓補發改變期限或公開相簿的隱藏狀態
- **不得**用 `time.time()` 判斷取件期限，一律經 `pickup_clock.read()`；**不得**在期限不明時套用預設的期限或不限期限；放寬期限**必須**走 `_save_looser(..., keep_terms=True)`。建立照片的授權時**必須**傳入檔案出現當時的 `pickup_access.arrival()`；改變照片紀錄格式時**必須**確認舊版會拒絕讀取，不會靜默改寫
- **不得**在取件碼或照片端點跳過速率限制（`check_code_rate_limit`）
- **不得**讓取件與版型圖片共用同一個計數，或把 `public_rate_limit` 調回單一客人的尺度 — 場地 Wi-Fi 的客人共用一個 IP；防猜碼靠 `_pickup_fail_log` 的錯誤計數
- **不得**直接 `manager.broadcast` 新照片 — 一律經 `photo_library` 的 `receive()`、`save_and_publish()` 或 `publish()`，否則後台會重複計數；日誌不得寫出取件碼
- **不得**在不驗證路徑的情況下讀取或刪除用戶端提供的 filename
- **不得**在 WebSocket endpoint 跳過 Session 驗證
- **不得**在 HTML 模板中直接插入未驗證的用戶輸入（經 `_normalize_pickup_code()` 白名單且查表成功的取件碼除外）
- **不得**讓公開取件下載（`/api/photo/{code}`）改回直接回傳 `incoming/` 原檔 — 必須經 `photo_metadata.plan_clean_photo()` 移除 EXIF／GPS 等中繼資料；新增其他會交出原檔的公開出口時同樣處理
- **不得**讓公開取件入口繞過 `resolve_pickup_code()`（猜錯暫停、速率限制、格式白名單、同一種 404）；**不得**讓不同失敗原因回傳不同訊息或狀態碼，或在查詢成功時清除錯誤計數；`/api/pickup` 須維持只收 `application/json` 與 Origin 檢查
- **不得**在 `config.py` 以外定義新的魔法數字或字串常數 — 必須加到 `config.py`；**不得**把功能實作或路由寫回 `main.py`
- **不得**讓後台備份端點略過 `SUPER_ADMIN_USERNAME` 檢查、密碼再確認或既有 Session／CSRF／Origin 保護；**不得**在後台流程將備份金鑰寫入 `storage/`、備份檔、伺服器磁碟或日誌（伺服器只在記憶體保留，逾時清除；只有 CLI `--encrypt` 會依使用者指定把 `.pbkey` 寫到 storage 外，且拒絕覆蓋）、讓多份備份共用同一把金鑰、在伺服器保留明文備份、或在工作目錄位於 storage 內時建立備份；後台下載的備份必須經 `EncryptingWriter` 加密；新增會改動 storage 的管理端狀態變更路由時，不得加入 `BACKUP_GUARD_EXEMPT_PREFIXES`（建立中的備份必須先警告並取消）
- **不得**讓後台還原接受未加密 ZIP、在未提供同一組金鑰檔前驗證或還原、略過完整解密驗證或密碼再確認、在維護模式外替換 storage、或在還原後保留舊 Session；**不得**移除還原上傳時限（`BACKUP_RESTORE_WINDOW_SECONDS`）或其背景清除；**不得**自動刪除 `.storage-pre-restore-*`；**不得**讓備份、還原、重置同時執行：會替換或大量改動 storage 的新流程，登記工作前須呼叫 `storage_jobs.require_idle()`，檢查與登記之間不可有 await；新增任何記憶體快取或從 storage 載入的狀態時，必須同步加入 `_reload_state_after_restore()`
- **不得**移除後台存取設定的防鎖死檢查（`_system_settings_guard()`）或密碼再確認；**不得**放寬 `is_direct_local_request()` 為「TCP 來源是 loopback 即可」——ngrok 與本機反向代理的連線也來自 loopback，必須同時確認沒有轉送標頭；`origin_allowed()` 對本機連線放行自身 Origin 時，不得移除 `LOOPBACK_HOSTNAMES` 主機名稱限制；後台 CORS 不得接受 `*`；網址主機必須是 `LOOPBACK_HOSTNAMES` 的限制也不得移除
- **不得**在 `get_client_ip()` 讓 `Cf-Connecting-Ip` 優先於 `X-Forwarded-For`，或在連線不是來自可信代理（含執行中的後台通道之 loopback）時採用它；**不得**把 Cloudflare Tunnel Token 放進 cloudflared 的命令列參數（用 `TUNNEL_TOKEN` 環境變數）；後台下載 cloudflared 必須維持官方 GitHub 來源與 SHA-256 驗證，且只有 admin 可執行
- **不得**在安全模式下，於服務異常結束後自動恢復通道；**不得**採用沒有先從磁碟註銷的正常結束紀錄，或讓活動模式略過 `_unsafe_reason()`、設定指紋的檢查；**不得**把開啟或延長活動模式改為 10 分鐘內免重複；結束啟動授權的地方都要同時結束活動模式（`_finish_event()`）；**不得**把活動模式的紀錄放進 storage
- **不得**把一般的啟動當成同意舊通道程序的風險：無法辨認或屬於另一份安裝的舊程序，只能由 `admin` 以 `POST /api/admin/tunnel/exception-start` 確認當時的狀態並重新驗證；**不得**結束這些程序，也**不得**讓例外啟動取得自動恢復的授權。這份安裝自己還沒結束的程序不能以例外啟動略過
- **不得**讓 ngrok Traffic Policy 端點略過 `SUPER_ADMIN_USERNAME` 檢查或儲存時的密碼再確認；**不得**改用 `yaml.load`／`unsafe_load` 或允許 YAML 錨點別名；已儲存的 policy 無法解析時**不得**略過它直接啟動 ngrok
- **不得**讓操作紀錄端點略過 `SUPER_ADMIN_USERNAME` 檢查、在紀錄中寫入 request body，或把 `audit.log` 移進 storage（會被備份、還原覆蓋、重置清除）；新增後台路由須在 `AUDIT_ACTION_LABELS` 補操作名稱（中文、英文各一）
- **不得**讓系統日誌端點略過 `SUPER_ADMIN_USERNAME` 檢查，或移除日誌檔寫入時的 `Redactor` 遮蔽；新增會寫入憑證、Token 或取件碼的日誌時，確認格式能被遮蔽（`key=value` 或已知憑證值），新增憑證來源時加到 `_log_secret_values()`；不得把日誌目錄放進 storage（會進入備份）
- **不得**移除 `redact_handlers()`，或在日誌寫出取件碼、取件網址與 LINE 使用者 ID — journald 不受後台權限保護
- **不得**讓後台系統參數略過 `SUPER_ADMIN_USERNAME` 檢查、上下限驗證或環境變數優先序；新增可在後台調整的設定時，規格加到 `SYSTEM_SETTING_SPECS`，讀值一律經 `setting()`，不得在模組層級把值複製成常數（否則無法即時生效）
- **不得**讓網站圖示上傳繞過管理端 Session／CSRF／Origin 保護或圖片格式與大小驗證；`/favicon.ico` 僅在 `storage/favicon.ico` 存在時公開回傳，否則回傳 204
- **不得**在公開 Gallery 端點改回 `<img src="...">` 渲染 — 必須維持 Canvas + blob URL 模式
- **不得**對公開縮圖端點（`/api/gallery/thumb/{filename}`）加上 Auth 保護後省略浮水印 — 浮水印是防止 DevTools 直接取圖的最後防線
- **不得**直接傳 `Path` 物件給 `Image.open()` — 必須改用 `io.BytesIO(path.read_bytes())`；開啟使用者上傳的圖片時要用 `formats=` 限定格式，並在解碼前檢查像素數（`photo_metadata.open_image()`）
- **不得**把 `{exc}` 直接放進後台回應 — `OSError` 會帶出伺服器路徑，用 `errors.public_error()`，完整內容寫日誌
- **不得**在頁面 `<head>` 用 `<link>` 或 `@import` 載入外部資源 — 對方沒有回應時頁面會停在空白；字型經 `partials/web_font.html` 加入
- **不得**縮減 `add_security_headers` 中的 CSP 指令 — 若需新增外部資源來源（CDN、字型服務），應將其加入對應指令白名單，而非移除限制
- **不得**把 axios 或其他腳本改回從外部 CDN 載入，或在 `script-src` 加入外部來源 — 場地網路連不到 CDN 時會無法登入
- **不得**讓公開相簿在 `gallery_hidden.json` 讀取失敗時當成「沒有隱藏的照片」— 必須回 503；新增其他公開列出照片的端點時，同樣要排除隱藏的照片
- **不得**讓 `/app` 在沒有 `?kiosk=1` 時自動清除畫面 — 客人自己的手機要保留取件碼
- **不得**在 `photo_stats.json` 寫入取件碼，或讓統計失敗影響拍照與取件；照片來源（自拍、版型）由 `photo_library.save_and_publish()` 的參數傳入
- **不得**在 login form 加回 `method="post"` 或 `action="..."` 屬性 — 登入由 axios JSON POST 提交，並以 CSRF token 和 Origin 驗證保護。
- **不得**在管理端狀態變更、登入或 WebSocket 移除 CSRF／Origin／IP 白名單或 Session 檢查；新的管理路由應納入既有管理端保護範圍。
- **不得**在 `update_gallery_settings` 移除 `invalidate_public_thumbs()` 呼叫 — 浮水印已 bake 進縮圖，不清快取舊浮水印永不消失
- **不得**將公告 Markdown 原文直接插入 HTML；公告必須經 Markdown renderer 與 HTML tag／attribute／protocol allowlist sanitizer 後才可插入首頁 DOM，管理 API 需維持 800 字限制及既有 Session／CSRF／Origin 保護
- **不得**在 `loadPhotoToCanvas` 移除 `?v={wm_version}` query — 這是唯一能繞過瀏覽器 24 小時快取使浮水印變更即時生效的機制
- **不得**在 `_verify_password()` 將 `hmac.compare_digest()` 改回 `==` 字串比較 — `==` 有 short-circuit timing side channel（CWE-697），`hmac.compare_digest` 是正確的恆定時間比較方式
- **不得**在 `delete_bg` / `delete_font` 中恢復先 `.exists()` 再 `.unlink()` 的模式 — 必須直接 `.unlink()` 並捕捉 `FileNotFoundError`，以消除 TOCTOU 競態（CWE-367）
- **不得**在 `upload_incoming` 中直接使用原始 `file.filename` 作為儲存路徑 — 必須先用 `re.sub(r'[^\w\-]', '', stem)` 清除非安全字元，並以 timestamp 前綴確保唯一性，才能寫入 `INCOMING_DIR`
- **不得**將 `upload_font` 端點改回接受單一 `UploadFile` — 已改為 `List[UploadFile]` 支援多字型批次上傳；前端 `fontFile` 的 `multiple` 屬性與 `uploadFont()` 中的 `files.forEach(f => formData.append('files', f))` 對應此行為；改回單檔會破壞多選功能
- **不得**將 `upload_incoming` 端點改回接受 `List[UploadFile]` — 並發由前端 `_drainUploadQueue` 的全域佇列控制，單檔端點才能讓每個 HTTP 請求有獨立的 `onUploadProgress` 回調；多檔合批上傳會導致進度條只能顯示整批進度
- **不得**將 `_generate_code()` 改回使用 `random.choices()` — `random` 為偽亂數，攻擊者可從足夠樣本推算後續碼值；必須使用 `secrets.choice()` 確保密碼學安全性（CSPRNG）
- **不得**在 `load_gallery_config()` 移除快取機制 — 此函數是公開 `/api/gallery` 熱點路徑，快取消除了每次請求的磁碟 I/O；修改 gallery 設定時必須透過 `save_gallery_config()` 寫入以同步更新快取，不可繞過直接寫檔
- **不得**移除 `protect_static_incoming` middleware — 此 middleware 是防止「/api/gallery 枚舉檔名 → /static/incoming/ 直接下載全解析度照片」攻擊鏈的關鍵；移除後攻擊者不需任何取件碼即可取得所有照片原檔
- **不得**在 `get_client_ip()` 恢復無條件信任 `X-Forwarded-For` 的寫法 — 此 header 可被任何用戶端偽造；必須透過 `TRUSTED_PROXY_IPS` 環境變數明確設定可信代理後才信任；否則攻擊者可輪換假 IP 規避所有速率限制
- **不得**啟用 Uvicorn 代理標頭處理或允許其他上游任意改寫 ASGI client 後再依 `get_client_ip()` 判斷來源 — 啟動使用 `--no-proxy-headers`；可信代理必須覆寫或附加真實來源（不可原樣轉送），並正確設定 `TRUSTED_PROXY_IPS`；取值必須維持從右邊往左
- **不得**把敏感路徑與不存在的網址合併計數，或讓瀏覽器自動索取的圖示計入掃描 — 場地 Wi-Fi 的客人共用一個 IP，幾支 iPhone 就會讓全場被封鎖
- **不得**沿用相機原檔名發取件碼 — 相機編號會重來，後面的照片蓋掉前面的，前一位客人的取件碼就會領到別人的照片
- **不得**讓掃描偵測繞過既有來源 IP 白名單、CSP、`protect_static_incoming`、WebSocket 認證或既有速率限制；新增巢狀判定須維持精確後綴與已匹配路由、靜態掛載及 `/.well-known` 的例外，並保持過期紀錄與封鎖的背景清理
- **不得**在 `login()` 端點移除 `check_login_rate_limit(client_ip)` 呼叫 — 帳號維度的鎖定（`is_account_locked`）無法防止帳號噴灑攻擊（攻擊者輪流嘗試大量帳號各試 4 次，永遠不觸發鎖定）；IP 維度速率限制是必要的補充防線
- **不得**恢復 `admin/admin` 預設密碼 — 新安裝必須使用 `PB_INITIAL_ADMIN_PASSWORD`（至少 12 字元）或由 `secrets.token_urlsafe()` 產生一次性密碼；舊的 `admin/admin` 帳號在啟動時必須輪替
- **不得**把隨機產生的初次 admin 密碼交給 `logging`（日誌檔 `backend/logs/photobooth.log` 會保存並在後台顯示）— 只寫入 `INITIAL_ADMIN_PASSWORD_FILE`（0600），寫入失敗時才直接 `print` 到 stderr；admin 改密碼後須刪除該檔
- **不得**在 `open_incoming_folder()` 恢復使用 `Host` header 做本機檢查 — `Host` header 是用戶端可控制的 HTTP 標頭；透過 ngrok 的請求可偽造 `Host: localhost` 通過檢查；必須改用 `request.client.host`（TCP 連線來源 IP）
- **不得**移除 `change_password` / `delete_account` 路由的權限檢查 — 改密碼僅限本人或 `SUPER_ADMIN_USERNAME`；刪帳號僅 `SUPER_ADMIN_USERNAME`，且該帳號不可被刪（`auth.delete_account` 亦拒絕）；僅隱藏前端按鈕不足以防護
- **不得**在任何路徑的 `script-src` 或 `style-src` 中加入 `'unsafe-inline'` — 全站均使用 per-request nonce；admin 的 Tailwind CDN 例外已移除
- **不得**在任何 HTML 模板中新增無 `nonce` 屬性的 `<script>` 標籤（無 `src`）— 缺少 nonce 的 inline script 會被 `script-src 'nonce-...'` 阻擋，造成 JS 功能中斷
- **不得**對 `apply_nonce(html, nonce)` 傳入靜態或可預測的 nonce 字串 — nonce 必須來自 `request.state.csp_nonce`（每請求由 `secrets.token_urlsafe(16)` 生成），重用或可預測的 nonce 使 CSP nonce 保護失效
- **不得**在 HTML 模板中使用 attribute 形式的 inline event handler（`onclick="…"`、`onchange="…"`、`onmouseover="…"` 等）— CSP Level 3 `script-src 'nonce-*'` 會封鎖所有 attribute event handler（nonce 對 `<script>` 元素有效，對 HTML attribute 無效）；所有事件綁定必須在 `<script nonce="__CSP_NONCE__">` 區塊內以 `addEventListener` 完成；動態生成的元素（如重試按鈕）改用 `data-*` 屬性 + 事件委派（event delegation）
- **不得**將 `download.html` 下載按鈕改回 `<a href="/api/photo/{code}?dl=1">` — 需透過 JS handler（Web Share API 優先，fallback 為 blob URL）才能在支援 Web Share 的行動瀏覽器（iOS Safari 15+ / Android Chrome 86+）觸發分享選單，讓用戶直接存入相簿；改回 `<a>` 會導致行動端只能下載至檔案管理員
- **不得**將 `/api/photo/{code}/thumb` 端點改為回傳公開縮圖（`generate_public_thumbnail`）— 取件頁用戶持有合法取件碼，預覽不應有浮水印；公開縮圖（含浮水印）僅供 Gallery 展示頁；兩個端點的快取路徑分別為 `{filename}.thumb.webp`（無浮水印）和 `pub_{md5}.webp`（含浮水印）
- **不得**移除 `window.matchMedia('(pointer: coarse)').matches` 的 Web Share 前置判斷 — Chrome on Windows 11 支援 `navigator.canShare`，若只判斷 `canShare` 桌機用戶點下載會跳出分享選單而非直接下載；`pointer: coarse` 才是可靠的觸控設備判斷
- **不得**在 `download.html` 的照片顯示改回 `<canvas>`，或加回遮罩、`-webkit-touch-callout: none`、右鍵攔截 — 客人必須能長按或按右鍵儲存照片；原圖載入後要取代縮圖（480px），否則長按會存到縮圖
- **不得**將 `serve_photo_thumb` 改回固定回傳 WebP — iOS 13 及以下的 Safari 不支援 WebP，`Accept` header 中不含 `image/webp`；移除判斷後舊版 iOS 完全無法顯示取件頁照片；必須保留 `if "image/webp" in accept` 邏輯以自動降格為 JPEG
- **不得**在 `download.html` 的預覽圖載入改回直接 `<img src="/api/photo/{code}/thumb">` — ngrok free tier 對 `<img>` 子資源請求可能回傳 HTML 警告頁，觸發 `onerror`；必須改用 `fetch()` 並帶 `ngrok-skip-browser-warning: 1` header，收到回應後確認 content-type 以 `image/` 開頭才建立 blob URL 並設為 img.src
- **不得**在 `delete_incoming` / `clear_incoming` 只清除 `.thumb.webp` — 現在 `serve_photo_thumb` 也會產生 `.thumb.jpg`；兩種縮圖快取必須一起清除，否則舊縮圖殘留 `storage/thumbs/`
- **不得**在 `customer_composite` 移除活動開關檢查、`check_selfie_rate_limit`、單張大小上限或 `_composite_semaphore` — 該端點無認證且為 CPU 密集操作，這些是唯一的資源濫用防線
- **不得**為合成結果新增公開靜態目錄（`/static/exports`、`/static/qr` 等）— 結果必須寫入 `incoming/` 並以取件碼交付，否則繞過取件碼機制
- **不得**讓客戶端傳入 LINE userId 觸發 push — 任何人可填他人 ID 濫用 bot；LINE 交付維持「客戶輸入取件碼」流程
- **不得**繞過 `template_service.photo_groups()` 自行以槽位數計算所需照片數 — 槽位的 `photo` 欄位（或舊資料的 `mirror_rows`）決定幾個框共用一張照片；前後端與 `customer_composite` 必須一致
- **不得**在 `/app` 相簿上傳於瀏覽器端依槽位比例裁切 — 裁切（`ImageOps.fit`）只在 `composite_service.compose` 進行；客人調整的位置以 `positions` 送出，預覽用 `object-fit: cover` 與 `object-position`，兩者算法相同
- **不得**在共用平板模式（`?kiosk=1`）保存取件碼或顯示離開自拍頁的連結 — 下一位客人會看到前一位的照片
- **不得**將 `Permissions-Policy: camera=(self)` 擴展到 `/app` 以外的路徑；目前 middleware 只對 `/app` 放行同源相機，其餘路徑（包括 `/admin`）為 `camera=()`
- **不得**把列印改回由伺服器直接驅動印表機（子程序 / `os.startfile`）— 目前列印為管理員瀏覽器端 `window.print()`，經 ngrok 遠端也能用，且無伺服器端攻擊面；列印圖片僅透過受 `protect_static_incoming` 保護的 `/static/incoming/` 載入
- **不得**在模板槽位偵測移除邊緣透明區過濾（與影像邊緣相連、且存在內部透明區時捨棄），否則模板外圍透明區會被誤判為槽位
- **不得**在 HTML 模板中使用 `style=""` inline attribute — `style-src 'nonce-*'` 封鎖所有 `style=""` HTML attribute；所有樣式必須以具名 CSS class 形式置入 `<style nonce="__CSP_NONCE__">` 區塊；CSSOM API（`element.style.property = value`）不受此限，可安全使用
- **不得**在任何 HTML 模板新增無 `nonce="__CSP_NONCE__"` 屬性的 `<style>` 元素 — 缺少 nonce 的 `<style>` 會被 `style-src 'nonce-*'` 封鎖，造成樣式失效；動態注入 CSS 改用預埋空 `<style id="..." nonce="__CSP_NONCE__">` + CSSOM `.textContent` 方式
- **不得**將原本 `style="display:none"` inline attribute 移至 CSS 規則後，仍以 `element.style.display = ''`（空字串）顯示元素 — 空字串只清除 inline style，CSS 規則 `display:none` 仍生效，元素永遠不可見；正確寫法：`element.style.display = 'block'`（或 `'inline'`、`'flex'` 視元素而定）；同理，以 `element.style.display === 'none'` 判斷元素可見性時，若初始狀態由 CSS 而非 inline 控制，應改用 `getComputedStyle(element).display === 'none'`

---

## 常見工作模式

### 新增管理員功能
```python
# 1. 若需要新的 request body，在 schemas.py 加 BaseModel
class MyRequest(BaseModel):
    field: str

# 2. 在 routes/ 對應檔案加路由與 auth 驗證（router = APIRouter()）
@router.post(f"{config.API_ADMIN_PREFIX}/my-endpoint", tags=["MyTag"])
async def my_endpoint(request: schemas.MyRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    # ... 業務邏輯
    return {"message": "成功"}
```

### 新增公開端點（含速率限制）
```python
@router.get("/api/public-thing/{code}", tags=["Public"])
async def public_thing(code: str, request: Request) -> ...:
    if not rate_limits.check_code_rate_limit(request_security.get_client_ip(request)):
        raise HTTPException(status_code=429, detail="請求過於頻繁，請稍後再試")
    # ...
```

### 修改密碼雜湊
`auth.py` 的 `_hash_password_pbkdf2()` 是唯一的雜湊實作。`_verify_password()` 處理新舊格式的向下相容。新增帳號或修改密碼時，只能呼叫 `_hash_password_pbkdf2()`，並確保帳號 dict 有 `"algo": "pbkdf2"` 欄位。

---

## 前端修改

`templates/` 下的 HTML 是純靜態檔案，第三方 JS 放在 `templates/vendor/`。沒有建置流程，直接編輯檔案即可。

除後台外，樣式和翻譯物件留在各頁 HTML。後台拆在 `templates/admin/`：

- `admin.html` 以單獨一行的標記引用檔案：HTML 寫 `<!-- __PB_INCLUDE__ admin/pages/photos.html -->`，`<style>`／`<script>` 內寫 `/* __PB_INCLUDE__ admin/js/photos.js */`。`web.get_html()` 載入時直接換成檔案內容，瀏覽器收到的仍是單一頁面
- 所有 `js/*.js` 併在同一個 `<script nonce>` 裡、共用同一個範圍，不是獨立模組：不要寫 `import`／`export`，也不要重複宣告同名函式（測試會檢查）；`const`／`let` 要在使用它的頂層程式之前引用，`init.js` 維持最後
- 新增檔案要在 `admin.html` 加一行引用（測試會檢查每個檔案剛好引用一次）；翻譯放 `js/i18n.js`，zh-TW 與 en 都要加
- 測試或工具要讀後台內容時用 `web.get_html("admin.html")`，直接讀檔只會看到外殼

修改前端後，若伺服器已啟動，需設 `RELOAD_ADMIN_HTML=true` 或重啟伺服器（預設會快取 HTML）。

瀏覽器收到的是 `page_minify.py` 壓縮混淆後的版本，用 `RELOAD_ADMIN_HTML=true` 啟動才會看到原始碼。因此：

- 每段 `<script>` 會被包進一個函式：不同 `<script>` 之間要共用的東西必須明確寫到 `window`，也不能用函式名稱字串（`fn.name`、`window['名稱']`）找函式
- 第三方 JS 原樣保留；新增替換標記時沿用 `__PB_` 開頭的註解，否則會被當成一般註解刪掉
- `tests/` 比對原始碼，`e2e/` 測試壓縮版；修改前端後兩個都要跑
- 混淆不是安全機制：頁面裡不得放密碼、金鑰或只靠前端擋的權限

### 本地第三方 JS

`login.html`、`admin.html` 用 `/* __PB_INCLUDE__ vendor/axios-1.22.0.min.js */` 把 axios 併進頁面，不從 CDN 載入：場地網路擋住或連不到 CDN 時，登入頁會完全沒有反應。

升級 axios：從 npm 官方套件取出 `dist/axios.min.js`，確認套件的 integrity，刪掉結尾的 `sourceMappingURL` 註解，以含版本號的檔名放進 `templates/vendor/`，再更新兩個 HTML 的引用並刪除舊檔，最後執行瀏覽器測試。檔名必須是「套件名稱-版本.js」，漏洞檢查靠它判斷版本。

### CSP 外部資源白名單

目前 `add_security_headers`（`middleware.py`）CSP 允許的外部來源：

| 指令 | 允許來源 |
|------|---------|
| `script-src` | 無（只允許本站與 nonce） |
| `style-src` | `fonts.googleapis.com` |
| `font-src` | `fonts.gstatic.com` |

新增外部 CDN 資源時，必須更新對應指令的白名單，不可使用萬用字元（`*`）。

---

### CSP Nonce

**目標**：script-src 與 style-src 均使用 per-request nonce，不使用 `'unsafe-inline'`。
**方案**：所有路徑共用相同的 CSP nonce 策略：

| 路徑 | `style-src` |
|------|------------|
| 所有頁面 | `'nonce-{nonce}' https://fonts.googleapis.com` |

> `admin.html` 不載入 Tailwind CDN；所需的 layout、typography 和 preflight 樣式由本地 `<style nonce="__CSP_NONCE__">` 提供。編輯或新增動態 class 時，須同步維護該 stylesheet。

> **script-src `unsafe-inline` 移除**（0.4.9）：per-request nonce（`secrets.token_urlsafe(16)`）存入 `request.state.csp_nonce`，路由層呼叫 `apply_nonce(html, nonce)` 替換 `__CSP_NONCE__` 佔位符，所有無 src 的 `<script>` 標籤加 nonce 屬性，attribute event handler 全數移除改用 `addEventListener`。
>
> **style-src nonce**：目前 6 個頁面模板（`index.html`、`app.html`、`admin.html`、`login.html`、`download.html`、`pickup.html`）均使用 per-request nonce，且不含 `style=""` attribute。動態 `@font-face` 注入使用預埋空 `<style id="custom-font-style" nonce>` + CSSOM `.textContent`。

#### Phase 1：後端 Nonce 基礎設施（`middleware.py`、`web.py`）

在 `add_security_headers` middleware 中，於 `call_next` **之前**生成 nonce 並存入 `request.state`：

```python
async def add_security_headers(request: Request, call_next):
    nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = nonce
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        f"style-src 'self' 'nonce-{nonce}' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'"
    )
    # ... 其餘 headers 不變
    return response
```

`web.py` 的 helper：

```python
def apply_nonce(html: str, nonce: str) -> str:
    return html.replace("__CSP_NONCE__", nonce)
```

頁面路由（`routes/pages.py`、`routes/pickup.py`）於回傳前注入 nonce，`get_html`／`apply_nonce` 來自 `web.py`（`download.html` 需同時處理 `{code}` 替換）：

```python
# routes/pages.py：router = APIRouter()
@router.get("/login", response_class=HTMLResponse, tags=["Pages"])
async def get_login_page(request: Request) -> str:
    return web.apply_nonce(web.with_public_theme(web.get_html("login.html")), request.state.csp_nonce)

# download 路由：先 replace nonce，再 replace code
html = web.apply_nonce(web.get_html("download.html"), request.state.csp_nonce).replace("{code}", code)
```

> **注意**：`_html_cache` 快取的是含 `__CSP_NONCE__` 佔位符的模板字串，每次請求的字串替換開銷遠小於磁碟 I/O，快取機制不受影響。

#### Phase 2：HTML 模板標記（目前 6 個頁面模板）

頁面模板為 `index.html`、`app.html`、`admin.html`、`login.html`、`download.html`、`pickup.html`。所有頁面均使用 `style-src 'nonce-{nonce}'`；相機權限僅由 `Permissions-Policy` 對 `/app` 放行。

所有**無 `src` 屬性**的 `<script>` 加上 `nonce="__CSP_NONCE__"`（受 script-src nonce 強制驗證）；  
`<style>` 標籤同樣加上 `nonce="__CSP_NONCE__"`（受 style-src nonce 強制驗證）；  
**所有 `style=""` inline attribute 必須移除**，改為具名 CSS class 置入 `<style nonce>` 區塊（`style-src nonce` 封鎖所有 `style=""` HTML attribute）；  
**所有 attribute 形式的 inline event handler（`onclick=`、`onchange=` 等）必須移除**，改為在 `<script nonce>` 區塊以 `addEventListener` 綁定（CSP Level 3 的 nonce 只對 `<script>` 元素有效，attribute handler 同樣被封鎖）：

```html
<!-- All inline scripts and styles use the per-response nonce. -->
<style nonce="__CSP_NONCE__"> ... </style>
<script nonce="__CSP_NONCE__"> /* 主 JS */ </script>
```

第三方 JS 同樣以 `__PB_INCLUDE__` 併進帶 nonce 的 `<script>`，沒有外部腳本。

#### 驗收標準

- 瀏覽器 Console 無任何 CSP 違規訊息（`Content Security Policy` 開頭的錯誤）
- 所有頁面功能正常：admin 各頁（活動現場／網站／連線／安全／系統 5 組）、上傳、Gallery、WebSocket 推播
- `curl -I http://localhost:8000/` 的 `Content-Security-Policy` 響應標頭：`script-src` **不含** `unsafe-inline`；`style-src` **含** `nonce-*`，**不含** `unsafe-inline`
- `curl -I http://localhost:8000/admin` 的 `Content-Security-Policy` 響應標頭：`script-src` 與 `style-src` 均含 `nonce-*`，且均**不含** `unsafe-inline`

#### 不應採用的替代方案

| 方案 | 捨棄原因 |
|------|---------|
| 讓瀏覽器另外下載 `.js` / `.css` 靜態檔 | 需新增 `StaticFiles` mount 與版本控管；後台雖拆成多個檔案，仍在伺服器併成一頁送出 |
| CSP Hash（`sha256-...`）靜態計算 | 每次修改 inline script 都須手動重算 hash，與直接編輯 HTML 的開發流程衝突 |
| 使用 Tailwind Play CDN | 動態注入的 style 無 per-request nonce；admin 已改用本地 CSS，不再需要放寬 CSP |
| `<meta property="csp-nonce">` 讓 Tailwind CDN 讀取 nonce | Tailwind Play CDN 不支援此機制（測試確認無效）；admin 已移除 CDN |

---

### 深色與淺色模式

**admin.html：已完整實作** | **app.html / pickup.html / download.html：前台共用片段** | index.html：本身即為深色設計，不切換 | login.html：尚未擴展

#### admin.html
- CSS 自訂屬性（variables）方案：在 `:root` 定義 `--wa-cream`、`--wa-gray`、`--wa-light`、`--bg-card`、`--bg-input`、`--border`、`--text-main`、`--shadow-sm` 等 token；深色模式套用 `[data-theme="dark"]` selector 覆寫
- 偏好以 `pbStore` 的 `pb-theme` 持久化（`"light"` / `"dark"`），沒有選過時跟隨裝置；登入頁以 `<html data-theme-key="pb-theme">` 共用同一個設定
- 切換按鈕（`.btn-icon`）放在 admin header 右上角，登出按鈕左側

#### 前台（自拍 `/app`、取件 `/pickup`、照片 `/download/{code}`）
- 共用片段 `templates/partials/public_theme.html`：頁面 `<head>` 放 `<!-- __PB_PUBLIC_THEME__ -->`（`config.PUBLIC_THEME_PLACEHOLDER`），路由以 `with_public_theme()` 換成片段後再 `apply_nonce()`；片段內的 `<style>`／`<script>` 也用 `__CSP_NONCE__`
- 預設跟隨裝置 `prefers-color-scheme`；右上角固定按鈕手動切換，存在 `localStorage('pb-public-theme')`（與後台 `pb-theme` 分開，避免後台預設的 light 蓋掉訪客裝置設定）；選回與裝置相同的模式時刪除記錄，回到跟隨裝置
- 片段在 `<head>` 同步執行，頁面畫出前就設定 `data-theme`，避免閃白；同時更新 `color-scheme` 與 `theme-color`
- 頁面樣式只用 token：`--pb-bg`、`--pb-ink`（RGB 三值，寫成 `rgba(var(--pb-ink), a)`）、`--pb-on-ink`、`--pb-surface`、`--pb-input-bg`、`--pb-muted`、`--pb-error`／`--pb-error-rgb`、`--pb-shadow`；wa-blue 裝飾色兩種模式相同
- QR code 維持白底黑碼（掃描可靠度），相機預覽底色固定深色
- 首頁（底圖 + 深色遮罩 + 雪花，照片集也是深底）本來就是深色，不插入片段；若日後做淺色版，雪花與積雪顏色需一起調整

#### 規則
- 讀寫瀏覽器儲存一律用 `pbStore.get/set/remove`，不直接用 `localStorage`
- 小字用 `--text-sub`（後台）或 `--pb-muted`（前台），警告與錯誤用 `--warn-text`、`--danger-text`、`--pb-error`；不用 `#b8c5d6` 當文字顏色
- 不引入額外函式庫；`document.documentElement.setAttribute('data-theme', theme)` 套用
- 顏色與 layout 均由頁面內 CSS variables 和具名 class 管理，不載入 Tailwind CDN

---

### 多語系 i18n

**全頁面已完整實作**（admin / login / index / app / download）

#### 設計決策
- 純 JS 方案：在 HTML `<script>` 中定義 `const TRANSLATIONS = { 'zh-TW': {...}, 'en': {...} }`
- 以 `data-i18n="key"` 屬性標記需翻譯的靜態元素；`t(key)` 函數取值，`applyLang(lang)` 統一刷新
- 支援語言：**正體中文（zh-TW）** 和 **英文（en）**
- 語言切換按鈕在 **admin.html** header 右上角（`.btn-icon`，供管理員切換），以及共用平板的自拍頁左上角（`#btn-lang`）

##### 語言偵測優先序（login / index / download）
```
localStorage('pb-lang')          ← 有值（管理員在 admin 切換過）則直接使用
         ↓ 否則
navigator.language               ← zh 開頭 → 'zh-TW'；其餘 → 'en'
```
偵測結果會寫回 `localStorage`，之後該裝置的所有頁面保持一致語系。

#### 規則
- 翻譯物件在各 HTML 的 `<script>` 區塊（後台在 `admin/js/i18n.js`），不用外部 JSON 或 i18n 函式庫
- 動態產生的 DOM（renderIncomingCard、renderAccounts 等）需在產生時呼叫 `t(key)` 取當前語系字串
- `config.py` 不需改動（後端 message 字串語言由前端決定是否顯示）
- login / index / download 的 `applyLang` 為簡化版（純 `textContent` 賦值），無需處理 placeholder / optgroup
- app.html / download.html 額外支援 `data-i18n-alt` 屬性（用於 `<img alt>`）
- login / index / pickup / download 與客人手機上的 `/app` **不得**加回手動切換按鈕；只有共用平板（`/app?kiosk=1`）有（設計決策：訪客頁面的語言應自動符合裝置設定，共用平板無法代表每位客人）

---

### 前端視覺語言

以下元件在 admin / login / download 頁面保持一致，新增頁面或修改前端時應遵循：

| 元件 | 說明 |
|------|------|
| `.frame-corner` | 四個角的裝飾線框（login / download）；`position: absolute`，用 `::before` / `::after` 繪製 L 型 |
| `.vert-label` | 垂直排列的裝飾文字（login / download）；`writing-mode: vertical-rl`，字重 300，低對比 |
| Noto Sans JP | 字重引入 100 / 200 / 300 / 400；標題用 100，一般文字用 300 |
| `fadeUp` animation | `.anim .d1`–`.d5` 依序延遲淡入；admin 各區塊使用 |
| 色調 | `#b8c5d6`（wa-blue）為主強調色（底色與線條，不當文字顏色）；主文字 `#2b2b2b`；背景 `#f5f5f0` |

窄螢幕可隱藏裝飾，避免壓住內容。

### 管理後台版面

後台是「左側選單 + 一次顯示一頁」（每頁一個檔案 `admin/pages/<id>.html`，行為在 `admin/js/`）：選單分 5 組（活動現場／網站／連線／安全／系統），每個 `<section class="admin-page" id="page-<id>">` 只放同一件事的卡片，網址 `#<id>`。手機（≤760px）側欄變成頂部列，選單改用 `#navSelect` 下拉。新增功能時：

- **放哪裡**：先找既有頁面；真的是新主題才新增頁面，同時在側欄對應分類的 `.nav-section` 內加 `.nav-item`，並在 `#navSelect` 的 `<option>` 與 `nav.<id>` 翻譯各加一筆。舊網址別名放在 `PAGE_ALIASES`（例如 `#system` → `#perf`）。
- **卡片結構**：`.wa-card` > `.card-head`（`.card-title-group` 內含 `.card-title`；`.card-desc` 只放動態狀態或數量，例如連線狀態、照片張數，**頁面標題與卡片標題下不放說明文字**，必要提醒寫在卡片內容裡；右側可放狀態或按鈕）> 內容 `px-5 pb-5`。儲存按鈕所在的列加 `.card-actions`：會靠右、主要按鈕排最後，並自動顯示「有 N 項變更尚未儲存」（來自 `trackFormGroup` 追蹤的欄位）。
- **權限**：只有 admin 能用的卡片預設加 `hidden`，在 `loadAccounts()` 依權限切換；整頁卡片都隱藏時，選單項目會自動隱藏（`updateNavVisibility()`）。
- **每次都要再次驗證的操作**一律在按下後用 `confirmAction(message, { requirePassword: true })` 跳視窗，把回傳的 `{ password, code }` 直接放進請求；不要在卡片裡放密碼欄位。10 分鐘內免重複的操作不必處理：伺服器回 `step_up_required` 時，`accounts.js` 會自動詢問並重送。
- **確認視窗**：`confirmAction(message, { accept, danger, cancel, extra })`；`accept` 寫明動作（「刪除 6 張照片」，不寫「確定」），刪除類加 `danger: true`，會預設停在「取消」。
- **訊息**：成功操作都用 `showToast(文字)`；失敗用 `showToast(t('err.…') + errorText(err), 'error')`，不要自己讀 `err.response`。複製一律用 `copyText(文字, 元素)`，瀏覽器不支援時會選取該元素。
- **讀取設定**：在 `LOAD_BLOCKS` 登記重新讀取的函式與要停用的區塊，讀完呼叫 `setLoadState(key, 'ready')`，失敗呼叫 `'failed'`。`init.js` 先綁事件、最後才讀取，新增的事件不要放在讀取之後。
- **字數上限**：欄位加 `data-limit="N"`（儲存時會去掉前後空白的再加 `data-limit-trim`）與 `data-limit-save="<按鈕 id>"`，會顯示字數並在超過時停用按鈕；不要用 `maxlength` 默默切掉。後端同時用 `web.check_length()`。
- **上傳**：照片與圖片用 `enqueueUploads(files, url, onDone)` 顯示進度；其他上傳用 `trackTransfer(request)` 包起來，關閉分頁前才會提醒。
- **整頁視窗**：新增 `<dialog>` 時在 `closeOpenDialog()`（`navigation.js`）登記，按上一頁才會只關閉視窗。
- **模板編輯器的復原**：改動 `_ed` 的相片框或名稱後要呼叫 `_edChanged()`，由 `_edCommit()` 存成一步；直接改資料不呼叫，復原會跳過那次修改。
- **模板編輯器的觸控**：只有已選取的相片框與控點設 `touch-action: none`；整個畫布都設會讓手機無法捲動頁面。
- **輪詢**（效能、日誌）只在該頁顯示時進行：用 `isPageActive('<id>')` 判斷，切頁時由 `onPageShown()` 觸發。
- **總覽**從各頁已載入的資料彙整（`setOverview({...})`），不要為總覽另外打 API；唯一例外是 `/api/admin/storage-status`（沒有其他頁面載入這項資料）。
- **手機版（≤760px）**：按鈕文字一律不換行；按鈕至少 44px 高、輸入框 16px 字（iPhone 點進去才不會放大畫面）；確認與改密碼視窗維持畫面置中（使用者不要底部彈出）。新增按鈕列時加上對應 class：標題列右側按鈕群 `.card-head-actions`（換到標題下方一排等寬）、一排按鈕 `.btn-row`（等寬平分）、單獨一顆 `.m-full`（撐滿）、文字＋按鈕並排 `.m-stack`（改上下排）、標籤＋欄位 `.field-row`（標籤在上）、兩欄表單 `.m-one-col`。`.card-actions` 在手機上會自動平分。改完用 375／390 寬截圖確認。

---

## 不需要做的事

- **不需要** migrations — 沒有資料庫，所有資料存在 JSON 文件
- **不需要** 安裝 bcrypt / argon2 — 已用 Python 內建 `hashlib.pbkdf2_hmac`
- **不需要** 前端建置工具 — 直接維護 HTML、CSS 與 JavaScript；後台的檔案由 `web.get_html()` 併成一頁
- **不需要** Docker — 設計為單機（Windows / Linux）直接執行
- **不需要** i18n 函式庫（i18next 等）— 純 JS 翻譯物件即可
