# 拍貼機系統 (PhotoBooth Core)

給展場與活動使用的拍貼機服務。相機拍的照片或客人的自拍會自動得到一組取件碼，客人用手機就能領取照片。

- **取件**：每張照片一組 6 碼取件碼，可掃 QR code、在網頁輸入，或傳給 LINE 官方帳號
- **客人自拍**：用手機或共用平板開啟 `/app`，套用你上傳的模板
- **公開相簿**：首頁顯示有浮水印的縮圖，可逐張決定是否公開（預設關閉）
- **管理後台**：照片、模板、首頁內容、活動統計、外網連線、加密備份與操作紀錄
- **語言**：客人頁面依裝置語言顯示繁體中文或英文，後台可手動切換

## 快速開始

需要 **Python 3.12 以上**。這裡的方式適合試用；要長期執行請看[正式部署指南](deploy/README.md)。

### Linux

Ubuntu 24.04、Debian 13 或更新的版本可直接安裝：

```bash
sudo apt update
sudo apt install git python3 python3-venv python3-pip fonts-noto-cjk
git clone -b production-readiness/hardening https://github.com/syumwen0515/photobooth-core.git
cd photobooth-core
./start.sh
```

第一次執行會自動安裝需要的套件，之後會直接啟動。`fonts-noto-cjk` 是浮水印的中文字型，沒有安裝時中文會變成方塊。

### Windows

1. 從 [python.org](https://www.python.org/downloads/windows/) 下載 3.12 以上的「Windows embeddable package (64-bit)」，解壓縮到專案的 `python\` 資料夾。
2. 執行 `first_run_setup.bat`。新電腦在「Clear previous data」選 **Y**；要保留原有的照片與設定選 **N**。選 Y 之前要先關閉 `start.bat` 的視窗。
3. 執行 `start.bat`。

### 第一次登入

1. 開啟 <http://localhost:8000/admin>，帳號是 `admin`。
2. 密碼在 `backend/logs/initial-admin-password.txt`，改密碼後這個檔案會自動刪除。也可以在第一次啟動前用 `PB_INITIAL_ADMIN_PASSWORD` 指定（至少 12 個字元）。
3. 第一次登入要設定兩步驟驗證：準備手機的驗證器 App（Google Authenticator、Microsoft Authenticator 等），在主機的 `backend` 資料夾執行下面的指令，把顯示的授權碼輸入登入頁，再掃描 QR code。

   ```bash
   ../.venv/bin/python -m app.settings_cli mfa-setup-code     # Linux
   ..\python\python.exe -m app.settings_cli mfa-setup-code     # Windows
   ```

4. 把 10 組復原碼離線保存。手機遺失時要用它登入。
5. 登入後請立刻到「安全 → 帳號」改密碼。

首頁是 <http://localhost:8000>，自拍頁是 <http://localhost:8000/app>。

## 常見操作

| 想做的事 | 做法 |
|---|---|
| 放入相機照片 | 讓相機軟體存到 `backend/storage/incoming/`，或在後台「活動現場 → 照片」上傳。支援 JPG、PNG、WebP |
| 開放客人自拍 | 在「活動現場 → 自拍與模板」上傳有透明區域的 PNG 模板，再開啟自拍活動。手機需要 HTTPS 才能開相機 |
| 使用共用平板 | 在平板開啟 `/app?kiosk=1`，沒有人操作時會自動回到開始畫面 |
| 讓外面的手機連得到 | 在「連線」選擇 ngrok 或 Cloudflare 其中一種並啟動，正式活動請用固定網域。並設定 `SECURE_COOKIES=true` |
| 用 LINE 取件 | 在「連線 → LINE BOT」填入憑證，再把畫面上的 Webhook 網址貼到 LINE Developers |
| 備份與還原 | 在「系統 → 備份與還原」。備份檔和金鑰檔要分開保存，少一個就無法還原 |
| 更改連接埠 | Linux：`PORT=8080 ./start.sh`；Windows：`set "PORT=8080" && start.bat` |
| 手機遺失或更換 | 用復原碼登入，再到「安全 → 帳號 → 更換手機」。復原碼也遺失時見[重設方式](deploy/README.md#手機與復原碼都遺失) |
| 被擋在後台外 | 在伺服器上執行 `python -m app.settings_cli reset-access`，見[救援方式](docs/configuration.md#被擋在後台外時的救援) |

照片不會自動刪除，取件碼預設也不會過期；需要期限時請建立[限時場次](docs/usage.md#限時場次)。活動前請先決定要保留多久，並告知客人拍攝目的、公開範圍與聯絡方式。

## 故障排除

**照片沒有出現在後台**
1. 看後台總覽有沒有列出不能使用的檔案與原因。
2. 後台若顯示「即時更新已中斷」，請檢查網路；恢復連線後會自動補上照片。
3. 確認服務帳號可以讀寫 `backend/storage/incoming/`。
4. 到「系統 → 系統日誌」查看錯誤。

**LINE BOT 沒有回應**
1. 在「連線 → LINE BOT」按「重新測試」，確認顯示官方帳號名稱。
2. 確認外網連線已啟動，LINE Developers 的 Webhook 網址與後台顯示的相同，並已啟用 Use webhook。
3. 後台提醒 Channel Secret 不符時，請重新填入。Secret 要等 LINE 送來第一則訊息才能確認。
4. 群組裡只回覆取件碼，不回其他訊息。

**外網連線中斷**
- 意外中斷會自動重試約 30 分鐘；都失敗時總覽會顯示警告，請檢查網路後手動啟動。
- 正常重新啟動服務後，`admin` 啟動過的通道會自動恢復；手動停止的不會。
- 服務當掉、被強制結束或主機斷電後，預設（安全模式）不會自動恢復，要由 `admin` 重新啟動。活動當天需要自動恢復時，先在總覽開啟[活動模式](docs/security.md#對外通道的恢復政策)。
- 在主機上關閉服務請按 Ctrl+C。直接關閉視窗會被當成異常結束。
- 啟動之後改過 Token、網域、埠、ngrok 防護規則或後台的存取限制，就不會再自動恢復，後台會提醒 `admin` 再按一次啟動。換了主機，或還原的備份裡這些設定不同時，也要重新啟動。
- 沒有固定網域時，恢復後網址可能改變，已給客人的 QR code 會失效。

**用 HTTPS 登入後馬上被登出**
- 設定環境變數 `SECURE_COOKIES=true` 再重新啟動。

**服務無法啟動**
- 啟動畫面會列出有問題的設定與需要的格式，對照[設定](docs/configuration.md)修改。

## 其他文件

| 文件 | 內容 |
|---|---|
| [正式部署指南](deploy/README.md) | 伺服器安裝、HTTPS、升級、監控、Windows 服務 |
| [功能說明](docs/usage.md) | 自拍、共用平板、列印、首頁、外網連線的細節 |
| [設定](docs/configuration.md) | 所有環境變數、上傳上限、資料存放位置、救援 |
| [備份與還原](docs/backup.md) | 加密備份、上傳還原、指令列 |
| [安全性設計](docs/security.md) | 防護機制、日誌、操作紀錄、CSRF |
| [正式主機驗收手冊](docs/acceptance.md) | 環境檢查、狀態比對、效能與下載量測、判定規則 |
| [NTFS 前提驗證手冊](docs/ntfs-check.md) | 只給專用測試環境使用的驗證工具，服務沒有使用 |
| [API 端點](docs/api.md) | 完整的 API 清單 |
| [更新紀錄](CHANGELOG.md) | 各版本的改變 |
| [`AGENTS.md`](AGENTS.md) | 程式結構、開發慣例與決策紀錄 |

## 開發與測試

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r backend/requirements-dev.lock.txt
cd backend
RELOAD_ADMIN_HTML=true python -m uvicorn app.main:app --no-proxy-headers --reload --port 8000
```

`RELOAD_ADMIN_HTML=true` 會送出沒有壓縮的頁面，修改 HTML 後重新整理就看得到。

- **後端測試**：在 `backend/` 執行 `python -m pytest -q tests`
- **瀏覽器測試**：安裝 `backend/requirements-e2e.lock.txt`，執行 `python -m playwright install chromium`，再於 `backend/` 執行 `python -m pytest -q e2e`。測試使用暫存資料夾，不會動到現有照片
