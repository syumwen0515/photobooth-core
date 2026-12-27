# 安全性設計

| 機制 | 說明 |
|------|------|
| 密碼雜湊 | **PBKDF2-HMAC-SHA256**（260,000 rounds + 隨機 salt）；舊 SHA-256 帳號於下次登入時自動靜默升級；雜湊比較使用 `hmac.compare_digest()`（恆定時間，消除 timing side channel）|
| 兩步驟驗證 | `admin` 必須開啟，子帳號可自行開啟，見[兩步驟驗證](#兩步驟驗證) |
| 再次驗證 | 重要操作要再輸入密碼與新的驗證碼，見[重要操作的再次驗證](#重要操作的再次驗證) |
| 預設拒絕 | 每個路由都要登記安全分類，沒有登記的一律拒絕，見[管理 API 安全分類](admin-api.md) |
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
| API 文件頁 | 不提供（`/api/docs`、`/api/redoc`、`/api/openapi.json` 都不存在） |
| 路徑驗證 | 所有檔案操作透過 `validate_filename_safety` + `Path.resolve().relative_to()` 雙重防護 |
| XSS 防護 | 前端照片卡片 filename 以 HTML escape + `data-*` 屬性 + 事件委派處理；**全頁面所有事件綁定改用 `addEventListener`（已移除所有 `onclick=`、`onchange=` 等 attribute 形式 inline handler）**；CSP Level 3 `script-src 'nonce-*'` 封鎖所有 attribute handler，動態生成元素改用 `data-uid` + delegation |
| 公告 Markdown 安全 | 公告以 CommonMark 與表格擴充語法渲染，公開 API 僅回傳經 HTML tag／attribute／protocol allowlist 清理的結果；原始 HTML 亦會通過清理，管理端寫入 API 限制 800 字並受 Session、CSRF 與 Origin 保護 |
| 密碼輸入遮罩 | 改密碼透過頁內 Modal（`type="password"` 欄位）完成，不使用原生 `prompt()`（明碼顯示）|
| 安全標頭 | `X-Content-Type-Options`、`X-Frame-Options: DENY`、`Referrer-Policy`、`Permissions-Policy`（僅 `/app` 設 `camera=(self)`，其他路徑為 `camera=()`）；HTTPS 環境下另加 `Strict-Transport-Security`（預設只套用目前的網域，`HSTS_INCLUDE_SUBDOMAINS=true` 才包含子網域） |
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
| 取件的瀏覽器快取 | `/download/{code}` 與 `/api/photo/{code}`（含 404、429 等錯誤）一律 `Cache-Control: private, no-store, max-age=0`，原圖與取件頁不留在瀏覽器或中間代理的快取。例外是取件縮圖 `/api/photo/{code}/thumb`：`private, max-age=86400`，只存在該瀏覽器最多一天，重新開啟取件頁不必再下載。風險：共用裝置的瀏覽器快取可能留有 480px 縮圖，照片刪除後同一台裝置一天內仍可能看得到；中間代理不會保存，縮圖的錯誤回應也不快取 |
| 縮圖快取命名 | 公開縮圖以 `MD5(filename)` 命名（`pub_<hash>.webp` 或 `pub_<hash>.jpg`，依 `Accept` 格式協商），避免中文/特殊字元檔名在 Windows 路徑比對不一致；Pillow 讀圖改用 BytesIO，避免 Unicode path 相容問題 |
| 取件碼生成 | 使用 Python `secrets.choice()`（CSPRNG）生成 6 碼取件碼，確保攻擊者無法從已知碼推算後續碼；`random.choices()`（梅森旋轉，非密碼學安全）已移除 |
| 敏感 Token 環境變數注入 | `NGROK_AUTHTOKEN`、`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN` 均支援環境變數覆蓋，優先序高於 JSON 落盤設定；建議展場生產部署時以環境變數注入，不將 Token 存入 `storage/` 明文檔 |

## 管理 API 的 CSRF 防護

瀏覽器已自動取得 token。其他 API 客戶端須維持 Cookie，先 `GET /api/auth/csrf`，以回傳的 `token` 作為 `X-CSRF-Token` 發送登入 `POST /api/auth/login`；登入後再取得一次 token，後續管理端 POST／PUT／PATCH／DELETE 和登出皆須攜帶。沒有 Origin 的非瀏覽器客戶端同樣需要 token；有 Origin 時也必須符合允許來源。請勿在 URL 或日誌記錄 token。

## 兩步驟驗證

後台帳號在密碼之外，再以手機驗證器 App 的 6 位數字（TOTP，RFC 6238）確認身分。`admin` 必須開啟、不能關閉；子帳號可在「安全 → 帳號」自行開啟或關閉。

> **兩步驟驗證不等於傳輸加密。** 它不會加密瀏覽器與伺服器之間的內容。
>
> - 從外部網路使用後台**必須**經過 HTTPS（nginx、ngrok 或 Cloudflare Tunnel，並設定 `SECURE_COOKIES=true`）。
> - 在區域網路以 `http://` 開後台時，同一個網路的人可能看到密碼、驗證碼、設定金鑰、復原碼與登入 Cookie，並直接拿 Cookie 使用後台，兩步驟驗證擋不住。首次設定與日常管理請用 HTTPS 或 SSH 通道，不要在客人也能連的 Wi-Fi 上用 HTTP 登入後台。

**首次設定**：只有密碼時，`admin` 看不到 QR code。必須在主機上執行指令取得一次性的設定授權碼（15 分鐘有效），因此只取得密碼的人不能搶先綁定自己的手機。步驟見[部署指南](../deploy/README.md#27-admin-首次設定兩步驟驗證)。

**驗證碼**：接受前後各 30 秒的誤差；每一組只能使用一次，服務重開後也一樣。提示「已經使用過」時，等驗證器產生新的一組。

**復原碼**：每個帳號 10 組、各用一次，只在產生時顯示。用復原碼登入後 15 分鐘內，可以憑密碼更換一次手機，不必再用掉一組，所以剩最後一組時仍能換手機。這項授權只限更換自己的手機，並綁定當次登入。

**次數限制**（驗證碼、復原碼與設定授權碼分開計算，暫停驗證碼時仍可使用復原碼）：

| 項目 | 同一來源 IP | 同一帳號合計 |
|---|---|---|
| 驗證碼 | 錯 5 次暫停 10 分鐘 | 1 小時內錯 10 次暫停 1 小時 |
| 復原碼 | 錯 5 次暫停 10 分鐘 | 1 小時內錯 100 次暫停 1 小時 |
| 設定授權碼 | 錯 5 次暫停 10 分鐘 | 同一組累計錯 20 次作廢 |

復原碼以 PBKDF2-SHA256（600,000 次、每組不同的 salt）保存。核對在背景執行緒進行，一次一個、最多 4 個排隊，超過時請對方稍後再試，因此不影響客人拍照與取件。

**保存方式**：驗證器金鑰以 AES-256-GCM 加密後存在 `accounts.json`，並綁定該帳號。主金鑰在 storage 以外的 `MFA_SECRETS_DIR`，不進備份。Linux 上資料夾必須是 `0700`、檔案 `0600` 且屬於服務帳號；Windows 只允許服務帳號、SYSTEM 與 Administrators。權限不符時服務不會自動修改，而是停用相關功能並在日誌與總覽說明。

**發生問題時不會略過驗證**：

| 狀況 | 結果 |
|---|---|
| 主金鑰遺失或損壞 | 驗證碼停用，只能用復原碼登入，或在主機上重設。不會自動產生新金鑰蓋掉舊的 |
| 受保護資料夾不安全 | 停止所有後台登入與帳號、敏感設定的變更（503） |
| 帳號檔讀不出來 | 後台一律回 503，不使用舊資料 |

以上狀況都不影響客人拍照、取件與相機收件。

**登入撤銷**：每個帳號有登入版本。改密碼，以及開啟、更換、關閉或重設兩步驟驗證，都會讓舊的登入失效，頁面、API 與原始照片立即拒絕。開著的即時更新連線在幾秒內關閉，伺服器指令的重設也一樣。帳號、存取限制、備份還原、重置與連線憑證等敏感變更，在寫入的同一刻確認這個登入仍然有效：先登出，還沒完成的變更就不會寫入；已經開始寫入，登出會等它完成。登出只影響目前的瀏覽器，不影響同一帳號的其他裝置。備份、還原、重置與刪除照片開始之後，登出不會中止它們。

登入途中的憑證也一樣：等待核對時過期、按了取消、重新登入，或主機上產生了新的設定授權碼，都不能再完成登入或設定；伺服器剛處理完、瀏覽器還沒收到回應時取消，換到的登入或設定憑證也一起失效。憑證在核對完成前失效，驗證碼與復原碼不會被用掉；核對成功之後才取消或登出，已經用掉的不會恢復。

**錯誤回應**：欄位格式錯誤（422）只說明哪個欄位有什麼問題，不重複送出的內容；只有列在允許清單的錯誤類型會顯示原因，其他一律是固定文字。錯誤訊息中如果有已設定的 LINE、ngrok（包含 Traffic Policy 裡的密碼）或 Cloudflare 憑證，會先遮蔽。遮蔽以目前設定的內容比對，少於 6 個字的密碼不會遮蔽。

## 重要操作的再次驗證

登入時的兩步驟驗證不算在內：執行下列操作要再輸入密碼，加上驗證器目前的 6 位數字。每個端點的分類見[管理 API 安全分類](admin-api.md)。

| 類別 | 操作 |
|---|---|
| 每次都要 | 建立、還原、下載備份；刪除已建立的備份；匯出備份金鑰；系統重置；刪除還原前資料；清空照片；批次刪除照片；開啟公開相簿；修改密碼；修改存取與來源限制；修改 ngrok Traffic Policy；更換、關閉或重設兩步驟驗證；重新產生復原碼 |
| 「帳號管理」10 分鐘內免重複 | 新增、刪除帳號 |
| 「連線與防護設定」10 分鐘內免重複 | 啟動 ngrok 與 Cloudflare Tunnel、修改它們的設定、下載 cloudflared、LINE 憑證、登入限制與其他防護參數 |

- 是否通過只記在伺服器記憶體，並綁定當次登入、帳號與登入版本、範圍。瀏覽器只會收到「需要驗證」的說明，送出自稱已驗證的欄位沒有作用。
- 10 分鐘從通過的那一刻起算，操作不會延長；兩個範圍不共用，也不跨裝置。登出、登入過期、改密碼、變更兩步驟驗證、刪除帳號、還原備份或服務重開後立即失效。
- 需要一段時間的操作（例如向 LINE 確認憑證、下載 cloudflared）在寫入的當下再確認一次，期間登出或過期就不會寫入。
- 每次驗證用掉一組驗證碼，連續做兩件「每次都要」的操作，要等驗證器產生下一組。復原碼只能用來登入、更換手機，以及關閉、重設與重新產生復原碼。
- 沒有開啟兩步驟驗證的子帳號只需要密碼。再次驗證不會增加帳號的權限：啟動通道、清空照片與開啟公開相簿只有 `admin` 可以執行。
- 降低風險的操作維持方便：停止通道、關閉公開相簿、取消建立中的備份、刪除單張照片只需要登入（取消備份僅 `admin`），都會寫入操作紀錄。
- 子帳號刪除照片，10 分鐘內單張與批次合計最多 50 張，也不能刪除最後一張；超過時整批拒絕，一張都不刪。依帳號計算，換裝置或重新登入不會重新計算。`admin` 不受限制，但批次刪除與清空仍要再次驗證。
- 服務重新啟動或通道中斷時，會自動恢復 `admin` 先前啟動、沒有手動停止的通道，這個過程不需要再次驗證。下列情況不會自動恢復，要由 `admin` 重新啟動：
  - 啟動之後改過 Token、網域、埠、ngrok 防護規則，或後台的存取與來源限制
  - 換了主機，或以備份還原到新主機（啟動授權不在備份裡）；在同一台還原時，只有備份裡的上述設定不同才會失效
  - 設定檔損壞、`admin` 沒有兩步驟驗證、主金鑰無法使用或本機服務沒有回應：會重試，都失敗後停止並顯示警告
- 自動恢復的成功、失敗與授權失效都寫入操作紀錄，操作者顯示為「(系統)」。
- 系統參數依送出的欄位採用最嚴格的分類，有不認得的欄位就整筆拒絕。
- 下載備份時，瀏覽器不能在網址附上密碼，所以先驗證，再允許同一個登入在 1 分鐘內下載那一份一次。已經開始的下載不受 1 分鐘影響；中斷後要再驗證，並從頭下載。

**目前的限制**

- 即時轉送的釣魚網站仍能騙到當下的驗證碼，登入前請確認網址。
- 被偷走的登入 Cookie 在登出、撤銷或過期前仍可使用。它不能執行需要再次驗證的操作，除非使用者剛通過某個範圍的再次驗證、10 分鐘還沒到；其他操作（例如停止對外連線、逐張刪除照片、修改首頁、關閉公開相簿）仍然可以執行。
- 沒有開啟兩步驟驗證的子帳號只靠密碼保護。
- 能以服務帳號或系統管理員身分在主機執行程式的人，可以讀取主金鑰或重設帳號。
- 刪除張數的限制只在記憶體中，服務重開後重新計算；好幾個子帳號一起刪除時各自計算，合計可以超過 50 張，但不能刪除最後一張。每次刪除都寫入操作紀錄。
- 停止時若紀錄寫不進磁碟，通道仍會停止，後台會顯示警告並持續重試；警告消失前重開服務，可能會再次啟動
- 錯誤次數只在記憶體中，服務重開後重新計算。設定授權碼的累計次數除外。
- 主機時間誤差超過約 30 秒時驗證碼會失敗，要先校正主機時間；當下可以改用復原碼。

## 掃描探測限制

變數與預設值見[設定](configuration.md#掃描探測的變數)。

同一來源在滑動視窗內達到門檻後，會暫時封鎖所有 HTTP 請求並回傳 429 和 `Retry-After`；用瀏覽器開啟時顯示說明頁與剩餘時間。敏感路徑（預設 5 次）與不存在的網址（未匹配路由的 404，預設 30 次）分開計數，後者可能只是客人打錯字。瀏覽器與手機自動索取的圖示、`manifest.json` 等檔案不計入。已登入後台的人不計數，也不受同一個 IP 的封鎖影響。敏感路徑在封鎖前回傳 404；有效路由本身回傳的 404、已掛載靜態目錄及 `/.well-known` 不計入一般 404 探測。巢狀敏感比對預設只針對路徑結尾 `/.env`、`/.git/config`、`/.git/head`，並排除已匹配路由、已掛載靜態目錄與 `/.well-known`；不會偵測所有巢狀變體。WebSocket 連線不受此 HTTP middleware 影響。封鎖依 IP 計算，共用 IP 的使用者可能一併受影響；狀態僅保留於單一程序記憶體，重啟後清除，多 worker 不共用。

此 middleware 套用於所有 HTTP 請求，不只 API：包括首頁、`/app`、`/login`、`/admin`、`/download/{code}`、API 與靜態檔案。來源 IP 達封鎖門檻後，其後所有 HTTP 請求（即使是有效頁面或 API）都會收到 429；這是掃描探測的暫時封鎖，不取代各路由本身的登入、取件碼、CSRF 或速率限制。它不處理 WebSocket，WebSocket 仍由獨立的來源、Origin 與 Session 檢查保護。自訂 `SCAN_SENSITIVE_PATHS` 時避免將有效路由列入，因直接命中敏感清單會在路由處理前回傳 404。

來源 IP 採用既有 `TRUSTED_PROXY_IPS` 規則：只有直接連線來自可信代理時才讀取 `X-Forwarded-For`，並從**右邊**往左取第一個不是可信代理的位址（最左邊的值客人可以自己填，不採用）。啟動腳本及手動 Uvicorn 命令使用 `--no-proxy-headers`，避免 Uvicorn 先改寫 `request.client`；其他部署方式也必須停用上游對 ASGI client 的改寫，並只將確定可信的直接代理 IP 加入 `TRUSTED_PROXY_IPS`。代理覆寫或附加客人 IP 都可以，但不能原樣轉送客人送來的值，否則 IP 可被偽造；多層代理須把每一層都列入 `TRUSTED_PROXY_IPS`，否則所有客人會共用內層代理的 IP。

`--no-proxy-headers` 也會停用 Uvicorn 對 `X-Forwarded-Proto` 的處理：TLS 由代理終止時，應確認代理正確處理應用程式的絕對 URL／轉址（例如必要時改寫 `Location`），並設定 `SECURE_COOKIES=true`。觸發封鎖時僅記錄一次來源識別碼、路徑和封鎖時間；到期狀態由定期清理任務移除。

## 系統日誌

服務的日誌除了照常輸出到終端機（systemd 下進 journald），也會寫一份到 `backend/logs/photobooth.log`（`LOG_DIR`），超過 `LOG_FILE_MAX_BYTES`（預設 2 MiB）自動輪替，保留 `LOG_FILE_BACKUP_COUNT`（預設 5）份舊檔，總量上限約 12 MiB。

- `admin` 可在後台「系統 → 系統日誌」依等級、關鍵字篩選，往回載入更早的紀錄、每 5 秒自動更新，並以目前的條件下載成 `.log` 檔。
- 寫入日誌檔前就會遮蔽密碼、Token、Cookie、`Authorization`、LINE／ngrok 憑證（環境變數與後台儲存的值）和網址中的取件碼（`/download/…`、`/api/photo/…`）；讀取時會再遮蔽一次。IP 位址預設顯示為 `203.0.x.x`，可取消勾選「遮蔽 IP」查看完整位址。終端機／journald 的輸出也套用同一套遮蔽，並遮蔽 LINE 使用者 ID；更新前已寫進 journald 的內容不會變動。
- 下載日誌會以 WARNING 記錄是誰下載的；後台讀取日誌本身的請求不寫入日誌檔，避免自動更新洗版。
- 日誌檔在 storage 以外，不會被備份，也不會被系統重置清除。目錄無法寫入時服務照常啟動，後台會顯示原因；也可用 `LOG_FILE_ENABLED=false` 關閉，只留 journald／主控台輸出。

## 後台操作紀錄

`admin` 可在後台「安全 → 操作紀錄」查看誰、何時、從哪個 IP 做了哪些後台操作，可依帳號、結果（成功／被拒絕／失敗）與關鍵字篩選，往回載入更早的紀錄，並下載成 CSV（Excel 可直接開啟，操作名稱有中文與英文兩欄）。

- 記錄：登入（成功、密碼錯誤、被暫停，含輸入的帳號）、登出、所有會改變設定或資料的後台操作，以及下載備份檔、備份金鑰、系統日誌與操作紀錄本身。一般瀏覽不記錄；ngrok 防護規則的「檢查」不記錄。
- 已登入帳號被權限、CSRF 或 IP 白名單擋下也會記錄成「被拒絕」；未登入的請求不記錄（交給系統日誌與掃描偵測）。
- 不記錄送出的內容（密碼、Token 不會出現在紀錄裡），只記操作名稱、網址中的參數（例如被刪除的帳號、照片檔名）與少數補充說明（例如系統參數改了哪些項目）。
- 紀錄檔是 `LOG_DIR/audit.log`（每行一筆 JSON），在 storage 以外：不會被備份、還原或系統重置清除，所以重置與還原本身也留得下紀錄。超過 `AUDIT_LOG_MAX_BYTES`（預設 2 MiB）輪替，保留 `AUDIT_LOG_BACKUP_COUNT`（預設 9）份舊檔，總量上限約 20 MiB。
