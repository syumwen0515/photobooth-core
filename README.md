# 拍貼機系統 (PhotoBooth Core)

智能展場級拍貼系統 — 支援 WebSocket 即時預覽、取件碼系統、LINE BOT 整合。

## 目錄

- [專案結構](#專案結構)
- [快速開始](#快速開始)
- [部署與維運](#部署與維運)
  - [正式部署](#正式部署)
  - [正式部署檢查](#正式部署檢查)
  - [備份與還原](#備份與還原)
  - [管理 API 的 CSRF 防護](#管理-api-的-csrf-防護)
  - [上傳請求限制](#上傳請求限制)
  - [掃描探測限制](#掃描探測限制)
- [核心功能](#核心功能)
- [工作流程](#工作流程)
- [API 端點](#api-端點)
- [環境變數](#環境變數)
- [安全性設計](#安全性設計)
- [故障排除](#故障排除)
- [開發狀態與規劃](#開發狀態與規劃)
- [自拍相機與列印](#自拍相機與列印)

各檔案的用途、開發慣例與 AI 代理指引見 [`AGENTS.md`](AGENTS.md)；正式部署的完整步驟見 [`deploy/README.md`](deploy/README.md)。

## 專案結構

```
photobooth-core/
├── backend/
│   ├── app/
│   │   ├── main.py                # 組裝 FastAPI app（不含功能實作）
│   │   ├── config.py              # 所有常數與環境變數
│   │   ├── routes/                # API 與頁面路由，一個功能一個檔案
│   │   ├── schemas.py             # request body 模型
│   │   ├── middleware.py          # 安全檢查、維護模式、操作紀錄等 HTTP middleware
│   │   ├── lifecycle.py           # 啟動、關閉與背景工作
│   │   ├── photo_library.py       # 照片發布（取件碼 + 通知）與刪除的共用流程
│   │   ├── photo_stats.py         # 活動統計（每日張數、取件率、版型使用）
│   │   ├── storage_space.py       # 磁碟剩餘空間狀態
│   │   ├── watcher.py             # incoming/ 資料夾監聽
│   │   ├── auth.py  request_security.py  rate_limits.py  scan_guard.py  # 登入與防護
│   │   ├── backup*.py  restore_*.py   # 加密備份與還原
│   │   ├── ngrok_*.py  cloudflared_manager.py  line_bot.py  # 對外連線
│   │   ├── services/              # 模板槽位偵測與照片合成（Pillow + numpy）
│   │   └── templates/
│   │       ├── admin.html         # 管理後台外殼
│   │       ├── admin/             # 後台各頁面、樣式與腳本（伺服器併成一頁送出）
│   │       ├── app.html           # 客戶自拍頁面（/app）
│   │       ├── index.html  login.html
│   │       ├── pickup.html  download.html  # 輸入取件碼／照片取件頁面
│   │       ├── partials/          # 共用片段（深淺色模式、網頁字型、瀏覽器儲存）
│   │       └── vendor/            # 本地第三方 JS（axios、QR code）
│   ├── requirements.txt           # 直接依賴範圍
│   ├── requirements.lock.txt      # 生產依賴鎖版
│   ├── requirements-dev.lock.txt  # 測試 / CI 依賴鎖版
│   ├── requirements-e2e.lock.txt  # 瀏覽器測試依賴鎖版
│   ├── tests/  e2e/               # 後端測試／瀏覽器測試
│   ├── tools/                     # CI 用的檢查腳本（套件漏洞）
│   ├── logs/                      # 系統日誌檔 photobooth.log（LOG_DIR，自動輪替，不進版控、不進備份）
│   ├── backup_work/               # 後台備份與還原上傳的暫存目錄（BACKUP_WORK_DIR，不進版控）
│   ├── .storage-pre-restore-*/    # 還原前保留的舊 storage（手動刪除，不進版控）
│   └── storage/
│       ├── incoming/              # 相機照片輸入資料夾
│       ├── bg/                    # 首頁底圖（bg.jpg + bg.webp）
│       ├── thumbs/                # 縮圖快取（480px WebP，新照片預先生成、缺少時按需生成）
│       ├── fonts/                 # 自訂字型檔案（TTF / OTF / WOFF / WOFF2）
│       ├── accounts.json
│       ├── fonts_meta.json        # 自訂字型元資料（按需生成）
│       ├── gallery_config.json    # Gallery 啟用狀態 + 浮水印文字（按需生成）
│       ├── gallery_hidden.json    # 不在首頁相簿公開的照片（按需生成）
│       ├── photo_stats.json       # 活動統計，不含取件碼（按需生成）
│       ├── announcement_config.json # 系統公告開關 + Markdown 文字（按需生成）
│       ├── favicon.ico             # 管理員上傳的網站圖示（按需生成）
│       ├── system_settings.json   # 後台調整過的系統參數（按需生成）
│       ├── ngrok_traffic_policy.yml # ngrok 防護規則（按需生成）
│       ├── cloudflare_tunnel.json # Cloudflare Tunnel 設定（按需生成）
│       ├── templates/             # 合成模板 PNG（按需生成）
│       ├── templates.json         # 模板中繼資料與槽位座標（按需生成）
│       ├── selfie_config.json     # 自拍活動開關、隱私告知、平板閒置秒數（按需生成）
│       ├── line_config.json
│       ├── ngrok_config.json
│       ├── tunnel_state.json      # 外網連線是否執行中，重開後用來恢復（按需生成）
│       ├── photo_codes.json
│       └── index_text.json        # 首頁文字設定（按需生成）
├── .github/workflows/tests.yml
├── deploy/                        # Linux / Windows 部署與營運範本
├── python/                        # Windows 內嵌 Python（不進版控）
├── start.sh                       # Linux 啟動（首次執行會建立 venv 並安裝依賴）
├── first_run_setup.bat            # Windows 首次安裝
├── start.bat
├── AGENTS.md                      # AI 代理開發指引
└── README.md
```

## 快速開始

### Linux
先安裝 Python 3、venv 與 pip。Ubuntu / Debian 可執行：
```bash
sudo apt update
sudo apt install python3 python3-venv python3-pip fonts-noto-cjk
```
`fonts-noto-cjk`（或 `fonts-wqy-zenhei`）用於 Gallery 浮水印的繁體中文；未安裝時中文會顯示為方塊。安裝後重啟服務，偵測到浮水印字型改變會自動清除舊縮圖快取。

在專案根目錄執行：
```bash
chmod +x start.sh
./start.sh
```
首次執行會在 `.venv/` 建立虛擬環境並安裝依賴，之後再次執行會直接啟動。

### Windows
首次安裝使用內嵌 Python：
```bat
first_run_setup.bat
```
生產與開發 lock 已加入跨平台標記；部署前仍須在目標 Windows 環境驗證安裝與服務。
首次啟動會產生隨機管理員密碼，存放於 `backend\logs\initial-admin-password.txt`（不寫進日誌，改密碼後自動刪除）；也可在啟動前設定至少 12 字元的 `PB_INITIAL_ADMIN_PASSWORD`。完成後執行 `start.bat` 啟動伺服器。

### 手動安裝 / 開發模式
```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r backend/requirements.lock.txt

# 開發模式（Linux / macOS）
cd backend
ENABLE_API_DOCS=true python -m uvicorn app.main:app --no-proxy-headers --reload --host 0.0.0.0 --port 8000

# 生產模式可改為不帶 --reload
```

### 更改連接埠
預設為 8000，若衝突可用 `PORT` 環境變數指定：
```bash
PORT=8080 ./start.sh          # Linux
set PORT=8080 && start.bat    # Windows (cmd)
```
ngrok 隧道會自動使用伺服器實際監聽的 port，無須手動填寫。

若已訂閱 ngrok 並設定自訂網域（Domains），可在後台「連線 → 外網連線（ngrok）」填入「自訂網域」（如 `photo.example.com`），或以 `NGROK_DOMAIN` 環境變數指定；留空則使用 ngrok 免費隨機網域。

### Cloudflare Tunnel（ngrok 以外的另一種對外發布方式）

後台「連線 → Cloudflare Tunnel」可以啟動／停止本機的 `cloudflared`，與 ngrok 擇一使用（兩者不能同時執行）：

- **快速通道**：不需 Cloudflare 帳號，按啟動就得到 `https://<隨機>.trycloudflare.com`，每次啟動都會換網址、有同時連線數限制，適合測試。
- **具名通道**：在 Cloudflare 後台（Zero Trust → Networks → Tunnels）建立通道，Public Hostname 的服務填 `http://localhost:8000`（實際埠號後台會顯示），再把畫面上的安裝指令（或其中的 Token）貼到後台。公開網域可留空，服務會從 cloudflared 收到的設定自動取得；Token 以環境變數 `TUNNEL_TOKEN` 交給 cloudflared，不會出現在程序列表。
- 找不到 `cloudflared` 時（依序找 `CLOUDFLARED_PATH`、`PATH`、`backend/bin/`），admin 可在後台按「下載 cloudflared」，從官方 GitHub Releases 下載最新版並以 GitHub 提供的 SHA-256 驗證（Linux、Windows；macOS 請 `brew install cloudflared`）。
- 執行中時取件 QR Code、LINE Webhook 與信任來源都改用這個網址。
- **客人真實 IP**：cloudflared 從本機連進服務，並在 `X-Forwarded-For` 最後附加客人 IP、另送 `Cf-Connecting-Ip`。後台啟動的通道執行期間服務自動信任本機轉送（同 ngrok），從右邊取 `X-Forwarded-For`；只有沒有 `X-Forwarded-For` 時才用 `Cf-Connecting-Ip`，所以同機的其他轉送者無法用偽造的 `Cf-Connecting-Ip` 冒充。通道停止後這兩個標頭都不再被採信。

### 訪問應用
- **公開首頁**: http://localhost:8000
- **管理後台**: http://localhost:8000/admin（帳號 `admin`；初始密碼存放於 `backend/logs/initial-admin-password.txt`，或由 `PB_INITIAL_ADMIN_PASSWORD` 指定）
- **存活檢查**: http://localhost:8000/health/live
- **就緒檢查**: http://localhost:8000/health/ready（storage、磁碟空間、Watchdog 與背景工作皆正常才回 200）
- **API 文件**: 預設關閉，需設定 `ENABLE_API_DOCS=true` 後訪問 `/api/docs`

## 部署與維運

### 正式部署

要在伺服器上長期執行（例如沒有桌面的 Linux 主機），請照 **[`deploy/README.md` 正式部署指南](deploy/README.md)** 一步步做。內容包括：

- 安裝：服務帳號、venv 與鎖定依賴、可寫目錄權限（`storage/`、`LOG_DIR`、`BACKUP_WORK_DIR`）
- 環境變數檔與 systemd 服務（[`deploy/photobooth.service`](deploy/photobooth.service)），以及首次 admin 密碼
- 對外 HTTPS：nginx 反向代理或 ngrok 固定網域，`TRUSTED_PROXY_IPS` 的設定與實測方法
- 哪些設定只能用環境變數、哪些在後台「安全 → 防護參數」與「系統 → 維運參數」即時調整
- 被擋在後台外的救援（`python -m app.settings_cli reset-access` 或 `ssh -L` 通道）
- 備份（每份 `.pbbak` 配一個 `.pbkey`）、還原、升級、健康檢查與監控
- Windows 服務範本（[`deploy/start-service.ps1`](deploy/start-service.ps1)）

`start.sh`／`start.bat` 是給試用與開發的互動式啟動方式（監聽 `0.0.0.0`），不要直接當正式服務。

### 正式部署檢查
- 對外服務必須使用 HTTPS；設定 `PRODUCTION_MODE=true`、`SECURE_COOKIES=true` 和實際的 HTTPS `PUBLIC_BASE_URL`。啟動檢查不能取代外部 TLS／連通性驗證；不可在明文 HTTP 上登入管理後台。
- 若經反向代理，依下方來源 IP 說明設定 `TRUSTED_PROXY_IPS`；代理須在 `X-Forwarded-For` 覆寫或附加客人的真實 IP，並停用 Uvicorn proxy headers。
- 啟動程式使用 `backend/requirements.lock.txt` 鎖定的套件。升級依賴時先更新鎖檔並通過 CI，再部署同一組鎖定版本。
- 將服務交由 OS service manager / process supervisor 常駐並自動重啟；將 stdout/stderr 收集至受控、有輪替與容量限制的日誌系統。部署監控應輪詢 `/health/live` 和 `/health/ready`，並對非 200 與磁碟空間告警。
- 定期備份整個 `backend/storage/`（後台「系統 → 備份與還原」或 CLI，見下節），並在正式使用前演練還原；完整備份含帳號雜湊、LINE/ngrok 憑證及照片，應儲存在 repository 外的受限或加密位置。加密備份的 `.pbkey` 金鑰檔須與備份檔分開保存。
- 目前不會自動清除照片；上線前應制定保留期限與人工清理流程，並監控 `storage/` 所在磁碟空間。
- 在使用客戶自拍或公開相簿 前，營運方應提供拍攝目的、公開範圍、保存期限、刪除方式及聯絡窗口的清楚告知；不要假設瀏覽器端防另存能阻止用戶保存已收到的影像。
- 正式部署前執行回歸測試：`cd backend && ../.venv/bin/python -m pytest -q tests`（開發環境依賴見 `backend/requirements-dev.lock.txt`）。
- 瀏覽器測試（選用）：在開發用的虛擬環境安裝 `backend/requirements-e2e.lock.txt` 並執行 `python -m playwright install chromium`，再於 `backend/` 執行 `python -m pytest -q e2e`。測試使用暫存資料夾，不會動到現有照片。
- 完整步驟見 [`deploy/README.md`](deploy/README.md)。不可使用多個 Uvicorn worker；狀態不會跨程序共享。

### 備份與還原

請先停止服務，於 repository 根目錄執行；備份路徑必須在 `backend/storage/` 以外，且應放在受限或加密磁碟：

```bash
cd backend
python -m app.backup create /secure/backups/photobooth-2026-12-01.zip
```

還原前同樣先停止服務。還原會先完整驗證檔案清單與 SHA-256，拒絕不安全路徑，並將目前 storage 保留為 `backend/.storage-pre-restore-*` 以供回復：

```bash
cd backend
python -m app.backup restore /secure/backups/photobooth-2026-12-01.zip
```

確認服務與資料正常後，再依組織的備份政策安全清理舊 storage。備份不包含可重建的縮圖快取。

#### 後台建立並下載加密備份

最高管理者（`admin`）可在後台「系統 → 備份與還原」重新輸入密碼後建立備份。服務不需停止，也不需要事先設定任何金鑰。

1. 每份備份都會產生一把**新的專屬金鑰**。完成後畫面出現兩個按鈕：**① 下載金鑰檔**（`.pbkey`）與 **② 下載備份檔**（`.pbbak`），兩者檔名開頭相同。
2. 伺服器**不保存金鑰**：金鑰只在記憶體中，30 分鐘逾時、按「完成並刪除」或建立下一份備份時即清除。
3. 還原時兩個檔案缺一不可，而且必須是同一組；拿別份備份的金鑰檔會被拒絕。

- 備份以 AES-256-GCM 分段加密（每個檔案以 HKDF 衍生獨立金鑰，分段序號與「最後一段」標記都納入驗證）。檔案的任何位元被修改、被截斷、或解開後重新壓縮，還原時都會被拒絕。ZIP 直接串流進加密器，伺服器上不會留下明文備份。
- 可選擇是否包含**高敏感資料**（`accounts.json` 帳號密碼雜湊、`line_config.json`、`ngrok_config.json`、`ngrok_traffic_policy.yml`、`cloudflare_tunnel.json`），預設不包含。不包含時，還原會沿用伺服器目前的帳號與憑證。
- 備份檔建立在 `BACKUP_WORK_DIR`（預設 `backend/backup_work/`，必須在 storage 之外），備份檔與金鑰檔在畫面顯示的期限（30 分鐘）內都可以重複下載，下載中斷不必重做；每次下載備份檔結束後重新計算期限，下載途中不會被清除。兩個檔案都存好後可按「完成並刪除」，否則到期自動刪除。同時只能有一個備份在建立中。
- 開始前會先檢查磁碟空間（不足時顯示需要與剩餘的容量），以及檔案數量是否超過一份備份的上限（驗證清單 32 MiB，約十幾萬個檔案）。
- 建立中會顯示進度條，可按「取消備份」停止；取消後檔案與金鑰立即清除。
- 建立期間若在後台執行會改動資料的操作（上傳／刪除照片、儲存設定、重置、改密碼、還原上傳等），伺服器會先回 409 並在畫面上提醒；按確認後才執行，操作成功就停止並刪除這份備份；權限、密碼或內容有誤而沒有執行時，備份繼續。重置、清空照片與上傳還原在檢查通過後、開始之前就會先停止備份。只有 `admin` 能這樣停止備份，其他帳號要等備份完成。查詢狀態、ngrok 啟停、開啟資料夾與刪除還原前資料不受影響。
- 客人的自拍合成與相機放入的照片不會被擋下：每個檔案以單次讀取同時寫入與計算 SHA-256，各檔案內容一致；備份途中新增的照片可能不在備份內。
- **金鑰檔遺失就無法還原那份備份**。請將金鑰檔與備份檔分開保存（例如金鑰放密碼管理器、備份放雲端硬碟）；兩個檔案在一起，拿到的人就能解開備份。一把金鑰外流只影響它那一份備份。
- 先前版本以伺服器金鑰建立的備份，用當時下載的金鑰檔即可還原（格式相同）。
- 命令列也可建立或還原加密備份；`--encrypt` 會把專屬金鑰寫成 `.pbkey`（預設與備份同名、同資料夾，請之後移到別處；已存在時拒絕覆蓋）。還原會自動辨識加密檔（後台還原見下節）：

  ```bash
  python -m app.backup create /secure/backups/photobooth.pbbak --encrypt [--exclude-sensitive] [--key-out /other/place/photobooth.pbkey]
  python -m app.backup restore /secure/backups/photobooth.pbbak --key /other/place/photobooth.pbkey
  ```

#### 後台上傳還原

最高管理者可在後台「系統 → 備份與還原」選擇 `.pbbak` 與同一組的 `.pbkey`，服務不需停止：

1. **上傳**：瀏覽器把檔案串流到伺服器的 `BACKUP_WORK_DIR/restore/`（在 storage 之外），上限 `BACKUP_RESTORE_MAX_UPLOAD_BYTES`（預設 50 GiB）。只接受加密備份，未加密的 ZIP 會被拒絕。接著送出金鑰檔（只保存在記憶體）。
   **時限**：從開始上傳起，必須在 `BACKUP_RESTORE_WINDOW_SECONDS`（預設 60 分鐘）內上傳完備份檔**並**送出同一組的金鑰檔；上傳途中逾時會中止（408），等待金鑰時逾時則由每分鐘執行的背景工作刪除上傳檔，不必等管理員開啟後台。逾時後需重新上傳兩個檔案。
2. **驗證**：伺服器完整解密並檢查清單，顯示建立時間、照片數、大小、是否含帳號與憑證。被修改、截斷、重新壓縮的檔案在這一步就會被拒絕，storage 不會被動到。金鑰檔與備份不是同一組時，已上傳的備份會保留，可改選正確的金鑰檔重試。
3. **確認**：重新輸入密碼後開始還原。網站進入維護模式（其他請求回 503，頁面顯示維護中並自動重新整理），中斷 WebSocket、等待進行中的請求、停止 Watchdog，再完整解密、逐檔驗證 SHA-256 後替換 storage。
4. **完成**：重新載入取件碼、Gallery／公告／自拍／模板快取、浮水印快取、帳號與 LINE 設定，重新啟動 Watchdog，所有人需重新登入。失敗時 storage 維持原狀。

- 備份不含高敏感資料時，還原會沿用目前的帳號密碼、LINE、ngrok 與 Cloudflare Tunnel 設定；含的話會換成備份中的版本，需用備份當時的密碼登入。執行中的 ngrok 隧道不會中斷：還原後的 Traffic Policy 會立即套用，網域或 Token 改變則需重新啟動隧道；執行中的 Cloudflare Tunnel 設定改變時同樣提示重新啟動。若備份中的存取限制（IP 白名單、信任來源、CORS）會擋住正在執行還原的連線，會保留還原前的存取限制並在結果中提示。日誌、操作紀錄與初始密碼檔在 storage 外，不進備份。
- 原 storage 保留為 `backend/.storage-pre-restore-*`，**不會自動刪除**；可在同一頁按「刪除」並在確認視窗輸入密碼後手動永久刪除，也可在系統重置的確認視窗勾選一起刪除。
- Windows 上若 storage 內仍有開啟中的檔案導致整個目錄無法改名，會重試數次後改為逐項搬移；任一項搬移失敗即全部復原。
- 需要的磁碟空間約為備份大小的三倍（上傳檔、解密暫存、解壓後的資料）；上傳前先檢查。驗證後畫面會顯示還需要多少、目前剩下多少，不足時不能確認，也不會進入維護模式；清出空間後可直接繼續，不必重新上傳。
- 驗證完成後 30 分鐘內要確認還原。等待金鑰或等待確認逾時被刪除時，頁面會說明是哪個檔案、差哪一步。
- 備份、還原與重置一次只能執行一個。進入維護模式後最多等 15 秒讓進行中的操作結束；等不到就取消還原、恢復網站，並保留已驗證的備份讓你再試。

### 系統日誌

服務的日誌除了照常輸出到終端機（systemd 下進 journald），也會寫一份到 `backend/logs/photobooth.log`（`LOG_DIR`），超過 `LOG_FILE_MAX_BYTES`（預設 2 MiB）自動輪替，保留 `LOG_FILE_BACKUP_COUNT`（預設 5）份舊檔，總量上限約 12 MiB。

- `admin` 可在後台「系統 → 系統日誌」依等級、關鍵字篩選，往回載入更早的紀錄、每 5 秒自動更新，並以目前的條件下載成 `.log` 檔。
- 寫入日誌檔前就會遮蔽密碼、Token、Cookie、`Authorization`、LINE／ngrok 憑證（環境變數與後台儲存的值）和網址中的取件碼（`/download/…`、`/api/photo/…`）；讀取時會再遮蔽一次。IP 位址預設顯示為 `203.0.x.x`，可取消勾選「遮蔽 IP」查看完整位址。終端機／journald 的輸出也套用同一套遮蔽，並遮蔽 LINE 使用者 ID；更新前已寫進 journald 的內容不會變動。
- 下載日誌會以 WARNING 記錄是誰下載的；後台讀取日誌本身的請求不寫入日誌檔，避免自動更新洗版。
- 日誌檔在 storage 以外，不會被備份，也不會被系統重置清除。目錄無法寫入時服務照常啟動，後台會顯示原因；也可用 `LOG_FILE_ENABLED=false` 關閉，只留 journald／主控台輸出。

### 後台操作紀錄

`admin` 可在後台「安全 → 操作紀錄」查看誰、何時、從哪個 IP 做了哪些後台操作，可依帳號、結果（成功／被拒絕／失敗）與關鍵字篩選，往回載入更早的紀錄，並下載成 CSV（Excel 可直接開啟）。

- 記錄：登入（成功、密碼錯誤、被暫停，含輸入的帳號）、登出、所有會改變設定或資料的後台操作，以及下載備份檔、備份金鑰、系統日誌與操作紀錄本身。一般瀏覽不記錄；ngrok 防護規則的「檢查」不記錄。
- 已登入帳號被權限、CSRF 或 IP 白名單擋下也會記錄成「被拒絕」；未登入的請求不記錄（交給系統日誌與掃描偵測）。
- 不記錄送出的內容（密碼、Token 不會出現在紀錄裡），只記操作名稱、網址中的參數（例如被刪除的帳號、照片檔名）與少數補充說明（例如系統參數改了哪些項目）。
- 紀錄檔是 `LOG_DIR/audit.log`（每行一筆 JSON），在 storage 以外：不會被備份、還原或系統重置清除，所以重置與還原本身也留得下紀錄。超過 `AUDIT_LOG_MAX_BYTES`（預設 2 MiB）輪替，保留 `AUDIT_LOG_BACKUP_COUNT`（預設 9）份舊檔，總量上限約 20 MiB。

### 管理 API 的 CSRF 防護

瀏覽器已自動取得 token。其他 API 客戶端須維持 Cookie，先 `GET /api/auth/csrf`，以回傳的 `token` 作為 `X-CSRF-Token` 發送登入 `POST /api/auth/login`；登入後再取得一次 token，後續管理端 POST／PUT／PATCH／DELETE 和登出皆須攜帶。沒有 Origin 的非瀏覽器客戶端同樣需要 token；有 Origin 時也必須符合允許來源。請勿在 URL 或日誌記錄 token。

### 上傳請求限制

HTTP request body 預設上限為 1 MiB；網站圖示為單檔 1 MiB、照片/底圖為單檔 50 MiB、模板 20 MiB、字型每檔 20 MiB 且每批最多 5 個，客戶合成單張自拍 12 MiB、每個模板最多 12 張；後台還原上傳的備份檔上限為 `BACKUP_RESTORE_MAX_UPLOAD_BYTES`（預設 50 GiB），金鑰檔 4 KiB。多檔端點另受整體 request body 上限約束；若部署在反向代理後，代理也應設定相同或更小的 request body 限制。磁碟空間低於 `MIN_FREE_STORAGE_BYTES`（預設 100 MiB）時 `/health/ready` 回 503；可依設備容量調整。

### 掃描探測限制

同一來源在滑動視窗內達到門檻後，會暫時封鎖所有 HTTP 請求並回傳 429 和 `Retry-After`；用瀏覽器開啟時顯示說明頁與剩餘時間。敏感路徑（預設 5 次）與不存在的網址（未匹配路由的 404，預設 30 次）分開計數，後者可能只是客人打錯字。瀏覽器與手機自動索取的圖示、`manifest.json` 等檔案不計入。已登入後台的人不計數，也不受同一個 IP 的封鎖影響。敏感路徑在封鎖前回傳 404；有效路由本身回傳的 404、已掛載靜態目錄及 `/.well-known` 不計入一般 404 探測。巢狀敏感比對預設只針對路徑結尾 `/.env`、`/.git/config`、`/.git/head`，並排除已匹配路由、已掛載靜態目錄與 `/.well-known`；不會偵測所有巢狀變體。WebSocket 連線不受此 HTTP middleware 影響。封鎖依 IP 計算，共用 IP 的使用者可能一併受影響；狀態僅保留於單一程序記憶體，重啟後清除，多 worker 不共用。

此 middleware 套用於所有 HTTP 請求，不只 API：包括首頁、`/app`、`/login`、`/admin`、`/download/{code}`、API 與靜態檔案。來源 IP 達封鎖門檻後，其後所有 HTTP 請求（即使是有效頁面或 API）都會收到 429；這是掃描探測的暫時封鎖，不取代各路由本身的登入、取件碼、CSRF 或速率限制。它不處理 WebSocket，WebSocket 仍由獨立的來源、Origin 與 Session 檢查保護。自訂 `SCAN_SENSITIVE_PATHS` 時避免將有效路由列入，因直接命中敏感清單會在路由處理前回傳 404。

| 環境變數 | 預設 | 說明 |
|---|---:|---|
| `SCAN_DETECT_WINDOW_SECONDS` | `60` | 滑動視窗秒數，必須大於 0（後台可調） |
| `SCAN_BLOCK_THRESHOLD` | `5` | 視窗內碰到敏感路徑達此次數即封鎖，必須大於 0（後台可調） |
| `SCAN_NOT_FOUND_THRESHOLD` | `30` | 視窗內開啟不存在的網址達此次數即封鎖，必須大於 0（後台可調） |
| `SCAN_BLOCK_DURATION_SECONDS` | `300` | 封鎖秒數，必須大於 0（後台可調） |
| `SCAN_SENSITIVE_PATHS` | 見 `backend/app/config.py` | 逗號分隔的敏感路徑；一般項目同時比對自身與子路徑，結尾 `*` 則比對字首。設定為空只停用直接清單比對，不影響巢狀後綴或未匹配路由的 404 計數（後台可調） |
| `SCAN_NESTED_SENSITIVE_SUFFIXES` | `/.env,/.git/config,/.git/head` | 巢狀敏感路徑結尾，逗號分隔；設定為空可停用此比對，不影響其他偵測（後台可調） |

來源 IP 採用既有 `TRUSTED_PROXY_IPS` 規則：只有直接連線來自可信代理時才讀取 `X-Forwarded-For`，並從**右邊**往左取第一個不是可信代理的位址（最左邊的值客人可以自己填，不採用）。啟動腳本及手動 Uvicorn 命令使用 `--no-proxy-headers`，避免 Uvicorn 先改寫 `request.client`；其他部署方式也必須停用上游對 ASGI client 的改寫，並只將確定可信的直接代理 IP 加入 `TRUSTED_PROXY_IPS`。代理覆寫或附加客人 IP 都可以，但不能原樣轉送客人送來的值，否則 IP 可被偽造；多層代理須把每一層都列入 `TRUSTED_PROXY_IPS`，否則所有客人會共用內層代理的 IP。

`--no-proxy-headers` 也會停用 Uvicorn 對 `X-Forwarded-Proto` 的處理：TLS 由代理終止時，應確認代理正確處理應用程式的絕對 URL／轉址（例如必要時改寫 `Location`），並設定 `SECURE_COOKIES=true`。觸發封鎖時僅記錄一次來源識別碼、路徑和封鎖時間；到期狀態由定期清理任務移除。

## 核心功能

### 已完成
- [x] 管理員登入 / 登出 / Session 管理（5 次失敗鎖定 10 分鐘）
- [x] 帳號管理（新增 / 刪除 / 改密碼，密碼最短 12 字元；改密碼使用頁內 Modal + 密碼遮罩 + 確認欄位，不使用明碼 `prompt()`）
- [x] 首頁底圖上傳 / 刪除（自動輸出 JPEG + WebP 雙格式）
- [x] 管理員上傳 / 移除網站圖示（PNG 或 ICO，最大 1 MB；iPhone 主畫面圖示自動產生；未設定時 `/favicon.ico` 回傳 204）
- [x] 首頁文字客製化（主標題 / 副標題 / 中段文字 / 字型）
- [x] 首頁聖誕雪花特效：隨機飄落、停留約 3 分鐘底部積雪到上限（視窗高約 5%，最高 44px）；不攔截點擊、離開畫面或分頁隱藏時暫停、「減少動態」時只顯示靜態積雪。後台「網站 → 首頁內容」的「首頁文字」可選自動（12/1～1/6）／一律開啟／關閉
  - 堆雪人彩蛋：按住積雪左右拖動會滾出雪球（吃掉經過的積雪，半徑最多約視窗高 5%），雪球不是正圓、滾動時跟著轉。把小雪球拿到大雪球上方放開，會受重力掉下去，正好落在頂上才疊上去（帶一點下沉回彈），擦到邊或太大就從旁邊滑落；疊兩到三顆就融成一個雪人（仿 Claude 的雪人彩蛋：同色扁平雪層、柔軟相連的輪廓、平底、灰色小眼睛、由粗到細的胡蘿蔔鼻子、灰色 Y 字樹枝手；落定後手從身體裡伸出、眼睛彈出、鼻子伸長，電腦版眼睛和鼻子會跟著滑鼠轉）。只有按在積雪或雪球上才會攔下手勢，按鈕與其他區域照常點擊、捲動；雪人只存在這次瀏覽，沒有教學提示
- [x] 自訂字型上傳（TTF / OTF / WOFF / WOFF2，最大 20 MB，**支援多選批次上傳**，可在字型選單選用）
- [x] 相機照片自動監聽（Watchdog）
- [x] WebSocket 即時推播到管理後台（連線管理使用 set，斷線移除 O(1)）
- [x] 取件碼自動指派（6 碼，去除易混淆字元 0/O/1/I）
- [x] 照片取件頁面（`/download/{code}`）
- [x] 網頁取件（`/pickup`）：不經 LINE，直接在網頁輸入取件碼領取照片；首頁有入口
- [x] 縮圖快取系統（480px WebP，`storage/thumbs/`，新照片預先生成、缺少時按需生成；以 `FileResponse` 串流回傳；刪除/清除照片時同步移除管理端與公開縮圖兩份快取）
- [x] LINE BOT 整合（Webhook / 輸入取件碼查詢）
- [x] ngrok 外網連線（API + 管理 UI）
- [x] Cloudflare Tunnel 對外發布（快速／具名通道、後台下載 cloudflared、真實客人 IP）
- [x] 系統一鍵重置（僅 `admin`；清除所有照片與縮圖、取件碼、底圖、首頁文字、公告、Gallery／自拍設定與模板、自訂字型、網站圖示、LINE、ngrok 與 Cloudflare Tunnel 設定；帳號不受影響）
- [x] 後台加密備份（僅 `admin`；每份備份配一把專屬 `.pbkey` 金鑰，伺服器不保存金鑰）與上傳還原（維護模式、完整解密驗證、保留還原前資料），詳見[備份與還原](#備份與還原)
- [x] 管理後台「開啟資料夾」快速開啟 incoming 目錄（跨平台；僅本機存取可用，ngrok 等遠端連線自動隱藏按鈕並由後端 403 雙重封鎖）
- [x] 管理後台為左側選單 + 總覽頁，功能分 5 組（活動現場 / 網站 / 連線 / 安全 / 系統）
- [x] 活動統計頁：每日拍攝張數、取件率、自拍與版型使用次數（從更新後開始累計；`admin` 可歸零）
- [x] 總覽在儲存空間不足前先提醒（預設剩 2 GiB，可在「維運參數」調整）
- [x] 首頁公開相簿可點照片放大（仍是有浮水印的縮圖），照片從縮圖的位置連續放大、關閉時縮回去；每 60 秒更新、分批載入
- [x] 後台照片可看大圖（取件碼、拍攝時間、下載原檔）、多選刪除；電腦可把照片拖進頁面上傳
- [x] 模板可設定是否顯示給客人並調整順序；編輯器支援觸控多選、復原與重做（電腦可用 Ctrl／⌘+Z）
- [x] 登入頁：顯示密碼、深色模式、說明登入失敗與被登出的原因，登入後回到原本的後台頁面
- [x] 公開相簿可逐張設為不公開（照片與取件不受影響）
- [x] 自拍頁可只重拍其中一張、顯示隱私告知；共用平板用 `/app?kiosk=1` 開啟時，閒置會自動回到開始畫面
- [x] 管理後台深/淺色模式切換（CSS variables + `data-theme`，偏好存 `localStorage`）
- [x] 管理後台多語系（正體中文 / 英文，`data-i18n` 屬性 + `TRANSLATIONS` 物件，偏好存 `localStorage`）
- [x] **全頁面多語系擴展**（login / index / download 全部支援 zh-TW / en；自動偵測 `navigator.language`，`zh` 開頭→繁中，其餘→英文；`localStorage('pb-lang')` 跨頁持久化，admin.html 手動切換後其他頁面跟隨）
- [x] login.html / download.html UI 改版（移除 Tailwind CDN；統一 frame-corner / vertical-label 視覺語言）
- [x] 公開相簿（首頁向下捲動切換；scroll-snap 兩區塊設計）
- [x] 公開相簿 縮圖保護（Canvas + 浮水印 + 480px 低解析度；前端攔截只降低一般另存便利，不能阻止使用者擷取已傳至瀏覽器的資料）
- [x] 取件頁下載流程（`<img>` 顯示縮圖，fetch 下載原圖；**下載按鈕優先使用 Web Share API**，iOS 15+ / Android 86+ 可直接分享或存入相簿；不支援時使用 blob URL 下載）
- [x] 取件頁下載進度條（`ReadableStream` 逐塊讀取；有 `Content-Length` 顯示 0–100% 進度條；無則顯示 shimmer 動畫 + 已接收 bytes；完成後自動淡出；**Web Share API 僅在觸控設備觸發**，桌機直接下載不跳分享視窗）
- [x] 取件頁照片顯示修正（`<img>` + WebP/JPEG 自動切換 + ngrok 攔截繞過）：`<img>` 取代 canvas + blob URL；`/api/photo/{code}/thumb` 依 `Accept` header 自動回 WebP 或 JPEG；預覽圖改用 `fetch()` 載入並帶 `ngrok-skip-browser-warning: 1` header（ngrok free tier 對子資源也可能回 HTML 警告頁），下載按鈕同步修正；`-webkit-touch-callout: none` 阻止 iOS 長按儲存
- [x] 公開縮圖浮水印（Server-side Pillow 斜向重複浮水印；快取以 MD5 hash 命名，避免中文檔名相容問題）
- [x] Gallery 相片動畫（相片載入後 stagger 淡入 + scale 放大進場；hover 輕微浮起；gallery header 滑入動畫）
- [x] **Gallery 管理後台控制**（管理員可開啟/關閉 Gallery 區塊；可自訂浮水印文字最多 40 字元；浮水印變更後伺服器自動清除公開縮圖快取，前端以 `?v={wm_version}` query 參數同步使瀏覽器快取失效）
- [x] 並發刪除防護（`list_incoming` / `get_gallery_list` 的 `stat()` 逐項 try/except，避免並發刪除導致 500）
- [x] **管理員網頁上傳照片**（管理後台照片 tab 新增「上傳照片」按鈕；支援多選 JPG / PNG / WebP，最大 50 MB；自動產生安全檔名（timestamp + 清除特殊字元）並立即指派取件碼；上傳完成後即時插入照片卡片並廣播 WebSocket，`prependIncomingCard` 加冪等防護避免 Watchdog 重複廣播造成雙卡片）
- [x] **全域佇列上傳 + 右下角懸浮進度視窗**（前端全域 `_uploadQueue` + `_drainUploadQueue` 最多 2 線程並發消化；第一次點擊立即啟動 2 個 worker，第二次點擊（有上傳進行中）只追加到同一佇列等待，不再開啟新的 pool；後端單檔端點讓每個請求有獨立 `onUploadProgress` 回調；右下角懸浮面板逐檔顯示即時進度條、完成打勾（綠）/ 失敗顯示重傳按鈕（紅色循環箭頭，hover 旋轉）；**有失敗未處理時不自動關閉**（`data-upload-failed` 屬性標記，重傳後清除）；全部成功或取消後 3 秒自動收起；點 ✕ 有上傳進行中時跳出確認提示，確認後清空佇列並透過 `AbortController` 中止所有進行中請求）
- [x] 取件頁面模板快取（`download.html` 改用 `get_html()` 記憶體快取，不再逐次讀磁碟）
- [x] 浮水印字型備援強化（`_wm_font()` 新增 `msyh.ttc` / `simsun.ttc`，確保無日文語言包環境仍可渲染中文）
- [x] 浮水印字型支援 Linux 繁體中文（字型候選清單移至 `config.py` 的 `WM_FONT_CANDIDATES`，新增 Noto Sans CJK / WenQuanYi / Droid Fallback 與 `fc-match :lang=zh-tw` 動態備援；`_wm_font()` 加 `lru_cache`）
- [x] 浮水印字型變更自動清除公開縮圖快取（啟動時比對 `storage/thumbs/wm_font.marker`；`wm_version` 改含字型路徑，瀏覽器快取同步失效；修正安裝 CJK 字型後重存相同文字仍顯示方塊的問題）
- [x] IP 速率限制記憶體清理（`_session_cleanup_task` 每小時一併清理取件、版型、登入與自拍的孤兒鍵）
- [x] 登入以 Axios `application/json` POST 提交；表單不使用原生 `method` / `action`
- [x] CSP header 全面強化（補齊 `default-src`、`script-src`、`style-src`、`font-src`、`img-src`、`connect-src`、`form-action`，消除 ZAP 的 4 個 Medium CSP 警告）
- [x] Axios 由本服務提供（固定版本 1.22.0，隨頁面送出），登入與後台不依賴外部 CDN
- [x] 密碼雜湊比較改用 `hmac.compare_digest()`（消除 timing side channel，CWE-697）
- [x] `delete_bg` / `delete_font` 消除 TOCTOU 競態（先 exists() 再 unlink() 改為直接 unlink() + 捕捉 FileNotFoundError，CWE-367）
- [x] LINE API 呼叫設定 10 秒 timeout（防止 LINE 服務無回應時 worker 永久掛起）
- [x] **ZAP 弱點掃描全面修補**（ZAP by Checkmarx，2026-06-04 掃描結果）
  - **CSP `style-src 'unsafe-inline'` 最小化**（Medium/High）：這是 2026-06-04 原始掃描的修補記錄，當時涵蓋 4 個模板與 111 個 `style=""` inline attribute；`index.html` 移除 Tailwind Play CDN，公開頁面改用 nonce。後續新增的 `/app` 也使用公開頁面的 nonce CSP（且僅該路徑允許同源相機）；目前共有 6 個 HTML 頁面模板。`/admin` 路徑保留 `'unsafe-inline'`（Tailwind Play CDN 動態注入 `<style>` 的必要條件，頁面仍要求管理員 Session）。**此例外已移除**：`admin.html` 現在不載入 Tailwind CDN，全站皆無 `unsafe-inline`
  - **SRI 缺失修補**（Medium/High）：Tailwind Play CDN 為動態 JIT CDN，回應內容不固定無法計算 SRI hash；從 `index.html` 移除解決根本問題
  - **CSRF 防護**：登入及管理端狀態變更須提供與 Cookie 綁定的 CSRF token；有 Origin 時也會驗證。login form 由 axios 提交，不使用原生 `method`／`action`
  - **跨域 JS 來源消除**（Low/Medium）：`index.html` 移除 Tailwind CDN 後，公開頁面不再載入外部 JS（當時 admin.html 保留 Tailwind CDN，之後已移除）
- [x] **admin.html 互動功能回歸修復**（ZAP 修補後遺症）：ZAP 修補將 `style="display:none"` 移至 CSS 規則後，JS 中 `element.style.display = ''` 無法再顯示元素（空字串只清除 inline style，CSS 規則仍生效）；修復：`#gallerySettingsMsg` 的顯示改為 `style.display = 'inline'`；`showUploadPanel()` 的可見性判斷改用 `getComputedStyle(panel).display === 'none'`，且改為 `style.display = 'block'`
- [x] 後台操作防呆：刪除類視窗預設停在「取消」並寫明張數與後果；設定讀取失敗時顯示「重試」，讀到之前不能儲存；文字超過上限時說明超過幾個字；錯誤訊息保留到手動關閉或重做同一個操作
- [x] 後台「上一頁」回到剛才的頁面（有未儲存的變更會先詢問），視窗開著時只關閉視窗；上傳中關閉分頁會提醒
- [x] 照片、首頁底圖與網站圖示共用右下角的上傳進度；其他管理員刪除照片時畫面同步更新

## 工作流程

```
1. 照片進入 storage/incoming/（相機放入、後台上傳或客人自拍；先寫暫存檔再改名也可以）
   相機放入的檔案會立刻改成不重複的檔名（毫秒時間戳＋原檔名），相機編號重來也不會蓋掉舊照片
   HEIC、RAW、影片等不能使用的檔案會列在後台總覽並說明原因
2. 指派 6 碼取件碼，並通知管理後台一次
3. 管理後台即時顯示新照片 + 取件碼（斷線時會提示，恢復後自動補上）
4. 客人在 /pickup 網頁或 LINE BOT 輸入取件碼，取得 /download/{code} 頁面下載照片
```

## API 端點

### 系統
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api` | 服務狀態與版本 |
| GET | `/health/live` | 存活檢查（還原維護模式期間仍回 200）|
| GET | `/health/ready` | 就緒檢查：storage 可寫、剩餘空間 ≥ `MIN_FREE_STORAGE_BYTES`、Watchdog 與背景工作；任一失敗回 503 |
| GET | `/` | 首頁 |
| GET | `/favicon.ico` | 公開網站圖示；尚未上傳時回傳 204 |
| GET | `/admin` | 管理後台（需登入）|
| GET | `/login` | 登入頁面 |
| POST | `/api/admin/reset` | 系統一鍵重置（僅最高管理者 `admin`，需密碼）；`delete_previous` 可列出要一起刪除的還原前保留資料；回傳 `ok`、`failed`、逐項結果 `details` 與仍保留的 `remaining_previous` |
| GET/PUT | `/api/admin/system-settings` | 取得 / 更新系統參數與存取限制（僅 `admin`；存取限制需密碼）|
| GET | `/api/admin/diagnostics` | 效能診斷（僅最高管理者 `admin`）|
| GET | `/api/admin/logs` | 系統日誌（僅 `admin`；`level`、`q`、`hide_ips`、`limit`，往回翻頁用回傳的 `cursor`）|
| GET | `/api/admin/logs/download` | 下載系統日誌（僅 `admin`；篩選參數同上）|
| GET | `/api/admin/audit-log` | 後台操作紀錄（僅 `admin`；`actor`、`result`（`ok`／`denied`／`failed`）、`q`、`limit`，往回翻頁用回傳的 `next_before_id` 當 `before_id`）|
| GET | `/api/admin/audit-log/download` | 下載操作紀錄 CSV（僅 `admin`；篩選參數同上）|

### 備份與還原（僅最高管理者 `admin`）
所有端點皆需 `admin` 的 Session，狀態變更另需 CSRF token 與 Origin 驗證；建立備份、確認還原及刪除還原前資料須在 body 重新輸入密碼。

備份建立中，其他會改動資料的管理端 POST／PUT／PATCH／DELETE 會回 `409`（`{"backup_running": true}`）；帶 `X-Backup-Cancel-Confirm: 1` 重送即表示確認，伺服器執行成功後停止備份（被拒絕時備份繼續）。`admin` 以外的帳號一律回 409、不能停止備份，且沒有 `backup_running`。備份、還原、重置同時執行時也回 `409`。未登入的請求不受此影響（照常回 401）。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/backup/status` | 目前使用者最近一次備份工作與下載期限 |
| POST | `/api/admin/backup` | 建立加密備份（`password`、`include_sensitive`）；同時只能有一個在建立中 |
| GET | `/api/admin/backup/{job_id}` | 查詢備份進度 |
| DELETE | `/api/admin/backup/{job_id}` | 取消建立中的備份，或刪除已建好的備份與金鑰 |
| GET | `/api/admin/backup/{job_id}/key` | 下載這份備份專屬的 `.pbkey` 金鑰檔（逾時前可重複下載）|
| GET | `/api/admin/backup/{job_id}/download` | 下載 `.pbbak` 備份檔（逾時前可重複下載）|
| GET | `/api/admin/restore/status` | 待還原備份（含期限與需要的空間 `space`）、逾時原因 `last_expired`、維護模式與上次還原結果（維護模式期間仍可存取）|
| POST | `/api/admin/restore/upload` | 以 raw body 串流上傳 `.pbbak`（檔名放在 `X-Backup-Filename`；上限 `BACKUP_RESTORE_MAX_UPLOAD_BYTES`；開始計算上傳時限）|
| DELETE | `/api/admin/restore/upload` | 取消待還原的備份 |
| POST | `/api/admin/restore/{id}/key` | 送出 `.pbkey` 內容（`content`）並開始背景解密驗證；須在上傳時限內，配錯時保留上傳檔可在時限內重試 |
| POST | `/api/admin/restore/{id}/confirm` | 重新輸入密碼後進入維護模式還原 |
| GET | `/api/admin/restore/previous` | 列出 `.storage-pre-restore-*` 保留資料 |
| POST | `/api/admin/restore/previous/{name}/delete` | 重新輸入密碼後永久刪除一份還原前資料 |

### 身份驗證
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/auth/csrf` | 取得綁定目前 Cookie 的 CSRF token，登入前及登入後需各取一次 |
| POST | `/api/auth/login` | 登入 |
| POST | `/api/auth/logout` | 登出 |
| GET | `/api/auth/me` | 取得目前登入帳號 |

### 帳號管理
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/accounts` | 帳號列表（含 `current` 目前登入者、`super_admin`）|
| POST | `/api/admin/accounts` | 新增子帳號（僅 `admin`；名稱 2 到 32 個字，只能使用中文、英文、數字、`_`、`-` 與 `.`）|
| PUT | `/api/admin/accounts/password` | 改密碼，帳號放在 body 的 `username`（僅本人；`admin` 可改任何人，否則 403）|
| DELETE | `/api/admin/accounts?username=` | 刪除帳號，舊規則建立的任何名稱都能刪（僅 `admin` 可刪，且 `admin` 本身不可刪）|

### 首頁底圖
| 方法 | 端點 | 說明 |
|------|------|------|
| POST | `/api/admin/upload-bg` | 上傳底圖（依照片方向轉正；處理完成後才替換舊圖）|
| DELETE | `/api/admin/bg` | 刪除底圖 |
| GET | `/api/admin/bg-status` | 底圖狀態（需登入） |

### 網站圖示
管理後台「網站 → 首頁外觀」可上傳、替換或移除網站圖示（PNG 或 ICO）。PNG 會轉成多尺寸 ICO，iPhone 索取的 `/apple-touch-icon*.png` 由同一個圖示產生。上傳檔案會驗證 ICO 內容，大小上限為 1 MiB；已設定的圖示透過公開 `/favicon.ico` 提供，移除後回傳 204。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/favicon.ico` | 取得網站圖示（公開；未設定時回傳 204）|
| GET | `/api/admin/favicon-status` | 網站圖示狀態（需登入）|
| POST | `/api/admin/favicon` | 上傳或替換圖示（PNG 或 ICO，最大 1 MiB；需管理員 Session、CSRF token 及 Origin 驗證）|
| DELETE | `/api/admin/favicon` | 移除網站圖示（需管理員 Session、CSRF token 及 Origin 驗證）|

### 首頁文字
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/index-text` | 取得首頁文字設定（公開）|
| POST | `/api/admin/index-text` | 儲存首頁文字設定（含 `snow_effect`: `auto`／`on`／`off`，省略時沿用原設定；主標題與副標題最多 30 字、中段文字最多 60 字，超過時回 400）|

### 系統公告
後台「網站 → 首頁內容」可啟用／停用首頁右上角公告，並編輯最多 800 字的 Markdown。公告預設停用；首頁只在開關啟用且內容非空時顯示。訪客關閉公告後，同一則不再顯示，內容更新後才會再出現。支援 CommonMark 與表格等擴充語法；渲染結果經 HTML allowlist 清理後才呈現。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/announcement` | 取得啟用狀態、清理後的 Markdown HTML 與 `version`（公開；內容改變時 `version` 才會變，客人關閉後同一則不再顯示）|
| GET | `/api/admin/announcement-settings` | 取得公告設定（需管理員 Session）|
| POST | `/api/admin/announcement-settings` | 儲存公告開關與 Markdown 文字（最多 800 字；需管理員 Session、CSRF token 及 Origin 驗證）|

### 自訂字型
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/fonts` | 取得已上傳字型列表（公開）|
| POST | `/api/admin/fonts` | 上傳字型（TTF / OTF / WOFF / WOFF2，最大 20 MB，支援多檔批次上傳）|
| DELETE | `/api/admin/fonts/{filename}` | 刪除字型 |

### 拍攝照片（incoming）
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/incoming` | 照片列表（含取件碼，新到舊分頁）。參數 `page`（預設 1，超出範圍回最後一頁）、`page_size`（預設 24，上限 200）、`q`（取件碼或檔名片段）；回傳 `photos`、`count`（符合數）、`total`（全部）、`page`、`pages` |
| POST | `/api/admin/upload-incoming` | 單一請求上傳一張照片（JPG / PNG / WebP，最大 50 MB，內容不是照片時回 400）；管理介面支援多選並逐檔送出 |
| GET | `/api/admin/incoming/thumb/{filename}` | 取得縮圖（480px；依 `Accept` 回傳 WebP 或 JPEG，有快取）|
| PUT | `/api/admin/incoming/{filename}/gallery` | 設定單張照片是否在首頁相簿公開（`{"hidden": true}`）；不影響取件 |
| GET | `/api/admin/incoming/{filename}/info` | 看大圖時的資料：轉正後的寬高、相機記錄的拍攝時間 `taken_at`（沒有則為 `null`）、檔案大小、收到時間 |
| DELETE | `/api/admin/incoming/{filename}` | 刪除單張 |
| POST | `/api/admin/incoming/delete` | 刪除選取的照片（`{"filenames": [...]}`，一次最多 500 張）；已經不在的照片會略過，回傳 `deleted`、`errors`、`count` |
| DELETE | `/api/admin/incoming` | 清除全部（需要密碼）|
| POST | `/api/admin/open-incoming-folder` | 以系統檔案總管開啟 incoming 資料夾（僅限本機，遠端回傳 403）|

### ngrok
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/ngrok/status` | 隧道狀態 |
| POST | `/api/admin/ngrok/token` | 儲存 Auth Token |
| POST | `/api/admin/ngrok/domain` | 儲存自訂網域（空字串＝清除，改用免費網域）|
| GET/PUT | `/api/admin/ngrok/traffic-policy` | 取得 / 儲存防護規則 YAML（僅 `admin`；儲存需密碼）|
| POST | `/api/admin/ngrok/traffic-policy/validate` | 檢查規則但不儲存（僅 `admin`）|
| DELETE | `/api/admin/ngrok/config` | 清除後台儲存的 Token 與網域（僅 admin；執行中回 409）|
| POST | `/api/admin/ngrok/start` | 啟動隧道 |
| POST | `/api/admin/ngrok/stop` | 停止隧道 |
| GET | `/api/ngrok-url` | 取得公開網址（公開；Cloudflare Tunnel 執行中時回傳它的網址）|

### Cloudflare Tunnel
| 方法 | 路徑 | 說明 |
|------|------|------|
| GET | `/api/admin/cloudflare/status` | 狀態、cloudflared 版本、公開網址、設定 |
| POST | `/api/admin/cloudflare/config` | 儲存模式、Token（空字串＝沿用）、公開網域（僅 admin）|
| DELETE | `/api/admin/cloudflare/config` | 清除後台儲存的設定（僅 admin；執行中回 409）|
| POST | `/api/admin/cloudflare/install` | 從官方 GitHub 下載 cloudflared 並驗證 SHA-256（僅 admin）|
| POST | `/api/admin/cloudflare/start` | 啟動（ngrok 執行中回 409）|
| POST | `/api/admin/cloudflare/stop` | 停止 |

### 外網連線狀態
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/tunnel/status` | ngrok 與 Cloudflare 共用的狀態：執行中、重試中、已中斷、網址、確認時間（後台每 30 秒查詢，不延長登入時間）|

### LINE BOT
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/line/config` | 取得設定、驗證結果 + Webhook URL |
| POST | `/api/admin/line/config` | 向 LINE 驗證後儲存；憑證無效不儲存，連不到 LINE 仍儲存並標示尚未驗證（僅 admin）|
| DELETE | `/api/admin/line/config` | 清除後台儲存的憑證（僅 admin）|
| POST | `/api/admin/line/verify` | 重新測試目前的憑證（僅 admin）|
| POST | `/api/line/webhook` | LINE Webhook 接收端 |

### 公開相簿
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/gallery` | 照片列表（公開，新的在前；`offset`、`limit` 分批，一批預設 60 張、最多 200 張；含 `enabled`、總張數 `count`、`wm_version`；每個 IP 的次數上限同 `PUBLIC_RATE_LIMIT`，另外計數）|
| GET | `/api/gallery/thumb/{filename}` | 公開縮圖（480px；依 `Accept` 回傳含浮水印的 WebP 或 JPEG，MD5 hash 快取；接受 `?v=` query 用於瀏覽器快取失效）|

### 公開相簿設定
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/gallery-settings` | 取得公開相簿設定（需登入）|
| POST | `/api/admin/gallery-settings` | 儲存公開相簿設定（`enabled`、`watermark_text`，最多 40 字）；浮水印變更時自動清除公開縮圖快取 |

### 活動統計與儲存空間
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/stats` | 每日張數、取件率、自拍與版型使用次數（需登入）|
| POST | `/api/admin/stats/reset` | 統計歸零，不影響照片（僅 `admin`）|
| GET | `/api/admin/storage-status` | 照片磁碟的剩餘空間與是否過低（需登入）|

### 自拍活動與模板（選用）
首頁固定顯示前往 `/app` 的自拍按鈕（原本的管理後台按鈕已改掉；後台請直接開 `/admin`）。未上傳模板、未開啟「自拍活動」時，其餘行為與原本相同。合成結果寫入 `incoming/`，沿用取件碼、Gallery 與縮圖機制。

完成合成後，`/app` 顯示取件碼、本機產生的 QR code 和取件連結，平板與電腦另外顯示成品；「再次拍攝」會重新載入可用版型，不會刪除已產生的照片。QR code 使用目前頁面的網址，跨裝置掃描時需使用掃描裝置可連線的 HTTPS 位址（例如 ngrok），不能使用 localhost。

- **重拍單張**：拍完後點任一張縮圖即可只重拍那一張；也可以全部重拍。
- **共用平板**：在平板開啟 `/app?kiosk=1`（後台「客戶自拍」頁可複製網址）。無人操作超過設定秒數（預設 60，可設 20–600）會清除畫面並回到開始，下一位看不到前一位的取件碼。客人用自己的手機開啟 `/app` 時不會自動返回。平板左上角有「中 / EN」按鈕，閒置後恢復預設語言。
- **隱私告知**：自拍頁會顯示告知文字，可在後台「客戶自拍」頁修改；留空時使用內建文字。內建文字沒有寫保存期限與聯絡窗口，請依活動實際情況填寫。公開相簿開啟時會自動加註照片會公開。
- **相簿照片**：比例與相片框不同時，客人可以先看到裁切範圍並拖曳調整；讀不出來或超過張數的照片會說明。
- **相機**：被拒絕時顯示 iPhone／Android 的開啟方式；不支援相機的瀏覽器仍可從相簿選照片。有多個鏡頭時可切換，後鏡頭的照片不左右翻轉。
- **找回照片**：客人自己的手機會記住最近一次取件碼，重新打開 `/app` 可查看上一張或清除紀錄；共用平板不記錄。拍到一半按返回會先提醒。
- **中途改版型**：客人已拍的照片會保留，並提示需要補拍或拿掉幾張；版型被刪除時可改選其他版型。
- **模板顯示與順序**：後台可關閉「顯示給客人」並用 ↑↓ 調整順序；關閉時正在用該模板拍照的客人仍可完成。舊模板與舊備份沒有這項設定時視為顯示。
- **尚未開放**：頁面每 30 秒確認一次，開放後自動進入。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET/POST | `/api/admin/selfie-settings` | 取得 / 儲存自拍活動開關、隱私告知（`privacy_notice`）與平板閒置秒數（`kiosk_idle_seconds`）（需登入）|
| GET | `/api/admin/templates` | 模板列表（需登入）|
| POST | `/api/admin/templates` | 上傳模板 PNG 並自動偵測透明槽位（`file`、選填 `name`；需登入）|
| PUT | `/api/admin/templates/{id}` | 編輯模板名稱、相片框與是否顯示給客人 `visible`（需登入）|
| PUT | `/api/admin/templates/order` | 調整模板順序（`{"template_ids": [...]}`，需列出全部模板；清單已改變時回 409；需登入）|
| POST | `/api/admin/templates/{id}/slots` | 微調槽位座標（需登入）|
| POST | `/api/admin/templates/replace-image` | 更換模板底圖、保留相片框（需登入）|
| DELETE | `/api/admin/templates/{id}` | 刪除模板（需登入）|
| GET | `/api/admin/templates/{id}/image` | 模板圖檔（需登入）|
| GET | `/app` | 客戶自拍頁（需 HTTPS 才能開啟相機；僅此路徑 `Permissions-Policy: camera=(self)`）|
| GET | `/api/v1/customer/templates` | 可用模板列表（活動關閉時 `enabled:false`）|
| GET | `/api/v1/customer/templates/{id}/image` | 模板圖檔（活動關閉時 403）|
| POST | `/api/v1/customer/composite` | `multipart/form-data`：`template_id` + `files`（照片數須等於槽位數，依槽位順序）；回傳 `code` 與 `download_url`。速率限制：`SELFIE_RATE_LIMIT`/分/IP |

左右對稱版型：若每一列恰好有 2 個槽位，上傳時會自動啟用「左右對稱」（`mirror_rows`），同一列的左右槽位使用同一張照片，客戶只需拍列數張（例如 4 列 8 槽 → 4 張）；後台可隨時勾選或取消。

LINE 交付沿用現有流程：客戶在 LINE 輸入取件碼取得 `/download/{code}` 連結。

### 照片取件
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/pickup` | 網頁取件：輸入取件碼的頁面 |
| POST | `/api/pickup` | 查詢取件碼（JSON `{"code": "..."}`，成功回傳 `download_url`；格式不符與查無照片一律 404 同一訊息）|
| GET | `/download/{code}` | 取件頁面（速率限制：`PUBLIC_RATE_LIMIT`/分/IP）|
| GET | `/api/photo/{code}` | 取得照片原檔（`?dl=1` 強制下載；`prefetch=1` 不計入取件統計；速率限制同上）|
| POST | `/api/photo/{code}/picked` | 客人按下載後計入取件統計，每張只算一次（速率限制同上）|
| GET | `/api/photo/{code}/thumb` | 取件頁預覽縮圖（480px，依 `Accept` 回傳 WebP 或 JPEG，無浮水印；速率限制同上；有快取）|

### 即時通訊
| 方法 | 端點 | 說明 |
|------|------|------|
| WS | `/ws/photos` | 新照片（`new_incoming`）、不能使用的檔案（`unsupported_incoming`）與照片已刪除（`photos_deleted`，含張數 `count`）的即時通知（需登入）|

## 環境變數

| 變數 | 預設值 | 說明 |
|------|--------|------|
| `SECURE_COOKIES` | `false` | 設為 `true` 時 Session Cookie 加上 `Secure` flag，透過 ngrok HTTPS 部署時必須啟用 |
| `PRODUCTION_MODE` | `false` | 啟用時要求 Secure cookie、HTTPS 公開網址及 `WEB_CONCURRENCY=1`；不驗證實際 TLS 配置或 CLI 指定的 worker 數量 |
| `ADMIN_ALLOWED_NETWORKS` | 空（停用） | 逗號分隔 IPv4／IPv6 位址或 CIDR；限制登入、管理 API／頁面、原圖及管理 WebSocket，來源依可信代理規則解析（後台可調） |
| `CSRF_TRUSTED_ORIGINS` | 空 | 額外允許的精確 HTTP(S) Origin，逗號分隔、不含路徑；公開網址與正在使用的 ngrok 網址亦受信任（後台可調） |
| `ENABLE_API_DOCS` | `false` | 設為 `true` 開放 `/api/docs`、`/api/redoc`、`/api/openapi.json` |
| `PORT` | `8000` | 伺服器監聽埠；`start.sh` / `start.bat` 與 ngrok 預設埠共用 |
| `PB_INITIAL_ADMIN_PASSWORD` | 空（隨機產生） | 首次建立 `admin` 帳號的初始密碼，至少 12 字元；未設定時產生隨機密碼並寫入 `PB_INITIAL_ADMIN_PASSWORD_FILE`（不寫進日誌） |
| `PB_INITIAL_ADMIN_PASSWORD_FILE` | `backend/logs/initial-admin-password.txt` | 隨機初始密碼的存放檔（權限 0600，不在 storage 內、不進備份）；admin 改密碼後自動刪除 |
| `CORS_ORIGINS` | 空（不允許跨來源） | 逗號分隔的允許來源，例如 `https://example.ngrok.io`（後台可調）；格式不完整或使用 `*` 時服務拒絕啟動 |
| `PUBLIC_BASE_URL` | 空 | 固定公開網址；正式模式必須設定 HTTPS 網址 |
| `NGROK_AUTHTOKEN` | — | ngrok Auth Token（優先序高於後台儲存的 Token；亦接受舊名 `NGROK_AUTH_TOKEN`）|
| `NGROK_DOMAIN` | — | ngrok 自訂網域（需付費方案；優先序高於後台儲存的網域，留空則使用免費網域）|
| `CLOUDFLARE_TUNNEL_TOKEN` | — | Cloudflare 具名通道 Token（優先序高於後台儲存的 Token；有設定時預設為具名通道）|
| `CLOUDFLARE_TUNNEL_HOSTNAME` | — | Cloudflare 具名通道的公開網域（留空則用 cloudflared 收到的設定）|
| `CLOUDFLARED_PATH` | — | cloudflared 執行檔路徑（未設定時找 `PATH`，再找 `CLOUDFLARED_BIN_DIR`）|
| `CLOUDFLARED_BIN_DIR` | `backend/bin` | 後台「下載 cloudflared」的存放目錄（storage 以外，不進備份）|
| `LINE_CHANNEL_SECRET` | — | LINE Channel Secret（**優先序高於後台儲存的設定**，建議生產部署使用）|
| `LINE_CHANNEL_ACCESS_TOKEN` | — | LINE Channel Access Token（同上，兩個都設定才生效）|
| `LOG_LEVEL` | `INFO` | 日誌等級：`DEBUG` / `INFO` / `WARNING` / `ERROR`（後台可調） |
| `LOG_FILE_ENABLED` | `true` | 是否另寫日誌檔供後台「系統 → 系統日誌」檢視；`false` 時只輸出到終端機／journald |
| `LOG_DIR` | `backend/logs` | 日誌檔目錄（服務帳號需可寫；放在 storage 以外） |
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
| `BACKUP_RESTORE_WINDOW_SECONDS` | `3600`（60 分鐘） | 後台還原從開始上傳起，上傳完備份檔並送出金鑰檔的時限；網路慢或備份很大時調高（後台可調） |
| `BACKUP_RESTORE_MAX_UPLOAD_BYTES` | `53687091200`（50 GiB） | 後台上傳還原的備份檔大小上限 |
| `BACKUP_WORK_DIR` | `backend/backup_work` | 後台建立備份與還原上傳（`restore/` 子目錄）的暫存目錄，必須在 storage 之外；啟動時會清空。需有足夠空間容納一份完整備份，還原約需備份大小的三倍 |
| `MIN_FREE_STORAGE_BYTES` | `104857600`（100 MiB） | storage 磁碟剩餘空間低於此值時 `/health/ready` 回 503，並暫停客人自拍合成（後台可調） |
| `LOW_STORAGE_WARNING_BYTES` | `2147483648`（2 GiB） | 剩餘空間低於此值時，後台總覽顯示提醒；`0` 為不提醒（後台可調） |
| `WEB_CONCURRENCY` | `1` | 僅供 `PRODUCTION_MODE` 檢查；不是 1 時拒絕啟動（本服務只支援單一 worker）|
| `TRUSTED_PROXY_IPS` | 空（不信任） | 逗號分隔的可信代理 IP，設定後才信任 `X-Forwarded-For`；例如 `127.0.0.1,::1`（放在 nginx 後方時使用）|

掃描探測相關的 `SCAN_*` 變數見[掃描探測限制](#掃描探測限制)。

標示「後台可調」的變數也可以在後台「安全 → 防護參數」（速率限制、取件、掃描封鎖）或「系統 → 維運參數」（磁碟警戒、還原時限、日誌等級）由 `admin` 調整，儲存後立即生效、不需重新啟動，設定存於 `storage/system_settings.json`（會隨備份一起備份與還原，系統重置會恢復預設）。**有設定環境變數時以環境變數為準**，後台顯示為唯讀；後台輸入另有上下限（例如登入速率限制至少 5 次／分鐘）。

「安全 → 存取限制」可設定管理員 IP 白名單、額外信任的後台網址、CORS 與掃描偵測路徑（每行一項）。變更白名單、信任網址或 CORS 須重新輸入密碼；儲存前會確認目前的連線仍能進入後台（IP 在白名單內、目前網址仍被信任），掃描清單也不能擋到本系統現有的網址。**被擋在後台外時的救援方式**（適用於沒有桌面的 Linux 伺服器）：

```bash
# 1. 用 SSH 登入伺服器，以執行服務的同一個帳號：
cd /path/to/photobooth-core/backend
../.venv/bin/python -m app.settings_cli reset-access   # 清除 IP 白名單、信任網址與 CORS
../.venv/bin/python -m app.settings_cli clear-ngrok-policy  # 清除 ngrok 防護規則（之後要重新啟動 ngrok）
../.venv/bin/python -m app.settings_cli show            # 查看所有系統參數與來源
../.venv/bin/python -m app.settings_cli reset KEY ...   # 把指定參數恢復預設
```

執行中的服務每 5 秒檢查一次設定檔，被修改時自動套用，不需重新啟動。也可以用 SSH 通道直接連到服務的埠（`ssh -L 8000:127.0.0.1:8000 user@server`，再開 `http://localhost:8000/admin`）：TCP 來源為 127.0.0.1／::1 且沒有任何轉送標頭的連線，白名單一律放行；網址是 `localhost`／`127.0.0.1`／`[::1]` 時，即使 `PRODUCTION_MODE=true` 也視為信任來源，可正常登入操作。經 ngrok 或反向代理轉送的請求一定帶轉送標頭，不適用此例外。若白名單是由環境變數設定，請改環境變數後重新啟動服務。這些清單型環境變數只要有設定（即使是空字串）就以環境變數為準。

> **安全建議**：生產展場部署時，建議透過環境變數注入所有敏感 Token（`NGROK_AUTHTOKEN`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`），避免憑證以明文形式落盤於 `storage/` 目錄。

## 安全性設計

| 機制 | 說明 |
|------|------|
| 密碼雜湊 | **PBKDF2-HMAC-SHA256**（260,000 rounds + 隨機 salt）；舊 SHA-256 帳號於下次登入時自動靜默升級；雜湊比較使用 `hmac.compare_digest()`（恆定時間，消除 timing side channel）|
| Session Cookie | `pb_session`（HttpOnly、SameSite=Lax，閒置 8 小時或最長 24 小時失效；`SECURE_COOKIES=true` 時加上 Secure flag）；只有認證 HTTP 操作更新閒置時間 |
| Session 清理 | 服務啟動後每小時自動清理過期 session 與速率限制記錄，防止記憶體無限成長 |
| 管理端 CSRF | 狀態變更及登入需要 session／登入前 Cookie 綁定的 `X-CSRF-Token`；有 Origin 時一併驗證 |
| 帳號鎖定 | 同一帳號 10 分鐘內失敗 5 次 → 鎖定 10 分鐘（防止單一帳號枚舉）|
| 登入 IP 速率限制 | 每個 IP 每分鐘最多 10 次登入嘗試（`LOGIN_RATE_LIMIT`，可透過環境變數調整）；阻擋分散式帳號噴灑攻擊 |
| 取件碼速率限制 | 取件碼端點（`/api/pickup`、`/download/{code}`、`/api/photo/{code}`）每個 IP 每分鐘最多 300 次（`PUBLIC_RATE_LIMIT`，後台可調），超過回傳 429；自拍頁讀取版型另外計數，不佔用取件額度 |
| 取件碼猜錯暫停 | 同一 IP（IPv6 以 /64 計）10 分鐘內輸入錯誤取件碼 30 次，暫停該 IP 所有取件查詢 15 分鐘（429 + `Retry-After`）；網頁輸入與取件連結共用計數，正確取件不累計也不重設；可在後台「安全 → 防護參數」或 `PICKUP_FAIL_LIMIT`／`PICKUP_FAIL_WINDOW_SECONDS`／`PICKUP_BLOCK_DURATION_SECONDS` 調整 |
| 取件碼格式白名單 | 所有取件入口先以 `_normalize_pickup_code()` 檢查：只接受取件碼字元表（無 0/O/1/I）的 6 或 8 碼，容許空白、連字號與全形；其他字元一律拒絕，因此查表、網址與 HTML 中只會出現取件碼字元 |
| 原始照片存取保護 | `/static/incoming/` 目錄受 middleware 保護，需有效管理員 session 才能存取原始高解析度照片；公開訪客只能透過 `/api/photo/{code}`（需取件碼）或 `/api/gallery/thumb/{filename}`（含浮水印縮圖）存取 |
| X-Forwarded-For 防偽 | 僅在連線來源 IP 屬於 `TRUSTED_PROXY_IPS`（環境變數）時才信任 `X-Forwarded-For` 標頭；預設不信任，防止攻擊者偽造 IP 規避速率限制 |
| WebSocket 認證 | `/ws/photos` 連線及廣播前驗證 Session；到期、登出或撤銷時關閉，不因連線延長閒置期限 |
| API 文件 | 預設關閉；需明確設定 `ENABLE_API_DOCS=true` 才開放 |
| 路徑驗證 | 所有檔案操作透過 `validate_filename_safety` + `Path.resolve().relative_to()` 雙重防護 |
| XSS 防護 | 前端照片卡片 filename 以 HTML escape + `data-*` 屬性 + 事件委派處理；**全頁面所有事件綁定改用 `addEventListener`（已移除所有 `onclick=`、`onchange=` 等 attribute 形式 inline handler）**；CSP Level 3 `script-src 'nonce-*'` 封鎖所有 attribute handler，動態生成元素改用 `data-uid` + delegation |
| 公告 Markdown 安全 | 公告以 CommonMark 與表格擴充語法渲染，公開 API 僅回傳經 HTML tag／attribute／protocol allowlist 清理的結果；原始 HTML 亦會通過清理，管理端寫入 API 限制 800 字並受 Session、CSRF 與 Origin 保護 |
| 密碼輸入遮罩 | 改密碼透過頁內 Modal（`type="password"` 欄位）完成，不使用原生 `prompt()`（明碼顯示）|
| 安全標頭 | `X-Content-Type-Options`、`X-Frame-Options: DENY`、`Referrer-Policy`、`Permissions-Policy`（僅 `/app` 設 `camera=(self)`，其他路徑為 `camera=()`）；HTTPS 環境下另加 `Strict-Transport-Security` |
| 防爬蟲 | `/robots.txt` 全站 `Disallow: /`；所有回應帶 `X-Robots-Tag: noindex, nofollow, noarchive, noimageindex`，每個 HTML 頁也有同內容的 `<meta name="robots">`。不影響 LINE 等聊天軟體的連結預覽。ngrok 使用者可再套用後台「擋掉搜尋引擎與 AI 爬蟲」範本，在邊緣直接擋下 |
| Content-Security-Policy | `default-src 'self'`；`script-src` 使用 per-request nonce（`secrets.token_urlsafe(16)`），不允許任何外部腳本來源，無 `unsafe-inline`；HTML 模板所有 attribute event handler 已移除並改用 `addEventListener`；**`style-src` 所有路徑（含 `/admin`）皆使用 per-request nonce，無 `unsafe-inline`**，外部樣式僅允許 fonts.googleapis.com；`font-src` 白名單 fonts.gstatic.com；`img-src` 允許 `data:` / `blob:`；`connect-src 'self'`；`form-action 'self'`；`frame-ancestors 'none'`；`object-src 'none'`；`base-uri 'self'` |
| HTTP 掃描探測限制 | 所有 HTTP 路徑（含一般網頁）共用來源 IP 探測記錄；達門檻後暫時封鎖該來源的所有 HTTP 請求。有效路由錯誤、靜態掛載與 `/.well-known` 不計入一般未匹配 404 探測；WebSocket 不在此 middleware 範圍內，另由 WebSocket 認證與來源檢查保護 |
| 客戶自拍 API | `/api/v1/customer/*` 為免登入的客戶流程；自拍合成仍檢查活動開關、IP 速率限制、request body 限制、JPEG／PNG／WebP 格式、單張 12 MiB、像素上限及最多 2 個並行合成工作 |
| 第三方腳本 | Axios 與 QR code 函式庫都放在 `templates/vendor/` 隨頁面送出，瀏覽器不會從外部 CDN 載入任何腳本 |
| 本機限定功能 | `open-incoming-folder` 只接受在伺服器本機直接開啟的請求：TCP 來源為 loopback、沒有轉送標頭、網址主機是 localhost 或 loopback 位址；其他情況回傳 403 |
| 上傳內容檢查 | 圖片只用指定格式的解碼器開檔（自拍與底圖：JPEG／PNG／WebP；後台照片：JPEG／PNG／WebP；模板：PNG），並在解碼前檢查像素數；字型核對檔頭 |
| 前端原始碼 | 送出的頁面會移除註解並把 JS 變數與函式改成短名稱，任何啟動方式都自動生效。只能增加閱讀難度：介面文字與 API 路徑仍看得到，GitHub 專案若為公開也能直接看到原始碼 |
| 錯誤訊息 | 後台的錯誤訊息不含伺服器路徑，完整內容只寫進系統日誌 |
| 套件漏洞檢查 | GitHub 在每個 PR 與主要分支更新時，比對 Python 鎖檔與 `templates/vendor/` 的 JS（`backend/tools/audit_dependencies.py`）；每週排程要等這個檔案進到預設分支才會執行 |
| LINE Webhook | 驗證 `X-Line-Signature`（HMAC-SHA256）|
| 公開照片存取 | **Gallery**：公開內容僅有 480px 浮水印縮圖；Canvas 與右鍵/拖曳攔截只能降低一般另存便利，不能阻止使用者擷取瀏覽器已取得的資料。原圖需有效取件碼或管理員 session。**取件頁面**：先顯示縮圖，原圖載入後取代，可長按或按右鍵儲存；下載按鈕優先使用 Web Share API（iOS 15+ / Android 86+），不支援時以 blob URL 下載 |
| 縮圖快取命名 | 公開縮圖以 `MD5(filename)` 命名（`pub_<hash>.webp` 或 `pub_<hash>.jpg`，依 `Accept` 格式協商），避免中文/特殊字元檔名在 Windows 路徑比對不一致；Pillow 讀圖改用 BytesIO，避免 Unicode path 相容問題 |
| 取件碼生成 | 使用 Python `secrets.choice()`（CSPRNG）生成 6 碼取件碼，確保攻擊者無法從已知碼推算後續碼；`random.choices()`（梅森旋轉，非密碼學安全）已移除 |
| 敏感 Token 環境變數注入 | `NGROK_AUTHTOKEN`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN` 均支援環境變數覆蓋，優先序高於 JSON 落盤設定；建議展場生產部署時以環境變數注入，不將 Token 存入 `storage/` 明文檔 |

## 故障排除

### 照片沒有推播到管理後台
1. 後台若顯示「即時更新已中斷」，請檢查網路；恢復連線後會自動補上照片，登入失效時會回到登入頁
2. 確認 `storage/incoming/` 資料夾有讀寫權限
3. 調高日誌等級（後台「系統 → 維運參數」或 `LOG_LEVEL=DEBUG`），再到「系統 → 系統日誌」查看

### LINE BOT 無法收到訊息
1. 到後台「連線 → LINE BOT」按「重新測試」，確認顯示官方帳號名稱
2. 確認外網連線（ngrok 或 Cloudflare Tunnel）已啟動
3. 在 LINE Developers Console 設定 Webhook URL 為管理後台顯示的網址
4. 啟用 Use webhook 選項
5. 後台提醒 Channel Secret 不符時，請重新填入（Secret 要等 LINE 送來第一則訊息才能確認）
6. 群組裡只回覆取件碼，不回其他訊息

### 外網連線中斷
- 意外中斷會自動重試 10 次，間隔逐漸拉長，全部約 30 分鐘；都失敗時總覽會顯示警告，請檢查網路後手動啟動
- 服務停止時通道還在執行，重新啟動後會自動恢復；手動停止的不會恢復
- 沒有固定網域的通道（ngrok 免費隨機網址、Cloudflare 快速通道）恢復後網址可能改變，已印出或已分享的 QR code 會失效；正式活動請用固定網域

### ngrok HTTPS 環境下 Cookie 失效
設定環境變數 `SECURE_COOKIES=true` 再重啟伺服器。

---

**版本**: 0.6.0 | **更新**: 2026-12-08（後台「系統參數」可即時調整速率限制、掃描封鎖、磁碟警戒、還原時限與日誌等級；後台加密備份改為每份備份配一把專屬金鑰、後台上傳還原、文件與程式碼同步；前次 2026-12-07：後台改為 5 個分頁並移除 Tailwind CDN、圖片載入加速、文件同步；前次 2026-11-13：模板透明槽位偵測、客戶自拍合成 `/app`、左右對稱版型、後台誤判槽位刪除；前次：2026-11-11 帳號權限：admin 為最高管理者、改密碼僅限本人、改自己密碼後自動跳轉登入、後台 401 自動導向登入；前次：Linux 繁中浮水印字型；前次：Linux 啟動、初始化管理員密碼、Gallery 停用端點封鎖、帳號 session 撤銷與回歸測試）| **狀態**: 上線前驗證中

## 開發狀態與規劃

| 功能 | 頁面 | 狀態 | 說明 |
|------|------|------|------|
| 深/淺色模式切換 | admin.html | ✅ 完成 | CSS variables + `data-theme`，header 切換按鈕 |
| 深/淺色模式切換 | login / index | 🚧 規劃中 | 尚未擴展 |
| 多語系（i18n）| admin.html | ✅ 完成 | `TRANSLATIONS` 物件 + `data-i18n`，支援 zh-TW / en |
| 多語系（i18n）| login / index / download | ✅ 完成 | 自動偵測瀏覽器語言；TRANSLATIONS + applyLang + data-i18n；偏好跨頁持久化 |
| 公開相簿後台控制 | admin.html | ✅ 完成 | 「網站 → 首頁內容」的「公開相簿」卡片：開/關切換（toggle switch）+ 浮水印文字自訂；浮水印變更自動清伺服器快取並以 `wm_version` 使瀏覽器快取失效 |
| 系統公告 | index.html / admin.html | ✅ 完成 | 後台設定首頁公告開關與最多 800 字 Markdown；首頁右上角顯示安全清理後的 CommonMark／表格內容，可關閉至重新載入頁面 |
| 模板自動偵測 + 客戶自拍合成 | admin.html / app.html | ✅ 完成 | 後台上傳含透明區域的 PNG 自動偵測槽位（可微調）；`/app` 自拍頁依槽位順序拍攝後合成，結果進入取件碼流程；後台照片卡片可用瀏覽器列印，硬體相機控制未實作 |
| 管理員網頁上傳照片 | admin.html | ✅ 完成 | 照片 tab 新增「上傳照片」按鈕；多選 JPG / PNG / WebP；自動安全命名 + 取件碼；即時插卡並廣播 WebSocket |
| 全域佇列上傳 + 懸浮進度視窗 | admin.html | ✅ 完成 | 2 線程並發全域佇列；第二次點擊繼續排隊不另開 pool；右下角懸浮面板逐檔顯示進度條；完成綠勾 / 失敗紅叉；3 秒自動收起 |
| CSP `unsafe-inline` 移除（`script-src` / `style-src` nonce 化）| 全頁面 | ✅ 完成 | Nonce 方案：middleware 生成 per-request nonce，`apply_nonce()` 注入目前 6 個 HTML 頁面模板；`script-src` 全路徑移除 `unsafe-inline`；`style-src` 全路徑使用 nonce（`/admin` 原有的 Tailwind CDN 例外已移除）；原 4 個模板的 111 個 `style=""` inline attribute 全數轉為具名 CSS class；新增的 `app.html` 也使用 nonce 且無 inline style attribute；**所有 attribute event handler 已移除，改用 `addEventListener`** |
| ZAP 弱點掃描修補 | 全頁面 | ✅ 完成 | style-src unsafe-inline 移除、SRI 問題（Tailwind CDN 移除）、管理端 CSRF token 與 Origin 驗證、跨域 JS 來源消除（index.html 無外部 JS） |


## 自拍相機與列印

- **相機**：僅客戶自拍頁 `/app` 使用瀏覽器 `getUserMedia`（需 localhost 或 HTTPS）。後台的「相機拍照」功能已移除；專業相機的照片請放入 `storage/incoming/` 或從後台上傳。
- **列印**：照片卡片的「列印」按鈕會在管理員自己的瀏覽器開啟系統列印視窗（經 ngrok 遠端也可使用），由該裝置選擇印表機。
- **模板偵測**：與影像邊緣相連的透明區在存在內部透明區時會被忽略（視為外圍留白）。
- `start.bat` 依 lock 檔與安裝 marker 決定是否以 `--require-hashes` 安裝相依套件。
