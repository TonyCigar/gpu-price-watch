"""日報の整形と送信。毎朝1通。重要な動きがある日はタイトル先頭と通知の強さで分かるようにする。

  🔴 要警戒 … 今日新たに出た／悪化した重大シグナルあり（スマホ通知は最優先、メールは「重要」）
  🟠 注意   … 注意レベルのシグナルあり（新規、または重大シグナルの継続）
  🟢 平常   … しきい値超えの動きなし

送信先は「環境変数が設定されているもの」だけ。すべて無料:
  GitHub Issue … 追加設定不要。毎日1件。🔴の日のIssueは自分で閉じるまで残る（見落とし防止）
  ntfy … NTFY_TOPIC ／ Slack … SLACK_WEBHOOK_URL ／ Discord … DISCORD_WEBHOOK_URL
  LINE … LINE_CHANNEL_ACCESS_TOKEN + LINE_USER_ID ／ Gmail … GMAIL_USER + GMAIL_APP_PASSWORD（+ ALERT_EMAIL_TO）
"""
from __future__ import annotations

import os
import smtplib
from email.mime.text import MIMEText

from .alerts import DAY, MARK
from .analyze import REPORT_STATS, regime_line
from .common import http

SOURCE_ORDER = ["nebius", "aws", "azure", "vast", "runpod"]
TIER_ORDER = ["spot", "bid", "ondemand"]
SPARK = "▁▂▃▄▅▆▇█"
STATUS = {"new": "🆕新規", "worse": "⤵悪化", "ongoing": "継続"}


# ---- 数値の書式 ------------------------------------------------------------
def usd(x):
    return "—" if x is None else f"${x:,.2f}"


def pct(x, digits=1):
    if x is None:
        return "—"
    return ("+" if x > 0 else "−" if x < 0 else "±") + f"{abs(x) * 100:.{digits}f}%"


def spark(xs: list) -> str:
    vals = [x for x in xs if x is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    out = []
    for x in xs:
        if x is None:
            out.append(" ")
        elif hi - lo < 1e-9:
            out.append(SPARK[3])
        else:
            out.append(SPARK[round((x - lo) / (hi - lo) * (len(SPARK) - 1))])
    return "".join(out).strip()


def _main_series(stats, cfg):
    """日報本文に載せる代表系列（GPU×事業者×区分で1本）。"""
    watch = cfg.get("gpus", [])
    out = {}
    for s in stats:
        if s.stale or s.stat not in REPORT_STATS or s.region != "global" or s.gpu not in watch:
            continue
        if s.source in ("azure", "aws") and s.tier == "ondemand":
            continue  # 定価は動かないので日報では省略（ダッシュボードには表示）
        out.setdefault(s.gpu, []).append(s)
    for g in out:
        out[g].sort(key=lambda s: (SOURCE_ORDER.index(s.source) if s.source in SOURCE_ORDER else 9,
                                   TIER_ORDER.index(s.tier) if s.tier in TIER_ORDER else 9))
    return {g: out[g] for g in watch if g in out}


def _price_head(s) -> str:
    t = usd(s.cur)
    if s.region_label and s.stat == "best":
        t += f"（{s.region_label}）"
    if s.pct_of_list:
        t += f"［定価の{s.pct_of_list * 100:.0f}%］"
    if s.source == "vast" and s.stat == "median" and s.n_cur:
        t += f"［供給{s.n_cur:,.0f}GPU］"
    return t


def eff_level(al) -> int:
    return al.level if al.status != "ongoing" else min(al.level, 2)


def alert_head(al) -> str:
    head = f"{MARK[eff_level(al)]}{STATUS[al.status]}" + (f"{al.days}日目" if al.status != "new" else "")
    name = al.title + (f" {usd(al.stat.cur)}" if al.stat else "")
    return f"{head} {name}"


def alert_body(al) -> str:
    sig = sorted(al.signals, key=lambda x: -x.level)
    t = "・".join(x.text for x in sig)
    return t + (f"（{al.note}）" if al.note else "")


def split_alerts(alerts):
    today = [a for a in alerts if a.level >= 2 and a.status in ("new", "worse")]
    cont = [a for a in alerts if a.level >= 2 and a.status == "ongoing"]
    info = [a for a in alerts if a.level < 2]
    return today, cont, info


def make_title(day, alerts, rday) -> str:
    mark, label = DAY[day]
    t = f"{mark} {label}｜GPU価格 {rday:%m/%d}"
    today, cont, _ = split_alerts(alerts)
    focus = today or cont
    if not focus:
        return t + "｜大きな動きなし"
    a = focus[0]
    if a.key.startswith("market#"):
        t += f"｜{a.title}"
        rest = [x for x in focus[1:] if x.stat]
        if rest:
            s = rest[0].stat
            t += f"・{s.src} {s.gpu} 1週間{pct(s.trend7, 0)}"
    elif a.stat:
        s = a.stat
        key = s.trend7 if s.trend7 is not None else s.d1
        t += f"｜{s.src} {s.gpu} {'1週間' if s.trend7 is not None else '前日比'}{pct(key, 0)}"
    else:
        t += f"｜{a.title}" + ("" if a.key == "data#all" else " 取得エラー")
    if len(focus) > 1:
        t += f" ほか{len(focus) - 1}件"
    return t


# ---- 日報（テキスト） -------------------------------------------------------
def regime_block(rg) -> list[str]:
    if not rg or not rg.get("per"):
        return []
    out = ["■ 世代間の読み（1週間の変化・事業者の中央値）", regime_line(rg), f"→ {rg['title']}" + (f"：{rg['text']}" if rg['text'] else "")]
    if rg.get("extra"):
        out.append(f"  ※{rg['extra']}")
    return out + [""]


def build_report(stats, alerts, day, errors, rday, cfg, rg=None):
    main = _main_series(stats, cfg)
    hour = cfg.get("report", {}).get("hour_jst", 8)
    mark, label = DAY[day]
    today, cont, info = split_alerts(alerts)
    L = [f"{mark} {label}｜GPUレンタル価格 日報 {rday:%Y/%m/%d}（日本時間{hour}時締め）", ""]
    if today:
        L.append("■ 今日のアラート（新規・悪化）")
        for a in today[:8]:
            L += [alert_head(a), f"   {alert_body(a)}"]
        if len(today) > 8:
            L.append(f"…ほか{len(today) - 8}件（ダッシュボード参照）")
        L.append("")
    else:
        L += ["■ 今日のアラート：なし", ""]
    if cont:
        L.append("■ 継続中")
        for a in cont[:8]:
            L.append(f"{alert_head(a)}：{alert_body(a)}")
        if len(cont) > 8:
            L.append(f"…ほか{len(cont) - 8}件")
        L.append("")
    if info:
        L.append("■ 参考")
        for a in info[:5]:
            L.append(f"ℹ️ {a.title}：{alert_body(a)}")
        L.append("")
    L += regime_block(rg)
    if not main:
        L += ["本日分のデータがまだありません（取得エラー、またはGitHub Actionsの実行ログを確認）", ""]
    for gpu, ss in main.items():
        L.append(f"■ {gpu}")
        for s in ss:
            L.append(f"{s.short}  {_price_head(s)}")
            L.append(f"  前日 {pct(s.d1)}｜7日前 {pct(s.d7)}｜28日前 {pct(s.d28)}")
            if s.ma7 is not None:
                ma = f"  7日線 {usd(s.ma7)}（週 {pct(s.ma7_w)}）"
                if s.ma28 is not None:
                    ma += f"｜28日線 {usd(s.ma28)}（乖離 {pct(s.ma_gap)}）"
                L.append(ma)
                sp = spark(s.ma7_path(28))
                if sp:
                    L.append(f"  7日線の推移 {sp}")
        L.append("")
    if cfg.get("dashboard_url"):
        L.append(f"ダッシュボード: {cfg['dashboard_url']}")
    L.append("※スポット＝余剰容量の価格。長期契約・オンデマンド定価とは別の市場です。")
    text = "\n".join(L).strip()
    return make_title(day, alerts, rday), text, build_markdown(stats, alerts, day, main, rday, cfg, rg)


# ---- 日報（Markdown・GitHub用） ----------------------------------------------
def build_markdown(stats, alerts, day, main, rday, cfg, rg=None) -> str:
    hour = cfg.get("report", {}).get("hour_jst", 8)
    mark, label = DAY[day]
    today, cont, info = split_alerts(alerts)
    M = [f"## {mark} {label}｜GPUレンタル価格 日報 {rday:%Y/%m/%d}（日本時間{hour}時締め）", ""]
    if cfg.get("dashboard_url"):
        M += [f"[ダッシュボードを開く]({cfg['dashboard_url']})", ""]
    M.append("### 今日のアラート（新規・悪化）")
    M += [f"- **{alert_head(a)}** — {alert_body(a)}" for a in today] or ["- なし"]
    if cont:
        M += ["", "### 継続中"] + [f"- {alert_head(a)} — {alert_body(a)}" for a in cont]
    if info:
        M += ["", "### 参考"] + [f"- ℹ️ {a.title} — {alert_body(a)}" for a in info[:8]]
    M.append("")
    if rg and rg.get("per"):
        M += ["### 世代間の読み（1週間の変化・事業者の中央値）",
              "| " + " | ".join(rg["per"]) + " |", "|" + "--:|" * len(rg["per"]),
              "| " + " | ".join(pct(x) for x in rg["per"].values()) + " |", "",
              f"**{rg['title']}**" + (f" — {rg['text']}" if rg["text"] else "") + (f"（{rg['extra']}）" if rg.get("extra") else ""), ""]
    for gpu, ss in main.items():
        M += [f"### {gpu}", "",
              "| 系列 | 当日 | 前日比 | 7日前比 | 28日前比 | 7日線 | 7日線の週間変化 | 28日線 | 乖離 | 7日線の推移(28日) |",
              "|---|--:|--:|--:|--:|--:|--:|--:|--:|---|"]
        for s in ss:
            M.append(f"| {s.short} | {_price_head(s)} | {pct(s.d1)} | {pct(s.d7)} | {pct(s.d28)} | {usd(s.ma7)} | {pct(s.ma7_w)} | {usd(s.ma28)} | {pct(s.ma_gap)} | `{spark(s.ma7_path(28))}` |")
        M.append("")
    M.append("> 🔴要警戒＝今日新たに出た／悪化した重大シグナル。🟠注意＝注意レベル、または重大シグナルの継続。乖離＝7日線÷28日線−1。")
    return "\n".join(M)


# ---- 送信 ------------------------------------------------------------------
def _env(*names):
    vals = [os.environ.get(n, "").strip() for n in names]
    return vals if all(vals) else None


def send(title: str, text: str, markdown: str, day: int, cfg: dict, dry_run: bool = False) -> list[str]:
    nc = cfg.get("notify", {})
    targets = []
    if (v := _env("NTFY_TOPIC")):
        targets.append(("ntfy", lambda: _ntfy(v[0], title, text, day, cfg)))
    if (v := _env("SLACK_WEBHOOK_URL")):
        ping = "<!channel> " if day >= 3 and nc.get("slack_mention_on_red", False) else ""
        targets.append(("slack", lambda: _post(v[0], {"text": f"{ping}*{title}*\n{text}"})))
    if (v := _env("DISCORD_WEBHOOK_URL")):
        ping = "@everyone " if day >= 3 and nc.get("discord_mention_on_red", False) else ""
        targets.append(("discord", lambda: _post(v[0], {"content": f"{ping}**{title}**\n{text}"[:1990]})))
    if (v := _env("LINE_CHANNEL_ACCESS_TOKEN", "LINE_USER_ID")):
        targets.append(("line", lambda: _line(v[0], v[1], text)))
    if (v := _env("GMAIL_USER", "GMAIL_APP_PASSWORD")):
        targets.append(("gmail", lambda: _gmail(v[0], v[1], os.environ.get("ALERT_EMAIL_TO") or v[0], title, text, day)))
    gi = nc.get("github_issue", True)  # true=毎日 / "red_only"=🔴の日だけ / false=使わない
    if gi and not (gi == "red_only" and day < 3) and _env("GITHUB_TOKEN", "GITHUB_REPOSITORY"):
        targets.append(("github_issue", lambda: _issue(title, markdown, day)))
    done = []
    for name, fn in targets:
        if dry_run:
            done.append(f"{name}(dry-run)")
            continue
        try:
            fn()
            done.append(name)
        except Exception as e:  # noqa: BLE001
            print(f"[notify] {name} failed: {e}")
    return done


def _post(url, payload):
    r = http().post(url, json=payload, timeout=20)
    r.raise_for_status()


def _ntfy(topic, title, text, day, cfg):
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    prio = {3: 5, 2: 4}.get(day, 3)  # 🔴は最優先（長い振動・おやすみモードでも鳴る設定が可能）
    tag = {3: "rotating_light", 2: "warning"}.get(day, "white_check_mark")
    payload = {"topic": topic, "title": title, "message": text[:3900], "priority": prio, "tags": [tag]}
    if cfg.get("dashboard_url"):
        payload["click"] = cfg["dashboard_url"]
    _post(server, payload)


def _line(token, user_id, text):
    r = http().post(
        "https://api.line.me/v2/bot/message/push",
        headers={"Authorization": f"Bearer {token}"},
        json={"to": user_id, "messages": [{"type": "text", "text": text[:4900]}]},
        timeout=20,
    )
    r.raise_for_status()


def _gmail(user, app_password, to, title, body, day):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = title, user, to
    if day >= 3:
        msg["X-Priority"], msg["Importance"] = "1", "High"
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, app_password)
        s.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())


LEVEL_LABEL = {3: ("要警戒", "d73a4a"), 2: ("注意", "fbca04"), 0: ("平常", "0e8a16"), 1: ("平常", "0e8a16")}


def _issue(title, body, day):
    repo = os.environ["GITHUB_REPOSITORY"]
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER") or repo.split("/")[0]
    api = f"https://api.github.com/repos/{repo}"
    h = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
    s = http()
    lvl, color = LEVEL_LABEL[day]
    for name, c in (("gpu-daily", "1f6feb"), (lvl, color)):
        s.post(f"{api}/labels", headers=h, json={"name": name, "color": c}, timeout=20)  # 既存なら422で無視
    # 前日までの日報Issueは閉じる。ただし🔴要警戒のIssueは自分で閉じるまで残す（見落とし防止）
    r = s.get(f"{api}/issues", headers=h, params={"labels": "gpu-daily", "state": "open", "per_page": 50}, timeout=20)
    if r.ok:
        for it in r.json():
            if not any(lb.get("name") == "要警戒" for lb in it.get("labels", [])):
                s.patch(f"{api}/issues/{it['number']}", headers=h, json={"state": "closed"}, timeout=20)
    r = s.post(f"{api}/issues", headers=h, json={"title": title, "body": f"{body}\n\ncc @{owner}", "labels": ["gpu-daily", lvl]}, timeout=20)
    r.raise_for_status()
