# API 端點

服務不提供線上的 API 文件頁（`/api/docs`），完整清單以這份文件為準。會改變資料的管理端請求需要登入與 CSRF token，做法見[安全性設計](security.md#管理-api-的-csrf-防護)。

欄位格式錯誤時回 `422`，`detail` 是清單，每一項只有 `type`、`loc`（欄位位置）與 `msg`（原因），不含送出的內容；自訂或不認得的錯誤類型一律顯示 `invalid`。

## 系統
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api` | 服務狀態與版本 |
| GET | `/health/live` | 存活檢查（還原維護模式期間仍回 200）|
| GET | `/health/ready` | 就緒檢查：storage 可寫、剩餘空間 ≥ `MIN_FREE_STORAGE_BYTES`、Watchdog 與背景工作；任一失敗回 503，回應只列出各項是否正常，不含剩餘空間 |
| GET | `/` | 首頁 |
| GET | `/favicon.ico` | 公開網站圖示；尚未上傳時回傳 204 |
| GET | `/admin` | 管理後台（需登入）|
| GET | `/login` | 登入頁面 |
| GET | `/robots.txt` | 要求搜尋引擎不要收錄 |
| GET | `/apple-touch-icon.png` | iPhone 主畫面圖示，由網站圖示產生；尚未上傳時回傳 204 |
| POST | `/api/admin/reset` | 系統一鍵重置（僅最高管理者 `admin`，每次再次驗證）；`delete_previous` 可列出要一起刪除的還原前保留資料；回傳 `ok`、`failed`、逐項結果 `details` 與仍保留的 `remaining_previous` |
| GET/PUT | `/api/admin/system-settings` | 取得 / 更新系統參數與存取限制（僅 `admin`；依送出的欄位：存取限制每次再次驗證，防護參數屬於 `connections` 範圍，維運參數不需要）|
| GET | `/api/admin/diagnostics` | 效能診斷（僅最高管理者 `admin`）|
| GET | `/api/admin/logs` | 系統日誌（僅 `admin`；`level`、`q`、`hide_ips`、`limit`，往回翻頁用回傳的 `cursor`）|
| GET | `/api/admin/logs/download` | 下載系統日誌（僅 `admin`；篩選參數同上）|
| GET | `/api/admin/audit-log` | 後台操作紀錄（僅 `admin`；`actor`、`result`（`ok`／`denied`／`failed`）、`q`、`limit`，往回翻頁用回傳的 `next_before_id` 當 `before_id`）|
| GET | `/api/admin/audit-log/download` | 下載操作紀錄 CSV（僅 `admin`；篩選參數同上；操作名稱有中文與英文兩欄）|

## 備份與還原（僅最高管理者 `admin`）
所有端點皆需 `admin` 的 Session，狀態變更另需 CSRF token 與 Origin 驗證；建立備份、下載備份、刪除已建立的備份、匯出金鑰、確認還原及刪除還原前資料，每次都要[再次驗證](#再次驗證)。

備份建立中，其他會改動資料的管理端 POST／PUT／PATCH／DELETE 會回 `409`（`{"backup_running": true}`）；帶 `X-Backup-Cancel-Confirm: 1` 重送即表示確認，伺服器執行成功後停止備份（被拒絕時備份繼續）。`admin` 以外的帳號一律回 409、不能停止備份，且沒有 `backup_running`。備份、還原、重置同時執行時也回 `409`。未登入的請求不受此影響（照常回 401）。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/backup/status` | 目前使用者最近一次備份工作與下載期限 |
| POST | `/api/admin/backup` | 建立加密備份（`password`、`code`、`include_sensitive`）；同時只能有一個在建立中 |
| GET | `/api/admin/backup/{job_id}` | 查詢備份進度 |
| DELETE | `/api/admin/backup/{job_id}` | 取消建立中的備份（不需再次驗證），或以 `password`、`code` 再次驗證後刪除已建好的備份與金鑰；依當下的實際狀態判斷，取消時剛好建立完成回 409 |
| POST | `/api/admin/backup/{job_id}/key` | 以 `password`、`code` 再次驗證，回傳這份備份專屬的 `.pbkey` 金鑰檔（逾時前可重複下載，每次都要驗證）|
| POST | `/api/admin/backup/{job_id}/download` | 下載備份之前，以 `password`、`code` 再次驗證；1 分鐘內允許目前的登入下載這一份一次 |
| GET | `/api/admin/backup/{job_id}/download` | 下載 `.pbbak` 備份檔（逾時前可重複下載，每次都要先通過上一項，否則 403；一律從頭送出整個檔案，不支援 Range）|
| GET | `/api/admin/restore/status` | 待還原備份（含期限與需要的空間 `space`）、逾時原因 `last_expired`、維護模式與上次還原結果（維護模式期間仍可存取）|
| POST | `/api/admin/restore/upload` | 以 raw body 串流上傳 `.pbbak`（檔名放在 `X-Backup-Filename`；上限 `BACKUP_RESTORE_MAX_UPLOAD_BYTES`；開始計算上傳時限）|
| DELETE | `/api/admin/restore/upload` | 取消待還原的備份 |
| POST | `/api/admin/restore/{id}/key` | 送出 `.pbkey` 內容（`content`）並開始背景解密驗證；須在上傳時限內，配錯時保留上傳檔可在時限內重試 |
| POST | `/api/admin/restore/{id}/confirm` | 以 `password`、`code` 再次驗證後進入維護模式還原 |
| GET | `/api/admin/restore/previous` | 列出 `.storage-pre-restore-*` 保留資料 |
| POST | `/api/admin/restore/previous/{name}/delete` | 以 `password`、`code` 再次驗證後永久刪除一份還原前資料 |

## 身份驗證
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/auth/csrf` | 取得綁定目前 Cookie 的 CSRF token，登入前及登入後需各取一次 |
| POST | `/api/auth/login` | 核對密碼。`mfa` 為 `null` 時已經登入；為 `code` 或 `setup_code` 時還沒有登入，要完成下面的步驟 |
| POST | `/api/auth/logout` | 登出 |
| GET | `/api/auth/me` | 取得目前登入帳號 |
| GET | `/api/auth/mfa/stage` | 登入進行到哪一步：`code`、`setup_code`、`setup` 或 `null`（重新整理頁面時使用）|
| POST | `/api/auth/mfa/verify` | 送出 `code`（6 位數字）或 `recovery_code`，正確才會登入 |
| POST | `/api/auth/mfa/cancel` | 放棄這次登入 |
| POST | `/api/auth/mfa/setup-code` | `admin` 首次設定：以主機產生的設定授權碼換取設定專用憑證 |
| POST | `/api/auth/mfa/setup` | 取得要加入驗證器的金鑰與 `otpauth` 網址（需設定專用憑證）|
| POST | `/api/auth/mfa/setup/confirm` | 以新驗證器的 `code` 完成設定並登入，回傳 10 組復原碼（只顯示這一次）|

密碼正確後的憑證放在 `pb_mfa` Cookie（HttpOnly、5 分鐘；設定專用憑證 15 分鐘），只能用於上面這些端點，不能呼叫其他後台 API。第二步失敗時，回應的 `reason` 說明原因，例如 `wrong_code`、`used_code`、`paused`、`expired`。

## 兩步驟驗證
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/mfa` | 自己的狀態、剩餘復原碼數量與安全提醒（`admin` 另可看到主金鑰是否有問題）|
| POST | `/api/admin/mfa/enroll` | 開始開啟或更換手機，取得新的金鑰。需要密碼；已開啟時還需要驗證碼或復原碼 |
| POST | `/api/admin/mfa/enroll/confirm` | 以新手機的 `code` 確認，回傳新的復原碼；這個帳號其他的登入全部失效 |
| POST | `/api/admin/mfa/recovery-codes` | 重新產生復原碼（需要密碼與驗證碼或復原碼）|
| POST | `/api/admin/mfa/disable` | 子帳號關閉自己的兩步驟驗證；`admin` 不能關閉 |
| POST | `/api/admin/mfa/reset` | `admin` 重設子帳號（需要自己的密碼與驗證碼或復原碼）|

## 再次驗證
| 方法 | 端點 | 說明 |
|------|------|------|
| POST | `/api/admin/step-up` | 以 `scope`（`accounts` 或 `connections`）、`password`、`code` 再次驗證；同一個登入在這個範圍 10 分鐘內不必重複，回傳 `expires_in` |

哪些端點需要、屬於哪一類，見[管理 API 安全分類](admin-api.md)。「每次」的端點在自己的 body 附上 `password` 與 `code`（改密碼是 `current_password` 與 `code`；沒有開啟兩步驟驗證的子帳號不必附 `code`）。`code` 是驗證器目前的 6 位數字，登入或其他操作用過的不能再用，也不接受復原碼。

沒有通過時不會執行，並回 `403`：`{"reason": "step_up_required", "scope": "accounts"}`；沒有 `scope` 代表要在這個請求附上密碼與驗證碼。密碼或驗證碼不正確時，`reason` 是 `wrong_password`、`wrong_code`、`used_code` 或 `paused`。

## 帳號管理
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/accounts` | 帳號列表（含 `current` 目前登入者、`super_admin`）|
| POST | `/api/admin/accounts` | 新增子帳號（僅 `admin`，`accounts` 範圍；名稱 2 到 32 個字，只能使用中文、英文、數字、`_`、`-` 與 `.`）|
| PUT | `/api/admin/accounts/password` | 改密碼，帳號放在 body 的 `username`（僅本人；`admin` 可改任何人，否則 403；每次再次驗證）|
| DELETE | `/api/admin/accounts?username=` | 刪除帳號，舊規則建立的任何名稱都能刪（僅 `admin` 可刪，`accounts` 範圍；`admin` 本身不可刪）|

## 首頁底圖
| 方法 | 端點 | 說明 |
|------|------|------|
| POST | `/api/admin/upload-bg` | 上傳底圖（依照片方向轉正；處理完成後才替換舊圖）|
| DELETE | `/api/admin/bg` | 刪除底圖 |
| GET | `/api/admin/bg-status` | 底圖狀態（需登入） |

## 網站圖示
管理後台「網站 → 首頁外觀」可上傳、替換或移除網站圖示（PNG 或 ICO）。PNG 會轉成多尺寸 ICO，iPhone 索取的 `/apple-touch-icon*.png` 由同一個圖示產生。上傳檔案會驗證 ICO 內容，大小上限為 1 MiB；已設定的圖示透過公開 `/favicon.ico` 提供，移除後回傳 204。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/favicon.ico` | 取得網站圖示（公開；未設定時回傳 204）|
| GET | `/api/admin/favicon-status` | 網站圖示狀態（需登入）|
| POST | `/api/admin/favicon` | 上傳或替換圖示（PNG 或 ICO，最大 1 MiB；需管理員 Session、CSRF token 及 Origin 驗證）|
| DELETE | `/api/admin/favicon` | 移除網站圖示（需管理員 Session、CSRF token 及 Origin 驗證）|

## 首頁文字
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/index-text` | 取得首頁文字設定（公開）|
| POST | `/api/admin/index-text` | 儲存首頁文字設定（含 `snow_effect`: `auto`／`on`／`off`，省略時沿用原設定；主標題與副標題最多 30 字、中段文字最多 60 字，超過時回 400）|

## 系統公告
後台「網站 → 首頁內容」可啟用／停用首頁右上角公告，並編輯最多 800 字的 Markdown。公告預設停用；首頁只在開關啟用且內容非空時顯示。訪客關閉公告後，同一則不再顯示，內容更新後才會再出現。支援 CommonMark 與表格等擴充語法；渲染結果經 HTML allowlist 清理後才呈現。

| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/announcement` | 取得啟用狀態、清理後的 Markdown HTML 與 `version`（公開；內容改變時 `version` 才會變，客人關閉後同一則不再顯示）|
| GET | `/api/admin/announcement-settings` | 取得公告設定（需管理員 Session）|
| POST | `/api/admin/announcement-settings` | 儲存公告開關與 Markdown 文字（最多 800 字；需管理員 Session、CSRF token 及 Origin 驗證）|

## 自訂字型
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/fonts` | 取得已上傳字型列表（公開）|
| POST | `/api/admin/fonts` | 上傳字型（TTF / OTF / WOFF / WOFF2，最大 20 MB，支援多檔批次上傳）|
| DELETE | `/api/admin/fonts/{filename}` | 刪除字型 |

## 拍攝照片（incoming）
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/incoming` | 照片列表（含取件碼，新到舊分頁）。參數 `page`（預設 1，超出範圍回最後一頁）、`page_size`（預設 24，上限 200）、`q`（取件碼或檔名片段）；回傳 `photos`（每張有 `code` 與取件狀態 `pickup`：`active`、`held`、`changed`、`revoked`、`expired`、`clock`（主機時間異常而暫停）；另有收到的時間 `received_at`、取件期限 `pickup_until`、場次 `pickup_session`、`pickup_session_name`，以及 `pickup_own_limit`（單張期限）、`pickup_late`（期限後才收到）、`pickup_needs_terms`（開放或補發時要指定 `terms`）；可以開放時另有 `pickup_token`；停用與補發時送回 `pickup_version`；`pickup_revoked` 是已經停用）、`count`（符合數）、`total`（全部）、`page`、`pages` |
| POST | `/api/admin/upload-incoming` | 單一請求上傳一張照片（JPG / PNG / WebP，最大 50 MB，內容不是照片時回 400）；管理介面支援多選並逐檔送出 |
| GET | `/api/admin/incoming/thumb/{filename}` | 取得縮圖（480px；依 `Accept` 回傳 WebP 或 JPEG，有快取）|
| PUT | `/api/admin/incoming/{filename}/gallery` | 設定單張照片是否在首頁相簿公開（`{"hidden": true}`）；不影響取件 |
| GET | `/api/admin/incoming/{filename}/info` | 看大圖時的資料：轉正後的寬高、相機記錄的拍攝時間 `taken_at`（沒有則為 `null`）、檔案大小、收到時間 |
| DELETE | `/api/admin/incoming/{filename}` | 刪除單張（子帳號另有[數量限制](security.md#重要操作的再次驗證)，超過時 `403`）|
| POST | `/api/admin/incoming/delete` | 刪除選取的照片（`filenames` 一次最多 500 張，加上 `password`、`code`，每次再次驗證）；子帳號超過數量限制時 `403`，一張都不刪；已經不在的照片會略過，回傳 `deleted`、`errors`、`count` |
| DELETE | `/api/admin/incoming` | 清除全部（僅 `admin`，每次再次驗證）|
| GET | `/api/admin/pickup/status` | 取件狀態：`problem`（授權資料讀不到的原因）、`unsaved`、`unconfirmed`（補發或開放的結果無法確認，系統自動寫回中）、`intake`（`unknown` 代表收件政策不明）、`intake_version`（重新指定時要帶回）、`held`、`openable`、`open_token`、`without_code`、`without_reissue`（補發沒有完成的張數）、`interrupted`（停用或補發途中服務中斷，維持停用的張數）、`reasons`、`held_files`、`upgrade`（等待確認第一次升級的 `count` 與 `token`，不需要時是 `null`）、`change_time`（照片磁碟的改變時間能不能用，`null` 是無法檢查）、`changed`、`changed_files`（含 `revision`）、`unhashed`、`history_complete`、`history_ratio`、`history_warning`、`intake_name`（目前的限時場次）、`clock`（主機時間的異常，正常是 `null`）、`clock_unsaved`、`needs_terms`（要指定 `terms` 才能開放的張數）、`late`（期限後才收到的張數）；不含取件碼 |
| POST | `/api/admin/pickup/revoke` | 停用一張照片的取件：`filename`、`version`（照片列表的 `pickup_version`）、`hide_gallery`（預設 `true`）。回傳 `revoked`、`already`（原本就已停用）、`gallery_hidden`、`gallery_error`。子帳號超過 10 分鐘 50 張時 `403`；狀態和畫面上不同時 `409`；已經停用但無法保存時 `500`，系統會自動再試，重送也會。只隱藏這次才停用的照片；原本就已停用而仍然公開的不改變，由 `gallery_error` 說明 |
| POST | `/api/admin/pickup/revoke-selected` | 批次停用（僅 `admin`，每次再次驗證）：`photos` 是 1 到 500 個不重複的 `{"filename", "version"}`，其餘同上。任何一張不同（包含已經由別人停用）就 `409`，全部不停用 |
| POST | `/api/admin/pickup/reissue` | 補發新的取件碼（僅 `admin`）：`filename`、`version`。目前可以取件的，10 分鐘內以 `reissue` 範圍驗證過即可；已停用或暫停中的每次都要 `password`、`code`。回傳新的 `code` 與照片狀態；同一個要求重送時回傳同一個碼，不必再驗證。補發後、回覆前又被別人變更時 `409`。所屬場次已整場停用，或原本的期限已經無法確認時，要帶 `terms`（見下方），否則 `409`。已過期、檔案被換掉或狀態不同時 `409`，無法保存時 `500` |
| POST | `/api/admin/pickup/open` | 開放暫停中的取件（僅 `admin`，每次再次驗證）。`token` 是狀態裡的 `open_token`；只開放單張時是照片列表的 `pickup_token`，並帶 `filenames`。看過之後照片換了、刪除了或已經處理過時 `409`。有照片的期限無法確認（`needs_terms` 不是 0）而沒有帶 `terms` 時 `409`，沒有預設值。回傳 `opened` |
| POST | `/api/admin/pickup/upgrade` | 確認沒有授權紀錄的既有照片來自第一次升級（僅 `admin`，每次再次驗證）：原本的取件碼照舊使用。一定要帶 `terms` 指定既有照片的期限；選擇不限期限時，之後的照片也不限期限，指定期限時收件政策仍然不明，要再建立場次或重新指定，之前收到的照片先暫停。`token` 是狀態裡 `upgrade` 的值，照片改變過或已經確認過時 `409`。回傳 `opened` |
| POST | `/api/admin/pickup/intake` | 把收件方式改為不限期限，或在收件政策不明時重新指定（僅 `admin`，每次再次驗證）：`{"policy": "unlimited", "version": …}`，`version` 必填，是場次列表的 `intake.version`，或取件狀態的 `intake_version`。只影響之後收到的照片；已經是不限期限或和畫面上不同時 `409` |
| POST | `/api/admin/pickup/replacement` | 確認被換掉的照片（僅 `admin`，每次再次驗證）：`filename`、`revision`（狀態裡的值，檔案又改變時 `409`）、`same`（`true` 沿用取件碼，`false` 停用並建立新的）。回傳的 `pickup` 是確認後的狀態；用過期限的主機建立新的取件碼時是 `held`，要再指定期限開放 |
| GET | `/api/admin/pickup/sessions` | 場次與目前的收件方式（任何帳號）：`intake`（`id`、`version`、`unlimited`）、`receiving`（已經到達主機、還在處理的張數，不包含相機、FTP 與後製軟體裡的）、`clock`（`problem`、確認後會過期的 `expiring`、代表目前主機時間的 `offset`）、`unlimited_photos`、`now`、`latest_end`，以及 `sessions`：`id`、`name`、`starts_at`、`ends_at`、`grace`（秒）、`until`、`version`、`state`（`open`、`grace`、`expired`、`revoked`、`clock`）、`receiving`、`counts`。時間都是 UTC 秒 |
| POST | `/api/admin/pickup/sessions` | 建立限時場次並開始收件（僅 `admin`）：`name`、`ends_at`、`grace_hours`（0 到 720）、`request_id`（32 個十六進位字元，重送時相同，不會建立兩個）、`intake`（畫面上的 `intake.version`）。結束時間最晚一年後 |
| POST | `/api/admin/pickup/sessions/change` | 結束、縮短或延長（僅 `admin`）：`session_id`、`version`、`ends_at`、`grace_hours`。縮短後會有照片立刻過期時 `409`，標頭 `X-Pickup-Reason: would-expire`，說明有張數；確認後把標頭 `X-Pickup-Expiring` 的值放進 `confirm_expire` 再送一次；期間照片有增減時會再回一次 `409`。回傳 `changed` |
| POST | `/api/admin/pickup/sessions/revoke` | 整場永久停用（僅 `admin`，每次再次驗證）：`session_id`、`version`。回傳 `revoked` |
| POST | `/api/admin/pickup/move` | 改正照片的場次（僅 `admin`）：`photos` 是 1 到 500 個 `{"filename", "version"}`，`session_id` 是場次或 `unlimited`，`version` 是場次的版本。任何一張不同就全部不移動。回傳 `moved` |
| POST | `/api/admin/pickup/limit` | 指定一張照片自己的期限（僅 `admin`）：`filename`、`version`、`until` |
| POST | `/api/admin/pickup/clock` | 確認主機時間正確（僅 `admin`，每次再次驗證）：`problem`、`expiring`、`offset` 是場次列表裡看到的值，不同時（`offset` 可以差 60 秒）`409`。回傳因此過期的 `expired` |
| POST | `/api/admin/open-incoming-folder` | 以系統檔案總管開啟 incoming 資料夾（僅限本機，遠端回傳 403）|

`terms` 只能是 `{"until": UTC 秒}` 或 `{"unlimited": true}` 其中一個，沒有預設值。建立場次、`change`、`move` 與 `limit` 需要哪一種再次驗證由伺服器依當下的資料決定（見[後台權限表](admin-api.md)）：回 `403`、`reason` 是 `step_up_required` 時，有 `scope` 就先用 `/api/admin/step-up` 通過那個範圍，沒有 `scope` 就把 `password`、`code` 附在同一個要求再送一次。

## ngrok
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/ngrok/status` | 隧道狀態 |
| POST | `/api/admin/ngrok/token` | 儲存 Auth Token |
| POST | `/api/admin/ngrok/domain` | 儲存自訂網域（空字串＝清除，改用免費網域）|
| GET/PUT | `/api/admin/ngrok/traffic-policy` | 取得 / 儲存防護規則 YAML（僅 `admin`；儲存時每次再次驗證）|
| POST | `/api/admin/ngrok/traffic-policy/validate` | 檢查規則但不儲存（僅 `admin`）|
| DELETE | `/api/admin/ngrok/config` | 清除後台儲存的 Token 與網域（僅 admin；執行中回 409）|
| POST | `/api/admin/ngrok/start` | 啟動隧道（僅 `admin`，`connections` 範圍；以前的通道程序結束不了時回 409）|
| POST | `/api/admin/ngrok/stop` | 停止隧道；無法確認程序結束，或停止的紀錄沒有保存時回 500，`detail` 說明是哪一項（兩項都有時一起說）與處理方式 |
| GET | `/api/ngrok-url` | 取得公開網址（公開；Cloudflare Tunnel 執行中時回傳它的網址）|

## Cloudflare Tunnel
| 方法 | 路徑 | 說明 |
|------|------|------|
| GET | `/api/admin/cloudflare/status` | 狀態、cloudflared 版本、公開網址、設定 |
| POST | `/api/admin/cloudflare/config` | 儲存模式、Token（空字串＝沿用）、公開網域（僅 admin）|
| DELETE | `/api/admin/cloudflare/config` | 清除後台儲存的設定（僅 admin；執行中回 409）|
| POST | `/api/admin/cloudflare/install` | 從官方 GitHub 下載 cloudflared 並驗證 SHA-256（僅 admin）|
| POST | `/api/admin/cloudflare/start` | 啟動（僅 `admin`，`connections` 範圍；ngrok 執行中，或以前的通道程序結束不了時回 409）|
| POST | `/api/admin/cloudflare/stop` | 停止（失敗時同 ngrok）|

## 外網連線狀態
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/tunnel/status` | ngrok 與 Cloudflare 共用的狀態：執行中、重試中、已中斷、網址、確認時間，以及停止紀錄是否已寫入磁碟（`unsaved`、`save_problem`、`record_certain`）與沒有自動恢復的原因（`blocked`）；`mode` 是 `safe` 或 `event`，活動模式另有到期時間與剩餘秒數（`event_expires_at`、`event_remaining`）、上次結束的原因（`event_ended`）、目前不能開啟的原因（`event_unavailable`），`policy_notice` 表示恢復政策的提醒還沒有人確認，`event_may_return` 表示活動模式已經結束但紀錄還沒有保存，異常結束後仍可能恢復，`leftover` 表示有通道程序沒有確定結束，`leftover_kinds` 是各類的數量（`own` 這份安裝的、`foreign` 另一份安裝的、`unidentified` 無法辨認的），`leftover_state` 是例外啟動與解除警告要帶回的狀態代碼（沒有需要確認的是 `null`）；已經按下停止但無法確認程序結束時，`state` 是 `unconfirmed`，不是 `stopped`（後台每 30 秒查詢，不延長登入時間）|
| POST | `/api/admin/tunnel/event-mode` | 開啟或延長活動模式（僅 `admin`，每次都要 `password` 與 `code`）；`minutes` 為 30 到 1440，預設 480，從現在起算。沒有啟動授權、紀錄寫不進磁碟或無法辨識主機時回 409 |
| DELETE | `/api/admin/tunnel/event-mode` | 提早結束活動模式（僅 `admin`），執行中的通道不中斷 |
| POST | `/api/admin/tunnel/exception-start` | 例外啟動（僅 `admin`，每次都要 `password` 與 `code`）：有舊的通道程序無法辨認或屬於另一份安裝時使用。`provider` 是 `ngrok` 或 `cloudflare`，`leftover_state` 是狀態查詢回傳的同一個值；舊程序的狀態已經改變、沒有需要確認的，或這份安裝自己的程序還沒結束時回 409。沒有自動恢復的授權 |
| POST | `/api/admin/tunnel/leftovers/dismiss` | 在主機上確認過之後，解除無法辨認或屬於另一份安裝的舊程序警告（僅 `admin`，每次都要 `password` 與 `code`，並帶 `leftover_state`）。只刪除紀錄，不結束程序；`saved` 為 `false` 表示沒有寫入磁碟，重開後可能再出現 |
| POST | `/api/admin/tunnel/policy-notice` | 確認「預設為安全模式」的提醒（僅 `admin`） |

## LINE BOT
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/line/config` | 取得設定、驗證結果 + Webhook URL |
| POST | `/api/admin/line/config` | 向 LINE 驗證後儲存；憑證無效不儲存，連不到 LINE 仍儲存並標示尚未驗證（僅 admin）|
| DELETE | `/api/admin/line/config` | 清除後台儲存的憑證（僅 admin）|
| POST | `/api/admin/line/verify` | 重新測試目前的憑證（僅 admin）|
| POST | `/api/line/webhook` | LINE Webhook 接收端 |

## 公開相簿
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/gallery` | 照片列表（公開，新的在前；`offset`、`limit` 分批，一批預設 60 張、最多 200 張；含 `enabled`、總張數 `count`、`wm_version`；每個 IP 的次數上限同 `PUBLIC_RATE_LIMIT`，另外計數）|
| GET | `/api/gallery/thumb/{filename}` | 公開縮圖（480px；依 `Accept` 回傳含浮水印的 WebP 或 JPEG，MD5 hash 快取；接受 `?v=` query 用於瀏覽器快取失效）|

## 公開相簿設定
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/gallery-settings` | 取得公開相簿設定（需登入）|
| POST | `/api/admin/gallery-settings` | 儲存公開相簿設定（`enabled`、`watermark_text`，最多 40 字）；由關閉改為開啟僅 `admin`，並附上 `password`、`code` 再次驗證；浮水印變更時自動清除公開縮圖快取 |

## 活動統計與儲存空間
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/api/admin/stats` | 每日張數、取件率、自拍與版型使用次數（需登入）|
| POST | `/api/admin/stats/reset` | 統計歸零，不影響照片（僅 `admin`）|
| GET | `/api/admin/storage-status` | 照片磁碟的剩餘空間、是否過低，讀不出來的設定檔 `damaged_files`，以及系統參數設定檔不能採用的原因 `settings_problem`（需登入）|

## 自拍活動與模板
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
| POST | `/api/v1/customer/composite` | `multipart/form-data`：`template_id` + `files`（照片數須等於槽位數，依槽位順序），選填 `positions`（JSON 陣列，每張照片一組 `[x, y]`，0 到 1，決定裁切時保留哪一段）；回傳 `code` 與 `download_url`。速率限制：`SELFIE_RATE_LIMIT`/分/IP |

## 照片取件
| 方法 | 端點 | 說明 |
|------|------|------|
| GET | `/pickup` | 網頁取件：輸入取件碼的頁面 |
| POST | `/api/pickup` | 查詢取件碼（JSON `{"code": "..."}`，成功回傳 `download_url`；格式不符、查無照片、已停用、過期或暫停一律 404 同一訊息；授權資料讀不到時 503）|
| GET | `/download/{code}` | 取件頁面（速率限制：`PUBLIC_RATE_LIMIT`/分/IP）|
| GET | `/api/photo/{code}` | 取得照片原檔（`?dl=1` 強制下載；`prefetch=1` 不計入取件統計；速率限制同上）|
| POST | `/api/photo/{code}/picked` | 客人按下載後計入取件統計，每張只算一次（速率限制同上）|
| GET | `/api/photo/{code}/thumb` | 取件頁預覽縮圖（480px，依 `Accept` 回傳 WebP 或 JPEG，無浮水印；速率限制同上；不快取）|

## 即時通訊
| 方法 | 端點 | 說明 |
|------|------|------|
| WS | `/ws/photos` | 新照片（`new_incoming`）、不能使用的檔案（`unsupported_incoming`）、照片已刪除（`photos_deleted`，含張數 `count`）與取件狀態改變（`pickup_changed`）的即時通知（需登入）|
