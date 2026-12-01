"""アラート判定のシナリオテスト。実行: python -m pytest -q"""
import math
from datetime import date, timedelta

import yaml

from gpuwatch.alerts import data_alerts, track
from gpuwatch.analyze import Alert, DStat, Signal, series_signals
from gpuwatch.notify import make_title

CFG = yaml.safe_load(open("config.yaml", encoding="utf-8"))
A = CFG["alerts"]
D0 = date(2026, 12, 1)


def series(values, source="nebius", stat="price", ns=None, list_price=None, rday=None):
    """values: 古い順の日次値。最後が rday（既定 D0）。"""
    rday = rday or D0
    start = rday - timedelta(days=len(values) - 1)
    days = {start + timedelta(days=i): v for i, v in enumerate(values)}
    nsd = {start + timedelta(days=i): v for i, v in enumerate(ns)} if ns else {}
    return DStat("k", source, "B300", "global", "spot", stat, "", days, nsd, rday, list_price=list_price)


def calm(n=40, base=8.0, amp=0.01):
    return [base * (1 + amp * math.sin(i * 1.7)) for i in range(n)]


def codes(sig):
    return {x.code: x.level for x in sig}


def test_quiet_series_has_no_signal():
    assert series_signals(series(calm()), A) == []


def test_cross_fires_in_real_downtrend_only():
    full = calm(40) + [8.0 * (1 - 0.02 * i) for i in range(1, 15)]  # 横ばい40日 → 毎日−2%
    fired = []
    for end in range(41, len(full) + 1):  # 1日ずつ進めて判定
        sig = codes(series_signals(series(full[:end]), A))
        if "cross" in sig:
            fired.append(end)
    assert len(fired) == 1  # 下抜けは1回だけ（ばたつかない）
    flat_fired = [e for e in range(30, 41) if "cross" in codes(series_signals(series(calm(e)), A))]
    assert flat_fired == []  # 横ばい期間では一度も出ない


def test_sudden_drop_is_red_and_explains_sigma():
    v = calm()
    v[-1] = v[-2] * 0.78  # 普段±1%の系列で一晩−22%
    c = codes(series_signals(series(v), A))
    assert c["z"] == 3 and "d1" not in c  # 普段の何倍かで要警戒（固定しきい値の前日比は使わない）
    assert any("倍" in x.text for x in series_signals(series(v), A))


def test_small_move_in_flat_series_is_not_flagged_by_sigma():
    v = [2.27] * 39 + [2.27 * 0.98]  # ほぼ動かない系列の−2%は除外（最低3%）
    assert "z" not in codes(series_signals(series(v), A))


def test_streak_needs_cumulative_move():
    small = [8.0 * (1 - 0.002 * i) for i in range(40)]  # 毎日少しずつ下落（累計は小さい）
    sig = {x.code: x for x in series_signals(series(small), A)}
    assert sig["streak"].level == 1
    big = calm(33) + [8.0 * (1 - 0.03 * i) for i in range(1, 8)]
    assert codes(series_signals(series(big), A))["streak"] == 2


def test_list_ratio_cross():
    v = calm(39, base=5.0) + [4.6]
    sig = {x.code: x for x in series_signals(series(v, list_price=9.5), A)}
    assert sig["ratio"].level == 2 and "50%を割り込み" in sig["ratio"].text


def test_thin_supply_downgrades_vast():
    v = calm(39, base=2.0) + [1.4]
    n = [400] * 39 + [90]  # 出品数が急減した日の−30%は見かけの可能性
    s = series(v, source="vast", stat="median", ns=n)
    assert s.thin_supply
    assert max(x.level for x in series_signals(s, A)) <= 2


def _al(level, mag, codes_=("d7",)):
    return Alert("nebius|B300|us-north1|spot|price|", level, [Signal(c, level, -mag, "") for c in codes_], None, "B300")


def test_new_ongoing_worse_cycle():
    st = {}
    a1 = [_al(3, 0.48)]
    assert track(a1, st, D0, CFG) == 3 and a1[0].status == "new"
    a2 = [_al(3, 0.48)]
    assert track(a2, st, D0 + timedelta(days=1), CFG) == 2 and a2[0].status == "ongoing" and a2[0].days == 2  # 継続は🟠
    a3 = [_al(3, 0.60)]
    assert track(a3, st, D0 + timedelta(days=2), CFG) == 3 and a3[0].status == "worse"  # 10pt以上深掘り→🔴
    a3b = [_al(3, 0.60)]
    assert track(a3b, st, D0 + timedelta(days=2), CFG) == 3 and a3b[0].status == "worse"  # 同日再実行でも同じ判定
    a4 = [_al(3, 0.61, ("d7", "cross"))]
    assert track(a4, st, D0 + timedelta(days=3), CFG) == 3 and a4[0].status == "worse"  # 新しい種類のシグナル
    assert track([], st, D0 + timedelta(days=4), CFG) == 0  # 消えたら平常
    a6 = [_al(2, 0.25)]
    assert track(a6, st, D0 + timedelta(days=5), CFG) == 2 and a6[0].status == "new"


def test_data_failure_escalates_on_second_day():
    st = {}
    a1 = data_alerts({"Vast.ai": "HTTP 401"}, st, D0, CFG)
    assert a1[0].level == 1
    a2 = data_alerts({"Vast.ai": "HTTP 401"}, st, D0 + timedelta(days=1), CFG)
    assert a2[0].level == 2 and "2日連続" in a2[0].signals[0].text
    assert data_alerts({}, st, D0 + timedelta(days=2), CFG) == [] and st["fail_days"] == {}


def test_calm_day_title():
    assert make_title(0, [], D0) == "🟢 平常｜GPU価格 12/01｜大きな動きなし"


def noisy(n=40, base=4.0, amp=0.35, seed=7):
    """Nebiusスポットのように毎日±30%前後動く系列（実データの値動きの大きさを模したもの）。"""
    import random
    rnd = random.Random(seed)
    return [base * math.exp(rnd.gauss(0, amp)) for _ in range(n)]


def test_noisy_series_does_not_cry_wolf():
    for seed in range(20):
        s = series(noisy(seed=seed))
        assert s.noisy
        assert max([x.level for x in series_signals(s, A)] or [0]) < 3  # ノイズだけで🔴にならない


def test_noisy_series_trend_is_caught_by_moving_averages():
    v = noisy(26, seed=3) + [x * 0.45 for x in noisy(14, seed=4)]  # 直近2週間で水準が半分以下に
    sig = {x.code: x for x in series_signals(series(v), A)}
    assert "7日線" in sig["d28"].text and sig["d28"].level >= 2


def test_spike_reversal_is_labeled_and_downgraded():
    v = [2.0] * 20 + [3.0] * 12 + [2.02] * 8  # 1〜2週間だけ急騰して元に戻った
    sig = {x.code: x for x in series_signals(series(v), A)}
    assert "反落" in sig["d7"].text and sig["d7"].level <= 2


def test_ratio_upward_through_50_is_not_flagged():
    v = calm(39, base=4.6) + [5.0]
    assert "ratio" not in codes(series_signals(series(v, list_price=9.5), A))
