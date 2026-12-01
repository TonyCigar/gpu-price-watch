"""静的HTMLダッシュボード（docs/index.html）を生成。GitHub Pagesでそのまま公開できる。
外部ライブラリ・CDNなし。データはHTMLに埋め込み、見た目は dashboard_template.html。"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from .analyze import REPORT_STATS
from .common import SOURCE_LABEL, STAT_LABEL, TIER_LABEL, fmt_jst
from .alerts import DAY
from .notify import _main_series, alert_body, eff_level, pct, split_alerts

TEMPLATE_PATH = Path(__file__).with_name("dashboard_template.html")
# 色は「事業者×区分」に固定で割り当て（絞り込んでも色が変わらない）
KIND_ORDER = [
    "Nebius スポット", "AWS スポット", "Azure スポット", "Vast.ai オンデマンド",
    "Vast.ai 割込み入札", "RunPod 割込み入札", "RunPod オンデマンド", "Azure オンデマンド",
]


def _r(x, d=4):
    return None if x is None else round(x, d)


def kind_of(s) -> str:
    return f"{SOURCE_LABEL.get(s.source, s.source)} {TIER_LABEL.get(s.tier, s.tier)}"


def trend_of(s, band: float):
    """7日線と28日線の位置＋7日線の向きで判定。下落基調／横ばい／上昇基調。"""
    if s.ma_gap is None or s.ma7_w is None:
        return None
    if s.ma_gap <= -band and s.ma7_w < 0:
        return "down"
    if s.ma_gap >= band and s.ma7_w > 0:
        return "up"
    return "flat"


def headline(day, alerts, main, cfg):
    today, cont, _ = split_alerts(alerts)
    if not main:
        return "本日分のデータがまだありません", "取得エラーやGitHub Actionsの実行状況を確認してください"
    if today:
        a = today[0]
        return (a.title if a.key.startswith("market#") else f"{a.title}：{alert_body(a).split('・')[0]}",
                f"今日の新規・悪化アラート {len(today)}件" + (f"、継続中 {len(cont)}件" if cont else ""))
    if cont:
        return "新たな動きはなし（継続中のシグナルあり）", f"継続中 {len(cont)}件。最長は{max(a.days for a in cont)}日目"
    h = cfg.get("alerts", {})
    return "大きな動きなし", f"代表系列はすべて、しきい値（7日前比 ±{(h.get('vs7') or [0.2])[0] * 100:.0f}% など）の範囲内"


def payload(stats, alerts, day, errors, rday, now, cfg, mock=False, rg=None) -> dict:
    main = _main_series(stats, cfg)
    main_keys = {s.key for ss in main.values() for s in ss}
    band = cfg.get("dashboard", {}).get("trend_band", 0.05)
    watch = cfg.get("gpus", [])
    out = []
    for s in stats:
        if s.last_day is None:
            continue
        first = min(s.days)
        n = (s.last_day - first).days + 1
        dates = [s.last_day - timedelta(days=n - 1 - i) for i in range(n)]
        out.append({
            "key": s.key, "gpu": s.gpu, "src": SOURCE_LABEL.get(s.source, s.source),
            "kind": kind_of(s), "label": s.label, "short": s.short,
            "statLabel": STAT_LABEL.get(s.stat, s.stat), "region": None if s.region == "global" else s.region,
            "tier": s.tier, "main": s.key in main_keys, "report": s.stat in REPORT_STATS,
            "cur": _r(s.cur), "d1": _r(s.d1), "d7": _r(s.d7), "d28": _r(s.d28),
            "ma7": _r(s.ma7), "ma28": _r(s.ma28), "ma7w": _r(s.ma7_w), "gap": _r(s.ma_gap),
            "n": _r(s.n_cur, 0), "nd7": _r(s.n_d7), "pctList": _r(s.pct_of_list), "where": s.region_label,
            "flags": s.flags, "cross": s.cross, "stale": s.stale, "trend": trend_of(s, band),
            "start": dates[0].isoformat(),
            "v": [_r(s.days.get(d)) for d in dates],
            "m7": [_r(s.ma(7, d)) for d in dates],
            "m28": [_r(s.ma(28, d)) for d in dates],
            "spark": [_r(x) for x in s.ma7_path(28)],
            "order": (watch.index(s.gpu) if s.gpu in watch else 99),
        })
    head, sub = headline(day, alerts, main, cfg)
    mark, label = DAY[day]
    return {
        "rday": rday.isoformat(), "generated": fmt_jst(now), "hour": cfg.get("report", {}).get("hour_jst", 8),
        "mock": mock, "gpus": [g for g in watch if g in main], "kindOrder": KIND_ORDER,
        "headline": head, "subline": sub, "errors": errors, "trendBand": band,
        "level": day, "levelLabel": label,
        "regime": None if not rg or not rg.get("per") else {
            "per": [[g, _r(x)] for g, x in rg["per"].items()], "state": rg["state"], "code": rg["code"],
            "title": rg["title"], "text": rg["text"], "extra": rg["extra"], "threshold": rg["threshold"]},
        "alerts": [{
            "key": a.key, "series": a.stat.key if a.stat else None, "level": a.level, "eff": eff_level(a),
            "status": a.status, "days": a.days, "title": a.title, "body": alert_body(a),
            "price": _r(a.stat.cur) if a.stat else None,
        } for a in alerts],
        "series": out,
    }


def write(stats, alerts, day, errors, rday, now, cfg, path: Path, mock: bool = False, rg=None) -> None:
    data = json.dumps(payload(stats, alerts, day, errors, rday, now, cfg, mock, rg), ensure_ascii=False, separators=(",", ":"))
    data = data.replace("</", "<\\/")  # scriptタグ内に安全に埋め込む
    html = TEMPLATE_PATH.read_text(encoding="utf-8").replace("__DATA__", data)
    Path(path).write_text(html, encoding="utf-8")
