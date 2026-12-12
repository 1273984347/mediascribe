"""Browser management — one shared browser instance instead of one per call.

Notes from the P1-14 consolidation:

- ``get_user_url_from_video`` / ``get_user_videos`` (author-page parsing) are
  Douyin-specific and not covered by the core package
  ``mediascribe.downloaders.douyin``, so they stay here.
- ``get_media_url_fast`` also **stays independent of the core downloader**:
  it relies on the ``BrowserManager`` singleton of this module to reuse the
  browser, and passes anti-bot arguments such as
  ``--disable-blink-features=AutomationControlled``. The core
  ``DouyinDownloader._extract_media_url_with_browser`` starts a new browser
  per call without those arguments, and forcing this onto it would break the
  anti-bot behaviour. The two implementations are therefore kept apart and
  only reviewed against each other.

v3.2.0g:

- ``print`` became ``logging.getLogger(__name__)``, so ``--json`` mode keeps
  stdout clean.
- When the singleton already exists with a different ``headless`` argument,
  a warning is logged and the existing instance is kept (the difference is
  no longer ignored silently, and a second browser is never started).
- ``get_user_videos`` takes its initial wait, scroll pause and scroll-round
  count as parameters (v3 passes ``BatchConfig.scroll_pause`` /
  ``max_scroll_rounds``) instead of hard-coded sleep(3)/sleep(2) and a rule
  of thumb.
- ``BrowserManager.close_if_running()`` closes the browser only if an
  instance exists and never starts one (used for final cleanup).
"""

import logging
import re
import time
from typing import Any, ClassVar, Dict, List, Optional

logger = logging.getLogger(__name__)


class BrowserManager:
    """Manages one shared browser instance (singleton)."""

    _instance: ClassVar[Optional["BrowserManager"]] = None
    _initialized: bool  # Declared at class level: __init__ tests with hasattr before assigning.
    _headless: bool

    def __new__(cls, *args: object, **kwargs: object) -> "BrowserManager":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, headless: bool = True) -> None:
        if hasattr(self, "_initialized") and self._initialized:
            if getattr(self, "_headless", headless) != headless:
                logger.warning(
                    "BrowserManager 已存在（headless=%s），忽略新的 headless=%s 参数，"
                    "沿用现有浏览器实例",
                    self._headless,
                    headless,
                )
            return

        from playwright.sync_api import sync_playwright

        self._headless = headless
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.launch(
                headless=headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            self._context = self._browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                locale="zh-CN",
            )
        except Exception:
            # An unstopped sync Playwright leaves a running event loop in the
            # calling thread, which breaks every later asyncio.run() there.
            self.close()
            raise
        self._initialized = True

    @classmethod
    def close_if_running(cls) -> None:
        """Close the browser only if an instance exists; never starts one."""
        if cls._instance is not None:
            cls._instance.close()

    def new_page(self) -> Any:
        """Open a new page in the shared context."""
        return self._context.new_page()

    def close(self) -> None:
        """Close every resource this instance owns, best effort per resource.

        ``__del__`` comes through here too, and the instance being collected
        may be a stale one from before the slot was handed to a newer
        instance.  Only the instance currently holding the slot may clear it,
        otherwise the live browser is thrown away and silently replaced.
        """
        owned = (
            (getattr(self, "_context", None), "close"),
            (getattr(self, "_browser", None), "close"),
            (getattr(self, "_playwright", None), "stop"),
        )
        for resource, method in owned:
            try:
                if resource is not None:
                    getattr(resource, method)()
            except Exception:
                pass
        if BrowserManager._instance is self:
            BrowserManager._instance = None
        self._initialized = False

    def __del__(self) -> None:
        self.close()


def get_user_url_from_video(video_url: str, headless: bool = True) -> Optional[str]:
    """Extract the author-page URL from a single video URL."""
    browser_mgr = BrowserManager(headless=headless)
    page = browser_mgr.new_page()
    user_url = None

    try:
        page.goto(video_url, wait_until="domcontentloaded", timeout=30000)
        # Poll the page: the user id shows up once the page has rendered.
        for _ in range(10):
            html = page.content()
            patterns = [
                r'"sec_uid":"(MS4wLjABAAAA[A-Za-z0-9_\-]+)"',
                r"sec_uid=(MS4wLjABAAAA[A-Za-z0-9_\-]+)",
            ]
            for pattern in patterns:
                matches = re.findall(pattern, html)
                if matches:
                    user_url = f"https://www.douyin.com/user/{matches[0]}"
                    break
            if user_url:
                break
            time.sleep(0.5)
    except Exception as e:
        logger.warning("提取作者主页失败: %s (%s)", video_url, e)
    finally:
        try:
            page.close()
        except Exception:
            pass

    return user_url


def get_user_videos(
    user_url: str,
    max_videos: int = 20,
    headless: bool = True,
    initial_wait: float = 3.0,
    scroll_pause: float = 2.0,
    max_scroll_rounds: Optional[int] = None,
) -> List[Dict]:
    """Collect a creator's past videos from their author page.

    Since v3.2.0g ``initial_wait`` (seconds to let the first screen render),
    ``scroll_pause`` (seconds to wait after each scroll) and
    ``max_scroll_rounds`` (scroll limit) are injected by the caller (v3 passes
    ``BatchConfig.scroll_pause`` / ``max_scroll_rounds``) instead of the
    hard-coded sleep(3)/sleep(2) and a rule of thumb.
    """
    browser_mgr = BrowserManager(headless=headless)
    page = browser_mgr.new_page()

    videos = []
    seen_urls = set()

    try:
        page.goto(user_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(initial_wait)  # give the page time to render

        if max_scroll_rounds is None:
            # Historical behaviour: estimate the round count from max_videos.
            scroll_rounds = (max_videos // 12) + 3
        else:
            scroll_rounds = max(1, int(max_scroll_rounds))
        no_change_count = 0

        for round_idx in range(scroll_rounds):
            html = page.content()
            pattern = re.compile(r'href="(/video/\d+)"')
            matches = pattern.findall(html)

            new_count = 0
            for match in matches:
                full_url = f"https://www.douyin.com{match}"
                if full_url not in seen_urls:
                    seen_urls.add(full_url)
                    videos.append(
                        {
                            "url": full_url,
                            "video_id": match.replace("/video/", ""),
                        }
                    )
                    new_count += 1

            logger.info("第 %d 轮: +%d 个 (累计 %d)", round_idx + 1, new_count, len(videos))

            if len(videos) >= max_videos:
                break

            # Stop once two consecutive rounds add nothing.
            if new_count == 0:
                no_change_count += 1
                if no_change_count >= 2:
                    logger.info("无更多新视频，停止滚动")
                    break
            else:
                no_change_count = 0

            # Scroll to the bottom.
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            # Wait for the next batch to load.
            time.sleep(scroll_pause)

    except Exception as e:
        logger.warning("抓取作者视频失败: %s (%s)", user_url, e)
    finally:
        try:
            page.close()
        except Exception:
            pass

    return videos[:max_videos]


def get_media_url_fast(video_url: str, headless: bool = True, timeout: int = 15) -> Optional[str]:
    """Return the real media (audio) URL of a single Douyin video, quickly."""
    browser_mgr = BrowserManager(headless=headless)
    page = browser_mgr.new_page()

    captured_urls = []

    def handle_response(response):
        try:
            if "douyinvod.com" in response.url and "media-audio" in response.url:
                captured_urls.append(response.url)
        except Exception:
            pass

    page.on("response", handle_response)

    try:
        page.goto(video_url, wait_until="domcontentloaded", timeout=30000)
        # Poll every 0.5 s until a URL has been captured.
        elapsed = 0.0
        while elapsed < timeout and not captured_urls:
            time.sleep(0.5)
            elapsed += 0.5
    except Exception as e:
        logger.debug("媒体 URL 捕获中断: %s (%s)", video_url, e)
    finally:
        try:
            page.close()
        except Exception:
            pass

    return captured_urls[0] if captured_urls else None
