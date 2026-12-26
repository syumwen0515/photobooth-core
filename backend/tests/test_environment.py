"""環境變數填錯時，啟動時一次列出全部；留空使用預設值。"""

import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def _run(code, **values):
    env = {**os.environ, **values}
    return subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def _config(expression, **values):
    result = _run(f"from app import config; print({expression})", PYTHONIOENCODING="utf-8", **values)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_all_mistakes_are_listed_without_a_traceback():
    result = _run("import app.main", PYTHONIOENCODING="utf-8", LOGIN_RATE_LIMIT="ten", SECURE_COOKIES="ture",
                  LOG_LEVEL="LOUD", CORS_ORIGINS="*", ADMIN_ALLOWED_NETWORKS="192.168.1.0/33", PORT="99999")
    assert result.returncode == 1
    for name in ("LOGIN_RATE_LIMIT", "SECURE_COOKIES", "LOG_LEVEL", "CORS_ORIGINS", "ADMIN_ALLOWED_NETWORKS", "PORT"):
        assert f"- {name}" in result.stderr
    assert "Traceback" not in result.stderr


def test_empty_values_use_defaults():
    assert _config("config.LOGIN_RATE_LIMIT, config.SECURE_COOKIES, config.LOG_LEVEL, config.LOG_FILE_ENABLED",
                   LOGIN_RATE_LIMIT="", SECURE_COOKIES=" ", LOG_LEVEL="", LOG_FILE_ENABLED="") == "10 False INFO True"


def test_urls_are_compared_in_lower_case():
    assert _config("config.PUBLIC_BASE_URL, *config.CSRF_TRUSTED_ORIGINS", PUBLIC_BASE_URL="HTTPS://Photo.Example.com",
                   CSRF_TRUSTED_ORIGINS="https://Admin.Example.com/") == "https://photo.example.com https://admin.example.com"


def test_settings_that_only_partly_work_are_warned_about():
    warnings = _config("*config.ENVIRONMENT_WARNINGS, sep='|'", TRUSTED_PROXY_IPS="127.0.0.1,10.0.0.300",
                       PUBLIC_BASE_URL="photo.example.com", MIN_FREE_STORAGE_BYTES="5000", LOW_STORAGE_WARNING_BYTES="10")
    assert len(warnings.split("|")) == 3
    assert "10.0.0.300" in warnings and "127.0.0.1" not in warnings


def test_hsts_covers_only_this_site_by_default():
    assert _config("config.HSTS_HEADER") == "max-age=31536000"
    assert _config("config.HSTS_HEADER", HSTS_INCLUDE_SUBDOMAINS="true").endswith("; includeSubDomains")
