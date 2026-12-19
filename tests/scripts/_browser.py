"""真实浏览器回归的 Playwright/Chrome 守卫。

默认环境缺少 playwright 或 Chrome channel 时跳过；设置
``LWA_GATE_REQUIRE_PLAYWRIGHT=1`` 后必须失败，防止严格门禁静默跳过。
"""

from __future__ import annotations

import importlib
import os

import pytest

STRICT_ENV = "LWA_GATE_REQUIRE_PLAYWRIGHT"


def _strict() -> bool:
    return os.environ.get(STRICT_ENV) == "1"


def require_playwright_sync():
    """导入 playwright.sync_api；严格模式下缺依赖直接 fail。"""
    try:
        return importlib.import_module("playwright.sync_api")
    except ImportError as exc:
        if _strict():
            pytest.fail(f"{STRICT_ENV}=1 但当前 Python 无法导入 playwright.sync_api: {exc}")
        pytest.skip(f"playwright unavailable: {exc}")


def is_missing_chrome_error(exc: BaseException) -> bool:
    """只识别浏览器/channel 缺失错误，不吞掉页面逻辑或连接错误。"""
    message = str(exc).lower()
    return (
        "chromium distribution 'chrome' is not found" in message
        or ("executable doesn't exist" in message and "chrome" in message)
        or ("channel" in message
            and "chrome" in message
            and ("not found" in message or "is not installed" in message))
    )


def launch_chrome(playwright):
    """启动系统 Chrome channel；缺失时按严格模式 fail 或 skip，其余错误原样抛出。"""
    try:
        return playwright.chromium.launch(channel="chrome", headless=True)
    except Exception as exc:  # noqa: BLE001
        if not is_missing_chrome_error(exc):
            raise
        if _strict():
            pytest.fail(f"{STRICT_ENV}=1 但无法启动 Chrome channel: {exc}")
        pytest.skip(f"chrome channel unavailable: {exc}")