"""
Weather Underground PWS から観測値を自動取得し、蒸発散量（FAO-56 時間単位
ペンマン・モンティース式）を計算して CSV に記録するスクリプト。

標準ライブラリのみで動きます（Python 3.8 以上）。

使い方（Windows の場合）:
  1. 環境変数 WU_API_KEY に API キーを設定する（または --key で渡す）
       setx WU_API_KEY "あなたのキー"
  2. 常時実行:      python wu_et.py
     1回だけ実行:   python wu_et.py --once
     過去日の計算:  python wu_et.py --date 2026-12-03

設定: 同じフォルダの settings.json に out（保存先）、kc、wind_height などを
書いておくと既定値になります（コマンドラインの指定が優先）。

出力（--out フォルダ。既定はこのスクリプトと同じ場所の data フォルダ）:
  蒸発散量.html           今日の気象と蒸発散量のグラフ（ブラウザで開くと5分ごとに再読み込み）
  日別/YYYY-MM-DD.html    各日のグラフ
  <局ID>_YYYY-MM-DD.csv   その日の1時間ごとの集計
  <局ID>_daily.csv        日ごとの合計（蒸発散量・最高/最低気温・降水量など）
動作ログ wu_et.log はこのスクリプトと同じフォルダに書きます。
保存先（共有フォルダなど）に接続できないときは、次の周期で再試行します。
"""
import argparse
import csv
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.weather.com/v2/pws"
BACKFILL_DAYS = 7  # 起動時にさかのぼって埋める日数
D2R = math.pi / 180


# ---------------------------------------------------------------- 計算 ----
def sat_vp(t):
    """飽和水蒸気圧 kPa"""
    return 0.6108 * math.exp(17.27 * t / (t + 237.3))


def sun(site, d, h_mid, t1):
    """区間 t1 時間の大気外日射 Ra（MJ/m²/h）と区間中央の太陽高度（rad）"""
    j = d.timetuple().tm_yday
    phi = site["lat"] * D2R
    dr = 1 + 0.033 * math.cos(2 * math.pi * j / 365)
    dl = 0.409 * math.sin(2 * math.pi * j / 365 - 1.39)
    b = 2 * math.pi * (j - 81) / 364
    sc = 0.1645 * math.sin(2 * b) - 0.1255 * math.cos(b) - 0.025 * math.sin(b)
    lz = (360 - 15 * site["tz"]) % 360
    lm = (360 - site["lon"]) % 360
    w = math.pi / 12 * ((h_mid + 0.06667 * (lz - lm) + sc) - 12)
    ws = math.acos(max(-1.0, min(1.0, -math.tan(phi) * math.tan(dl))))
    w1 = max(-ws, min(ws, w - math.pi * t1 / 24))
    w2 = max(-ws, min(ws, w + math.pi * t1 / 24))
    ra = 12 * 60 / math.pi * 0.082 * dr * (
        (w2 - w1) * math.sin(phi) * math.sin(dl)
        + math.cos(phi) * math.cos(dl) * (math.sin(w2) - math.sin(w1)))
    beta = math.asin(math.sin(phi) * math.sin(dl)
                     + math.cos(phi) * math.cos(dl) * math.cos(w))
    return max(0.0, ra) / t1, beta


def eto_rate(site, o, d, h_mid, t1, prev_ratio):
    """ETo 速度（mm/h）。o: t, td, rh, u(m/s), rs(W/m²)"""
    t = o["t"]
    p = 101.3 * ((293 - 0.0065 * site["elev"]) / 293) ** 5.26
    g = 0.000665 * p
    es = sat_vp(t)
    ea = sat_vp(o["td"]) if o.get("td") is not None else o["rh"] / 100 * es
    delta = 4098 * es / (t + 237.3) ** 2
    zw = site["zw"]
    u2 = o["u"] if abs(zw - 2) < 1e-6 else o["u"] * 4.87 / math.log(67.8 * zw - 5.42)
    u2 = max(0.0, u2)
    ra, beta = sun(site, d, h_mid, t1)
    rs = max(0.0, o.get("rs") or 0.0) * 0.0036
    rso = (0.75 + 2e-5 * site["elev"]) * ra
    measured = beta > 0.3 and rso > 0
    ratio = min(1.0, max(0.3, rs / rso)) if measured else prev_ratio
    tk = t + 273.16
    rnl = 2.043e-10 * tk ** 4 * (0.34 - 0.14 * math.sqrt(max(0.0, ea))) * (1.35 * ratio - 0.35)
    rn = 0.77 * rs - rnl
    gflux = (0.1 if beta > 0 else 0.5) * rn
    eto = (0.408 * delta * (rn - gflux) + g * 37 / (t + 273) * u2 * (es - ea)) / (
        delta + g * (1 + 0.34 * u2))
    return {"eto": eto, "rn": rn, "vpd": es - ea, "u2": u2, "ratio": ratio,
            "measured": measured, "beta_deg": beta / D2R}


# ------------------------------------------------------------ データ取得 ----
_last_call = [0.0]
MIN_GAP = 2.2  # API の回数制限（1分30回）を超えないよう、問い合わせの間隔をあける


def fetch(path, params, key, retries=4):
    gap = time.time() - _last_call[0]
    if gap < MIN_GAP:
        time.sleep(MIN_GAP - gap)
    _last_call[0] = time.time()
    q = dict(params, format="json", units="m", numericPrecision="decimal", apiKey=key)
    url = f"{API}/{path}?{urllib.parse.urlencode(q)}"
    for i in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                if r.status == 204:
                    return {"observations": []}
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError("APIキーが無効です（HTTP %d）" % e.code)
            if e.code == 204:
                return {"observations": []}
            if e.code == 429:  # 回数制限にかかったら1分待つ
                time.sleep(60)
            err = e
        except Exception as e:  # ネットワーク断など
            err = e
        time.sleep(5 * (i + 1))
    raise RuntimeError(f"取得失敗: {err}")


def norm(ob):
    """API の1観測を共通形式に（摂氏・m/s・W/m²・hPa・mm）"""
    m = ob.get("metric") or {}

    def pick(d, *ks):
        for k in ks:
            if d.get(k) is not None:
                return float(d[k])
        return None

    def ms(v):
        return v / 3.6 if v is not None else None

    pmax, pmin = pick(m, "pressureMax", "pressure"), pick(m, "pressureMin", "pressure")
    t = pick(m, "temp", "tempAvg")
    return {
        "time": datetime.strptime(ob["obsTimeLocal"], "%Y-%m-%d %H:%M:%S"),
        "t": t, "tmax": pick(m, "tempHigh", "temp"), "tmin": pick(m, "tempLow", "temp"),
        "td": pick(m, "dewpt", "dewptAvg"),
        "rh": pick(ob, "humidity", "humidityAvg"),
        "u": ms(pick(m, "windSpeed", "windspeedAvg")),
        "gust": ms(pick(m, "windGust", "windgustHigh")),
        "wdir": pick(ob, "winddir", "winddirAvg"),
        "rs": pick(ob, "solarRadiation", "solarRadiationHigh"),
        "p": (pmax + pmin) / 2 if pmax is not None and pmin is not None else None,
        "ptot": pick(m, "precipTotal"),
        "lat": ob.get("lat"), "lon": ob.get("lon"),
    }


def day_series(site, obs, day):
    """1日分の観測（5分ごと）から区間ごとの ETo を積算"""
    rows, prev, ratio, cum = [], None, site["fcd_night"], 0.0
    for ob in sorted((norm(o) for o in obs), key=lambda n: n["time"]):
        if ob["time"].date() != day or ob["t"] is None or ob["u"] is None:
            continue
        if ob["td"] is None and ob["rh"] is None:
            continue
        h = ob["time"].hour + ob["time"].minute / 60 + ob["time"].second / 3600
        dt = 5 / 60 if prev is None else min(1.0, max(1 / 60, h - prev))
        prev = h
        r = eto_rate(site, ob, day, h - dt / 2, dt, ratio)
        if r["measured"]:
            ratio = r["ratio"]
        mm = max(0.0, r["eto"]) * dt
        cum += mm
        rows.append(dict(ob, rate=max(0.0, r["eto"]), mm=mm, cum=cum))
    return rows


DIRS = ["北", "北北東", "北東", "東北東", "東", "東南東", "南東", "南南東",
        "南", "南南西", "南西", "西南西", "西", "西北西", "北西", "北北西"]


def hourly(rows):
    """5分ごとの計算結果を 0〜23 時の1時間ごとに集計（データのない時間は None）"""
    def avg(xs):
        xs = [x for x in xs if x is not None]
        return sum(xs) / len(xs) if xs else None

    def mx(xs, f=max):
        xs = [x for x in xs if x is not None]
        return f(xs) if xs else None

    out, rain_prev, cum = [], 0.0, 0.0
    for hr in range(24):
        b = [r for r in rows if r["time"].hour == hr]
        if not b:
            out.append(None)
            continue
        tot = mx([r["ptot"] for r in b])
        rain = None
        if tot is not None:
            rain = max(0.0, tot - rain_prev)
            rain_prev = tot
        dirs = [r["wdir"] for r in b if r["wdir"] is not None]
        wdir = None
        if dirs:
            s = sum(math.sin(d * D2R) for d in dirs)
            c = sum(math.cos(d * D2R) for d in dirs)
            wdir = (math.atan2(s, c) / D2R) % 360
        et = sum(r["mm"] for r in b)
        cum = b[-1]["cum"]
        out.append({
            "h": hr, "et": et, "cum": cum,
            "t": avg(r["t"] for r in b), "tmax": mx(r["tmax"] for r in b),
            "tmin": mx((r["tmin"] for r in b), min), "td": avg(r["td"] for r in b),
            "rh": avg(r["rh"] for r in b), "u": avg(r["u"] for r in b),
            "gust": mx(r["gust"] for r in b), "wdir": wdir,
            "rs": avg(r["rs"] for r in b), "p": avg(r["p"] for r in b), "rain": rain,
            "n": len(b), "last": b[-1]["time"].strftime("%H:%M"),
        })
    return out


def r_(v, d):
    return None if v is None else round(v, d)


def hourly_csv_rows(day, hrs, kc):
    rows = []
    for x in hrs:
        if not x:
            continue
        rows.append({
            "時刻": f"{day.isoformat()} {x['h']:02d}:00",
            "蒸発散量_mm": r_(x["et"], 3), "蒸発散量累計_mm": r_(x["cum"], 2),
            "ETc累計_mm": r_(x["cum"] * kc, 2),
            "気温_C": r_(x["t"], 1), "最高気温_C": r_(x["tmax"], 1), "最低気温_C": r_(x["tmin"], 1),
            "露点_C": r_(x["td"], 1), "湿度_%": r_(x["rh"], 0),
            "風速_ms": r_(x["u"], 1), "最大瞬間風速_ms": r_(x["gust"], 1),
            "風向": DIRS[int((x["wdir"] + 11.25) // 22.5) % 16] if x["wdir"] is not None else None,
            "日射量_Wm2": r_(x["rs"], 0), "降水量_mm": r_(x["rain"], 1), "気圧_hPa": r_(x["p"], 1),
            "観測数": x["n"],
        })
    return rows


# -------------------------------------------------------------- 出力 ----
DAILY_FIELDS = ["日付", "ETo_mm", "ETc_mm", "Kc", "最高気温_C", "最低気温_C",
                "降水量_mm", "最大瞬間風速_ms", "観測数", "最終観測", "状態"]


def mark_nodata(path, day):
    data = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            data = {r["日付"]: r for r in csv.DictReader(f)}
    if day.isoformat() in data:
        return
    data[day.isoformat()] = {"日付": day.isoformat(), "状態": "データなし"}
    write_csv(path, [data[k] for k in sorted(data)], DAILY_FIELDS)


def write_csv(path, rows, fields=None):
    if not rows:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:  # Excel で文字化けしないよう BOM 付き
        w = csv.DictWriter(f, fieldnames=fields or list(rows[0].keys()), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    replace_file(tmp, path)


def replace_file(tmp, path):
    for _ in range(5):  # Excel で開いている間は置き換えできないので少し待つ
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(3)
    logging.warning("%s を更新できません（Excel で開いていませんか？）", path)


def upsert_daily(path, day, rows, hrs, site, complete):
    data = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                data[r["日付"]] = r
    hs = [x for x in hrs if x]
    vals = lambda k: [x[k] for x in hs if x[k] is not None]
    last = rows[-1]
    data[day.isoformat()] = {
        "日付": day.isoformat(), "ETo_mm": f"{last['cum']:.2f}",
        "ETc_mm": f"{last['cum'] * site['kc']:.2f}", "Kc": site["kc"],
        "最高気温_C": f"{max(vals('tmax')):.1f}" if vals("tmax") else "",
        "最低気温_C": f"{min(vals('tmin')):.1f}" if vals("tmin") else "",
        "降水量_mm": f"{sum(vals('rain')):.1f}" if vals("rain") else "",
        "最大瞬間風速_ms": f"{max(vals('gust')):.1f}" if vals("gust") else "",
        "観測数": len(rows), "最終観測": last["time"].strftime("%Y-%m-%d %H:%M"),
        "状態": "確定" if complete else "途中",
    }
    out_rows = [data[k] for k in sorted(data)]
    write_csv(path, out_rows, DAILY_FIELDS)
    return out_rows


PAGE = r"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
__REFRESH__<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title><style>
:root{--bg:#f4f5ef;--ink:#17221a;--mut:#5b675e;--line:#dfe2d6;--card:#fff;--turf:#1f4d2b;--g2:#2c6a3c;--red:#d0472f;--blue:#2f7fcf;--sky:#8cc4ee;--sun:#e9a21a;--gray:#7c8a80}
*{box-sizing:border-box;min-width:0}
body{margin:0;font:16px/1.55 "Yu Gothic UI","Meiryo","Hiragino Sans",sans-serif;background:var(--bg);color:var(--ink)}
.wrap{max-width:1200px;margin:0 auto;padding:20px max(3vw,14px) 40px}
.nav{display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;margin-bottom:12px}
.nav a{color:var(--turf);font-weight:700;text-decoration:none;padding:8px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card)}
.nav a.off{visibility:hidden}
.top{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:8px;font-size:15px;color:var(--mut)}.top a{color:var(--turf);font-weight:700}
h1{font-size:26px;margin:0;line-height:1.25;text-align:center;flex:1 1 280px}h1 small{display:block;font-size:17px;font-weight:400;color:var(--mut)}
.hero{background:var(--turf);color:#fff;border-radius:16px;padding:22px 26px;display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,2fr);gap:20px;align-items:center}
.lab{font-size:15px;opacity:.85}.big{font-size:clamp(56px,8vw,88px);font-weight:700;line-height:1.05;white-space:nowrap}
.big small{font-size:.35em;font-weight:400}
.tiles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.tile{background:rgba(255,255,255,.1);border-radius:10px;padding:10px 12px}.tile b{display:block;font-size:24px;white-space:nowrap}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-top:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card.wide{grid-column:1/-1}
.hd{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:baseline}
.hd h2{font-size:18px;margin:0}.hd span{color:var(--mut);font-size:14px;white-space:nowrap}
.leg{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--mut);margin:4px 0}
.leg i{display:inline-block;width:14px;height:10px;border-radius:2px;margin-right:5px;vertical-align:middle}
.fig{position:relative;height:220px}.fig svg{position:absolute;inset:0;width:100%;height:100%;overflow:visible}
.tip{position:absolute;pointer-events:none;background:#17221a;color:#fff;font-size:13px;padding:6px 9px;border-radius:6px;white-space:nowrap;display:none;z-index:2}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}th{color:var(--mut);font-weight:400;position:sticky;top:0;background:var(--card)}
td:first-child,th:first-child{text-align:left}
.days td.b{width:55%}.days td.b div{height:14px;background:var(--g2);border-radius:3px}.days a{color:var(--turf)}
.note{font-size:13px;color:var(--mut);margin-top:16px}
@media(max-width:760px){.hero{grid-template-columns:minmax(0,1fr)}.grid{grid-template-columns:minmax(0,1fr)}.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style></head><body><div class="wrap">
__TOP__<div class="nav"><a href="__PREV__" class="__PREVC__">← 前の日</a><h1>__H1__</h1><a href="__NEXT__" class="__NEXTC__">次の日 →</a></div>
<div class="hero"><div><div class="lab">蒸発散量（1日の合計）　__ASOF__</div><div class="big">__ETTOT__<small> mm</small></div><div>__ETC__</div></div>
<div class="tiles" id="tiles"></div></div>
<div class="grid">
<div class="card wide"><div class="hd"><h2>蒸発散量（1時間ごと）</h2><span id="s_et"></span></div>
<div class="leg"><span><i style="background:var(--g2)"></i>1時間の蒸発散量（mm）</span><span><i style="background:var(--blue);height:3px"></i>累計（mm・右目盛）</span></div><div class="fig" id="c_et"></div></div>
<div class="card"><div class="hd"><h2>気温・露点</h2><span id="s_t"></span></div>
<div class="leg"><span><i style="background:#f3c3b8"></i>最高〜最低</span><span><i style="background:var(--red);height:3px"></i>気温（°C）</span><span><i style="background:var(--blue);height:3px"></i>露点（°C）</span></div><div class="fig" id="c_t"></div></div>
<div class="card"><div class="hd"><h2>湿度</h2><span id="s_rh"></span></div>
<div class="leg"><span><i style="background:var(--sky)"></i>相対湿度（%）</span></div><div class="fig" id="c_rh"></div></div>
<div class="card"><div class="hd"><h2>風速</h2><span id="s_u"></span></div>
<div class="leg"><span><i style="background:var(--gray)"></i>平均風速（m/s）</span><span><i style="background:var(--red);height:3px"></i>最大瞬間風速（m/s）</span></div><div class="fig" id="c_u"></div></div>
<div class="card"><div class="hd"><h2>日射量</h2><span id="s_rs"></span></div>
<div class="leg"><span><i style="background:var(--sun)"></i>日射量（W/m²）</span></div><div class="fig" id="c_rs"></div></div>
<div class="card"><div class="hd"><h2>降水量</h2><span id="s_rain"></span></div>
<div class="leg"><span><i style="background:var(--blue)"></i>1時間の降水量（mm）</span></div><div class="fig" id="c_rain"></div></div>
<div class="card"><div class="hd"><h2>気圧</h2><span id="s_p"></span></div>
<div class="leg"><span><i style="background:var(--g2);height:3px"></i>海面気圧（hPa）</span></div><div class="fig" id="c_p"></div></div>
<div class="card wide"><div class="hd"><h2>1時間ごとの値</h2></div><div class="scroll" style="max-height:520px"><table id="tbl"></table></div></div>
__DAYS__
</div>
<div class="note">__STATION__ ・ 蒸発散量は基準蒸発散量 ETo（FAO-56 ペンマン・モンティース式）・ 日射量は5分ごとの最大値の平均 ・ __UPDATED__</div>
</div>
<script>
{
const D=__DATA__;
const H=D.hours;
const f=(v,d)=>v==null?'–':v.toFixed(d);
const vals=k=>H.filter(x=>x&&x[k]!=null).map(x=>x[k]);
const sum=a=>a.reduce((s,v)=>s+v,0), mx=a=>a.length?Math.max(...a):null, mn=a=>a.length?Math.min(...a):null;
const at=(a,k,fn)=>{let b=null;for(const x of H)if(x&&x[k]!=null&&(b==null||fn(x[k],b[k])))b=x;return b};
const set=(id,t)=>{document.getElementById(id).textContent=t};
{
const hi=at(H,'tmax',(a,b)=>a>b),lo=at(H,'tmin',(a,b)=>a<b),g=at(H,'gust',(a,b)=>a>b);
const tiles=[['最高気温',hi?f(hi.tmax,1)+' °C':'–',hi?hi.h+'時台':''],['最低気温',lo?f(lo.tmin,1)+' °C':'–',lo?lo.h+'時台':''],
 ['降水量',vals('rain').length?f(sum(vals('rain')),1)+' mm':'–',''],['平均湿度',vals('rh').length?f(sum(vals('rh'))/vals('rh').length,0)+' %':'–',''],
 ['最大瞬間風速',g?f(g.gust,1)+' m/s':'–',g?g.h+'時台':''],['日射の最大',vals('rs').length?f(mx(vals('rs')),0)+' W/m²':'–','1時間平均']];
const el=document.getElementById('tiles');
for(const [a,b,c] of tiles){const d=document.createElement('div');d.className='tile';d.innerHTML='<span></span><b></b><span style="font-size:13px;opacity:.8"></span>';
 d.children[0].textContent=a;d.children[1].textContent=b;d.children[2].textContent=c;el.appendChild(d)}
const pk=at(H,'et',(a,b)=>a>b);
set('s_et',pk&&pk.et>0?'最大 '+f(pk.et,3)+' mm（'+pk.h+'時台）':'');
set('s_t',hi&&lo?'最高 '+f(hi.tmax,1)+'°C ／ 最低 '+f(lo.tmin,1)+'°C':'');
set('s_rh',vals('rh').length?'最低 '+f(mn(vals('rh')),0)+'% ／ 最高 '+f(mx(vals('rh')),0)+'%':'');
set('s_u',g?'最大瞬間 '+f(g.gust,1)+' m/s':'');
set('s_rs',vals('rs').length?'最大 '+f(mx(vals('rs')),0)+' W/m²':'');
set('s_rain',vals('rain').length?'合計 '+f(sum(vals('rain')),1)+' mm':'');
set('s_p',vals('p').length?f(mn(vals('p')),1)+' 〜 '+f(mx(vals('p')),1)+' hPa':'');
}
const NS='http://www.w3.org/2000/svg';
function chart(id,o){
 const box=document.getElementById(id),svg=document.createElementNS(NS,'svg'),tip=document.createElement('div');
 tip.className='tip';box.append(svg,tip);
 const dom=(keys,zero,fix)=>{if(fix)return[fix[0],fix[1],(fix[1]-fix[0])/4];let a=[];for(const k of keys)a=a.concat(vals(k));
  if(!a.length)return[0,1];let lo=Math.min(...a),hi=Math.max(...a);if(zero)lo=Math.min(0,lo);
  if(o.minSpan&&hi-lo<o.minSpan){const c=zero?lo+o.minSpan/2:(hi+lo)/2;hi=Math.max(hi,c+o.minSpan/2);if(!zero)lo=c-o.minSpan/2}
  if(hi===lo){hi+=1;if(!zero)lo-=1}const pad=(hi-lo)*.05;return nice(zero&&lo>=0?0:lo-pad,hi+pad)};
 const nice=(lo,hi)=>{const r=(hi-lo)/4,m=10**Math.floor(Math.log10(r)),st=[1,2,2.5,5,10].map(k=>k*m).find(k=>k>=r);
  return[Math.floor(lo/st+1e-9)*st,Math.ceil(hi/st-1e-9)*st,st]};
 const lbl=(v,st)=>{const d=Math.max(0,(String(+st.toPrecision(6)).split('.')[1]||'').length);const t=v.toFixed(d);return /^-0(\.0+)?$/.test(t)?t.slice(1):t};
 const draw=()=>{
  const W=box.clientWidth,Hh=box.clientHeight,sm=W<520,pl=46,pr=o.right?46:10,pt=8,pb=24,iw=W-pl-pr,ih=Hh-pt-pb;
  const L=dom(o.left,o.zero,o.fix),R=o.right?dom([o.right.key],true):null;
  const X=h=>pl+(h+.5)/24*iw,Y=(v,d)=>pt+ih-(v-d[0])/(d[1]-d[0])*ih,cw=iw/24;
  let s='';
  for(let v=L[0];v<=L[1]+L[2]/2;v+=L[2]){const y=Y(v,L);
   s+=`<line x1="${pl}" x2="${pl+iw}" y1="${y}" y2="${y}" stroke="#000" stroke-opacity=".07"/><text x="${pl-6}" y="${y+4}" text-anchor="end" font-size="11" fill="#5b675e">${lbl(v,L[2])}</text>`}
  if(R)for(let v=R[0];v<=R[1]+R[2]/2;v+=R[2])s+=`<text x="${pl+iw+6}" y="${Y(v,R)+4}" font-size="11" fill="#2f7fcf">${lbl(v,R[2])}</text>`;
  for(let h=0;h<24;h+=sm?6:3)s+=`<text x="${pl+h/24*iw}" y="${Hh-6}" text-anchor="middle" font-size="11" fill="#5b675e">${h}時</text>`;
  s+=`<text x="${pl+iw}" y="${Hh-6}" text-anchor="end" font-size="11" fill="#5b675e">24時</text>`;
  if(o.range)for(const x of H)if(x&&x.tmax!=null)s+=`<rect x="${X(x.h)-cw*.3}" y="${Y(x.tmax,L)}" width="${cw*.6}" height="${Math.max(1,Y(x.tmin,L)-Y(x.tmax,L))}" fill="#f3c3b8" rx="2"/>`;
  for(const b of o.bars||[])for(const x of H)if(x&&x[b.key]!=null){const y0=Y(Math.max(L[0],0),L),y=Y(x[b.key],L);
   s+=`<rect x="${X(x.h)-cw*.36}" y="${Math.min(y,y0)}" width="${cw*.72}" height="${Math.max(x[b.key]>0?1:0,Math.abs(y0-y))}" fill="${b.color}" rx="2"/>`}
  const line=(k,c,d,w)=>{let p='',up=false;for(let h=0;h<24;h++){const x=H[h];if(x&&x[k]!=null){p+=(up?'L':'M')+X(h).toFixed(1)+','+Y(x[k],d).toFixed(1);up=true}else up=false}
   return p?`<path d="${p}" fill="none" stroke="${c}" stroke-width="${w||2.5}" stroke-linejoin="round"/>`+H.filter(x=>x&&x[k]!=null).map(x=>`<circle cx="${X(x.h)}" cy="${Y(x[k],d)}" r="2.6" fill="${c}"/>`).join(''):''};
  for(const l of o.lines||[])s+=line(l.key,l.color,L);
  if(R)s+=line(o.right.key,'#2f7fcf',R);
  s+=`<line id="${id}_g" x1="0" x2="0" y1="${pt}" y2="${pt+ih}" stroke="#17221a" stroke-opacity=".35" style="display:none"/>`;
  svg.innerHTML=s;
  svg.onmousemove=e=>{const r=svg.getBoundingClientRect(),h=Math.floor((e.clientX-r.left-pl)/iw*24),x=H[h],g=svg.querySelector('line:last-of-type');
   if(h<0||h>23||!x){tip.style.display='none';g.style.display='none';return}
   g.setAttribute('x1',X(h));g.setAttribute('x2',X(h));g.style.display='';
   tip.textContent=h+'時台　'+o.tip(x);tip.style.display='block';
   const tx=Math.min(Math.max(0,X(h)-tip.offsetWidth/2),W-tip.offsetWidth);tip.style.left=tx+'px';tip.style.top='-6px'};
  svg.onmouseleave=()=>{tip.style.display='none';const g=svg.querySelector('line:last-of-type');if(g)g.style.display='none'};
 };
 const ro=new ResizeObserver(draw);ro.observe(box);
}
chart('c_et',{left:['et'],zero:true,minSpan:.02,dec:3,bars:[{key:'et',color:'#2c6a3c'}],right:{key:'cum',dec:1},tip:x=>'蒸発散量 '+f(x.et,3)+' mm ／ 累計 '+f(x.cum,2)+' mm'});
chart('c_t',{left:['tmax','tmin','td'],minSpan:4,dec:0,range:true,lines:[{key:'td',color:'#2f7fcf'},{key:'t',color:'#d0472f'}],tip:x=>'気温 '+f(x.t,1)+'°C（'+f(x.tmin,1)+'〜'+f(x.tmax,1)+'）露点 '+f(x.td,1)+'°C'});
chart('c_rh',{left:['rh'],fix:[0,100],bars:[{key:'rh',color:'#8cc4ee'}],tip:x=>'湿度 '+f(x.rh,0)+'%'});
chart('c_u',{left:['u','gust'],zero:true,minSpan:3,dec:0,bars:[{key:'u',color:'#7c8a80'}],lines:[{key:'gust',color:'#d0472f'}],tip:x=>'平均 '+f(x.u,1)+' m/s ／ 最大瞬間 '+f(x.gust,1)+' m/s'});
chart('c_rs',{left:['rs'],zero:true,minSpan:100,bars:[{key:'rs',color:'#e9a21a'}],tip:x=>'日射量 '+f(x.rs,0)+' W/m²'});
chart('c_rain',{left:['rain'],zero:true,minSpan:1,dec:1,bars:[{key:'rain',color:'#2f7fcf'}],tip:x=>'降水量 '+f(x.rain,1)+' mm'});
chart('c_p',{left:['p'],minSpan:4,dec:0,lines:[{key:'p',color:'#2c6a3c'}],tip:x=>'気圧 '+f(x.p,1)+' hPa'});
{
const DIRS=['北','北北東','北東','東北東','東','東南東','南東','南南東','南','南南西','南西','西南西','西','西北西','北西','北北西'];
const cols=[['時刻',x=>x.h+'時台'],['蒸発散量 mm',x=>f(x.et,3)],['累計 mm',x=>f(x.cum,2)],['気温 °C',x=>f(x.t,1)],['最高',x=>f(x.tmax,1)],['最低',x=>f(x.tmin,1)],
 ['露点 °C',x=>f(x.td,1)],['湿度 %',x=>f(x.rh,0)],['風速 m/s',x=>f(x.u,1)],['瞬間 m/s',x=>f(x.gust,1)],['風向',x=>x.wdir==null?'–':DIRS[Math.floor((x.wdir+11.25)/22.5)%16]],
 ['日射 W/m²',x=>f(x.rs,0)],['降水 mm',x=>f(x.rain,1)],['気圧 hPa',x=>f(x.p,1)]];
const t=document.getElementById('tbl'),hr=t.insertRow();
for(const [n] of cols){const th=document.createElement('th');th.textContent=n;hr.appendChild(th)}
for(const x of H){if(!x)continue;const r=t.insertRow();for(const [,fn] of cols)r.insertCell().textContent=fn(x)}
}
}
</script></body></html>"""


def write_html(out, site, day, rows, hrs, daily, today):
    """日本語のグラフページ。今日の分は 蒸発散量.html、各日は 日別/YYYY-MM-DD.html"""
    import html as H
    last = rows[-1]
    data = {"hours": [None if x is None else {k: (round(v, 4) if isinstance(v, float) else v)
                                              for k, v in x.items() if k != "last"} for x in hrs]}
    daily = [d for d in daily if d.get("ETo_mm")]  # 「データなし」の日は除く
    days = sorted(d["日付"] for d in daily)
    iso = day.isoformat()
    i = days.index(iso) if iso in days else len(days) - 1
    prev_d = days[i - 1] if i > 0 else None
    next_d = days[i + 1] if i + 1 < len(days) else (today.isoformat() if day < today else None)
    asof = (last["time"].strftime("%H:%M") + " 時点") if day == today else "確定"
    kc = site["kc"]
    etc = f"作物係数 {kc} を掛けた ETc：<b>{last['cum'] * kc:.2f} mm</b>" if kc != 1 else ""

    def page(prefix_day, prefix_top, refresh):
        def link(d):
            if d is None:
                return "#", "off"
            if d == today.isoformat():
                return prefix_top + "蒸発散量.html", ""
            return prefix_day + d + ".html", ""
        pv, pc = link(prev_d)
        nx, nc = link(next_d)
        past = [d for d in daily if d["日付"] < today.isoformat()][-14:]
        days_html = ""
        if refresh and past:
            m = max([float(d["ETo_mm"]) for d in past] + [0.5])
            trs = "".join(
                f'<tr><td><a href="{prefix_day}{H.escape(d["日付"])}.html">{H.escape(d["日付"][5:].replace("-", "/"))}</a></td>'
                f'<td class="b"><div style="width:{float(d["ETo_mm"]) / m * 100:.1f}%"></div></td>'
                f'<td>{float(d["ETo_mm"]):.2f} mm</td><td>{H.escape(d.get("最高気温_C") or "–")} / {H.escape(d.get("最低気温_C") or "–")} °C</td>'
                f'<td>{H.escape(d.get("降水量_mm") or "–")} mm</td></tr>' for d in reversed(past))
            days_html = ('<div class="card wide"><div class="hd"><h2>過去の日合計（日付を押すとその日のグラフ）</h2></div>'
                         '<div class="scroll"><table class="days"><tr><th>日付</th><th>蒸発散量</th><th></th><th>最高 / 最低</th><th>降水量</th></tr>'
                         + trs + '</table></div></div>')
        rep = {
            "__REFRESH__": '<meta http-equiv="refresh" content="300">' if refresh else "",
            "__TITLE__": f"{site.get('name') or site['station']} {day.month}/{day.day}".replace("<", "").replace("&", "＆"),
            "__H1__": H.escape(site.get("name") or site["station"]) + f"<small>{day.year}年{day.month}月{day.day}日（{'月火水木金土日'[day.weekday()]}）</small>",
            "__PREV__": pv, "__PREVC__": pc, "__NEXT__": nx, "__NEXTC__": nc,
            "__ASOF__": asof, "__ETTOT__": f"{last['cum']:.2f}", "__ETC__": etc, "__DAYS__": days_html,
            "__STATION__": H.escape(site.get("name") or site["station"]),
            "__TOP__": ('<div class="top"><span>' + '</span>'
                        + (f'<a href="{prefix_top}{site["index_rel"]}">← 全拠点の一覧</a>' if site.get("index_rel") else "") + '</div>'), "__UPDATED__": "更新 " + now_local(site).strftime("%m/%d %H:%M"),
            "__DATA__": json.dumps(data),
        }
        s = PAGE
        for k, v in rep.items():
            s = s.replace(k, v)
        return s

    def save(path, text):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        replace_file(tmp, path)

    os.makedirs(os.path.join(out, "日別"), exist_ok=True)
    save(os.path.join(out, "日別", iso + ".html"), page("", "../", False))
    if day == today:
        save(os.path.join(out, "蒸発散量.html"), page("日別/", "", True))


# ------------------------------------------------------------ 実行 ----
def process_day(site, key, day, out, today):
    if day == today:
        js = fetch("observations/all/1day", {"stationId": site["station"]}, key)
    else:
        js = fetch("history/all", {"stationId": site["station"],
                                   "date": day.strftime("%Y%m%d")}, key)
    obs = js.get("observations") or []
    if obs and site.get("auto_pos"):
        n = norm(obs[-1])
        if n["lat"] is not None:
            site["lat"], site["lon"] = float(n["lat"]), float(n["lon"])
    rows = day_series(site, obs, day)
    if not rows:
        logging.info("%s %s: 観測データがありません", site["station"], day)
        if day < today:  # 過去の日は「データなし」と記録し、毎回問い合わせ直さない
            mark_nodata(os.path.join(out, f"{site['station']}_daily.csv"), day)
        return None, None
    hrs = hourly(rows)
    st = site["station"]
    write_csv(os.path.join(out, f"{st}_{day.isoformat()}.csv"), hourly_csv_rows(day, hrs, site["kc"]))
    daily = upsert_daily(os.path.join(out, f"{st}_daily.csv"), day, rows, hrs, site, day != today)
    write_html(out, site, day, rows, hrs, daily, today)
    return rows, hrs


def now_local(site):
    return datetime.now(timezone(timedelta(hours=site["tz"]))).replace(tzinfo=None)


def station_info(site, key):
    """標高・位置・名前を API の現在値から取得（設定で指定済みならそちらを優先）"""
    js = fetch("observations/current", {"stationId": site["station"]}, key)
    if not js.get("observations"):
        raise RuntimeError("観測データがありません。ステーションIDが正しいか確認してください")
    ob = js["observations"][0]
    m = ob.get("metric") or {}
    if site.get("elev") is None:
        if m.get("elev") is None:
            raise RuntimeError("標高が取得できません（settings.json で elev を指定してください）")
        site["elev"] = float(m["elev"])
    if site.get("auto_pos") and ob.get("lat") is not None:
        site["lat"], site["lon"] = float(ob["lat"]), float(ob["lon"])
    site["name"] = site.get("name") or ob.get("neighborhood") or site["station"]
    logging.info("%s（%s）標高 %.0f m", site["station"], site["name"], site["elev"])


def run_once(site, key, out, state):
    site["status"] = "観測所に接続できません"
    if site.get("elev") is None or not site.get("name"):
        station_info(site, key)
    site["status"] = "気温・風・日射などの観測が届いていません"
    now = now_local(site)
    today = now.date()
    # 起動直後は、過去7日のうち「確定」になっていない日を履歴APIで埋める
    # （電源が切れていた日や、クラウドの実行が抜けた日を後から補う）
    todo = []
    if not state.get("day"):
        path = os.path.join(out, f"{site['station']}_daily.csv")
        done = set()
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    if r.get("状態") == "データなし" or (
                            r.get("状態") == "確定"
                            and os.path.exists(os.path.join(out, "日別", r["日付"] + ".html"))):
                        done.add(r["日付"])
        for k in range(BACKFILL_DAYS, 0, -1):
            d = today - timedelta(days=k)
            if d.isoformat() not in done:
                todo.append(d)
    # 動かしたまま日付が変わったら、前日分を確定させる
    elif state["day"] != today:
        todo.append(state["day"])
    for d in todo:
        try:
            rows, _ = process_day(site, key, d, out, today)
            if rows:
                logging.info("%s %s の合計を確定しました（%.2f mm）", site["station"], d, rows[-1]["cum"])
        except Exception as e:
            logging.warning("%s %s の確定に失敗: %s", site["station"], d, e)
    state["day"] = today
    rows, hrs = process_day(site, key, today, out, today)
    if rows:
        cur = rows[-1]
        logging.info("%s %s 時点　今日の蒸発散量 %.2f mm（いまの速度 %.3f mm/時）", site["station"],
                     cur["time"].strftime("%H:%M"), cur["cum"], cur["rate"])
        hs = [x for x in hrs if x]
        v = lambda k: [x[k] for x in hs if x[k] is not None]
        site["summary"] = {"et": cur["cum"], "asof": cur["time"].strftime("%H:%M"),
                           "tmax": max(v("tmax")) if v("tmax") else None,
                           "tmin": min(v("tmin")) if v("tmin") else None,
                           "rain": sum(v("rain")) if v("rain") else None,
                           "gust": max(v("gust")) if v("gust") else None}


def write_nodata_page(site):
    """今日のデータが取れない拠点の詳細ページ（理由と過去の記録へのリンク）"""
    import html as H
    out = site["out"]
    os.makedirs(out, exist_ok=True)
    now = now_local(site)
    name = H.escape(site.get("name") or site["station"])
    status = H.escape(site.get("status") or "データを取得できていません")
    path = os.path.join(out, f"{site['station']}_daily.csv")
    past = []
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            past = [r for r in csv.DictReader(f) if r.get("ETo_mm")
                    and os.path.exists(os.path.join(out, "日別", r["日付"] + ".html"))][-14:]
    rows = "".join(
        f'<tr><td><a href="日別/{H.escape(d["日付"])}.html">{H.escape(d["日付"][5:].replace("-", "/"))}</a></td>'
        f'<td>{float(d["ETo_mm"]):.2f} mm</td><td>{H.escape(d.get("最高気温_C") or "–")} / {H.escape(d.get("最低気温_C") or "–")} °C</td>'
        f'<td>{H.escape(d.get("降水量_mm") or "–")} mm</td></tr>' for d in reversed(past))
    hist = (f'<div class="card"><h2>記録が残っている日</h2><table><tr><th>日付</th><th>蒸発散量</th><th>最高 / 最低</th><th>降水量</th></tr>{rows}</table></div>'
            if rows else '<div class="card"><h2>記録が残っている日</h2><p class="mut">まだありません。観測が戻ると、その日から記録されます。</p></div>')
    wu = "https://www.wunderground.com/dashboard/pws/" + urllib.parse.quote(site["station"])
    page = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><meta http-equiv="refresh" content="300">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{name}</title><style>
body{{margin:0;font:16px/1.6 "Yu Gothic UI","Meiryo","Hiragino Sans",sans-serif;background:#f4f5ef;color:#17221a}}
.wrap{{max-width:900px;margin:0 auto;padding:20px max(3vw,14px) 40px}}
.top{{display:flex;justify-content:flex-end;font-size:15px}}a{{color:#1f4d2b;font-weight:700}}
h1{{font-size:26px;margin:8px 0 2px;text-align:center}}.date{{text-align:center;color:#5b675e;font-size:17px}}
.warn{{background:#fff4e5;border:1px solid #f0c98a;border-radius:16px;padding:22px 26px;margin-top:16px}}
.warn b{{display:block;font-size:22px;margin-bottom:6px}}
.card{{background:#fff;border:1px solid #dfe2d6;border-radius:12px;padding:14px 18px;margin-top:14px;overflow-x:auto}}
h2{{font-size:18px;margin:0 0 8px}}table{{border-collapse:collapse;width:100%}}
th,td{{padding:8px;border-bottom:1px solid #e4e6dc;text-align:left;white-space:nowrap}}th{{color:#5b675e;font-weight:400;font-size:14px}}
.mut{{color:#5b675e}}ul{{margin:6px 0 0;padding-left:1.3em}}
</style></head><body><div class="wrap">
<div class="top">{'<a href="../一覧.html">← 全拠点の一覧</a>' if site.get("index_rel") else ""}</div>
<h1>{name}</h1><div class="date">{now.year}年{now.month}月{now.day}日（{'月火水木金土日'[now.weekday()]}）</div>
<div class="warn"><b>{status}</b>
今日の蒸発散量は計算できません。観測所から気温・湿度・風・日射が届くと、次の更新から自動でグラフが表示されます。
<ul><li>屋外センサーの電池切れや、雪・汚れによる発電不足</li><li>屋外センサーと受信機（コンソール）の無線が切れている</li><li>冬期休業などでセンサーを外している</li></ul>
<p style="margin:10px 0 0"><a href="{wu}">Weather Underground でこの観測所の状態を見る</a></p></div>
{hist}
<div class="mut" style="font-size:13px;margin-top:14px">確認 {now.strftime("%m/%d %H:%M")}</div>
</div></body></html>"""
    p = os.path.join(out, "蒸発散量.html")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(page)
    replace_file(tmp, p)


def write_index(out, sites):
    """全拠点の今日の値を並べた一覧ページ"""
    import html as H
    f = lambda v, d: "–" if v is None else f"{v:.{d}f}"
    ok = [s for s in sites if s.get("summary")]
    mx = max([s["summary"]["et"] for s in ok] + [0.5])
    trs = ""
    for s in sites:
        sm = s.get("summary")
        st = H.escape(s["station"])
        name = H.escape(s.get("name") or s["station"])
        if not sm:
            try:
                write_nodata_page(s)
            except OSError:
                logging.exception("%s の詳細ページを作れませんでした", s["station"])
            trs += f'<tr><td><a href="{st}/蒸発散量.html"><b>{name}</b></a></td><td colspan="6" class="mut">{H.escape(s.get("status") or "データを取得できていません")}</td></tr>'
            continue
        trs += (f'<tr><td><a href="{st}/蒸発散量.html"><b>{name}</b></a></td>'
                f'<td class="b"><div style="width:{sm["et"] / mx * 100:.1f}%"></div></td>'
                f'<td class="n big">{sm["et"]:.2f} mm</td><td class="n">{f(sm["tmax"], 1)} / {f(sm["tmin"], 1)} °C</td>'
                f'<td class="n">{f(sm["rain"], 1)} mm</td><td class="n">{f(sm["gust"], 1)} m/s</td><td class="n">{sm["asof"]}</td></tr>')
    today = now_local(sites[0])
    page = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><meta http-equiv="refresh" content="300">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>全拠点の蒸発散量</title><style>
body{{margin:0;font:16px/1.55 "Yu Gothic UI","Meiryo",sans-serif;background:#f4f5ef;color:#17221a}}
.wrap{{max-width:1100px;margin:0 auto;padding:24px max(3vw,14px)}}h1{{font-size:28px;margin:0 0 4px}}
.card{{background:#fff;border:1px solid #dfe2d6;border-radius:12px;padding:8px 16px;margin-top:16px;overflow-x:auto}}
table{{border-collapse:collapse;width:100%}}th,td{{padding:10px 8px;border-bottom:1px solid #e4e6dc;text-align:left;white-space:nowrap}}
th{{color:#5b675e;font-weight:400;font-size:14px}}td.n{{text-align:right}}td.big{{font-size:22px;font-weight:700}}
td.b{{width:30%;min-width:120px}}td.b div{{height:16px;background:#2c6a3c;border-radius:3px}}
a{{color:#1f4d2b}}small,.mut{{color:#5b675e}}
</style></head><body><div class="wrap"><h1>全拠点の蒸発散量</h1>
<div class="mut">{today.year}年{today.month}月{today.day}日　拠点名を押すと、その拠点のグラフが開きます</div>
<div class="card"><table><tr><th>拠点</th><th>今日の蒸発散量</th><th></th><th>最高 / 最低</th><th>降水量</th><th>最大瞬間風速</th><th>観測時刻</th></tr>
{trs}</table></div><div class="mut" style="font-size:13px;margin-top:12px">基準蒸発散量 ETo（FAO-56）・ 更新 {today.strftime("%m/%d %H:%M")}</div></div></body></html>"""
    path = os.path.join(out, "一覧.html")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(page)
    replace_file(tmp, path)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="WU PWS から蒸発散量を計算して記録")
    ap.add_argument("--station", default="ISANNO8")
    ap.add_argument("--key", default=os.environ.get("WU_API_KEY"))
    ap.add_argument("--lat", type=float, help="緯度（省略時は API の値、既定 40.463）")
    ap.add_argument("--lon", type=float, help="経度（省略時は API の値、既定 141.600）")
    ap.add_argument("--elev", type=float, help="標高 m（省略時は API の値）")
    ap.add_argument("--tz", type=float, default=9, help="UTC からの時差（時間）")
    ap.add_argument("--wind-height", type=float, default=2.0, help="風速計の高さ m")
    ap.add_argument("--kc", type=float, default=1.0, help="作物係数（寒地型芝 0.95 など）")
    ap.add_argument("--night-ratio", type=float, default=0.7, help="夜間の Rs/Rso")
    ap.add_argument("--interval", type=int, default=5, help="取得間隔（分）")
    ap.add_argument("--out", default=os.path.join(here, "data"))
    ap.add_argument("--once", action="store_true", help="1回だけ実行して終了")
    ap.add_argument("--date", help="過去の日（YYYY-MM-DD）を計算して終了")
    ap.add_argument("--web", action="store_true", help="Web公開用に index.html も作る")
    ap.set_defaults(stations=None)
    # 同じフォルダの settings.json があれば既定値として使う（コマンドライン指定が優先）
    cfg_path = os.path.join(here, "settings.json")
    if os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8-sig") as f:
            cfg = {k.replace("-", "_"): v for k, v in json.load(f).items()}
        ap.set_defaults(**{k: v for k, v in cfg.items() if k != "key" or not os.environ.get("WU_API_KEY")})
    a = ap.parse_args()

    # ログはこのパソコン側に残す（共有フォルダが切れていても記録できるように）
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(os.path.join(here, "wu_et.log"),
                                                      encoding="utf-8")])
    logging.info("保存先: %s", a.out)
    if not a.key:
        logging.error("APIキーがありません。環境変数 WU_API_KEY を設定するか --key を指定してください。")
        sys.exit(2)

    def make_site(item):
        o = {"station": item} if isinstance(item, str) else dict(item)
        lat, lon = o.get("lat", a.lat), o.get("lon", a.lon)
        return {"station": o["station"], "name": o.get("name"),
                "lat": lat if lat is not None else 40.463, "lon": lon if lon is not None else 141.600,
                "auto_pos": lat is None and lon is None, "elev": o.get("elev", a.elev), "tz": a.tz,
                "zw": o.get("wind_height", a.wind_height), "kc": o.get("kc", a.kc),
                "fcd_night": a.night_ratio}

    multi = bool(a.stations)
    sites = [make_site(x) for x in a.stations] if multi else [make_site(a.station)]
    for st in sites:
        st["out"] = os.path.join(a.out, st["station"]) if multi else a.out
        st["index_rel"] = "../一覧.html" if multi else None
        st["state"] = {}
    logging.info("対象: %s", "、".join(st["station"] for st in sites))

    def out_ready(path=a.out):
        try:
            os.makedirs(path, exist_ok=True)
            return True
        except OSError as e:
            logging.warning("保存先に接続できません（%s）。次の周期で再試行します。", e)
            return False

    if a.date:
        if not out_ready():
            sys.exit(1)
        day = datetime.strptime(a.date, "%Y-%m-%d").date()
        for st in sites:
            try:
                if out_ready(st["out"]):
                    if st["elev"] is None:
                        station_info(st, a.key)
                    rows, _ = process_day(st, a.key, day, st["out"], now_local(st).date())
                    if rows:
                        logging.info("%s %s の ETo 合計 %.2f mm", st["station"], day, rows[-1]["cum"])
            except RuntimeError as e:
                logging.error("%s", e)
        return

    while True:
        ok = 0
        if out_ready():
            for st in sites:  # 1拠点でエラーが出ても他の拠点は続ける
                try:
                    if out_ready(st["out"]):
                        run_once(st, a.key, st["out"], st["state"])
                        ok += 1
                except RuntimeError as e:
                    logging.error("%s %s", st["station"], e)
                    if "APIキー" in str(e):
                        sys.exit(1)
                except Exception:
                    logging.exception("%s 予期しないエラー（次の周期で再試行します）", st["station"])
            if multi:
                try:
                    write_index(a.out, sites)
                except Exception:
                    logging.exception("一覧ページの作成に失敗")
            if a.web:  # Web公開のときは、アドレスを開いたら一覧（または今日のページ）に移るようにする
                try:
                    dest = "一覧.html" if multi else "蒸発散量.html"
                    with open(os.path.join(a.out, "index.html"), "w", encoding="utf-8") as fh:
                        fh.write('<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">'
                                 f'<meta http-equiv="refresh" content="0; url={dest}"><title>気象と蒸発散量</title></head>'
                                 f'<body><a href="{dest}">気象と蒸発散量のページへ</a></body></html>')
                except OSError:
                    logging.exception("index.html の作成に失敗")
        if a.once:
            if not ok:
                sys.exit(1)  # 1拠点も処理できなかったときは失敗として終わる（GitHub から通知が届く）
            break
        wait = max(60, a.interval * 60)
        print("  次の更新は %s ごろです（このウィンドウは閉じずにそのままにしてください）"
              % (datetime.now() + timedelta(seconds=wait)).strftime("%H:%M"), flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    main()
