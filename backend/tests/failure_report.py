"""產生寫入失敗組合的原始報告：每一種組合一列 JSON，加上統計。從 backend 執行：

    python tests/failure_report.py 84 結果.jsonl                     # 7 種操作、6 個檔案、失敗 1 次或持續失敗
    python tests/failure_report.py restart 結果.jsonl                # 持續失敗，情境 A 到 E 的重新啟動
    python tests/failure_report.py 84 結果.jsonl --other-platform    # 不是 Windows 時的行為

只使用 pytest 的暫存資料夾與測試資料。執行與判定規則都來自 failure_cases.py，和 test_failures_and_restart.py 相同。
"""
import argparse
import json
import logging
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

import conftest  # noqa: E402, F401  最先載入：把 storage 與日誌指到暫存資料夾
import failure_cases as cases  # noqa: E402
from pickup_helpers import host_time, shop  # noqa: E402, F401
from test_replace_and_reopen import OPERATIONS, WRITTEN, Disk, event  # noqa: E402, F401


def combinations(kind: str) -> list:
    if kind == "84":
        return [(operation, file, times, "E") for operation in OPERATIONS for file in WRITTEN for times in (1, None)]
    return [(operation, file, None, scenario) for operation in cases.ACTIONS for file in (*WRITTEN, cases.EVERY_FILE) for scenario in cases.SCENARIOS]


def pytest_generate_tests(metafunc) -> None:
    metafunc.parametrize("combination", combinations(metafunc.config.failure_report.kind), ids=lambda one: "-".join(map(str, one)))


def test_row(event, monkeypatch, request, combination):  # noqa: F811
    logging.disable(logging.CRITICAL)
    report = request.config.failure_report
    disk = Disk(monkeypatch, windows=not report.other_platform)
    try:
        report.rows.append(cases.run_case(event, disk, *combination))
    finally:
        logging.disable(logging.NOTSET)


def plain(row: dict) -> dict:
    """一列的完整內容：記錄下來的狀態，加上結果、應有的狀態與判定。"""
    def text(state):
        return None if state is None else {"可以取件": sorted(state.open), "場次期限": state.until, "收件場次": state.intake}
    return {**row, "結果分類": cases.outcome(row), "狀態": {phase: text(state) for phase, state in row["狀態"].items()},
            "應有的狀態": {phase: text(cases.expected(row, phase)) for phase in row["狀態"]},
            "判定": [problem._asdict() for problem in cases.judge(row)]}


class Report:
    def __init__(self, options: argparse.Namespace) -> None:
        self.kind, self.other_platform, self.rows = options.kind, options.other_platform, []

    def pytest_configure(self, config) -> None:
        config.failure_report = self


def main() -> int:
    parser = argparse.ArgumentParser(description="寫入失敗組合的原始報告")
    parser.add_argument("kind", choices=["84", "restart"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--other-platform", action="store_true", help="不模擬 Windows：不重試")
    options = parser.parse_args()
    report = Report(options)
    code = pytest.main(["-q", "-p", "no:cacheprovider", str(Path(__file__).resolve())], plugins=[report])
    total = cases.summary(report.rows)
    if code or len(report.rows) != len(combinations(options.kind)):
        print("沒有執行完，不寫入報告", file=sys.stderr)
        return 1
    options.output.write_text("".join(json.dumps(plain(row), ensure_ascii=False) + "\n" for row in report.rows), encoding="utf-8")
    options.output.with_suffix(".summary.json").write_text(json.dumps(total, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, value in total.items():
        sys.stdout.buffer.write(f"{name}：{value}\n".encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
