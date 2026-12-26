"""
ngrok Traffic Policy（後台可編輯的 YAML）

- 原始 YAML 文字存在 storage，保留管理員寫的註解。
- 儲存前先在伺服器端檢查結構（階段、規則、動作），動作細節交給 ngrok 判斷；
  ngrok 拒絕時，錯誤訊息會原樣回到後台。
- 文件：https://ngrok.com/docs/traffic-policy/
"""
from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import yaml

from app.config import (
    NGROK_TRAFFIC_POLICY_FILE,
    NGROK_TRAFFIC_POLICY_MAX_BYTES,
    NGROK_TRAFFIC_POLICY_MAX_RULES as MAX_RULES,
    NGROK_TRAFFIC_POLICY_PHASES as ALLOWED_PHASES,
)
from app.persistence import atomic_write_text

ALLOWED_RULE_KEYS = ("name", "expressions", "actions")
ALLOWED_ACTION_KEYS = ("type", "config")


class PolicyValidationError(ValueError):
    """Traffic Policy 內容不合法，訊息可直接顯示給管理員。"""


def _reject_aliases(text: str) -> None:
    """不接受 YAML 錨點／別名：轉成 JSON 時會被展開，可能讓小檔案變成巨大的設定。"""
    try:
        for token in yaml.scan(text):
            if isinstance(token, (yaml.AliasToken, yaml.AnchorToken)):
                line = token.start_mark.line + 1
                raise PolicyValidationError(f"第 {line} 行：請不要使用 YAML 錨點或別名（& / *）")
    except yaml.YAMLError as exc:
        raise PolicyValidationError(_yaml_error_message(exc)) from exc


def _yaml_error_message(exc: yaml.YAMLError) -> str:
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or str(exc)
    if mark is not None:
        return f"YAML 格式錯誤（第 {mark.line + 1} 行第 {mark.column + 1} 欄）：{problem}"
    return f"YAML 格式錯誤：{problem}"


def _check_string_list(value: Any, where: str) -> None:
    if not isinstance(value, list) or not value:
        raise PolicyValidationError(f"{where} 必須是非空的清單")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PolicyValidationError(f"{where} 的每一項都必須是非空字串")


def _check_rule(rule: Any, where: str) -> None:
    if not isinstance(rule, dict):
        raise PolicyValidationError(f"{where} 必須是物件（含 actions）")
    unknown = [key for key in rule if key not in ALLOWED_RULE_KEYS]
    if unknown:
        raise PolicyValidationError(f"{where} 有不認得的欄位：{', '.join(map(str, unknown))}（可用 name、expressions、actions）")
    if "name" in rule and not isinstance(rule["name"], str):
        raise PolicyValidationError(f"{where}.name 必須是字串")
    if "expressions" in rule:
        _check_string_list(rule["expressions"], f"{where}.expressions")
    actions = rule.get("actions")
    if not isinstance(actions, list) or not actions:
        raise PolicyValidationError(f"{where}.actions 必須是非空的清單")
    for index, action in enumerate(actions):
        action_where = f"{where}.actions[{index}]"
        if not isinstance(action, dict):
            raise PolicyValidationError(f"{action_where} 必須是物件（含 type）")
        action_type = action.get("type")
        if not isinstance(action_type, str) or not action_type.strip():
            raise PolicyValidationError(f"{action_where}.type 必須是動作名稱，例如 restrict-ips、rate-limit、deny")
        unknown = [key for key in action if key not in ALLOWED_ACTION_KEYS]
        if unknown:
            raise PolicyValidationError(f"{action_where} 有不認得的欄位：{', '.join(map(str, unknown))}（可用 type、config）")
        if "config" in action and not isinstance(action["config"], dict):
            raise PolicyValidationError(f"{action_where}.config 必須是物件")


def parse_policy(text: Optional[str]) -> Optional[Dict[str, Any]]:
    """檢查並解析 Traffic Policy YAML；空白（或只有註解）代表不使用 policy，回傳 None。"""
    text = text or ""
    if len(text.encode("utf-8")) > NGROK_TRAFFIC_POLICY_MAX_BYTES:
        raise PolicyValidationError(f"Traffic Policy 太大，上限 {NGROK_TRAFFIC_POLICY_MAX_BYTES // 1024} KB")
    if not text.strip():
        return None
    _reject_aliases(text)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyValidationError(_yaml_error_message(exc)) from exc
    if data is None:
        return None
    if not isinstance(data, dict):
        raise PolicyValidationError("最上層必須是物件，例如 on_http_request: [...]")
    unknown = [str(key) for key in data if key not in ALLOWED_PHASES]
    if unknown:
        raise PolicyValidationError(f"不認得的階段：{', '.join(unknown)}（可用 {', '.join(ALLOWED_PHASES)}）")
    total = 0
    for phase, rules in data.items():
        if rules is None:
            continue
        if not isinstance(rules, list):
            raise PolicyValidationError(f"{phase} 必須是規則清單")
        for index, rule in enumerate(rules):
            _check_rule(rule, f"{phase}[{index}]")
        total += len(rules)
    if total > MAX_RULES:
        raise PolicyValidationError(f"規則太多（{total}），上限 {MAX_RULES} 條")
    policy = {phase: rules for phase, rules in data.items() if rules}
    if not policy:
        return None
    try:
        json.dumps(policy)
    except (TypeError, ValueError) as exc:
        raise PolicyValidationError("有無法轉成 JSON 的值（例如沒加引號的日期），請用引號包起來") from exc
    return policy


def load_policy_text(path: Path = NGROK_TRAFFIC_POLICY_FILE) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def load_policy(path: Path = NGROK_TRAFFIC_POLICY_FILE) -> Optional[Dict[str, Any]]:
    """讀取已儲存的 policy；檔案被手動改壞時拋出 PolicyValidationError。"""
    return parse_policy(load_policy_text(path))


_SECRET_KEY = re.compile(r"(?i)credential|secret|password|token|authorization|api[_-]?key")


def _secrets_in(value: Any, named_secret: bool = False) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _secrets_in(item, bool(_SECRET_KEY.search(str(key))))
    elif isinstance(value, list):
        for item in value:
            yield from _secrets_in(item, named_secret and not isinstance(item, dict))
    elif named_secret and isinstance(value, str):
        yield value
        yield value.partition(":")[2]  # basic-auth 的「帳號:密碼」


@functools.lru_cache(maxsize=1)
def secret_values(text: str) -> List[str]:
    """規則裡的密碼與金鑰（例如 basic-auth 的 credentials），供日誌與錯誤訊息遮蔽。"""
    try:
        return [value.strip() for value in _secrets_in(parse_policy(text)) if value.strip()]
    except PolicyValidationError:
        return []  # 格式不正確的規則不會送給 ngrok


def save_policy_text(text: str, path: Path = NGROK_TRAFFIC_POLICY_FILE) -> Optional[Dict[str, Any]]:
    """驗證後以原子方式寫入；空白內容會刪除檔案。回傳解析後的 policy。"""
    policy = parse_policy(text)
    if policy is None and not (text or "").strip():
        path.unlink(missing_ok=True)
        return None
    normalized = text.replace("\r\n", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, normalized)
    return policy


def clear_policy(path: Path = NGROK_TRAFFIC_POLICY_FILE) -> bool:
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


TEMPLATES: List[Dict[str, str]] = [
    {
        "id": "admin-ip-allowlist",
        "title": "後台只允許指定 IP",
        "description": "經 ngrok 進來的 /admin、/api/admin、/api/auth 只放行清單內的 IP，其他回 403。請先把 IP 換成你自己的。",
        "yaml": """on_http_request:
  - name: 後台只允許指定 IP
    expressions:
      - "req.url.path.startsWith('/admin') || req.url.path.startsWith('/api/admin') || req.url.path.startsWith('/api/auth')"
    actions:
      - type: restrict-ips
        config:
          enforce: true
          allow:
            - 203.0.113.10/32   # 換成你的 IP
""",
    },
    {
        "id": "rate-limit-per-ip",
        "title": "每個 IP 請求上限",
        "description": "每個 IP 每 60 秒最多 3000 個請求，超過回 429。現場共用同一個 Wi-Fi 的客人會合併計算成一個 IP，上限設太低會把所有人一起擋住。",
        "yaml": """on_http_request:
  - name: 每個 IP 請求上限
    actions:
      - type: rate-limit
        config:
          name: per-client-ip
          algorithm: sliding_window
          capacity: 3000  # 共用 Wi-Fi 的客人算同一個 IP，不要設太低
          rate: 60s
          bucket_key:
            - conn.client_ip
""",
    },
    {
        "id": "block-scanners",
        "title": "擋掉常見掃描路徑",
        "description": "在 ngrok 邊緣就把 .env、.git、wp-*、*.php 之類的掃描請求回 404，不會進到伺服器。",
        "yaml": """on_http_request:
  - name: 擋掉常見掃描路徑
    expressions:
      - "req.url.path.startsWith('/.env') || req.url.path.startsWith('/.git') || req.url.path.startsWith('/wp-') || req.url.path.endsWith('.php')"
    actions:
      - type: deny
        config:
          status_code: 404
""",
    },
    {
        "id": "block-crawlers",
        "title": "擋掉搜尋引擎與 AI 爬蟲",
        "description": "User-Agent 屬於搜尋引擎、AI 訓練或 SEO 爬蟲時回 403。LINE、Facebook、Discord 等聊天軟體的連結預覽與 LINE Webhook 不受影響，一般訪客也照常使用。",
        "yaml": """on_http_request:
  - name: 擋掉搜尋引擎與 AI 爬蟲
    expressions:
      - >-
        !req.url.path.startsWith('/api/line/') && (
        req.user_agent.contains('Googlebot')
        || req.user_agent.contains('bingbot')
        || req.user_agent.contains('Baiduspider')
        || req.user_agent.contains('YandexBot')
        || req.user_agent.contains('Applebot')
        || req.user_agent.contains('DuckDuckBot')
        || req.user_agent.contains('Sogou')
        || req.user_agent.contains('PetalBot')
        || req.user_agent.contains('Bytespider')
        || req.user_agent.contains('GPTBot')
        || req.user_agent.contains('OAI-SearchBot')
        || req.user_agent.contains('ChatGPT-User')
        || req.user_agent.contains('ClaudeBot')
        || req.user_agent.contains('Claude-Web')
        || req.user_agent.contains('anthropic-ai')
        || req.user_agent.contains('PerplexityBot')
        || req.user_agent.contains('CCBot')
        || req.user_agent.contains('Amazonbot')
        || req.user_agent.contains('meta-externalagent')
        || req.user_agent.contains('cohere-ai')
        || req.user_agent.contains('Diffbot')
        || req.user_agent.contains('AhrefsBot')
        || req.user_agent.contains('SemrushBot')
        || req.user_agent.contains('MJ12bot')
        || req.user_agent.contains('DotBot')
        || req.user_agent.contains('BLEXBot')
        || req.user_agent.contains('DataForSeoBot')
        || req.user_agent.contains('SeznamBot')
        || req.user_agent.contains('serpstatbot')
        || req.user_agent.contains('Barkrowler'))
    actions:
      - type: deny
        config:
          status_code: 403
""",
    },
]
