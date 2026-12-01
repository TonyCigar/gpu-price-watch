"""動作確認用の架空データ（実在の価格ではない）。

ツイートの状況を再現: Nebius B300 スポットが直近1週間で ~$8 → ~$4.2 に急落、
Vast.ai H100 も7日前比で2割強下落し供給GPU数が増加、Azureはほぼ横ばい。
"""
from __future__ import annotations

import math
import random
from datetime import timedelta

from gpuwatch.analyze import anchor_utc, report_day
from gpuwatch.common import Row, floor_hour, iso


def _path(day_idx, hours_total, base, drop=0.0, drop_days=7, noise=0.03, rnd=None, total_days=35):
    """base から、最後の drop_days 日で drop 分だけ下がる価格パス。"""
    t_days = day_idx
    start_drop = total_days - drop_days
    level = base
    if drop and t_days > start_drop:
        frac = min(1.0, (t_days - start_drop) / drop_days)
        level = base * (1 - drop * frac)
    wobble = 1 + 0.04 * math.sin(t_days / 3.1)
    return max(0.3, level * wobble * (1 + rnd.gauss(0, noise)))


def generate(now, cfg):
    rnd = random.Random(42)
    hour = cfg.get("report", {}).get("hour_jst", 8)
    end = floor_hour(now)
    total_days = 35
    start = end - timedelta(days=total_days)
    rows = []
    # Nebius（毎時）
    nebius = {
        ("H100", "eu-north1"): (1.10, 0.0), ("H100", "us-central1"): (1.25, 0.0),
        ("H200", "eu-north1"): (2.20, 0.10), ("H200", "us-central1"): (2.45, 0.05),
        ("B200", "eu-north1"): (3.40, 0.15), ("B200", "us-central1"): (3.70, 0.12),
        ("B300", "us-north1"): (8.00, 0.48), ("B300", "uk-south1"): (7.60, 0.38),
    }
    h = start
    while h <= end:
        d = (h - start).total_seconds() / 86400
        for (gpu, reg), (base, drop) in nebius.items():
            rows.append(Row(iso(h), "nebius", gpu, reg, "spot", "price", round(_path(d, 0, base, drop, rnd=rnd, noise=0.02), 4), None, f"gpu-{gpu.lower()}-sxm"))
        h += timedelta(hours=1)
    # スナップショット系（毎朝）
    rd = report_day(now, hour)
    for k in range(total_days, -1, -1):
        day = rd - timedelta(days=k)
        ts = iso(anchor_utc(day, hour))
        d = total_days - k
        h100 = _path(d, 0, 1.95, 0.24, rnd=rnd)
        supply = int(380 * (1 + (0.5 * min(1, max(0, (d - 28) / 7)))) * (1 + rnd.gauss(0, 0.04)))
        rows += [
            Row(ts, "vast", "H100", "global", "ondemand", "median", round(h100, 4), supply),
            Row(ts, "vast", "H100", "global", "ondemand", "p10", round(h100 * 0.82, 4), int(supply / 6)),
            Row(ts, "vast", "H100", "global", "ondemand", "min", round(h100 * 0.7, 4), int(supply / 6)),
            Row(ts, "vast", "H100", "global", "bid", "median", round(h100 * 0.62, 4), supply),
            Row(ts, "vast", "H200", "global", "ondemand", "median", round(_path(d, 0, 2.60, 0.08, rnd=rnd), 4), 120),
            Row(ts, "vast", "B200", "global", "ondemand", "median", round(_path(d, 0, 3.90, 0.05, rnd=rnd), 4), 210),
            Row(ts, "azure", "H100", "global", "spot", "best", round(_path(d, 0, 2.27, 0.0, rnd=rnd, noise=0.005), 4), 14),
            Row(ts, "azure", "H100", "global", "ondemand", "best", 12.29, 14),
            Row(ts, "runpod", "H100", "global", "bid", "price", round(_path(d, 0, 1.50, 0.10, rnd=rnd), 4), 2),
        ]
    return rows
