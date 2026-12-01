"""Azure Retail Prices API（認証不要）。ND H100 v5 / ND H200 v5 のスポット・オンデマンド価格。

ハイパースケーラーのスポット価格は動きが遅いので、既定では6時間おきに取得。
地域ごとの価格から「最安地域」と「地域中央値」を1GPUあたりに換算して記録する。
"""
from __future__ import annotations

import statistics

from ..common import Row, floor_hour, http, iso

URL = "https://prices.azure.com/api/retail/prices"
NEEDS_ENV: list[str] = []

DEFAULT_SKUS = {
    "Standard_ND96isr_H100_v5": {"gpu": "H100", "gpus": 8},
    "Standard_ND96isr_H200_v5": {"gpu": "H200", "gpus": 8},
}


def _items(session, sku: str) -> list[dict]:
    flt = (
        "serviceName eq 'Virtual Machines' and priceType eq 'Consumption' "
        f"and armSkuName eq '{sku}'"
    )
    url, params, out = URL, {"$filter": flt}, []
    while url:
        r = session.get(url, params=params, timeout=60)
        r.raise_for_status()
        data = r.json()
        out += data.get("Items", [])
        url, params = data.get("NextPageLink"), None
    return out


def summarize(items: list[dict], gpu: str, gpus: int, ts: str) -> list[Row]:
    by_region: dict[str, dict[str, float]] = {}
    for it in items:
        meter = it.get("meterName", "")
        if "Windows" in it.get("productName", "") or "Low Priority" in meter:
            continue
        price = float(it.get("retailPrice") or 0)
        if price <= 0 or it.get("unitOfMeasure", "1 Hour") != "1 Hour":
            continue
        tier = "spot" if meter.endswith("Spot") else "ondemand"
        by_region.setdefault(it.get("armRegionName", "?"), {})[tier] = price / gpus
    per_tier: dict[str, list[float]] = {"spot": [], "ondemand": []}
    for p in by_region.values():
        if "ondemand" in p:
            per_tier["ondemand"].append(p["ondemand"])
        # オンデマンドと同額の「スポット」は値引きが無く、スポット市場の情報にならないので除外
        if "spot" in p and not ("ondemand" in p and p["spot"] >= 0.98 * p["ondemand"]):
            per_tier["spot"].append(p["spot"])
    rows = []
    for tier, xs in per_tier.items():
        if not xs:
            continue
        rows.append(Row(ts, "azure", gpu, "global", tier, "best", min(xs), len(xs)))
        rows.append(Row(ts, "azure", gpu, "global", tier, "region_median", statistics.median(xs), len(xs)))
    return rows


def collect(cfg: dict, last_ts, now) -> list[Row]:
    session = http()
    ts = iso(floor_hour(now))
    rows: list[Row] = []
    for sku, meta in (cfg.get("skus") or DEFAULT_SKUS).items():
        rows += summarize(_items(session, sku), meta["gpu"], int(meta["gpus"]), ts)
    return rows
