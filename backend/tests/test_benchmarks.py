"""量測工具還能執行、數字的算法正確，而且只用自己的暫存資料夾。實際的效能不在這裡判斷。"""
import json
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "benchmarks"))
import bench_pickup  # noqa: E402


def test_percentiles_use_the_nearest_rank():
    assert bench_pickup.summary(list(range(100, 0, -1))) == {"樣本": 100, "P50": 50, "P95": 95, "P99": 99, "最大": 100}
    assert bench_pickup.summary([3.0]) == {"樣本": 1, "P50": 3.0, "P95": 3.0, "P99": 3.0, "最大": 3.0}


def test_small_run_measures_every_step_and_leaves_nothing(tmp_path, monkeypatch):
    # 正式服務的設定就算在環境變數裡，也不會傳給量測程序
    monkeypatch.setenv("PRODUCTION_MODE", "true")
    monkeypatch.setenv("NGROK_AUTHTOKEN", "must-not-be-used")
    temp, output = tmp_path / "temp", tmp_path / "result.json"
    temp.mkdir()
    command = [sys.executable, str(BACKEND / "benchmarks" / "bench_pickup.py"), "--temp", str(temp), "--photos", "30", "--history", "50",
               "--rounds", "3", "--lookups", "5", "--starts", "2", "--photo-mb", "0.01", "--json", str(output)]
    done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert done.returncode == 0, done.stderr
    (result,) = json.loads(output.read_text(encoding="utf-8"))["結果"]
    assert {name: values["樣本"] for name, values in result["毫秒"].items() if not name.startswith("寫入期間")} == {
        "首次遷移的啟動": 2, "正常啟動": 2, "新照片發布": 3, "取件判斷": 5, "檔案變動後的取件核對": 3, "刪除照片": 3,
        "單筆補發": 3, "單筆停用": 3, "批次停用": 2}
    assert not list(temp.iterdir())
    again = subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=60)
    assert again.returncode == 2  # 不覆寫既有的檔案


def test_failed_run_also_cleans_up(tmp_path):
    done = subprocess.run([sys.executable, str(BACKEND / "benchmarks" / "bench_pickup.py"), "--temp", str(tmp_path), "--photos", "-1"],
                          capture_output=True, timeout=60)
    assert done.returncode != 0 and not list(tmp_path.iterdir())


def test_session_run_measures_whole_sessions_and_mixed_requests(tmp_path):
    temp, output = tmp_path / "temp", tmp_path / "result.json"
    temp.mkdir()
    done = subprocess.run(
        [sys.executable, str(BACKEND / "benchmarks" / "bench_pickup_sessions.py"), "--temp", str(temp), "--photos", "30", "--history", "50", "--rounds", "3",
         "--sessions", "2", "--heavy", "1", "--lookups", "5", "--seconds", "1", "--photo-mb", "0.05", "--json", str(output)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert done.returncode == 0, done.stderr
    (result,) = json.loads(output.read_text(encoding="utf-8"))["結果"]
    assert {name: values["樣本"] for name, values in result["毫秒"].items()} == {
        "移動照片到場次（每次最多 500 張）": 1, "整場延長": 2, "整場縮短": 2, "單筆延長": 3, "過期整理": 1, "過期後整場重新開放": 1,
        "新照片發布": 3, "取件判斷": 5, "場次切換": 2, "整場停用": 1, "整場停用（啟動後第一次）": 1}
    requests = {"取件原圖", "取件縮圖", "LINE 查詢", "照片發布", "事件迴圈的延遲", "等待授權的鎖", "拿著授權的鎖", "照片發布等待授權的鎖"}
    mixed = {title: set(rows) for title, rows in result["混合負載（毫秒）"].items()}
    assert mixed.pop("沒有整場操作") == requests
    assert set(mixed) == {"整場延長與縮短", "整場停用", "大量照片同時過期", "場次切換"}
    for title, rows in mixed.items():
        assert requests | {title} <= rows and not [name for name in rows if "拒絕" in name and "同場次的" not in name]
    assert {"歷史紀錄處理與寫入", "授權檔寫入", "確認紀錄寫入", "舊版副本更新", "其中：磁碟同步"} < set(result["整場停用的步驟（毫秒）"]["之後"])
    assert not list(temp.iterdir())
