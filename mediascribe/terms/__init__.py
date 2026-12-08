"""词表数据包 — data/ 目录随 wheel 分发, loader.py 是唯一读取入口。

数据文件（manifest.json + works/*.json + general.json）由 2026-12-09
方案 A 从 scripts/pipeline/seed_learned_terms.py 字面量迁出; 修改词表
请编辑 JSON 数据文件, 然后重灌:
    python scripts/pipeline/seed_learned_terms.py --force
"""
