"""
URL 工具模块 - 处理短链接、重定向等

v3.2.0g:
- ``print`` → ``logging.getLogger(__name__)``，--json 模式下不污染 stdout
- 短链域名判断改用 ``urlparse(...).hostname`` 精确匹配
  （原 ``"b23.tv" in url`` 子串匹配可被 ``http://b23.tv@127.0.0.1/`` 绕过）
"""

from __future__ import annotations

import logging
import re
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# 需要重定向解析的短链域名（精确到主机名，含子域）
_RESOLVABLE_SHORT_DOMAINS = ("b23.tv", "v.douyin.com")

# 平台 URL 指纹（单一事实来源）：平台名 → 平台域名列表。
#
# batch_cli._detect_platform / mcp_server._tool_detect_platform /
# inputs.parse_source 三处平台识别共用这张表，避免各自维护一份
# 域名清单后渐渐漂移。检测走 :func:`host_matches` 的主机名精确/子域
# 匹配 —— 历史上的「小写 URL 子串匹配」可被
# ``https://evil.com/mp.weixin.qq.com/s`` 这类路径伪装绕过，把带微信
# cookies 的请求引向任意主机（2026-10-29 对抗性审查 P0-1），已废弃。
# 「是不是真的该平台资源」仍由下载器入口二次校验。表中顺序即匹配优先级。
_PLATFORM_FINGERPRINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bilibili", ("bilibili.com", "b23.tv")),
    ("douyin", ("douyin.com", "iesdouyin.com", "douyinvod.com")),
    ("youtube", ("youtube.com", "youtu.be", "youtube-nocookie.com")),
    ("xiaohongshu", ("xiaohongshu.com", "xhslink.com")),
    ("wechat_mp", ("mp.weixin.qq.com",)),
    ("tiktok", ("tiktok.com",)),
)


def match_platform(url: str) -> Optional[str]:
    """Detect the platform of a URL via :data:`_PLATFORM_FINGERPRINTS`.

    Matching is hostname-based (exact or subdomain, see :func:`host_matches`).
    Returns the platform id (``bilibili`` / ``douyin`` / …) or ``None`` when
    nothing matches or ``url`` is empty. No network I/O; whether the URL is
    genuinely a resource of that platform is re-verified by the downloader.
    """
    if not url:
        return None
    for platform, domains in _PLATFORM_FINGERPRINTS:
        if host_matches(url, domains):
            return platform
    return None


def _hostname(url: str) -> str:
    """取 URL 的主机名（小写）；解析失败返回空串。

    用 hostname 而不是子串匹配，避免 ``http://b23.tv@127.0.0.1/``
    （实际主机是 127.0.0.1）或 ``https://www.bilibili.com/b23.tv``
    （路径里的假域名）被误判。
    """
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:  # pragma: no cover - urlparse 极少抛异常
        return ""


def host_matches(url: str, domains: tuple) -> bool:
    """True when the URL's hostname exactly matches (or is a subdomain of)
    one of the given registrable domains.

    Public matching primitive shared by platform routing
    (:func:`match_platform`), short-link detection and the downloader-level
    host assertions. Hostname — not substring — so ``http://b23.tv@127.0.0.1/``
    (real host ``127.0.0.1``) and ``https://www.bilibili.com/b23.tv`` (fake
    domain in the path) both fail.
    """
    return _host_matches(url, domains)


def _host_matches(url: str, domains: tuple) -> bool:
    """主机名精确（或子域）匹配给定域名列表。"""
    host = _hostname(url)
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in domains)


def is_short_link(url: str) -> bool:
    """True 当 URL 会被 :func:`resolve_short_url` 跟随重定向解析。

    供 web 层在提交时对短链的*最终*重定向目标做 SSRF 复查 ——
    原始 hostname 合法不代表重定向目标合法(开放重定向/域名接管场景)。
    只匹配真正会被跟随的 ``_RESOLVABLE_SHORT_DOMAINS``。
    """
    return _host_matches(url, _RESOLVABLE_SHORT_DOMAINS)


def resolve_short_url(url: str, timeout: int = 10) -> Optional[str]:
    """
    解析短链接，获取重定向后的真实 URL

    Args:
        url: 短链接 URL
        timeout: 请求超时时间（秒）

    Returns:
        解析后的真实 URL，或 None（如果解析失败）
    """
    if not url.startswith("http"):
        url = "https://" + url

    # 检查是否是可解析的短链接（b23.tv / v.douyin.com，按主机名精确匹配）
    if not _host_matches(url, _RESOLVABLE_SHORT_DOMAINS):
        return url

    try:
        logger.info("解析短链接: %s", url)

        # 创建请求，设置 User-Agent
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
        }
        req = urllib.request.Request(url, headers=headers, method="HEAD")

        # 发送请求，允许自动重定向
        # B310 已审计：上面强制 https 前缀，且仅 _RESOLVABLE_SHORT_DOMAINS
        # 白名单主机（b23.tv / v.douyin.com 等）会走到这里；解析短链重定向
        # 正是本函数的职责。
        with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec B310
            real_url: str = response.url
            logger.info("解析成功: %s", real_url)
            return real_url

    except urllib.error.HTTPError as e:
        # HEAD 请求可能被拒绝，尝试 GET 请求
        if e.code in [403, 405, 412]:
            try:
                req = urllib.request.Request(url, headers=headers)
                # 行内 nosec 的理由同上（https 前缀 + 白名单主机）
                with urllib.request.urlopen(req, timeout=timeout) as response:  # nosec B310
                    # mypy 2.5 起:未标注的 Any 赋值会让后续 return 触发
                    # no-any-return,这里与上方分支一样显式标注(独立命名,
                    # 避免对 135 行已声明变量的 no-redef)。
                    retry_url: str = response.url
                    logger.info("解析成功: %s", retry_url)
                    return retry_url
            except Exception as e2:
                logger.warning("GET 请求也失败: %s (%s)", url, e2)
        else:
            logger.warning("HTTP 错误: %s (%s)", url, e)

    except Exception as e:
        logger.warning("解析短链接失败: %s (%s)", url, e)

    return None


def extract_bvid(url: str) -> Optional[str]:
    """
    从 URL 中提取 BV 号

    Args:
        url: Bilibili URL

    Returns:
        BV 号，或 None
    """
    # 匹配 BV 号格式：BV 开头，后跟 10 个字符
    bv_match = re.search(r"BV[a-zA-Z0-9]{10}", url)
    if bv_match:
        return bv_match.group(0)
    return None


_PAGE_QS_RE = re.compile(r"[?&]p=(\d+)")


def _extract_page(url: str) -> Optional[int]:
    """提取多 P 选择参数 ``p=N``；不存在或为 P1 返回 None（P1 即默认页）。"""
    match = _PAGE_QS_RE.search(url or "")
    if not match:
        return None
    page = int(match.group(1))
    return page if page > 1 else None


def normalize_bilibili_url(url: str) -> tuple[Optional[str], Optional[str]]:
    """
    规范化 Bilibili URL

    Args:
        url: 原始 URL

    Returns:
        (规范化后的 URL, BV 号)
    """
    # 先解析短链接
    real_url = resolve_short_url(url)
    if not real_url:
        real_url = url

    # 提取 BV 号
    bvid = extract_bvid(real_url)

    # 如果有 BV 号，构建标准 URL
    if bvid:
        standard_url = f"https://www.bilibili.com/video/{bvid}"
        # 保留多 P 选择参数，否则 ?p=N 一律落到 P1
        page = _extract_page(real_url)
        if page:
            standard_url += f"?p={page}"
        return standard_url, bvid

    return real_url, None
