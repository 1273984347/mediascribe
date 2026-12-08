"""Cleanup 家族 — 中间媒体清理（2026-12-09 自 pipeline_stages.py 机械拆分）。

含 sweep_orphan_media / cleanup_after_success / CleanupStage 等；
`mediascribe.pipeline_stages` 经 PEP 562 `__getattr__` 再导出全部
本模块符号，既有消费方 import 路径不变。"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, List, Optional

from .i18n import t
from .pipeline_stages import PipelineContext, Stage

logger = logging.getLogger(__name__)

from .config import Settings


def _build_llm_context(ctx: PipelineContext) -> dict:
    """从 PipelineContext 提取 LLM 后处理需要的上下文。"""
    context: dict = {}
    if ctx.downloaded and ctx.downloaded.metadata:
        meta = ctx.downloaded.metadata
        # 标题字段优先级: title > webpage_url_domain > None
        title = meta.get("title") or meta.get("webpage_url_domain")
        if title:
            context["title"] = title
    if ctx.source is not None:
        context["kind"] = ctx.source.kind
        if ctx.source.url:
            context["source_url"] = ctx.source.url
    return context


# ---------------------------------------------------------------------------
# v3.4.3: 中间媒体清理(转录成功后, settings.cleanup_media 开关)
# ---------------------------------------------------------------------------
def _probe_source_alive(url: str, timeout: float = 5.0) -> Optional[bool]:
    """轻量探测来源 URL 是否仍可回取 — 第三采样重下载的前提。

    Returns
    -------
    ``True``  页面/资源仍在 (2xx/3xx, 或 403/405 这类反爬挡板但资源存在);
    ``False`` 确定已失效 (404 / 410);
    ``None``  无法判定 (网络错误 / 超时 / 离线环境)。
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    # 只探测 http(s) 来源; 其它 scheme (file: 等) 视同不可回取
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return False

    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 — scheme 已白名单
            return True if resp.status < 400 else False
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return False
        if exc.code in (403, 405, 501):  # HEAD 被拒但资源大概率存在
            return True
        return None
    except Exception:
        return None


def _cleanup_force_enabled() -> bool:
    """MEDIASCRIBE_CLEANUP_FORCE 宽词表 (1/true/yes/on)。"""
    return os.environ.get("MEDIASCRIBE_CLEANUP_FORCE", "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _history_media_for_source(
    settings: Settings, source_url: str, managed: tuple[Path, Path]
) -> List[Path]:
    """V2 (2026-12-07): 扫 metadata 目录, 收集同一 source.url 历史运行
    记录的中间媒体路径（仍限托管目录内、文件存在才收集）。

    同一源视频多轮重跑会各留一份指纹不同的中间媒体；metadata JSON
    是跨运行的产物→媒体路径权威映射。损坏条目跳过，绝不抛异常。
    """
    import json as _json

    meta_dir = settings.workspace_root / "metadata"
    if not meta_dir.is_dir():
        return []
    found: List[Path] = []
    for meta_file in sorted(meta_dir.glob("*.json")):
        try:
            payload = _json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        src = payload.get("source") or {}
        if src.get("url") != source_url:
            continue
        for key in ("audio_path", "video_path"):
            value = payload.get(key)
            if not value:
                continue
            try:
                path = Path(str(value))
                if path.is_file() and any(path.resolve().is_relative_to(d) for d in managed):
                    found.append(path)
            except Exception:
                continue
    return found


def cleanup_intermediate_media(
    settings: Settings,
    *paths: Optional[Path],
    source_url: Optional[str] = None,
    group_by_source: bool = False,
) -> List[Path]:
    """删除托管目录内的中间媒体文件, 返回成功删除的路径列表。

    安全边界: 只删 ``settings.audio_dir`` / ``settings.downloads_dir``
    下的文件 — 用户自备的本地视频/音频(kind=video/audio, 路径在托管
    目录之外)与持久化下载缓存目录内的文件一律不动。单个文件删除失败
    (Windows 文件占用等)只警告不抛, 绝不影响已交付的转录结果。

    2026-11-02 可逆性门控: 带 ``source_url`` 时删除前先探测来源是否
    仍可回取 — 平台视频一旦下架, 第三采样 (verify) 的重下载路径就
    **永久消失**。探测结果为 "已失效" 或 "无法判定" 时拒绝删除并
    明示; 确需离线批量清理可设 ``MEDIASCRIBE_CLEANUP_FORCE=1`` 跳过
    探测。本地文件来源 (无 URL) 不受影响。

    V2 (2026-12-07 郭芙场复盘): ``group_by_source=True`` 时按 metadata
    目录的历史记录归组——同一 ``source.url`` 的多轮重跑各留一份指纹
    不同的中间媒体（实测单集三轮留 2 wav + 3 m4a），清扫时按历史
    metadata 记录的 audio_path/video_path 一并删除（仍受托管目录
    白名单约束）。默认 False 保持旧行为。
    """
    managed = (settings.audio_dir.resolve(), settings.downloads_dir.resolve())
    deletable: List[Path] = []
    for p in paths:
        if p is None:
            continue
        try:
            path = Path(p)
            if not path.is_file():
                continue
            if not any(path.resolve().is_relative_to(d) for d in managed):
                continue
            deletable.append(path)
        except Exception as exc:
            logger.warning("清理中间媒体失败(忽略): %s: %r", p, exc)

    if group_by_source and source_url:
        deletable.extend(_history_media_for_source(settings, source_url, managed))
        # 去重保序
        seen: set[str] = set()
        deduped: List[Path] = []
        for path in deletable:
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                deduped.append(path)
        deletable = deduped

    if not deletable:
        return []

    if source_url and not _cleanup_force_enabled():
        alive = _probe_source_alive(source_url)
        if alive is not True:
            state = "gone" if alive is False else "unknown"
            logger.warning(
                "来源可达性探测未通过 (%s): %s — 拒绝清理, 详见打印警告", state, source_url
            )
            print(t("CLEANUP_SOURCE_UNREACHABLE", url=source_url))
            return []

    deleted: List[Path] = []
    for path in deletable:
        try:
            size_mb = path.stat().st_size / 1048576
            path.unlink()
            deleted.append(path)
            logger.info("已清理中间媒体: %s (%.1f MB)", path.name, size_mb)
        except Exception as exc:
            logger.warning("清理中间媒体失败(忽略): %s: %r", path, exc)
    return deleted


# 2026-10-08 复盘: cleanup 在 crosscheck 后即删媒体, 残余存疑(两模型同误处)
# 将失去回听/第三采样复核路径 — 删除前明示, 审校场景建议先验证再清理。
CLEANUP_REVIEW_HINT = (
    "⚠️ 清理提示: 中间媒体删除后, 转录稿存疑处将无法回听复核; "
    "审校场景建议先 `python -m mediascribe verify <转录稿>` 完成第三采样再清理"
    "(删除后可按 metadata 里的来源 URL 重新下载)。"
)


def print_cleanup_review_hint() -> None:
    """删除中间媒体前打印存疑复核提示(两个清理调用点共用)。"""
    print(CLEANUP_REVIEW_HINT)


def sweep_orphan_media(
    settings: Settings,
    *,
    min_age_s: float = 7200.0,
    now: Optional[float] = None,
) -> List[Path]:
    """清扫托管媒体目录中无 metadata 引用的孤儿文件 (U2, 2026-12-08)。

    黄袍怪场实录: 两次资源熔断各留一组同字节 wav+m4a, 与"成功运行须留到
    审校完"的媒体混放, 清理时需逐个甄别。孤儿判据:

    - 文件位于 ``settings.audio_dir`` / ``settings.downloads_dir`` (只动
      托管目录, 用户自备文件永不触碰);
    - 不被任何 ``metadata/*.json`` 的 ``audio_path`` / ``video_path`` 引用;
    - mtime 距今 ≥ ``min_age_s`` (默认 2h) — metadata 在转录完成后才写,
      年限窗保护并行在跑任务 (长视频下载→组装间隔可能超 30min)。

    逐文件容错, 返回成功删除的路径。典型调用点: Pipeline.transcribe()
    启动时顺带清扫。
    """
    referenced: set[str] = set()
    if settings.metadata_dir.is_dir():
        for meta_file in settings.metadata_dir.glob("*.json"):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue  # 损坏/非 json 跳过, 不影响其余
            if not isinstance(data, dict):
                continue
            for key in ("audio_path", "video_path"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    try:
                        referenced.add(str(Path(value).resolve()))
                    except Exception:
                        continue

    now_ts = time.time() if now is None else now
    deleted: List[Path] = []
    for directory in (settings.audio_dir, settings.downloads_dir):
        if not directory.is_dir():
            continue
        for f in sorted(directory.iterdir()):
            if not f.is_file():
                continue
            try:
                if str(f.resolve()) in referenced:
                    continue
                if now_ts - f.stat().st_mtime < min_age_s:
                    continue
                size_mb = f.stat().st_size / 1048576
                f.unlink()
                deleted.append(f)
                logger.info("孤儿媒体清扫: %s (%.1f MB, 无 metadata 引用)", f.name, size_mb)
            except Exception as exc:
                logger.warning("孤儿媒体清扫失败(忽略): %s: %r", f, exc)
    return deleted


def cleanup_after_success(
    settings: Settings,
    source_url: Optional[str],
    *paths: Optional[Path],
) -> List[Path]:
    """转录成功后的统一清理入口 — 提示 + 可逆门控 + 汇总打印。

    三个调用点共用 (2026-11-03 双轨收敛): stage 链的
    :class:`CleanupStage` / 公众号视频文章路径 (pipeline.py, 不走链) /
    ``--cross-check`` 延迟清理 (__main__.py)。门控语义改这里一处即可,
    不再需要每加一个非链上路径就手工补一份清理三件套。
    """
    print_cleanup_review_hint()
    deleted = cleanup_intermediate_media(settings, *paths, source_url=source_url)
    if deleted:
        print(t("CLI_CLEANUP_DONE", n=len(deleted)))
    return deleted


class CleanupStage(Stage):
    """转录成功后删除本任务的中间媒体(settings.cleanup_media=True 时)。

    链上最后一个 stage:``should_run`` 要求 ``ctx.result is not None`` —
    任一前置 stage 失败都到不了这里, 中间文件保留供断点续跑排查。
    用户自备的本地文件不在托管目录, :func:`cleanup_intermediate_media`
    的目录白名单保证其永不删除。
    """

    name = "cleanup"
    runs_after_result = True

    def should_run(self, ctx: PipelineContext) -> bool:
        return bool(getattr(ctx.settings, "cleanup_media", False)) and ctx.result is not None

    def run(self, ctx: PipelineContext) -> PipelineContext:
        source_ref = getattr(ctx, "source", None)
        source_url = source_ref.url if source_ref is not None else None
        cleanup_after_success(ctx.settings, source_url, ctx.audio_path, ctx.video_path)
        return ctx


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _json_dump(obj: Any) -> str:
    """:func:`json.dumps` 包装, ``ensure_ascii=False`` + ``indent=2``。

    抽出来便于 :class:`AssembleStage` 测试中替换(monkey-patch)。
    """
    import json

    return json.dumps(obj, ensure_ascii=False, indent=2)


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """原子写文本文件的稳定委托 — 实现见 :mod:`mediascribe.atomic_io`。

    保留本模块级名字: pipeline / chunked / 多个测试都从这里 import
    或 monkey-patch 该符号。约束(Path.write_text mock 兼容、同目录
    tmp、pid+uuid8 防碰撞)的完整说明在 atomic_io 模块 docstring。
    """
    from .atomic_io import atomic_write_text

    atomic_write_text(path, content, encoding=encoding)


# ---------------------------------------------------------------------------
# 默认 chain
# ---------------------------------------------------------------------------
__all__ = [
    "CLEANUP_REVIEW_HINT",
    "CleanupStage",
    "cleanup_after_success",
    "cleanup_intermediate_media",
    "print_cleanup_review_hint",
    "sweep_orphan_media",
]
