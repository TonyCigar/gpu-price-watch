"""RunPod（要 RUNPOD_API_KEY・無料）。

GraphQL API で割込み（スポット）最低入札価格・オンデマンド価格・在庫レベルを取得。
※RunPodのGraphQLは2027年初に廃止予定。失敗時は REST v2（オンデマンド価格と在庫のみ）に自動で切替。
在庫レベルは n 列に 0=None / 1=Low / 2=Medium / 3=High で記録（需給の逼迫度の目安）。
"""
from __future__ import annotations

import os

from ..common import Row, floor_hour, http, iso, norm_gpu

NEEDS_ENV = ["RUNPOD_API_KEY"]
STOCK = {"NONE": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
QUERY = """
query { gpuTypes { id displayName
  lowestPrice(input: {gpuCount: 1}) { minimumBidPrice uninterruptablePrice stockStatus } } }
"""


def _stock(s):
    return STOCK.get(str(s or "").upper())


def from_graphql(data: dict, ts: str, watch: set[str]) -> list[Row]:
    rows = []
    for g in (data.get("data") or {}).get("gpuTypes") or []:
        gpu = norm_gpu(f"{g.get('id', '')} {g.get('displayName', '')}")
        if gpu not in watch:
            continue
        lp = g.get("lowestPrice") or {}
        stock = _stock(lp.get("stockStatus"))
        if lp.get("minimumBidPrice"):
            rows.append(Row(ts, "runpod", gpu, "global", "bid", "price", float(lp["minimumBidPrice"]), stock, g.get("id", "")))
        if lp.get("uninterruptablePrice"):
            rows.append(Row(ts, "runpod", gpu, "global", "ondemand", "price", float(lp["uninterruptablePrice"]), stock, g.get("id", "")))
    return rows


def from_rest(data: dict, ts: str, watch: set[str]) -> list[Row]:
    rows = []
    for g in data.get("gpus") or []:
        gpu = norm_gpu(f"{g.get('id', '')} {g.get('name', '')}")
        price = (g.get("price") or {}).get("secure")
        if gpu in watch and price:
            rows.append(Row(ts, "runpod", gpu, "global", "ondemand", "price", float(price), _stock(g.get("availability")), g.get("id", "")))
    return rows


def collect(cfg: dict, last_ts, now) -> list[Row]:
    key = os.environ["RUNPOD_API_KEY"]
    watch = set(cfg.get("_watch_gpus", []))
    ts = iso(floor_hour(now))
    s = http()
    try:
        r = s.post("https://api.runpod.io/graphql", params={"api_key": key}, json={"query": QUERY}, timeout=30)
        r.raise_for_status()
        rows = from_graphql(r.json(), ts, watch)
        if rows:
            return rows
    except Exception as e:  # noqa: BLE001
        print(f"[runpod] GraphQL failed, trying REST v2: {e}")
    r = s.get(
        "https://api.runpod.io/v2/catalog/gpus",
        params={"include": "AVAILABILITY", "product": "POD"},
        headers={"Authorization": f"Bearer {key}"},
        timeout=30,
    )
    r.raise_for_status()
    return from_rest(r.json(), ts, watch)
