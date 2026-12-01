"""世代間の読み（regime）の判定テスト。"""
from datetime import date, timedelta

import yaml

from gpuwatch.analyze import DStat, regime

CFG = yaml.safe_load(open("config.yaml", encoding="utf-8"))
D0 = date(2026, 12, 1)


def mk(gpu, d7, source="nebius"):
    days = {D0 - timedelta(days=7 - i): 1.0 for i in range(7)}
    days[D0] = 1.0 + d7
    return DStat(f"{source}|{gpu}", source, gpu, "global", "spot", "best", "", days, {}, D0)


def code(**d7):
    return regime([mk(g, x) for g, x in d7.items()], CFG)


def test_tweet_case_new_gen_only():
    r = code(H100=0.02, H200=0.01, B200=-0.08, B300=-0.45)
    assert r["code"] == "new_down" and "中国" in r["extra"]


def test_all_down():
    assert code(H100=-0.15, H200=-0.12, B200=-0.2, B300=-0.4)["code"] == "all_down"


def test_rotation():
    assert code(H100=-0.15, H200=0.0, B200=0.12, B300=0.03)["code"] == "rotation"


def test_old_down():
    assert code(H100=-0.15, H200=0.0, B200=0.02, B300=-0.03)["code"] == "old_down"


def test_china_only():
    assert code(H100=0.01, H200=0.25, B200=-0.02, B300=0.03)["code"] == "china"


def test_neutral():
    assert code(H100=0.03, H200=-0.04, B200=0.05, B300=-0.06)["code"] == "neutral"


def test_median_across_providers():
    stats = [mk("H100", -0.30, "vast"), mk("H100", 0.0, "nebius"), mk("H100", 0.02, "azure"), mk("B300", -0.4)]
    r = regime(stats, CFG)
    assert abs(r["per"]["H100"]) < 0.01 and r["code"] == "new_down"  # 1社だけの急落に引っ張られない


def test_broad_down_with_one_flat():
    r = code(H100=-0.31, H200=-0.12, B200=0.04, B300=-0.49)
    assert r["code"] == "broad_down" and "B200を除く" in r["title"]


def test_mixed_is_named_explicitly():
    r = code(H100=-0.31, H200=0.02, B200=0.04, B300=-0.49)
    assert r["code"] == "mixed" and "H100" in r["title"] and "B300" in r["title"]
