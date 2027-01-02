# 正式部署指南

這份指南帶你把拍貼機部署成一台**長期執行的正式服務**。主要情境是一台沒有桌面的 Linux 伺服器（Ubuntu／Debian），以 systemd 常駐，對外用反向代理或 ngrok 提供 HTTPS；Windows 見[最後一節](#windows)。只是想在自己電腦上試用，看[主 README 的快速開始](../README.md#快速開始)即可。

> **單一程序限制**：Session、速率限制、掃描封鎖與 WebSocket 都存在程序記憶體裡，重啟就清空，也不會跨程序共享。永遠只啟動**一個** Uvicorn worker，不能開多個 worker 或多台副本做負載平衡。設定多個 worker，或對同一份 storage 重複啟動（換一個埠也一樣），服務會說明原因並拒絕啟動，見[啟動被拒絕時](#啟動被拒絕時)。

## 目錄

1. [部署前先決定：怎麼對外](#1-部署前先決定怎麼對外)
2. [Linux 安裝步驟](#2-linux-安裝步驟)
3. [對外連線：反向代理、ngrok 或 Cloudflare Tunnel](#3-對外連線反向代理ngrok-或-cloudflare-tunnel)
4. [上線前驗證](#4-上線前驗證)
5. [哪些設定放環境變數、哪些在後台調](#5-哪些設定放環境變數哪些在後台調)
6. [被擋在後台外時的救援](#6-被擋在後台外時的救援)
7. [備份與還原](#7-備份與還原)
8. [升級](#8-升級)
9. [監控](#9-監控)
10. [Windows](#windows)
11. [容量與併發測試](#容量與併發測試)

範例一律假設：程式放在 `/opt/photobooth-core`、服務帳號 `photobooth`、服務只聽 `127.0.0.1:8000`、對外網址 `https://photo.example.com`。請換成你的實際值。

---

## 1. 部署前先決定：怎麼對外

服務本身只講 HTTP，HTTPS 一定要由前面的一層提供。擇一：

| 方式 | 適合 | 重點 |
|---|---|---|
| **A. 反向代理（nginx 等）＋自己的網域** | 伺服器有公開 IP 或在可設定轉發的網路內 | 最穩定；代理覆寫 `X-Forwarded-For`，可安全設定 `TRUSTED_PROXY_IPS` |
| **B. ngrok 固定網域** | 伺服器在 NAT 後面、沒有公開 IP | 不需開放任何連入埠；需要 ngrok 帳號的固定網域（免費帳號也有一個） |
| **C. Cloudflare Tunnel** | 伺服器在 NAT 後面，網域已交給 Cloudflare 管理 | 不需開放任何連入埠；用自己的網域，免費方案即可 |

不論哪種方式，`PUBLIC_BASE_URL` 都要設成**固定**的 HTTPS 網址（取件 QR Code、LINE Webhook 都用它）。ngrok 免費的隨機網址每次啟動都會變，不適合正式部署。

---

## 2. Linux 安裝步驟

以下指令用有 sudo 權限的帳號執行。

需要 **Python 3.12 以上**：Ubuntu 24.04、Debian 13 或更新版本的系統 Python 即可。Debian 12 內建 Python 3.11，安裝鎖定檔會失敗，請升級系統或另外安裝 3.12 以上（建立 venv 時改用那個版本，例如 `python3.12 -m venv .venv`）。

### 2.1 系統套件與服務帳號

```bash
sudo apt update
sudo apt install git python3 python3-venv python3-pip fonts-noto-cjk

# 服務帳號：不能登入，家目錄放 ngrok 執行檔與設定（方式 B 由後台啟動 ngrok 時需要）
sudo useradd --system --create-home --home-dir /var/lib/photobooth --shell /usr/sbin/nologin photobooth
```

`fonts-noto-cjk`（或 `fonts-wqy-zenhei`）是 Gallery 浮水印的中文字型，沒裝會變方塊。

### 2.2 取得程式碼並安裝依賴

```bash
sudo git clone https://github.com/syumwen0515/photobooth-core.git /opt/photobooth-core
cd /opt/photobooth-core
sudo git checkout <要部署的版本或分支>

sudo python3 -m venv .venv
sudo .venv/bin/python -m pip install --require-hashes -r backend/requirements.lock.txt
```

一律用 `--require-hashes` 安裝鎖定檔，確保每台機器裝到的套件完全相同。程式碼與 `.venv` 由 root 擁有、服務帳號只讀即可。

### 2.3 建立可寫目錄並設定權限

服務帳號需要寫入這三個地方（都已列入 `.gitignore`）：

| 位置 | 內容 | 可改位置？ |
|---|---|---|
| `backend/storage` | 照片、取件碼、帳號、所有後台設定 | 程式固定讀這個路徑，但它應該是**符號連結**，指向服務帳號可寫目錄裡的實際資料夾（見下方說明） |
| `backend/logs/` | 輪替日誌檔，供後台「系統 → 系統日誌」；後台操作紀錄 `audit.log`（「安全 → 操作紀錄」） | `LOG_DIR` |
| `backend/backup_work/` | 後台建立備份與還原上傳的暫存，**啟動時會清空** | `BACKUP_WORK_DIR`（必須在 storage 外） |

```bash
# 實際資料放在服務帳號家目錄下，backend/storage 只是連結
sudo install -d -o photobooth -g photobooth -m 0700 /var/lib/photobooth/data /var/lib/photobooth/data/storage
sudo ln -s /var/lib/photobooth/data/storage /opt/photobooth-core/backend/storage

cd /opt/photobooth-core/backend
sudo install -d -o photobooth -g photobooth -m 0700 logs backup_work
```

**為什麼 storage 不能直接建在 `backend/` 裡**：還原備份（後台或指令列）會在 storage 的**上一層**建立暫存、把整個 storage 換掉，並把原資料留在旁邊的 `.storage-pre-restore-*`。`backend/` 屬於 root、服務帳號不能寫，所以 storage 若直接放在裡面，還原一定失敗（服務啟動時日誌會出現警告，後台上傳還原也會直接拒絕）。用上面的連結，還原的暫存與 `.storage-pre-restore-*` 都會放在 `/var/lib/photobooth/data/`。

要把資料放到別顆硬碟：把硬碟掛載在 `/var/lib/photobooth/data`（掛載後再執行上面的 `install -d` 讓服務帳號擁有它）。**不要**直接掛載在 storage 本身：掛載點無法整個替換，還原同樣會失敗。

已經照舊版指南把 storage 建在 `backend/` 裡的話：先停服務，`sudo mv /opt/photobooth-core/backend/storage /var/lib/photobooth/data/storage`（`data` 目錄先依上面建立），再建立連結、啟動服務。

`backup_work` 所在的磁碟要放得下一份完整備份；後台上傳還原約需備份大小的**三倍**空間。日誌目錄無法寫入時服務仍會啟動，只是後台看不到日誌（journald 照常有）。

### 2.4 環境變數檔

建立 `/etc/photobooth-core/environment`，只有 root 可讀（systemd 以 root 讀取後才切換身分）：

```bash
sudo install -d -m 0755 /etc/photobooth-core
sudo install -m 0600 /dev/null /etc/photobooth-core/environment
sudoedit /etc/photobooth-core/environment
```

最小內容：

```ini
PRODUCTION_MODE=true
SECURE_COOKIES=true
PUBLIC_BASE_URL=https://photo.example.com
WEB_CONCURRENCY=1

# 首次啟動用的 admin 密碼（至少 12 字元）；不設則隨機產生並存進 backend/logs/initial-admin-password.txt（0600）。登入改密碼後可刪掉這行
PB_INITIAL_ADMIN_PASSWORD=請換成一組長密碼

# 用 ngrok（B2）、cloudflared 系統服務（C2）或同一台機器上的 nginx 時要設定，否則所有訪客都是 127.0.0.1（可寫 IP 或 CIDR），見第 3 節
# 後台啟動的 ngrok（B1）與 Cloudflare Tunnel（C1）會自動信任本機，不必設定
# TRUSTED_PROXY_IPS=127.0.0.1,::1

# 選用：憑證放這裡比存進 storage 安全（環境變數優先於後台設定）
# NGROK_AUTHTOKEN=...
# NGROK_DOMAIN=photo-example.ngrok-free.app
# CLOUDFLARE_TUNNEL_TOKEN=...
# CLOUDFLARE_TUNNEL_HOSTNAME=photo.example.com
# LINE_CHANNEL_SECRET=...
# LINE_CHANNEL_ACCESS_TOKEN=...
```

`PRODUCTION_MODE=true` 時啟動會檢查：`SECURE_COOKIES=true`、`PUBLIC_BASE_URL` 是不含路徑的 `https://` 網址、`WEB_CONCURRENCY=1`，不符合就**拒絕啟動**，並一次列出所有問題；備份工作目錄無法使用也會拒絕啟動。它不會檢查 TLS 憑證或實際連通性，這些要自己確認。不論是否為正式模式，多個 worker 與重複啟動都會被拒絕（見[啟動被拒絕時](#啟動被拒絕時)）。

**哪些變數不要放進這個檔**：見[第 5 節](#5-哪些設定放環境變數哪些在後台調)。後台可以調的參數一旦寫進環境變數，就會被鎖成唯讀。

### 2.5 安裝 systemd unit

[`photobooth.service`](photobooth.service) 是範本：固定單一 worker、只聽 `127.0.0.1:8000`、`--no-proxy-headers`、`UMask=0077`。路徑、帳號或埠不同時先修改（**埠要改 `ExecStart` 裡的 `--port`**，`PORT` 環境變數只影響 `start.sh` 與 ngrok 的備援值）。

```bash
sudo cp /opt/photobooth-core/deploy/photobooth.service /etc/systemd/system/photobooth.service
sudo systemctl daemon-reload
sudo systemctl enable --now photobooth
systemctl status photobooth
```

#### 啟動被拒絕時

服務啟動時會取得 storage 的使用權，直到程序結束才釋放；指令列的備份、還原與清除資料使用同一個鎖。判斷依據是作業系統的檔案鎖，程序當掉或主機斷電後不必清除任何檔案。鎖檔是 storage 旁邊的 `.storage.lock`（照本指南設定時在 `/var/lib/photobooth/data/`），**請不要刪除**。

| 日誌中的訊息 | 處理方式 |
|---|---|
| 設定了 N 個 worker | `ExecStart` 或啟動指令的 `--workers` 改成 1 或移除；移除 `WEB_CONCURRENCY` 或設為 1 |
| 同一份 storage 已經有網站服務在執行 | 停止訊息中那個程序（例如手動啟動的 `start.sh`、另一個 unit 或工作排程）。需要兩個獨立的活動時，各用自己的程式資料夾與 storage |
| 指令列還原（備份、清除資料）正在進行 | 等它完成再啟動 |
| 無法確認 storage 是否正在使用 | storage 的上一層要讓服務帳號可以讀寫；鎖檔屬於別的帳號時，改回服務帳號：`sudo chown photobooth: /var/lib/photobooth/data/.storage.lock` |
| 上次還原在替換資料時中斷，無法自動回到還原前 | 見[還原中斷](../docs/backup.md#還原中斷) |

範本在 5 分鐘內連續失敗 20 次後停止重試；修正後執行 `sudo systemctl reset-failed photobooth && sudo systemctl start photobooth`。其他監督器（NSSM、工作排程器、容器）請設定類似的重試上限。

多個 worker 有兩層保護。**主要的保護是上面的檔案鎖**，不論用什麼方式啟動，只有一個程序能動到資料。另一層是啟動時檢查 uvicorn 的設定，讓多 worker 直接拒絕啟動並說明原因；它只認得以 `python -m uvicorn` 或 `uvicorn` 指令啟動、而且 `Config` 物件在同一個程序裡的情況（目前鎖定 uvicorn 0.55.0，以 CPython 3.12 與 3.14 測試）。官方的 `start.sh`、`start.bat`、`start-service.ps1` 與 systemd 範本都固定一個 worker。

不支援的方式：`--workers` 大於 1、`WEB_CONCURRENCY` 大於 1、gunicorn 等會開多個程序的管理程式、多個容器或主機共用一份 storage，以及負載平衡到多個程序。其中 gunicorn 這類方式不會被設定檢查認出，由檔案鎖留下一個程序，其他的啟動失敗並反覆重試，請不要使用。

鎖的範圍是同一台主機、同一個實際路徑。storage 直接是掛載點、同一份資料以不同路徑掛載（例如掛進兩個容器），或放在兩台主機共用的網路磁碟時，無法可靠地擋下重複啟動，請不要這樣部署。

### 2.6 首次啟動與 admin 密碼

```bash
curl -s http://127.0.0.1:8000/health/live    # {"status":"live"}
curl -s http://127.0.0.1:8000/health/ready   # 全部檢查通過才是 200
```

沒設 `PB_INITIAL_ADMIN_PASSWORD` 時，隨機密碼**不會寫進任何日誌**（journald、`backend/logs/photobooth.log`、後台「系統日誌」都看不到），只存進權限 `0600` 的檔案，只有服務帳號讀得到：

```bash
sudo cat /opt/photobooth-core/backend/logs/initial-admin-password.txt
```

日誌裡只會有一行「已產生初次啟動管理員密碼，存放於 …」告訴你檔案位置（可用 `PB_INITIAL_ADMIN_PASSWORD_FILE` 改路徑）。這個檔案放在服務帳號可寫的 `logs/`（`LOG_DIR`）裡，不在 `storage` 內、不會進備份，後台「系統日誌」也不會列出它；`PB_INITIAL_ADMIN_PASSWORD_FILE` 若改到別處，該目錄必須讓服務帳號可寫。萬一檔案寫不進去（例如目錄沒有寫入權限），密碼改為只印到主控台，用 `sudo journalctl -u photobooth | grep '初次啟動管理員密碼'` 找；這種情況 journald 會留著這行，改完密碼後可用 `sudo journalctl --rotate && sudo journalctl --vacuum-time=1s` 清掉舊紀錄（會清掉所有服務的舊日誌）。

第一次登入後台（帳號 `admin`）後**立刻改密碼**；改完密碼檔會自動刪除（服務重啟時若發現檔內密碼已失效也會刪除）。有設 `PB_INITIAL_ADMIN_PASSWORD` 的話，改完就把那行從環境變數檔刪掉。

> 從舊版升級：舊版會把隨機密碼寫進日誌。後台「系統日誌」檢視與下載時已自動遮蔽那一行，但舊的日誌檔本身仍有原文；admin 改過密碼後那組密碼就已失效，想清乾淨可執行 `sudo sed -i 's/\(管理員密碼（請立即保存）：\).*/\1***/' /opt/photobooth-core/backend/logs/photobooth.log*`。

### 2.7 admin 首次設定兩步驟驗證

`admin` 輸入密碼後，登入頁會要求**設定授權碼**。設定過程會顯示金鑰與復原碼，請用 HTTPS 網址或下面的 SSH 通道進行。

1. 手機安裝驗證器 App，並確認主機時間正確（`timedatectl` 顯示 `System clock synchronized: yes`）。
2. 以服務帳號產生授權碼，服務不需停止。授權碼 15 分鐘內有效、只能用一次，再執行一次就會作廢前一組。請勿傳給別人。

   ```bash
   cd /opt/photobooth-core/backend
   sudo -u photobooth ../.venv/bin/python -m app.settings_cli mfa-setup-code
   ```

3. 在登入頁輸入授權碼，掃描 QR code，再輸入手機顯示的 6 位數字。
4. 下載或抄下 10 組復原碼並離線保存。

主金鑰會自動建立在 storage 實際位置的旁邊，照本指南設定時是 `/var/lib/photobooth/data/.photobooth-secrets`（可用 `MFA_SECRETS_DIR` 改位置；上一層資料夾要存在且服務帳號可寫，或自行先以服務帳號擁有、權限 `0700` 建立）。它**不會**進備份；換主機時的處理見[備份說明](../docs/backup.md#還原與兩步驟驗證)。隨時可以檢查，這個指令只檢查、不修改：

```bash
sudo -u photobooth ../.venv/bin/python -m app.settings_cli mfa-check
```

環境變數檔有設定 `MFA_SECRETS_DIR` 時，指令也要帶上同一個值，否則會找不到資料夾：`sudo -u photobooth MFA_SECRETS_DIR=/你的/路徑 ../.venv/bin/python -m app.settings_cli …`。

### 2.8 從自己的電腦進後台

伺服器沒有桌面也能先登入後台：在**你自己的電腦**開 SSH 通道，再用瀏覽器開 `http://localhost:8000/admin`（建議 Chrome 或 Firefox，`Secure` Cookie 在 `http://localhost` 上才會被接受）：

```bash
ssh -L 8000:127.0.0.1:8000 你的帳號@伺服器
```

---

## 3. 對外連線：反向代理、ngrok 或 Cloudflare Tunnel

### 來源 IP 與 `TRUSTED_PROXY_IPS`

服務以 `--no-proxy-headers` 啟動，只在連線**直接**來自 `TRUSTED_PROXY_IPS` 裡的位址（可寫 IP 或 CIDR 網段）時，才看 `X-Forwarded-For`，並從**右邊**往左取第一個不是可信代理的位址當作客人 IP。最左邊的值是客人自己能填的，所以不採用；從右邊取在代理「覆寫」或「附加」這個標頭時都正確。這個 IP 用於登入／自拍／取件速率限制、掃描封鎖、登入失敗鎖定和管理員 IP 白名單；IPv6 以 /64 網段為計數單位。

- **沒設定**：所有經代理或 ngrok 進來的人都會被當成 `127.0.0.1`。後果是大家共用同一組速率限制，而且**任何一個掃描機器人觸發封鎖，會把整個網站擋住數分鐘**；管理員 IP 白名單也無法使用。
- **設定了但代理完全不處理這個標頭**（原樣轉送客人送來的值）：客人可以偽造 IP。nginx 請照下方設定寫 `X-Forwarded-For`。

代理在同一台機器時設定 `TRUSTED_PROXY_IPS=127.0.0.1,::1`，並用下面的[實測方法](#實測代理是否覆寫-x-forwarded-for)驗證。例外是由後台啟動的 ngrok（下方 B1）：隧道啟動期間服務自動信任 loopback，不必設定。

沒有信任卻收到經本機轉送的請求時，服務會在日誌寫一次警告，後台「安全 → 存取限制」卡片也會在你的連線 IP 下方顯示提醒。

### 方式 A：nginx

```nginx
# 放在 http {} 區塊（例如 /etc/nginx/conf.d/photobooth.conf 的最上方）
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl http2;               # nginx 1.25.1 以上（例如 Debian 13）改寫成 listen 443 ssl; 加一行 http2 on;
    server_name photo.example.com;
    # ssl_certificate / ssl_certificate_key 依你的憑證設定（例如 certbot）

    client_max_body_size 300m;          # 一般上傳最大為自拍合成約 12 張 × 12 MiB
    proxy_read_timeout 300s;

    # 寫在 server 層，讓每個 location 都帶轉送標頭（見下方說明）
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;   # 覆寫，不要用 $proxy_add_x_forwarded_for
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_http_version 1.1;

    location / {
        proxy_set_header Upgrade $http_upgrade;          # /ws/photos WebSocket
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $host;                     # location 內一有 proxy_set_header，就不再繼承 server 層的，所以重寫一次
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_pass http://127.0.0.1:8000;
    }

    # 詳細的 readiness 資訊不需要給外部訪客
    location = /health/ready {
        allow 127.0.0.1;
        allow ::1;
        deny all;
        proxy_pass http://127.0.0.1:8000;
    }
}
```

**每個轉送到服務的 location 都必須帶 `X-Forwarded-For`**：服務把「來自 127.0.0.1、而且沒有任何轉送標頭」的連線當成在伺服器本機直接操作（救援用，見第 6 節），會放行 IP 白名單。nginx 的 `proxy_set_header` 只要 location 內寫了任何一條，就不會繼承 server 層的設定，新增 location 時要特別注意。

後台上傳還原的備份檔可能好幾 GB（上限 `BACKUP_RESTORE_MAX_UPLOAD_BYTES`，預設 50 GiB），不建議為此放寬代理限制；大檔還原請改用 SSH 通道直接連服務（見[第 7 節](#7-備份與還原)）。

### 方式 B：ngrok

先在 ngrok 後台申請一個固定網域，把它設成 `PUBLIC_BASE_URL=https://<網域>`。有兩種跑法：

**B1. 由後台啟動（最簡單）**：環境變數設 `NGROK_AUTHTOKEN`、`NGROK_DOMAIN`（或在後台「連線 → 外網連線（ngrok）」填），再從後台按啟動。第一次啟動時 pyngrok 會下載 ngrok 執行檔到服務帳號家目錄（`~/.config/ngrok/`），所以 2.1 建立的家目錄必須可寫、伺服器要能連外。正常重啟服務後會自動恢復；手動停止的不會，啟動之後改過設定的不會，要再按一次啟動。服務當掉或主機斷電後預設也不會，活動當天請先開啟[活動模式](../docs/security.md#對外通道的恢復政策)。

**B2. ngrok 自己當一個 systemd 服務（建議無人看管的伺服器使用）**：依 ngrok 官方文件安裝 ngrok agent、`ngrok config add-authtoken`，再建立一個 unit 執行：

```ini
ExecStart=/usr/local/bin/ngrok http 127.0.0.1:8000 --url=https://<網域>
Restart=always
```

（舊版 ngrok 用 `--domain=<網域>`。）這種跑法隧道跟著開機自動起來；後台「連線 → 外網連線（ngrok）」卡片會顯示未啟動，這是正常的，取件連結與 LINE Webhook 網址改由 `PUBLIC_BASE_URL` 產生。B2 不需要在環境變數或後台設定 ngrok Token。

ngrok 不會覆寫 `X-Forwarded-For`，而是把客人真實 IP **附加在最後**、保留客人自己送的值（[ngrok 文件](https://ngrok.com/docs/universal-gateway/http)）。服務從右邊取值，所以這樣是安全的：

- **B1**：隧道啟動期間自動信任 loopback，不需要設定 `TRUSTED_PROXY_IPS`。
- **B2**：服務不知道 ngrok 在跑，**必須**設定 `TRUSTED_PROXY_IPS=127.0.0.1,::1` 並重啟服務，否則所有訪客都會被當成 `127.0.0.1`。

不論哪種，上線後都建議用下面的方法實測一次。

#### ngrok 防護規則（Traffic Policy，僅 B1）

後台「連線 → 外網連線（ngrok）」的「ngrok 防護規則」卡片可以用 YAML 編輯 [ngrok Traffic Policy](https://ngrok.com/docs/traffic-policy/)，規則在 ngrok 邊緣執行，被擋下的請求不會進到伺服器。內建四個範本：後台只允許指定 IP（`restrict-ips`）、每個 IP 請求上限（`rate-limit`）、擋掉常見掃描路徑（`deny`）、擋掉搜尋引擎與 AI 爬蟲（依 User-Agent `deny` 403，不擋 LINE／Facebook 等連結預覽與 LINE Webhook）。

- 只有 admin 能檢視與修改，儲存要再輸入密碼與手機驗證碼；伺服器會先檢查結構（階段、規則、動作），動作細節由 ngrok 判斷，ngrok 拒絕時後台會顯示原因（部分動作可能需要付費方案）。
- 啟動 ngrok 時套用；ngrok 執行中儲存會呼叫 agent API 即時替換，失敗時檔案仍會儲存，停止再啟動 ngrok 即可。
- 規則存在 `storage/ngrok_traffic_policy.yml`（保留註解）。它屬於高敏感資料，只有「完整系統備份」會包含；系統重置會清除。
- B2 由你自己啟動 ngrok，這裡的設定不會套用，請改用 `ngrok http ... --traffic-policy-file=<檔案>`。
- **規則寫錯被擋在外面**：SSH 執行 `sudo -u photobooth ../.venv/bin/python -m app.settings_cli clear-ngrok-policy`，再用下方的 SSH 通道進後台停止、重新啟動 ngrok。

### 方式 C：Cloudflare Tunnel

網域要先交給 Cloudflare 管理（免費方案即可）。在 Cloudflare 後台 Zero Trust → Networks → Tunnels 建立一個通道（類型 Cloudflared），Public Hostname 填 `photo.example.com`、服務填 `http://localhost:8000`，並把 `PUBLIC_BASE_URL` 設成 `https://photo.example.com`。有兩種跑法：

**C1. 由後台啟動（最簡單）**：先在伺服器安裝 cloudflared（Debian／Ubuntu 依 [Cloudflare 套件庫說明](https://pkg.cloudflare.com/) `apt install cloudflared`），或設定 `CLOUDFLARED_BIN_DIR` 為服務帳號可寫的目錄（例如 `/var/lib/photobooth/bin`）後在後台按「下載 cloudflared」（預設的 `backend/bin` 在正式部署是 root 所有，服務帳號寫不進去）。再把 Cloudflare 畫面上的安裝指令（或其中的 Token）貼到後台「連線 → 外網連線（Cloudflare）」，或設定環境變數 `CLOUDFLARE_TUNNEL_TOKEN`，按啟動。公開網域可留空，服務會從 cloudflared 收到的設定取得；若 Cloudflare 那邊的服務不是指向這台的 `http://localhost:<埠>`，後台會提醒。正常重啟服務後會自動恢復；手動停止的不會，啟動之後改過設定的不會，要再按一次啟動。服務當掉或主機斷電後預設也不會，活動當天請先開啟[活動模式](../docs/security.md#對外通道的恢復政策)。後台也有「快速通道」（`trycloudflare.com` 隨機網址，不需帳號），只適合測試。

**C2. cloudflared 自己當系統服務（建議無人看管的伺服器使用）**：`sudo cloudflared service install <Token>`，通道跟著開機自動起來；後台卡片會顯示未啟動，這是正常的，網址改由 `PUBLIC_BASE_URL` 產生。

cloudflared 會在 `X-Forwarded-For` 最後**附加**客人真實 IP（保留客人自己送的值），另外送只含真實 IP 的 `Cf-Connecting-Ip`（[Cloudflare 文件](https://developers.cloudflare.com/fundamentals/reference/http-headers/)）。服務從右邊取 `X-Forwarded-For`，只有它被移除時才用 `Cf-Connecting-Ip`：

- **C1**：通道執行期間自動信任 loopback，不需要設定 `TRUSTED_PROXY_IPS`；ngrok 與 Cloudflare Tunnel 不能同時從後台啟動。
- **C2**：服務不知道 cloudflared 在跑，**必須**設定 `TRUSTED_PROXY_IPS=127.0.0.1,::1` 並重啟服務，否則所有訪客都會被當成 `127.0.0.1`。
- 不要在 Cloudflare 開啟「Remove visitor IP headers」之類的轉換規則，否則服務看不到客人 IP。

### 實測代理是否覆寫 X-Forwarded-For

設定 `TRUSTED_PROXY_IPS=127.0.0.1,::1`（或啟動 B1 的後台 ngrok、C1 的後台 Cloudflare Tunnel）並重啟後，從**外部網路**（例如手機熱點）執行：

```bash
for i in 1 2 3 4 5 6; do
  curl -s -o /dev/null -w '%{http_code}\n' -H 'X-Forwarded-For: 203.0.113.77' https://photo.example.com/.env
done
curl -s -o /dev/null -w '%{http_code}\n' https://photo.example.com/health/live
```

前幾次 `.env` 會回 404，達到掃描門檻（預設 60 秒內 5 次）後封鎖。看最後一行：

- **429**：被封鎖的是你真正的 IP，代表代理有寫入（覆寫或附加）這個標頭，設定正確（等 5 分鐘自動解除）。要再確認不是「所有人一起被擋」，可以換另一個網路（例如 Wi-Fi）開首頁，應該是 200。
- **200**：被封鎖的是你偽造的 `203.0.113.77`，代表代理把客人送的標頭原樣轉送、沒有加上真實 IP，客人可以偽造 IP。請**移除** `TRUSTED_PROXY_IPS` 或改代理設定。

---

## 4. 上線前驗證

- [ ] 從外部開 `https://photo.example.com/`、`/login`、`/app`（自拍需允許相機）都正常；瀏覽器開發者工具看 `pb_session` Cookie 有 `Secure`。
- [ ] 對外只有 `https://` 能打開後台；`http://` 會轉址或打不開。兩步驟驗證不能代替 HTTPS，見[安全性](../docs/security.md#兩步驟驗證)。
- [ ] `mfa-check` 全部正常；登出再登入一次，確認手機驗證碼可用，復原碼已離線保存。
- [ ] 後台登入、上傳一張照片、用取件碼在手機取件，QR Code 網址是 `PUBLIC_BASE_URL`。
- [ ] 後台「系統 → 系統日誌」看得到紀錄。
- [ ] 正式的照片磁碟以 `app.file_times` 檢查為「可以使用」，總覽沒有磁碟的提醒，見[升級步驟](#升級到有取件授權的版本以及紀錄遺失後的復原)。
- [ ] 正式主機跑過[效能量測](../backend/benchmarks/README.md)並符合門檻，結果和驗收紀錄一起保存。
- [ ] 在正式主機停用與補發各一次：舊的取件碼、QR Code 與 LINE 都不能再領取，新的取件碼可以；重新啟動後相同。
- [ ] 用實際的相機、FTP 與後製軟體各存回一張同檔名的照片：內容不同時那一張暫停取件，內容相同時照常。防毒軟體掃描過照片後，取件照常。
- [ ] Windows 服務主機：`deploy\upgrade-service.ps1` 顯示 `Upgrade complete`，服務重新啟動後的紀錄有 `Environment OK`。
- [ ] 在正式主機執行 `backend/tools/remove_retired_packages.py`（方式見[升級](#8-升級)的步驟 2），顯示 `Done: bleach is not installed.`，`pip show bleach` 顯示找不到；鎖檔沒有 bleach 不代表主機上已經移除。
- [ ] GitHub 的 `known-vulnerabilities` 與 `rust-advisories` 都通過，`backend/tools/audit_dependencies.py` 的 `LIMITED_EXCEPTIONS` 與 `RUST_EXCEPTIONS` 都是空的。漏洞例外只適用開發期間，還有例外時不得正式部署。
- [ ] 完成第 3 節的 `X-Forwarded-For` 實測。
- [ ] 用手機行動網路（不是伺服器本機或 SSH 通道）登入後台，打開「安全 → 存取限制」：「目前的連線 IP」應該是手機的對外 IP，而且**不能**出現「在伺服器本機或經 SSH 通道直接連線」。出現的話，代表代理沒有帶轉送標頭，外部訪客會繞過 IP 白名單，請先修正代理設定。
- [ ] 建立一份加密備份，並在另一台測試機實際還原過一次。
- [ ] `systemctl restart photobooth` 後服務自己回來；由後台啟動的通道（B1、C1）也會自動恢復。
- [ ] 安全模式：`sudo systemctl kill -s SIGKILL photobooth` 後服務自己回來，但通道沒有恢復，總覽說明原因，從外部打不開網址；`admin` 重新啟動後正常。
- [ ] 活動模式：開啟 30 分鐘後重複上一項，通道自動恢復；等到期後確認通道沒有中斷，再強制結束一次，確認不會恢復。
- [ ] 舊的通道程序：在同一台主機用另一份安裝啟動通道，把它的 `tunnel-state.json` 複製到這份安裝（服務停止時）再啟動。一般啟動被拒絕並說明風險，另一份安裝的通道沒有中斷；例外啟動要密碼與新的驗證碼，重開後不會自動恢復；解除警告後恢復正常。做完刪除複製的檔案。
- [ ] 確認主機時間正確並會自動校時（`timedatectl` 顯示 `System clock synchronized: yes`；Windows 看「日期和時間」）。
- [ ] 服務執行中，指令列的備份、還原與清除資料都被拒絕；停止服務後可以執行（systemd 與 Windows 服務都要在實際主機上確認）。
- [ ] 在實際的備份磁碟建立並還原一份備份。要用 exFAT 隨身碟時也要實測。
- [ ] 在測試機確認磁碟空間不足與唯讀時，備份回報失敗、原有的備份與資料不變。
- [ ] 在測試機執行中直接斷電再開機，確認照片、設定與通道的狀態。
- [ ] 使用 ngrok 或 Cloudflare Tunnel 時，實際啟動、停止並重新啟動服務，確認停止後不會自行恢復。
- [ ] 相機或 FTP 持續傳入照片時，確認備份與還原前後的照片一致；離線備份、還原與清除資料之前先停止傳入。
- [ ] 讓排程備份故意失敗一次，確認有人收到通知，而且服務有重新啟動。
- [ ] 回歸測試（需開發依賴）：`cd backend && ../.venv/bin/python -m pip install --require-hashes -r requirements-dev.lock.txt && ../.venv/bin/python -m pytest -q tests`。建議在測試機或 CI 跑，正式機不必裝開發依賴。
- [ ] 若開放客人自拍或公開相簿，已公告拍攝目的、公開範圍、保存期限、刪除方式與聯絡窗口。照片不會自動刪除，需自訂保留期限與人工清理流程。

---

## 5. 哪些設定放環境變數、哪些在後台調

**後台可調的參數不要寫進環境變數**：只要設了環境變數（即使是空字串），後台就顯示為唯讀、以環境變數為準。

| 類別 | 變數 | 在哪裡改 | 生效 |
|---|---|---|---|
| 只能用環境變數 | `PRODUCTION_MODE`、`SECURE_COOKIES`、`PUBLIC_BASE_URL`、`HSTS_INCLUDE_SUBDOMAINS`、`WEB_CONCURRENCY`、`TRUSTED_PROXY_IPS`、`PB_INITIAL_ADMIN_PASSWORD`（只在建立 admin 時用）、`PB_INITIAL_ADMIN_PASSWORD_FILE` | 環境變數檔 | 重啟服務 |
| 只能用環境變數（路徑與上限） | `LOG_DIR`、`LOG_FILE_ENABLED`、`LOG_FILE_MAX_BYTES`、`LOG_FILE_BACKUP_COUNT`、`BACKUP_WORK_DIR`、`MFA_SECRETS_DIR`、`BACKUP_RESTORE_MAX_UPLOAD_BYTES`；埠號改 unit 的 `--port` | 環境變數檔／unit | 重啟服務 |
| 正式環境保持預設 | `RELOAD_ADMIN_HTML=false` | — | — |
| 憑證（兩邊都可，環境變數優先） | `NGROK_AUTHTOKEN`、`NGROK_DOMAIN`、`CLOUDFLARE_TUNNEL_TOKEN`、`CLOUDFLARE_TUNNEL_HOSTNAME`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN` | 建議環境變數檔；或後台「連線 → 外網連線（ngrok）」「Cloudflare Tunnel」「LINE BOT」 | 重啟／下次啟動隧道 |
| 後台「安全 → 防護參數」／「系統 → 維運參數」 | `LOGIN_RATE_LIMIT`、`SELFIE_RATE_LIMIT`、`PUBLIC_RATE_LIMIT`、`PICKUP_FAIL_LIMIT`、`PICKUP_FAIL_WINDOW_SECONDS`、`PICKUP_BLOCK_DURATION_SECONDS`、`SCAN_DETECT_WINDOW_SECONDS`、`SCAN_BLOCK_THRESHOLD`、`SCAN_NOT_FOUND_THRESHOLD`、`SCAN_BLOCK_DURATION_SECONDS`／`MIN_FREE_STORAGE_BYTES`、`LOW_STORAGE_WARNING_BYTES`、`BACKUP_RESTORE_WINDOW_SECONDS`、`LOG_LEVEL` | 後台 | 立即 |
| 後台「安全 → 存取限制」 | `ADMIN_ALLOWED_NETWORKS`、`CSRF_TRUSTED_ORIGINS`、`CORS_ORIGINS`、`SCAN_SENSITIVE_PATHS`、`SCAN_NESTED_SENSITIVE_SUFFIXES` | 後台（需要輸入密碼與手機驗證碼） | 立即 |

後台設定存在 `backend/storage/system_settings.json`，會隨備份一起備份與還原。每個變數的預設值與說明見[環境變數表](../docs/configuration.md#環境變數)。

---

## 6. 被擋在後台外時的救援

設定檔損壞、無效或遺失時，總覽或日誌會提示執行 `settings_cli repair`，見[設定檔損壞、無效或遺失時](../docs/configuration.md#設定檔損壞無效或遺失時)。

後台儲存白名單或信任網址前會檢查「目前這個連線還進得來」，但換了網路、IP 變了，仍可能被擋。兩種救援方式都只需要 SSH：

**方法一：用指令清除存取設定**（以服務帳號執行，避免設定檔擁有者被改掉）

```bash
cd /opt/photobooth-core/backend
sudo -u photobooth ../.venv/bin/python -m app.settings_cli reset-access   # 清除 IP 白名單、信任網址與 CORS
sudo -u photobooth ../.venv/bin/python -m app.settings_cli clear-ngrok-policy  # 清除 ngrok 防護規則（之後要重新啟動 ngrok）
sudo -u photobooth ../.venv/bin/python -m app.settings_cli show           # 查看所有參數
sudo -u photobooth ../.venv/bin/python -m app.settings_cli reset KEY ...  # 把指定參數恢復預設
```

執行中的服務每 5 秒檢查一次設定檔，被修改就自動套用，不必重啟。

**方法二：SSH 通道直接進後台**

```bash
ssh -L 8000:127.0.0.1:8000 你的帳號@伺服器
```

再開 `http://localhost:8000/admin`。從伺服器本機 loopback、而且**沒有任何轉送標頭**的連線不受 IP 白名單限制，網址是 `localhost`／`127.0.0.1`／`[::1]` 時在正式模式下也被視為信任來源，所以可以直接登入修正設定。經 ngrok 或反向代理進來的請求一定帶轉送標頭，不適用這個例外。

如果白名單是用**環境變數**設的，上面兩種方法都改不到：請修改環境變數檔後 `sudo systemctl restart photobooth`。

### 手機與復原碼都遺失

還有復原碼時，用復原碼登入，再到「安全 → 帳號 → 更換手機」即可。子帳號可以請 `admin` 在同一頁重設。

`admin` 兩者都遺失時，在主機上以服務帳號執行：

```bash
cd /opt/photobooth-core/backend
sudo -u photobooth ../.venv/bin/python -m app.settings_cli reset-mfa admin
```

`admin` 的登入會在幾秒內全部失效，指令並顯示新的設定授權碼，接著依[第 2.7 節](#27-admin-首次設定兩步驟驗證)重新設定。密碼不變。這項重設會出現在系統日誌與後台總覽。

後台回 503 並提到「受保護資料夾」時，先執行 `mfa-check`，依它的說明修正擁有者或權限，不必重啟服務。

---

## 7. 備份與還原

所有資料都在 `backend/storage`（照本指南設定時實際位於 `/var/lib/photobooth/data/storage`）。兩種備份方式格式相同，可以互相還原。

### 後台加密備份（不需停服務，建議）

`admin` 在「系統 → 備份與還原」輸入密碼與手機驗證碼後建立。每份備份會得到**一對檔案**：

- `xxx.pbbak`：加密備份（AES-256-GCM）
- `xxx.pbkey`：**這一份備份專屬**的金鑰；伺服器不保存，30 分鐘後、按「完成並刪除」或建立下一份時就從記憶體清除

兩個檔案在畫面顯示的期限內都可以重複下載（每次都要再驗證）；都存好後按「完成並刪除」，不按也會到期自動刪除。

兩個檔案缺一不可，必須**分開保存**（例如金鑰放密碼管理器、備份放雲端硬碟）；金鑰遺失就無法還原那一份。預設的「活動資料備份」不含帳號密碼雜湊與 LINE／ngrok 憑證，需要的話選「完整系統備份」；兩種都包含客人的照片。建立期間可取消；建立中若在後台做會改動資料的操作，會先提醒，確認並執行成功後停止備份；子帳號要等備份完成。

### 後台上傳還原

「系統 → 備份與還原」上傳同一組 `.pbbak` + `.pbkey`，驗證後再輸入密碼與手機驗證碼確認。還原期間網站進入維護模式，完成後所有人需重新登入；原資料保留為 storage 旁邊的 `.storage-pre-restore-*`（照本指南設定時在 `/var/lib/photobooth/data/`），可在同一頁按「永久刪除」並在確認視窗輸入密碼與驗證碼後刪除。必須在 `BACKUP_RESTORE_WINDOW_SECONDS`（預設 60 分鐘）內上傳完兩個檔案。

備份檔很大時，經 ngrok 或代理上傳可能被大小或逾時限制擋下，改走 SSH 通道（`ssh -L 8000:127.0.0.1:8000 …`，開 `http://localhost:8000/admin`）上傳即可，不受代理限制。

### 指令列（排程備份用）

指令列備份必須**先停止服務**，服務執行中會被拒絕（不能停機時請用後台備份），並以服務帳號執行；輸出路徑必須在 `backend/storage/` 外、服務帳號可寫：

```bash
sudo install -d -o photobooth -g photobooth -m 0700 /srv/photobooth-backups /srv/photobooth-keys   # 只需第一次

sudo systemctl stop photobooth
cd /opt/photobooth-core/backend
sudo -u photobooth ../.venv/bin/python -m app.backup create /srv/photobooth-backups/2026-12-08.pbbak \
    --encrypt --key-out /srv/photobooth-keys/2026-12-08.pbkey
sudo systemctl start photobooth
```

- 不加 `--encrypt` 會產生未加密 ZIP，只有 SHA-256 完整性檢查，**不加密也無法驗證來源**。
- 舊的排程腳本若在服務執行中直接執行 `create`，更新後會失敗，請改成上面的順序。備份期間不要啟動服務：會被拒絕，連續失敗太多次後 systemd 會停止重試。
- 備份預設不覆蓋任何既有的檔案，請每次使用不同的檔名，例如 `$(date +%F-%H%M).pbbak`。**以前以固定檔名建立未加密備份的排程，更新後會失敗**：改用不同檔名，或加上 `--overwrite`，它只會取代驗證過的未加密備份。見[輸出位置與覆寫](../docs/backup.md#輸出位置與覆寫)。
- 排程請優先使用不重複的檔名，不要預設加上 `--overwrite`。輸出資料夾由服務帳號專用（如上面的 `0700`），放在支援硬連結的本機磁碟，備份執行期間不要讓同步或輪替程式改變裡面的檔案。`--overwrite`、不支援硬連結的磁碟（例如 exFAT）與失敗時的清理，都有極短的空隙無法防止其他程式同時改變檔案，見[程式的保證與部署前提](../docs/backup.md#程式的保證與部署前提)。
- 不要把備份放在日誌資料夾、受保護資料夾或 `backup_work/`，指令會拒絕。環境變數檔有改變這些位置時，指令要帶上同一個值。
- `--exclude-sensitive` 不含帳號雜湊與 LINE／ngrok 憑證。
- 還原會把原 storage 保留在 `/var/lib/photobooth/data/.storage-pre-restore-*`。

**還原的順序（新主機也一樣）**：不要同時啟動服務與還原，前一步完成後才做下一步。

```bash
sudo systemctl stop photobooth
systemctl is-active photobooth        # 必須顯示 inactive；自動啟動或監督器也要先停用
cd /opt/photobooth-core/backend
sudo -u photobooth ../.venv/bin/python -m app.backup restore <檔案.pbbak> --key <檔案.pbkey>
sudo systemctl start photobooth       # 看到「還原完成」之後才執行
sudo -u photobooth ../.venv/bin/python -m app.settings_cli mfa-check
```

- 環境變數檔有設定 `MFA_SECRETS_DIR` 時，還原與檢查指令都要帶上同一個值（見[第 2.7 節](#27-admin-首次設定兩步驟驗證)）。
- 出現「沒有還原」時資料沒有改變，依訊息處理後再執行一次。
- 服務執行中還原會被拒絕，還原中啟動服務也會被拒絕，資料都不會改變。後台還原由服務自己執行，不受影響。
- **舊版服務不會登記使用權**（2026-12-27 以前的版本）。這份資料還沒有由目前版本啟動過時，還原指令無法得知舊版是否在執行，會要求先停止服務，確認後加上 `--service-stopped`。舊版服務或舊版的還原指令也不會被新版擋下，所以升級、退回舊版時要先停止服務，不可新舊同時執行。
- 還原途中被強制結束或斷電時，下次啟動服務或再次還原會先自動處理：替換未完成就回到還原前，已完成就保留還原後的內容，無法確定時拒絕啟動。
- 排程腳本任何一步失敗都要告警，並確保最後一定會把服務啟動回來。

更細的備份格式與限制見[備份與還原](../docs/backup.md)。

---

## 8. 升級

1. 避開活動當天。先在後台建立一份加密備份並下載（含 `.pbkey`）；要能退回舊版的帳號，請選「完整系統備份」。確認**沒有**備份正在建立、也沒有還原上傳進行中：重啟會清空 `backup_work/`。

   從沒有使用權保護的版本升級時（2026-12-27 以前），備份下載完成後才 `sudo systemctl stop photobooth`，並確認沒有其他手動啟動的服務（`pgrep -af "uvicorn app.main"` 沒有結果），再繼續步驟 2；步驟 4 改成 `start`。
2. 取得新版程式並更新依賴：

   ```bash
   cd /opt/photobooth-core
   sudo git fetch origin
   sudo git checkout <新版本或分支>
   sudo git pull --ff-only        # 部署的是分支時才需要；部署標籤（tag）時省略
   sudo .venv/bin/python -m pip install --require-hashes -r backend/requirements.lock.txt
   sudo .venv/bin/python backend/tools/remove_retired_packages.py
   ```

   `pip install` 不會移除新版已經不用的套件，所以最後一行不可省略；看到 `Done: bleach is not installed.` 才算完成（自行安裝的套件還需要 `webencodings` 時會留著它，不影響結果）。Windows 服務主機改用一個指令完成，見 [Windows 服務的升級](#windows-服務的升級)；`start.bat` 啟動的主機會自動處理。

3. 看一下新版 `deploy/photobooth.service` 與本文件是否有變動（包含 Windows 監督器的停止等待時間）；有的話同步到 `/etc/systemd/system/` 並 `sudo systemctl daemon-reload`。
4. `sudo systemctl restart photobooth`，執行 `mfa-check`（見[第 2.7 節](#27-admin-首次設定兩步驟驗證)），並確認 `curl -s http://127.0.0.1:8000/health/ready` 回 200，並看 `sudo journalctl -u photobooth -n 50` 沒有錯誤；出現「無法壓縮混淆」代表步驟 2 的套件沒有更新。由後台啟動的通道（B1、C1）會自動恢復；從 2026-12-28 以前的版本更新時，第一次要由 `admin` 重新按啟動，之後才會自動恢復。更新後預設是安全模式，總覽會說明，請由 `admin` 按「知道了」。
5. 重啟後所有 Session 失效，大家需重新登入（這是正常的）。

**第一次升級到有兩步驟驗證的版本**：帳號與密碼不變，舊帳號會自動補上需要的欄位。`admin` 下次登入時必須完成[首次設定](#27-admin-首次設定兩步驟驗證)，請預留時間並帶著手機。子帳號照常以密碼登入。storage 若仍直接放在 root 擁有的 `backend/` 裡，服務無法建立主金鑰資料夾，後台會停止登入；請先依[第 2.3 節](#23-建立可寫目錄並設定權限)改用連結，或以 `MFA_SECRETS_DIR` 指定服務帳號可寫的位置。

出問題時 `git checkout` 回舊版本、重新安裝依賴並重啟（退回 2026-12-30 以前的版本會裝回停止維護的 bleach，只能暫時使用）；資料格式有變動時，用步驟 1 的備份還原。

### 退回沒有限時場次的版本

退回 2026-12-30 的版本時，要看這台主機有沒有建立過限時場次或指定過期限：

- **沒有**，第一次升級也已經確認過：資料格式相同，取件照常，可以直接退回。
- **有**，或紀錄遺失過而無法確認、還在等待確認第一次升級：那個版本看不懂新的格式，會停止所有取件（回 `503`）與客戶自拍，不分配新的取件碼，也不會改寫紀錄；相機照片照常保存。回到新版之後恢復原狀；舊版期間收到的照片沒有到達紀錄，會保存但先暫停取件，由 `admin` 在照片卡片指定期限後開放。不要為了讓舊版能取件而刪除 `storage/pickup_access.json` 或受保護資料夾裡的檔案：期限與停用會跟著消失。

### 退回沒有取件授權的版本

退回 2026-12-29 以前的版本時，**先停止公開取件與對外連線，回到新版之前不要重新開放**。舊版不認得暫停、停用與期限，也不能關閉取件頁，所以退版前要先讓所有取件碼失效。

1. 在後台停止 ngrok 或 Cloudflare Tunnel，並關閉 LINE 的 Webhook；用 nginx 或系統服務對外時，也停用對外的網站設定。確認從外面打不開 `/pickup`。
2. 停止服務，在 `backend` 資料夾以**目前的版本**執行：

   - Windows：`..\python\python.exe -m app.pickup_cli prepare-downgrade`
   - Linux（以服務帳號執行，環境變數要和服務相同，特別是 `MFA_SECRETS_DIR`）：`../.venv/bin/python -m app.pickup_cli prepare-downgrade`

   它先列出照片與各種授權的數量，輸入 `Y` 才執行：取消對外通道的啟動授權、暫停所有有效的取件，並清空給舊版使用的 `photo_codes.json`。照片、授權與歷史紀錄都不刪除。服務還在執行時會拒絕；顯示「沒有完成」時不要安裝舊版，處理後再執行一次。
3. 建立一份備份，另外保存受保護資料夾，再退回舊版。現場仍可拍照與保存照片。
4. **不要刪除** `storage/pickup_access.json` 與受保護資料夾裡的檔案。

舊版期間的限制：

- 舊版啟動時會替每一張照片產生新的取件碼，新拍的照片與自拍也有。這些碼在舊版可以取件，沒有停用與期限，**不要交給客人**；上面的指令擋不住區域網路的連線，請不要讓客人連到這台主機。
- 不能略過第 2 步。只有指令顯示「已完成」時，才確認原本的取件碼都已經從舊版使用的 `photo_codes.json` 移除；略過或沒有完成時，原本的取件碼（包含等待升級確認的，或先前更新失敗而留在裡面的）可能在舊版繼續有效，而且沒有期限。

回到新版時：

1. 啟動服務後先不要開放對外連線，在本機進入後台，看總覽與「照片」頁最上方的說明。
2. 退版前可以取件的照片都先暫停，原本的取件碼與期限不變；已停用與已過期的不會恢復。舊版期間拍的照片保留取件碼但先暫停：舊版沒有留下照片內容的紀錄，不能證明取件碼給出去之後照片沒有換過。舊版替既有照片補發的取件碼不採用。
3. 由 `admin` 確認並開放暫停中的照片，再重新啟動對外連線。

### 升級到有取件授權的版本，以及紀錄遺失後的復原

**升級前**

1. 停止服務並建立一份備份。確認 `storage/photo_codes.json` 還在：它是第一次升級時取件碼的唯一來源，損壞時服務會拒絕啟動，不會重新發碼。
2. `storage` 與 `MFA_SECRETS_DIR` 都要在本機磁碟（NTFS、ext4 或 XFS）。`MFA_SECRETS_DIR` 不進備份，請確認它不會被清理工具刪除。
3. 檢查照片所在的磁碟有沒有可靠的檔案改變時間，要顯示「OK 可以使用」。顯示「不能使用」時請換磁碟，否則同大小、同修改時間的照片替換看不出來：
   - Windows（在 `backend` 資料夾）：`..\python\python.exe -m app.file_times storage\incoming`
   - Linux（在 `backend` 資料夾，以服務帳號執行）：`../.venv/bin/python -m app.file_times storage/incoming`
4. 照[效能量測](../backend/benchmarks/README.md)在這台主機量一次。

**第一次啟動之後**

1. **既有照片的取件會先暫停**，取件碼都保留；新照片照常收下，自拍暫停受理。請避開活動時間升級，並在開放對外連線前完成下一步。
2. `admin` 登入（第一次要先設定兩步驟驗證），在「照片」頁按「確認是第一次升級」，選擇既有照片的期限，輸入密碼與新的驗證碼。原本的取件碼會恢復，之後不會再問。選擇不限期限時，新照片與自拍也一起恢復；指定期限時，請再到「取件場次」建立場次，或改為不限期限。
3. 這台主機**以前就用過**有取件授權的版本時，不要按：代表紀錄遺失，請照下面處理。還沒確認就要退回舊版時，取件碼仍是原本的。

系統怎麼分辨第一次升級、全新主機與資料遺失，見[設定參考](../docs/configuration.md#取件授權的檔案)。

**總覽顯示取件已暫停時**（紀錄遺失、還原到另一台主機，或只救回一部分檔案）

1. 先不要重新啟動或刪除檔案。知道原因、而且原本的檔案還在（例如搬移時漏了受保護資料夾）時，停止服務，把**同一個時間點**的檔案放回去再啟動；只放回較舊的一份仍會暫停。
2. 檔案救不回來時，照片與原本的取件碼都還在。由 `admin` 在「照片」頁確認照片正確，按「開放取件」；另外按「新照片可以取件」，之後收到的照片才會直接開放。兩者都要密碼與新的驗證碼，各做一次即可。
3. 開放前先想想有沒有刪除或停用過照片的取件碼：紀錄遺失後系統不知道，會和其他照片一起列為暫停。有疑慮的照片不要用「全部開放」，在照片卡片上單張開放。
4. 總覽問「可能是第一次升級，也可能是紀錄遺失」、而你知道是遺失時，不要按「確認是第一次升級」：在照片卡片上逐張開放，再按「新照片可以取件」。
5. 「歷史取件碼紀錄不完整」的提醒會留著，之後改發 8 碼，不影響取件。

### 退回沒有活動模式的版本

資料格式沒有改變，可以直接退回 `e4d20c5`，但**舊版會忽略安全模式**：服務當掉或主機斷電後，會依舊的規則自動恢復通道。不希望這樣時，退回之前先在後台停止通道，退回後需要時再由 `admin` 啟動。再更新回來時，第一次同樣要由 `admin` 重新啟動。

### 退回沒有使用權保護的版本

資料格式沒有改變，可以直接退回 `c835a8c`。退回前先確認總覽沒有系統參數設定檔的警告：舊版遇到損壞的設定檔會改用預設值，存取限制可能消失。先停止服務，確認沒有還原正在進行，而且 storage 旁邊沒有 `.storage.restoring.json`（有的話先用目前版本啟動一次，讓它處理完），再切換版本並啟動。退回後，服務執行中不可使用指令列還原，也不可執行 `first_run_setup.bat` 的清除（舊版不會檢查），也要自行確認只有一個服務程序。舊版不認得通道的備用停止紀錄：退回前若後台出現「紀錄無法寫入」，先修正到警告消失。`.storage.lock` 可以留著。

### 退回沒有再次驗證的版本

重要操作的再次驗證沒有改變任何儲存的資料。退回只有登入兩步驟驗證的版本（`ecfc3a3`）時，直接 `git checkout ecfc3a3`、安裝依賴並重啟：`admin` 登入仍需要驗證碼，已綁定的手機與復原碼照常使用。退回期間，重要操作只需要登入與密碼，新增帳號與連線設定只需要登入，子帳號也能啟動通道、清空照片與開啟公開相簿。

不要退到更早的版本；非退不可時，照下一節操作。

### 退回沒有兩步驟驗證的舊版

**這等同停用兩步驟驗證**：舊版會忽略帳號檔裡的相關欄位，只靠密碼登入，新版無法阻擋。請照順序操作：

1. 停止 ngrok 與 Cloudflare Tunnel，並關閉反向代理或防火牆上的對外連線。
2. 在環境變數檔以 `ADMIN_ALLOWED_NETWORKS` 把後台限制在可信任的區域網路。
3. 從外部網路確認打不開 `/login`，再 `git checkout` 舊版、安裝依賴並重啟。
4. 問題修正後更新回新版，確認 `admin` 登入仍需要驗證碼，才重新對外開放。

舊版可以直接讀取新版的 `accounts.json`，不必還原備份，照片與設定也不受影響。舊版改過密碼或帳號後，再更新時已開啟的兩步驟驗證仍然保留；在舊版期間新增的帳號會自動補上欄位。不要刪除 `.photobooth-secrets`，否則更新回來後手機驗證碼無法使用。

---

## 9. 監控

- 從可信的監控主機輪詢 `/health/live`（程序活著）與 `/health/ready`（storage 可寫、剩餘空間 ≥ `MIN_FREE_STORAGE_BYTES`、Watchdog 與背景工作正常；任一失敗回 503）。回應只列出各項是否正常，**不含剩餘空間**；要監看容量請直接量測磁碟，或由後台總覽查看。空間低於這個值時客人自拍會暫停，相機照片仍會寫入；低於 `LOW_STORAGE_WARNING_BYTES` 時後台總覽會先提醒。
- 告警條件：非 200、連線失敗、短時間內反覆重啟（`systemctl show photobooth -p NRestarts`）、storage 磁碟空間不足。
- 服務輸出到 journald 的內容已遮蔽取件碼與 LINE 使用者 ID，但 nginx 自己的 access log 仍含完整取件網址，請限制讀取權限，或對 `/download/` 與 `/api/photo/` 關閉 `access_log`。
- journald 的保留與空間上限由系統管理員設定（`/etc/systemd/journald.conf`）。應用程式自己的日誌檔總量上限約 12 MiB，在 storage 外、不會被備份。
- 長期觀察 CPU、記憶體、`backend/storage/` 成長、WebSocket 連線數、錯誤率與延遲；照片目前不會自動清除。

---

## Windows

Windows 範本尚未在實際的 Windows 服務環境驗證過，正式使用前請先在目標機器完整演練。

1. 依 `first_run_setup.bat` 的提示把 Windows embeddable Python 解壓到 `python\`，執行 `first_run_setup.bat` 安裝依賴（新機器選 Y；要保留原有資料選 N）。選 Y 之前必須先停止服務；清除與保留的項目見[清除上一場活動的資料](../docs/backup.md#清除上一場活動的資料)。
   2026-12-27 以前安裝的主機請再執行一次並選 N：嵌入版 Python 需要這次加入的路徑設定，才能執行 `python.exe -m app.…` 的指令。
2. 為服務帳號設定[第 2.4 節](#24-環境變數檔)的環境變數（系統內容 → 環境變數，或服務監督器的設定），不要寫進指令碼。
3. [`start-service.ps1`](start-service.ps1) 是非互動式啟動範本（單一 worker、只聽 `127.0.0.1`、埠讀 `PORT`），交給 Windows 服務監督器（例如 NSSM 或工作排程器）執行，並設定自動重啟、受限帳號與 stdout/stderr 輪替。依系統政策設定 PowerShell 執行原則。
   停止服務時要讓監督器先送 Ctrl+C，**並至少等 30 秒**。服務最多等進行中的下載 10 秒，逾時的下載會中斷，之後才保存與關閉。NSSM 預設只等 1.5 秒，必須另外設定：

   ```powershell
   nssm set 服務名稱 AppStopMethodConsole 30000
   nssm get 服務名稱 AppStopMethodConsole   # 應顯示 30000
   ```

   直接結束程序會被當成異常結束，安全模式下通道不會自動恢復；請在目標機器確認停止與重新開機的實際行為。監督器顯示「已停止」不代表正常停止：服務紀錄最後要有 `Application shutdown complete.` 與 `Finished server process`。工作排程器的「結束」會直接結束程序。
   GitHub 的 Windows service stop 檢查會在一次性主機上，用這些設定實際啟動與停止 Windows 與 systemd 的範本。這項檢查不能代替目標機器的確認。
4. 不要用互動式的 `start.bat` 當正式服務（它聽 `0.0.0.0`）。正式服務執行中再開 `start.bat` 會被拒絕。監督器請設定重試間隔與上限，例如 NSSM 的 `AppRestartDelay`。
5. `mfa-setup-code`、`reset-mfa` 與 `mfa-check` 要以**執行服務的同一個 Windows 帳號**執行（例如 `runas /user:服務帳號 powershell`），否則指令會拒絕執行。主金鑰資料夾只允許該帳號、SYSTEM 與 Administrators；服務改用別的帳號後，`mfa-check` 會指出權限不符。
6. 對外連線、`TRUSTED_PROXY_IPS` 實測、備份與救援流程與 Linux 相同，升級見下一節；指令裡的 `../.venv/bin/python` 換成 `..\python\python.exe`。

### Windows 服務的升級

更新套件只由升級指令負責。`start-service.ps1` 每次啟動只確認套件和鎖檔相同、bleach 已移除，**不會連網安裝**；不符合時不啟動，並在服務紀錄寫出缺少或不同的套件。

1. 依[升級](#8-升級)的步驟 1 建立備份，再停止服務。監督器有自動重啟時，先停用它。
2. 換成新版程式。保留 `python\`、`backend\storage` 與其他資料。
3. 以系統管理員開啟 PowerShell，在專案資料夾執行：

   ```powershell
   powershell -ExecutionPolicy Bypass -File deploy\upgrade-service.ps1
   ```

   它使用服務的同一個 `python\python.exe`，依序安裝鎖檔的套件、移除不再使用的套件、核對結果。你另外安裝的套件不會動到。
4. 看到 `Upgrade complete` 才啟動服務，並確認服務紀錄有 `Environment OK`、`/health/ready` 回 200。

顯示 `Upgrade NOT complete` 時，照片與設定沒有改變，但服務還不能啟動：

- 依畫面上的原因處理後重新執行，可以重複執行。服務還在執行、沒有網路、自行安裝的套件還需要 bleach 都會停在這裡。
- 要先恢復營運時，換回原本的程式檔，執行 `first_run_setup.bat`（需要網路），最後一步選 N 保留資料，再啟動服務。舊版主機沒有 `upgrade-service.ps1`，所以用這個方式。

---

## 容量與併發測試

在隔離測試機、測試 storage 和合成影像上進行，先記錄硬體、資料量與預期最大併發。可用 `python -m pytest -q tests/test_perf_thumbs.py tests/test_selfie_flow.py` 驗證既有並發與自拍流程，再以 HTTP 負載工具逐步增加公開讀取、管理上傳及合成請求，記錄 p95 延遲、錯誤率、CPU、記憶體和磁碟，依展場需求訂出通過門檻。不得使用正式客戶照片，也不要對正式服務做壓測。
