"""AWS EC2 スポット価格（DescribeSpotPriceHistory。API利用料は無料）。

要 AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY（読み取り権限 ec2:DescribeSpotPriceHistory のみでよい）。
AWSは過去90日の履歴を返すので、初回に30日分を1時間刻みで復元できる。
AZ（アベイラビリティゾーン）ごとの価格から「全地域の最安」「AZ中央値」「地域別最安」を記録。
"""
from __future__ import annotations

import bisect
import statistics
from datetime import timedelta

from ..common import Row, floor_hour, iso

NEEDS_ENV = ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]

DEFAULT_INSTANCES = {
    "p5.48xlarge": {"gpu": "H100", "gpus": 8},
    "p5en.48xlarge": {"gpu": "H200", "gpus": 8},
    "p6-b200.48xlarge": {"gpu": "B200", "gpus": 8},
}
DEFAULT_REGIONS = ["us-east-1", "us-east-2", "us-west-2", "eu-west-2", "ap-northeast-1"]


def _history(region, itypes, start, end):
    import boto3  # 未設定環境でimportエラーにしないよう遅延import

    ec2 = boto3.client("ec2", region_name=region)
    pager = ec2.get_paginator("describe_spot_price_history")
    for page in pager.paginate(
        InstanceTypes=itypes, ProductDescriptions=["Linux/UNIX"], StartTime=start, EndTime=end
    ):
        yield from page["SpotPriceHistory"]


def sample_hourly(changes, hours, instances, region_of):
    """価格変更の記録（AZ別）→ 毎正時の有効価格 → 集計行。"""
    by_key: dict[tuple[str, str], list[tuple]] = {}
    for c in changes:
        by_key.setdefault((c["InstanceType"], c["AvailabilityZone"]), []).append(
            (c["Timestamp"], float(c["SpotPrice"]))
        )
    for v in by_key.values():
        v.sort()
    rows: list[Row] = []
    for h in hours:
        ts = iso(h)
        for itype, meta in instances.items():
            per_az: dict[str, float] = {}
            for (it, az), series in by_key.items():
                if it != itype:
                    continue
                i = bisect.bisect_right([t for t, _ in series], h) - 1
                if i >= 0:
                    per_az[az] = series[i][1] / int(meta["gpus"])
            if not per_az:
                continue
            gpu = meta["gpu"]
            xs = list(per_az.values())
            rows.append(Row(ts, "aws", gpu, "global", "spot", "best", min(xs), len(xs), itype))
            rows.append(Row(ts, "aws", gpu, "global", "spot", "region_median", statistics.median(xs), len(xs), itype))
            by_region: dict[str, list[float]] = {}
            for az, p in per_az.items():
                by_region.setdefault(region_of[az], []).append(p)
            for reg, ps in by_region.items():
                rows.append(Row(ts, "aws", gpu, reg, "spot", "best", min(ps), len(ps), itype))
    return rows


def collect(cfg: dict, last_ts, now) -> list[Row]:
    instances = cfg.get("instances") or DEFAULT_INSTANCES
    regions = cfg.get("regions") or DEFAULT_REGIONS
    end_h = floor_hour(now)
    first_h = end_h - timedelta(days=30) if last_ts is None else last_ts + timedelta(hours=1)
    hours = []
    h = first_h
    while h <= end_h:
        hours.append(h)
        h += timedelta(hours=1)
    if not hours:
        return []
    changes, region_of = [], {}
    for region in regions:
        for c in _history(region, list(instances), first_h - timedelta(days=1), now):
            changes.append(c)
            region_of[c["AvailabilityZone"]] = region
    return sample_hourly(changes, hours, instances, region_of)
