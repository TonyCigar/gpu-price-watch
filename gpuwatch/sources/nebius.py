"""Nebius 動的スポット価格（Preemptible VM）。

公開API・認証不要:
  現在値  GET https://api.nebius.cloud/billing/v1alpha1/spot-price
  履歴    GET https://api.nebius.cloud/billing/v1alpha1/spot-price/list-series  （過去30日まで）
初回は過去30日分を1時間平均で取り込むので、30日平均との比較が初日から使える。
"""
from __future__ import annotations

from datetime import timedelta

from ..common import Row, floor_hour, http, iso, norm_gpu, parse_ts

BASE = "https://api.nebius.cloud/billing/v1alpha1"
NEEDS_ENV: list[str] = []


def _find_list(obj: dict, must_have: str) -> list[dict]:
    """レスポンスのトップレベルキー名に依存しないよう、条件に合うリストを探す。"""
    for v in obj.values():
        if isinstance(v, list) and v and isinstance(v[0], dict) and must_have in v[0]:
            return v
    return []


def _is_gpu_item(item: dict) -> bool:
    unit = (item.get("unitTitle") or (item.get("price") or {}).get("unitTitle") or "").lower()
    return "gpu" in unit or norm_gpu(item.get("productTitle", "")) is not None


def _meta(item: dict):
    title = item.get("productTitle", "")
    platform = (item.get("computeInstance") or {}).get("platform", "")
    gpu = norm_gpu(title) or norm_gpu(platform)
    return gpu, item.get("region", "unknown"), platform or title


def _paged(session, url, params):
    token = None
    while True:
        p = dict(params)
        if token:
            p["pageToken"] = token
        r = session.get(url, params=p, timeout=30)
        r.raise_for_status()
        data = r.json()
        yield data
        token = data.get("nextPageToken")
        if not token:
            break


def fetch_history(start, session=None) -> list[Row]:
    session = session or http()
    rows: list[Row] = []
    params = {
        "filters.startTime": iso(start),
        "aggregation.granularity": "GRANULARITY_HOUR_1",
        "aggregation.method": "METHOD_AVG_PRICE",
        "pageSize": 100,
    }
    for page in _paged(session, f"{BASE}/spot-price/list-series", params):
        for s in _find_list(page, "points"):
            if not _is_gpu_item(s):
                continue
            gpu, region, product = _meta(s)
            if not gpu:
                continue
            for p in s.get("points", []):
                try:
                    v = float(p["value"])
                except (KeyError, TypeError, ValueError):
                    continue
                ts = floor_hour(parse_ts(p["timestamp"]))
                rows.append(Row(iso(ts), "nebius", gpu, region, "spot", "price", v, None, product))
    return rows


def fetch_current(now, session=None) -> list[Row]:
    session = session or http()
    rows: list[Row] = []
    ts = iso(floor_hour(now))
    for page in _paged(session, f"{BASE}/spot-price", {"pageSize": 100}):
        for it in _find_list(page, "price"):
            if not _is_gpu_item(it):
                continue
            gpu, region, product = _meta(it)
            try:
                v = float((it.get("price") or {}).get("value"))
            except (TypeError, ValueError):
                continue
            if gpu:
                rows.append(Row(ts, "nebius", gpu, region, "spot", "price", v, None, product))
    return rows


def collect(cfg: dict, last_ts, now) -> list[Row]:
    """履歴APIで「前回取得〜現在」の1時間平均を取る。履歴APIが失敗したら現在値で代替。"""
    earliest = now - timedelta(days=29, hours=23)
    start = earliest if last_ts is None else max(earliest, last_ts - timedelta(hours=3))
    try:
        rows = fetch_history(start)
        if rows:
            return rows
    except Exception as e:  # noqa: BLE001
        print(f"[nebius] history API failed, falling back to current snapshot: {e}")
    return fetch_current(now)
