"""在伺服器上查看或重設後台「系統參數」（不需開啟後台）。

主要用途：IP 白名單或信任網址設錯、被擋在後台外時，透過 SSH 在伺服器上執行：

    python -m app.settings_cli reset-access

ngrok Traffic Policy 寫錯、經 ngrok 連不進後台時：

    python -m app.settings_cli clear-ngrok-policy

（清除後需重新啟動 ngrok 才會生效：經 ssh -L 通道進後台按停止／啟動，或重新啟動服務。）

執行中的服務會在幾秒內自動套用，不需要重新啟動。請以執行服務的同一個帳號執行，
避免設定檔的擁有者改變。有設定對應環境變數的項目以環境變數為準，這裡無法修改。
"""
from __future__ import annotations

import argparse
import json
import sys

from app import ngrok_policy
from app.config import NGROK_TRAFFIC_POLICY_FILE, SYSTEM_ACCESS_SETTING_KEYS, SYSTEM_SETTING_SPECS, SYSTEM_SETTINGS_FILE
from app.runtime_settings import RuntimeSettings, SettingsValidationError


def _settings() -> RuntimeSettings:
    return RuntimeSettings(SYSTEM_SETTING_SPECS, SYSTEM_SETTINGS_FILE)


def _show(settings: RuntimeSettings) -> None:
    for item in settings.describe():
        source = "環境變數" if item["env_locked"] else ("後台設定" if item["customized"] else "預設")
        print(f"{item['key']} = {json.dumps(item['value'], ensure_ascii=False)}  [{source}: {item['env']}]")


def _reset(settings: RuntimeSettings, keys: list[str]) -> int:
    known = {item["key"] for item in settings.describe()}
    unknown = [key for key in keys if key not in known]
    if unknown:
        print(f"未知的設定：{', '.join(unknown)}", file=sys.stderr)
        return 2
    locked = [key for key in keys if settings.env_locked(key)]
    for key in locked:
        print(f"略過 {key}：由環境變數設定，請修改環境變數後重新啟動服務", file=sys.stderr)
    targets = [key for key in keys if key not in locked]
    if not targets:
        return 1 if locked else 0
    try:
        changed = settings.update({key: None for key in targets})
    except SettingsValidationError as exc:
        print(f"失敗：{exc}", file=sys.stderr)
        return 1
    for key in targets:
        print(f"{key} 已恢復預設：{json.dumps(settings.get(key), ensure_ascii=False)}"
              + ("" if key in changed else "（原本就是預設）"))
    print("執行中的服務會在幾秒內自動套用。")
    return 1 if locked else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.settings_cli", description="查看或重設後台系統參數")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", help="列出所有系統參數與來源")
    sub.add_parser("reset-access", help="清除 IP 白名單、信任網址與 CORS（被擋在後台外時使用）")
    sub.add_parser("clear-ngrok-policy", help="清除後台設定的 ngrok Traffic Policy（被 policy 擋在外面時使用）")
    reset = sub.add_parser("reset", help="把指定的參數恢復預設")
    reset.add_argument("keys", nargs="+", metavar="KEY")
    args = parser.parse_args(argv)
    settings = _settings()
    if args.command == "show":
        _show(settings)
        return 0
    if args.command == "clear-ngrok-policy":
        if ngrok_policy.clear_policy(NGROK_TRAFFIC_POLICY_FILE):
            print("ngrok Traffic Policy 已清除。執行中的 ngrok 仍使用舊規則，請停止後重新啟動 ngrok（或重新啟動服務）。")
        else:
            print("目前沒有設定 ngrok Traffic Policy。")
        return 0
    keys = list(SYSTEM_ACCESS_SETTING_KEYS) if args.command == "reset-access" else args.keys
    return _reset(settings, keys)


if __name__ == "__main__":
    sys.exit(main())
