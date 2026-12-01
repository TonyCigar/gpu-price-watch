"""各APIのレスポンス解析テスト（各社ドキュメント記載の形式をもとにした模擬レスポンス）。
実行: python -m pytest -q  または  python tests/test_parsers.py
"""
from datetime import datetime, timedelta, timezone

from gpuwatch.analyze import bucket, report_day
from gpuwatch.common import norm_gpu
from gpuwatch.sources import aws, azure, nebius, runpod, vast

UTC = timezone.utc


class FakeResp:
    def __init__(self, data):
        self._d, self.status_code, self.ok = data, 200, True

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self, pages):
        self.pages, self.calls = list(pages), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return FakeResp(self.pages.pop(0))


def test_norm_gpu():
    assert norm_gpu("Preemptible NVIDIA® H200 NVLink") == "H200"  # NVLink を NVL と誤認しない
    assert norm_gpu("H100 NVL") == "H100 NVL"
    assert norm_gpu("H100 SXM") == "H100"
    assert norm_gpu("NVIDIA H100 80GB HBM3") == "H100"
    assert norm_gpu("H100_PCIE") == "H100 PCIe"
    assert norm_gpu("gpu-b300-sxm") == "B300"
    assert norm_gpu("NVIDIA GB300 NVL72") == "GB300"


def test_nebius_history_paging():
    p1 = {"series": [{"skuId": "a", "productTitle": "Preemptible NVIDIA® B300 NVLink", "region": "us-north1",
                      "computeInstance": {"platform": "gpu-b300-sxm"}, "unitTitle": "GPU hour",
                      "points": [{"timestamp": "2026-11-30T22:00:00Z", "value": "4.21"},
                                 {"timestamp": "2026-11-30T23:00:00.000000123Z", "value": "4.05"}]}],
          "nextPageToken": "t2"}
    p2 = {"series": [{"skuId": "b", "productTitle": "Preemptible NVIDIA® H200 NVLink", "region": "eu-north1",
                      "computeInstance": {"platform": "gpu-h200-sxm"}, "unitTitle": "GPU hour",
                      "points": [{"timestamp": "2026-11-30T23:00:00Z", "value": "2.89"}]}]}
    s = FakeSession([p1, p2])
    rows = nebius.fetch_history(datetime(2026, 11, 1, tzinfo=UTC), session=s)
    assert [(r.gpu, r.region, r.price) for r in rows] == [("B300", "us-north1", 4.21), ("B300", "us-north1", 4.05), ("H200", "eu-north1", 2.89)]
    assert s.calls[0][1]["aggregation.granularity"] == "GRANULARITY_HOUR_1"
    assert s.calls[1][1]["pageToken"] == "t2"


def test_nebius_current():
    page = {"items": [{"skuId": "x", "productTitle": "Preemptible NVIDIA® H200 NVLink", "region": "eu-north1",
                       "computeInstance": {"platform": "gpu-h200-sxm"},
                       "price": {"value": "2.89", "currency": "USD", "unitTitle": "GPU hour"},
                       "effectiveTime": "2026-10-15T13:00:00Z"}]}
    rows = nebius.fetch_current(datetime(2026, 12, 1, 0, 7, tzinfo=UTC), session=FakeSession([page]))
    assert rows[0].gpu == "H200" and rows[0].price == 2.89 and rows[0].ts == "2026-12-01T00:00:00Z"


def test_vast_summarize_weighted():
    offers = [
        {"gpu_name": "H100 SXM", "num_gpus": 8, "dph_total": 16.0, "min_bid": 8.0},   # $2.00/GPU ×8
        {"gpu_name": "H100 SXM", "num_gpus": 1, "dph_total": 1.5, "min_bid": 0.9},    # $1.50/GPU ×1
        {"gpu_name": "RTX 4090", "num_gpus": 1, "dph_total": 0.3},                    # 対象外
    ]
    rows = {(r.stat): r for r in vast.summarize(offers, "ondemand", "t")}
    assert rows["median"].price == 2.0 and rows["median"].n == 9  # 9GPU中8GPUが$2.00
    assert rows["min"].price == 1.5
    bid = {(r.stat): r for r in vast.summarize(offers, "bid", "t")}
    assert bid["median"].price == 1.0


def test_azure_summarize():
    items = [
        {"meterName": "ND96isr H100 v5", "productName": "Virtual Machines NDisrH100v5 Series", "retailPrice": 98.32, "unitOfMeasure": "1 Hour", "armRegionName": "eastus"},
        {"meterName": "ND96isr H100 v5 Spot", "productName": "Virtual Machines NDisrH100v5 Series", "retailPrice": 18.16, "unitOfMeasure": "1 Hour", "armRegionName": "eastus"},
        {"meterName": "ND96isr H100 v5 Spot", "productName": "Virtual Machines NDisrH100v5 Series", "retailPrice": 24.0, "unitOfMeasure": "1 Hour", "armRegionName": "westus3"},
        {"meterName": "ND96isr H100 v5 Spot", "productName": "Virtual Machines NDisrH100v5 Series Windows", "retailPrice": 30.0, "unitOfMeasure": "1 Hour", "armRegionName": "eastus"},
        {"meterName": "ND96isr H100 v5 Low Priority", "productName": "Virtual Machines NDisrH100v5 Series", "retailPrice": 10.0, "unitOfMeasure": "1 Hour", "armRegionName": "eastus"},
    ]
    rows = {(r.tier, r.stat): r for r in azure.summarize(items, "H100", 8, "t")}
    assert abs(rows[("spot", "best")].price - 2.27) < 1e-9
    assert abs(rows[("spot", "region_median")].price - (18.16 + 24.0) / 2 / 8) < 1e-9
    assert abs(rows[("ondemand", "best")].price - 12.29) < 1e-9


def test_runpod_graphql_and_rest():
    g = {"data": {"gpuTypes": [{"id": "NVIDIA H100 80GB HBM3", "displayName": "H100 SXM",
                                "lowestPrice": {"minimumBidPrice": 1.75, "uninterruptablePrice": 2.69, "stockStatus": "Low"}},
                               {"id": "NVIDIA GeForce RTX 4090", "displayName": "RTX 4090", "lowestPrice": {"minimumBidPrice": 0.2}}]}}
    rows = runpod.from_graphql(g, "t", {"H100"})
    assert {(r.tier, r.price, r.n) for r in rows} == {("bid", 1.75, 1), ("ondemand", 2.69, 1)}
    rest = {"gpus": [{"id": "NVIDIA H100 80GB HBM3", "name": "H100 SXM", "price": {"secure": 2.69, "community": 1.99}, "availability": "HIGH"}]}
    assert runpod.from_rest(rest, "t", {"H100"})[0].n == 3


def test_aws_sampling():
    t0 = datetime(2026, 11, 30, 0, tzinfo=UTC)
    changes = [
        {"InstanceType": "p5.48xlarge", "AvailabilityZone": "us-east-1a", "SpotPrice": "16.00", "Timestamp": t0 - timedelta(hours=5)},
        {"InstanceType": "p5.48xlarge", "AvailabilityZone": "us-east-1a", "SpotPrice": "12.00", "Timestamp": t0 + timedelta(minutes=30)},
        {"InstanceType": "p5.48xlarge", "AvailabilityZone": "us-west-2b", "SpotPrice": "14.00", "Timestamp": t0 - timedelta(days=2)},
    ]
    inst = {"p5.48xlarge": {"gpu": "H100", "gpus": 8}}
    region_of = {"us-east-1a": "us-east-1", "us-west-2b": "us-west-2"}
    rows = aws.sample_hourly(changes, [t0, t0 + timedelta(hours=1)], inst, region_of)
    best = [r.price for r in rows if r.stat == "best" and r.region == "global"]
    assert best == [14.0 / 8, 12.0 / 8]  # 0時: min(16,14)/8、1時: min(12,14)/8


def test_day_buckets():
    # 締め 8:00 JST = 前日 23:00 UTC。D日 = (D-1日 8:00, D日 8:00] JST
    assert str(bucket(datetime(2026, 11, 30, 23, 0, tzinfo=UTC), 8)) == "2026-12-01"
    assert str(bucket(datetime(2026, 11, 30, 23, 0, 1, tzinfo=UTC), 8)) == "2026-12-02"
    assert str(bucket(datetime(2026, 11, 29, 22, 0, tzinfo=UTC), 8)) == "2026-11-30"  # 7:00 JST
    assert str(report_day(datetime(2026, 11, 30, 23, 50, tzinfo=UTC), 8)) == "2026-12-01"
    assert str(report_day(datetime(2026, 11, 30, 22, 50, tzinfo=UTC), 8)) == "2026-11-30"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_azure_drops_undiscounted_spot():
    items = [
        {"meterName": "ND96isr H200 v5", "productName": "Virtual Machines NDisrH200v5 Series", "retailPrice": 84.8, "unitOfMeasure": "1 Hour", "armRegionName": "eastus2"},
        {"meterName": "ND96isr H200 v5 Spot", "productName": "Virtual Machines NDisrH200v5 Series", "retailPrice": 84.8, "unitOfMeasure": "1 Hour", "armRegionName": "eastus2"},
    ]
    rows = {(r.tier, r.stat) for r in azure.summarize(items, "H200", 8, "t")}
    assert ("spot", "best") not in rows and ("ondemand", "best") in rows
