# 設定

環境變數在啟動時讀取，改了要重新啟動。設定值看不懂時，服務會一次列出所有問題並停止啟動；`TRUSTED_PROXY_IPS`、`PUBLIC_BASE_URL` 這類不影響啟動的錯誤則寫進系統日誌的警告。數字與開關留空等於使用預設值。

## 更改連接埠

預設為 8000，若衝突可用 `PORT` 環境變數指定：

```bash
PORT=8080 ./start.sh               # Linux
```

```bat
set "PORT=8080" && start.bat
```

Windows 請照樣保留引號，否則數字後面會多一個空格。ngrok 會自動使用實際的連接埠，不需要另外填寫。

## 環境變數

| 變數 | 預設值 | 說明 |
|------|--------|------|
| `SECURE_COOKIES` | `false` | 設為 `true` 時 Session Cookie 加上 `Secure` flag，透過 ngrok HTTPS 部署時必須啟用 |
| `HSTS_INCLUDE_SUBDOMAINS` | `false` | 以 HTTPS 連線時，要求瀏覽器對同網域底下的所有子網域也只用 HTTPS。確定所有子網域都支援 HTTPS 才開啟，否則它們會打不開 |
| `PRODUCTION_MODE` | `false` | 啟用時要求 Secure cookie、HTTPS 公開網址及 `WEB_CONCURRENCY=1`；不驗證實際 TLS 配置 |
| `ADMIN_ALLOWED_NETWORKS` | 空（停用） | 逗號分隔 IPv4／IPv6 位址或 CIDR；限制登入、管理 API／頁面、原圖及管理 WebSocket，來源依可信代理規則解析（後台可調） |
| `CSRF_TRUSTED_ORIGINS` | 空 | 額外允許的精確 HTTP(S) Origin，逗號分隔、不含路徑；公開網址與正在使用的 ngrok 網址亦受信任（後台可調） |
| `PORT` | `8000` | 伺服器監聽埠；`start.sh` / `start.bat` 與 ngrok 預設埠共用 |
| `PB_INITIAL_ADMIN_PASSWORD` | 空（隨機產生） | 首次建立 `admin` 帳號的初始密碼，至少 12 字元；未設定時產生隨機密碼並寫入 `PB_INITIAL_ADMIN_PASSWORD_FILE`（不寫進日誌） |
| `PB_INITIAL_ADMIN_PASSWORD_FILE` | `backend/logs/initial-admin-password.txt` | 隨機初始密碼的存放檔（權限 0600，不在 storage 內、不進備份）；admin 改密碼後自動刪除 |
| `CORS_ORIGINS` | 空（不允許跨來源） | 逗號分隔的允許來源，例如 `https://example.ngrok.io`（後台可調）；格式不完整或使用 `*` 時服務拒絕啟動 |
| `PUBLIC_BASE_URL` | 空 | 固定公開網址；正式模式必須設定 HTTPS 網址 |
| `NGROK_AUTHTOKEN` | — | ngrok Auth Token（優先序高於後台儲存的 Token；亦接受舊名 `NGROK_AUTH_TOKEN`）|
| `NGROK_DOMAIN` | — | ngrok 固定網域（免費帳號也有一個；優先序高於後台儲存的網域，留空則使用 ngrok 指定的網址）|
| `CLOUDFLARE_TUNNEL_TOKEN` | — | Cloudflare 具名通道 Token（優先序高於後台儲存的 Token；有設定時預設為具名通道）|
| `CLOUDFLARE_TUNNEL_HOSTNAME` | — | Cloudflare 具名通道的公開網域（留空則用 cloudflared 收到的設定）|
| `CLOUDFLARED_PATH` | — | cloudflared 執行檔路徑（未設定時找 `PATH`，再找 `CLOUDFLARED_BIN_DIR`）|
| `CLOUDFLARED_BIN_DIR` | `backend/bin` | 後台「下載 cloudflared」的存放目錄（storage 以外，不進備份）|
| `LINE_CHANNEL_SECRET` | — | LINE Channel Secret（**優先序高於後台儲存的設定**，建議生產部署使用）|
| `LINE_CHANNEL_ACCESS_TOKEN` | — | LINE Channel Access Token（同上，兩個都設定才生效）|
| `LOG_LEVEL` | `INFO` | 日誌等級：`DEBUG` / `INFO` / `WARNING` / `ERROR`（後台可調） |
| `LOG_FILE_ENABLED` | `true` | 是否另寫日誌檔供後台「系統 → 系統日誌」檢視；`false` 時只輸出到終端機／journald |
| `LOG_DIR` | `backend/logs` | 日誌檔目錄（服務帳號需可寫；放在 storage 以外）。裡面有 `tunnel-revoked-*.json` 或 `tunnel-process-*.json` 時不要刪除，也不要更換目錄：它代表通道的停止紀錄或程序編號還沒能記到原本的位置，處理完會自動刪除 |
| `LOG_FILE_MAX_BYTES` | `2097152`（2 MiB） | 單一日誌檔上限，超過即輪替（至少 64 KiB） |
| `LOG_FILE_BACKUP_COUNT` | `5` | 保留的舊日誌檔份數（1–20） |
| `AUDIT_LOG_MAX_BYTES` | `2097152`（2 MiB） | 後台操作紀錄 `LOG_DIR/audit.log` 單檔上限，超過即輪替（至少 64 KiB） |
| `AUDIT_LOG_BACKUP_COUNT` | `9` | 保留的舊操作紀錄檔份數（1–50） |
| `RELOAD_ADMIN_HTML` | `false` | 設為 `true` 停用 HTML 快取，並送出未壓縮混淆的原始頁面（開發用，正式環境不要開）|
| `LOGIN_RATE_LIMIT` | `10` | 每個 IP 每分鐘最多幾次登入嘗試（可調高，建議不低於 5）（後台可調） |
| `SELFIE_RATE_LIMIT` | `20` | 客戶自拍合成端點每個 IP 每分鐘最多幾次（後台可調） |
| `PUBLIC_RATE_LIMIT` | `300` | 每個 IP 每分鐘最多幾次取件查詢與照片下載；自拍頁讀取版型、首頁讀取照片列表各自另外計數，上限相同。同一場地 Wi-Fi 的客人通常共用一個 IP，一位客人完整取件約 5 次請求（後台可調，30–5000） |
| `PICKUP_FAIL_LIMIT` | `30` | 同一 IP 在時間窗內輸入錯誤取件碼幾次後暫停取件查詢（後台可調） |
| `PICKUP_FAIL_WINDOW_SECONDS` | `600` | 上述錯誤次數的計算時間窗（後台可調） |
| `PICKUP_BLOCK_DURATION_SECONDS` | `900` | 暫停取件查詢多久（後台可調） |
| `MFA_SECRETS_DIR` | storage 實際位置旁的 `.photobooth-secrets` | 兩步驟驗證的主金鑰、設定授權碼與帳號鎖所在的資料夾，不可放在 storage 內。不存在時會自動建立，並設成只有服務帳號可用；它的上一層資料夾必須已經存在，而且服務帳號可寫。詳見[部署指南](../deploy/README.md#27-admin-首次設定兩步驟驗證) |
| `BACKUP_RESTORE_WINDOW_SECONDS` | `3600`（60 分鐘） | 後台還原從開始上傳起，上傳完備份檔並送出金鑰檔的時限；網路慢或備份很大時調高（後台可調） |
| `BACKUP_RESTORE_MAX_UPLOAD_BYTES` | `53687091200`（50 GiB） | 後台上傳還原的備份檔大小上限 |
| `BACKUP_WORK_DIR` | `backend/backup_work` | 後台建立備份與還原上傳（`restore/` 子目錄）的暫存目錄，必須在 storage 之外；啟動時會清空。需有足夠空間容納一份完整備份，還原約需備份大小的三倍 |
| `MIN_FREE_STORAGE_BYTES` | `104857600`（100 MiB） | storage 磁碟剩餘空間低於此值時 `/health/ready` 回 503，並暫停客人自拍合成（後台可調） |
| `LOW_STORAGE_WARNING_BYTES` | `2147483648`（2 GiB） | 剩餘空間低於此值時，後台總覽顯示提醒；`0` 為不提醒（後台可調） |
| `WEB_CONCURRENCY` | `1` | 只支援單一 worker；大於 1 時任何模式都拒絕啟動|
| `TRUSTED_PROXY_IPS` | 空（不信任） | 逗號分隔的可信代理 IP 或網段，設定後才信任 `X-Forwarded-For`；例如 `127.0.0.1,::1`（放在 nginx 後方時使用）|

掃描探測相關的 `SCAN_*` 變數見[下一節](#掃描探測的變數)。

> **安全建議**：生產展場部署時，建議透過環境變數注入所有敏感 Token（`NGROK_AUTHTOKEN`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`），避免憑證以明文形式落盤於 `storage/` 目錄。

## 掃描探測的變數

計數方式與例外見[安全性設計](security.md#掃描探測限制)。

| 環境變數 | 預設 | 說明 |
|---|---:|---|
| `SCAN_DETECT_WINDOW_SECONDS` | `60` | 滑動視窗秒數，必須大於 0（後台可調） |
| `SCAN_BLOCK_THRESHOLD` | `5` | 視窗內碰到敏感路徑達此次數即封鎖，必須大於 0（後台可調） |
| `SCAN_NOT_FOUND_THRESHOLD` | `30` | 視窗內開啟不存在的網址達此次數即封鎖，必須大於 0（後台可調） |
| `SCAN_BLOCK_DURATION_SECONDS` | `300` | 封鎖秒數，必須大於 0（後台可調） |
| `SCAN_SENSITIVE_PATHS` | 見 `backend/app/config.py` | 逗號分隔的敏感路徑；一般項目同時比對自身與子路徑，結尾 `*` 則比對字首。設定為空只停用直接清單比對，不影響巢狀後綴或未匹配路由的 404 計數（後台可調） |
| `SCAN_NESTED_SENSITIVE_SUFFIXES` | `/.env,/.git/config,/.git/head` | 巢狀敏感路徑結尾，逗號分隔；設定為空可停用此比對，不影響其他偵測（後台可調） |

## 在後台調整

標示「後台可調」的變數也可以在後台「安全 → 防護參數」（速率限制、取件、掃描封鎖）或「系統 → 維運參數」（磁碟警戒、還原時限、日誌等級）由 `admin` 調整，儲存後立即生效、不需重新啟動，設定存於 `storage/system_settings.json`（會隨備份一起備份與還原，系統重置會恢復預設）。**有設定環境變數時以環境變數為準**，後台顯示為唯讀；後台輸入另有上下限（例如登入速率限制至少 5 次／分鐘）。

「安全 → 存取限制」可設定管理員 IP 白名單、額外信任的後台網址、CORS 與掃描偵測路徑（每行一項）。變更白名單、信任網址或 CORS 每次都要輸入密碼與手機驗證碼；掃描偵測路徑與「防護參數」10 分鐘內驗證一次即可；儲存前會確認目前的連線仍能進入後台（IP 在白名單內、目前網址仍被信任），掃描清單也不能擋到本系統現有的網址。

### 設定檔損壞、無效或遺失時

有任何一項安全設定（存取限制或防護參數）不能採用時，整份設定檔都不採用，不會改用較寬鬆的預設值。服務啟動、執行中重新載入與還原之後，原則都相同：

| 情況 | 服務怎麼做 |
|---|---|
| 從來沒有設定過 | 使用預設值，沒有警告 |
| 損壞、讀不出來、有無效的安全設定，或檔案不見了，但有上次確認過的設定 | 沿用上次確認過的設定。後台照常使用；對外通道不會自動恢復；總覽顯示警告 |
| 同上，但沒有上次確認過的設定 | 有效的項目照用，其他是預設值。不能修改系統參數與啟動對外通道；IP 白名單無法得知時，後台只能在伺服器本機開啟 |
| 只有維運參數（磁碟、還原時限、日誌等級）無效，或有不認得的項目 | 忽略那一項並寫入日誌 |
| 項目由環境變數設定 | 以環境變數為準，不看設定檔的內容 |

客人的拍照、相簿與取件在每一種情況都照常運作。

上次確認過的設定存放在受保護資料夾（`MFA_SECRETS_DIR`）的 `verified-settings.json`，服務每次成功載入或儲存後更新，不進備份。它也用來分辨「首次安裝」和「設定檔不見了」。限制如下：

- 從 2026-12-27 以前的版本更新後，第一次啟動才會建立。設定檔在那之前就已經遺失時，看起來和首次安裝相同，請在更新後確認一次存取限制。
- 在受保護資料夾之外手動刪除設定檔來恢復預設，會被當成遺失。請改用 `settings_cli reset`、`reset-access` 或後台的系統重置。
- 退回舊版、在舊版執行系統重置，再更新回來時，也會當成遺失而沿用舊的限制。

修復方式：在後台修改並儲存任何一項系統參數，或在伺服器上執行 `settings_cli repair`。它以上次確認過的設定重新寫入；沒有時保留有效的項目，並列出改用預設值的項目。損壞的原檔移到 `storage/damaged/`。

## 被擋在後台外時的救援

沒有桌面的伺服器也適用：

```bash
# 1. 用 SSH 登入伺服器，以執行服務的同一個帳號：
cd /path/to/photobooth-core/backend
../.venv/bin/python -m app.settings_cli reset-access   # 清除 IP 白名單、信任網址與 CORS
../.venv/bin/python -m app.settings_cli clear-ngrok-policy  # 清除 ngrok 防護規則（之後要重新啟動 ngrok）
../.venv/bin/python -m app.settings_cli show            # 查看所有系統參數與來源
../.venv/bin/python -m app.settings_cli reset KEY ...   # 把指定參數恢復預設
../.venv/bin/python -m app.settings_cli repair          # 設定檔損壞、無效或遺失時重新寫入
```

手機與復原碼都遺失時，重設兩步驟驗證的指令見[部署指南第 6 節](../deploy/README.md#手機與復原碼都遺失)。

執行中的服務每 5 秒檢查一次設定檔，被修改時自動套用，不需重新啟動。也可以用 SSH 通道直接連到服務的埠（`ssh -L 8000:127.0.0.1:8000 user@server`，再開 `http://localhost:8000/admin`）：TCP 來源為 127.0.0.1／::1 且沒有任何轉送標頭的連線，白名單一律放行；網址是 `localhost`／`127.0.0.1`／`[::1]` 時，即使 `PRODUCTION_MODE=true` 也視為信任來源，可正常登入操作。經 ngrok 或反向代理轉送的請求一定帶轉送標頭，不適用此例外。若白名單是由環境變數設定，請改環境變數後重新啟動服務。這些清單型環境變數只要有設定（即使是空字串）就以環境變數為準。

## 上傳大小上限

HTTP request body 預設上限為 1 MiB；網站圖示為單檔 1 MiB、照片/底圖為單檔 50 MiB、模板 20 MiB、字型每檔 20 MiB 且每批最多 5 個，客戶合成單張自拍 12 MiB、每個模板最多 12 張；後台還原上傳的備份檔上限為 `BACKUP_RESTORE_MAX_UPLOAD_BYTES`（預設 50 GiB），金鑰檔 4 KiB。多檔端點另受整體 request body 上限約束；若部署在反向代理後，代理也應設定相同或更小的 request body 限制。磁碟空間低於 `MIN_FREE_STORAGE_BYTES`（預設 100 MiB）時 `/health/ready` 回 503；可依設備容量調整。

## 資料存放位置

```
backend/
├── logs/                      # 系統日誌與操作紀錄（LOG_DIR，不進備份）
├── backup_work/               # 備份與還原的暫存（BACKUP_WORK_DIR，啟動時清空）
├── .storage-pre-restore-*/    # 還原前保留的舊資料（不會自動刪除）
├── .photobooth-secrets/       # 兩步驟驗證的主金鑰與各項確認紀錄（MFA_SECRETS_DIR，不進備份）
└── storage/
    ├── incoming/              # 相機照片輸入資料夾
    ├── bg/                    # 首頁底圖（bg.jpg + bg.webp）
    ├── thumbs/                # 縮圖快取（480px WebP，新照片預先生成、缺少時按需生成）
    ├── fonts/                 # 自訂字型檔案（TTF / OTF / WOFF / WOFF2）
    ├── accounts.json
    ├── fonts_meta.json        # 自訂字型元資料（按需生成）
    ├── gallery_config.json    # Gallery 啟用狀態 + 浮水印文字（按需生成）
    ├── gallery_hidden.json    # 不在首頁相簿公開的照片（按需生成）
    ├── photo_stats.json       # 活動統計，不含取件碼（按需生成）
    ├── announcement_config.json # 系統公告開關 + Markdown 文字（按需生成）
    ├── favicon.ico             # 管理員上傳的網站圖示（按需生成）
    ├── system_settings.json   # 後台調整過的系統參數（按需生成）
    ├── ngrok_traffic_policy.yml # ngrok 防護規則（按需生成）
    ├── cloudflare_tunnel.json # Cloudflare Tunnel 設定（按需生成）
    ├── templates/             # 合成模板 PNG（按需生成）
    ├── templates.json         # 模板中繼資料與槽位座標（按需生成）
    ├── selfie_config.json     # 自拍活動開關、隱私告知、平板閒置秒數（按需生成）
    ├── line_config.json
    ├── ngrok_config.json
    ├── pickup_access.json     # 取件授權（見下方「取件授權的檔案」）
    ├── photo_codes.json       # 目前可以取件的碼，由取件授權產生的副本
    ├── index_text.json        # 首頁文字設定（按需生成）
    └── damaged/               # 讀不出來的設定檔原檔（重新儲存設定時移入，系統重置會清除）
```

設定檔壞掉讀不出來時，服務仍會啟動，後台總覽會說明是哪個檔案。原檔在你重新儲存那項設定之前不會被動到，之後移到 `storage/damaged/`，不會直接覆蓋。

## 取件授權的檔案

請不要手動修改或刪除。規則與異常時的行為見[取件授權](security.md#取件授權)。

| 檔案 | 位置 | 用途 | 哪些情況以它為準 | 進備份 |
|---|---|---|---|---|
| `pickup_access.json` | `storage/` | 照片、授權與場次的完整紀錄 | 每一筆授權的內容 | 是 |
| `pickup-guard.json` | 受保護資料夾 | 遷移是否完成、這份資料的代號、停用次數、開放次數、目前的收件政策 | 授權檔是不是最新、開放有沒有完成、遺失後的收件政策 | 否 |
| `pickup-ledger.json` | 受保護資料夾 | 用過的取件碼（只存指紋），以及由別台主機的備份得知的停用 | 哪些取件碼不能再發或再用 | 否 |
| `photo_codes.json` | `storage/` | 目前可以取件的「檔名 → 取件碼」，加上等待確認第一次升級的取件碼；格式和舊版相同，新版寫的檔案結尾多兩個空格 | 沒有任何授權紀錄時，找回原本的取件碼（先暫停）。改寫它不會開放或停用任何取件 | 是 |
| `pickup-clock.json` | 受保護資料夾 | 保留給限時場次的時間紀錄 | 目前的版本不建立、不讀取 | 否 |

**寫入順序**。每一次寫入都是先寫暫存檔再換上，中斷時檔案是舊的或新的，不會只有一半。

| 變更 | 順序 | 什麼時候算數 |
|---|---|---|
| 停用、刪除、暫停 | 記憶體 → 歷史紀錄 → 授權檔 → 確認紀錄 → 副本 | 記憶體立刻生效；磁碟寫入第一份之後，中斷也不會恢復 |
| 補發 | 記憶體停用原本的 → 歷史紀錄 → 授權檔（原本的已停用，加上新的） → 確認紀錄 → 副本 | 原本的立刻失效。新的在確認紀錄寫入之後才算數；之前中斷時沒有可用的取件碼，總覽提醒再補發一次或開放 |
| 退版準備（`app.pickup_cli`） | 取消通道授權 → 授權檔（全部暫停） → 確認紀錄 → 副本清空 | 每一步都只會更嚴；中斷後再執行一次即可 |
| 開放、確認照片、重新指定政策 | 授權檔 → 歷史紀錄（需要時） → 確認紀錄 → 副本 | 確認紀錄寫入之後；之前中斷或失敗都維持暫停 |
| 授權檔寫不進去時 | 不改寫 `photo_codes.json` | 它可能是唯一還有取件碼的檔案；之後保存成功再一起更新 |
| 收到新照片 | 授權檔 → 副本；取件要先暫停的照片是授權檔 → 確認紀錄 | 授權檔寫入之後；之前中斷時，重新啟動會補發 |
| 建立既有照片的授權（先暫停） | 確認紀錄（遷移中） → 歷史紀錄 → 授權檔 → 確認紀錄（完成） → 副本 | 完成之前中斷時，重新啟動會從 `photo_codes.json` 重做；取件碼不變，也不會跳過確認 |
| 確認第一次升級 | 授權檔 → 確認紀錄 → 副本 → 歷史紀錄（改為完整） | 確認紀錄寫入之後；之前中斷或失敗都回到等待確認 |
| 重置、清除全部照片資料 | 歷史紀錄 → 確認紀錄（已清空） → 刪除授權檔 → 副本 | 之後沒有授權檔是正常的，不當成遺失 |

**啟動時版本不一致**

| 比對結果 | 處理 |
|---|---|
| 授權檔的停用次數或開放次數比確認紀錄少，或代號不同 | 當成舊的副本，全部暫停；資料夾裡它沒有記錄的照片也暫停 |
| 授權檔的停用次數比確認紀錄多 | 採用授權檔（停用寫到一半），確認紀錄跟上 |
| 授權檔的開放次數比確認紀錄多 | 最近一次開放沒有完成，那幾張維持暫停；確認修正版沒有完成時，回到等待逐張確認 |
| 兩份的收件政策不同 | 之後的照片先暫停取件 |
| 歷史紀錄裡已經停用的碼，授權檔還是有效 | 停用或暫停那一筆 |
| 只有 `photo_codes.json` 有的照片 | 保留取件碼，先暫停 |
| 歷史紀錄的筆數比確認紀錄少，或確認紀錄不見了、無從核對筆數 | 標示為不完整，改發 8 碼；不影響既有取件 |
| 三份紀錄都沒有，但 `photo_codes.json` 結尾有新版的兩個空格，或帳號用過的受保護資料夾不見了 | 確定是資料遺失：保留取件碼，全部暫停，用「開放取件」處理 |
| 三份紀錄都沒有，但有既有照片或取件碼，也沒有上面的證據 | 來源不明，可能是第一次升級，也可能是遺失後檔案又被改寫：保留取件碼，全部暫停，等 `admin` 確認一次 |
| 三份紀錄、照片與取件碼都沒有 | 全新主機：直接使用，不需要確認 |

結尾的兩個空格只是輔助：有它可以確定用過這一版，沒有它不能推論是第一次升級，因為任何程式讀出再寫回都會去掉它。所以第一次升級一定要 `admin` 確認。沒有授權紀錄、`photo_codes.json` 又損壞時，服務不啟動，也不重新發碼，請先從備份放回那個檔案。

同樣的檔案重複啟動，結果相同。

**歷史取件碼的狀態**。後台總覽與「照片」頁顯示目前的狀態；沒有提醒就是完整而且還有空間。

| 狀態 | 什麼時候 | 行為 | 處理 |
|---|---|---|---|
| 完整 | 從 `admin` 確認第一次升級，或全新安裝起沒有遺失過（確認之前算不完整） | 新取件碼 6 碼，保證沒有給過別的照片 | 不需要 |
| 接近上限 | 用到 32 MB 的 80%（約 17 萬筆） | 和完整相同，持續提醒 | 請維護人員提高 `config.py` 的 `PICKUP_LEDGER_MAX_BYTES`，重新啟動 |
| 已滿 | 剩下的空間寫不進一筆 | 舊紀錄全部保留，停用仍立刻生效；從寫不進去的那一筆起標示為不完整 | 同上。提高之後可以繼續記錄，已經沒記到的補不回來 |
| 不完整 | 遺失、損壞、筆數變少、換成較早的副本、滿了之後又停用，或還原別台主機的備份 | 改發 8 碼，持續提醒 | 沒有辦法變回完整。確定知道遺失的原因即可，取件可以照常 |

「不完整」寫在歷史紀錄本身，重新啟動、清空重置、授權檔遺失後重建都不會消失。不要為了消除提醒而刪除紀錄檔：刪除後同樣是不完整，而且真的忘記用過的取件碼。

資料量約為每張照片 370 位元組：20,000 張約 7.3 MB，每次變更都重寫整個檔案，在背景執行緒進行。
