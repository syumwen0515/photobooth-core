# 單機正式部署範本

這些範本不會安裝服務、建立排程、加密備份或設定告警；應在測試環境調整與驗證後，由營運方部署。固定使用單個 Uvicorn worker；Session、速率限制及 WebSocket 為程序內狀態，重啟會失效，不能使用多 worker 或多副本。

## 目錄

- [共通設定](#共通設定)
- [Linux](#linux)
- [Windows](#windows)
- [監控與演練](#監控與演練)

安裝與使用說明見[主 README](../README.md)；程式開發慣例見 [`AGENTS.md`](../AGENTS.md)。

## 共通設定

以受限制的服務帳號執行，僅允許該帳號讀寫 `backend/storage/`。預先安裝鎖定依賴及 CJK 浮水印字型，使用可信 TLS 代理或 ngrok 提供 HTTPS：

```text
PRODUCTION_MODE=true
SECURE_COOKIES=true
PUBLIC_BASE_URL=https://photo.example.com
WEB_CONCURRENCY=1
```

將範例網址替換為實際 HTTPS 網址。`PRODUCTION_MODE` 檢查設定，但不驗證公開網址的 TLS 證書、連通性、代理是否安全或 CLI 指定的 worker 數量；部署時必須確認只啟動單一 worker。請在外部實測 HTTPS、`/login`、Cookie Secure、相機及取件；直接對外的管理介面可配置 `ADMIN_ALLOWED_NETWORKS`。白名單預設停用，不替代 MFA 或 VPN。

設定 `TRUSTED_PROXY_IPS` 前，確認直接代理會**覆寫**客戶端 `X-Forwarded-For`；不得讓 Uvicorn 或其他上游改寫 ASGI client。多層代理需驗證完整來源鏈。`--no-proxy-headers` 也關閉 forwarded proto 處理，需驗證 Location／絕對網址，必要時由可信代理改寫。

使用服務帳號的受限環境或系統密鑰管理器注入 LINE/ngrok 憑證，不放在版本控制、腳本或不受限的日誌；初始管理員密碼可能輸出於日誌，應限制日誌存取並立即輪替。日誌保留及空間限制應由營運方依政策設定。

## Linux

`photobooth.service` 是 systemd 範本，部署前替換 `/opt/photobooth-core`、使用者、群組與埠；建立只有服務帳號可讀的 `/etc/photobooth-core/environment`，設定上列變數。確保 storage 與 `backend/logs/`（或 `LOG_DIR`）目錄可寫，`.venv` 已用 `--require-hashes` 安裝，然後由管理員安裝並啟用 unit。日誌進 journald，同時寫一份輪替日誌檔供後台「維護 → 系統日誌」檢視與下載（總量上限約 12 MiB，見主 README）；由管理員設置 journald 空間與保留上限，監控重啟次數，不將環境檔存入 repository。範本只監聽 loopback；如代理／ngrok 在另一個網路命名空間，需依實際拓撲配置。

## Windows

生產與開發 lock 已加入跨平台標記；部署前須在目標機器實際驗證生產 lock 與服務。執行 `first_run_setup.bat` 安裝依賴，並為服務帳號設定共通環境變數；`start-service.ps1` 為非互動式啟動範本，需由 Windows 服務監督器設定自動重啟、受限帳號及 stdout/stderr 輪替。依系統政策設定執行 PowerShell 指令碼；不要以互動式 `start.bat` 當服務。實際 Windows 安裝、服務權限、事件日誌和自動重啟均須在目標機器演練。

## 監控與演練

從可信監控主機輪詢 `/health/live` 與 `/health/ready`，非 200、連線失敗、長期重啟或磁碟剩餘空間過低時告警。`/health/ready` 會檢查 storage 可寫、剩餘空間、Watchdog 和背景工作，但不會自動停止寫入；不應將詳細 readiness 資訊暴露給不需要的外部訪客。監控 CPU、記憶體、磁碟、目錄增長、WebSocket 數量、錯誤率與延遲，並為日誌／備份及照片容量設定獨立告警。

備份前停止服務與照片寫入來源，以確保快照一致；手動或受控維護排程於服務停止後在 `backend/` 下執行 `python -m app.backup create <輸出路徑.zip>`，將 ZIP 儲存於 repository 外、受限的加密磁碟，並建立受限的加密異地副本。未加 `--encrypt` 時 SHA-256 僅檢驗完整性，**不加密也不驗證來源**；加 `--encrypt` 可產生 AES-256-GCM 認證加密備份，並把這份備份專屬的金鑰寫成 `.pbkey`（`--key-out` 指定位置；後台「系統 → 加密備份」也使用同一格式），金鑰檔須與備份分開保存，遺失即無法還原該份備份；還原時以 `--key` 提供，或在後台同時上傳兩個檔案。後台「系統 → 還原備份」可上傳加密備份並在維護模式下還原（需要約三倍備份大小的磁碟空間），原資料保留為 `.storage-pre-restore-*` 由管理員手動刪除。確認備份成功再重啟服務；排程必須在任一步失敗時告警，不可當作成功。定期在隔離設備執行還原、啟動及照片／取件碼驗證，依既定政策安全處理舊 storage 與備份。不得自動刪除照片。

容量與併發測試應在隔離測試機、測試 storage 和合成影像上進行，先記錄硬體、資料量與最大預期併發。可用 `python -m pytest -q tests/test_perf_thumbs.py tests/test_selfie_flow.py` 驗證既有並發與自拍流程，再以本機 HTTP 負載工具逐步增加公開讀取、管理上傳及合成請求，記錄 p95 延遲、錯誤率、CPU、記憶體和磁碟；需依展場需求制定通過門檻。不得使用正式客戶照片或對正式服務做壓測。
