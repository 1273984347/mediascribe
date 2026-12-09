"""
Internationalization (i18n) - English/Chinese bilingual support
国际化支持 - 中英文双语
"""

import locale
import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional


# Default language detection
def detect_language() -> str:
    """
    Detect user's preferred language.

    Returns:
        "zh" for Chinese, "en" for English (default)
    """
    # 1. Check environment variable
    env_lang = os.environ.get("MEDIASCRIBE_LANG") or os.environ.get("LANG")
    if env_lang:
        env_lang = env_lang.lower()
        if env_lang.startswith("zh"):
            return "zh"
        if env_lang.startswith("en"):
            return "en"

    # 2. Check system locale
    #    locale.getdefaultlocale() 自 3.12 起弃用；优先 getlocale()。
    #    Windows 上 getlocale() 未 setlocale 时可能返回 (None, None)，
    #    此时回落 LC_ALL / LC_CTYPE，再回落旧 getdefaultlocale()（抑制
    #    弃用警告）以保持 Windows 中文系统的检测行为。
    sys_locale: Optional[str] = None
    try:
        sys_locale = locale.getlocale()[0]
    except Exception:
        sys_locale = None
    if not sys_locale:
        sys_locale = os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE")
    if not sys_locale:
        try:
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                sys_locale = locale.getdefaultlocale()[0]
        except Exception:
            sys_locale = None
    if sys_locale and sys_locale.lower().startswith("zh"):
        return "zh"

    # 3. Default to English
    return "en"


# Language registry
class Messages:
    """Bilingual messages registry"""

    # ==================== Header / 标题 ====================
    HEADER_TITLE = {
        "en": "MediaScribe - Batch Transcription",
        "zh": "MediaScribe - 批量转录",
    }

    # ==================== Steps / 步骤 ====================
    STEP_FETCH_USER = {
        "en": "Step 1: Fetching creator's profile...",
        "zh": "步骤1: 正在获取作者主页...",
    }

    STEP_FETCH_VIDEOS = {
        "en": "Step 2: Fetching creator's videos...",
        "zh": "步骤2: 正在获取作者往期视频...",
    }

    STEP_PROCESS = {
        "en": "Step 3: Processing videos...",
        "zh": "步骤3: 正在处理视频...",
    }

    # ==================== Success / 成功 ====================
    SUCCESS_USER_URL = {
        "en": "Creator's profile: {url}",
        "zh": "作者主页: {url}",
    }

    SUCCESS_VIDEOS_FOUND = {
        "en": "Found {count} videos",
        "zh": "共找到 {count} 个视频",
    }

    SUCCESS_TRANSCRIBE = {
        "en": "Transcription completed: {name}",
        "zh": "转录完成: {name}",
    }

    SUCCESS_BATCH = {
        "en": "Batch processing completed!",
        "zh": "批量处理完成！",
    }

    # ==================== Errors / 错误 ====================
    ERROR_NO_USER = {
        "en": "Failed to fetch creator's profile",
        "zh": "无法获取作者主页",
    }

    ERROR_NO_VIDEOS = {
        "en": "No videos found",
        "zh": "未找到任何视频",
    }

    ERROR_MEDIA_URL = {
        "en": "Failed to fetch media URL",
        "zh": "无法获取媒体URL",
    }

    ERROR_DOWNLOAD = {
        "en": "Download failed",
        "zh": "下载失败",
    }

    ERROR_TRANSCRIBE = {
        "en": "Transcription failed",
        "zh": "转录失败",
    }

    ERROR_BROWSER = {
        "en": "Browser error: {error}",
        "zh": "浏览器错误: {error}",
    }

    ERROR_NETWORK = {
        "en": "Network error: {error}",
        "zh": "网络错误: {error}",
    }

    # ==================== Warnings / 警告 ====================
    WARN_INTERRUPT = {
        "en": "User interrupted",
        "zh": "用户中断",
    }

    WARN_NO_NEW_VIDEOS = {
        "en": "No more new videos, stopping",
        "zh": "无更多新视频，停止滚动",
    }

    # ==================== Info / 信息 ====================
    INFO_CONFIG = {
        "en": "Current configuration",
        "zh": "当前配置",
    }

    INFO_CACHE_STATS = {
        "en": "Cache stats: total={total}, success={success}, failed={failed}",
        "zh": "缓存统计: 总 {total} | 成功 {success} | 失败 {failed}",
    }

    INFO_SKIP_PROCESSED = {
        "en": "Skipped {count} already-processed videos",
        "zh": "跳过已处理: {count} 个",
    }

    INFO_ELAPSED = {
        "en": "Elapsed: {time}",
        "zh": "已用时: {time}",
    }

    # ==================== Prompt / 提示 ====================
    PROMPT_MANUAL_DOUYIN = {
        "en": "How to get Douyin media URL manually:",
        "zh": "如何手动获取抖音媒体URL:",
    }

    PROMPT_MANUAL_STEPS = {
        "en": "1. Open Douyin video in browser\n2. Press F12 -> Network tab\n3. Play video, find request starting with douyinvod.com\n4. Copy the URL",
        "zh": "1. 在浏览器中打开抖音视频\n2. 按 F12 -> Network 标签\n3. 播放视频，找到 douyinvod.com 开头的请求\n4. 复制该 URL",
    }

    # ==================== CLI / 命令行 ====================
    CLI_DESCRIPTION = {
        "en": "Batch-transcribe a Douyin creator's archive",
        "zh": "批量转录抖音作者往期内容",
    }

    CLI_EPILOG = {
        "en": """
Examples:
  # Auto-discover creator from a single video
  python -m mediascribe archive --from-video "https://v.douyin.com/xxxxx/" -n 10

  # Provide a creator profile URL directly
  python -m mediascribe archive --user "https://www.douyin.com/user/MS4wLjABAAAAxxxx" -n 20

  # Use a config file
  python -m mediascribe archive --config my_config.json

Environment variables:
  MEDIASCRIBE_BATCH_HEADLESS       Run browser in headless mode
  MEDIASCRIBE_BATCH_MAX_VIDEOS     Maximum number of videos
  MEDIASCRIBE_BATCH_WORKERS        Concurrency level
  MEDIASCRIBE_BATCH_LANGUAGE       Transcription language
  MEDIASCRIBE_BATCH_OUTPUT_DIR     Output directory
        """,
        "zh": """
示例:
  # 从视频URL自动获取作者主页
  python -m mediascribe archive --from-video "https://v.douyin.com/xxxxx/" -n 10

  # 直接提供作者主页
  python -m mediascribe archive --user "https://www.douyin.com/user/MS4wLjABAAAAxxxx" -n 20

  # 使用配置文件
  python -m mediascribe archive --config my_config.json

环境变量:
  MEDIASCRIBE_BATCH_HEADLESS       是否无头模式
  MEDIASCRIBE_BATCH_MAX_VIDEOS     最大视频数
  MEDIASCRIBE_BATCH_WORKERS        并发数
  MEDIASCRIBE_BATCH_LANGUAGE       转录语言
  MEDIASCRIBE_BATCH_OUTPUT_DIR     输出目录
        """,
    }

    CLI_HELP_FROM_VIDEO = {
        "en": "Auto-discover creator from a video URL",
        "zh": "从视频URL自动获取作者主页",
    }

    CLI_HELP_USER = {
        "en": "Creator profile URL",
        "zh": "作者主页URL",
    }

    CLI_HELP_NUM = {
        "en": "Maximum number of videos (default: 10)",
        "zh": "最大视频数量 (默认: 10)",
    }

    CLI_HELP_WORKERS = {
        "en": "Concurrency level (default: 1)",
        "zh": "并发数 (默认: 1)",
    }

    CLI_HELP_NO_HEADLESS = {
        "en": "Disable headless browser mode",
        "zh": "禁用无头模式",
    }

    CLI_HELP_RETRIES = {
        "en": "Download retry count",
        "zh": "下载重试次数",
    }

    CLI_HELP_OUTPUT_DIR = {
        "en": "Output directory",
        "zh": "输出目录",
    }

    CLI_HELP_KEEP_AUDIO = {
        "en": "Keep audio files after transcription",
        "zh": "保留音频文件",
    }

    CLI_HELP_CONFIG = {
        "en": "Config file path (JSON)",
        "zh": "配置文件路径 (JSON)",
    }

    CLI_HELP_ENGINE = {
        "en": (
            "ASR engine (default: auto; prefers faster-whisper, falls back to whisper "
            "with a notice)"
        ),
        "zh": "ASR 引擎（默认：自动；优先 faster-whisper，回退 whisper 时提示）",
    }

    CLI_HELP_OFFLINE = {
        "en": "Declare that this machine is offline; missing models become blocking",
        "zh": "声明当前机器离线；缺失模型将作为阻塞项",
    }

    CLI_HELP_ALLOW_MODEL_DOWNLOAD = {
        "en": "Allow downloading missing model weights (no transcription content is uploaded)",
        "zh": "允许下载缺失的模型权重（不会上传转录内容）",
    }

    CLI_HELP_BATCHED = {
        "en": (
            "faster-whisper batched inference: decode in batches with the same "
            "weights, much higher throughput on long audio. Checkpoint resume, "
            "slice resume and cross-check sampling paths automatically fall back "
            "to sequential"
        ),
        "zh": (
            "faster-whisper 批量推理：同权重分批解码，长音频吞吐显著提升。"
            "checkpoint 续跑/resume 切片/交叉校对采样路径自动回退单遍"
        ),
    }

    CLI_HELP_PREFETCH_DOWNLOAD = {
        "en": (
            "Prefetch the next video (media URL + download) in the background "
            "while the current one transcribes (single-worker mode). Costs "
            "extra RAM for a background browser during ASR - do not combine "
            "with tight-memory large-model runs"
        ),
        "zh": (
            "单 worker 模式下，当前视频转录期间后台预取下一视频（媒体URL+下载）。"
            "转录期间多驻留一个浏览器进程耗内存 —— 内存紧张的大模型跑批勿开"
        ),
    }

    INFO_PREFETCH_ON = {
        "en": "Download prefetch on: next video fetched while current one transcribes",
        "zh": "下载预取已开启：当前视频转录期间后台预取下一视频",
    }

    CLI_HELP_CACHE_DIR = {
        "en": "Persistent download cache directory (default: MEDIASCRIBE_CACHE_DIR or platform cache)",
        "zh": "持久下载缓存目录（默认：MEDIASCRIBE_CACHE_DIR 或平台缓存目录）",
    }

    CLI_SELECTION_PLAN = {
        "en": (
            "Selection plan: input={input}; output={output}; "
            "engine {requested_engine}→{effective_engine} ({engine_mode}); "
            "model {requested_model}→{effective_model}; "
            "device {requested_device}→{effective_device}"
        ),
        "zh": (
            "选择计划：输入={input}；输出={output}；"
            "引擎 {requested_engine}→{effective_engine}（{engine_mode}）；"
            "模型 {requested_model}→{effective_model}；"
            "设备 {requested_device}→{effective_device}"
        ),
    }
    CLI_CONFIG_INVALID = {
        "en": "CONFIG_INVALID: {error}",
        "zh": "CONFIG_INVALID：{error}",
    }
    CLI_ENGINE_UNAVAILABLE = {
        "en": "ENGINE_UNAVAILABLE: {engine} is not available. {hint}",
        "zh": "ENGINE_UNAVAILABLE：{engine} 不可用。{hint}",
    }
    CLI_DEVICE_UNAVAILABLE = {
        "en": "DEVICE_UNAVAILABLE: requested device {device} is not available",
        "zh": "DEVICE_UNAVAILABLE：请求的设备 {device} 不可用",
    }

    CLI_HELP_LOG_LEVEL = {
        "en": "Log level",
        "zh": "日志级别",
    }

    CLI_HELP_NO_CACHE = {
        "en": "Disable resume support",
        "zh": "禁用断点续传",
    }

    CLI_HELP_CLEAR_CACHE = {
        "en": "Clear cache before running",
        "zh": "运行前清空缓存",
    }

    CLI_HELP_SAVE_CONFIG = {
        "en": "Save current config to a file",
        "zh": "保存当前配置到文件",
    }

    CLI_HELP_LANG = {
        "en": "UI language: en or zh (default: auto-detect)",
        "zh": "界面语言: en 或 zh (默认: 自动检测)",
    }

    CLI_HELP_BILINGUAL_JSON = {
        "en": "Output JSON with localised human labels alongside stable English constants (platform_label, status_label, stage_label).",
        "zh": "输出 JSON 时附带本地化的人类可读标签（platform_label / status_label / stage_label），同时保留稳定英文字段。",
    }
    CLI_HELP_JSON = {
        "en": "Output structured JSON to stdout (for AI agents / scripting)",
        "zh": "向 stdout 输出结构化 JSON（供 AI Agent / 脚本使用）",
    }

    CLI_HELP_PLATFORM = {
        "en": "Only process videos of the given platform (bilibili, douyin, youtube, xiaohongshu, wechat_mp, tiktok); repeat to allow multiple. Default: all.",
        "zh": "仅处理指定平台的视频（bilibili, douyin, youtube, xiaohongshu, wechat_mp, tiktok），可重复以允许多个；默认全部处理。",
    }
    CLI_HELP_PLATFORM_INVALID = {
        "en": "Invalid --platform value: {value}. Allowed: {allowed}.",
        "zh": "--platform 取值非法: {value}。允许: {allowed}。",
    }
    CLI_WARN_PLATFORM_SKIPPED = {
        "en": "Skipped {video_id} (platform={platform} not in filter {filter_set})",
        "zh": "已跳过 {video_id}（平台={platform} 不在过滤器 {filter_set} 内）",
    }
    CLI_PLATFORM_SUMMARY = {
        "en": "Platform filter: {allowed}",
        "zh": "平台过滤器: {allowed}",
    }

    CLI_ERROR_NO_INPUT = {
        "en": "Please provide --from-video, --user or --config",
        "zh": "请提供 --from-video, --user 或 --config",
    }

    # ==================== Runtime / 运行时 ====================
    INFO_LOAD_CONFIG = {
        "en": "Loaded config: {path}",
        "zh": "加载配置: {path}",
    }

    INFO_SAVE_CONFIG = {
        "en": "Config saved: {path}",
        "zh": "配置已保存: {path}",
    }

    INFO_BANNER_TITLE = {
        "en": "MediaScribe - Douyin Batch Transcription",
        "zh": "抖音作者往期内容批量转录",
    }

    INFO_BANNER_CONFIG = {
        "en": "Config: workers={workers}, max_videos={max_videos}",
        "zh": "配置: workers={workers}, max_videos={max_videos}",
    }

    INFO_BANNER_BROWSER_HEADLESS = {
        "en": "Browser: headless",
        "zh": "浏览器: 无头模式",
    }

    INFO_BANNER_BROWSER_VISIBLE = {
        "en": "Browser: visible",
        "zh": "浏览器: 显示模式",
    }

    INFO_BANNER_RETRIES = {
        "en": "Retries: {count}",
        "zh": "重试次数: {count}",
    }

    INFO_BANNER_CACHE_ON = {
        "en": "Resume support: enabled",
        "zh": "断点续传: 启用",
    }

    INFO_BANNER_CACHE_OFF = {
        "en": "Resume support: disabled",
        "zh": "断点续传: 禁用",
    }

    INFO_CACHE_CLEARED = {
        "en": "Cache cleared",
        "zh": "缓存已清空",
    }

    INFO_STEP1_FROM_VIDEO = {
        "en": "Step 1: Discovering creator from video URL...",
        "zh": "步骤1: 从视频URL提取作者主页...",
    }

    INFO_STEP1_USE_USER = {
        "en": "Step 1: Using provided creator profile: {url}",
        "zh": "步骤1: 使用提供的作者主页: {url}",
    }

    INFO_STEP1_LOAD_CONFIG = {
        "en": "Step 1: Loading URL from config...",
        "zh": "步骤1: 从配置加载 URL...",
    }

    INFO_STEP2 = {
        "en": "Step 2: Fetching creator's videos (max {count})...",
        "zh": "步骤2: 获取作者往期视频 (最多 {count} 个)...",
    }

    INFO_STEP2_CACHED = {
        "en": "Found {count} videos in cache",
        "zh": "缓存中有 {count} 个视频",
    }

    INFO_STEP3 = {
        "en": "Step 3: Processing videos ({count} total)...",
        "zh": "步骤3: 开始批量处理 ({count} 个视频)...",
    }

    INFO_USER_URL_MISSING = {
        "en": "Creator URL not found in config",
        "zh": "配置文件中未找到用户URL",
    }

    INFO_CLEANUP = {
        "en": "Cleaning up temporary audio files...",
        "zh": "清理临时音频文件...",
    }

    INFO_REPORT_GENERATING = {
        "en": "Generating summary report...",
        "zh": "生成汇总报告...",
    }

    INFO_DONE = {
        "en": "Batch processing completed!",
        "zh": "批量处理完成！",
    }

    INFO_DONE_TOTAL = {
        "en": "Total: {count}",
        "zh": "总数: {count}",
    }

    INFO_DONE_SUCCESS = {
        "en": "Success: {count}",
        "zh": "成功: {count}",
    }

    INFO_DONE_FAILED = {
        "en": "Failed: {count}",
        "zh": "失败: {count}",
    }

    INFO_DONE_ELAPSED = {
        "en": "Elapsed: {time}",
        "zh": "耗时: {time}",
    }

    INFO_DONE_REPORT = {
        "en": "Summary report: {path}",
        "zh": "汇总报告: {path}",
    }

    INFO_RUNNING_TOTAL = {
        "en": "Progress: {done}/{total} | Elapsed: {time}",
        "zh": "累计: {done}/{total} | 用时: {time}",
    }

    # P1-5 (2026-11-20 架构评审): bot-wall 命中后的整批指数退避提示
    # P2-4 (2026-11-20 架构评审): whisper 缺包友好提示(引擎栈转 optional)
    WHISPER_NOT_INSTALLED = {
        "en": "openai-whisper is not installed. Install it with: "
        'pip install "mediascribe[whisper]" (or use the faster-whisper engine)',
        "zh": 'openai-whisper 未安装。执行 pip install "mediascribe[whisper]" 安装，'
        "或改用 faster-whisper 引擎（默认已探测优先）",
    }

    WARN_BOT_WALL_BACKOFF = {
        "en": "Rate-limit wall hit — pausing batch for {seconds}s before continuing",
        "zh": "命中平台风控，整批暂停 {seconds}s 后继续",
    }

    # P2-5 (2026-11-20 架构评审): 孤儿 .part 清扫
    INFO_ORPHAN_PARTS_SWEPT = {
        "en": "Swept {count} orphaned .part file(s) left by killed runs",
        "zh": "清扫 {count} 个上次中断遗留的 .part 半截文件",
    }

    # P2-6 (2026-11-20 架构评审): 磁盘空间守卫
    ERROR_DISK_SPACE = {
        "en": "Insufficient disk space: need ~{needed}MB free, only {free}MB left. "
        "Free up space or tune MEDIASCRIBE_MIN_FREE_MB",
        "zh": "磁盘空间不足：需约 {needed}MB 剩余，当前仅 {free}MB。"
        "请清理磁盘或调低 MEDIASCRIBE_MIN_FREE_MB",
    }

    INFO_ALL_PROCESSED = {
        "en": "All videos have been processed already!",
        "zh": "所有视频都已处理过！",
    }

    # ==================== Progress / Cleanup (v3.2.0g) ====================
    INFO_PROGRESS_DESC = {
        "en": "Batch transcribing",
        "zh": "批量转录",
    }

    INFO_CLEANUP_KEEP_FAILED = {
        "en": "Keeping {count} file(s) from failed videos for retry",
        "zh": "保留 {count} 个失败视频的文件以供重试",
    }

    WARN_URL_UNSAFE = {
        "en": "Video {video_id}: media URL failed safety check ({reason}), url={url}, skipping",
        "zh": "视频 {video_id}: 媒体 URL 未通过安全检查（{reason}），url={url}，已跳过",
    }

    # ==================== Per-video / 单个视频 ====================
    SUCCESS_VIDEO_TRANSCRIBED = {
        "en": "[{index}/{total}] {id} - Transcription completed",
        "zh": "[{index}/{total}] {id} - 转录完成",
    }

    ERROR_VIDEO_MEDIA = {
        "en": "[{index}/{total}] {id} - Failed to fetch media URL",
        "zh": "[{index}/{total}] {id} - 无法获取媒体URL",
    }

    ERROR_VIDEO_DOWNLOAD = {
        "en": "[{index}/{total}] {id} - Download failed",
        "zh": "[{index}/{total}] {id} - 下载失败",
    }

    ERROR_VIDEO_TRANSCRIBE = {
        "en": "[{index}/{total}] {id} - Transcription failed",
        "zh": "[{index}/{total}] {id} - 转录失败",
    }

    ERROR_VIDEO_EXCEPTION = {
        "en": "[{index}/{total}] {id} - Exception: {error}",
        "zh": "[{index}/{total}] {id} - 异常: {error}",
    }

    WARN_INTERRUPTED = {
        "en": "User interrupted",
        "zh": "用户中断",
    }

    ERROR_UNHANDLED = {
        "en": "Unhandled exception: {error}",
        "zh": "未处理的异常: {error}",
    }

    # ==================== Platform-specific status / 平台状态 ====================
    # 用于 agent_output.py 中 videos[].status 字段的可读描述
    STATUS_SUCCESS = {
        "en": "success",
        "zh": "成功",
    }
    STATUS_FAILED = {
        "en": "failed",
        "zh": "失败",
    }
    STATUS_SKIPPED = {
        "en": "skipped",
        "zh": "已跳过",
    }
    STATUS_PARTIAL = {
        "en": "partial",
        "zh": "部分完成",
    }

    # Platform labels / 平台标签
    PLATFORM_BILIBILI = {
        "en": "Bilibili",
        "zh": "B站",
    }
    PLATFORM_DOUYIN = {
        "en": "Douyin",
        "zh": "抖音",
    }
    PLATFORM_YOUTUBE = {
        "en": "YouTube",
        "zh": "YouTube",
    }
    PLATFORM_XIAOHONGSHU = {
        "en": "Xiaohongshu",
        "zh": "小红书",
    }
    PLATFORM_WECHAT_MP = {
        "en": "WeChat MP",
        "zh": "微信公众号",
    }
    PLATFORM_TIKTOK = {
        "en": "TikTok",
        "zh": "TikTok",
    }
    PLATFORM_LOCAL = {
        "en": "Local file",
        "zh": "本地文件",
    }
    PLATFORM_UNKNOWN = {
        "en": "Unknown",
        "zh": "未知",
    }

    # Stage labels / 阶段标签
    STAGE_MEDIA_URL = {
        "en": "extracting media URL",
        "zh": "正在提取媒体 URL",
    }
    STAGE_DOWNLOAD = {
        "en": "downloading",
        "zh": "正在下载",
    }
    STAGE_TRANSCRIBE = {
        "en": "transcribing",
        "zh": "正在转录",
    }
    STAGE_TEXT_EXTRACT = {
        "en": "extracting text",
        "zh": "正在提取文本",
    }

    # Platform-specific error messages / 平台错误
    ERROR_YOUTUBE_BOT = {
        "en": "YouTube bot check triggered; use cookies or a residential IP",
        "zh": "触发 YouTube 机器人校验，请使用 cookies 或住宅 IP",
    }
    ERROR_XHS_LOGIN = {
        "en": "Xiaohongshu note requires login",
        "zh": "小红书笔记需要登录",
    }
    ERROR_WECHAT_RATE = {
        "en": "WeChat MP rate-limited; wait a few minutes",
        "zh": "微信公众号触发限流，请等待几分钟后重试",
    }
    ERROR_NO_PLAYWRIGHT = {
        "en": "playwright not installed; run: pip install playwright && python -m playwright install chromium",
        "zh": "未安装 playwright；请运行: pip install playwright && python -m playwright install chromium",
    }

    # Platform-specific success summaries / 平台成功汇总
    SUCCESS_YOUTUBE_DOWNLOAD = {
        "en": "YouTube video downloaded: {title}",
        "zh": "YouTube 视频已下载: {title}",
    }
    SUCCESS_XHS_DOWNLOAD = {
        "en": "Xiaohongshu note downloaded: {title}",
        "zh": "小红书笔记已下载: {title}",
    }
    SUCCESS_WECHAT_ARTICLE = {
        "en": "WeChat article extracted: {title} ({chars} chars)",
        "zh": "微信公众号文章已提取: {title}（{chars} 字）",
    }
    SUCCESS_WECHAT_VIDEO = {
        "en": "WeChat video message downloaded: {title}",
        "zh": "微信公众号视频消息已下载: {title}",
    }

    # WeChat MP OCR labels
    INFO_WECHAT_OCR_PARTIAL = {
        "en": "WeChat article OCR partial: {success}/{total} images",
        "zh": "公众号图片 OCR 部分成功: {success}/{total} 张",
    }
    INFO_WECHAT_OCR_NONE = {
        "en": "No OCR engine available; skipping image OCR",
        "zh": "未安装 OCR 引擎，跳过图片识别",
    }
    STAGE_OCR = {
        "en": "OCR-ing images",
        "zh": "正在 OCR 图片",
    }

    # Bilingual subtitle labels (for WeChat MP video messages)
    LABEL_BILINGUAL_SUBTITLE_HEADER = {
        "en": "## Subtitle (Transcription / 字幕)",
        "zh": "## 字幕（Transcription / 转录）",
    }
    LABEL_BILINGUAL_ENGINE = {
        "en": "Transcription Engine",
        "zh": "转录引擎",
    }
    LABEL_BILINGUAL_LANG = {
        "en": "Detected Language",
        "zh": "检测语言",
    }
    LABEL_BILINGUAL_SPEAKERS = {
        "en": "Speaker Diarization",
        "zh": "说话人分离",
    }
    LABEL_BILINGUAL_ENABLED = {
        "en": "Enabled",
        "zh": "已启用",
    }
    LABEL_BILINGUAL_DISABLED = {
        "en": "Disabled",
        "zh": "未启用",
    }
    LABEL_BILINGUAL_PLATFORM = {
        "en": "Platform",
        "zh": "平台",
    }
    LABEL_BILINGUAL_SEGMENT_PREFIX = {
        "en": "[Segment {idx}]",
        "zh": "[片段 {idx}]",
    }

    # ==================== Input preflight ====================
    PREFLIGHT_INPUT_INVALID = {
        "en": "INPUT_INVALID: local input is missing or not a supported audio/video file: {input}",
        "zh": "INPUT_INVALID：本地输入不存在或不是受支持的音视频文件：{input}",
    }
    PREFLIGHT_FFMPEG_MISSING = {
        "en": "FFMPEG_MISSING: local video input requires ffmpeg on PATH",
        "zh": "FFMPEG_MISSING：本地视频输入需要 PATH 中的 ffmpeg",
    }
    PREFLIGHT_OUTPUT_WRITE_FAILED = {
        "en": "OUTPUT_WRITE_FAILED: output directory is not writable: {output}",
        "zh": "OUTPUT_WRITE_FAILED：输出目录不可写：{output}",
    }
    MODEL_DOWNLOAD_NOTICE = {
        "en": (
            "Model weights are missing; download is authorized. "
            "Only model files will be downloaded; transcription content stays local."
        ),
        "zh": "模型权重缺失，已授权下载；仅下载模型文件，转录内容不会上传。",
    }
    MODEL_LOAD_FAILED = {
        "en": "MODEL_LOAD_FAILED: {engine}/{model} weights exist but could not be loaded: {exc}",
        "zh": "MODEL_LOAD_FAILED：{engine}/{model} 权重存在但加载失败：{exc}",
    }
    MODEL_PREPARE_START = {
        "en": "Preparing model {engine}/{model}; download progress is indeterminate",
        "zh": "正在准备模型 {engine}/{model}；下载进度暂无法确定",
    }
    MODEL_PREPARE_DONE = {
        "en": "Model {engine}/{model} is ready",
        "zh": "模型 {engine}/{model} 已就绪",
    }

    # ==================== Default engine resolution ====================
    RUNTIME_EXPLICIT_ENGINE_PROTECTED = {
        "en": "Explicit engine {engine} is protected; keeping it instead of switching engines",
        "zh": "显式引擎 {engine} 受保护，保留原引擎而不切换",
    }
    RUNTIME_EXPLICIT_MODEL_PROTECTED = {
        "en": "Explicit model {model} is protected; keeping it instead of degrading the model tier",
        "zh": "显式模型 {model} 受保护，保留原档位而不降档",
    }
    RUNTIME_EXPLICIT_DEVICE_PROTECTED = {
        "en": "Explicit device {device} is protected; keeping it instead of changing devices",
        "zh": "显式设备 {device} 受保护，保留原设备而不切换",
    }

    ENGINE_FALLBACK_WHISPER = {
        "en": (
            "faster-whisper is not installed; using whisper as the compatible fallback. "
            "Install faster-whisper for the recommended first-run experience."
        ),
        "zh": (
            "未安装 faster-whisper，当前使用兼容回退引擎 whisper。"
            "安装 faster-whisper 可获得推荐的首用体验。"
        ),
    }
    ENGINE_UNAVAILABLE = {
        "en": (
            "ENGINE_UNAVAILABLE: no supported ASR engine is installed. "
            "Install faster-whisper (recommended) or whisper, then retry."
        ),
        "zh": (
            "ENGINE_UNAVAILABLE：未安装可用的 ASR 引擎。"
            "请安装 faster-whisper（推荐）或 whisper 后重试。"
        ),
    }

    # ==================== Runtime guard (runtime_guard) ====================
    RUNTIME_APPLE_SWITCH = {
        "en": (
            "Apple Silicon detected, but {engine} has no Metal backend "
            "(measured: ctranslate2 raises 'unsupported device metal') "
            "⇒ switched to {new_engine} (lowest RAM; tiny measured at 291 MiB)"
        ),
        "zh": (
            "当前是 Apple Silicon，而 {engine} 没有 Metal 后端"
            "（实测 ctranslate2 直接抛 unsupported device metal）"
            " ⇒ 已改用 {new_engine}（内存占用最低，实测 tiny 仅 291 MiB）"
        ),
    }
    RUNTIME_APPLE_NO_CPP = {
        "en": (
            "Apple Silicon detected, but {engine} has no Metal backend; "
            "would switch to whisper.cpp, yet no whisper.cpp executable was "
            "found ⇒ keeping the original engine (transcription may fail). "
            "See docs/engines.md for provisioning (MEDIASCRIBE_WHISPER_CPP_BIN)"
        ),
        "zh": (
            "当前是 Apple Silicon，而 {engine} 没有 Metal 后端；"
            "本应改用 whisper.cpp，但未检测到 whisper.cpp 可执行文件"
            " ⇒ 保留原引擎（转录可能失败）。预置方式见 docs/engines.md"
            "（MEDIASCRIBE_WHISPER_CPP_BIN）"
        ),
    }
    RUNTIME_MEM_SWITCH = {
        "en": (
            "Total RAM is only {ram} MiB (pressure line {limit} MiB) "
            "⇒ switched to whisper-cpp (lowest measured peak RAM; tiny at 291 MiB)"
        ),
        "zh": (
            "机器总内存仅 {ram} MiB（压力线 {limit} MiB）"
            " ⇒ 已改用 whisper-cpp（实测峰值内存最低，tiny 仅 291 MiB）"
        ),
    }
    RUNTIME_MEM_NO_CPP = {
        "en": (
            "Total RAM is only {ram} MiB (pressure line {limit} MiB); "
            "would switch to whisper.cpp, yet no whisper.cpp executable was "
            "found ⇒ keeping the original engine and degrading the model "
            "tier instead. See docs/engines.md (MEDIASCRIBE_WHISPER_CPP_BIN)"
        ),
        "zh": (
            "机器总内存仅 {ram} MiB（压力线 {limit} MiB）；"
            "本应改用 whisper.cpp，但未检测到 whisper.cpp 可执行文件"
            " ⇒ 保留原引擎并按资源降档。预置方式见 docs/engines.md"
            "（MEDIASCRIBE_WHISPER_CPP_BIN）"
        ),
    }
    RUNTIME_VRAM_SHORT = {
        "en": (
            "Free VRAM {free} MiB (safe budget {budget} MiB) < estimated "
            "need {need} MiB for {model}"
        ),
        "zh": ("可用显存 {free} MiB（安全预算 {budget} MiB）< {model} 估算需求 {need} MiB"),
    }
    RUNTIME_RAM_SHORT = {
        "en": ("Available RAM {free} MiB < estimated need {need} MiB for {model}"),
        "zh": "可用内存 {free} MiB < {model} 估算需求 {need} MiB",
    }
    RUNTIME_LADDER_FLOOR = {
        "en": "{reason}; already the smallest tier ({model}), may still run tight",
        "zh": "{reason}；已是最小档位（{model}），仍可能吃紧",
    }
    RUNTIME_DEGRADED = {
        "en": "{reason} ⇒ degraded {old} → {new}",
        "zh": "{reason} ⇒ 已降档 {old} → {new}",
    }
    RUNTIME_RAM_ABORT = {
        "en": "System available RAM {avail:.0f} MiB fell below the abort line {mb} MiB",
        "zh": "系统可用内存 {avail:.0f} MiB 跌破紧急线 {mb} MiB",
    }
    RUNTIME_VRAM_ABORT = {
        "en": ("VRAM usage {used}/{total} MiB ({pct:.0f}%) crossed the abort line {limit:.0f}%"),
        "zh": ("显存占用 {used}/{total} MiB（{pct:.0f}%）越过紧急线 {limit:.0f}%"),
    }
    RUNTIME_TEMP_ABORT = {
        "en": "GPU temperature {temp}℃ crossed the abort line {limit}℃",
        "zh": "GPU 温度 {temp}℃ 越过紧急线 {limit}℃",
    }
    RUNTIME_OVERLOAD = {
        "en": (
            "Resource overload detected: {reason} ⇒ cancellation requested "
            "(takes effect at the next pipeline stage; the running decode "
            "block finishes first — CLI: Ctrl+C aborts immediately)"
        ),
        "zh": (
            "检测到资源过载：{reason} ⇒ 已请求中止"
            "（在下一个管线阶段生效；当前解码块会跑完 — CLI 可 Ctrl+C 立即中止）"
        ),
    }
    RUNTIME_LOG_PREFIX = {
        "en": "Resource guard: {message}",
        "zh": "资源守卫: {message}",
    }

    # ==================== whisper.cpp (transcribers/whisper_cpp) ====================
    CPP_BINARY_NOT_FOUND = {
        "en": (
            "whisper.cpp executable not found.\n"
            "  Provision: download the official prebuilt package and extract, e.g.\n"
            "    https://github.com/ggml-org/whisper.cpp/releases/download/b5130/whisper-bin-x64.zip\n"
            "  then set MEDIASCRIBE_WHISPER_CPP_BIN to the whisper-cli executable inside\n"
            "  (or extract under ~/.cache/mediascribe/whisper-cpp/bin/Release/ for auto-detection)\n"
            "  ⚠️ Provision the **whole directory** (whisper.dll / ggml*.dll included) — "
            "the official package is dynamically linked; a lone exe fails with STATUS_DLL_NOT_FOUND"
        ),
        "zh": (
            "未找到 whisper.cpp 可执行文件。\n"
            "  预置方式：下载官方预编译包并解压，例如\n"
            "    https://github.com/ggml-org/whisper.cpp/releases/download/b5130/whisper-bin-x64.zip\n"
            "  然后设置环境变量 MEDIASCRIBE_WHISPER_CPP_BIN 指向其中的 whisper-cli.exe\n"
            "  （或解压到 ~/.cache/mediascribe/whisper-cpp/bin/Release/ 下自动探测）\n"
            "  ⚠️ 必须把 **整个目录**（含 whisper.dll / ggml*.dll）一起预置 —— "
            "官方包是动态链接的，漏 DLL 会以 STATUS_DLL_NOT_FOUND 静默失败"
        ),
    }
    CPP_DLL_INCOMPLETE = {
        "en": (
            "whisper.cpp runtime DLLs incomplete: missing {missing} — the "
            "official prebuilt package is dynamically linked; whisper-cli.exe "
            "must be provisioned together with whisper.dll / ggml*.dll into {parent}"
        ),
        "zh": (
            "whisper.cpp 运行时 DLL 不完整：缺少 {missing} —— "
            "官方预编译包是动态链接的，必须把 whisper-cli.exe 与同目录的 "
            "whisper.dll / ggml*.dll 一起预置到 {parent}"
        ),
    }
    CPP_MODEL_NOT_FOUND = {
        "en": (
            "whisper.cpp GGML weight ggml-{model}.bin not found.\n"
            "  Expected at: {dir}\n"
            "  Provision: place the ggml weight file in that directory "
            "(override the directory with MEDIASCRIBE_WHISPER_CPP_MODELS)"
        ),
        "zh": (
            "未找到 whisper.cpp 的 GGML 权重 ggml-{model}.bin。\n"
            "  应位于：{dir}\n"
            "  预置方式：把 ggml 权重文件放到该目录"
            "（可用 MEDIASCRIBE_WHISPER_CPP_MODELS 环境变量改目录）"
        ),
    }
    CPP_TRANSCODE_FAILED = {
        "en": "whisper.cpp: audio transcoding failed ({path})",
        "zh": "whisper.cpp: 音频转码失败（{path}）",
    }
    CPP_DLL_RUNTIME = {
        "en": (
            "whisper.cpp missing runtime DLLs (STATUS_DLL_NOT_FOUND) — the "
            "official prebuilt package is dynamically linked; provision "
            "whisper-cli.exe together with whisper.dll / ggml*.dll into {parent}"
        ),
        "zh": (
            "whisper.cpp 缺少运行时 DLL（STATUS_DLL_NOT_FOUND）—— "
            "官方预编译包是动态链接的，必须把 whisper-cli.exe 与同目录的 "
            "whisper.dll / ggml*.dll 一起预置到 {parent}"
        ),
    }
    CPP_RUN_FAILED = {
        "en": "whisper.cpp transcription failed (exit={code}): {tail}",
        "zh": "whisper.cpp 转写失败（exit={code}）：{tail}",
    }

    # ==================== Model weights (model_weights) ====================
    WEIGHTS_STATUS_OK = {
        "en": "Weights ready: {location}",
        "zh": "权重就绪：{location}",
    }
    WEIGHTS_STATUS_MISSING = {
        "en": "Missing weight {engine}/{model} (expected at {location})\n{hint}",
        "zh": "缺少权重 {engine}/{model}（应位于 {location}）\n{hint}",
    }
    WEIGHTS_HF_NO_DIR = {
        "en": "cache directory does not exist",
        "zh": "缓存目录不存在",
    }
    WEIGHTS_HF_CACHED = {
        "en": "cached ({rev})",
        "zh": "已缓存（{rev}）",
    }
    WEIGHTS_BLOB_PRESENT = {
        "en": "cached (blobs present)",
        "zh": "已缓存（blob 存在）",
    }
    WEIGHTS_SNAPSHOT_EMPTY = {
        "en": "snapshot directory is empty",
        "zh": "快照目录为空",
    }
    WEIGHTS_FILE_PRESENT = {
        "en": "{mib:.0f} MiB",
        "zh": "{mib:.0f} MiB",
    }
    WEIGHTS_FILE_MISSING = {
        "en": "file does not exist",
        "zh": "文件不存在",
    }
    WEIGHTS_HINT_HF = {
        "en": (
            "Provisioning (either):\n"
            "  1) Run once while online: python -m mediascribe transcribe --engine faster-whisper "
            "--model {model} --url <any audio> (downloads into the HuggingFace cache)\n"
            "  2) Offline machine: copy the whole Systran/faster-whisper-{model} snapshot "
            "directory into {cache_dir}"
        ),
        "zh": (
            "预置方式（任选其一）：\n"
            "  1) 有网时先跑一次：python -m mediascribe transcribe --engine faster-whisper "
            "--model {model} --url <任意音频>（会下载到 HuggingFace 缓存）\n"
            "  2) 离线机：把 Systran/faster-whisper-{model} 的快照目录整个拷到{cache_dir}"
        ),
    }
    WEIGHTS_HINT_OPENAI = {
        "en": (
            "Provisioning: place openai/whisper's {model}.pt into {dir}/\n"
            "  (override the directory with the WHISPER_CACHE_DIR env var)"
        ),
        "zh": (
            "预置方式：把 openai/whisper 的 "
            "{model}.pt 放到 {dir}/\n"
            "  （可用 WHISPER_CACHE_DIR 环境变量改目录）"
        ),
    }
    WEIGHTS_HINT_CPP = {
        "en": (
            "Provisioning: place the GGML weight ggml-{model}.bin into {dir}/\n"
            "  (override the directory with the MEDIASCRIBE_WHISPER_CPP_MODELS env var)"
        ),
        "zh": (
            "预置方式：把 GGML 权重 "
            "ggml-{model}.bin 放到 {dir}/\n"
            "  （可用 MEDIASCRIBE_WHISPER_CPP_MODELS 环境变量改目录）"
        ),
    }
    WEIGHTS_HINT_WHISPERX_ALIGN = {
        "en": "Pre-provision the WhisperX alignment model or explicitly authorize its download.",
        "zh": "请预置 WhisperX 对齐模型，或显式授权下载该模型。",
    }
    WEIGHTS_HINT_WHISPERX_DIARIZE = {
        "en": "Pre-provision the WhisperX diarization pipeline or explicitly authorize its download.",
        "zh": "请预置 WhisperX 说话人分离管线，或显式授权下载该模型。",
    }
    WEIGHTS_UNKNOWN_ENGINE = {
        "en": "(unknown engine)",
        "zh": "(未知引擎)",
    }
    WEIGHTS_UNKNOWN_GUIDANCE = {
        "en": "Unknown engine; cannot provide provisioning guidance.",
        "zh": "未知引擎，无法给出权重预置指引",
    }
    WEIGHTS_UNKNOWN_ENGINE_HINT = {
        "en": "Unknown engine {engine!r}; cannot provide provisioning guidance.",
        "zh": "未知引擎 {engine!r}，无法给出权重预置指引。",
    }

    # ==================== Pipeline misc ====================
    YUE_WEAK_MODEL_WARNING = {
        "en": (
            "⚠️ Cantonese (-l yue) quality is poor on the {name} tier "
            "(limited Cantonese training data; small tiers are mostly unusable); "
            "-m large-v3 is strongly recommended"
        ),
        "zh": (
            "⚠️ 粤语(-l yue)在 {name} 档位上识别质量很差(粤语训练数据有限, "
            "小模型基本不可用), 强烈建议 -m large-v3"
        ),
    }

    # ==================== Web validation ====================
    WEB_URL_UNPARSEABLE = {
        "en": "URL cannot be parsed: {url}",
        "zh": "URL 无法解析: {url}",
    }
    WEB_URL_SCHEME = {
        "en": "only http/https URLs are supported: {url}",
        "zh": "仅支持 http/https URL: {url}",
    }
    WEB_URL_USERINFO = {
        "en": "URL must not contain userinfo (user@host): {url}",
        "zh": "URL 不允许包含 userinfo (user@host): {url}",
    }
    WEB_URL_NO_HOST = {
        "en": "URL has no hostname: {url}",
        "zh": "URL 缺少 hostname: {url}",
    }
    WEB_URL_HOST_FAIL = {
        "en": "URL hostname cannot be resolved: {host}",
        "zh": "URL hostname 无法解析: {host}",
    }
    WEB_URL_PRIVATE = {
        "en": (
            "URL points at a private/loopback/link-local/reserved address; "
            "rejected (SSRF protection): {host}"
        ),
        "zh": "URL 指向私有/环回/链路本地/保留地址, 已拒绝 (SSRF 防护): {host}",
    }
    WEB_LOCAL_PATH = {
        "en": (
            "local paths are only allowed inside the workspace; submit an "
            "http(s) URL for remote sources (workspace: {workspace}): {entry}"
        ),
        "zh": (
            "本地路径仅允许 workspace 目录内的文件, 远端请提交 http(s) URL"
            " (workspace: {workspace}): {entry}"
        ),
    }
    WEB_EMPTY_ENTRY = {
        "en": "submission entry must not be empty",
        "zh": "提交项不能为空",
    }

    # ==================== Third-sample verify (verify) ====================
    VERIFY_NO_METADATA = {
        "en": "metadata file not found: {path}",
        "zh": "未找到元数据文件: {path}",
    }
    VERIFY_NO_TRANSCRIPT = {
        "en": "transcript not found: {path}",
        "zh": "转录稿不存在: {path}",
    }
    VERIFY_NO_AUDIO_NO_URL = {
        "en": (
            "audio is gone and metadata has no source URL — cannot re-download; "
            "please provide the audio manually"
        ),
        "zh": "音频不存在且 metadata 无来源 URL, 无法重新下载; 请手动提供音频",
    }
    VERIFY_EXTRACT_FAILED = {
        "en": "audio extraction failed",
        "zh": "音频提取失败",
    }
    VERIFY_PROV_REUSE = {
        "en": "reused audio left on disk (duration not re-checked)",
        "zh": "复用磁盘上残留的音频(时长未另核)",
    }
    VERIFY_PROV_FRESH = {
        "en": "re-downloaded during verification (duration not re-checked)",
        "zh": "验证轮重新下载(时长未另核)",
    }
    VERIFY_SAMPLE_HEADER = {
        "en": (
            "<!-- Third sample (mediascribe verify): {model}, no initial_prompt "
            "(no term injection), multi-temperature. Audio: {audio} ({provenance}; "
            "source: {source}) -->"
        ),
        "zh": (
            "<!-- 第三采样(mediascribe verify): {model}, 无 initial_prompt(术语库不注入), "
            "多档温度。音频: {audio}({provenance}; 来源: {source}) -->"
        ),
    }
    VERIFY_SAMPLE_PURPOSE = {
        "en": "<!-- Purpose: third-party adjudication of doubtful spots; read together with the same-stem .verify.md -->",
        "zh": "<!-- 用途: 存疑项第三方裁决, 配合同名 .verify.md 阅读 -->",
    }
    VERIFY_REPORT_TITLE = {
        "en": "# Third-Sample Verification Report",
        "zh": "# 第三采样验证报告",
    }
    VERIFY_REPORT_MAIN = {
        "en": "- **Main**: `{name}` ({model})",
        "zh": "- **主稿**: `{name}`（{model}）",
    }
    VERIFY_REPORT_CROSS = {
        "en": "- **Cross-check**: `{model}`",
        "zh": "- **对照**: `{model}`",
    }
    VERIFY_REPORT_NO_CROSS = {
        "en": "- **Cross-check**: none (no crosscheck list)",
        "zh": "- **对照**: 无 crosscheck 清单",
    }
    VERIFY_REPORT_SAMPLE = {
        "en": "- **Third sample**: `{model}` (no term injection + multi-temperature; decode-level independent sample)",
        "zh": "- **第三采样**: `{model}`（无术语注入 + 多档温度, 解码级独立样本）",
    }
    VERIFY_PROV_REUSE_SHORT = {
        "en": "reused on-disk audio",
        "zh": "复用磁盘音频",
    }
    VERIFY_PROV_FRESH_SHORT = {
        "en": "re-downloaded during verification",
        "zh": "验证轮重新下载",
    }
    VERIFY_REPORT_AUDIO = {
        "en": "- **Audio**: `{name}` ({note})",
        "zh": "- **音频**: `{name}`（{note}）",
    }
    VERIFY_REPORT_SAMPLE_FILE = {
        "en": "- **Sample transcript**: `{name}`",
        "zh": "- **采样稿**: `{name}`",
    }
    VERIFY_REPORT_DIVERGENCE = {
        "en": (
            "- **Divergences**: {total} = matches-main {a} / matches-cross {b}"
            " / third-reading {c} / not-located {d}"
        ),
        "zh": ("- **分歧**: {total} 处 = 同主稿 {a} / 同对照 {b} / 第三读 {c} / 未定位 {d}"),
    }
    VERIFY_REPORT_NOTE = {
        "en": (
            "(Alignment is approximate; evidence windows are for human "
            "adjudication. A verdict only checks whether the main/cross word "
            "appears in the window (punctuation-normalized); a third reading "
            "does not mean the main transcript is wrong. After review, write "
            "conclusions back into the review notes, then clean up media.)"
        ),
        "zh": (
            "（对齐为近似定位, 证据窗口供人工裁决; 判定按窗口内是否出现主稿词/"
            "对照词（去标点归一）, 第三读≠主稿错。复核后请把结论回写审校说明,"
            "再清理中间媒体。）"
        ),
    }
    VERIFY_REPORT_NONE = {
        "en": (
            "No content-word divergence list (no .crosscheck.json or empty); "
            "only the sample transcript was produced."
        ),
        "zh": "无实词分歧清单(无 .crosscheck.json 或分歧为空), 仅产出采样稿。",
    }
    VERIFY_CROSS_MISSING = {
        "en": "(missing)",
        "zh": "（漏）",
    }
    VERIFY_SECTION_PENDING = {
        "en": (
            "## Pending adjudication ({count} — third sample does not support main:"
            " third-reading / matches-cross / not-located; review these first)"
        ),
        "zh": "## 待人工裁决（{count} 处 — 第三采样不支持主稿: 第三读/同对照/未定位, 优先逐条复核）",
    }
    VERIFY_SECTION_SETTLED = {
        "en": "## Settled ({count} — third sample agrees with main; spot-check only)",
        "zh": "## 已收敛（{count} 处 — 第三采样与主稿一致, 抽查即可）",
    }
    VERIFY_SETTLED_LINE = {
        "en": "- {index}. main「{main}」 ↔ cross「{cross}」{verdict} {timestamp}",
        "zh": "- {index}. 主「{main}」↔ 照「{cross}」{verdict} {timestamp}",
    }
    VERIFY_ENTRY = {
        "en": "### {index}. main「{main}」 ↔ cross「{cross}」",
        "zh": "### {index}. 主「{main}」↔ 照「{cross}」",
    }
    VERIFY_VERDICT_LINE = {
        "en": "Verdict: **{verdict}**",
        "zh": "判定: **{verdict}**",
    }
    VERIFY_WINDOW_LINE = {
        "en": "Third sample: 「{window}」",
        "zh": "第三采样: 「{window}」",
    }
    VERIFY_HOMOPHONE = {
        "en": "homophone candidates (term catalog): {terms}",
        "zh": "同音候选（词表）: {terms}",
    }
    VERIFY_VERDICT_NO_ANCHOR = {
        "en": "Verdict: **{verdict}** (no approximate anchor found in the third sample)",
        "zh": "判定: **{verdict}**（第三采样中未找到近似锚点）",
    }
    VERIFY_AUDIO_REUSE = {
        "en": "reused",
        "zh": "复用",
    }
    VERIFY_AUDIO_FRESH = {
        "en": "re-downloaded",
        "zh": "重新下载",
    }
    VERIFY_PRINT_AUDIO = {
        "en": "🎵 Audio: {path} ({status})",
        "zh": "🎵 音频: {path}({status})",
    }
    VERIFY_PRINT_SAMPLING = {
        "en": "🔎 Third sample: {name}/{model}, no term injection + multi-temperature...",
        "zh": "🔎 第三采样: {name}/{model}, 无术语注入 + 多档温度...",
    }
    VERIFY_EMPTY = {
        "en": "third sample produced no segments",
        "zh": "第三采样结果为空",
    }
    VERIFY_PRINT_SAMPLE = {
        "en": "📝 Sample transcript: {path}",
        "zh": "📝 采样稿: {path}",
    }
    VERIFY_CROSS_FALLBACK = {
        "en": "crosscheck transcript",
        "zh": "crosscheck 对照稿",
    }
    VERIFY_PRINT_DONE = {
        "en": (
            "✅ Verification done: {total} divergences = matches-main {a} / "
            "matches-cross {b} / third-reading {c} / not-located {d}"
        ),
        "zh": ("✅ 验证完成: {total} 处分歧 = 同主稿 {a} / 同对照 {b} / 第三读 {c} / 未定位 {d}"),
    }
    VERIFY_PRINT_REPORT = {
        "en": "📋 Verification report: {path}",
        "zh": "📋 验证报告: {path}",
    }

    # ==================== CLI (``__main__``) ====================
    CLI_CROSS_CHECK_FAILED = {
        "en": "⚠️ Cross-check failed (main transcript unaffected): {etype}: {e}",
        "zh": "⚠️ 交叉校对失败(不影响主稿): {etype}: {e}",
    }
    RECOVERY_INPUT_INVALID = {
        "en": "The input or source is missing, unsupported, or unsafe. Correct it before running again.",
        "zh": "输入或来源不存在、格式不受支持或未通过安全检查，请修正后重试。",
    }
    MCP_SOURCE_REQUIRED = {
        "en": "transcribe_video requires 'source' (URL or local path)",
        "zh": "transcribe_video 需要 'source'（URL 或本地路径）",
    }
    RECOVERY_FFMPEG_MISSING = {
        "en": "FFmpeg is required to process this input but was not found.",
        "zh": "处理该输入需要 FFmpeg，但系统中未找到。",
    }
    RECOVERY_ENGINE_UNAVAILABLE = {
        "en": "No usable speech recognition engine is installed.",
        "zh": "当前没有可用的语音识别引擎。",
    }
    RECOVERY_MODEL_NOT_READY = {
        "en": "The selected model weights are not available locally.",
        "zh": "所选模型的权重尚未在本地准备好。",
    }
    RECOVERY_MODEL_DOWNLOAD_FAILED = {
        "en": "The authorized model download did not complete. Your input and selections are unchanged.",
        "zh": "已授权的模型下载未完成，输入和选择已保留。",
    }
    RECOVERY_DEVICE_UNAVAILABLE = {
        "en": "The explicitly selected compute device {device} is unavailable.",
        "zh": "显式选择的计算设备 {device} 当前不可用。",
    }
    RECOVERY_DOWNLOAD_TRANSIENT = {
        "en": "The media download was interrupted by a temporary network or server failure.",
        "zh": "媒体下载因临时网络或服务器故障中断。",
    }
    RECOVERY_DOWNLOAD_BOT_WALL = {
        "en": "The source rejected automated access. Retrying immediately is unlikely to help.",
        "zh": "来源拒绝了自动访问，立即重试通常无效。",
    }
    RECOVERY_DOWNLOAD_GONE = {
        "en": "The media is no longer available at this address.",
        "zh": "该地址的媒体已不存在或已被删除。",
    }
    RECOVERY_DOWNLOAD_FATAL = {
        "en": "The media could not be downloaded because the request or source is invalid.",
        "zh": "媒体无法下载，请求或来源可能无效。",
    }
    RECOVERY_TRANSCRIPTION_EMPTY = {
        "en": "No transcript text was produced. Check the audio or try another model.",
        "zh": "本次未生成转录文本，请检查音频或尝试其他模型。",
    }
    RECOVERY_OUTPUT_WRITE_FAILED = {
        "en": "The result could not be written to the selected output location.",
        "zh": "结果无法写入所选输出位置。",
    }
    RECOVERY_CANCELLED = {
        "en": "The task was cancelled before a result was completed.",
        "zh": "任务在完成前已取消。",
    }
    RECOVERY_UNKNOWN = {
        "en": "The task failed unexpectedly. Local diagnostics can help identify the cause.",
        "zh": "任务意外失败，可查看本地诊断信息定位原因。",
    }
    RECOVERY_NO_SPEECH = {
        "en": "No speech was detected. Choose an input that contains audible speech.",
        "zh": "未检测到语音，请选择包含可听语音的输入。",
    }
    RECOVERY_MODEL_LOAD_FAILED = {
        "en": "Model weights exist but could not be loaded. Re-prepare or verify the model files.",
        "zh": "模型权重存在但无法加载，请重新准备或检查模型文件。",
    }
    RECOVERY_RESULT_INVALID = {
        "en": "The generated result failed consistency checks and was not delivered.",
        "zh": "生成结果未通过一致性校验，因此没有交付。",
    }
    RECOVERY_RESOURCE_PRESSURE = {
        "en": "Transcription stopped because resource usage crossed the safety limit.",
        "zh": "转录因资源使用超过安全限制而停止。",
    }
    RECOVERY_SCOPE_INPUT = {"en": "input", "zh": "输入"}
    RECOVERY_SCOPE_ENVIRONMENT = {"en": "environment", "zh": "环境"}
    RECOVERY_SCOPE_MODEL = {"en": "model", "zh": "模型"}
    RECOVERY_SCOPE_DEVICE = {"en": "device", "zh": "设备"}
    RECOVERY_SCOPE_DOWNLOAD = {"en": "download", "zh": "下载"}
    RECOVERY_SCOPE_TRANSCRIPTION = {"en": "transcription", "zh": "转录"}
    RECOVERY_SCOPE_OUTPUT = {"en": "output", "zh": "输出"}
    RECOVERY_SCOPE_TASK = {"en": "task", "zh": "任务"}
    RECOVERY_SCOPE_UNKNOWN = {"en": "unknown", "zh": "未知"}
    RECOVERY_ACTION_RETRY = {
        "en": "Retry with the same input and selections",
        "zh": "保留输入和选择重试",
    }
    RECOVERY_ACTION_EDIT_INPUT = {"en": "Correct or replace the input", "zh": "修正或更换输入"}
    RECOVERY_ACTION_INSTALL_FFMPEG = {
        "en": "Install FFmpeg, then run doctor",
        "zh": "安装 FFmpeg，然后运行 doctor",
    }
    RECOVERY_ACTION_INSTALL_ENGINE = {
        "en": "Install the recommended ASR engine",
        "zh": "安装推荐的语音识别引擎",
    }
    RECOVERY_ACTION_PREPARE_MODEL = {
        "en": "Prepare model weights or explicitly authorize download",
        "zh": "预置模型权重或明确授权下载",
    }
    RECOVERY_ACTION_CHOOSE_DEVICE = {
        "en": "Choose an available device or use CPU",
        "zh": "选择可用设备或改用 CPU",
    }
    RECOVERY_ACTION_CHANGE_OUTPUT = {
        "en": "Choose a writable output directory",
        "zh": "选择可写的输出目录",
    }
    RECOVERY_ACTION_RESUBMIT = {
        "en": "Submit the task again when ready",
        "zh": "准备好后重新提交任务",
    }
    RECOVERY_ACTION_SUPPORT = {
        "en": "Inspect local diagnostics or contact support with a redacted report",
        "zh": "查看本地诊断，或提交脱敏报告寻求支持",
    }
    RECOVERY_ACTION_SLOW_DOWN = {
        "en": "Slow down and verify access to the source",
        "zh": "降低频率并确认来源访问方式",
    }
    RECOVERY_ACTION_RUN_DOCTOR = {
        "en": "Run python -m mediascribe doctor",
        "zh": "运行 python -m mediascribe doctor",
    }
    RECOVERY_ACTION_LOWER_MODEL = {
        "en": "Close resource-heavy programs or choose a smaller model",
        "zh": "关闭占用资源的程序或选择更小的模型",
    }
    RECOVERY_RETRY_UNAVAILABLE = {
        "en": "This task cannot be retried now. Follow its recovery actions or submit it again.",
        "zh": "当前不能重试该任务，请按恢复操作处理或重新提交。",
    }
    RECOVERY_HEADER = {"en": "{code}: {reason}", "zh": "{code}：{reason}"}
    RECOVERY_SCOPE_LABEL = {"en": "Scope: {scope}", "zh": "影响范围：{scope}"}
    RECOVERY_RETRY_LABEL = {"en": "Retryable: {value}", "zh": "可重试：{value}"}
    RECOVERY_YES = {"en": "yes", "zh": "是"}
    RECOVERY_NO = {"en": "no", "zh": "否"}
    RECOVERY_ACTIONS_LABEL = {"en": "Next actions:", "zh": "下一步操作："}
    CLI_STRUCTURED_ERROR = {
        "en": "{code}: {error}",
        "zh": "{code}：{error}",
    }
    CLI_RESULT_SUMMARY = {
        "en": "Input: {input} | Engine: {engine} | Model: {model} | Elapsed: {duration}s | Output: {path}",
        "zh": "输入：{input} | 引擎：{engine} | 模型：{model} | 耗时：{duration} 秒 | 输出：{path}",
    }
    CLI_NEXT_STEPS_TITLE = {
        "en": "\n💡 Next steps (optional):",
        "zh": "\n💡 下一步（可选）：",
    }
    CLI_NEXT_LEARN = {
        "en": (
            "   · Feed corrections back into the term library:  "
            "python -m mediascribe learn edit --original <raw> --corrected <proofread>"
        ),
        "zh": (
            "   · 校对后回填术语库:  python -m mediascribe learn edit "
            "--original <原稿> --corrected <校对稿>"
        ),
    }
    CLI_NEXT_VERIFY = {
        "en": (
            "   · Third-sample re-check for doubtful spots (review workflow, run "
            "before deleting media):  python -m mediascribe verify <transcript.md>"
        ),
        "zh": (
            "   · 存疑项第三方复核(审校场景, 删媒体前跑):  python -m mediascribe verify <转录稿.md>"
        ),
    }
    CLI_NEXT_LLM = {
        "en": (
            "   · Enable LLM polish (punctuation/paragraphing/proper nouns):  "
            "MEDIASCRIBE_LLM_ENABLED=1 + MEDIASCRIBE_LLM_API_BASE <endpoint>"
        ),
        "zh": (
            "   · 开启 LLM 润色（标点/分段/专名）:  "
            "MEDIASCRIBE_LLM_ENABLED=1 + MEDIASCRIBE_LLM_API_BASE <endpoint>"
        ),
    }
    CLI_NEXT_DOCTOR = {
        "en": "   · Environment self-check:  python -m mediascribe doctor",
        "zh": "   · 环境自检:  python -m mediascribe doctor",
    }
    CLI_CFG_MISSING = {
        "en": "❌ config file not found: {path}",
        "zh": "❌ 配置文件不存在: {path}",
    }
    CLI_CFG_BAD_JSON = {
        "en": "❌ config file is not valid JSON: {path} — {exc}",
        "zh": "❌ 配置文件不是合法 JSON: {path} — {exc}",
    }
    CLI_CFG_NOT_DICT = {
        "en": "❌ config file top level must be a JSON object: {path}",
        "zh": "❌ 配置文件顶层必须是 JSON 对象: {path}",
    }
    CLI_CLEANUP_DONE = {
        "en": "🧹 cleaned {n} intermediate media files (transcripts and metadata untouched)",
        "zh": "🧹 已清理中间媒体 {n} 个文件(转录稿与元数据不受影响)",
    }
    CLI_NO_INPUTS = {
        "en": "❌ no inputs provided",
        "zh": "❌ 没有提供输入",
    }
    CLI_BATCH_START = {
        "en": "🚀 batch-processing {n} inputs...",
        "zh": "🚀 批量处理 {n} 个输入...",
    }
    CLI_INTERRUPTED = {
        "en": "\n\n⏹️ interrupted by user",
        "zh": "\n\n⏹️ 用户中断",
    }
    CLI_BATCH_ITEM = {
        "en": "\n--- [{i}/{n}] ---",
        "zh": "\n--- [{i}/{n}] ---",
    }
    CLI_ITEM_FAILED = {
        "en": "❌ failed: {exc}",
        "zh": "❌ 处理失败: {exc}",
    }
    CLI_BATCH_DONE = {
        "en": "📊 batch finished",
        "zh": "📊 批量处理完成",
    }
    CLI_BATCH_OK = {
        "en": "✅ success: {ok}/{total}",
        "zh": "✅ 成功: {ok}/{total}",
    }
    CLI_ERROR = {
        "en": "\n❌ error: {e}",
        "zh": "\n❌ 错误: {e}",
    }
    CLI_QUICKSTART = {
        "en": (
            "🎬 MediaScribe — offline video-to-text\n"
            "\n"
            "Quick start:\n"
            "  python -m mediascribe transcribe <video URL or local file>\n"
            "  python -m mediascribe transcribe <URL> -e faster-whisper -m large-v3 -l zh\n"
            "  python -m mediascribe doctor        # environment self-check (recommended first)\n"
            "\n"
            "Commands:\n"
            "  transcribe   transcribe a single video/audio (URL or local file)\n"
            "  batch        process multiple inputs\n"
            "  archive      batch-transcribe a creator's page\n"
            "  learn        ASR term auto-learning (improves with use)\n"
            "  profile      render a performance profile report\n"
            "  doctor       environment self-check (ffmpeg / GPU / engines / model caches)\n"
            "  cache info   inspect persistent download/chunk caches\n"
            "\n"
            "Full help: python -m mediascribe --help\n"
        ),
        "zh": (
            "🎬 MediaScribe — 离线视频转文字\n"
            "\n"
            "快速开始：\n"
            "  python -m mediascribe transcribe <视频链接或本地文件>\n"
            "  python -m mediascribe transcribe <URL> -e faster-whisper -m large-v3 -l zh\n"
            "  python -m mediascribe doctor        # 环境自检（首次推荐先跑）\n"
            "\n"
            "常用命令：\n"
            "  transcribe   转录单个视频/音频（URL 或本地文件）\n"
            "  batch        批量处理多个输入\n"
            "  archive      批量转录某创作者的主页视频\n"
            "  learn        ASR 术语自动学习（越用越准）\n"
            "  profile      渲染性能 profile 报告\n"
            "  doctor       环境自检（ffmpeg / GPU / 引擎 / 模型缓存）\n"
            "  cache info   查看持久下载/分块缓存占用\n"
            "\n"
            "详细帮助：python -m mediascribe --help\n"
        ),
    }
    CLI_UNKNOWN_CMD = {
        "en": "mediascribe: unknown command {cmd!r}",
        "zh": "mediascribe: 未知命令 {cmd!r}",
    }
    CLI_AVAILABLE_CMDS = {
        "en": (
            "Available commands: transcribe / batch / archive / learn / profile / "
            "doctor / verify / events / cache\nTry 'python -m mediascribe --help'"
        ),
        "zh": (
            "可用命令: transcribe / batch / archive / learn / profile / doctor / verify / events / cache\n"
            "Try 'python -m mediascribe --help'"
        ),
    }
    CACHE_INFO_ROOT = {
        "en": "Persistent cache root: {path}",
        "zh": "持久缓存根目录: {path}",
    }
    CACHE_INFO_ENABLED = {
        "en": "Persistent download cache: {state}",
        "zh": "持久下载缓存: {state}",
    }
    CACHE_INFO_ENTRY = {
        "en": "{kind}: status={status}, entries={entries}, bytes={bytes}, wired={wired}",
        "zh": "{kind}: 状态={status}, 条目={entries}, 字节={bytes}, 已接入={wired}",
    }
    CACHE_CLEAR_CONFIRM_REQUIRED = {
        "en": "Refusing to clear persistent caches without --yes.",
        "zh": "未指定 --yes，拒绝清除持久缓存。",
    }
    CACHE_CLEAR_ENTRY = {
        "en": "{kind}: status={status}, removed={removed}",
        "zh": "{kind}: 状态={status}, 已删除={removed}",
    }
    CACHE_CLEAR_SUMMARY = {
        "en": "Cache clear finished. Model weights, learned terms, events, and workspace files were not changed.",
        "zh": "缓存清除完成。模型权重、学习术语、本地事件和工作区文件均未改变。",
    }
    EVENTS_LIST_EMPTY = {
        "en": "No local events are retained.",
        "zh": "当前没有保留的本地事件。",
    }
    EVENTS_LIST_ITEM = {
        "en": "{ts}  {event}  surface={surface}  properties={properties}",
        "zh": "{ts}  {event}  入口={surface}  属性={properties}",
    }
    EVENTS_EXPORTED = {
        "en": "Exported {count} local events to {path}",
        "zh": "已导出 {count} 条本地事件到 {path}",
    }
    EVENTS_CLEARED = {
        "en": "Cleared {count} local events. Tasks and transcripts were not changed.",
        "zh": "已清除 {count} 条本地事件；任务和转录结果未改变。",
    }
    CLI_VERIFY_FAILED = {
        "en": "❌ third-sample verification failed: {etype}: {e}",
        "zh": "❌ 第三采样验证失败: {etype}: {e}",
    }
    CLI_ARCHIVE_USAGE = {
        "en": (
            "\narchive usage (same flags as mediascribe-batch):\n"
            "  python -m mediascribe archive --user <creator page URL> -n 20\n"
            "  python -m mediascribe archive --from-video <single video URL> -n 10\n"
            "\n"
            "Full flags: python -m mediascribe archive --help or mediascribe-batch --help\n"
        ),
        "zh": (
            "\narchive 用法（与 mediascribe-batch 参数一致）:\n"
            "  python -m mediascribe archive --user <作者主页URL> -n 20\n"
            "  python -m mediascribe archive --from-video <单条视频URL> -n 10\n"
            "\n"
            "完整参数: python -m mediascribe archive --help 或 mediascribe-batch --help\n"
        ),
    }
    CLI_ARCHIVE_LOAD_FAIL = {
        "en": (
            "❌ cannot load mediascribe.batch_cli ({exc}).\n"
            "Run directly: mediascribe-batch --user <URL>"
        ),
        "zh": (
            "❌ 无法加载 mediascribe.batch_cli ({exc})。\n"
            "请直接运行: mediascribe-batch --user <URL>"
        ),
    }
    LEARN_NO_MAPPINGS = {
        "en": "no error mappings found",
        "zh": "未发现错误映射",
    }
    LEARN_NO_MAPPINGS_SIMILAR = {
        "en": "no phonetically-similar error mappings found",
        "zh": "未发现语音相似的错误映射",
    }
    LEARN_FOUND_MAPPINGS = {
        "en": "found {n} phonetically-similar error mappings:",
        "zh": "发现 {n} 条语音相似的错误映射:",
    }
    LEARN_MAPPING_LINE = {
        "en": '  "{wrong}" → "{right}"  (context: {ctx})',
        "zh": '  "{wrong}" → "{right}"  (上下文: {ctx})',
    }
    LEARN_SAVED_STATS = {
        "en": "\nSaved to the term library ({total} entries, {active} active)",
        "zh": "\n已保存到术语库 (共 {total} 条, {active} 条生效)",
    }
    LEARN_EDIT_RESULT = {
        "en": "learned {total} terms ({active} active, {pending} pending)",
        "zh": "已学习 {total} 条术语 ({active} 条生效, {pending} 条待确认)",
    }
    LEARN_TRIAGED_RESULT = {
        "en": "conservative gate: {accepted} auto-accepted (right in known vocabulary), {pending} pending manual review",
        "zh": "保守闸: 自动收录 {accepted} 条(right 命中已知词表), {pending} 条待人工裁决",
    }
    LEARN_PENDING_WRITTEN = {
        "en": "pending review list written to: {path}",
        "zh": "待审清单已写入: {path}",
    }
    LEARN_SAVED_PAIR = {
        "en": 'saved: "{wrong}" → "{right}"',
        "zh": '已保存: "{wrong}" → "{right}"',
    }
    LEARN_STATS = {
        "en": "term library: {total} entries ({active} active)",
        "zh": "术语库共 {total} 条 ({active} 条生效)",
    }
    LEARN_EMPTY = {
        "en": "term library is empty",
        "zh": "术语库为空",
    }
    LEARN_LIST_HEADER = {
        "en": (
            "term library: {total} entries ({confirmed} confirmed, "
            "{pending} pending, {active} active)"
        ),
        "zh": ("术语库: {total} 条 ({confirmed} 已确认, {pending} 待确认, {active} 生效)"),
    }
    LEARN_TERM_LINE = {
        "en": '  {status} "{wrong}" → "{right}" (×{count}, {pct:.0%})',
        "zh": '  {status} "{wrong}" → "{right}" (×{count}, {pct:.0%})',
    }
    LEARN_TERM_CONTEXT = {
        "en": "     context: {ctx}",
        "zh": "     上下文: {ctx}",
    }
    LEARN_CONFIRMED = {
        "en": 'confirmed: "{wrong}" → "{right}"',
        "zh": '已确认: "{wrong}" → "{right}"',
    }
    LEARN_NOT_FOUND = {
        "en": 'not found: "{wrong}" → "{right}"',
        "zh": '未找到: "{wrong}" → "{right}"',
    }
    LEARN_REMOVED = {
        "en": 'removed: "{wrong}" → "{right}"',
        "zh": '已删除: "{wrong}" → "{right}"',
    }
    LEARN_EXPORTED = {
        "en": "exported to {path}",
        "zh": "已导出到 {path}",
    }
    LEARN_IMPORTED = {
        "en": "imported ({total} entries, {active} active)",
        "zh": "已导入 ({total} 条, {active} 条生效)",
    }
    LEARN_CLEARED = {
        "en": "learning records cleared",
        "zh": "已清空学习记录",
    }
    LEARN_AUDIT_CLEAN = {
        "en": "term library audit passed: no issues found",
        "zh": "术语库自检通过: 未发现问题",
    }
    LEARN_AUDIT_HEADER = {
        "en": "term library audit: {errors} error(s), {warnings} warning(s)",
        "zh": "术语库自检: {errors} 个错误, {warnings} 个警告",
    }
    LEARN_AUDIT_FINDING = {
        "en": "  [{sev}] {kind}: {detail}",
        "zh": "  [{sev}] {kind}: {detail}",
    }
    LEARN_AUDIT_FIX_HINT = {
        "en": (
            "fix with `learn remove --wrong ... --right ...`, then re-run "
            "`learn audit`; backfill only after errors reach zero"
        ),
        "zh": (
            "用 `learn remove --wrong ... --right ...` 修掉后重跑 `learn audit`; error 清零再回填"
        ),
    }
    HTTP_REDIRECT_LOOP = {
        "en": "too many redirects (possible redirect loop): {url}",
        "zh": "重定向次数过多（可能存在重定向环）: {url}",
    }
    HTTP_REDIRECT_NO_LOCATION = {
        "en": "redirect response without a Location header: {url}",
        "zh": "重定向响应缺少 Location 头: {url}",
    }
    HTTP_REDIRECT_OFF_DOMAIN = {
        "en": ("credential-bearing request redirected outside the allowed domains; aborted: {url}"),
        "zh": "携带凭据的请求被重定向到白名单之外，已中止: {url}",
    }
    CLEANUP_SOURCE_UNREACHABLE = {
        "en": (
            "🛑 cleanup aborted: source URL is no longer verifiably reachable "
            "({url}). Once deleted, the media cannot be re-downloaded and "
            "third-sample verification (verify) becomes permanently impossible. "
            "Set MEDIASCRIBE_CLEANUP_FORCE=1 to skip this check (offline batch)."
        ),
        "zh": (
            "🛑 已拒绝清理: 来源 URL 无法确认仍可回取 ({url})。"
            "删除后媒体将无法重新下载, 第三采样复核 (verify) 将永久不可能。"
            "离线批量场景确需强制清理: 设 MEDIASCRIBE_CLEANUP_FORCE=1。"
        ),
    }

    # ==================== i18n 基线清偿 (2026-11-02, 45 处归零) ====================
    FF_NOT_FOUND = {
        "en": "FFmpeg not found — install it and make sure it is on PATH",
        "zh": "未找到 FFmpeg，请先安装并添加到 PATH",
    }
    FF_EXTRACTING = {
        "en": "extracting audio...",
        "zh": "提取音频中...",
    }
    FF_EXTRACT_TIMEOUT = {
        "en": "FFmpeg audio extraction timed out (>{timeout_desc}): {name}",
        "zh": "FFmpeg 提取音频超时 (>{timeout_desc}): {name}",
    }
    FF_ERROR = {
        "en": "FFmpeg error: {stderr}",
        "zh": "FFmpeg 错误: {stderr}",
    }
    LLM_API_BASE_REQUIRED = {
        "en": "LLM post-processing is enabled (enabled=True) but api_base is not configured. Set MEDIASCRIBE_LLM_API_BASE (e.g. https://api.deepseek.com / https://api.openai.com/v1), or pass Settings(llm_post_process={'api_base': ...}) explicitly.",
        "zh": "LLM 后处理已启用（enabled=True），但未配置 api_base。请设置环境变量 MEDIASCRIBE_LLM_API_BASE（如 https://api.deepseek.com / https://api.openai.com/v1），或在 Settings(llm_post_process={'api_base': ...}) 中显式传入。",
    }
    LLM_OPENAI_MISSING = {
        "en": "the openai package is not installed; run: pip install openai",
        "zh": "openai 库未安装，请运行: pip install openai",
    }
    LLM_CALL_FAILED_UNKNOWN = {
        "en": "LLM API call failed for an unknown reason",
        "zh": "LLM API 调用失败，未知原因",
    }
    XC_AUDIO_REQUIRED = {
        "en": "cross-check needs an audio file (text-only sources such as WeChat MP articles have none)",
        "zh": "交叉校对需要音频文件(纯文本源如公众号文章无音频)",
    }
    XC_SAME_MODEL = {
        "en": "cross-check model matches the main model ({model}); skipping",
        "zh": "ℹ️ 对照模型与主稿模型相同({model}), 跳过交叉校对",
    }
    XC_RUNNING = {
        "en": "🔍 cross-check: re-transcribing the same audio with {engine}...",
        "zh": "🔍 交叉校对: 用 {engine} 重转同一条音频...",
    }
    XC_EMPTY_RESULT = {
        "en": "cross-check transcription came back empty",
        "zh": "对照模型转录结果为空",
    }
    XC_NOTE_NOISE = {
        "en": " ({noise_count} function-word diffs counted only)",
        "zh": "（虚词/语气词差异 {noise_count} 处只计数）",
    }
    XC_NOTE_MAJOR = {
        "en": " ({major_count} major-priority — multi-char/missing-word, review first)",
        "zh": "（高优先 {major_count} 处 — 多字/漏字, 优先复核）",
    }
    TS_INVALID = {
        "en": "invalid timestamp: {value} (use seconds / mm:ss / hh:mm:ss)",
        "zh": "非法时间戳: {value}（支持 秒 / mm:ss / hh:mm:ss）",
    }
    FF_CLIP_FAILED = {
        "en": "clip extraction failed: {reason}",
        "zh": "片段裁剪失败: {reason}",
    }
    FF_CLIP_NO_OUTPUT = {
        "en": "clip extraction produced no file: {path}",
        "zh": "片段裁剪未产出文件: {path}",
    }
    CLIP_AUDIO_MISSING = {
        "en": "audio file not found: {path}",
        "zh": "音频不存在: {path}",
    }
    CLIP_CUT_FAILED = {
        "en": "clip cut failed: {reason}",
        "zh": "裁剪失败: {reason}",
    }
    CLIP_DONE = {
        "en": "listen-back clip written: {path} ({sec}s at {at})",
        "zh": "回听片段已生成: {path}（{sec}s @ {at}）",
    }
    STAGE_STARTUP_RAM_LOW = {
        "en": (
            "not enough system RAM to start ASR: {available} MiB available < "
            "required {abort} MiB (estimated load floor for {model}) — free memory, "
            "pass --wait-resources to wait, or lower the model tier and retry"
        ),
        "zh": "系统可用内存不足，拒绝启动 ASR：{available} MiB < 启动需求线 {abort} MiB"
        "（{model} 装载预估）——请释放内存、加 --wait-resources 等待，或降低模型档位后重试",
    }
    STAGE_STARTUP_RAM_WAITING = {
        "en": "RAM below ASR start floor: {available} MiB < {floor} MiB — waiting (timeout {timeout}s)",
        "zh": "可用内存低于 ASR 启动需求线：{available} MiB < {floor} MiB——等待中（超时 {timeout}s）",
    }
    STAGE_STARTUP_RAM_WAIT_OK = {
        "en": "RAM recovered: {available} MiB available >= floor {floor} MiB — starting ASR",
        "zh": "内存已恢复：{available} MiB ≥ 启动需求线 {floor} MiB——开始 ASR",
    }
    STAGE_STARTUP_RAM_WAIT_TIMEOUT = {
        "en": (
            "RAM wait timed out after {timeout}s: {available} MiB available < "
            "required {floor} MiB for {model} — close memory-heavy apps, or lower "
            "the model tier (-m medium) and retry"
        ),
        "zh": "等待内存超时（{timeout}s）：{available} MiB < {model} 启动需求线 {floor} MiB"
        "——请关闭占用内存的程序，或降低模型档位（-m medium）后重试",
    }
    XC_DONE = {
        "en": "🔍 cross-check done: {count} content divergence(s){note} -> {name}",
        "zh": "🔍 交叉校对完成: 实词分歧 {count} 处{note} -> {name}",
    }
    DL_NO_OUTPUT_FILE = {
        "en": "the core downloader produced no file",
        "zh": "核心下载器未产出文件",
    }
    DL_RETRYING = {
        "en": "      ⚠️ retry #{attempt}... ({exc_type})",
        "zh": "      ⚠️ 第 {attempt} 次重试... ({exc_type})",
    }
    DL_FINAL_FAILURE = {
        "en": "      ❌ download failed for good: {err}",
        "zh": "      ❌ 下载最终失败: {err}",
    }
    DL_FILE_MISSING = {
        "en": "download failed: file not found {path}",
        "zh": "下载失败: 找不到文件 {path}",
    }
    DY_URL_REQUIRED = {
        "en": "a Douyin video URL is required",
        "zh": "需要提供抖音视频 URL",
    }
    DY_FOREIGN_HOST = {
        "en": "URL host is not a Douyin domain ({domains}); refused",
        "zh": "URL 主机不是抖音系域名（{domains}），已拒绝处理",
    }
    DY_MEDIA_URL_UNAVAILABLE = {
        "en": "could not resolve the real Douyin media URL; try obtaining it manually",
        "zh": "无法获取抖音视频的真实媒体 URL，请尝试手动获取",
    }
    BILI_API_ERROR = {
        "en": "Bilibili API {endpoint} returned code={code}: {message}",
        "zh": "B站 API {endpoint} 返回 code={code}: {message}",
    }
    YTDLP_NOT_INSTALLED = {
        "en": "yt-dlp is not installed; run: pip install yt-dlp",
        "zh": "yt-dlp 未安装，请运行: pip install yt-dlp",
    }
    YTDLP_URL_REQUIRED = {
        "en": "a URL or BV id is required",
        "zh": "需要提供 URL 或 BV 号",
    }
    BILI_FALLBACK_RESCUED = {
        "en": (
            "ℹ️ standard download hit a P2P CDN timeout — recovered "
            "automatically via the Bilibili audio API ({name})"
        ),
        "zh": (
            "ℹ️ 常规下载遇到 P2P 节点超时, 已自动改用 B 站音轨 API 完成下载"
            "({name}) — 刚才的错误无需处理"
        ),
    }
    STAGE_EXTRACT_FAILED = {
        "en": "audio extraction failed",
        "zh": "音频提取失败",
    }
    STAGE_RESOURCE_PRESSURE = {
        "en": "resource pressure during transcription ({reason}) — the result may be incomplete; transcription aborted. Lower the model tier or close other resource-heavy programs and retry.",
        "zh": "转录期间资源过载（{reason}）——结果可能不完整，已放弃本次转录。请降低模型档位或关闭其它占用资源的程序后重试。",
    }
    STAGE_EMPTY_TRANSCRIPT = {
        "en": "transcription result is empty",
        "zh": "转录结果为空",
    }
    RESULT_NO_SPEECH = {
        "en": "no speech was detected in this input; check the audio or choose another input",
        "zh": "未检测到语音，请检查音频或更换输入",
    }
    RESULT_INVALID = {
        "en": "transcription result failed validation: {reason}",
        "zh": "转录结果校验失败：{reason}",
    }
    RESULT_WRITE_FAILED = {
        "en": "could not persist the transcription result: {reason}",
        "zh": "无法写入转录结果：{reason}",
    }
    WHISPER_WEIGHTS_MISSING = {
        "en": "weights for model {model!r} are not pre-staged: {exc}\n{hint}",
        "zh": "模型 {model!r} 的权重未预置：{exc}\n{hint}",
    }
    WHISPER_TRANSCRIBING = {
        "en": "transcribing...",
        "zh": "转录中...",
    }
    WHISPER_LOADING = {
        "en": "loading Whisper model: {model} (device: {device})",
        "zh": "加载 Whisper 模型: {model} (设备: {device})",
    }
    FW_WEIGHTS_MISSING = {
        "en": "weights for model {model!r} are not pre-staged and the online download failed: {exc}\n{hint}",
        "zh": "模型 {model!r} 的权重未预置，且联网下载失败：{exc}\n{hint}",
    }
    WX_WEIGHTS_MISSING = {
        "en": "WhisperX weights for model {model!r} are not pre-staged and the online download failed: {exc}\n{hint}",
        "zh": "WhisperX 模型 {model!r} 的权重未预置，且联网下载失败：{exc}\n{hint}",
    }
    FW_NOT_INSTALLED = {
        "en": "faster-whisper is not installed; run: pip install faster-whisper",
        "zh": "faster-whisper 未安装，请运行: pip install faster-whisper",
    }
    WEBSEC_TOKEN_UNCONFIGURED = {
        "en": "MEDIASCRIBE_API_TOKEN is not configured; requests from non-local/private sources are rejected.",
        "zh": "API token 未配置, 已拒绝非本机/内网来源的请求。请设置 MEDIASCRIBE_API_TOKEN。",
    }
    DOCTOR_SECTION_TOOLS = {
        "en": "\n📌 AV tools",
        "zh": "\n📌 音视频工具",
    }
    DOCTOR_SECTION_DEVICE = {
        "en": "\n📌 runtime device",
        "zh": "\n📌 运行设备",
    }
    DOCTOR_GPU_BUDGET_ON = {
        "en": "VRAM ledger gate ON — budget {total} MB, available {available} MB",
        "zh": "显存账本闸门已启用 — 预算 {total} MB，可用 {available} MB",
    }
    DOCTOR_GPU_BUDGET_OFF = {
        "en": (
            "VRAM ledger gate OFF (non-CUDA or probe failed); concurrent transcription "
            "is not throttled. It auto-retries when idle."
        ),
        "zh": ("显存账本闸门未启用（非 CUDA 或探测失败）；并发转录不受限流，进程空闲时会自动重探"),
    }
    DOCTOR_SECTION_ENV = {
        "en": "\n📌 environment variables (MEDIASCRIBE_* registry)",
        "zh": "\n📌 环境变量（MEDIASCRIBE_* 注册表）",
    }
    DOCTOR_ENV_TOKEN_HINT = {
        "en": (
            "MEDIASCRIBE_API_TOKEN is unset — the Web API runs unauthenticated. "
            "Keep the server on loopback only; set the token before any wider exposure."
        ),
        "zh": (
            "MEDIASCRIBE_API_TOKEN 未设置 —— Web API 处于无鉴权模式。"
            "请保持仅回环访问；对外暴露前务必先设置该令牌。"
        ),
    }
    WEB_UNSAFE_BIND_REJECTED = {
        "en": (
            "Refusing to bind non-loopback address {host} without authentication: "
            "set MEDIASCRIBE_API_TOKEN, or set MEDIASCRIBE_ALLOW_UNSAFE_BIND=1 "
            "to override at your own risk."
        ),
        "zh": (
            "拒绝在非回环地址 {host} 上以无鉴权模式启动：请设置 MEDIASCRIBE_API_TOKEN，"
            "或设 MEDIASCRIBE_ALLOW_UNSAFE_BIND=1 自担风险覆盖。"
        ),
    }
    DOCTOR_SECTION_ENGINES = {
        "en": "\n📌 transcription engines",
        "zh": "\n📌 转录引擎",
    }
    DOCTOR_SECTION_MODELS = {
        "en": "\n📌 model cache",
        "zh": "\n📌 模型缓存",
    }
    DOCTOR_MODEL_CACHE_EMPTY = {
        "en": "empty — pre-stage weights or explicitly authorize a model download",
        "zh": "空 — 请预置权重或显式授权下载模型",
    }
    DOCTOR_SECTION_WEIGHTS = {
        "en": "\n📌 pre-staged weights (offline-required)",
        "zh": "\n📌 权重预置（离线必需）",
    }
    DOCTOR_SECTION_WORKSPACE = {
        "en": "\n📌 workspace",
        "zh": "\n📌 工作区",
    }
    DOCTOR_SECTION_COOKIES = {
        "en": "\n📌 cookies (optional)",
        "zh": "\n📌 Cookies（可选）",
    }
    DOCTOR_SECTION_TERMS = {
        "en": "\n📌 ASR term library (optional)",
        "zh": "\n📌 ASR 术语库（可选）",
    }
    TERMS_UNKNOWN_CATALOG = {
        "en": "Unknown term catalog: {catalog_id!r}",
        "zh": "未知词表: {catalog_id!r}",
    }
    DOCTOR_BANNER = {
        "en": "🩺 MediaScribe environment check",
        "zh": "🩺 MediaScribe 环境自检",
    }
    DOCTOR_ALL_OK = {
        "en": "✅ check complete — all critical dependencies ready",
        "zh": "✅ 自检完成 — 关键依赖就绪",
    }
    DOCTOR_READY_WITH_WARNINGS = {
        "en": "⚠️ check complete — ready with warnings",
        "zh": "⚠️ 自检完成 — 可运行，但有警告",
    }
    DOCTOR_STATUS = {
        "en": "Readiness: {status} (blockers: {blockers}; warnings: {warnings})",
        "zh": "就绪状态：{status}（阻塞：{blockers}；警告：{warnings}）",
    }
    DOCTOR_ENGINE_SKIP = {
        "en": "  ⏭️ {engine} — engine not installed, skipping weight check",
        "zh": "  ⏭️ {engine} — 引擎未安装，跳过权重检查",
    }
    DOCTOR_CRITICAL_MISSING = {
        "en": "❌ critical dependency missing — fix blockers before running transcription",
        "zh": "❌ 自检发现关键缺失 — 请先修复阻塞项再运行转录",
    }
    READINESS_ACTION_ENGINE = {
        "en": 'Install an ASR engine: pip install "mediascribe[faster-whisper]"',
        "zh": '安装 ASR 引擎：pip install "mediascribe[faster-whisper]"',
    }
    READINESS_ACTION_MODEL = {
        "en": "Enable model download or pre-stage the missing model weights",
        "zh": "允许下载模型，或预置缺失的模型权重",
    }

    # ==================== WhisperX progress / Web models ====================
    WX_LOADING_MODEL = {
        "en": "Loading the WhisperX model (cache first)...",
        "zh": "加载 WhisperX 模型（优先取缓存）...",
    }
    WX_ALIGNING = {
        "en": "Running word-level alignment...",
        "zh": "执行 Word-level 对齐...",
    }
    WX_DIARIZING = {
        "en": "Running speaker diarization...",
        "zh": "执行说话人分离...",
    }
    WX_DIARIZE_FAILED = {
        "en": "speaker diarization failed: {e}",
        "zh": "说话人分离失败: {e}",
    }
    WEB_URL_SCHEME_BLOCKED = {
        "en": (
            "URL scheme not allowed: {url}... (only http/https, local file "
            "paths inside the workspace, or platform share text)"
        ),
        "zh": ("URL 协议不被允许: {url}... (仅支持 http/https, 本地文件路径, 或平台短链接文本)"),
    }

    # ==================== Downloaders (wechat_mp / xiaohongshu) ====================
    DL_SIZE_LIMIT_EXCEEDED = {
        "en": (
            "download exceeded the {limit_mb} MiB limit and was aborted "
            "(tune with MEDIASCRIBE_MAX_DOWNLOAD_MB): {url}"
        ),
        "zh": (
            "下载超过 {limit_mb} MiB 上限，已中止（可用 MEDIASCRIBE_MAX_DOWNLOAD_MB 调整）: {url}"
        ),
    }
    WP_NO_URL = {
        "en": "a WeChat MP article URL is required",
        "zh": "需要提供微信公众号文章 URL",
    }
    WP_FOREIGN_HOST = {
        "en": (
            "URL host is not a WeChat MP domain ({host}); refused to send "
            "WeChat cookies to this address"
        ),
        "zh": "URL 主机不是微信公众号域名（{host}），已拒绝携带微信 cookies 请求该地址",
    }
    WP_FETCH_FAILED = {
        "en": "failed to fetch the WeChat MP article HTML",
        "zh": "无法拉取微信公众号文章 HTML",
    }
    WP_NO_CONTENT = {
        "en": (
            "could not extract body text or video from the article; it may "
            "be deleted, blocked, or behind a login wall"
        ),
        "zh": "无法从文章中提取正文或视频。可能文章已删除、被封禁或需登录。",
    }
    WP_DOWNLOAD_MISSING = {
        "en": "download failed: file not found {path}",
        "zh": "下载失败: 找不到文件 {path}",
    }
    XHS_NO_URL = {
        "en": "a Xiaohongshu video URL is required",
        "zh": "需要提供小红书视频 URL",
    }
    XHS_FOREIGN_HOST = {
        "en": "URL host is not a Xiaohongshu domain ({hosts}); refused to process",
        "zh": "URL 主机不是小红书系域名（{hosts}），已拒绝处理",
    }
    XHS_NO_MEDIA = {
        "en": (
            "could not obtain the real media URL of the note. Likely causes: "
            "login required, region-restricted, or an image-only note"
        ),
        "zh": "无法获取小红书视频的真实媒体 URL。可能原因：需要登录、地区受限、或笔记是纯图文。",
    }
    XHS_IMAGE_NOTE = {
        "en": (
            "image-only Xiaohongshu notes are not supported for audio "
            "transcription: the note has no <video> element; submit a video "
            "note instead"
        ),
        "zh": (
            "小红书图文笔记暂不支持音频转写：该笔记不含视频元素，"
            "请改用视频笔记链接（页面内含 <video> 播放器）。"
        ),
    }
    XHS_DOWNLOAD_MISSING = {
        "en": "download failed: file not found {path}",
        "zh": "下载失败: 找不到文件 {path}",
    }

    # ==================== Pipeline progress ====================
    PIPE_DONE = {
        "en": "\n✅ Done!",
        "zh": "\n✅ 完成！",
    }
    PIPE_TRANSCRIPT = {
        "en": "📝 Transcript: {path}",
        "zh": "📝 转录文件: {path}",
    }
    PIPE_METADATA = {
        "en": "📋 Metadata: {path}",
        "zh": "📋 元数据: {path}",
    }
    PIPE_PROCESSING = {
        "en": "\n🎬 Processing: {name}",
        "zh": "\n🎬 处理: {name}",
    }
    PIPE_KIND = {
        "en": "📋 Kind: {kind}",
        "zh": "📋 类型: {kind}",
    }
    PIPE_WECHAT_DOWNLOADING = {
        "en": "📥 Downloading WeChat MP content...",
        "zh": "📥 下载公众号内容...",
    }
    PIPE_WECHAT_EMPTY_BODY = {
        "en": "WeChat MP article body is empty",
        "zh": "公众号文章正文为空",
    }
    PIPE_WECHAT_TEXT_SKIP = {
        "en": "📝 Text-type WeChat MP article: skipping ASR, generating markdown directly",
        "zh": "📝 公众号文本型文章：跳过 ASR，直接生成 markdown",
    }
    PIPE_EXTRACTING_AUDIO = {
        "en": "🔊 Extracting audio...",
        "zh": "🔊 提取音频...",
    }
    PIPE_EXTRACT_FAILED = {
        "en": "audio extraction failed",
        "zh": "音频提取失败",
    }
    PIPE_TRANSCRIBING = {
        "en": "🎤 Starting transcription...",
        "zh": "🎤 开始转录...",
    }
    PIPE_TRANSCRIBE_EMPTY = {
        "en": "transcription result is empty",
        "zh": "转录结果为空",
    }
    WX_NOT_INSTALLED = {
        "en": "WhisperX is not installed; run: pip install whisperx",
        "zh": "WhisperX 未安装，请运行: pip install whisperx",
    }


# Global i18n state
#
# P2-8(2026-11-20 架构评审): 语言态两层化 ——
# * ``_current_lang`` 进程默认: ``set_language`` / ``init_language`` 写这里,
#   CLI 启动期切换照旧全进程生效(worker 线程可见 —— 线程不继承 ContextVar,
#   必须落在普通全局上);
# * ``_lang_override`` ContextVar 逐上下文覆盖(performance.py 同款先例):
#   长任务运行中用 :func:`scoped_language` 切语言只影响当前上下文/任务,
#   不污染 in-flight 任务的文案。
_current_lang: str = "en"
_lang_override: ContextVar = ContextVar("mediascribe_lang_override", default=None)


def set_language(lang: str):
    """Set the current language (process default; affects all threads)"""
    global _current_lang
    if lang not in ("en", "zh"):
        raise ValueError(f"Unsupported language: {lang}")
    _current_lang = lang
    # 清当前上下文的覆盖 —— 显式 set_language 的优先级高于遗留 override
    _lang_override.set(None)


def get_language() -> str:
    """Get the effective language (context override > process default)"""
    return _lang_override.get() or _current_lang


def init_language(lang: Optional[str] = None):
    """Initialize language"""
    global _current_lang
    if lang:
        set_language(lang)
    else:
        _current_lang = detect_language()


@contextmanager
def scoped_language(lang: str):
    """上下文内覆盖语言(P2-8) — 进入设覆盖、退出恢复原值。

    用途: 并发场景下各自任务用各自语言的文案(如 Web 长任务),
    切换只对**新任务**生效,不影响 in-flight 任务。"""
    if lang not in ("en", "zh"):
        raise ValueError(f"Unsupported language: {lang}")
    token = _lang_override.set(lang)
    try:
        yield
    finally:
        _lang_override.reset(token)


def t(key: str, **kwargs) -> str:
    """
    Translate a message key.

    Args:
        key: Message key in Messages class
        **kwargs: Format arguments

    Returns:
        Translated string
    """
    msg_dict = getattr(Messages, key, None)
    if msg_dict is None:
        # Fallback: return the key
        return f"[{key}]"

    lang = _lang_override.get() or _current_lang
    msg: str = msg_dict.get(lang, msg_dict.get("en", f"[{key}]"))
    if kwargs:
        try:
            return msg.format(**kwargs)
        except KeyError:
            return msg
    return msg
