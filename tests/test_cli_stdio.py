"""O3 (2026-12-06 复盘): CLI stdio 行缓冲回归测试。

后台跑 ``python -m mediascribe transcribe`` 时 stdout 是块缓冲,
日志长时间为空(下载完成只能靠 output/ 目录变化确认), 影响规则 7 的
实时落盘。``_force_utf8_stdio`` 重配 stdio 时必须同时请求
``line_buffering=True``, 让每行日志即写即刷。
"""

import sys
import unittest.mock as mock

from mediascribe.__main__ import _force_utf8_stdio


class _FakeStream:
    """带 reconfigure 探测的最小流桩(模拟真实 TextIOWrapper)。"""

    def __init__(self):
        self.kwargs = None

    def reconfigure(self, **kwargs):
        self.kwargs = kwargs


class _NoReconfigureStream:
    """没有 reconfigure 的流(pytest 捕获流等)必须被安静跳过。"""


def test_force_utf8_stdio_requests_line_buffering():
    out, err = _FakeStream(), _FakeStream()
    with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
        _force_utf8_stdio()
    assert out.kwargs == {"encoding": "utf-8", "errors": "replace", "line_buffering": True}
    assert err.kwargs == {"encoding": "utf-8", "errors": "replace", "line_buffering": True}


def test_force_utf8_stdio_skips_streams_without_reconfigure():
    out, err = _NoReconfigureStream(), _NoReconfigureStream()
    with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
        _force_utf8_stdio()  # 不抛异常即通过
