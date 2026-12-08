"""O7 (2026-12-06, 用户已拍板): 题材化 initial_prompt 最小实现。

封神/哪吒题材专名(李艮/九湾河/文殊广法天尊…)以 ``prompt_only`` 术语
入库, 只在 ``--prompt-theme`` 命中题材时注入 initial_prompt:

- ``prompt_only`` 条目**不参与** post_process 替换(prompt 注入防错
  足够, 且专名没有稳定的 ASR 错误写法, 全局替换有误伤风险 —
  同集实录的「李根→李艮」就是反例);
- theme 不匹配时不注入, 不挤占其他题材的注入名额(recency 优先
  + 40 条上限, 见 ``learn.get_prompt_terms``);
- 旧版 JSON(无 theme/prompt_only 字段)必须照常加载(向后兼容)。
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mediascribe.learn  # noqa: F401 -- 确保子模块已加载进 sys.modules
from mediascribe.config import Settings
from mediascribe.cross_check import _build_prompt
from mediascribe.learn import (
    THEME_KEYWORDS,
    Correction,
    LearnedTermsDB,
    _load_db,
    _save_db,
    get_learned_terms,
    get_prompt_terms,
)
from mediascribe.pipeline_stages import TranscribeStage

# 包 __init__ 把 learn 函数重导出到包属性上(遮蔽同名子模块),
# monkeypatch 目标必须取 sys.modules 里真正的模块对象
learn_module = sys.modules["mediascribe.learn"]


# ---------------------------------------------------------------------------
# learn 层: prompt_only 条目的注入/替换隔离 + 向后兼容
# ---------------------------------------------------------------------------


def _seed_store(tmp_path: Path) -> Path:
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    regular = Correction(wrong="马元", right="马原", count=1, confirmed=True)
    db.terms[db._key("马元", "马原")] = regular
    prompt_only = Correction(
        wrong="", right="李艮", count=1, confirmed=True, prompt_only=True, theme="fengshen"
    )
    db.terms[db._key("", "李艮")] = prompt_only
    _save_db(db, store)
    return store


def test_prompt_only_not_in_replacement_map(tmp_path):
    store = _seed_store(tmp_path)
    assert get_learned_terms(path=store) == {"马元": "马原"}


def test_prompt_only_injected_only_with_matching_theme(tmp_path):
    store = _seed_store(tmp_path)
    assert "李艮" in get_prompt_terms(path=store, theme="fengshen")
    assert "李艮" not in get_prompt_terms(path=store)
    assert "李艮" not in get_prompt_terms(path=store, theme="kaoyan")
    # 普通条目不受 theme 过滤影响
    assert "马原" in get_prompt_terms(path=store, theme="kaoyan")


# ---------------------------------------------------------------------------
# U2 (2026-12-06): 题材内 contextual 替换 — 非 prompt_only 条目带 theme
# 时, 仅在题材命中时替换(解决「李根→李艮」类错误写法是真实人名、
# 不能全局替换的专名兜底); themeless 条目保持全局替换。
# ---------------------------------------------------------------------------


def test_contextual_entry_replaces_only_with_matching_theme(tmp_path):
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    global_term = Correction(wrong="马元", right="马原", count=1, confirmed=True)
    db.terms[db._key("马元", "马原")] = global_term
    contextual = Correction(wrong="李根", right="李艮", count=1, confirmed=True, theme="fengshen")
    db.terms[db._key("李根", "李艮")] = contextual
    _save_db(db, store)

    # 题材命中 → 全局条目 + contextual 条目都生效
    assert get_learned_terms(path=store, theme="fengshen") == {"马元": "马原", "李根": "李艮"}
    # 题材不命中 → 只有全局条目生效(contextual 条目绝不误伤其他题材)
    assert get_learned_terms(path=store) == {"马元": "马原"}
    assert get_learned_terms(path=store, theme="kaoyan") == {"马元": "马原"}


def test_post_process_theme_filters_contextual_terms(tmp_path, monkeypatch):
    """post_process_transcript 按 theme 过滤 contextual 条目。"""
    from mediascribe import post_process as pp_module

    monkeypatch.setattr(
        learn_module,
        "get_learned_terms",
        lambda path=None, theme=None, themes=None: (
            {"李根": "李艮"} if theme == "fengshen" or themes == ["fengshen"] else {}
        ),
    )
    text = "巡海夜叉李根来了"
    assert pp_module.post_process_transcript(text, merge_env=False, theme="fengshen") == (
        "巡海夜叉李艮来了"
    )
    assert pp_module.post_process_transcript(text, merge_env=False) == text


def test_seed_contextual_terms_wellformed():
    mod = _load_seed_module()
    contextual = getattr(mod, "CONTEXTUAL_TERMS", None)
    assert contextual, "seed 脚本应定义 CONTEXTUAL_TERMS"
    for theme, pairs in contextual.items():
        assert theme in THEME_KEYWORDS, f"未知题材: {theme}"
        assert pairs, f"题材 {theme} contextual 词表为空"
        for wrong, right in pairs:
            assert wrong and right and wrong != right, f"非法对: {(wrong, right)}"
    # 本次拍板: 李根→李艮 必须以 contextual 形态入库(而非全局)
    assert ("李根", "李艮") in contextual.get("fengshen", [])


def test_old_json_without_new_fields_loads(tmp_path):
    store = tmp_path / "terms.json"
    store.write_text(
        json.dumps(
            {
                "version": 2,
                "terms": {
                    "k": {
                        "wrong": "获取病",
                        "right": "霍去病",
                        "count": 1,
                        "confirmed": True,
                        "contexts": [],
                        "source": "",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db = _load_db(store)
    assert db.get_active_terms() == {"获取病": "霍去病"}


def test_audit_ignores_prompt_only_entries(tmp_path):
    """prompt_only 共享 wrong="" 约定, 不得触发 conflict 误报(O7)。"""
    from mediascribe.learn import audit_terms

    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    for term in ("李艮", "敖丙", "九湾河"):
        c = Correction(
            wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme="fengshen"
        )
        db.terms[db._key("", term)] = c
    _save_db(db, store)
    assert audit_terms(store) == []


def test_theme_keywords_include_fengshen():
    # 题材关键字表是自动检测的地基; fengshen 是第一个题材
    assert "fengshen" in THEME_KEYWORDS
    kw = THEME_KEYWORDS["fengshen"]
    assert any("哪吒" in k or "封神" in k for k in kw)


def test_detect_theme_from_title():
    """U1: 标题自动选题材 — 命中返回题材名, 未命中返回 None。"""
    detect_theme = learn_module.detect_theme
    assert detect_theme("采访夜叉李艮：你这么丑，活该被哪吒打死") == "fengshen"
    assert detect_theme("哪吒闹海里的敖丙", None) == "fengshen"
    assert detect_theme(None, "https://www.douyin.com/video/123") is None
    assert detect_theme("今天聊聊高考作文", "https://v.douyin.com/x/") is None
    # 关键字应避免过宽单字: "敖"不能独立成键(敖德萨误命中)
    assert "敖" not in THEME_KEYWORDS["fengshen"]


def test_detect_theme_keywords_not_single_char():
    # 每个题材的关键字均为多字词或强专名, 不会在日常标题里误命中
    for theme, kws in THEME_KEYWORDS.items():
        for k in kws:
            assert len(k) >= 2, f"{theme} 关键字过宽: {k}"


# ---------------------------------------------------------------------------
# 管线/交叉校对链路: theme 透传
# ---------------------------------------------------------------------------


def test_auto_prompt_for_source_passes_theme(monkeypatch):
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        captured["theme"] = theme
        captured["themes_kwarg"] = themes
        if theme == "fengshen":
            return "视频中可能涉及以下专有名词：李艮"
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    source = SimpleNamespace(kind="douyin")
    out = TranscribeStage.auto_prompt_for_source(source, theme="fengshen")
    assert captured["theme"] == "fengshen"
    assert "李艮" in out
    TranscribeStage.auto_prompt_for_source(source)
    assert captured["theme"] is None


def test_auto_prompt_uses_settings_prompt_theme(monkeypatch):
    """TranscribeStage.run 的实际路径(_auto_prompt)从 settings 取题材。"""
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        captured["themes"] = themes
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    settings = Settings(prompt_theme="fengshen")
    ctx = SimpleNamespace(settings=settings, source=SimpleNamespace(kind="douyin"))
    TranscribeStage._auto_prompt(ctx)
    # 手动值兜底为单元素列表（L2 多题材统一走列表口径）
    assert captured["themes"] == ["fengshen"]


def test_auto_prompt_empty_terms_drops_template(monkeypatch):
    """空词条库时不用领域模板（2026-12-08 郭芙集实证）。

    裸 26 字符教育模板在该类 AIGC 音频上确定性塌缩「明镜与点点」幻觉
    循环（6/6 实测），模板+短引导句同样塌缩；纯 zh 引导句正常且 CER
    全场最优（0.0688）。词条缺席 → 返回 None，由引擎层
    simplified_initial_prompt 填 SIMPLIFIED_ZH_PROMPT（=verify 无注入
    路径，同音频实证存活）。
    """

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    source = SimpleNamespace(kind="douyin")
    assert TranscribeStage.auto_prompt_for_source(source) is None


def test_auto_prompt_with_terms_keeps_template_plus_terms(monkeypatch):
    """词条在场时维持「模板+词条」形态——注入 A/B 实证与 U-WER 基线
    都基于该形态实测，不动它。"""

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        return "视频中可能涉及以下专有名词：李艮"

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    source = SimpleNamespace(kind="douyin")
    out = TranscribeStage.auto_prompt_for_source(source, theme="fengshen")
    assert "高考" in out  # 领域模板仍在
    assert "李艮" in out  # 词条仍在


def test_build_prompt_passes_theme(monkeypatch):
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        captured["theme"] = theme
        captured["themes_kwarg"] = themes
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    _build_prompt("douyin", theme="fengshen")
    assert captured["theme"] == "fengshen"


# ---------------------------------------------------------------------------
# Settings / CLI 接线
# ---------------------------------------------------------------------------


def test_settings_prompt_theme_default_and_explicit(tmp_path):
    assert Settings(workspace_root=tmp_path).prompt_theme is None
    s = Settings(workspace_root=tmp_path, prompt_theme="fengshen")
    assert s.prompt_theme == "fengshen"


def test_cli_parses_prompt_theme():
    from mediascribe.__main__ import _common_transcribe_opts

    args = _common_transcribe_opts.parse_args(["--prompt-theme", "fengshen"])
    assert args.prompt_theme == "fengshen"
    # 未显式传入时不产生属性(SUPPRESS 语义), 配置文件回填得以生效
    args2 = _common_transcribe_opts.parse_args([])
    assert not hasattr(args2, "prompt_theme")


# ---------------------------------------------------------------------------
# seed 脚本: 题材词表数据卫生
# ---------------------------------------------------------------------------


def _load_seed_module():
    script = Path(__file__).resolve().parents[1] / "scripts" / "pipeline" / "seed_learned_terms.py"
    spec = importlib.util.spec_from_file_location("seed_learned_terms_o7", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_seed_prompt_terms_by_theme_wellformed():
    mod = _load_seed_module()
    prompt_terms = getattr(mod, "PROMPT_TERMS_BY_THEME", None)
    assert prompt_terms, "seed 脚本应定义 PROMPT_TERMS_BY_THEME"
    for theme, terms in prompt_terms.items():
        assert theme in THEME_KEYWORDS, f"未知题材: {theme}"
        assert terms, f"题材 {theme} 词表为空"
        seen = set()
        for term in terms:
            assert term and len(term) >= 2, f"词目过短: {term!r}"
            assert term not in seen, f"{theme} 内重复: {term}"
            seen.add(term)


@pytest.mark.parametrize(
    "theme",
    [
        "fengshen",
        "xiyou",
        "antian",
        "baoxiang",
        "shendiao",
        "shediao",
        "yitian",
        "tianlong",
        "xiaoao",
        "luding",
    ],
)
def test_seed_covers_theme_canonical_names(theme):
    mod = _load_seed_module()
    terms = set(mod.PROMPT_TERMS_BY_THEME[theme])
    required_by_theme = {
        "fengshen": ("李艮", "九湾河", "文殊广法天尊", "敖丙", "陈塘关"),
        "xiyou": ("孙悟空", "唐僧", "金箍棒", "花果山", "西天取经"),
        "antian": ("安天大会", "王灵官", "三十六雷将", "三清四御", "九曜"),
        "baoxiang": ("黄袍怪", "奎木狼", "碗子山波月洞", "宝象国"),
        "shendiao": ("郭芙", "芙妹", "耶律齐", "风陵渡口", "襄儿", "柯镇恶"),
        "shediao": ("郭靖", "黄蓉", "江南七怪", "九阴真经", "降龙十八掌"),
        "yitian": ("张无忌", "赵敏", "屠龙刀", "乾坤大挪移", "光明顶"),
        "tianlong": ("乔峰", "段誉", "虚竹", "六脉神剑", "聚贤庄"),
        "xiaoao": ("令狐冲", "东方不败", "任我行", "辟邪剑谱", "独孤九剑"),
        "luding": ("韦小宝", "鳌拜", "陈近南", "天地会", "神龙教"),
    }
    for name in required_by_theme[theme]:
        assert name in terms, f"{theme} 词表缺 {name}"


def test_seed_contextual_terms_wellformed_too():
    """CONTEXTUAL_TERMS 题材须登记 + 对合法（郭芙场回填）。"""
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "pipeline" / "seed_learned_terms.py"
    spec = importlib.util.spec_from_file_location("seed_learned_terms_ctx", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    contextual = getattr(mod, "CONTEXTUAL_TERMS", {})
    assert "shendiao" in contextual
    for theme, pairs in contextual.items():
        assert theme in THEME_KEYWORDS, f"未知题材: {theme}"
        for wrong, right in pairs:
            assert wrong and right and wrong != right


# ---------------------------------------------------------------------------
# U4 (2026-12-06): 题材词显式队首 — theme 命中时 prompt_only 专名优先于
# recency(题材是当前转录的最强信号), 合并上限 40 不变。
# ---------------------------------------------------------------------------


def test_prompt_terms_themed_first_then_recency(tmp_path):
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    # 插入序: 旧普通词 → 题材词 → 最新普通词 (recency 反转后最新普通词居首)
    db.terms[db._key("旧错", "旧词")] = Correction(
        wrong="旧错", right="旧词", count=1, confirmed=True
    )
    db.terms[db._key("", "李艮")] = Correction(
        wrong="", right="李艮", count=1, confirmed=True, prompt_only=True, theme="fengshen"
    )
    db.terms[db._key("新错", "新词")] = Correction(
        wrong="新错", right="新词", count=1, confirmed=True
    )
    _save_db(db, store)

    themed_prompt = get_prompt_terms(path=store, theme="fengshen")
    pos_ligen = themed_prompt.index("李艮")
    pos_new = themed_prompt.index("新词")
    pos_old = themed_prompt.index("旧词")
    # 题材词为最高优先 → 排术语串**末尾**（近音频, 抗 224-token 截断）;
    # 普通词 recency 在前
    assert pos_old < pos_new < pos_ligen

    # 无题材: 题材词不出现, 纯 recency（普通词低优先在前, 新词高优先在后）
    plain = get_prompt_terms(path=store)
    assert "李艮" not in plain
    assert plain.index("旧词") < plain.index("新词")


def test_prompt_terms_themed_last_under_budget(tmp_path):
    """预算管理: 默认 90 字符≈90 token, 术语按优先级贪心填充, 超预算整词
    放弃——高优先（题材专名）保留在末尾。"""
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    long_name = "很长很长很长很长很长很长的普通词目"
    db.terms[db._key("错甲", long_name)] = Correction(
        wrong="错甲", right=long_name, count=1, confirmed=True
    )
    db.terms[db._key("", "李艮")] = Correction(
        wrong="", right="李艮", count=1, confirmed=True, prompt_only=True, theme="fengshen"
    )
    _save_db(db, store)
    prompt = get_prompt_terms(path=store, theme="fengshen")  # 默认预算 90: 两词都装下
    body = prompt.split("：", 1)[1]
    rights = [t for t in body.split("、") if t]
    # 高优先题材词排**末尾**; 低优先长普通词在前
    assert rights == [long_name, "李艮"]
    # 预算收紧到 5 字符: 长普通词放弃, 高优先题材词保留
    tight = get_prompt_terms(path=store, theme="fengshen", budget_chars=5)
    tight_body = tight.split("：", 1)[1]
    assert [t for t in tight_body.split("、") if t] == ["李艮"]


def test_prompt_terms_cap_combined_at_40(tmp_path):
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    for i in range(35):
        db.terms[db._key(f"错{i:02d}", f"词{i:02d}")] = Correction(
            wrong=f"错{i:02d}", right=f"词{i:02d}", count=1, confirmed=True
        )
    for name in ("李艮", "敖丙", "九湾河", "陈塘关", "李靖", "太乙真人", "文殊广法天尊"):
        db.terms[db._key("", name)] = Correction(
            wrong="", right=name, count=1, confirmed=True, prompt_only=True, theme="fengshen"
        )
    _save_db(db, store)
    # 预算放宽到 400 字符: 显式 400 被钳制到硬顶(PROMPT_TERM_BUDGET_MAX_CHARS,
    # 2026-12-08 U4 起 180)。7 条题材词(共 22 字符+6 分隔) + 35 条普通词
    # (3 字符+1 分隔) = 167 字符 ≤ 硬顶 → 42 条全数入选。
    prompt = get_prompt_terms(path=store, theme="fengshen", budget_chars=400)
    body = prompt.split("：", 1)[1]
    rights = [t for t in body.split("、") if t]
    assert len(rights) == 42  # 硬顶内全数入选(题材 7 + 普通 35)
    # 低优先普通词在前, 高优先题材词在后（末尾 7 位）
    assert set(rights[-7:]) == {
        "文殊广法天尊",
        "李靖",
        "陈塘关",
        "九湾河",
        "敖丙",
        "李艮",
        "太乙真人",
    }
    # 默认预算(90 字符): 截断更多, 只保留高优先子集
    tight = get_prompt_terms(path=store, theme="fengshen")
    tight_body = tight.split("：", 1)[1]
    tight_rights = [t for t in tight_body.split("、") if t]
    assert len(tight_rights) < len(rights)
    assert set(tight_rights) <= set(rights)
    assert tight_rights[-1] in {"文殊广法天尊", "李艮", "太乙真人"}  # 最高优先在末尾


# ---------------------------------------------------------------------------
# (2026-12-06 修复) 抖音真实标题链路: web_title → display_title
# ---------------------------------------------------------------------------


def test_display_title_prefers_web_title_over_id_base_name():
    from types import SimpleNamespace as NS

    from mediascribe.markdown_builder import resolve_display_title

    downloaded = NS(metadata={"web_title": "采访唐僧：赶走孙悟空内幕揭秘"})
    assert (
        resolve_display_title("douyin_7707250927119387938", downloaded)
        == "采访唐僧：赶走孙悟空内幕揭秘"
    )
    # 无 web_title 回退 base_name(旧行为)
    assert resolve_display_title("douyin_123", NS(metadata={})) == "douyin_123"


# ---------------------------------------------------------------------------
# W1 (2026-12-06 复盘): web_title 清洗 — 抖音页面标题带 hashtag 段与平台
# 尾巴（「正题 #tag1 #tag2 - 抖音」），整串进成稿 H1 很脏；展示层清洗，
# detect_theme 仍吃原始串保留 hashtag 线索。
# ---------------------------------------------------------------------------


def test_clean_display_title_strips_hashtags_and_platform_tail():
    from mediascribe.markdown_builder import clean_display_title

    noisy = (
        "采访唐僧：赶走孙悟空内幕揭秘，别处听不见 #人文创作焕新计划 "
        "#人文创意挑战赛 #aigc #西游记 #不一样的西游记 - 抖音"
    )
    assert clean_display_title(noisy) == "采访唐僧：赶走孙悟空内幕揭秘，别处听不见"
    # 无 hashtag 只带平台尾巴
    assert clean_display_title("某视频标题 - 抖音") == "某视频标题"
    # 纯净标题原样
    assert clean_display_title("干净的标题") == "干净的标题"


def test_resolve_display_title_cleans_web_title(tmp_path):
    from types import SimpleNamespace as NS

    from mediascribe.markdown_builder import resolve_display_title

    noisy = "采访唐僧：赶走孙悟空内幕揭秘 #西游记 #aigc - 抖音"
    downloaded = NS(metadata={"web_title": noisy})
    assert resolve_display_title("douyin_123", downloaded) == "采访唐僧：赶走孙悟空内幕揭秘"
    # 全 hashtag 清洗后为空 → 回退 base_name
    downloaded2 = NS(metadata={"web_title": "#aigc #西游记 - 抖音"})
    assert resolve_display_title("douyin_123", downloaded2) == "douyin_123"


# ---------------------------------------------------------------------------
# W2 (2026-12-06 复盘): ASR 启动前 RAM fail-fast — 唐僧场实录中守卫在
# ASR 运行中置位取消, 整轮模型加载+解码白算后在检查点被拒; 启动前
# 一次性预检把拒绝提前到烧 GPU 之前。
# ---------------------------------------------------------------------------


def test_check_startup_ram_thresholds(monkeypatch):
    import mediascribe.runtime_guard as rg

    monkeypatch.setattr(rg, "ram_available_mb", lambda: 100)
    assert rg.check_startup_ram() == 100
    monkeypatch.setattr(rg, "ram_available_mb", lambda: 600)
    assert rg.check_startup_ram() is None
    # 熔断线边界: 恰好等于线 → 不算低于
    monkeypatch.setattr(rg, "ram_available_mb", lambda: 512)
    assert rg.check_startup_ram() is None
    # 探测不可用 (None) → fail-open
    monkeypatch.setattr(rg, "ram_available_mb", lambda: None)
    assert rg.check_startup_ram() is None


def _settings_for(tmp_path, **kw):
    from mediascribe.config import Settings

    return Settings(workspace_root=tmp_path, **kw)


def test_transcribe_stage_rejects_startup_when_ram_low(monkeypatch, tmp_path):
    # pipeline_stages 顶层 from-import 已绑定名字, patch 必须打在消费方
    import mediascribe.pipeline_stages as ps_mod
    import mediascribe.runtime_guard as rg
    from mediascribe.pipeline_stages import PipelineContext, TranscribeStage
    from mediascribe.runtime_guard import ResourcePressureError

    # U1 (2026-12-08): stage 现按模型档位地板调 check_startup_ram(abort_mb=...),
    # 桩签名须跟随真实函数演进(*a, **k)
    monkeypatch.setattr(ps_mod, "check_startup_ram", lambda *a, **k: 16)
    settings = _settings_for(tmp_path)
    settings.prompt_theme = None
    ctx = PipelineContext(settings=settings, source_input="x")
    ctx.audio_path = tmp_path / "a.wav"
    ctx.raise_if_cancelled = lambda: None
    with pytest.raises(ResourcePressureError) as exc:
        TranscribeStage(transcriber=None).run(ctx)
    assert "16" in str(exc.value)


def test_transcribe_stage_startup_check_passes_when_ram_ok(monkeypatch, tmp_path):
    """RAM 达标时不拦截, 走原路径(fake transcriber 在后续调用处才需要)。"""
    import mediascribe.pipeline_stages as ps_mod
    import mediascribe.runtime_guard as rg
    from mediascribe.pipeline_stages import PipelineContext, TranscribeStage
    from mediascribe.runtime_guard import ResourcePressureError

    monkeypatch.setattr(ps_mod, "check_startup_ram", lambda *a, **k: None)
    settings = _settings_for(tmp_path)
    ctx = PipelineContext(settings=settings, source_input="x")
    ctx.audio_path = tmp_path / "a.wav"
    ctx.raise_if_cancelled = lambda: None
    ctx.language = None
    # RAM 通过后走到 prompt 构建/账本等后续逻辑 — 用 None transcriber 触发
    # 下一个 AttributeError 即证明未被 RAM 检查拦截
    with pytest.raises(Exception) as exc:
        TranscribeStage(transcriber=None).run(ctx)
    assert not isinstance(exc.value, ResourcePressureError)


# ---------------------------------------------------------------------------
# ② L2 内容匹配试点 (2026-12-07, 用户拍板"按内容匹配选择注入"):
# L1 标题未命中/不确定时, small 模型便宜首转 → 对全库题材词表模糊打分
# （完全匹配 + 拼音子串，n-gram 误听容错）→ 命中题材的专名联合注入。
# ---------------------------------------------------------------------------


def test_detect_themes_returns_all_hits():
    detect_themes = learn_module.detect_themes
    assert detect_themes("郭芙大战金轮法王") == ["shendiao"]
    assert set(detect_themes("郭靖黄蓉的襄阳，杨过的神雕")) == {"shendiao", "shediao"}
    assert detect_themes("跟题材无关的文本") == []


def test_match_themes_by_content(tmp_path):
    match = learn_module.match_themes_by_content
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    for theme, nouns in {
        "shendiao": ("郭芙", "芙妹", "耶律齐", "风陵渡口"),
        "xiyou": ("孙悟空", "唐僧", "金箍棒"),
    }.items():
        for n in nouns:
            db.terms[db._key("", n)] = Correction(
                wrong="", right=n, count=1, confirmed=True, prompt_only=True, theme=theme
            )
    _save_db(db, store)
    # 精确命中 ≥2 → shendiao 入选, xiyou 不入选
    assert match("芙妹昨天骂了耶律齐", path=store) == ["shendiao"]
    # 拼音容错: 首转误听"郭福/福妹"(guofu/fumei 同拼音) 也算命中
    assert match("郭福和福妹都来了", path=store, min_hits=2) == ["shendiao"]
    # 无命中 → 空表(不乱注入)
    assert match("完全无关的内容", path=store) == []


def test_get_prompt_terms_multi_theme_queue(tmp_path):
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    db.terms[db._key("", "郭芙")] = Correction(
        wrong="", right="郭芙", count=1, confirmed=True, prompt_only=True, theme="shendiao"
    )
    db.terms[db._key("", "郭靖")] = Correction(
        wrong="", right="郭靖", count=1, confirmed=True, prompt_only=True, theme="shediao"
    )
    db.terms[db._key("旧错", "旧词")] = Correction(
        wrong="旧错", right="旧词", count=1, confirmed=True
    )
    _save_db(db, store)
    prompt = get_prompt_terms(path=store, themes=["shendiao", "shediao"])
    body = prompt.split("：", 1)[1]
    rights = [t for t in body.split("、") if t]
    # 多词表按 themes 顺序为优先级（shendiao 最高）, 普通词最低; 输出反转
    # ——最高优先排末尾（近音频, 抗 224-token 截断）
    assert rights[-1] == "郭芙"
    assert rights[-2] == "郭靖"
    assert rights[0] == "旧词"


def test_get_active_terms_multi_theme(tmp_path):
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    db.terms[db._key("郭福", "郭芙")] = Correction(
        wrong="郭福", right="郭芙", count=1, confirmed=True, theme="shendiao"
    )
    db.terms[db._key("旧错", "旧词")] = Correction(
        wrong="旧错", right="旧词", count=1, confirmed=True
    )
    _save_db(db, store)
    assert get_learned_terms(path=store, themes=["shendiao"]) == {
        "郭福": "郭芙",
        "旧错": "旧词",
    }
    assert get_learned_terms(path=store, themes=["xiyou"]) == {"旧错": "旧词"}


class TestVocabDetectStage:
    def _ctx(self, tmp_path):
        from mediascribe.pipeline_stages import PipelineContext

        settings = Settings(workspace_root=tmp_path)
        ctx = PipelineContext(settings=settings, source_input="https://v.douyin.com/x/")
        ctx.audio_path = tmp_path / "a.wav"
        ctx.raise_if_cancelled = lambda: None
        ctx.language = None
        ctx.downloaded = None
        return ctx

    def test_should_run_only_when_l1_missed(self, tmp_path):
        from mediascribe.pipeline_stages import VocabDetectStage

        stage = VocabDetectStage(transcriber_factory=lambda: None)
        ctx = self._ctx(tmp_path)
        assert stage.should_run(ctx) is True
        ctx.prompt_themes = ["shendiao"]
        assert stage.should_run(ctx) is False

    def test_run_matches_themes_from_first_pass(self, monkeypatch, tmp_path):
        # 密封: match_vocab 依赖本机 learned_terms.json (CI 没有) → monkeypatch
        from mediascribe.learn import MatchVocabResult
        from mediascribe.pipeline_stages import VocabDetectStage

        monkeypatch.setattr(
            learn_module,
            "match_vocab",
            lambda text, **kw: MatchVocabResult(
                themes=["shendiao"],
                inject_nouns=["郭芙", "芙妹", "耶律齐"],
                record_nouns=[],
                scores={"shendiao": 3},
                noun_themes=dict.fromkeys(("郭芙", "芙妹", "耶律齐"), "shendiao"),
            ),
        )

        class _FakeTranscriber:
            def transcribe(self, audio_path, *, prompt=None, progress=None, language=None, **kw):
                return {
                    "text": "芙妹昨天骂了耶律齐 郭芙很生气",
                    "segments": [{"text": "芙妹昨天骂了耶律齐", "start": 0.0}],
                }

        stage = VocabDetectStage(transcriber_factory=lambda: _FakeTranscriber())
        ctx = self._ctx(tmp_path)
        ctx = stage.run(ctx)
        assert ctx.prompt_themes == ["shendiao"]
        assert ctx.prompt_theme == "shendiao"

    def test_run_fail_open_on_error(self, monkeypatch, tmp_path):
        from mediascribe.pipeline_stages import VocabDetectStage

        def _boom():
            raise RuntimeError("no engine")

        stage = VocabDetectStage(transcriber_factory=_boom)
        ctx = self._ctx(tmp_path)
        ctx = stage.run(ctx)
        assert ctx.prompt_themes == []


def test_auto_prompt_uses_prompt_themes_list(monkeypatch):
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        captured["themes"] = themes
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    ctx = SimpleNamespace(
        settings=Settings(),
        source=SimpleNamespace(kind="douyin"),
        prompt_themes=["shendiao", "shediao"],
    )
    TranscribeStage._auto_prompt(ctx)
    assert captured["themes"] == ["shendiao", "shediao"]


def test_cross_check_theme_list_from_metadata(monkeypatch, tmp_path):
    from mediascribe.cross_check import _build_prompt

    captured = {}

    def fake_get_prompt_terms(path=None, theme=None, themes=None, vocab_nouns=None):
        captured["themes"] = themes
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    _build_prompt("douyin", themes=["shendiao", "shediao"])
    assert captured["themes"] == ["shendiao", "shediao"]


# ---------------------------------------------------------------------------
# 路径一 (2026-12-07, 外部研究输入): 门控 + top-k 检索注入——题材命中后
# 只注入**内容里有证据的词目**（精确/拼音命中，按命中排序，上限 k），
# 未命中词目不进 prompt（宁空勿塞）；prompt 预算不随词表大小摊薄。
# ---------------------------------------------------------------------------


def test_match_vocab_ranks_and_caps(tmp_path):
    match_vocab = learn_module.match_vocab
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    for theme, nouns in {
        "shendiao": ("郭芙", "芙妹", "耶律齐", "风陵渡口", "绝情谷"),
        "xiyou": ("孙悟空", "唐僧", "金箍棒"),
    }.items():
        for n in nouns:
            db.terms[db._key("", n)] = Correction(
                wrong="", right=n, count=1, confirmed=True, prompt_only=True, theme=theme
            )
    _save_db(db, store)
    # 内容证据: 郭芙(拼音误听郭福也命中)+芙妹+耶律齐; 风陵渡口/绝情谷无证据
    text = "郭福和福妹骂耶律齐 杨过来了"
    result = match_vocab(text, path=store)
    assert result.themes == ["shendiao"]
    # 排序: 精确命中(耶律齐)优先于拼音命中(郭芙/芙妹——"郭福/福妹"同拼音)
    assert result.inject_nouns[0] == "耶律齐"
    assert set(result.inject_nouns) == {"郭芙", "芙妹", "耶律齐"}
    assert result.scores == {"shendiao": 3}
    # xiyou 词目零证据 → 不出现
    assert all(n not in result.inject_nouns for n in ("孙悟空", "唐僧", "金箍棒"))


def test_match_vocab_k_cap_and_min_hits(tmp_path):
    match_vocab = learn_module.match_vocab
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    for n in ("词一", "词二", "词三"):
        db.terms[db._key("", n)] = Correction(
            wrong="", right=n, count=1, confirmed=True, prompt_only=True, theme="t1"
        )
    _save_db(db, store)
    # 仅 1 词命中 → 低于 min_hits=2 → 空结果(宁空勿塞)
    result = match_vocab("只有词一出现", path=store)
    assert result.themes == [] and result.inject_nouns == []
    # 全命中 + k 上限
    result = match_vocab("词一 词二 词三都在", path=store, k=2)
    assert result.themes == ["t1"]
    assert len(result.inject_nouns) == 2


def test_match_vocab_dual_threshold_zones(tmp_path):
    """二轮评审: 高区(sim≥0.85)注入 / 中区(0.65~0.85 近音)只记录转纠错。"""
    match_vocab = learn_module.match_vocab
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    # 高区: 精确命中 (风陵渡口); 中区: 近音编辑距离1 (风林渡口→风陵渡口 sim≈0.92?
    # 林/陵前后鼻音 pinyin lin/ling edit=1 → sim=1-1/4=0.75 落中区)
    for n in ("风陵渡口", "绝情谷", "襄儿"):
        db.terms[db._key("", n)] = Correction(
            wrong="", right=n, count=1, confirmed=True, prompt_only=True, theme="shendiao"
        )
    _save_db(db, store)
    # 高区(精确)×2: 绝情谷/襄儿 → 注入；中区(edit1: 风林渡口→风陵渡口
    # sim≈0.75) → 只记录转纠错
    result = match_vocab("在风林渡口遇到绝情谷和襄儿", path=store)
    assert result.themes == ["shendiao"]
    assert set(result.inject_nouns) == {"绝情谷", "襄儿"}
    assert "风陵渡口" in result.record_nouns
    assert "风陵渡口" not in result.inject_nouns


def test_match_vocab_close_score_single_theme(tmp_path):
    """二轮评审: 分数接近(top2≥0.8×top1)只注入最高分单词表, 其余降级
    record 转纠错——不在 prompt 里赌同音消歧。"""
    match_vocab = learn_module.match_vocab
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    # 两个词表各 2 个精确命中 → 分数接近 → 只注入 shendiao
    for theme, nouns in {
        "shendiao": ("郭芙", "芙妹"),
        "xiyou": ("孙悟空", "唐僧"),
    }.items():
        for n in nouns:
            db.terms[db._key("", n)] = Correction(
                wrong="", right=n, count=1, confirmed=True, prompt_only=True, theme=theme
            )
    _save_db(db, store)
    # 路径三: match_vocab 只收窄候选（两词表都保留）, 不做注入决策
    result = match_vocab("郭芙和芙妹骂孙悟空和唐僧", path=store)
    assert set(result.themes) == {"shendiao", "xiyou"}

    # 裁决层: 证据平票(2:2 无标题) → 默认不注入, 全部降 record（宁空勿塞）
    adjudicated = learn_module.adjudicate_vocab(result, text="郭芙和芙妹骂孙悟空和唐僧")
    assert adjudicated.themes == []
    assert adjudicated.inject_nouns == []
    assert set(adjudicated.record_nouns) == {"郭芙", "芙妹", "孙悟空", "唐僧"}

    # 标题关键字破平票: 标题含"神雕" → shendiao 证据 +1 → 严格领先
    adjudicated = learn_module.adjudicate_vocab(
        result, text="郭芙和芙妹骂孙悟空和唐僧", title="神雕侠侣解读"
    )
    assert adjudicated.themes == ["shendiao"]
    assert set(adjudicated.inject_nouns) <= {"郭芙", "芙妹"}
    assert set(adjudicated.record_nouns) == {"孙悟空", "唐僧"}


def test_get_prompt_terms_vocab_nouns_override(tmp_path):
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    db.terms[db._key("", "郭芙")] = Correction(
        wrong="", right="郭芙", count=1, confirmed=True, prompt_only=True, theme="shendiao"
    )
    db.terms[db._key("", "绝情谷")] = Correction(
        wrong="", right="绝情谷", count=1, confirmed=True, prompt_only=True, theme="shendiao"
    )
    db.terms[db._key("旧错", "旧词")] = Correction(
        wrong="旧错", right="旧词", count=1, confirmed=True
    )
    _save_db(db, store)
    # vocab_nouns 给定时: 只注入有内容证据的词目(绝情谷无证据不进 prompt),
    # 普通词 recency 填满剩余预算; 郭芙为最高优先 → 排末尾
    prompt = get_prompt_terms(path=store, themes=["shendiao"], vocab_nouns=["郭芙"])
    body = prompt.split("：", 1)[1]
    rights = [t for t in body.split("、") if t]
    assert rights[-1] == "郭芙"
    assert "绝情谷" not in rights
    assert "旧词" in rights


def test_vocab_stage_sets_vocab_nouns(monkeypatch, tmp_path):
    from mediascribe.learn import MatchVocabResult
    from mediascribe.pipeline_stages import VocabDetectStage

    class _FakeTranscriber:
        def transcribe(self, audio_path, *, prompt=None, progress=None, language=None, **kw):
            return {"text": "芙妹昨天骂了耶律齐 郭芙很生气", "segments": []}

    # 密封: match_vocab 依赖本机 learned_terms.json (CI 没有) → monkeypatch
    monkeypatch.setattr(
        learn_module,
        "match_vocab",
        lambda text, **kw: MatchVocabResult(
            themes=["shendiao"],
            inject_nouns=["郭芙", "芙妹", "耶律齐"],
            record_nouns=[],
            scores={"shendiao": 3},
            noun_themes=dict.fromkeys(("郭芙", "芙妹", "耶律齐"), "shendiao"),
        ),
    )

    stage = VocabDetectStage(transcriber_factory=lambda: _FakeTranscriber())
    settings = Settings(workspace_root=tmp_path)
    ctx = SimpleNamespace(
        settings=settings,
        source_input="x",
        audio_path=tmp_path / "a.wav",
        language=None,
        raise_if_cancelled=lambda: None,
        downloaded=None,
    )
    ctx = stage.run(ctx)
    assert ctx.prompt_themes == ["shendiao"]
    # 路径一核心断言: 注入的是有内容证据的词目子集, 而非整张词表
    assert set(ctx.vocab_nouns) <= {"郭芙", "芙妹", "耶律齐", "风陵渡口", "绝情谷"}
    assert "郭芙" in ctx.vocab_nouns


def test_auto_prompt_passes_vocab_nouns(monkeypatch):
    captured = {}

    def fake(path=None, theme=None, themes=None, vocab_nouns=None):
        captured["themes"] = themes
        captured["vocab_nouns"] = vocab_nouns
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake)
    ctx = SimpleNamespace(
        settings=Settings(),
        source=SimpleNamespace(kind="douyin"),
        prompt_themes=["shendiao"],
        vocab_nouns=["郭芙", "芙妹"],
    )
    TranscribeStage._auto_prompt(ctx)
    assert captured["themes"] == ["shendiao"]
    assert captured["vocab_nouns"] == ["郭芙", "芙妹"]


# ---------------------------------------------------------------------------
# U3/U4 (2026-12-08 黄袍怪场复盘): 西游弧词表 + 分层轮转注入
# ---------------------------------------------------------------------------


def test_xiyou_arc_theme_detection():
    """弧关键字命中 → detect_themes 返回基础+弧多题材; 日常标题不误命中。"""
    hits = learn_module.detect_themes("黄袍怪骂过玉帝？背后有内幕 #西游记")
    assert {"xiyou", "baoxiang"} <= set(hits)
    hits2 = learn_module.detect_themes("安天大会论功行赏 大闹天宫的真相")
    assert "antian" in hits2
    assert "baoxiang" not in set(learn_module.detect_themes("今天聊聊高考作文"))


def _seed_arc_store(tmp_path: Path) -> Path:
    store = tmp_path / "arc_terms.json"
    db = LearnedTermsDB()
    for theme in ("antian", "baoxiang"):
        for term in _load_seed_module().PROMPT_TERMS_BY_THEME[theme]:
            db.terms[db._key("", term)] = Correction(
                wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme=theme
            )
    _save_db(db, store)
    return store


def test_arc_theme_prompt_injection(tmp_path):
    """弧命中 → 弧核心词(表尾高优)进注入串; 弧词不串门到别的弧。"""
    store = _seed_arc_store(tmp_path)
    prompt_a = get_prompt_terms(path=store, theme="antian")
    assert "安天大会" in prompt_a and "王灵官" in prompt_a and "三十六雷将" in prompt_a
    prompt_b = get_prompt_terms(path=store, theme="baoxiang")
    assert "碗子山波月洞" in prompt_b and "奎木狼" in prompt_b
    assert "黄袍怪" not in prompt_a  # baoxiang 专属词不进 antian
    assert "安天大会" not in prompt_b


def test_multi_theme_round_robin_interleaves(tmp_path):
    """U4: 双题材命中时轮流取词 — 输出序列严格交替, 组内 recency 尾词先出。"""
    store = tmp_path / "rr.json"
    db = LearnedTermsDB()
    for term in ("阿一", "阿二", "阿三"):
        db.terms[db._key("", term)] = Correction(
            wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme="alpha"
        )
    for term in ("贝一", "贝二", "贝三"):
        db.terms[db._key("", term)] = Correction(
            wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme="beta"
        )
    _save_db(db, store)
    body = get_prompt_terms(path=store, themes=["alpha", "beta"], budget_chars=150).split("：", 1)[
        1
    ]
    # 优先级(recency 尾词先出): 阿三,贝三,阿二,贝二,阿一,贝一
    # → 输出串整体反转为 贝一,阿一,贝二,阿二,贝三,阿三
    order = [t for t in body.split("、") if t]
    assert order == ["贝一", "阿一", "贝二", "阿二", "贝三", "阿三"]


def test_round_robin_prevents_starvation_small_budget(tmp_path):
    """紧预算下轮转保证每个命中题材都有代表词(平铺会让先声明题材独吞)。"""
    store = tmp_path / "rr_small.json"
    db = LearnedTermsDB()
    for term in ("阿一", "阿二", "阿三"):
        db.terms[db._key("", term)] = Correction(
            wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme="alpha"
        )
    for term in ("贝一", "贝二", "贝三"):
        db.terms[db._key("", term)] = Correction(
            wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme="beta"
        )
    _save_db(db, store)
    body = get_prompt_terms(path=store, themes=["alpha", "beta"], budget_chars=8).split("：", 1)[1]
    terms = set(body.split("、"))
    assert {"阿三", "贝三"} <= terms  # 两题材各有代表
    assert len(terms) <= 3  # 8 字符预算: 2+3+3
