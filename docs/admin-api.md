# 管理 API 安全分類

每個「方法 + 路由」都登記在 `backend/app/route_security.py` 的 `ROUTES`。沒有登記、處理函式不符，或應該再次驗證卻沒有接上的路由，伺服器一律回覆 403，不會執行，並寫入系統日誌；標示「每次」的路由即使接上了，沒有真的通過驗證也不會送出成功的回應。`tests/test_route_security.py` 也會失敗。公開功能（首頁、自拍、取件、相簿、LINE Webhook 等）同樣要登記，列在 `ROUTES` 的「公開」一段，用法見 [API 端點](api.md)。

下表由程式產生，在 `backend/` 執行 `python -m app.route_security` 後取代。各欄的意思：

- **帳號權限**：「僅 `admin`」以外的帳號一律 403，再次驗證不會改變帳號的權限。修改密碼時，子帳號只能改自己的。
- **再次驗證**
  - 每次：每個請求都要附上密碼與一組還沒用過的驗證碼，通過後只能用在這一個請求。沒有開啟兩步驟驗證的子帳號只需要密碼。`mfa/*` 可以改用復原碼，其他不行。
  - 10 分鐘：先以 `POST /api/admin/step-up` 驗證一次，同一個登入在同一個授權範圍 10 分鐘內不必再驗證；期限固定，操作不會延長。
  - 依欄位：存取與來源限制每次驗證，防護參數屬於 10 分鐘的範圍，維運參數不需要；一起送出時採用最嚴格的。
  - 依情況：由伺服器依操作當下的實際狀態判斷，寫入時再確認一次；括號內寫明什麼情況要驗證。
  - 前一步的憑證：要先完成前一步。下載任何備份之前都要先通過 `POST …/download`，1 分鐘內可下載一次。
- **CSRF**：會改動資料的請求都要帶 `X-CSRF-Token`，並檢查來源。

| 方法 | 路由 | 功能 | 帳號權限 | 需要登入 | 再次驗證 | 授權範圍 | CSRF |
| --- | --- | --- | --- | --- | --- | --- | --- |
| GET | `/login` | 登入頁 | 登入前 | 否 | — | — | 否 |
| GET | `/api/auth/csrf` | 取得 CSRF 憑證 | 登入前 | 否 | — | — | 否 |
| GET | `/api/auth/me` | 查詢目前登入 | 登入前 | 否 | — | — | 否 |
| POST | `/api/auth/login` | 登入 | 登入前 | 否 | — | — | 是 |
| POST | `/api/auth/logout` | 登出 | 登入前 | 否 | — | — | 是 |
| GET | `/api/auth/mfa/stage` | 查詢登入進行到哪一步 | 登入前 | 否 | — | — | 否 |
| POST | `/api/auth/mfa/cancel` | 取消登入 | 登入前 | 否 | — | — | 是 |
| POST | `/api/auth/mfa/verify` | 登入第二步 | 登入前 | 否 | 前一步的憑證 | — | 是 |
| POST | `/api/auth/mfa/setup-code` | 輸入設定授權碼 | 登入前 | 否 | 前一步的憑證 | — | 是 |
| POST | `/api/auth/mfa/setup` | 首次設定：取得 QR Code | 登入前 | 否 | 前一步的憑證 | — | 是 |
| POST | `/api/auth/mfa/setup/confirm` | 首次設定：確認驗證碼 | 登入前 | 否 | 前一步的憑證 | — | 是 |
| GET | `/admin` | 後台頁面 | 任何帳號 | 是 | — | — | 否 |
| WEBSOCKET | `/ws/photos` | 後台即時更新 | 任何帳號 | 是 | — | — | 否 |
| GET | `/api/admin/accounts` | 檢視帳號列表 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/accounts` | 新增帳號 | 僅 `admin` | 是 | 10 分鐘 | 帳號管理 | 是 |
| DELETE | `/api/admin/accounts` | 刪除帳號 | 僅 `admin` | 是 | 10 分鐘 | 帳號管理 | 是 |
| PUT | `/api/admin/accounts/password` | 修改密碼 | 任何帳號 | 是 | 每次 | — | 是 |
| POST | `/api/admin/step-up` | 再次驗證 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/mfa` | 檢視自己的兩步驟驗證 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/mfa/enroll` | 開啟或更換驗證器 | 任何帳號 | 是 | 每次 | — | 是 |
| POST | `/api/admin/mfa/enroll/confirm` | 確認新的驗證器 | 任何帳號 | 是 | 前一步的憑證 | — | 是 |
| POST | `/api/admin/mfa/recovery-codes` | 重新產生復原碼 | 任何帳號 | 是 | 每次 | — | 是 |
| POST | `/api/admin/mfa/disable` | 關閉自己的兩步驟驗證 | 任何帳號 | 是 | 每次 | — | 是 |
| POST | `/api/admin/mfa/reset` | 重設兩步驟驗證 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/backup/status` | 檢視備份狀態 | 僅 `admin` | 是 | — | — | 否 |
| POST | `/api/admin/backup` | 建立備份 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/backup/{job_id}` | 查詢備份進度 | 僅 `admin` | 是 | — | — | 否 |
| DELETE | `/api/admin/backup/{job_id}` | 取消或刪除備份 | 僅 `admin` | 是 | 依情況（刪除已建立的備份：每次；取消建立中的：不需要） | — | 是 |
| POST | `/api/admin/backup/{job_id}/download` | 授權下載備份一次 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/backup/{job_id}/download` | 下載備份 | 僅 `admin` | 是 | 前一步的憑證 | — | 否 |
| POST | `/api/admin/backup/{job_id}/key` | 匯出備份解密金鑰 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/restore/status` | 檢視還原狀態 | 僅 `admin` | 是 | — | — | 否 |
| POST | `/api/admin/restore/upload` | 上傳待還原的備份 | 僅 `admin` | 是 | — | — | 是 |
| DELETE | `/api/admin/restore/upload` | 取消待還原的備份 | 僅 `admin` | 是 | — | — | 是 |
| POST | `/api/admin/restore/{pending_id}/key` | 提供還原金鑰 | 僅 `admin` | 是 | — | — | 是 |
| POST | `/api/admin/restore/{pending_id}/confirm` | 還原備份 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/restore/previous` | 檢視還原前資料 | 僅 `admin` | 是 | — | — | 否 |
| POST | `/api/admin/restore/previous/{name}/delete` | 刪除還原前資料 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/reset` | 重置系統 | 僅 `admin` | 是 | 每次 | — | 是 |
| MOUNT | `/static/incoming` | 檢視原始照片 | 任何帳號 | 是 | — | — | 否 |
| GET | `/api/admin/incoming` | 檢視照片列表 | 任何帳號 | 是 | — | — | 否 |
| GET | `/api/admin/incoming/thumb/{filename}` | 檢視照片縮圖 | 任何帳號 | 是 | — | — | 否 |
| GET | `/api/admin/incoming/{filename}/info` | 檢視照片資訊 | 任何帳號 | 是 | — | — | 否 |
| PUT | `/api/admin/incoming/{filename}/gallery` | 切換照片是否出現在公開相簿 | 任何帳號 | 是 | — | — | 是 |
| DELETE | `/api/admin/incoming/{filename}` | 刪除一張照片 | 任何帳號 | 是 | — | — | 是 |
| POST | `/api/admin/incoming/delete` | 批次刪除選取的照片 | 任何帳號 | 是 | 每次 | — | 是 |
| DELETE | `/api/admin/incoming` | 清空所有照片 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/upload-incoming` | 上傳照片 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/pickup/status` | 檢視取件狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/pickup/revoke` | 停用一張照片的取件 | 任何帳號 | 是 | — | — | 是 |
| POST | `/api/admin/pickup/revoke-selected` | 批次停用選取照片的取件 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/pickup/reissue` | 補發取件碼 | 僅 `admin` | 是 | 依情況（目前可以取件：取件補發範圍 10 分鐘；已停用或暫停中：每次） | — | 是 |
| POST | `/api/admin/pickup/open` | 開放暫停中的取件 | 僅 `admin` | 是 | 每次 | — | 是 |
| GET | `/api/admin/pickup/sessions` | 檢視限時場次 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/pickup/sessions` | 建立限時場次 | 僅 `admin` | 是 | 依情況（收件方式不明：每次；其他情況：不需要） | — | 是 |
| POST | `/api/admin/pickup/sessions/change` | 結束、縮短或延長場次 | 僅 `admin` | 是 | 依情況（延長已過期的場次：每次；延長還沒過期的：取件延長範圍 10 分鐘；結束與縮短：不需要） | — | 是 |
| POST | `/api/admin/pickup/sessions/revoke` | 整場停用取件 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/pickup/move` | 移動照片的場次 | 僅 `admin` | 是 | 依情況（任何一張的期限變寬、重新開放或原本的期限不明：每次；全部收緊：不需要） | — | 是 |
| POST | `/api/admin/pickup/limit` | 指定單張取件期限 | 僅 `admin` | 是 | 依情況（已過期、超過期限才收到或原本的期限不明：每次；延長還沒過期的：取件延長範圍 10 分鐘；縮短：不需要） | — | 是 |
| POST | `/api/admin/pickup/clock` | 確認主機時間 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/pickup/upgrade` | 確認第一次升級的既有照片 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/pickup/intake` | 把收件方式改為不限期限 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/pickup/replacement` | 確認被換掉的照片 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/open-incoming-folder` | 在主機上開啟照片資料夾 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/gallery-settings` | 檢視公開相簿設定 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/gallery-settings` | 修改公開相簿設定 | 任何帳號 | 是 | 依情況（由關閉改為開啟：僅 `admin`，每次；其他修改：不需要） | — | 是 |
| POST | `/api/admin/favicon` | 上傳網站圖示 | 任何帳號 | 是 | — | — | 是 |
| DELETE | `/api/admin/favicon` | 移除網站圖示 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/favicon-status` | 檢視網站圖示狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/upload-bg` | 上傳首頁底圖 | 任何帳號 | 是 | — | — | 是 |
| DELETE | `/api/admin/bg` | 移除首頁底圖 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/bg-status` | 檢視首頁底圖狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/index-text` | 修改首頁文字 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/announcement-settings` | 檢視公告設定 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/announcement-settings` | 修改系統公告 | 任何帳號 | 是 | — | — | 是 |
| POST | `/api/admin/fonts` | 上傳字型 | 任何帳號 | 是 | — | — | 是 |
| DELETE | `/api/admin/fonts/{filename}` | 刪除字型 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/templates` | 檢視模板 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/templates` | 上傳模板 | 任何帳號 | 是 | — | — | 是 |
| PUT | `/api/admin/templates/order` | 調整模板順序 | 任何帳號 | 是 | — | — | 是 |
| PUT | `/api/admin/templates/{template_id}` | 修改模板 | 任何帳號 | 是 | — | — | 是 |
| DELETE | `/api/admin/templates/{template_id}` | 刪除模板 | 任何帳號 | 是 | — | — | 是 |
| POST | `/api/admin/templates/{template_id}/slots` | 修改模板槽位 | 任何帳號 | 是 | — | — | 是 |
| POST | `/api/admin/templates/replace-image` | 更換模板圖片 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/templates/{template_id}/image` | 檢視模板圖片 | 任何帳號 | 是 | — | — | 否 |
| GET | `/api/admin/selfie-settings` | 檢視自拍設定 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/selfie-settings` | 修改自拍設定 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/tunnel/status` | 檢視通道狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/tunnel/event-mode` | 開啟或延長活動模式 | 僅 `admin` | 是 | 每次 | — | 是 |
| DELETE | `/api/admin/tunnel/event-mode` | 提早結束活動模式 | 僅 `admin` | 是 | — | — | 是 |
| POST | `/api/admin/tunnel/exception-start` | 例外啟動通道（舊程序未確認結束） | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/tunnel/leftovers/dismiss` | 解除舊通道程序的警告 | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/tunnel/policy-notice` | 確認通道恢復政策的提醒 | 僅 `admin` | 是 | — | — | 是 |
| GET | `/api/admin/ngrok/status` | 檢視 ngrok 狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/ngrok/domain` | 修改 ngrok 網域 | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| POST | `/api/admin/ngrok/token` | 修改 ngrok Token | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| DELETE | `/api/admin/ngrok/config` | 清除 ngrok 憑證 | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| GET | `/api/admin/ngrok/traffic-policy` | 檢視 ngrok Traffic Policy | 僅 `admin` | 是 | — | — | 否 |
| POST | `/api/admin/ngrok/traffic-policy/validate` | 檢查 ngrok Traffic Policy 的內容 | 僅 `admin` | 是 | — | — | 是 |
| PUT | `/api/admin/ngrok/traffic-policy` | 修改 ngrok Traffic Policy | 僅 `admin` | 是 | 每次 | — | 是 |
| POST | `/api/admin/ngrok/start` | 啟動 ngrok | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| POST | `/api/admin/ngrok/stop` | 停止 ngrok | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/cloudflare/status` | 檢視 Cloudflare Tunnel 狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/cloudflare/config` | 修改 Cloudflare Tunnel 設定 | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| DELETE | `/api/admin/cloudflare/config` | 清除 Cloudflare Tunnel 憑證 | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| POST | `/api/admin/cloudflare/install` | 下載 cloudflared | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| POST | `/api/admin/cloudflare/start` | 啟動 Cloudflare Tunnel | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| POST | `/api/admin/cloudflare/stop` | 停止 Cloudflare Tunnel | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/line/config` | 檢視 LINE 狀態 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/line/config` | 儲存 LINE 憑證 | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| DELETE | `/api/admin/line/config` | 清除 LINE 憑證 | 僅 `admin` | 是 | 10 分鐘 | 連線與防護設定 | 是 |
| POST | `/api/admin/line/verify` | 測試 LINE 連線 | 任何帳號 | 是 | — | — | 是 |
| GET | `/api/admin/system-settings` | 查看系統參數 | 僅 `admin` | 是 | — | — | 否 |
| PUT | `/api/admin/system-settings` | 修改系統參數 | 僅 `admin` | 是 | 依欄位 | 連線與防護設定 | 是 |
| GET | `/api/admin/stats` | 檢視活動統計 | 任何帳號 | 是 | — | — | 否 |
| POST | `/api/admin/stats/reset` | 將活動統計歸零 | 僅 `admin` | 是 | — | — | 是 |
| GET | `/api/admin/storage-status` | 檢視磁碟空間 | 任何帳號 | 是 | — | — | 否 |
| GET | `/api/admin/diagnostics` | 查看系統效能 | 僅 `admin` | 是 | — | — | 否 |
| GET | `/api/admin/logs` | 檢視系統日誌 | 僅 `admin` | 是 | — | — | 否 |
| GET | `/api/admin/logs/download` | 下載系統日誌 | 僅 `admin` | 是 | — | — | 否 |
| GET | `/api/admin/audit-log` | 檢視操作紀錄 | 僅 `admin` | 是 | — | — | 否 |
| GET | `/api/admin/audit-log/download` | 下載操作紀錄 | 僅 `admin` | 是 | — | — | 否 |
