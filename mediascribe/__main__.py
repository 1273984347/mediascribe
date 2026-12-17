"""
MediaScribe 命令行工具
真正深度整合了：
- yt-dlp（视频下载）
- bili2text（工作流设计）
- WhisperX（说话人分离、Word-level 对齐）
- faster-whisper（高性能）

子命令分发：
- ``transcribe`` / ``batch``：原 CLI（v3.1.0）
- ``profile`` (v3.2.0a)：渲染 profile JSONL 报告
- ``learn`` (v3.2.0b)：ASR 术语自动学习
- ``doctor`` (v3.4.0)：环境自检（ffmpeg / GPU / 引擎 / 模型缓存）
- ``archive`` (v3.4.0)：创作者主页批量转录（实现见 :mod:`mediascribe.batch_cli`）
- ``cache``：查看或清除持久下载/分块缓存
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path, PurePath
from typing import Any, List, Optional

from .atomic_io import atomic_write_text
from .config import (
    _VALID_ENGINES,
    DeviceUnavailableError,
    EngineUnavailableError,
    Settings,
    is_engine_available,
)
from .i18n import t
from .inputs import PreflightError, preflight_source
from .model_weights import ModelNotReadyError
from .pipeline import Pipeline
from .pipeline_async import AsyncPipeline, _FailedResult
from .recovery import format_recovery

# 通用转录选项：供 transcribe / batch 子命令继承，支持放在子命令前或后。
# 例如 `transcribe x.mp4 --model large` 与 `--model large transcribe x.mp4` 等价。
#
# v3.4.0: 所有公共选项 default=argparse.SUPPRESS — Python 3.7+ 的
# 子解析器会把参数解析进全新 namespace 再整包回写主 namespace，
# 若这里给正常默认值，子命令之前解析到的全局值会被子命令的默认值
# 覆盖（``--model large transcribe x`` 静默变回 small）。SUPPRESS 让
# 「未显式传入」的选项不产生属性，前置值得以幸存；读取侧统一用
# ``getattr(args, ..., None)``。实际生效值按
# 「CLI 显式参数 > --config JSON > 内置默认」解析（见 _run_legacy）。
_common_transcribe_opts = argparse.ArgumentParser(add_help=False)
_common_transcribe_opts.add_argument(
    "--model",
    "-m",
    default=argparse.SUPPRESS,
    choices=[
        "auto",
        "tiny",
        "base",
        "small",
        "medium",
        "large",
        # v3.2.0d: faster-whisper 支持的扩展模型
        "large-v1",
        "large-v2",
        "large-v3",
        "distil-large-v2",
        "distil-large-v3",
    ],
    help=(
        "Whisper 模型（默认: small）。\n"
        "  auto: 按音频时长自动推荐（短→medium, 中→small, 长→tiny;\n"
        "        粤语 -l yue 恒选 large-v3, 小模型粤语基本不可用）\n"
        "  快速预览: tiny / base / small\n"
        "  准确率优先: large-v3（推荐, 中文/粤语最佳）\n"
        "  速度+准确率平衡: distil-large-v3"
    ),
)
_common_transcribe_opts.add_argument(
    "--device",
    "-d",
    default=argparse.SUPPRESS,
    choices=["auto", "cpu", "cuda"],
    help="运行设备（默认: auto 自动检测 CUDA > CPU）",
)
_common_transcribe_opts.add_argument(
    "--engine",
    "-e",
    default=argparse.SUPPRESS,
    choices=list(_VALID_ENGINES),
    help=(
        "转录引擎（默认: faster-whisper，未安装时自动回退 whisper）。\n"
        "  whisper-cpp: C++/GGML 引擎，CPU 档最省内存（实测 291 MiB），"
        "适合无 GPU / 小内存机器；需预置二进制与 GGML 权重。"
    ),
)
_common_transcribe_opts.add_argument(
    "--language",
    "-l",
    default=argparse.SUPPRESS,
    help="语言代码（如: zh, en, ja）",
)
_common_transcribe_opts.add_argument(
    "--config",
    metavar="FILE",
    default=argparse.SUPPRESS,
    help=(
        "JSON 配置文件（可含 model/engine/language/device/workspace/cache_dir/"
        "hf_token/diarization/timestamps/prompt_theme）。"
        "CLI 显式参数优先于配置文件。"
    ),
)
_common_transcribe_opts.add_argument(
    "--timestamps",
    action="store_true",
    default=argparse.SUPPRESS,
    help="Markdown 正文按 ASR 分段并给每段加 [mm:ss] 时间戳前缀",
)
_common_transcribe_opts.add_argument(
    "--no-zh-simplify",
    dest="no_zh_simplify",
    action="store_true",
    help=(
        "转写稿不统一转简体（默认: 统一转简体）。\n"
        "  Whisper 训练语料中文简繁混杂，不同引擎默认输出不同"
        "（openai-whisper / whisper.cpp 默认繁体）。\n"
        "  本开关只关掉**输出层**的兜底转换，引擎侧的简体引导仍生效。"
    ),
)
_common_transcribe_opts.add_argument(
    "--audio-only",
    action="store_true",
    default=argparse.SUPPRESS,
    help="下载只拉音轨（转录场景够用; B 站直走 playurl API 音轨, 更快更稳; 环境变量 MEDIASCRIBE_AUDIO_ONLY=1 同效）",
)
_common_transcribe_opts.add_argument(
    "--prompt-theme",
    default=argparse.SUPPRESS,
    help=(
        "术语 prompt 题材（O7 题材化注入）。指定后, 术语库中该题材的专名"
        "词条（如 fengshen 的 李艮/九湾河/文殊广法天尊）注入 Whisper "
        "initial_prompt 防错; --cross-check 对照稿自动同源。题材清单见"
        " scripts/pipeline/seed_learned_terms.py 的 PROMPT_TERMS_BY_THEME。"
    ),
)
_common_transcribe_opts.add_argument(
    "--cleanup-media",
    action="store_true",
    default=argparse.SUPPRESS,
    help=(
        "转录成功后自动删除本次任务的中间媒体（downloads/ 视频 + audio/ 音频）。"
        "只删托管目录内的文件, 本地自备视频/音频不受影响; transcripts/ 与 metadata/ 保留。"
        "与 --cross-check 同用时清理自动推迟到交叉校对完成之后。"
        "环境变量 MEDIASCRIBE_CLEANUP_MEDIA=1 同效"
    ),
)
_common_transcribe_opts.add_argument(
    "--dialogue-track",
    action="store_true",
    default=argparse.SUPPRESS,
    help=(
        "拉片/解说类对白轨恢复（P1, 2026-12-18 命案场）：按解说时间戳空洞定位"
        "电影原声插段, 强制 yue + vad off + DSP 预处理（立体声中置提取+降噪）"
        "补识别, 产出 <name>-dialogue.md 分轨对白稿（对白块/占位标记），审校层"
        "按模板拼回正文。需要 faster-whisper 引擎; 模型恒用 large-v3（走缓存,"
        "主跑即 large-v3 时零额外显存）。环境变量 MEDIASCRIBE_DIALOGUE_TRACK=1 同效"
    ),
)
_common_transcribe_opts.add_argument(
    "--vocal-separate",
    action="store_true",
    default=argparse.SUPPRESS,
    help=(
        "对白轨插段转写前先做 demucs 人声分离（P3, 需 pip install demucs;"
        "未安装自动降级 DSP 预处理）。仅在 --dialogue-track 下生效。"
        "环境变量 MEDIASCRIBE_VOCAL_SEPARATE=1 同效"
    ),
)
_common_transcribe_opts.add_argument(
    "--allow-model-download",
    action="store_true",
    default=argparse.SUPPRESS,
    help=t("CLI_HELP_ALLOW_MODEL_DOWNLOAD"),
)
_common_transcribe_opts.add_argument(
    "--batched",
    action="store_true",
    default=argparse.SUPPRESS,
    help=(
        "faster-whisper 批量推理: 同权重分批解码, 长音频吞吐显著高于逐段。"
        "checkpoint 续跑/resume 切片/交叉校对采样路径自动回退单遍, 行为不变。"
        "配置文件键 batched 同效"
    ),
)
_common_transcribe_opts.add_argument(
    "--wait-resources",
    action="store_true",
    default=argparse.SUPPRESS,
    help=(
        "启动前可用 RAM 低于当前模型的装载需求线时(如 large-v3 需 6000MiB),"
        "等待内存恢复后再开始下载/装载, 而不是直接熔断退出。"
        "适合与其他大型程序共用机器时后台排队"
    ),
)
_common_transcribe_opts.add_argument(
    "--wait-timeout",
    type=int,
    default=argparse.SUPPRESS,
    metavar="SECONDS",
    help=(
        "--wait-resources 的等待上限(秒), 默认 1800; 超时后打印结构化建议"
        "(关闭内存大户 / 降低模型档位)并退出"
    ),
)
_common_transcribe_opts.add_argument(
    "--cache-dir",
    type=Path,
    default=argparse.SUPPRESS,
    help=t("CLI_HELP_CACHE_DIR"),
)


def _write_latest_pointer(settings, result, output=None) -> None:
    """转录成功后写 ``<workspace>/LATEST.txt`` — 内容为最新转录稿路径。

    让"刚才是输出到哪个带时间戳的文件来着"不再靠滚屏找。``output``
    为用户自定义 ``--output`` 时不写：用户明确知道文件在哪，且临时
    跑（如双模型对照稿）不该劫持"最新默认输出"指针。任何失败都吞
    掉：指针只是便利功能，绝不影响转录主流程（测试 mock 场景
    ``result``/``settings`` 属性不可用也应静默跳过）。transcript_path/
    workspace_root 必须是真实 str/PurePath — MagicMock 的 ``__fspath__``
    能骗过 ``isinstance(os.PathLike)`` 且 ``os.fspath()`` 返回 mock repr
    相对路径，曾把 mock 路径写进真实 output/LATEST.txt（2026-10-02 复盘），
    故只认 str/PurePath 实例，不走 PathLike 协议。
    """
    try:
        if output is not None:
            return
        transcript_raw = getattr(result, "transcript_path", None)
        if not isinstance(transcript_raw, (str, PurePath)):
            return
        ws_raw = getattr(settings, "workspace_root", None)
        if not isinstance(ws_raw, (str, PurePath)):
            return
        transcript = Path(transcript_raw)
        # R-14(2026-11-21 架构评审): 原子写 —— 并发任务下瞬时半写不可被读到。
        atomic_write_text(Path(ws_raw) / "LATEST.txt", str(transcript), encoding="utf-8")
    except Exception:
        pass


def _run_cross_check(pipeline, result, model) -> None:
    """``--cross-check MODEL``: 双模型交叉校对, 生成分歧复核清单。

    辅助功能, 失败降级为警告, 不影响主稿交付。
    """
    if not model:
        return
    try:
        from .cross_check import run_cross_check

        run_cross_check(pipeline, result, model)
    except Exception as e:
        print(t("CLI_CROSS_CHECK_FAILED", etype=type(e).__name__, e=e))


def _print_next_steps(result) -> None:
    """转录完成后打印输出位置与可选的下一步操作提示。"""
    try:
        if not Path(result.transcript_path).exists():
            return
        duration = getattr(result, "duration_seconds", None)
        print(
            t(
                "CLI_RESULT_SUMMARY",
                input=result.source.display_name,
                engine=result.engine,
                model=result.model,
                duration=f"{duration:.1f}" if duration is not None else "—",
                path=result.transcript_path,
            )
        )
        print(t("CLI_NEXT_STEPS_TITLE"))
        print(t("CLI_NEXT_LEARN"))
        print(t("CLI_NEXT_VERIFY"))
        print(t("CLI_NEXT_LLM"))
        print(t("CLI_NEXT_DOCTOR"))
    except Exception:
        pass


def _build_legacy_parser() -> argparse.ArgumentParser:
    """构建 ``transcribe`` / ``batch`` 子命令的 v3.1.0 原版解析器。"""
    parser = argparse.ArgumentParser(
        description="🎬 MediaScribe - 视频转文字工具（深度整合版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_transcribe_opts],
        epilog="""
📦 更多命令：
  python -m mediascribe doctor    环境自检（ffmpeg/GPU/引擎/模型缓存）
  python -m mediascribe cache info 查看持久缓存占用
  python -m mediascribe archive   批量转录创作者主页
  python -m mediascribe learn     ASR 术语自动学习（越用越准）
  python -m mediascribe profile   渲染性能 profile 报告

🚀 使用示例：
  # 基本使用（模型按音频时长自动推荐）
  python -m mediascribe transcribe video.mp4 --model auto

  # 中文视频：faster-whisper + large-v3（推荐组合）
  python -m mediascribe transcribe video.mp4 -e faster-whisper -m large-v3 -l zh

  # 转录 + 分段时间戳
  python -m mediascribe transcribe <URL> --timestamps

  # 使用 WhisperX + 说话人分离
  python -m mediascribe transcribe video.mp4 --engine whisperx --diarization --hf-token YOUR_TOKEN

  # 批量处理
  python -m mediascribe batch video1.mp4 video2.mp4 https://...

  # 配置文件持久化常用参数
  python -m mediascribe --config mediascribe.json transcribe <URL>
        """,
    )

    # 全局选项
    parser.add_argument(
        "--workspace",
        "-w",
        type=Path,
        help="工作目录（默认: ./output）",
    )
    # --model/--device/--engine/--language 见模块级 _common_transcribe_opts，
    # 已通过 parents=[...] 注入顶层解析器与 transcribe/batch 子命令，
    # 支持放在子命令前或后（如 `transcribe x.mp4 --model large`）。

    # 子命令
    subparsers = parser.add_subparsers(
        title="命令",
        dest="command",
        required=True,
    )

    # 转录命令
    transcribe_parser = subparsers.add_parser(
        "transcribe",
        aliases=["t"],
        parents=[_common_transcribe_opts],
        help="转录单个视频/音频",
    )
    transcribe_parser.add_argument(
        "input",
        help="输入源（本地文件或 URL）",
    )
    transcribe_parser.add_argument(
        "--output",
        "-o",
        type=Path,
        help="输出文件路径",
    )
    transcribe_parser.add_argument(
        "--cross-check",
        metavar="MODEL",
        default=None,
        help=(
            "交叉校对: 主稿完成后用另一模型(如 small)重转同一条音频,"
            " diff 两稿生成分歧清单 <转录稿>.crosscheck.md, 人工只需复核清单位置"
        ),
    )
    transcribe_parser.add_argument(
        "--hf-token",
        help="Hugging Face Token（说话人分离需要）",
    )
    transcribe_parser.add_argument(
        "--diarization",
        action="store_true",
        help="启用说话人分离（需要 WhisperX + HF Token）",
    )
    transcribe_parser.add_argument(
        "--wechat-cookies",
        help=("微信公众号 cookies（key=value 形式，可用逗号分隔多个）。 用于绕过登录墙文章。"),
    )
    transcribe_parser.add_argument(
        "--wechat-cookie-file",
        type=Path,
        help=("微信公众号 cookies 文件路径。Netscape / JSON / key=value 格式均支持。"),
    )

    # 批量命令
    batch_parser = subparsers.add_parser(
        "batch",
        parents=[_common_transcribe_opts],
        help="批量处理多个输入",
    )
    batch_parser.add_argument(
        "inputs",
        nargs="*",
        help="输入源列表",
    )
    batch_parser.add_argument(
        "--file",
        "-f",
        type=Path,
        help="从文件读取输入列表（每行一个）",
    )
    batch_parser.add_argument(
        "--hf-token",
        help="Hugging Face Token",
    )
    batch_parser.add_argument(
        "--diarization",
        action="store_true",
        help="启用说话人分离",
    )
    batch_parser.add_argument(
        "--wechat-cookies",
        help="微信公众号 cookies（key=value 形式，可用逗号分隔多个）",
    )
    batch_parser.add_argument(
        "--wechat-cookie-file",
        type=Path,
        help="微信公众号 cookies 文件路径（Netscape / JSON / key=value）",
    )

    return parser


def _parse_wechat_cookie_string(raw: Optional[str]) -> dict:
    """解析 CLI 形式的 cookies（``skey=abc,uin=12345``）为字典。"""
    cookies: dict = {}
    if not raw:
        return cookies
    for kv in raw.split(","):
        kv = kv.strip()
        if "=" in kv:
            k, v = kv.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def _load_json_config(cli_config) -> dict:
    """读取 ``--config`` 指向的 JSON 配置文件; 文件不可用时直接退出。

    v3.4.0: 优先级「CLI 显式参数 > 配置文件 > 内置默认」。公共选项
    ``default=argparse.SUPPRESS``, 因此 getattr 取不到即「CLI 未显式
    指定」, 可以安全地用配置文件值回填。
    """
    if not cli_config:
        return {}
    import json as _json

    cfg_path = Path(cli_config).expanduser()
    try:
        file_cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(t("CLI_CFG_MISSING", path=cfg_path))
        sys.exit(1)
    except ValueError as exc:
        print(t("CLI_CFG_BAD_JSON", path=cfg_path, exc=exc))
        sys.exit(1)
    if not isinstance(file_cfg, dict):
        print(t("CLI_CFG_NOT_DICT", path=cfg_path))
        sys.exit(1)
    return file_cfg


def _settings_from_args(args, file_cfg: dict) -> Settings:
    """按「CLI 显式参数 > --config JSON > 内置默认」装配 Settings。"""

    def _from_cli_or_cfg(cli_value, cfg_key: str, fallback):
        if cli_value is not None:
            return cli_value
        v = file_cfg.get(cfg_key)
        return fallback if v is None else v

    # audio_only 三态 (2026-11-03): CLI 显式 > 配置文件 > None(交给
    # Settings 的 env/默认解析 — 默认 True, 见 config.py 校准注释)
    _cli_audio = bool(getattr(args, "audio_only", False))
    _file_audio = file_cfg.get("audio_only")
    _audio_only = True if _cli_audio else (bool(_file_audio) if _file_audio is not None else None)

    return Settings(
        workspace_root=_from_cli_or_cfg(args.workspace, "workspace", None) or None,
        cache_dir=_from_cli_or_cfg(getattr(args, "cache_dir", None), "cache_dir", None),
        model=_from_cli_or_cfg(getattr(args, "model", None), "model", None),
        device=_from_cli_or_cfg(getattr(args, "device", None), "device", None),
        # P1-2: None → Settings 内做安装探测(faster-whisper 优先)
        engine=_from_cli_or_cfg(getattr(args, "engine", None), "engine", None),
        language=_from_cli_or_cfg(getattr(args, "language", None), "language", None),
        hf_token=_from_cli_or_cfg(getattr(args, "hf_token", None), "hf_token", None),
        diarization=getattr(args, "diarization", False) or bool(file_cfg.get("diarization", False)),
        timestamps=bool(getattr(args, "timestamps", False))
        or bool(file_cfg.get("timestamps", False)),
        # 三态: CLI 显式 > 配置文件 > None(交给 Settings 的 env/默认解析)
        audio_only=_audio_only,
        cleanup_media=bool(getattr(args, "cleanup_media", False))
        or bool(file_cfg.get("cleanup_media", False)),
        dialogue_track=bool(getattr(args, "dialogue_track", False))
        or bool(file_cfg.get("dialogue_track", False)),
        vocal_separate=bool(getattr(args, "vocal_separate", False))
        or bool(file_cfg.get("vocal_separate", False)),
        allow_model_download=bool(getattr(args, "allow_model_download", False))
        or bool(file_cfg.get("allow_model_download", False)),
        batched=bool(getattr(args, "batched", False)) or bool(file_cfg.get("batched", False)),
        # U1 (2026-12-08): --wait-resources / --wait-timeout — 纯 CLI 旗标
        # (不入配置文件/环境变量, 资源等待是一次性运行决策)
        wait_resources=bool(getattr(args, "wait_resources", False)),
        wait_timeout_s=int(getattr(args, "wait_timeout", None) or 1800),
        zh_simplify=(
            False if bool(getattr(args, "no_zh_simplify", False)) else file_cfg.get("zh_simplify")
        ),
        prompt_theme=_from_cli_or_cfg(getattr(args, "prompt_theme", None), "prompt_theme", None),
        wechat_cookies=_parse_wechat_cookie_string(getattr(args, "wechat_cookies", None)) or None,
        wechat_cookies_file=getattr(args, "wechat_cookie_file", None),
    )


def _execute_transcribe(pipeline: Pipeline, args, settings: Settings, *, events: Any = None) -> int:
    """执行 transcribe 子命令: 转录 → LATEST 指针 → 交叉校对 → 延迟清理。"""
    # v3.4.3: --cross-check 要用同一条音频重转第二遍, 若开了
    # cleanup_media 则先在 Settings 上临时关闭(清理推迟到校对
    # 之后手动补做), 否则交叉校对会拿不到音频。
    cross_check_model = getattr(args, "cross_check", None)
    deferred_cleanup = bool(settings.cleanup_media) and bool(cross_check_model)
    if deferred_cleanup:
        settings.cleanup_media = False
    result = pipeline.transcribe(
        args.input,
        output=args.output,
        language=getattr(args, "language", None),
        timestamps=bool(getattr(args, "timestamps", False)),
    )
    from .pipeline_stages import ResultWriteError, validate_transcript_result

    artifact_path = Path(args.output or result.transcript_path)
    try:
        markdown = artifact_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ResultWriteError(str(exc)) from exc
    validate_transcript_result(result, markdown)
    _write_latest_pointer(settings, result, output=args.output)
    _run_cross_check(pipeline, result, cross_check_model)
    if deferred_cleanup:
        from .pipeline_stages import cleanup_after_success

        cleanup_after_success(settings, result.source.url, result.audio_path, result.video_path)
    if events is not None:
        try:
            events.record_finished(
                result="success",
                engine=result.engine,
                model=result.model,
                artifact_exists=artifact_path.is_file(),
                text_nonempty=bool(markdown.strip()),
                metadata_consistent=True,
            )
        except Exception:
            logging.getLogger(__name__).debug("CLI success event failed", exc_info=True)
    _print_next_steps(result)
    return 0


def _execute_batch(pipeline: Pipeline, args) -> int:
    """执行 batch 子命令: AsyncPipeline.run_batch + 逐条结果汇总。

    v3.2.0e: 批量走 :class:`AsyncPipeline`.run_batch — GPU 感知并发 +
    单视频失败隔离(某个失败不影响其他)。失败位置返回 :class:`_FailedResult`。
    """
    inputs = list(args.inputs)
    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            inputs.extend([line.strip() for line in f if line.strip()])
    if not inputs:
        print(t("CLI_NO_INPUTS"))
        sys.exit(1)
    print(t("CLI_BATCH_START", n=len(inputs)))
    ap = AsyncPipeline(pipeline)
    try:
        raw = asyncio.run(
            ap.run_batch(
                inputs,
                language=getattr(args, "language", None),
                timestamps=bool(getattr(args, "timestamps", False)),
            )
        )
    except KeyboardInterrupt:
        print(t("CLI_INTERRUPTED"))
        sys.exit(130)
    results = []
    for i, (src, r) in enumerate(zip(inputs, raw, strict=False), 1):
        print(t("CLI_BATCH_ITEM", i=i, n=len(inputs)))
        if isinstance(r, _FailedResult):
            print(t("CLI_ITEM_FAILED", exc=r.exc))
            results.append((src, False, str(r.exc)))
        else:
            results.append((src, True, r))
    # 总结
    print(f"\n{'=' * 50}")
    print(t("CLI_BATCH_DONE"))
    success = sum(1 for _, ok, _ in results if ok)
    print(t("CLI_BATCH_OK", ok=success, total=len(results)))
    for source, ok, _result in results:
        status = "✅" if ok else "❌"
        print(f"{status} {source}")
    if success < len(results):
        # 有输入失败：以非零退出码暴露，供脚本/CI 判断（此前误返回 0）
        return 1
    return 0


def _device_available(device: str) -> bool:
    if device in {"auto", "cpu"}:
        return True
    try:
        import torch
    except Exception:  # pragma: no cover - torch is optional
        return False
    if device == "cuda":
        return bool(torch.cuda.is_available())
    if device.startswith("cuda:"):
        index = int(device.split(":", 1)[1])
        return bool(torch.cuda.is_available()) and index < torch.cuda.device_count()
    if device == "metal":
        return bool(hasattr(torch.backends, "mps") and torch.backends.mps.is_available())
    if device == "rocm":
        return bool(getattr(torch.version, "hip", None))
    return False


def _engine_install_hint(engine: str) -> str:
    return {
        "whisper": 'pip install "mediascribe[whisper]"',
        "faster-whisper": 'pip install "mediascribe[faster-whisper]"',
        "whisperx": 'pip install "mediascribe[whisperx]"',
        "whisper-cpp": "预置 whisper.cpp 二进制与 GGML 权重（见 docs/engines.md）",
    }.get(engine, "查看 docs/engines.md")


def _print_selection_plan(
    settings: Settings,
    *,
    source_input: str,
    output: Path,
    requested_engine: str,
    requested_model: str,
    requested_device: str,
    effective_device: str,
) -> None:
    print(
        t(
            "CLI_SELECTION_PLAN",
            input=source_input,
            output=str(output),
            requested_engine=requested_engine,
            effective_engine=settings.engine,
            engine_mode="explicit" if requested_engine != "auto" else "auto",
            requested_model=requested_model,
            effective_model=settings.model,
            requested_device=requested_device,
            effective_device=effective_device,
        )
    )


def _run_legacy(argv: Optional[List[str]]) -> int:
    """Original v3.1.0 CLI — ``transcribe`` / ``batch`` subcommands."""
    parser = _build_legacy_parser()
    args = parser.parse_args(argv)

    file_cfg = _load_json_config(getattr(args, "config", None))
    try:
        settings = _settings_from_args(args, file_cfg)
    except EngineUnavailableError as exc:
        print(format_recovery(exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(t("CLI_CONFIG_INVALID", error=str(exc)), file=sys.stderr)
        return 1

    requested_engine = getattr(args, "engine", None) or file_cfg.get("engine") or "auto"
    requested_model = getattr(args, "model", None) or file_cfg.get("model") or "small"
    requested_device = getattr(args, "device", None) or file_cfg.get("device") or "auto"

    if requested_engine != "auto" and not is_engine_available(requested_engine):
        print(format_recovery(EngineUnavailableError()), file=sys.stderr)
        print(_engine_install_hint(requested_engine), file=sys.stderr)
        return 1
    if requested_device != "auto" and not _device_available(requested_device):
        print(
            format_recovery(DeviceUnavailableError(requested_device)),
            file=sys.stderr,
        )
        return 1

    if args.command in ("transcribe", "t"):
        try:
            preflight_source(args.input, settings, getattr(args, "output", None))
        except PreflightError as exc:
            print(format_recovery(exc), file=sys.stderr)
            return 1

    from .events import EventRecorder
    from .pipeline import resolve_device

    cli_events = EventRecorder(surface="cli")
    if settings.engine_notice:
        print(settings.engine_notice, file=sys.stderr)
    if args.command in ("transcribe", "t"):
        try:
            cli_events.record_input(
                input_value=args.input,
                selection_mode="explicit"
                if requested_engine != "auto"
                or getattr(args, "model", None)
                or requested_device != "auto"
                else "auto",
                engine=requested_engine if requested_engine != "auto" else settings.engine,
                model=requested_model,
                device=requested_device,
            )
        except Exception:
            logging.getLogger(__name__).debug("CLI input event failed", exc_info=True)
    try:
        pipeline = Pipeline(settings)
    except ModelNotReadyError as exc:
        if args.command in ("transcribe", "t"):
            try:
                cli_events.record_finished(result="failed", error_code="MODEL_NOT_READY")
            except Exception:
                logging.getLogger(__name__).debug("CLI model terminal event failed", exc_info=True)
        print(format_recovery(exc), file=sys.stderr)
        return 1
    for notice in list(getattr(pipeline, "_resource_notices", [])):
        if notice != settings.engine_notice:
            print(notice, file=sys.stderr)
    _print_selection_plan(
        settings,
        source_input=getattr(args, "input", None) or "batch",
        output=getattr(args, "output", None) or settings.transcripts_dir,
        requested_engine=requested_engine,
        requested_model=requested_model,
        requested_device=requested_device,
        effective_device=resolve_device(settings.device),
    )

    try:
        if args.command in ["transcribe", "t"]:
            return _execute_transcribe(pipeline, args, settings, events=cli_events)
        elif args.command == "batch":
            return _execute_batch(pipeline, args)
    except KeyboardInterrupt:
        try:
            cli_events.record_finished(result="cancelled")
        except Exception:
            logging.getLogger(__name__).debug("CLI cancelled event failed", exc_info=True)
        print(t("CLI_INTERRUPTED"))
        sys.exit(130)
    except Exception as e:
        try:
            from .recovery import recovery_for_exception

            code = recovery_for_exception(e)["code"]
            cli_events.record_finished(
                result="no_speech" if code == "NO_SPEECH" else "failed",
                error_code=code,
            )
        except Exception:
            logging.getLogger(__name__).debug("CLI terminal event failed", exc_info=True)
        print(format_recovery(e), file=sys.stderr)
        logging.getLogger(__name__).exception("transcription failed")
        sys.exit(1)
    return 0


def _force_utf8_stdio() -> None:
    """CLI 输出大量中文 + emoji,而 Windows 经典控制台默认 cp1252/cp936，
    ``--help`` 直接 UnicodeEncodeError 崩溃 — 重配 stdio 为 UTF-8
    （不可编码字符降级替换,绝不因输出崩溃）。测试/管道场景同样受益。

    O3 (2026-12-06 复盘): 同时请求 ``line_buffering=True`` — 后台跑
    transcribe 时 stdout 是块缓冲, 日志长时间为空, 影响实时落盘纪律;
    行缓冲让每行日志即写即刷。
    """
    for stream in (sys.stdout, sys.stderr):
        # TextIO 协议本身没有 reconfigure, 只有真正的 TextIOWrapper 有
        # (pytest 捕获流等则完全没有), 逐流探测而非假设都存在。
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:  # pragma: no cover - 已重配/非常规流
            pass


def _print_quickstart() -> None:
    """无参数调用时打印的快速开始引导（exit 0，不吓退新用户）。"""
    print(t("CLI_QUICKSTART"))


def _run_events(argv: List[str]) -> int:
    """``python -m mediascribe events`` — inspect local-only first-run events."""
    parser = argparse.ArgumentParser(prog="python -m mediascribe events")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    export = sub.add_parser("export")
    export.add_argument("--output", "-o", required=True, type=Path)
    sub.add_parser("clear")
    sub.add_parser("metrics")
    args = parser.parse_args(argv)

    from .events import EventStore

    store = EventStore()
    if args.action == "list":
        rows = store.list_events()
        if not rows:
            print(t("EVENTS_LIST_EMPTY"))
            return 0
        for row in rows:
            print(
                t(
                    "EVENTS_LIST_ITEM",
                    ts=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["ts"])),
                    event=row["event"],
                    surface=row["surface"],
                    properties=json.dumps(row["properties"], ensure_ascii=False, sort_keys=True),
                )
            )
        return 0
    if args.action == "export":
        payload = store.export(args.output)
        print(t("EVENTS_EXPORTED", count=len(store.export_payload()["events"]), path=payload))
        return 0
    if args.action == "metrics":
        from .metrics import calculate_metrics

        print(json.dumps(calculate_metrics(store.list_events(limit=100_000)), indent=2))
        return 0
    count = store.clear()
    print(t("EVENTS_CLEARED", count=count))
    return 0


def _run_cache(argv: List[str]) -> int:
    """Inspect or clear persistent download/chunk caches."""
    parser = argparse.ArgumentParser(prog="python -m mediascribe cache")
    sub = parser.add_subparsers(dest="action", required=True)
    info = sub.add_parser("info")
    info.add_argument("--json", action="store_true")
    info.add_argument("--cache-dir", type=Path)
    clear = sub.add_parser("clear")
    clear.add_argument("--yes", action="store_true")
    clear.add_argument("--cache-dir", type=Path)
    args = parser.parse_args(argv)

    from .cache import clear_persistent_caches, inspect_persistent_caches
    from .pipeline_stages import _download_cache_enabled

    if args.action == "info":
        payload = inspect_persistent_caches(override=args.cache_dir)
        payload["download_cache_enabled"] = _download_cache_enabled()
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(t("CACHE_INFO_ROOT", path=payload["root"]))
            print(
                t(
                    "CACHE_INFO_ENABLED",
                    state="on" if payload["download_cache_enabled"] else "off",
                )
            )
            for kind in ("downloads", "chunks"):
                entry = payload[kind]
                print(
                    t(
                        "CACHE_INFO_ENTRY",
                        kind=kind,
                        status=entry["status"],
                        entries=entry["entries"],
                        bytes=entry["bytes"],
                        wired=entry["wired"],
                    )
                )
        bad = {"invalid", "unsafe", "error"}
        return 1 if any(payload[kind]["status"] in bad for kind in ("downloads", "chunks")) else 0

    if not args.yes:
        print(t("CACHE_CLEAR_CONFIRM_REQUIRED"), file=sys.stderr)
        return 2
    payload = clear_persistent_caches(override=args.cache_dir)
    for kind in ("downloads", "chunks"):
        entry = payload[kind]
        print(
            t(
                "CACHE_CLEAR_ENTRY",
                kind=kind,
                status=entry["status"],
                removed=entry["removed"],
            )
        )
        if entry.get("error"):
            print(entry["error"], file=sys.stderr)
    print(t("CACHE_CLEAR_SUMMARY"))
    bad = {"invalid", "unsafe", "error"}
    return 1 if any(payload[kind]["status"] in bad for kind in ("downloads", "chunks")) else 0


def main(argv: Optional[List[str]] = None) -> int:
    """Dispatch to the right sub-CLI.

    v3.2.0a adds the ``profile`` subcommand while preserving the v3.1.0
    ``transcribe`` / ``batch`` interface.

    v3.2.0b adds the ``learn`` subcommand for ASR auto-learning.

    v3.4.0 adds ``doctor`` (环境自检) and ``archive`` (创作者主页批量,
    实现位于 :mod:`mediascribe.batch_cli`); 无参数调用改为打印快速开始引导并返回 0.

    If ``argv`` is ``None`` we read ``sys.argv[1:]`` (original v3.1.0
    behaviour).  Callers that want to invoke the CLI in-process can
    pass an explicit list (including an empty list) without
    side-effects from the surrounding shell argv.
    """
    _force_utf8_stdio()
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "profile":
        from .profile_cli import main as profile_main

        return profile_main(argv[1:])
    if argv and argv[0] == "learn":
        return _run_learn(argv[1:])
    if argv and argv[0] == "doctor":
        return _run_doctor_cli(argv[1:])
    if argv and argv[0] == "archive":
        return _run_archive(argv[1:])
    if argv and argv[0] == "verify":
        return _run_verify(argv[1:])
    if argv and argv[0] == "clip":
        return _run_clip(argv[1:])
    if argv and argv[0] == "events":
        return _run_events(argv[1:])
    if argv and argv[0] == "cache":
        return _run_cache(argv[1:])
    if not argv or argv[0] in ("-h", "--help"):
        if not argv:
            _print_quickstart()
            return 0
        # ``-h`` / ``--help`` — let argparse print + exit (POSIX).
        return _run_legacy(["--help"])
    if argv[0] == "help":
        print(__doc__)
        return 0
    if argv[0] not in ("transcribe", "t", "batch") and not argv[0].startswith("-"):
        print(t("CLI_UNKNOWN_CMD", cmd=argv[0]), file=sys.stderr)
        print(t("CLI_AVAILABLE_CMDS"), file=sys.stderr)
        return 1
    return _run_legacy(argv)


def _run_clip(argv: List[str]) -> int:
    """``python -m mediascribe clip`` — 从音频切回听片段 (V1, 2026-12-07)。

    W3 回听窗口纪律的工具化: verify 报告时间戳的存疑点一键切 10 秒
    wav 供人工回听（媒体清理前裁决三采样一致碎片）。
    """
    parser = argparse.ArgumentParser(
        prog="python -m mediascribe clip",
        description="从音频切出回听片段 — 审校存疑点裁决工具",
    )
    parser.add_argument("audio", type=Path, help="音频/视频文件路径")
    parser.add_argument(
        "--at",
        dest="at",
        required=True,
        help="起始时间戳（秒 / mm:ss / hh:mm:ss，如 02:35）",
    )
    parser.add_argument("--sec", type=float, default=10.0, help="片段时长秒数（默认 10）")
    parser.add_argument(
        "--out", type=Path, default=None, help="输出 wav 路径（默认 <音频名>_clip_<at>.wav 同目录）"
    )
    args = parser.parse_args(argv)

    audio = Path(args.audio)
    if not audio.is_file():
        print(t("CLIP_AUDIO_MISSING", path=str(audio)), file=sys.stderr)
        return 1

    from .audio_utils import extract_clip, parse_timestamp_arg

    try:
        start = parse_timestamp_arg(args.at)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    out = args.out or audio.parent / f"{audio.stem}_clip_{args.at.replace(':', '')}.wav"

    try:
        result = extract_clip(audio, start, float(args.sec), out)
    except Exception as exc:  # noqa: BLE001 — ffmpeg 失败给友好提示
        print(t("CLIP_CUT_FAILED", reason=str(exc)), file=sys.stderr)
        return 1
    print(t("CLIP_DONE", path=str(result), sec=args.sec, at=args.at))
    return 0


def _run_verify(argv: List[str]) -> int:
    """``python -m mediascribe verify <转录稿.md>`` — 第三采样验证。

    对已交付转录稿的存疑项做第三方重采样裁决: 复用或按 metadata 来源
    URL 重新下载音频 → 无术语注入 + 多档温度独立重采样 → 写时间戳
    采样稿 third-sample-*.md → 逐条分歧给出近似证据写 *.verify.md。
    音频保留在盘, 由调用方在审校完成后自行清理。
    """
    parser = argparse.ArgumentParser(
        prog="python -m mediascribe verify",
        description=(
            "第三采样验证 — 重转同一条音频, 对 crosscheck 实词分歧逐条"
            "给出第三方证据(审校存疑项复核)"
        ),
    )
    parser.add_argument("transcript", type=Path, help="转录稿 .md 路径(raw 或审校稿)")
    parser.add_argument(
        "--model",
        "-m",
        default="large-v3",
        help="第三采样模型(默认 large-v3; 建议与主稿/对照稿不同的解码路径)",
    )
    parser.add_argument(
        "--device",
        "-d",
        choices=["auto", "cuda", "cpu"],
        default="auto",
        help="运行设备(默认 auto)",
    )
    parser.add_argument("--language", "-l", default="zh", help="语言代码(默认 zh)")
    parser.add_argument(
        "--workspace",
        "-w",
        type=Path,
        help="工作目录(默认: ./output 或 MEDIASCRIBE_WORKSPACE)",
    )
    parser.add_argument(
        "--allow-model-download",
        action="store_true",
        help="Allow downloading missing verification model weights (default: off)",
    )
    args = parser.parse_args(argv)

    from .config import Settings
    from .pipeline import resolve_device
    from .verify import run_verify

    settings = Settings()
    settings.allow_model_download = args.allow_model_download
    if args.workspace:
        settings.workspace_root = args.workspace
    device = resolve_device(args.device)
    try:
        run_verify(
            args.transcript,
            settings,
            model=args.model,
            device=device,
            language=args.language,
        )
        return 0
    except Exception as e:
        print(t("CLI_VERIFY_FAILED", etype=type(e).__name__, e=e), file=sys.stderr)
        return 1


def _run_doctor_cli(argv: List[str]) -> int:
    """``python -m mediascribe doctor`` — 环境自检。"""
    parser = argparse.ArgumentParser(
        prog="python -m mediascribe doctor",
        description="环境自检 — ffmpeg / GPU / 转录引擎 / 模型缓存 / cookies",
    )
    parser.add_argument(
        "--workspace",
        "-w",
        type=Path,
        help="工作目录（默认: ./output 或 MEDIASCRIBE_WORKSPACE）",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help=t("CLI_HELP_OFFLINE"),
    )
    args = parser.parse_args(argv)
    from .doctor import run_doctor

    return run_doctor(workspace=args.workspace, offline=args.offline)


def _run_archive(argv: List[str]) -> int:
    """``python -m mediascribe archive`` — 创作者主页批量转录。

    复用 :mod:`mediascribe.batch_cli` 的完整流程
    （浏览器抓取 / 断点续传 / 汇总报告）。
    """
    parser = argparse.ArgumentParser(
        prog="python -m mediascribe archive",
        description="批量转录创作者主页视频（抖音 / B站等）",
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="store_true")
    pre_args, _ = parser.parse_known_args(argv)
    if pre_args.help:
        print(__doc__)
        print(t("CLI_ARCHIVE_USAGE"))
        return 0
    try:
        from mediascribe.batch_cli import main as batch_main
    except Exception as exc:  # pragma: no cover - 依赖缺失等
        print(t("CLI_ARCHIVE_LOAD_FAIL", exc=exc), file=sys.stderr)
        return 1
    return batch_main(list(argv))


def _run_learn(argv: List[str]) -> int:
    """``python -m mediascribe learn`` — ASR 术语自动学习。"""
    parser = argparse.ArgumentParser(
        prog="python -m mediascribe learn",
        description="ASR 术语自动学习 — 对比正确文本与转录,累积术语映射",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    # learn compare
    cmp = sub.add_parser("compare", help="对比正确文本与转录,提取错误映射")
    cmp.add_argument("--reference", "-r", required=True, help="正确文本 (人工校对)")
    cmp.add_argument("--transcript", "-t", required=True, help="ASR 转录文本")

    # learn edit (推荐)
    edit = sub.add_parser("edit", help="从用户编辑前后文本中学习 (推荐)")
    edit.add_argument("--original", "-o", required=True, help="ASR 原始转录文本")
    edit.add_argument("--corrected", "-c", required=True, help="用户校对后的文本")
    edit.add_argument(
        "--conservative",
        action="store_true",
        help=(
            "U3 保守闸: 仅 right 命中库内已知词表(含题材专名)的候选自动入库,"
            "其余写入待审清单(--pending-out), 人工拍板后再收 — 防语境级"
            "修正被语义脑补入库(10-08 复盘教训)。审校工作流推荐开启。"
        ),
    )
    edit.add_argument(
        "--pending-out",
        type=Path,
        default=None,
        help="待审候选清单输出路径(markdown; 与 --conservative 同用)",
    )

    # learn save
    save = sub.add_parser("save", help="手动保存术语映射")
    save.add_argument("--wrong", "-w", required=True, help="错误词")
    save.add_argument("--right", "-r", required=True, help="正确词")

    # learn list
    sub.add_parser("list", help="列出所有术语 (含待确认)")

    # learn confirm
    confirm = sub.add_parser("confirm", help="确认一条待定术语")
    confirm.add_argument("--wrong", "-w", required=True, help="错误词")
    confirm.add_argument("--right", "-r", required=True, help="正确词")

    # learn remove
    remove = sub.add_parser("remove", help="删除一条术语")
    remove.add_argument("--wrong", "-w", required=True, help="错误词")
    remove.add_argument("--right", "-r", required=True, help="正确词")

    # learn export
    exp = sub.add_parser("export", help="导出术语库到 JSON 文件")
    exp.add_argument("--output", "-o", required=True, type=Path, help="输出文件路径")

    # learn import
    imp = sub.add_parser("import", help="从 JSON 文件导入术语库")
    imp.add_argument("--input", "-i", required=True, type=Path, help="输入文件路径")
    imp.add_argument("--no-merge", action="store_true", help="覆盖而非合并")

    # learn clear
    sub.add_parser("clear", help="清空学习记录")

    # learn audit
    sub.add_parser("audit", help="术语库卫生自检 (冲突/互反/链式/变体重复/无效对)")

    args = parser.parse_args(argv)

    from .learn import (
        _load_db,  # type: ignore[attr-defined]
        audit_terms,
        clear_learned_terms,
        compare,
        confirm_term,
        export_terms,
        import_terms,
        learn,
        learn_from_edit,
        remove_term,
    )

    if args.action == "compare":
        corrections = compare(args.reference, args.transcript)
        if not corrections:
            print(t("LEARN_NO_MAPPINGS"))
            return 0
        print(t("LEARN_FOUND_MAPPINGS", n=len(corrections)))
        for wrong, right, ctx in corrections:
            print(t("LEARN_MAPPING_LINE", wrong=wrong, right=right, ctx=ctx))
        db = learn(corrections)
        stats = db.stats()
        print(t("LEARN_SAVED_STATS", total=stats["total"], active=stats["active"]))
        return 0

    if args.action == "edit":
        if getattr(args, "conservative", False):
            from .learn import learn_from_edit_triaged, write_pending_review_md

            db, report = learn_from_edit_triaged(args.original, args.corrected)
            print(
                t(
                    "LEARN_TRIAGED_RESULT",
                    accepted=len(report.accepted),
                    pending=len(report.pending),
                )
            )
            if report.pending and getattr(args, "pending_out", None):
                out = write_pending_review_md(report.pending, args.pending_out, source="learn-edit")
                print(t("LEARN_PENDING_WRITTEN", path=out))
            return 0
        db = learn_from_edit(args.original, args.corrected)
        stats = db.stats()
        if stats["total"] == 0:
            print(t("LEARN_NO_MAPPINGS_SIMILAR"))
            return 0
        print(
            t(
                "LEARN_EDIT_RESULT",
                total=stats["total"],
                active=stats["active"],
                pending=stats["pending"],
            )
        )
        return 0

    if args.action == "save":
        db = learn([(args.wrong, args.right)])
        stats = db.stats()
        print(t("LEARN_SAVED_PAIR", wrong=args.wrong, right=args.right))
        print(t("LEARN_STATS", total=stats["total"], active=stats["active"]))
        return 0

    if args.action == "list":
        db = _load_db()
        stats = db.stats()
        if stats["total"] == 0:
            print(t("LEARN_EMPTY"))
            return 0
        print(
            t(
                "LEARN_LIST_HEADER",
                total=stats["total"],
                confirmed=stats["confirmed"],
                pending=stats["pending"],
                active=stats["active"],
            )
        )
        print()
        for c in db.terms.values():
            status = "✓" if c.should_apply() else "…"
            print(
                t(
                    "LEARN_TERM_LINE",
                    status=status,
                    wrong=c.wrong,
                    right=c.right,
                    count=c.count,
                    pct=c.confidence,
                )
            )
            if c.contexts:
                print(t("LEARN_TERM_CONTEXT", ctx=c.contexts[0]))
        return 0

    if args.action == "confirm":
        if confirm_term(args.wrong, args.right):
            print(t("LEARN_CONFIRMED", wrong=args.wrong, right=args.right))
        else:
            print(t("LEARN_NOT_FOUND", wrong=args.wrong, right=args.right))
            return 1
        return 0

    if args.action == "remove":
        if remove_term(args.wrong, args.right):
            print(t("LEARN_REMOVED", wrong=args.wrong, right=args.right))
        else:
            print(t("LEARN_NOT_FOUND", wrong=args.wrong, right=args.right))
            return 1
        return 0

    if args.action == "export":
        export_terms(args.output)
        print(t("LEARN_EXPORTED", path=args.output))
        return 0

    if args.action == "import":
        db = import_terms(args.input, merge=not args.no_merge)
        stats = db.stats()
        print(t("LEARN_IMPORTED", total=stats["total"], active=stats["active"]))
        return 0

    if args.action == "clear":
        clear_learned_terms()
        print(t("LEARN_CLEARED"))
        return 0

    if args.action == "audit":
        findings = audit_terms()
        if not findings:
            print(t("LEARN_AUDIT_CLEAN"))
            return 0
        errors = sum(1 for f in findings if f.severity == "error")
        warnings = len(findings) - errors
        print(t("LEARN_AUDIT_HEADER", errors=errors, warnings=warnings))
        for f in findings:
            print(t("LEARN_AUDIT_FINDING", sev=f.severity, kind=f.kind, detail=f.detail))
        print(t("LEARN_AUDIT_FIX_HINT"))
        return 1 if errors else 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
