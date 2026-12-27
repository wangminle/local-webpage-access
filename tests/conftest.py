"""全局 pytest 隔离夹具。

BUG-1544：``setup_logging()`` 会将 ``local_webpage_access`` 根 logger 的
``propagate`` 置为 ``False`` 并把 ``_CONFIGURED`` 置为 ``True``。同一进程或
xdist worker 内后续依赖 root ``caplog`` 的用例会因此丢失日志记录。
本夹具在每条用例结束后恢复该 logger 状态并关闭用例期间新增的 handler。
"""

from __future__ import annotations

import contextlib
import logging

import pytest

from local_webpage_access import logging as lwa_logging


@pytest.fixture(autouse=True)
def _restore_lwa_root_logger():
    root = logging.getLogger("local_webpage_access")
    orig_handlers = list(root.handlers)
    orig_level = root.level
    orig_propagate = root.propagate
    orig_configured = lwa_logging._CONFIGURED
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in orig_handlers:
                root.removeHandler(handler)
                with contextlib.suppress(Exception):
                    handler.close()
        root.handlers[:] = orig_handlers
        root.setLevel(orig_level)
        root.propagate = orig_propagate
        lwa_logging._CONFIGURED = orig_configured
