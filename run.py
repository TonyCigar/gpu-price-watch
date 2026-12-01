#!/usr/bin/env python3
"""GPU Price Watch — 毎朝1回: 価格を取得 → 日次集計 → 日報を通知 → ダッシュボード更新。

  python run.py              本番（GitHub Actions から毎朝実行）
  python run.py --dry-run    通知を送らずに日報を画面に表示
  python run.py --mock       架空データで動作確認（APIキー不要）
  python run.py --force      同じ日に2回目でも日報を再送
"""
from __future__ import annotations

import argparse
import copy
import os
import sys
from datetime import timedelta
from pathlib import Path

import yaml

from gpuwatch import alerts as alerting
from gpuwatch import analyze, dashboard, notify
from gpuwatch.common import SOURCE_LABEL, iso, now_utc, parse_ts
from gpuwatch.sources import REGISTRY
from gpuwatch.store import Store

HOURLY_SOURCES = {"nebius", "aws"}  # 1時間ごとの履歴を取れる事業者（それ以外は朝のスナップショット）


def short_error(e: Exception) -> str:
    import requests
    resp = getattr(e, "response", None)
    if resp is not None:
        hint = {401: "認証エラー：APIキーを確認", 403: "アクセス拒否", 429: "アクセス過多"}.get(resp.status_code, "")
        return f"HTTP {resp.status_code}" + (f" {hint}" if hint else "")
    if isinstance(e, requests.Timeout):
        return "タイムアウト"
    if isinstance(e, requests.ConnectionError):
        return "接続エラー"
    if isinstance(e, ModuleNotFoundError):
        return f"ライブラリ未導入（{e.name}）"
    return f"{type(e).__name__}: {str(e)[:60]}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--data", default="data")
    ap.add_argument("--docs", default="docs")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--now", help="テスト用: 現在時刻を上書き（ISO8601）")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    now = parse_ts(args.now) if args.now else now_utc()
    hour = cfg.get("report", {}).get("hour_jst", 8)
    rday = analyze.report_day(now, hour)
    anchor = analyze.anchor_utc(rday, hour)

    store = Store(Path(args.data))
    state = store.load_state()
    existing = store.load(now - timedelta(days=40))

    new_rows, errors, used = [], {}, []
    if args.mock:
        from tests.mock import generate
        if not existing:
            new_rows = generate(now, cfg)
        used = ["mock"]
    else:
        for name, mod in REGISTRY.items():
            scfg = copy.deepcopy(cfg.get("sources", {}).get(name, {}))
            if not scfg.get("enabled", True):
                continue
            missing = [e for e in mod.NEEDS_ENV if not os.environ.get(e)]
            if missing:
                print(f"[{name}] skip（未設定: {', '.join(missing)}）")
                continue
            scfg["_watch_gpus"] = cfg.get("gpus", [])
            try:
                rows = mod.collect(scfg, store.last_ts(existing, name), now)
                if name not in HOURLY_SOURCES:
                    for r in rows:  # スナップショットはその日の締め時刻に揃える（遅延実行でも同じ日に入る）
                        r.ts = iso(anchor)
                new_rows += rows
                used.append(name)
                print(f"[{name}] {len(rows)} rows")
            except Exception as e:  # noqa: BLE001
                errors[SOURCE_LABEL.get(name, name)] = short_error(e)
                print(f"[{name}] ERROR {e}")

    changed = store.upsert(new_rows)
    print(f"stored: {changed} new/updated rows")

    rows = store.load(now - timedelta(days=100))
    stats = analyze.build(rows, now, cfg)
    alerts, br, rg = analyze.detect(stats, cfg)
    alerts += alerting.data_alerts(errors, state, rday, cfg)
    if not notify._main_series(stats, cfg):
        alerts.append(alerting.no_data_alert())
    day = alerting.track(alerts, state, rday, cfg)  # 新規・悪化・継続の判定と、その日のレベル
    title, text, md = notify.build_report(stats, alerts, day, errors, rday, cfg, rg)

    Path("REPORT.md").write_text(md + "\n", encoding="utf-8")
    Path(args.docs).mkdir(parents=True, exist_ok=True)
    dashboard.write(stats, alerts, day, errors, rday, now, cfg, Path(args.docs) / "index.html", mock=args.mock, rg=rg)

    # Claudeの定期タスクが読むための最新日報（毎朝これを読んで通知する）
    import json
    from gpuwatch.alerts import DAY
    latest = {"rday": str(rday), "level": day, "levelLabel": DAY[day][1], "title": title, "text": text,
              "generated": iso(now), "dashboard_url": cfg.get("dashboard_url", ""), "errors": errors}
    (Path(args.docs) / "latest.json").write_text(json.dumps(latest, ensure_ascii=False, indent=1), encoding="utf-8")
    reports = Path(args.data) / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / f"{rday}.md").write_text(md + "\n", encoding="utf-8")  # 日報の履歴（過去の日報との比較用）

    print(f"\n===== {title} =====\n{text}\n")

    if not args.no_notify:
        if state.get("last_report_day") == str(rday) and not args.force:
            print(f"日報は {rday} 分を送信済み（再送は --force）")
        else:
            sent = notify.send(title, text, md, day, cfg, dry_run=args.dry_run)
            print("送信先:", ", ".join(sent) or "なし（通知先が未設定。READMEの手順で設定してください）")
            if sent and not args.dry_run:
                state["last_report_day"] = str(rday)
    state["last_run"] = iso(now)
    state["sources_ok"] = used
    state["errors"] = errors
    state["last_level"] = day
    store.save_state(state)
    # 全事業者が失敗した時だけ異常終了（GitHubのActions画面で赤くなる）
    return 1 if errors and not used else 0


if __name__ == "__main__":
    sys.exit(main())
