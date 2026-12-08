"""AssembleStage — Markdown + metadata 落盘（2026-12-09 自 pipeline_stages.py 机械拆分）。

向后兼容：`mediascribe.pipeline_stages.AssembleStage` 经 PEP 562
`__getattr__` 再导出，既有消费方 import 路径不变。"""

from __future__ import annotations

import inspect
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .cleanup_stage import _atomic_write_text, _build_llm_context, _json_dump
from .i18n import t
from .models import SourceRef, TranscriptResult

# 基类/上下文/异常自 pipeline_stages 导入（本模块不产生反向依赖，
# pipeline_stages 经 PEP 562 __getattr__ 再导出本模块符号，无循环）。
from .pipeline_stages import (
    PipelineContext,
    ResultValidationError,
    ResultWriteError,
    Stage,
)

logger = logging.getLogger(__name__)


class AssembleStage(Stage):
    """写 Markdown + metadata JSON,封装 :class:`TranscriptResult`。

    路径解析与 markdown 段落切分复用 v3.2.0a ``Pipeline`` 内的
    私有方法。``Pipeline`` 通过 :meth:`set_helpers` 注入,避免
    stage 持有整条 Pipeline 引用形成循环。
    """

    name = "assemble"

    def __init__(
        self,
        resolve_output_path: Callable[[str, Optional[Path]], Path],
        resolve_metadata_path: Callable[[Path], Path],
        build_markdown: Callable[..., str],
    ):
        self._resolve_output_path = resolve_output_path
        self._resolve_metadata_path = resolve_metadata_path
        self._build_markdown = build_markdown
        # v3.4.0: 签名探测 — 注入的 build_markdown 带 ``ctx`` 形参或
        # ``**kwargs`` 时才透传 PipelineContext (时间戳/来源),旧的
        # 4 参可调用(测试 lambda *a: ...) 保持不传,契约不破。

        try:
            params = inspect.signature(build_markdown).parameters
            self._accepts_ctx = "ctx" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            self._accepts_ctx = False

    def should_run(self, ctx: PipelineContext) -> bool:
        return bool(ctx.text)

    def run(self, ctx: PipelineContext) -> PipelineContext:
        """编排: 校验 → 文本三连后处理 → 渲染落盘 → 组装结果。

        (2026-11-03 拆分, 原 95 行 run 分为 _validate_inputs /
        _process_text / _render_markdown / _build_metadata 四个私有阶段;
        行为零变化, TestAssembleStage 契约网覆盖。)
        """
        self._validate_inputs(ctx)
        # mypy 类型收窄: _validate_inputs 已用 RuntimeError 保证以下字段
        # 非 None (assert 仅为类型提示, -O 剥掉后 RuntimeError 防线仍在)
        assert ctx.source is not None
        assert ctx.text is not None
        assert ctx.transcription is not None
        assert ctx.audio_path is not None
        base_name = ctx.base_name or ctx.source.display_name

        text, halluc_removed, repeated_pairs, llm_status, llm_model = self._process_text(
            ctx.text, ctx
        )
        ctx.raise_if_cancelled()  # LLM 后处理后(可能阻塞)

        try:
            transcript_path, metadata_path, metadata = self._write_outputs(
                ctx,
                ctx.source,
                ctx.transcription,
                base_name,
                text,
                halluc_removed,
                repeated_pairs,
                llm_status,
                llm_model,
            )
        except OSError as exc:
            raise ResultWriteError(t("RESULT_WRITE_FAILED", reason=str(exc))) from exc

        ctx.transcript_path = transcript_path
        ctx.metadata_path = metadata_path
        ctx.metadata = metadata
        ctx.result = TranscriptResult(
            source=ctx.source,
            engine=metadata["engine"],
            model=str(ctx.transcription.get("model") or ctx.settings.model or ""),
            text=text,
            audio_path=ctx.audio_path,
            transcript_path=transcript_path,
            video_path=ctx.video_path,
            metadata_path=metadata_path,
            metadata=metadata,
            segments=ctx.transcription.get("segments"),
            language=ctx.transcription.get("language"),
            speaker_diarization=ctx.transcription.get("speaker_diarization", False),
            duration_seconds=round(max(0.0, time.monotonic() - ctx.started_at), 3),
        )
        return ctx

    @staticmethod
    def _validate_inputs(ctx: PipelineContext) -> None:
        """跨 stage 边界的关键校验 (P2-11: -O 下 assert 会被剥掉, 改
        RuntimeError — ctx 不完整时会带着 None 一路炸到更深处)。"""
        if ctx.source is None:
            raise RuntimeError("AssembleStage requires ctx.source (run ParseSourceStage first)")
        if ctx.text is None:
            raise RuntimeError("AssembleStage requires ctx.text (run TranscribeStage first)")
        if ctx.transcription is None:
            raise RuntimeError(
                "AssembleStage requires ctx.transcription (run TranscribeStage first)"
            )
        ctx.raise_if_cancelled()  # 落盘前(LLM 后处理可能阻塞)
        # P2-11: TranscribeStage 已保证 audio_path 非空; 校验放在取消检查之后,
        # 取消请求优先于结构校验。
        if ctx.audio_path is None:
            raise RuntimeError("AssembleStage requires ctx.audio_path (run TranscribeStage first)")

    def _process_text(self, text: str, ctx: PipelineContext) -> tuple:
        """文本三连后处理: 术语校正 → 幻觉重复收敛 → LLM 后处理。

        返回 ``(text, halluc_removed, repeated_pairs, llm_status, llm_model)``。
        """
        # v3.2.0b: 自动后处理 (术语校正,含学习术语; U2 题材 contextual)
        text = self._post_process(text, ctx)

        # v3.4.2: 幻觉重复收敛 (ASR 解码循环 >=3 连相同句收敛为 1)
        text, halluc_removed, repeated_pairs = self._collapse_repeats(text)

        # v3.2.0d: LLM 后处理 (专有名词 / 同音字 / 标点 / 分段)
        # 失败时回退到原文,不阻塞 pipeline
        text, llm_status, llm_model = self._llm_post_process(text, ctx)
        return text, halluc_removed, repeated_pairs, llm_status, llm_model

    def _render_markdown(
        self,
        ctx: PipelineContext,
        base_name: str,
        text: str,
        halluc_removed: int,
        llm_status: str,
        llm_model: str,
    ) -> str:
        """构建 markdown 并插入后处理状态 banner。"""
        # v3.4.0: 注入 ctx 供 build_markdown 读 timestamps / source
        # (仅当注入的可调用签名接受时,见 __init__ 签名探测)
        if self._accepts_ctx:
            markdown = self._build_markdown(
                base_name, text, ctx.transcription, ctx.downloaded, ctx=ctx
            )
        else:
            markdown = self._build_markdown(base_name, text, ctx.transcription, ctx.downloaded)
        if not markdown.strip():
            raise ResultValidationError(t("RESULT_INVALID", reason="empty markdown"))
        extra = f"; 幻觉重复收敛 {halluc_removed} 句" if halluc_removed else ""
        return self._inject_status_banner(markdown, llm_status, llm_model, extra_note=extra)

    def _write_outputs(
        self,
        ctx: PipelineContext,
        source: SourceRef,
        transcription: Dict[str, Any],
        base_name: str,
        text: str,
        halluc_removed: int,
        repeated_pairs: list,
        llm_status: str,
        llm_model: str,
    ) -> tuple:
        """渲染 markdown + metadata 并原子落盘, 返回 (transcript, metadata 路径, metadata)。"""
        transcript_path = self._resolve_output_path(base_name, ctx.output)
        metadata_path = self._resolve_metadata_path(transcript_path)
        transcript_path.parent.mkdir(parents=True, exist_ok=True)

        markdown = self._render_markdown(
            ctx, base_name, text, halluc_removed, llm_status, llm_model
        )
        if not markdown.strip():
            raise ResultValidationError(t("RESULT_INVALID", reason="empty markdown"))
        reported_engine = transcription.get("engine")
        if reported_engine and reported_engine != self._transcriber_name(ctx):
            raise ResultValidationError(t("RESULT_INVALID", reason="engine metadata mismatch"))
        # v3.2.0e+: 原子写避免半写污染（markdown 通常 5-200KB）
        _atomic_write_text(transcript_path, markdown, encoding="utf-8")

        metadata = {
            "source": {
                "raw_input": source.raw_input,
                "kind": source.kind,
                "bv": source.bv,
                "url": source.url,
                "path": str(source.path) if source.path else None,
            },
            "engine": self._transcriber_name(ctx),
            "model": transcription.get("model"),
            "audio_path": str(ctx.audio_path) if ctx.audio_path else None,
            "video_path": str(ctx.video_path) if ctx.video_path else None,
            "download_metadata": ctx.downloaded.metadata if ctx.downloaded else None,
            "language": transcription.get("language"),
            "speaker_diarization": transcription.get("speaker_diarization", False),
            # U1 (2026-12-06): 解析后的题材落盘 — cross_check 读同一值
            # 拼对照稿 prompt, 保证主稿/对照稿题材同源(不产生伪分歧)
            "prompt_theme": ctx.prompt_theme,
            # ② L2 (2026-12-07): 多题材列表落盘（内容匹配可命中多个词表）
            "prompt_themes": list(ctx.prompt_themes),
            # 路径一 (2026-12-07): 内容证据词目落盘 — cross_check 同源注入
            "vocab_nouns": list(ctx.vocab_nouns),
            # 路径二 (2026-12-07): 语音纠错替换审计轨迹
            "phonetic_fixes": ctx.phonetic_fixes,
            "llm_post_process": {
                "status": llm_status,
                "model": llm_model,
            },
            "hallucination_repeats_removed": halluc_removed,
            "repeated_pairs_suspect": repeated_pairs[:10],
            # 资源守卫的降档/过载说明 —— 让用户知道「这次为什么用了小模型」
            "resource_notices": list(ctx.resource_notices),
            "resource_degrade_reasons": list(ctx.resource_degrade_reasons),
            "selection_requested": {
                "engine": ctx.settings.requested_engine,
                "model": ctx.settings.requested_model,
                "device": ctx.settings.requested_device,
            },
            "selection_effective": {
                "engine": ctx.engine_name or ctx.settings.engine,
                "model": transcription.get("model") or ctx.settings.model,
                "device": ctx.settings.device,
            },
            "generated_at": datetime.now().isoformat(),
        }
        _atomic_write_text(metadata_path, _json_dump(metadata), encoding="utf-8")

        return transcript_path, metadata_path, metadata

    @staticmethod
    def _transcriber_name(ctx: PipelineContext) -> str:
        # P2-12: engine_name 已在 PipelineContext 显式声明,直接读。
        return ctx.engine_name or "unknown"

    @staticmethod
    def _post_process(text: str, ctx: PipelineContext) -> str:
        """自动术语校正 (含学习术语; U2/② L2: 题材内 contextual 条目按
        解析题材列表生效)。"""
        try:
            from .post_process import post_process_transcript

            themes = list(getattr(ctx, "prompt_themes", None) or [])
            if not themes and ctx.prompt_theme:
                themes = [ctx.prompt_theme]
            text = post_process_transcript(text, themes=themes)
        except Exception:
            return text
        # 路径二 (2026-12-07): 语音键门控纠错——题材命中作用域内默认启用
        # （红线结构性成立: 无题材=无词表=零操作; 两场实录评估 precision 1.00,
        # 详见 output/reports/2026-12-07-guofu-verification-retro.md 附记）。
        # 提议随 metadata 落盘供审计。
        if themes:
            try:
                from .learn import theme_vocab_nouns
                from .phonetic_correct import phonetic_correct

                vocab = theme_vocab_nouns(themes)
                corrected, fixes = phonetic_correct(text, vocab)
                if fixes:
                    text = corrected
                    ctx.phonetic_fixes = [[f.start, f.old, f.new, f.term] for f in fixes]
                    logger.warning(
                        "语音键纠错: %d 处替换（题材 %s）— 审校注意核对",
                        len(fixes),
                        ",".join(themes),
                    )
            except Exception:  # noqa: BLE001 — 纠错失败不阻塞交付
                logger.debug("phonetic correction failed", exc_info=True)
        return text

    @staticmethod
    def _collapse_repeats(text: str) -> tuple:
        """幻觉重复收敛: >=3 连相同句收敛为 1。

        返回 ``(新文本, 删除句数, 2 连可疑列表)`` — 2 连不足自动收敛
        阈值(v3.4.3, 2026-10-02 复盘: 连续三集出现 2 连 ASR 伪影全靠
        审校手工发现), 这里只告警不修改, 供审校重点定位; metadata
        同步记录 ``repeated_pairs_suspect``。
        """
        if not text:
            return text, 0, []
        try:
            from .post_process import (
                collapse_hallucination_repeats,
                detect_repeated_pairs_detailed,
            )

            new_text, removed = collapse_hallucination_repeats(text)
            if removed:
                logger.warning("幻觉重复收敛: 删除 %d 句解码循环", removed)
            pairs = detect_repeated_pairs_detailed(new_text)
            if pairs:
                echo_n = sum(1 for p in pairs if p["kind"] == "echo")
                logger.warning(
                    "检测到 %d 处 2 连重复(未自动合并, 审校注意): 疑似应答式口语 %d 处、疑似伪影 %d 处 — %s",
                    len(pairs),
                    echo_n,
                    len(pairs) - echo_n,
                    "、".join(f"「{p['text'][:24]}」({p['kind']})" for p in pairs[:5]),
                )
            return new_text, removed, pairs
        except Exception:
            return text, 0, []

    @staticmethod
    def _llm_post_process(text: str, ctx: PipelineContext) -> tuple[str, str, str]:
        """LLM 后处理 (专有名词 / 同音字 / 标点 / 分段)。

        Returns
        -------
        (text, status, model) : tuple
            - text: 处理后文本 (失败回退原文)
            - status: ``llm-reviewed`` / ``llm-failed`` / ``llm-disabled`` /
              ``llm-skipped``
            - model: 使用的模型名 (未启用时为空字符串)
        """
        try:
            from .llm_post_process import LLMPostProcessor
        except ImportError:
            return text, "llm-disabled", ""
        try:
            processor = LLMPostProcessor.from_settings(ctx.settings)
            if processor is None:
                return text, "llm-disabled", ""
            processed, status = processor.post_process(
                text,
                context=_build_llm_context(ctx),
            )
            return processed, status, processor.model
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning("LLM post-process pipeline stage failed: %r", exc)
            return text, "llm-failed", ""

    @staticmethod
    def _inject_status_banner(markdown: str, status: str, model: str, extra_note: str = "") -> str:
        """在 markdown 头部插入后处理状态 HTML 注释。

        Banner 形如::

            <!-- post-process: llm-reviewed (model=deepseek-chat) -->

        ``extra_note`` 非空时追加进注释括号内(如 "; 幻觉重复收敛 3 句")。
        原有 markdown 内容保持不变。
        """
        try:
            from .llm_post_process import build_status_banner

            banner = build_status_banner(status, model)
        except Exception:
            banner = f"<!-- post-process: {status} -->"
        if extra_note and banner.rstrip().endswith("-->"):
            banner = banner.rstrip()[: -len("-->")].rstrip() + extra_note + " -->"
        return f"{banner}\n\n{markdown}"
