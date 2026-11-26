"""内置可试示例班报及其推荐核查参数。"""

from __future__ import annotations

from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parent / "assets"

SAMPLE = {
    "key": "sample",
    "filename": "sample_shifts.csv",
    "title": "可翻转示例（5 班）",
    "description": (
        "现用账闭合但总耗油 1,780 L 超过限额 1,650 L；"
        "换第 3 班备选即可翻转。核实第 3 班后，新的最少方案为第 1、4 班。"
    ),
    "params": {
        "name": "示例航次 · 最少换班翻转",
        "initial_stock": "1000",
        "final_stock": "720",
        "capacity": "2000",
        "fuel_limit": "1650",
    },
}

UNCLOSED_SAMPLE = {
    "key": "unclosed",
    "filename": "sample_unclosed.csv",
    "title": "现用账不闭合示例（4 班）",
    "description": "第 2 班现用账班末存量 950 L 超过舱容量 800 L，现用账不闭合，页面不作比较。",
    "params": {
        "name": "示例航次 · 现用账不闭合",
        "initial_stock": "500",
        "final_stock": "600",
        "capacity": "800",
        "fuel_limit": "900",
    },
}

SAMPLES = {s["key"]: s for s in (SAMPLE, UNCLOSED_SAMPLE)}


def sample_path(key: str) -> Path:
    return ASSET_DIR / SAMPLES[key]["filename"]


def sample_bytes(key: str = "sample") -> bytes:
    return sample_path(key).read_bytes()
