"""Vast.ai マーケットプレイス（個人・小規模DCの出品が中心）。

要 VAST_API_KEY（無料アカウントで発行可、課金不要）。
過去データは公開されていないので、毎時の出品一覧から分布（下位10%・中央値・最安）と
供給GPU数を自前で貯める。30日平均が揃うまでは7日比のみで判定。
"""
from __future__ import annotations

import os

from ..common import Row, floor_hour, http, iso, norm_gpu, weighted_quantile

URL = "https://console.vast.ai/api/v0/bundles/"
NEEDS_ENV = ["VAST_API_KEY"]

DEFAULT_NAMES = {
    "H100": ["H100 SXM", "H100_SXM"],
    "H200": ["H200"],
    "B200": ["B200"],
    "B300": ["B300"],
}
# APIドキュメントの表記ゆれ（ondemand / on-demand）に両対応
TYPE_VARIANTS = {"ondemand": ["ondemand", "on-demand"], "bid": ["bid"]}


def _search(session, key: str, names: list[str], typ: str, verified_only: bool) -> list[dict]:
    body = {
        "gpu_name": {"in": names},
        "rentable": {"eq": True},
        "rented": {"eq": False},
        "limit": 3000,
        "type": typ,
    }
    if verified_only:
        body["verified"] = {"eq": True}
    r = session.post(URL, json=body, headers={"Authorization": f"Bearer {key}"}, timeout=60)
    r.raise_for_status()
    offers = r.json().get("offers", [])
    return offers if isinstance(offers, list) else [offers]


def summarize(offers: list[dict], tier: str, ts: str) -> list[Row]:
    """出品リスト → GPU別の分布統計（8GPU出品は8票として重み付け）。"""
    by_gpu: dict[str, list[tuple[float, int]]] = {}
    for o in offers:
        gpu = norm_gpu(o.get("gpu_name", ""))
        k = int(o.get("num_gpus") or 0)
        total = o.get("min_bid") if tier == "bid" else o.get("dph_total")
        if not gpu or k <= 0 or not total:
            continue
        by_gpu.setdefault(gpu, []).append((float(total) / k, k))
    rows = []
    for gpu, xs in by_gpu.items():
        prices = [p for p, _ in xs]
        weights = [k for _, k in xs]
        n_gpus, n_offers = sum(weights), len(xs)
        rows += [
            Row(ts, "vast", gpu, "global", tier, "median", weighted_quantile(prices, weights, 0.5), n_gpus),
            Row(ts, "vast", gpu, "global", tier, "p10", weighted_quantile(prices, weights, 0.1), n_offers),
            Row(ts, "vast", gpu, "global", tier, "min", min(prices), n_offers),
        ]
    return rows


def collect(cfg: dict, last_ts, now) -> list[Row]:
    key = os.environ["VAST_API_KEY"]
    names_cfg = cfg.get("gpu_names") or DEFAULT_NAMES
    names = sorted({n for ns in names_cfg.values() for n in ns})
    verified_only = cfg.get("verified_only", True)
    session = http()
    ts = iso(floor_hour(now))
    rows: list[Row] = []
    for tier, variants in TYPE_VARIANTS.items():
        offers, last_err = [], None
        for typ in variants:
            try:
                offers = _search(session, key, names, typ, verified_only)
                if offers:
                    break
            except Exception as e:  # noqa: BLE001
                last_err = e
        if not offers and last_err:
            raise last_err
        rows += summarize(offers, tier, ts)
    return rows
