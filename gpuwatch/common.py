"""共通ユーティリティ: GPU名の正規化、時刻、HTTPセッション、データ行の定義。"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone

import requests

UTC = timezone.utc
JST = timezone(timedelta(hours=9))

# 1行 = 1時点 × 1系列。系列は (source, gpu, region, tier, stat, product) で一意
FIELDS = ["ts", "source", "gpu", "region", "tier", "stat", "price", "n", "product"]

SOURCE_LABEL = {
    "nebius": "Nebius",
    "vast": "Vast.ai",
    "azure": "Azure",
    "aws": "AWS",
    "runpod": "RunPod",
}
TIER_LABEL = {"spot": "スポット", "ondemand": "オンデマンド", "bid": "割込み入札"}
STAT_LABEL = {
    "price": "",
    "median": "中央値",
    "p10": "下位10%",
    "min": "最安",
    "best": "最安地域",
    "region_median": "地域中央値",
}


@dataclass
class Row:
    ts: str  # ISO8601 UTC, 例 2026-12-01T05:00:00Z
    source: str
    gpu: str
    region: str
    tier: str  # spot / ondemand / bid
    stat: str  # price / median / p10 / min / best / region_median
    price: float  # USD per GPU-hour
    n: int | None = None  # 出品数・供給GPU数など（あれば）
    product: str = ""

    @property
    def key(self) -> str:
        return series_key(self.source, self.gpu, self.region, self.tier, self.stat, self.product)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["price"] = f"{self.price:.4f}"
        d["n"] = "" if self.n is None else str(int(self.n))
        return d


def series_key(source, gpu, region, tier, stat, product="") -> str:
    return "|".join([source, gpu, region, tier, stat, product or ""])


# ---- GPU名の正規化 -------------------------------------------------------
# 順番が重要（GB300はB300より先、NVLはNVLinkと区別）
_GPU_PATTERNS = [
    (r"GB300", "GB300"),
    (r"GB200", "GB200"),
    (r"B300", "B300"),
    (r"B200", "B200"),
    (r"H200.*\bNVL\b", "H200 NVL"),
    (r"H200", "H200"),
    (r"H100.*PCI", "H100 PCIe"),
    (r"H100.*\bNVL\b", "H100 NVL"),
    (r"H100", "H100"),
    (r"MI355X", "MI355X"),
    (r"MI325X", "MI325X"),
    (r"MI300X", "MI300X"),
    (r"RTX\s*PRO\s*6000", "RTX PRO 6000"),
    (r"L40S", "L40S"),
    (r"A100", "A100"),
]


def norm_gpu(text: str) -> str | None:
    t = (text or "").upper().replace("®", "").replace("_", " ").replace("-", " ")
    for pat, name in _GPU_PATTERNS:
        if re.search(pat, t):
            return name
    return None


# ---- 時刻 ----------------------------------------------------------------
def now_utc() -> datetime:
    return datetime.now(UTC)


def floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> datetime:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # 小数秒の桁が多い場合（Nebius等）に備えて切り詰め
    m = re.match(r"(.*\.\d{6})\d*(\+.*)", s)
    if m:
        s = m.group(1) + m.group(2)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def fmt_jst(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


# ---- 統計 ----------------------------------------------------------------
def weighted_quantile(values: list[float], weights: list[float], q: float) -> float:
    """重み付き分位点（例: 8GPUの出品は8票として数える）。"""
    pairs = sorted(zip(values, weights))
    total = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= q * total:
            return v
    return pairs[-1][0]


def median(xs):
    return statistics.median(xs) if xs else None


def mean(xs):
    return sum(xs) / len(xs) if xs else None


# ---- HTTP ----------------------------------------------------------------
def http() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "gpu-price-watch/1.0 (+github actions)"
    return s
