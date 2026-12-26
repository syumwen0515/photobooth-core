# 更新紀錄

由新到舊排列。每項決定的原因見 [`AGENTS.md` 的架構決策歷史](AGENTS.md#架構決策歷史)。

## 2026-12-27

**重要操作要再次驗證**
- 建立、還原、下載與刪除備份，匯出備份金鑰、系統重置、清空照片、批次刪除照片、開啟公開相簿、改密碼、存取限制與 Traffic Policy，每次都要輸入密碼與手機上新的驗證碼
- 新增或刪除帳號，以及啟動 ngrok 與 Cloudflare Tunnel、修改它們的設定、LINE 與防護參數的變更，驗證一次後 10 分鐘內不必重複；兩個範圍分開計算
- 啟動 ngrok 與 Cloudflare Tunnel、清空所有照片、開啟公開相簿改為只有 `admin` 可以執行；子帳號仍可停止通道、關閉相簿與刪除選取的照片
- 一次最多批次刪除 500 張照片，選取更多時會提示分批
- 沒有開啟兩步驟驗證的子帳號只需要密碼
- 新密碼最多 256 個字元；以前設得更長的仍可登入、驗證並改掉
- 系統參數的錯誤訊息只說明第幾項有什麼問題，不重複輸入的內容
- 備份金鑰的下載方式改變：`GET /api/admin/backup/{job_id}/key` 改為 `POST`，直接呼叫 API 的程式需要更新

**備份**
- 兩種備份改名為「活動資料備份」與「完整系統備份」，並說明兩者都包含活動參與者的照片；檔案格式不變，舊備份照常還原
- 每次授權只能下載一次，而且從頭開始：下載中斷後要再驗證一次，不必重新建立備份

**後台**
- 每個後台功能都登記了安全分類，沒有登記的一律拒絕；清單見[管理 API 安全分類](docs/admin-api.md)
- 手機上確認視窗與改密碼視窗的按鈕加高，比較容易點到

## 2026-12-26

**兩步驟驗證**
- `admin` 登入需要手機驗證器的驗證碼。第一次設定要在主機執行 `mfa-setup-code` 取得授權碼，只知道密碼的人無法搶先綁定
- 子帳號可在「安全 → 帳號」自行開啟；`admin` 可重設子帳號
- 每個帳號有 10 組復原碼，用其中一組登入後可以更換手機
- 改密碼、更換或重設後，其他裝置立即登出，包含開著的後台頁面
- 還原舊備份不會關閉目前的兩步驟驗證，也不會讓用過的復原碼重新生效
- 登出或取消登入後，還在處理中的帳號與安全設定變更不會再寫入
- 還原與服務第一次啟動同時發生時會互相等待；取不到鎖，或找不到主機原有的主金鑰資料夾時，不會還原
- 欄位格式錯誤的回應不再重複送出的內容，避免密碼或 Token 出現在錯誤訊息裡
- 新增伺服器指令 `mfa-setup-code`、`reset-mfa` 與 `mfa-check`；退回舊版的步驟見[部署指南](deploy/README.md#退回沒有兩步驟驗證的舊版)

**取件**
- 取件頁與取件原圖（含錯誤頁）不再留在瀏覽器或中間代理的快取；取件縮圖維持在客人的瀏覽器保存最多一天

**安裝、文件與底層**
- 安裝失敗時，`start.sh`、`start.bat` 與 `first_run_setup.bat` 會說明原因；Python 版本太舊時直接指出需要 3.12 以上
- 啟動設定有錯時一次列出全部問題；不影響啟動的錯誤寫進系統日誌
- 設定檔壞掉時，後台總覽會指出是哪一個，原檔保留在 `storage/damaged/`，不會被空白設定蓋掉
- 大量日誌的系統日誌與操作紀錄更新時間從約 3 秒降到 0.1 秒以內
- 沒有寫完整的相機照片不再發取件碼，會列在後台總覽
- 公開的 `/health/ready` 不再顯示剩餘空間；HSTS 預設不包含子網域（`HSTS_INCLUDE_SUBDOMAINS`）
- 操作紀錄可顯示與搜尋英文名稱
- 移除 `ENABLE_API_DOCS` 與打不開的 `/api/docs`；API 清單改放 [`docs/api.md`](docs/api.md)
- README 只留簡介、快速開始與常見操作，其餘移到 `docs/`

**登入與登出**
- 自己按登出時，登入頁不再誤顯示「登入已過期」

**備份、還原與重置**
- 備份檔在期限內可重複下載；密碼打錯不會再停止建立中的備份
- 還原前先檢查空間，逾時會說明原因；備份、還原與重置不會同時執行

**照片管理與模板編輯器**
- 後台照片可看大圖、下載原檔、多選刪除、拖曳上傳
- 模板可設定是否顯示給客人並調整順序；編輯器支援觸控多選、復原與重做
- 首頁相簿照片從縮圖位置連續放大
- 電腦版後台選單的分類加上細框與底色

**後台操作防呆**
- 進入後台時先顯示載入畫面，確認帳號權限後才顯示選單；子帳號不會再閃過不能看的頁面
- 刪除類視窗預設停在「取消」並寫明張數與後果
- 設定讀取失敗時可重試，讀到之前不能儲存
- 按「上一頁」回到剛才的後台頁面；上傳中關閉分頁會提醒

## 2026-12-25

- 小字放大並加深；首頁相簿可放大並自動更新；公告關閉後，內容改變才會再出現
- 外網通道意外中斷會自動重試，服務重開後自動恢復；LINE 憑證儲存時先驗證
- 客人自拍可調整相簿照片的裁切位置、找回上一張照片；共用平板可切換語言
- 送出的頁面自動壓縮並混淆前端程式碼

## 2026-12-24 以前的功能累積

- 管理員登入 / 登出 / Session 管理（5 次失敗鎖定 10 分鐘）
- 帳號管理（新增 / 刪除 / 改密碼，密碼最短 12 字元；改密碼使用頁內 Modal + 密碼遮罩 + 確認欄位，不使用明碼 `prompt()`）
- 首頁底圖上傳 / 刪除（自動輸出 JPEG + WebP 雙格式）
- 管理員上傳 / 移除網站圖示（PNG 或 ICO，最大 1 MB；iPhone 主畫面圖示自動產生；未設定時 `/favicon.ico` 回傳 204）
- 首頁文字客製化（主標題 / 副標題 / 中段文字 / 字型）
- 首頁聖誕雪花特效：隨機飄落、停留約 3 分鐘底部積雪到上限（視窗高約 5%，最高 44px）；不攔截點擊、離開畫面或分頁隱藏時暫停、「減少動態」時只顯示靜態積雪。後台「網站 → 首頁內容」的「首頁文字」可選自動（12/1～1/6）／一律開啟／關閉
  - 堆雪人彩蛋：按住積雪左右拖動會滾出雪球（吃掉經過的積雪，半徑最多約視窗高 5%），雪球不是正圓、滾動時跟著轉。把小雪球拿到大雪球上方放開，會受重力掉下去，正好落在頂上才疊上去（帶一點下沉回彈），擦到邊或太大就從旁邊滑落；疊兩到三顆就融成一個雪人（仿 Claude 的雪人彩蛋：同色扁平雪層、柔軟相連的輪廓、平底、灰色小眼睛、由粗到細的胡蘿蔔鼻子、灰色 Y 字樹枝手；落定後手從身體裡伸出、眼睛彈出、鼻子伸長，電腦版眼睛和鼻子會跟著滑鼠轉）。只有按在積雪或雪球上才會攔下手勢，按鈕與其他區域照常點擊、捲動；雪人只存在這次瀏覽，沒有教學提示
- 自訂字型上傳（TTF / OTF / WOFF / WOFF2，最大 20 MB，**支援多選批次上傳**，可在字型選單選用）
- 相機照片自動監聽（Watchdog）
- WebSocket 即時推播到管理後台（連線管理使用 set，斷線移除 O(1)）
- 取件碼自動指派（6 碼，去除易混淆字元 0/O/1/I）
- 照片取件頁面（`/download/{code}`）
- 網頁取件（`/pickup`）：不經 LINE，直接在網頁輸入取件碼領取照片；首頁有入口
- 縮圖快取系統（480px WebP，`storage/thumbs/`，新照片預先生成、缺少時按需生成；以 `FileResponse` 串流回傳；刪除/清除照片時同步移除管理端與公開縮圖兩份快取）
- LINE BOT 整合（Webhook / 輸入取件碼查詢）
- ngrok 外網連線（API + 管理 UI）
- Cloudflare Tunnel 對外發布（快速／具名通道、後台下載 cloudflared、真實客人 IP）
- 系統一鍵重置（僅 `admin`；清除所有照片與縮圖、取件碼、底圖、首頁文字、公告、Gallery／自拍設定與模板、自訂字型、網站圖示、LINE、ngrok 與 Cloudflare Tunnel 設定；帳號不受影響）
- 後台加密備份（僅 `admin`；每份備份配一把專屬 `.pbkey` 金鑰，伺服器不保存金鑰）與上傳還原（維護模式、完整解密驗證、保留還原前資料），詳見[備份與還原](docs/backup.md)
- 管理後台「開啟資料夾」快速開啟 incoming 目錄（跨平台；僅本機存取可用，ngrok 等遠端連線自動隱藏按鈕並由後端 403 雙重封鎖）
- 管理後台為左側選單 + 總覽頁，功能分 5 組（活動現場 / 網站 / 連線 / 安全 / 系統）
- 活動統計頁：每日拍攝張數、取件率、自拍與版型使用次數（從更新後開始累計；`admin` 可歸零）
- 總覽在儲存空間不足前先提醒（預設剩 2 GiB，可在「維運參數」調整）
- 首頁公開相簿可點照片放大（仍是有浮水印的縮圖），照片從縮圖的位置連續放大、關閉時縮回去；每 60 秒更新、分批載入
- 後台照片可看大圖（取件碼、拍攝時間、下載原檔）、多選刪除；電腦可把照片拖進頁面上傳
- 模板可設定是否顯示給客人並調整順序；編輯器支援觸控多選、復原與重做（電腦可用 Ctrl／⌘+Z）
- 登入頁：顯示密碼、深色模式、說明登入失敗與被登出的原因，登入後回到原本的後台頁面
- 公開相簿可逐張設為不公開（照片與取件不受影響）
- 自拍頁可只重拍其中一張、顯示隱私告知；共用平板用 `/app?kiosk=1` 開啟時，閒置會自動回到開始畫面
- 管理後台深/淺色模式切換（CSS variables + `data-theme`，偏好存 `localStorage`）
- 管理後台多語系（正體中文 / 英文，`data-i18n` 屬性 + `TRANSLATIONS` 物件，偏好存 `localStorage`）
- **全頁面多語系擴展**（login / index / download 全部支援 zh-TW / en；自動偵測 `navigator.language`，`zh` 開頭→繁中，其餘→英文；`localStorage('pb-lang')` 跨頁持久化，admin.html 手動切換後其他頁面跟隨）
- login.html / download.html UI 改版（移除 Tailwind CDN；統一 frame-corner / vertical-label 視覺語言）
- 公開相簿（首頁向下捲動切換；scroll-snap 兩區塊設計）
- 公開相簿 縮圖保護（Canvas + 浮水印 + 480px 低解析度；前端攔截只降低一般另存便利，不能阻止使用者擷取已傳至瀏覽器的資料）
- 取件頁下載流程（`<img>` 顯示縮圖，fetch 下載原圖；**下載按鈕優先使用 Web Share API**，iOS 15+ / Android 86+ 可直接分享或存入相簿；不支援時使用 blob URL 下載）
- 取件頁下載進度條（`ReadableStream` 逐塊讀取；有 `Content-Length` 顯示 0–100% 進度條；無則顯示 shimmer 動畫 + 已接收 bytes；完成後自動淡出；**Web Share API 僅在觸控設備觸發**，桌機直接下載不跳分享視窗）
- 取件頁照片顯示修正（`<img>` + WebP/JPEG 自動切換 + ngrok 攔截繞過）：`<img>` 取代 canvas + blob URL；`/api/photo/{code}/thumb` 依 `Accept` header 自動回 WebP 或 JPEG；預覽圖改用 `fetch()` 載入並帶 `ngrok-skip-browser-warning: 1` header（ngrok free tier 對子資源也可能回 HTML 警告頁），下載按鈕同步修正；`-webkit-touch-callout: none` 阻止 iOS 長按儲存
- 公開縮圖浮水印（Server-side Pillow 斜向重複浮水印；快取以 MD5 hash 命名，避免中文檔名相容問題）
- Gallery 相片動畫（相片載入後 stagger 淡入 + scale 放大進場；hover 輕微浮起；gallery header 滑入動畫）
- **Gallery 管理後台控制**（管理員可開啟/關閉 Gallery 區塊；可自訂浮水印文字最多 40 字元；浮水印變更後伺服器自動清除公開縮圖快取，前端以 `?v={wm_version}` query 參數同步使瀏覽器快取失效）
- 並發刪除防護（`list_incoming` / `get_gallery_list` 的 `stat()` 逐項 try/except，避免並發刪除導致 500）
- **管理員網頁上傳照片**（管理後台照片 tab 新增「上傳照片」按鈕；支援多選 JPG / PNG / WebP，最大 50 MB；自動產生安全檔名（timestamp + 清除特殊字元）並立即指派取件碼；上傳完成後即時插入照片卡片並廣播 WebSocket，`prependIncomingCard` 加冪等防護避免 Watchdog 重複廣播造成雙卡片）
- **全域佇列上傳 + 右下角懸浮進度視窗**（前端全域 `_uploadQueue` + `_drainUploadQueue` 最多 2 線程並發消化；第一次點擊立即啟動 2 個 worker，第二次點擊（有上傳進行中）只追加到同一佇列等待，不再開啟新的 pool；後端單檔端點讓每個請求有獨立 `onUploadProgress` 回調；右下角懸浮面板逐檔顯示即時進度條、完成打勾（綠）/ 失敗顯示重傳按鈕（紅色循環箭頭，hover 旋轉）；**有失敗未處理時不自動關閉**（`data-upload-failed` 屬性標記，重傳後清除）；全部成功或取消後 3 秒自動收起；點 ✕ 有上傳進行中時跳出確認提示，確認後清空佇列並透過 `AbortController` 中止所有進行中請求）
- 取件頁面模板快取（`download.html` 改用 `get_html()` 記憶體快取，不再逐次讀磁碟）
- 浮水印字型備援強化（`_wm_font()` 新增 `msyh.ttc` / `simsun.ttc`，確保無日文語言包環境仍可渲染中文）
- 浮水印字型支援 Linux 繁體中文（字型候選清單移至 `config.py` 的 `WM_FONT_CANDIDATES`，新增 Noto Sans CJK / WenQuanYi / Droid Fallback 與 `fc-match :lang=zh-tw` 動態備援；`_wm_font()` 加 `lru_cache`）
- 浮水印字型變更自動清除公開縮圖快取（啟動時比對 `storage/thumbs/wm_font.marker`；`wm_version` 改含字型路徑，瀏覽器快取同步失效；修正安裝 CJK 字型後重存相同文字仍顯示方塊的問題）
- IP 速率限制記憶體清理（`_session_cleanup_task` 每小時一併清理取件、版型、登入與自拍的孤兒鍵）
- 登入以 Axios `application/json` POST 提交；表單不使用原生 `method` / `action`
- CSP header 全面強化（補齊 `default-src`、`script-src`、`style-src`、`font-src`、`img-src`、`connect-src`、`form-action`，消除 ZAP 的 4 個 Medium CSP 警告）
- Axios 由本服務提供（固定版本 1.22.0，隨頁面送出），登入與後台不依賴外部 CDN
- 密碼雜湊比較改用 `hmac.compare_digest()`（消除 timing side channel，CWE-697）
- `delete_bg` / `delete_font` 消除 TOCTOU 競態（先 exists() 再 unlink() 改為直接 unlink() + 捕捉 FileNotFoundError，CWE-367）
- LINE API 呼叫設定 10 秒 timeout（防止 LINE 服務無回應時 worker 永久掛起）
- **ZAP 弱點掃描全面修補**（ZAP by Checkmarx，2026-06-04 掃描結果）
  - **CSP `style-src 'unsafe-inline'` 最小化**（Medium/High）：這是 2026-06-04 原始掃描的修補記錄，當時涵蓋 4 個模板與 111 個 `style=""` inline attribute；`index.html` 移除 Tailwind Play CDN，公開頁面改用 nonce。後續新增的 `/app` 也使用公開頁面的 nonce CSP（且僅該路徑允許同源相機）；目前共有 6 個 HTML 頁面模板。`/admin` 路徑保留 `'unsafe-inline'`（Tailwind Play CDN 動態注入 `<style>` 的必要條件，頁面仍要求管理員 Session）。**此例外已移除**：`admin.html` 現在不載入 Tailwind CDN，全站皆無 `unsafe-inline`
  - **SRI 缺失修補**（Medium/High）：Tailwind Play CDN 為動態 JIT CDN，回應內容不固定無法計算 SRI hash；從 `index.html` 移除解決根本問題
  - **CSRF 防護**：登入及管理端狀態變更須提供與 Cookie 綁定的 CSRF token；有 Origin 時也會驗證。login form 由 axios 提交，不使用原生 `method`／`action`
  - **跨域 JS 來源消除**（Low/Medium）：`index.html` 移除 Tailwind CDN 後，公開頁面不再載入外部 JS（當時 admin.html 保留 Tailwind CDN，之後已移除）
- **admin.html 互動功能回歸修復**（ZAP 修補後遺症）：ZAP 修補將 `style="display:none"` 移至 CSS 規則後，JS 中 `element.style.display = ''` 無法再顯示元素（空字串只清除 inline style，CSS 規則仍生效）；修復：`#gallerySettingsMsg` 的顯示改為 `style.display = 'inline'`；`showUploadPanel()` 的可見性判斷改用 `getComputedStyle(panel).display === 'none'`，且改為 `style.display = 'block'`
- 後台操作防呆：刪除類視窗預設停在「取消」並寫明張數與後果；設定讀取失敗時顯示「重試」，讀到之前不能儲存；文字超過上限時說明超過幾個字；錯誤訊息保留到手動關閉或重做同一個操作
- 後台「上一頁」回到剛才的頁面（有未儲存的變更會先詢問），視窗開著時只關閉視窗；上傳中關閉分頁會提醒
- 照片、首頁底圖與網站圖示共用右下角的上傳進度；其他管理員刪除照片時畫面同步更新
- 模板透明槽位偵測與客人自拍合成（`/app`）、左右對稱版型
