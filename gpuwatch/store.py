"""データ保存: data/prices/YYYY-MM.csv（月別・追記/上書き）と data/state.json。"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

from .common import FIELDS, Row, parse_ts


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.prices = self.root / "prices"
        self.prices.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"

    # ---- 価格データ ----
    def _file(self, month: str) -> Path:
        return self.prices / f"{month}.csv"

    @staticmethod
    def _read(path: Path) -> list[Row]:
        if not path.exists():
            return []
        out = []
        with path.open(newline="", encoding="utf-8") as f:
            for d in csv.DictReader(f):
                out.append(
                    Row(d["ts"], d["source"], d["gpu"], d["region"], d["tier"], d["stat"],
                        float(d["price"]), int(d["n"]) if d.get("n") else None, d.get("product", ""))
                )
        return out

    def upsert(self, rows: list[Row]) -> int:
        """同じ (時刻, 系列) は新しい値で上書き。月別ファイルに分けて保存。"""
        by_month: dict[str, list[Row]] = {}
        for r in rows:
            by_month.setdefault(r.ts[:7], []).append(r)
        changed = 0
        for month, new in by_month.items():
            path = self._file(month)
            current = {(r.ts, r.key): r for r in self._read(path)}
            for r in new:
                old = current.get((r.ts, r.key))
                if old is None or abs(old.price - r.price) > 1e-9 or old.n != r.n:
                    changed += 1
                current[(r.ts, r.key)] = r
            ordered = sorted(current.values(), key=lambda r: (r.ts, r.key))
            with path.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                w.writeheader()
                for r in ordered:
                    w.writerow(r.to_dict())
        return changed

    def load(self, since: datetime) -> list[Row]:
        months = sorted(p.stem for p in self.prices.glob("*.csv") if p.stem >= since.strftime("%Y-%m"))
        out = []
        for m in months:
            out += [r for r in self._read(self._file(m)) if parse_ts(r.ts) >= since]
        return out

    @staticmethod
    def last_ts(rows: list[Row], source: str):
        ts = [r.ts for r in rows if r.source == source]
        return parse_ts(max(ts)) if ts else None

    # ---- 状態（クールダウン・最終取得時刻・エラー回数など） ----
    def load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {}

    def save_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def window_start(now: datetime, days: int = 31) -> datetime:
    return now - timedelta(days=days)
