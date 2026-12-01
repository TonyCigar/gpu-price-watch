"""アラートの「新規・悪化・継続」を判定し、その日のレベル（🔴/🟠/🟢）を決める。

同じ下落が何日も続くと毎日🔴が鳴って慣れてしまうので:
  ・今日初めて出た／悪化した（数値が10pt以上深掘り、レベル上昇、新しい種類のシグナル追加） → そのままのレベル
  ・前日から続いているだけ → 最大でも🟠（「継続◯日目」として表示）
"""
from __future__ import annotations

from datetime import date, timedelta

from .analyze import Alert, Signal

DAY = {3: ("🔴", "要警戒"), 2: ("🟠", "注意"), 1: ("🟢", "平常"), 0: ("🟢", "平常")}
MARK = {3: "🔴", 2: "🟠", 1: "ℹ️"}
PCT_CODES = {"d1", "d7", "d28", "supply", "breadth", "regime"}


def _mag(al: Alert) -> float:
    xs = [abs(x.value) for x in al.signals if x.code in PCT_CODES]
    return max(xs) if xs else 0.0


def _codes(al: Alert) -> list:
    return sorted({x.code for x in al.signals if x.level >= 2})


def data_alerts(errors: dict, state: dict, rday, cfg) -> list[Alert]:
    """取得エラーの連続日数を数え、N日続いたら🟠（値動きを見逃している可能性）。"""
    need = cfg.get("alerts", {}).get("data_fail_days", 2)
    today, yday = str(rday), str(rday - timedelta(days=1))
    fails = state.setdefault("fail_days", {})
    for src in errors:
        f = fails.get(src, {"count": 0, "last": None})
        if f["last"] != today:
            f["count"] = f["count"] + 1 if f["last"] == yday else 1
            f["last"] = today
        fails[src] = f
    for src in [k for k in fails if k not in errors]:
        del fails[src]
    out = []
    for src, msg in errors.items():
        n = fails[src]["count"]
        lv = 2 if n >= need else 1
        text = f"データ取得に失敗（{msg}）" + (f"：{n}日連続。この事業者の値動きを見逃している可能性" if n >= 2 else "")
        out.append(Alert(f"data#{src}", lv, [Signal("data", lv, n, text)], None, f"{src}"))
    return out


def no_data_alert() -> Alert:
    """当日分のデータが1本もない日は、平常（🟢）と誤認しないよう🟠にする。"""
    return Alert("data#all", 2, [Signal("data", 2, 0, "本日分の価格データが1本もありません（全事業者で取得失敗、またはGitHub Actionsの不調）")], None, "データ未取得")


def track(alerts: list[Alert], state: dict, rday, cfg) -> int:
    """各アラートに status と継続日数を付け、その日のレベルを返す。state を更新。"""
    step = cfg.get("alerts", {}).get("worsen_step", 0.10)
    book = state.setdefault("signals", {})
    today, yday = str(rday), str(rday - timedelta(days=1))
    seen = set()
    for al in alerts:
        k, mag, codes = al.key, _mag(al), _codes(al)
        prev = book.get(k)
        if prev and prev["last"] == today:  # 同じ日に再実行
            ref = prev.get("ref")
            since = prev["since"]
        elif prev and prev["last"] == yday:  # 前日から継続
            ref = {"level": prev["level"], "mag": prev["mag"], "codes": prev["codes"]}
            since = prev["since"]
        else:
            ref, since = None, today
        if ref is None or since == today:
            al.status = "new"
        elif al.level > ref["level"] or mag >= ref["mag"] + step or set(codes) - set(ref["codes"]):
            al.status = "worse"
        else:
            al.status = "ongoing"
        al.days = (rday - date.fromisoformat(since)).days + 1
        book[k] = {"since": since, "last": today, "level": al.level, "mag": round(mag, 4), "codes": codes, "ref": ref}
        seen.add(k)
    for k in [k for k, v in book.items() if k not in seen and v["last"] < today]:
        del book[k]
    day = 0
    for al in alerts:
        if al.level >= 2:
            day = max(day, al.level if al.status in ("new", "worse") else min(al.level, 2))
    alerts.sort(key=lambda al: (
        -(al.level if al.status != "ongoing" else min(al.level, 2)),
        {"new": 0, "worse": 1, "ongoing": 2}[al.status],
        0 if al.key.startswith("market#") else 1 if al.key.startswith("data#") else 2,  # 市場全体の動きを先頭に
        -_mag(al),
    ))
    return day
