"""日次集計: 系列ごとに日次値を作り、前日比・7日前比・28日前比・移動平均（7日線/28日線）を計算する。

「1日」の区切り = 日本時間の締め時刻（既定 8:00）。D日 = (D-1日 8:00, D日 8:00]。
  ・Nebius / AWS（1時間ごとの履歴あり）… その24時間の平均
  ・Vast.ai / Azure / RunPod（スナップショット）… 毎朝の取得値（同じ時刻どうしの比較になる）
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .common import JST, SOURCE_LABEL, STAT_LABEL, TIER_LABEL, UTC, Row, mean, parse_ts, series_key

# 注目判定・日報に使う代表的な統計量（Vastの下位10%・最安はダッシュボードのみ）
REPORT_STATS = {"price", "median", "best"}


# ---- 日付の区切り ----------------------------------------------------------
def report_day(now: datetime, hour: int) -> date:
    j = now.astimezone(JST)
    anchor = j.replace(hour=hour, minute=0, second=0, microsecond=0)
    if j < anchor:
        anchor -= timedelta(days=1)
    return anchor.date()


def anchor_utc(d: date, hour: int) -> datetime:
    return datetime(d.year, d.month, d.day, hour, tzinfo=JST).astimezone(UTC)


def bucket(ts: datetime, hour: int) -> date:
    j = ts.astimezone(JST) - timedelta(hours=hour, seconds=1)
    return j.date() + timedelta(days=1)


# ---- 系列 ------------------------------------------------------------------
@dataclass
class DStat:
    key: str
    source: str
    gpu: str
    region: str
    tier: str
    stat: str
    product: str
    days: dict  # date -> 日次値
    ns: dict  # date -> 出品数・供給GPU数など
    rday: date  # レポート日
    best_region: dict = field(default_factory=dict)  # 最安地域の系列のみ: date -> 地域名
    list_price: float | None = None
    cross_gap: float = 0.02  # 7日線と28日線の交差を「確定」とみなす乖離
    noisy_vol: float = 0.08  # 普段の1日の値動きがこれ以上なら「値動きの荒い系列」→ 移動平均で判定
    flags: list = field(default_factory=list)

    # 値の取得（欠損日は前後1日以内の近い日で代用。前日比だけは厳密）
    def v(self, d: date, tol: int = 1):
        if d in self.days:
            return self.days[d]
        for k in range(1, tol + 1):
            for dd in (d - timedelta(days=k), d + timedelta(days=k)):
                if dd in self.days and dd <= self.last_day:
                    return self.days[dd]
        return None

    @property
    def last_day(self) -> date | None:
        ds = [d for d in self.days if d <= self.rday]
        return max(ds) if ds else None

    @property
    def stale(self) -> bool:
        return self.last_day is None or self.last_day < self.rday  # 当日分が取れていない

    @property
    def cur(self):
        return self.days.get(self.last_day)

    def _chg(self, other):
        return None if other in (None, 0) or self.cur is None else self.cur / other - 1

    @property
    def d1(self):
        return self._chg(self.days.get(self.last_day - timedelta(days=1)))

    @property
    def d7(self):
        return self._chg(self.v(self.last_day - timedelta(days=7)))

    @property
    def d28(self):
        return self._chg(self.v(self.last_day - timedelta(days=28)))

    def ma(self, n: int, end: date | None = None):
        end = end or self.last_day
        xs = [self.days[end - timedelta(days=i)] for i in range(n) if end - timedelta(days=i) in self.days]
        return mean(xs) if len(xs) >= max(3, n // 2) else None

    @property
    def ma7(self):
        return self.ma(7)

    @property
    def ma28(self):
        return self.ma(28)

    @property
    def ma7_w(self):
        """7日線の1週間の変化率（移動平均の向き）。"""
        a, b = self.ma7, self.ma(7, self.last_day - timedelta(days=7))
        return None if a is None or not b else a / b - 1

    @property
    def ma_gap(self):
        """7日線と28日線の乖離（マイナス＝短期が長期を下回る）。"""
        return None if self.ma7 is None or not self.ma28 else self.ma7 / self.ma28 - 1

    def gap_at(self, d: date):
        a, b = self.ma(7, d), self.ma(28, d)
        return None if a is None or not b else a / b - 1

    @property
    def cross(self):
        """確定した交差: 7日線が28日線から cross_gap 以上離れた最初の日で、
        直近10日以内に反対側にいた場合だけ "down"/"up"。横ばい時の細かい交差では出ない。"""
        g0, g1 = self.gap_at(self.last_day), self.gap_at(self.last_day - timedelta(days=1))
        if g0 is None or g1 is None:
            return None
        m = self.cross_gap
        for direction, now_beyond, was_inside in (("down", g0 <= -m, g1 > -m), ("up", g0 >= m, g1 < m)):
            if now_beyond and was_inside:
                for k in range(1, 11):
                    gk = self.gap_at(self.last_day - timedelta(days=k))
                    if gk is not None and (gk >= 0 if direction == "down" else gk <= 0):
                        return direction
        return None

    def ma7_path(self, n: int = 28) -> list:
        return [self.ma(7, self.last_day - timedelta(days=i)) for i in range(n - 1, -1, -1)]

    @property
    def n_cur(self):
        return self.ns.get(self.last_day)

    @property
    def n_d7(self):
        a, b = self.n_cur, self.ns.get(self.last_day - timedelta(days=7))
        return None if a is None or not b else a / b - 1

    @property
    def pct_of_list(self):
        return None if not self.list_price or self.cur is None else self.cur / self.list_price

    @property
    def prev_pct_of_list(self):
        prev = self.days.get(self.last_day - timedelta(days=1))
        return None if not self.list_price or prev is None else prev / self.list_price

    # ---- 異常検知用の指標 ----
    def _ret(self, d: date):
        a, b = self.days.get(d), self.days.get(d - timedelta(days=1))
        return math.log(a / b) if a and b and a > 0 and b > 0 else None

    @property
    def vol(self):
        """普段の1日の値動き（過去28日の日次対数変化の標準偏差。当日は含めない）。"""
        rs = [self._ret(self.last_day - timedelta(days=i)) for i in range(1, 29)]
        rs = [r for r in rs if r is not None]
        return statistics.pstdev(rs) if len(rs) >= 14 else None

    @property
    def z1(self):
        """今日の値動きが普段の何倍か（σ）。値動きがほぼ無い系列で暴れないよう下限0.5%。"""
        r, v = self._ret(self.last_day), self.vol
        return None if r is None or v is None else r / max(v, 0.005)

    def extreme(self, n: int = 28):
        """過去n日（当日を除く）の安値/高値を更新したか。"""
        prior = [self.days[self.last_day - timedelta(days=i)] for i in range(1, n) if self.last_day - timedelta(days=i) in self.days]
        if self.cur is None or len(prior) < n // 2:
            return None
        if self.cur < min(prior) * 0.995:
            return "low"
        if self.cur > max(prior) * 1.005:
            return "high"
        return None

    @property
    def streak(self):
        """何日連続で同じ方向に動いたか → (日数, "down"/"up")。"""
        k, sign, d = 0, None, self.last_day
        while True:
            r = self._ret(d)
            if r is None or abs(r) < 1e-6:
                break
            s = "up" if r > 0 else "down"
            if sign is None:
                sign = s
            elif s != sign:
                break
            k += 1
            d -= timedelta(days=1)
        return k, sign

    @property
    def noisy(self) -> bool:
        v = self.vol
        return v is not None and v >= self.noisy_vol

    @property
    def trend7(self):
        """1週間の変化。値動きの荒い系列は日々の値ではなく7日線の週間変化を使う。"""
        return self.ma7_w if self.noisy else self.d7

    def _z_of(self, x, se):
        if x is None:
            return None
        if self.vol is None:
            return 99.0  # 普段の値動きが分からない（履歴不足）→ 固定しきい値だけで判定
        return abs(math.log(1 + x)) / se if 1 + x > 0 else 99.0

    @property
    def trend7_z(self):
        """1週間の変化が「普段のブレ」の何倍か。7日線どうしの比較は sqrt(2/7)σ、1日どうしは sqrt(2)σ が目安。"""
        v = self.vol
        se = None if v is None else (v * math.sqrt(2 / 7) if self.noisy else max(v, 0.005) * math.sqrt(2))
        return self._z_of(self.trend7, se)

    @property
    def gap_z(self):
        """7日線と28日線の乖離が「普段のブレ」の何倍か（目安 0.33σ）。"""
        v = self.vol
        return self._z_of(self.ma_gap, None if v is None else v * 0.327)

    @property
    def thin_supply(self):
        """Vast.ai: 出品数が7日平均の4割未満 → データ品質に注意（大きな値動きが見かけだけの可能性）。"""
        if self.source != "vast" or self.n_cur is None:
            return False
        past = [self.ns[self.last_day - timedelta(days=i)] for i in range(1, 8) if self.last_day - timedelta(days=i) in self.ns]
        return bool(past) and self.n_cur < 0.4 * mean(past)

    @property
    def region_label(self):
        if self.stat == "best" and self.best_region.get(self.last_day):
            return self.best_region[self.last_day]
        return None if self.region == "global" else self.region

    @property
    def label(self) -> str:
        s = f"{SOURCE_LABEL.get(self.source, self.source)} {self.gpu} {TIER_LABEL.get(self.tier, self.tier)}"
        s += STAT_LABEL.get(self.stat, self.stat)
        if self.region != "global":
            s += f"（{self.region}）"
        return s

    @property
    def short(self) -> str:
        """GPU見出しの下で使う短いラベル。"""
        s = f"{SOURCE_LABEL.get(self.source, self.source)} {TIER_LABEL.get(self.tier, self.tier)}{STAT_LABEL.get(self.stat, self.stat)}"
        return s + (f"（{self.region}）" if self.region != "global" else "")

    @property
    def src(self) -> str:
        return SOURCE_LABEL.get(self.source, self.source)

    @property
    def group(self) -> tuple:
        """「同時多発」の数え方: 事業者×GPUで1件（区分・地域・統計量の重複は数えない）。"""
        return (self.source, self.gpu)


def build(rows: list[Row], now: datetime, cfg: dict) -> list[DStat]:
    hour = cfg.get("report", {}).get("hour_jst", 8)
    rday = report_day(now, hour)
    lp = cfg.get("list_prices", {})
    acc: dict[str, dict] = {}
    meta: dict[str, Row] = {}
    for r in rows:
        d = bucket(parse_ts(r.ts), hour)
        if d > rday:
            continue
        a = acc.setdefault(r.key, {}).setdefault(d, ([], []))
        a[0].append(r.price)
        if r.n is not None:
            a[1].append(r.n)
        meta[r.key] = r
    stats: list[DStat] = []
    for key, byday in acc.items():
        r = meta[key]
        stats.append(DStat(
            key, r.source, r.gpu, r.region, r.tier, r.stat, r.product,
            days={d: mean(p) for d, (p, _) in byday.items()},
            ns={d: mean(n) for d, (_, n) in byday.items() if n},
            rday=rday,
            list_price=(lp.get(r.source) or {}).get(r.gpu) if r.tier != "ondemand" else None,
        ))
    gap = cfg.get("alerts", {}).get("ma_cross_min_gap", 0.02)
    # 地域別に価格が出る事業者（Nebius）は「最安地域」の系列を合成
    by_group: dict[tuple, list[DStat]] = {}
    for s in stats:
        if s.stat == "price" and s.region != "global":
            by_group.setdefault((s.source, s.gpu, s.tier), []).append(s)
    for (src, gpu, tier), ss in by_group.items():
        days, where = {}, {}
        for d in sorted({d for s in ss for d in s.days}):
            cands = [(s.days[d], s.region) for s in ss if d in s.days]
            days[d], where[d] = min(cands)
        stats.append(DStat(
            series_key(src, gpu, "global", tier, "best"), src, gpu, "global", tier, "best", "",
            days=days, ns={}, rday=rday, best_region=where,
            list_price=(lp.get(src) or {}).get(gpu) if tier != "ondemand" else None,
        ))
    nv = cfg.get("alerts", {}).get("noisy_vol", 0.08)
    for s in stats:
        s.cross_gap = gap
        s.noisy_vol = nv
    return stats


# ---- アラート判定 -----------------------------------------------------------
# レベル: 3=🔴要警戒 / 2=🟠注意 / 1=参考
@dataclass
class Signal:
    code: str
    level: int
    value: float
    text: str


@dataclass
class Alert:
    key: str  # 系列のkey、または "market#..." / "data#..."
    level: int
    signals: list
    stat: DStat | None = None
    title: str = ""
    status: str = "new"  # new（今日から）/ worse（悪化）/ ongoing（継続）
    note: str = ""
    days: int = 1  # 何日目か


def _lv(x, pair):
    """|x| が pair=[注意, 要警戒] のどちらを超えたか。"""
    if x is None or not pair:
        return 0
    a = abs(x)
    return 3 if len(pair) > 1 and a >= pair[1] else 2 if a >= pair[0] else 0


def _pct(x, d=1):
    return ("+" if x > 0 else "−" if x < 0 else "±") + f"{abs(x) * 100:.{d}f}%"


def series_signals(s: DStat, a: dict) -> list[Signal]:
    sig: list[Signal] = []
    vs7 = a.get("vs7") or [0.20, 0.35]
    # 前日比: 普段の値動きが分かる系列は下の「σ倍率」で判定。履歴が浅い系列だけ固定しきい値
    if s.vol is None:
        lv = _lv(s.d1, a.get("dod"))
        if lv:
            sig.append(Signal("d1", lv, s.d1, f"前日比 {_pct(s.d1)}"))
    k = a.get("noise_k") or [2.5, 3.5]

    def _cap(lv, z):  # 値動きの荒い系列は「普段のブレの何倍か」でもレベルを抑える
        if not s.noisy or z is None:
            return lv
        return min(lv, 3 if z >= k[1] else 2 if z >= k[0] else 0)

    # 1週間: 値動きの荒い系列は7日線の週間変化、それ以外は7日前比
    t7 = s.trend7
    lv = _cap(_lv(t7, vs7), s.trend7_z)
    if lv:
        word = "7日線の週間変化" if s.noisy else "7日前比"
        text = f"{word} {_pct(t7)}" + (f"（普段のブレの{s.trend7_z:.1f}倍）" if s.noisy else "")
        # 1〜3週間前の急騰の反落（28日前とほぼ同じ水準）なら1段階下げる
        if s.d28 is not None and ((t7 < 0 and s.d28 > -0.10) or (t7 > 0 and s.d28 < 0.10)):
            lv = max(1, lv - 1)
            text += f"（{'急騰からの反落' if t7 < 0 else '急落からの戻り'}。28日前比は{_pct(s.d28)}）"
        sig.append(Signal("d7", lv, t7, text))
    # 4週間: 荒い系列は7日線と28日線の乖離、それ以外は28日前比
    if s.noisy:
        lv = _cap(_lv(s.ma_gap, a.get("gap") or [0.20, 0.35]), s.gap_z)
        if lv:
            sig.append(Signal("d28", lv, s.ma_gap, f"7日線が28日線を{abs(s.ma_gap) * 100:.0f}%{'下回る' if s.ma_gap < 0 else '上回る'}（普段のブレの{s.gap_z:.1f}倍）"))
    else:
        lv = _lv(s.d28, a.get("vs28"))
        if lv:
            sig.append(Signal("d28", lv, s.d28, f"28日前比 {_pct(s.d28)}"))
    z, zp = s.z1, a.get("zscore")
    if z is not None and zp and s.d1 is not None and abs(s.d1) >= a.get("zscore_min_move", 0.03):
        lv = 3 if len(zp) > 1 and abs(z) >= zp[1] and abs(s.d1) >= (a.get("dod") or [0.15])[0] else 2 if abs(z) >= zp[0] else 0
        if lv:
            sig.append(Signal("z", lv, z, f"普段の1日の値動き（±{s.vol * 100:.1f}%）の{abs(z):.1f}倍"))
    k, d = s.streak
    if a.get("streak_days") and k >= a["streak_days"]:
        base = s.days.get(s.last_day - timedelta(days=k))
        cum = s.cur / base - 1 if base else 0.0
        lv = 2 if abs(cum) >= a.get("streak_min_move", 0.10) else 1  # 累計の動きが小さい連続は参考扱い
        sig.append(Signal("streak", lv, cum, f"{k}日連続で{'上昇' if d == 'up' else '下落'}（累計 {_pct(cum)}）"))
    ex = s.extreme(a.get("low_high_days", 28))
    if ex:
        n = a.get("low_high_days", 28)
        sig.append(Signal("extreme", 1, -1 if ex == "low" else 1, f"過去{n}日の{'安値' if ex == 'low' else '高値'}を更新"))
    if a.get("ma_cross", True) and s.cross:
        # 値動きの荒い系列では交差が頻繁に起きるので参考扱い（大きな乖離は「7日線と28日線の乖離」で判定済み）
        sig.append(Signal("cross", 1 if s.noisy else 2, -1 if s.cross == "down" else 1, f"7日線が28日線を{'下抜け' if s.cross == 'down' else '上抜け'}"))
    r, r0 = s.pct_of_list, s.prev_pct_of_list
    if r is not None and r0 is not None:
        for lvl in a.get("list_ratio_levels", []):
            if lvl < 0.8 and r0 >= lvl > r:  # 低い節目は下抜けだけ
                sig.append(Signal("ratio", 2, r, f"定価比 {r * 100:.1f}%（{lvl * 100:.0f}%を割り込み）"))
            elif lvl >= 0.8 and r0 <= lvl < r:  # 高い節目は上抜けだけ（需給の逼迫）
                sig.append(Signal("ratio", 2, r, f"定価比 {r * 100:.1f}%（{lvl * 100:.0f}%を突破：需給の逼迫）"))
    if s.source == "vast" and s.stat == "median":
        lv = _lv(s.n_d7, a.get("supply_vs7"))
        if lv:
            sig.append(Signal("supply", lv, s.n_d7, f"供給GPU数 7日前比 {_pct(s.n_d7, 0)}"))
    if s.thin_supply and sig:
        for x in sig:  # 出品が急に減った日の値動きは見かけの可能性 → 1段階下げる
            x.level = max(1, x.level - 1)
    if s.region != "global" and a.get("regional_one_level_down", True):
        for x in sig:  # 1地域だけの動きはノイズのことが多いので1段階下げる（地域全体は「最安地域」の系列で判定）
            x.level = max(1, x.level - 1)
    return sig


def breadth(stats: list[DStat], a: dict, watch: set) -> dict:
    """複数事業者・複数GPUで同時に動いたか（事業者×GPUで1件と数える）。"""
    b = a.get("breadth", {})
    thr = b.get("threshold_vs7", -0.15)
    res = {}
    for direction in ("down", "up"):
        hits: dict[tuple, tuple] = {}
        for s in stats:
            t7 = s.trend7
            if s.stale or s.stat not in REPORT_STATS or (watch and s.gpu not in watch) or t7 is None:
                continue
            z = s.trend7_z
            ok = (t7 <= thr if direction == "down" else t7 >= -thr) and (z is None or z >= a.get("noise_k", [2.5])[0] * 0.6)
            if ok and (s.group not in hits or abs(t7) > abs(hits[s.group][1])):
                hits[s.group] = (s, t7)
        srcs = {g[0] for g in hits}
        res[direction] = {
            "hit": len(hits) >= b.get("min_series", 3) and len(srcs) >= b.get("min_sources", 2),
            "n_series": len(hits), "n_sources": len(srcs),
            "members": sorted(hits.values(), key=lambda p: p[1], reverse=direction == "up"),
        }
    return res


REGIME = {
    "all_down": ("全世代そろって下落", "本物の供給過剰の可能性。最も重いサイン"),
    "all_up": ("全世代そろって上昇", "需給の逼迫が続いている"),
    "broad_down": ("大半の世代で下落", "供給過剰が広がりつつある可能性"),
    "broad_up": ("大半の世代で上昇", "需給の逼迫が広がりつつある"),
    "new_down": ("新世代だけ下落", "新しく設置した容量が埋まりきっていない、または次世代（Rubin）への移行期の余剰の可能性。需要減とは限らない"),
    "old_down": ("H100だけ下落", "世代交代で旧世代の価値が削られ始めたサイン。減価償却のベア論が強まる"),
    "rotation": ("新世代は上昇・H100は下落", "需要が新世代へ移っている。旧世代の陳腐化が進行"),
    "china": ("H200だけ動いた", "中国要因（輸出・需要）の可能性"),
    "mixed": ("", "世代によって動きが分かれている。決まった型には当てはまらないので各GPUの詳細を確認"),
    "neutral": ("世代間で目立った偏りなし", "どのGPUも1週間の変化は±{thr}%未満"),
}


def regime(stats: list[DStat], cfg: dict) -> dict:
    """GPUごとの1週間の変化（代表系列の中央値。荒い系列は7日線）から、世代間の動きの組み合わせを判定。"""
    r = cfg.get("regime", {})
    thr = r.get("threshold", 0.10)
    old, new, china = r.get("old", ["H100"]), r.get("new", ["B200", "B300"]), r.get("china", ["H200"])
    min_z = r.get("min_z", 1.5)
    per, sig = {}, {}
    for g in cfg.get("gpus", []):
        ss = [s for s in stats if s.gpu == g and not s.stale and s.stat in REPORT_STATS and s.region == "global"
              and s.trend7 is not None and not (s.source in ("azure", "aws") and s.tier == "ondemand")]
        if ss:
            per[g] = statistics.median([s.trend7 for s in ss])
            sig[g] = statistics.median([s.trend7_z if s.trend7_z is not None else 99.0 for s in ss])
    # ±thr以上、かつ普段のブレの min_z 倍以上の動きだけを「下落／上昇」とみなす
    st = {g: ("down" if x <= -thr else "up" if x >= thr else "flat") if sig[g] >= min_z else "flat" for g, x in per.items()}
    O = [st[g] for g in old if g in st]
    N = [st[g] for g in new if g in st]
    C = [st[g] for g in china if g in st]
    allv = list(st.values())
    downs = [g for g, v in st.items() if v == "down"]
    ups = [g for g, v in st.items() if v == "up"]
    if len(allv) >= 3 and len(downs) == len(allv):
        code = "all_down"
    elif len(allv) >= 3 and len(ups) == len(allv):
        code = "all_up"
    elif len(allv) >= 3 and len(downs) >= len(allv) - 1 and not ups:
        code = "broad_down"
    elif len(allv) >= 3 and len(ups) >= len(allv) - 1 and not downs:
        code = "broad_up"
    elif O and N and all(v == "down" for v in O) and any(v == "up" for v in N):
        code = "rotation"
    elif O and N and any(v == "down" for v in N) and all(v != "down" for v in O):
        code = "new_down"
    elif O and N and all(v == "down" for v in O) and all(v != "down" for v in N):
        code = "old_down"
    elif C and any(v != "flat" for v in C) and all(v == "flat" for g, v in st.items() if g not in china):
        code = "china"
    elif downs or ups:
        code = "mixed"
    else:
        code = "neutral"
    title, text = REGIME[code]
    if code == "mixed":
        title = "・".join(downs) + "が下落" if downs else ""
        if ups:
            title += ("／" if title else "") + "・".join(ups) + "が上昇"
    if code in ("broad_down", "broad_up"):
        rest = [g for g, v in st.items() if v == "flat"]
        if rest:
            title += f"（{'・'.join(rest)}を除く）"
    text = text.replace("{thr}", f"{thr * 100:.0f}")
    extra = ""
    if code == "new_down" and C and all(v != "down" for v in C):
        extra = "H200は堅調なので、中国向けの席替えでは説明しにくい"
    return {"per": per, "state": st, "code": code, "title": title, "text": text, "extra": extra, "threshold": thr}


def regime_line(rg: dict) -> str:
    return "｜".join(f"{g} {_pct(x)}" for g, x in rg["per"].items())


def detect(stats: list[DStat], cfg: dict):
    """系列ごとのアラートと市場全体（同時多発）のアラートを作る。s.flags にも記録。"""
    a = cfg.get("alerts", {})
    watch = set(cfg.get("gpus", []))
    alerts: list[Alert] = []
    for s in stats:
        if s.stale or s.stat not in REPORT_STATS or (watch and s.gpu not in watch):
            continue
        sig = series_signals(s, a)
        s.flags = [x.code for x in sig]
        if sig:
            al = Alert(s.key, max(x.level for x in sig), sig, s, s.label)
            if s.thin_supply:
                al.note = "出品数が急減した日のため参考値"
            alerts.append(al)
    # 地域別の系列が出ていれば、同じ事業者×GPU×区分の「最安地域」は重複なので省く
    regional = {(x.stat.source, x.stat.gpu, x.stat.tier) for x in alerts if x.stat.region != "global"}
    alerts = [x for x in alerts if not (x.stat.stat == "best" and (x.stat.source, x.stat.gpu, x.stat.tier) in regional)]
    rg = regime(stats, cfg)
    if rg["code"] != "neutral" and rg["per"]:
        worst = max(rg["per"].values(), key=abs)
        body = f"{rg['text']}（1週間の変化: {regime_line(rg)}）" + (f"。{rg['extra']}" if rg["extra"] else "")
        alerts.append(Alert(f"market#regime_{rg['code']}", 2, [Signal("regime", 2, worst, body)], None, f"世代間の読み：{rg['title']}"))
    br = breadth(stats, a, watch)
    for direction, info in br.items():
        if info["hit"]:
            word = "下落" if direction == "down" else "上昇"
            names = "、".join(f"{s.src} {s.gpu} {_pct(x, 0)}" for s, x in info["members"][:6])
            worst = info["members"][0][1]
            alerts.append(Alert(
                f"market#breadth_{direction}", 3,
                [Signal("breadth", 3, worst, f"{info['n_sources']}事業者・{info['n_series']}系列が同時に1週間で{word}（{names}）")],
                None, f"同時多発・{word}",
            ))
    return alerts, br, rg
