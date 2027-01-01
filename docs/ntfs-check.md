# NTFS 前提驗證手冊

取件授權的改善設計打算使用一個預先配置好空間的小檔案（應急紀錄）：磁碟已滿或一般檔案寫不進去時，仍然能留下「停用取件」的紀錄。這份手冊說明怎麼在 Windows 的 NTFS 上驗證這個前提。

**目前只有驗證工具與格式原型，服務還沒有使用應急紀錄。** 工具不會啟動或改變拍貼機服務。

## 可以在哪裡執行

只能在專用、可以拋棄的 Windows 測試環境執行，例如 Hyper-V 虛擬機。**不能在正式主機或有正式資料的電腦執行**，也不要把正式資料複製到測試環境。

- Windows 10、11 或 Windows Server，64 位元，Python 3.12 以上（嵌入版也可以），不需要安裝套件
- 系統管理員權限：建立與卸載虛擬磁碟需要
- 存放虛擬磁碟的磁碟要有 7 GB 以上的空間：測試磁碟 1 GB，另外保留至少 5 GB

工具的安全限制：

| 限制 | 做法 |
|------|------|
| 不會直接開始 | 沒有參數時只顯示說明；會寫入的指令都要加 `--disposable-test-machine` |
| 不在正式主機執行 | 發現 `PRODUCTION_MODE`、photobooth 服務、帳號或取件資料時拒絕 |
| 只寫入測試磁碟 | 每個項目之前都核對磁碟種類、虛擬磁碟檔的位置、容量、名稱、檔案系統與隨機標記，不符時立刻停止 |
| 不會寫滿其他磁碟 | 測試磁碟是固定大小的 VHDX，建立時就佔好空間；寫入量不會超過它的大小 |
| 只結束自己的程序 | 程序中斷測試只結束工具剛建立的子程序 |
| 不改變安全設定 | Defender 與 BitLocker 只查詢狀態；不會停用、排除或啟用 |

## 執行步驟

以系統管理員身分開啟命令提示字元，在專案的 `backend` 資料夾執行。`C:\ntfs-work` 要是不存在或空的資料夾，`C:\ntfs-result` 放結果。

1. 看說明，不會寫入任何檔案：

   ```
   python tools\ntfs_check\ntfs_check.py
   ```

2. 建立測試磁碟：

   ```
   python tools\ntfs_check\ntfs_check.py prepare --work C:\ntfs-work --disposable-test-machine
   ```

3. 執行所有項目，大約需要幾分鐘到一小時，依磁碟速度而定：

   ```
   python tools\ntfs_check\ntfs_check.py run --work C:\ntfs-work --report C:\ntfs-result --host-kind "Hyper-V 虛擬機" --disposable-test-machine
   ```

4. 卸載並刪除測試磁碟：

   ```
   python tools\ntfs_check\ntfs_check.py cleanup --work C:\ntfs-work --disposable-test-machine
   ```

`--host-kind` 只寫環境種類，不要寫電腦名稱或公司名稱。`--report` 已經有結果時會拒絕，重做時換一個資料夾。只重做部分項目時加上 `--only N2,N6`。

### 中途中斷時

按 Ctrl+C、程式當掉或電腦重新開機之後，執行第 4 步的 `cleanup`。它可以重複執行，只處理 `--work` 裡固定名稱的虛擬磁碟檔。已經完成的結果會留在 `ntfs-check.jsonl`。

`cleanup` 說檔案正在使用時，先關閉開著測試磁碟的檔案總管視窗再執行一次。仍然失敗時，在「磁碟管理」對測試磁碟選「中斷連結 VHD」，再執行一次。

### 另外準備才會執行的項目

這些項目沒有準備時記為「尚未執行」，不會當成通過。

**其他帳號不能讀取（N4）**：先執行一次 `run --only N4`，再用另一個一般帳號（不是系統管理員）執行下面的指令，然後加上 `--denied-report` 重新執行。`T:` 換成測試磁碟的代號，結果要放在那個帳號可以寫入的資料夾。

```
python tools\ntfs_check\ntfs_check.py denied --path T:\private\emergency.bin --json C:\ntfs-other\denied.json --account-kind "一般帳號"
python tools\ntfs_check\ntfs_check.py run --only N4 --denied-report C:\ntfs-other\denied.json --work C:\ntfs-work --report C:\ntfs-result-n4 --disposable-test-machine
```

**BitLocker（N5）**：只能對測試磁碟啟用。在「管理 BitLocker」對測試磁碟開啟，等加密完成後執行 `run --only N5`。修復金鑰只屬於這個會刪除的測試磁碟，不要寫進報告。

**防毒掃描（N3）**：需要環境原本就開啟 Defender 即時保護。沒有開啟時維持「尚未執行」，不要為了測試改變正式環境的設定。

## 驗證項目

| 編號 | 項目 | 通過條件 |
|------|------|----------|
| N1 | 空間配置 | 檔案實際佔用 64 KB 以上，沒有壓縮、稀疏或加密；而且工具看得出被壓縮的對照檔案 |
| N2 | 磁碟已滿 | 「建立新檔案再替換」全部失敗，同時「就地改寫」保持開啟與重新開啟各 200 次都成功，讀回相同 |
| N3 | 檔案占用與防毒環境 | 先開啟應急紀錄之後，其他程式用四種方式占用都不影響寫入；寫入被拒絕時不會留下混合內容；掃描期間都寫入成功 |
| N4 | 檔案權限 | 和產品相同的受保護資料夾可以使用，權限檢查沒有問題；其他一般帳號讀不到 |
| N5 | 陰影複製與 BitLocker | 有陰影複製或加密時，磁碟已滿仍然可以就地改寫 |
| N6 | 程序中斷 | 隨機結束寫入中的子程序 1,000 次，沒有遺失已經確認的寫入，也沒有採用不正確的內容。還沒寫入就結束的另外計算，不算樣本 |
| N8 | 寫入與同步的時間 | 4、8、16、28 KB 各 1,000 次，只記錄 P50、P95、P99 與最大值，沒有設定門檻 |

**N7 實體斷電不在這個工具裡**，永遠記為「尚未執行」，留給下一個獨立的驗證階段。N6 也不能代替它：結束程序時，已經交給 Windows 的寫入仍會完成；斷電時不會。

## 結果

| 檔案 | 內容 |
|------|------|
| `ntfs-check.jsonl` | 每完成一項就寫入一行；中途中斷也保留 |
| `ntfs-check.json` | 環境、每項結果、數量、證據種類與還沒有驗證的假設 |

環境包含 Windows 與 Python 版本、檔案系統、測試磁碟大小與 BitLocker 狀態。每組寫入記錄樣本數、成功、失敗、錯誤代碼、寫入與讀回的位元組數，以及同步成功次數。「建立新檔案再替換」沒有讀回核對，讀回的位元組數是空值。結果不包含電腦名稱、帳號、磁碟序號與路徑。

每項只有三種狀態：「通過」「失敗」「尚未執行」。結束代碼 0 是沒有失敗，1 是有項目失敗，2 是拒絕執行或提早停止。**結束代碼 0 不代表全部驗證完成**，要看有沒有「尚未執行」。

### 不同的證據不能互相代替

| 證據 | 怎麼產生 | 不能證明什麼 |
|------|----------|--------------|
| 格式原型測試 | `format_checks.py` 與 `tests/test_emergency_format.py` | 任何檔案系統的行為 |
| Linux 模擬 | `ntfs_check.py simulate` | Windows NTFS |
| Windows NTFS 實測（虛擬磁碟） | `ntfs_check.py run` | 實體 SSD、正式服務環境與正式主機的設定 |
| Windows 正式服務環境 | 還沒有 | |
| 實體 SSD 斷電測試 | 還沒有 | |

GitHub 的 `NTFS check` 流程在 GitHub 提供的一次性 Windows 虛擬機執行 `run`，屬於「Windows NTFS 實測（虛擬磁碟）」。它的磁碟與防毒設定和活動用的電腦不同。

## 格式原型

`backend/tools/ntfs_check/emergency_format.py` 是應急紀錄的格式原型。檢查損壞輸入、寫到一半與多次異常重新啟動：

```
python tools\ntfs_check\format_checks.py
```
