#!/usr/bin/env python3
"""
Binance USDT-M Futures -> HTML отчёт:
  * рост баланса и прибыль по шкале времени
  * аналитика закрытых позиций: время удержания, средний % прибыли,
    распределение по диапазонам (минуты / часы / дни)

Ключи берутся из файла .env (рядом со скриптом или в текущей папке):

    BINANCE_API_KEY=xxxxxxxx
    BINANCE_API_SECRET=yyyyyyyy
    BINANCE_TESTNET=false        # true -> Futures Testnet

Права ключа - только чтение. Файл .env не коммить в git.

Примеры:
    python binance_pnl_report.py                       # последние 90 дней
    python binance_pnl_report.py --days 30 --open
    python binance_pnl_report.py --start 2026-10-01 --end 2026-11-15
    python binance_pnl_report.py --env keys/testnet.env --testnet
    python binance_pnl_report.py --no-trades           # только баланс/PnL (быстро)
    python binance_pnl_report.py --lookback 14         # если позиции держатся дольше 7 дней

Как считается время удержания:
  /fapi/v1/userTrades отдаёт отдельные исполнения (fills). Скрипт идёт по ним
  по каждому символу и стороне, находит момент, когда позиция открылась (0 -> не 0)
  и когда полностью закрылась (-> 0). Разница = время удержания.
  % прибыли = (realized PnL - комиссия) / сумма входа * 100  (движение цены);
  в HTML можно ввести плечо - тогда будет ROI на маржу.

Зависимости: pip install requests
"""

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

MAINNET = "https://fapi.binance.com"
TESTNET = "https://testnet.binancefuture.com"
STABLES = {"USDT", "USDC", "BUSD"}
DAY = 86_400_000


# ----------------------------------------------------------------------------
# .env
# ----------------------------------------------------------------------------
def load_env(path):
    """Читает KEY=VALUE из .env без сторонних библиотек. Значения из файла
    перекрывают переменные окружения. Возвращает путь к найденному файлу."""
    p = Path(path)
    candidates = [p] if p.is_absolute() else [Path.cwd() / p, Path(__file__).resolve().parent / p]
    for c in candidates:
        if not c.is_file():
            continue
        for line in c.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].strip()
            os.environ[k] = v
        return str(c)
    return None


def env_first(*names):
    for n in names:
        v = os.getenv(n)
        if v:
            return v
    return None


# ----------------------------------------------------------------------------
# Binance API
# ----------------------------------------------------------------------------
class Binance:
    def __init__(self, key, secret, base):
        self.secret, self.base = secret.encode(), base
        self.s = requests.Session()
        self.s.headers.update({"X-MBX-APIKEY": key})

    def get(self, path, params=None, retries=4):
        for attempt in range(retries):
            p = dict(params or {})
            p["timestamp"] = int(time.time() * 1000)
            p["recvWindow"] = 10000
            query = urlencode(p)
            sig = hmac.new(self.secret, query.encode(), hashlib.sha256).hexdigest()
            r = self.s.get(f"{self.base}{path}?{query}&signature={sig}", timeout=20)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (418, 429):  # лимиты - ждём и повторяем
                wait = int(r.headers.get("Retry-After", 5)) + 1
                print(f"  лимит запросов, жду {wait}с ...")
                time.sleep(wait)
                continue
            raise RuntimeError(f"{path}: HTTP {r.status_code} {r.text}")
        raise RuntimeError(f"{path}: превышены попытки из-за лимитов")

    def income(self, start_ms, end_ms):
        out, seen, cursor = [], set(), start_ms
        while True:
            batch = self.get("/fapi/v1/income",
                             {"startTime": cursor, "endTime": end_ms, "limit": 1000})
            if not batch:
                break
            for it in batch:
                uid = (it.get("tranId"), it["time"], it["incomeType"],
                       it.get("symbol"), it["income"])
                if uid not in seen:
                    seen.add(uid)
                    out.append(it)
            if len(batch) < 1000:
                break
            cursor = max(int(it["time"]) for it in batch) + 1
            time.sleep(0.2)
        return out

    def balance_now(self):
        total = 0.0
        for b in self.get("/fapi/v2/balance"):
            if b["asset"] in STABLES:
                total += float(b["balance"])  # walletBalance, без unrealized PnL
        return total

    def user_trades(self, symbol, start_ms, end_ms):
        """Исполнения по символу. Binance разрешает окно не больше 7 дней."""
        out, seen = [], set()
        w_start = start_ms
        while w_start < end_ms:
            w_end = min(w_start + 7 * DAY - 1, end_ms)
            cur = w_start
            while True:
                batch = self.get("/fapi/v1/userTrades",
                                 {"symbol": symbol, "startTime": cur,
                                  "endTime": w_end, "limit": 1000})
                new = [x for x in batch if x["id"] not in seen]
                for x in new:
                    seen.add(x["id"])
                    out.append(x)
                if len(batch) < 1000:
                    break
                last = max(int(x["time"]) for x in batch)
                cur = last if new else last + 1
                time.sleep(0.2)
            w_start = w_end + 1
            time.sleep(0.2)  # вес userTrades = 5, не превышаем лимит
        return out


# ----------------------------------------------------------------------------
# Реконструкция позиций из исполнений
# ----------------------------------------------------------------------------
def merged_windows(times, lookback_ms, end_ms):
    iv = sorted((max(t - lookback_ms, 0), t + 1000) for t in times)
    merged = []
    for a, b in iv:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, min(b, end_ms)) for a, b in merged]


def build_positions(symbol, fills):
    """Из списка исполнений получаем закрытые позиции.
    Возвращает (positions, orphan_count) - orphan = закрытия позиций,
    открытых до начала загруженного окна (их время неизвестно)."""
    state, result, orphan = {}, [], 0
    for f in sorted(fills, key=lambda x: (int(x["time"]), int(x["id"]))):
        ps = f.get("positionSide", "BOTH")
        st = state.setdefault(ps, {"pos": 0.0, "open": None, "notional": 0.0,
                                   "pnl": 0.0, "comm": 0.0, "dir": 0})
        qty = float(f["qty"])
        if qty <= 0:
            continue
        sign = 1 if f["side"] == "BUY" else -1
        quote = float(f["quoteQty"])
        pnl = float(f["realizedPnl"])
        comm = float(f["commission"]) if f.get("commissionAsset") in STABLES else 0.0
        t = int(f["time"])
        q_quote, q_comm = quote / qty, comm / qty
        eps = max(1e-9, qty * 1e-6)
        remaining = qty

        while remaining > eps:
            if abs(st["pos"]) <= eps:
                if pnl != 0:          # закрытие позиции, открытой до окна
                    orphan += 1
                    break
                st.update(pos=0.0, open=t, notional=0.0, pnl=0.0, comm=0.0, dir=sign)
                st["pos"] += sign * remaining
                st["notional"] += q_quote * remaining
                st["comm"] += q_comm * remaining
                remaining = 0
            elif st["dir"] == sign:    # доливка в ту же сторону
                st["pos"] += sign * remaining
                st["notional"] += q_quote * remaining
                st["comm"] += q_comm * remaining
                remaining = 0
            else:                      # сокращение / закрытие / разворот
                close_q = min(remaining, abs(st["pos"]))
                st["pnl"] += pnl          # realizedPnl целиком относится к закрывающей части
                pnl = 0.0
                st["comm"] += q_comm * close_q
                st["pos"] += sign * close_q
                remaining -= close_q
                if abs(st["pos"]) <= eps:
                    st["pos"] = 0.0
                    result.append({
                        "symbol": symbol,
                        "side": "LONG" if st["dir"] > 0 else "SHORT",
                        "open": st["open"], "close": t, "dur": t - st["open"],
                        "pnl": st["pnl"], "comm": st["comm"],
                        "notional": st["notional"],
                    })
    return result, orphan


# ----------------------------------------------------------------------------
# HTML
# ----------------------------------------------------------------------------
HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Binance Futures - рост баланса и аналитика</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
  :root { --bg:#0e1116; --card:#171b22; --line:#262c36; --txt:#e6e9ee; --mut:#8b94a3;
          --up:#2ebd85; --down:#f6465d; --acc:#f0b90b; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--txt);
         font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif; padding:20px; }
  h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:17px; margin:28px 0 12px; }
  .sub { color:var(--mut); margin-bottom:16px; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:16px; }
  .bar button, .bar input, .bar select { background:var(--card); color:var(--txt); border:1px solid var(--line);
         border-radius:8px; padding:7px 12px; font:inherit; }
  .bar input[type=number] { width:70px; }
  .bar button { cursor:pointer; } .bar button:hover { border-color:var(--acc); color:var(--acc); }
  .bar label { color:var(--mut); display:flex; gap:6px; align-items:center; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:12px 14px; }
  .card .k { color:var(--mut); font-size:12px; } .card .v { font-size:19px; font-weight:600; margin-top:2px; }
  .card .s { color:var(--mut); font-size:12px; margin-top:2px; }
  .up { color:var(--up); } .down { color:var(--down); }
  .chart { background:var(--card); border:1px solid var(--line); border-radius:12px;
           padding:12px; margin-bottom:16px; height:340px; }
  .chart.small { height:240px; } .chart.tall { height:380px; }
  table { width:100%; border-collapse:collapse; background:var(--card); border-radius:12px; overflow:hidden; margin-bottom:16px; }
  th, td { padding:8px 12px; text-align:right; border-bottom:1px solid var(--line); }
  th:first-child, td:first-child { text-align:left; } th { color:var(--mut); font-weight:500; }
  th[data-s] { cursor:pointer; }
  .note { color:var(--mut); font-size:12px; margin:-6px 0 14px; }
  .sw { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:4px; }
</style>
</head>
<body>
<h1>Binance USDT-M Futures - рост баланса и аналитика</h1>
<div class="sub" id="meta"></div>

<div class="bar">
  <button data-d="1">24ч</button><button data-d="7">7д</button>
  <button data-d="30">30д</button><button data-d="90">90д</button>
  <button data-d="0">Всё</button>
  <label>от <input type="date" id="from"></label>
  <label>до <input type="date" id="to"></label>
  <label><input type="checkbox" id="incComm" checked> комиссии</label>
  <label><input type="checkbox" id="incFund" checked> funding</label>
</div>

<div class="grid" id="stats"></div>
<div class="chart"><canvas id="cPnl"></canvas></div>
<div class="chart small"><canvas id="cDaily"></canvas></div>

<table id="tbl"><thead><tr>
  <th data-s="symbol">Символ</th><th data-s="n">Сделок</th><th data-s="win">Win%</th>
  <th data-s="real">Realized</th><th data-s="comm">Комиссии</th>
  <th data-s="fund">Funding</th><th data-s="net">Итого</th>
</tr></thead><tbody></tbody></table>

<h2>Аналитика закрытых позиций: время удержания и % прибыли</h2>
<div id="noPos" class="note" style="display:none">Нет данных по позициям (запуск с --no-trades или нет закрытых позиций за период).</div>
<div id="posBlock">
  <div class="bar">
    <label>плечо для ROI <input type="number" id="lev" value="1" min="0.1" step="0.5"></label>
    <label>точки на графике:
      <select id="metric">
        <option value="avg">средний % на сделку</option>
        <option value="pnl">суммарный PnL, USDT</option>
        <option value="win">win rate, %</option>
      </select>
    </label>
  </div>
  <div class="grid" id="pStats"></div>
  <div class="chart tall"><canvas id="cBuck"></canvas></div>
  <div class="note"><span class="sw" style="background:#4c8dff"></span>закрылись за минуты (до 1ч)
    <span class="sw" style="background:#a06cff;margin-left:12px"></span>часы и дни.
    Столбики - сколько позиций закрылось в диапазоне, точки - выбранная метрика (ось справа).</div>
  <div class="chart tall"><canvas id="cScatter"></canvas></div>
  <div class="note">Каждая точка - одна закрытая позиция: по горизонтали время удержания (логарифмическая шкала), по вертикали % результата.</div>
  <table id="tblB"><thead><tr>
    <th>Время удержания</th><th>Позиций</th><th>Доля</th><th>Win%</th>
    <th>Ср. %</th><th>Σ PnL, USDT</th>
  </tr></thead><tbody></tbody></table>
</div>
<div class="note">Баланс восстановлен от текущего баланса кошелька назад по истории начислений (переводы учтены, на прибыль не влияют).
Позиция = от открытия (0 &rarr; не 0) до полного закрытия; % = (realized PnL - комиссия) / сумма входа &times; плечо.</div>

<script>
const D = __DATA__;
const rows = D.rows.slice().sort((a,b)=>a.t-b.t);
const balNow = D.balance_now;
const $ = id => document.getElementById(id);
const fmt = (v,d=2) => (v>=0?"+":"") + v.toFixed(d);
const cls = v => v>=0 ? "up" : "down";
const dstr = ms => new Date(ms).toLocaleString("ru-RU",{dateStyle:"short",timeStyle:"short"});
const dkey = ms => { const d=new Date(ms); return d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0"); };
const avg = a => a.length ? a.reduce((s,x)=>s+x,0)/a.length : 0;
const median = a => { if(!a.length) return 0; const s=[...a].sort((x,y)=>x-y), m=s.length>>1; return s.length%2?s[m]:(s[m-1]+s[m])/2; };
function fmtDur(ms){ const m=ms/6e4; if(m<1) return Math.round(ms/1000)+" с"; if(m<60) return m.toFixed(m<10?1:0)+" мин";
  const h=m/60; if(h<48) return h.toFixed(1)+" ч"; return (h/24).toFixed(1)+" д"; }
let sortKey = "net", charts = {};

$("meta").textContent = "Данные: " + dstr(D.start) + " - " + dstr(D.end) +
  " | записей: " + rows.length + " | позиций: " + D.positions.length + " | " + (D.testnet ? "TESTNET" : "REAL") +
  (balNow!=null ? " | баланс сейчас: " + balNow.toFixed(2) + " USDT" : "");

function setRange(days){
  const end = new Date(D.end), start = days ? new Date(D.end - days*864e5) : new Date(D.start);
  $("from").value = dkey(Math.max(start.getTime(), D.start));
  $("to").value = dkey(end.getTime());
  render();
}
document.querySelectorAll("[data-d]").forEach(b => b.onclick = () => setRange(+b.dataset.d));
["from","to","incComm","incFund","lev","metric"].forEach(id => $(id).onchange = render);
document.querySelectorAll("th[data-s]").forEach(th => th.onclick = () => { sortKey = th.dataset.s; render(); });

function render(){
  const from = new Date($("from").value + "T00:00:00").getTime();
  const to   = new Date($("to").value + "T23:59:59.999").getTime();
  const incComm = $("incComm").checked, incFund = $("incFund").checked;
  const isPnl = r => r.type==="REALIZED_PNL" || (incComm && r.type==="COMMISSION") || (incFund && r.type==="FUNDING_FEE");

  const inR = rows.filter(r => r.t>=from && r.t<=to);
  const pnlR = inR.filter(isPnl);

  let cum = 0;
  const pnlSeries = [{x:from, y:0}];
  pnlR.forEach(r => { cum += r.income; pnlSeries.push({x:r.t, y:cum}); });
  pnlSeries.push({x:Math.min(to, D.end), y:cum});

  let balSeries = null;
  if (balNow != null){
    let suffix = 0; const after = new Array(rows.length);
    for (let i=rows.length-1; i>=0; i--){ after[i] = suffix; suffix += rows[i].income; }
    balSeries = [];
    const before = balNow - rows.filter(r=>r.t>=from).reduce((s,r)=>s+r.income,0);
    balSeries.push({x:from, y:before});
    rows.forEach((r,i) => { if (r.t>=from && r.t<=to) balSeries.push({x:r.t, y:balNow-after[i]}); });
    balSeries.push({x:Math.min(to,D.end), y:balSeries[balSeries.length-1].y});
  }

  const real = pnlR.filter(r=>r.type==="REALIZED_PNL");
  const sum = t => inR.filter(r=>r.type===t).reduce((s,r)=>s+r.income,0);
  const wins = real.filter(r=>r.income>0).length, losses = real.filter(r=>r.income<0).length;
  const net = pnlR.reduce((s,r)=>s+r.income,0);
  const best = real.length ? Math.max(...real.map(r=>r.income)) : 0;
  const worst = real.length ? Math.min(...real.map(r=>r.income)) : 0;
  const card = (k,v,c="",s="") => `<div class="card"><div class="k">${k}</div><div class="v ${c}">${v}</div>${s?`<div class="s">${s}</div>`:""}</div>`;
  $("stats").innerHTML =
    card("Чистая прибыль", fmt(net)+" USDT", cls(net)) +
    card("Realized PnL", fmt(sum("REALIZED_PNL")), cls(sum("REALIZED_PNL"))) +
    card("Комиссии", fmt(sum("COMMISSION")), cls(sum("COMMISSION"))) +
    card("Funding", fmt(sum("FUNDING_FEE")), cls(sum("FUNDING_FEE"))) +
    card("Записей PnL", real.length) +
    card("Win rate", (wins+losses ? (wins/(wins+losses)*100).toFixed(1) : "0") + "%") +
    card("Лучшая / худшая", `<span class="up">${fmt(best)}</span> / <span class="down">${fmt(worst)}</span>`);

  const xScale = { type:"linear", min:from, max:Math.min(to,D.end) || to,
    ticks:{ color:"#8b94a3", maxTicksLimit:8, callback:v=>new Date(v).toLocaleDateString("ru-RU",{day:"2-digit",month:"short"}) },
    grid:{ color:"#262c36" } };
  const yScale = { ticks:{ color:"#8b94a3" }, grid:{ color:"#262c36" } };
  const tip = { callbacks:{ title:i=>dstr(i[0].parsed.x), label:c=>c.dataset.label+": "+c.parsed.y.toFixed(2) } };

  const ds = [{ label:"Накопленная прибыль, USDT", data:pnlSeries, borderColor:"#2ebd85",
      backgroundColor:"rgba(46,189,133,.12)", fill:true, stepped:true, pointRadius:0, borderWidth:2, yAxisID:"y" }];
  const scales = { x:xScale, y:{...yScale, position:"left"} };
  if (balSeries){
    ds.push({ label:"Баланс, USDT", data:balSeries, borderColor:"#f0b90b", stepped:true,
      pointRadius:0, borderWidth:2, yAxisID:"y2" });
    scales.y2 = {...yScale, position:"right", grid:{drawOnChartArea:false}};
  }
  if (charts.p) charts.p.destroy();
  charts.p = new Chart($("cPnl"), { type:"line", data:{datasets:ds},
    options:{ responsive:true, maintainAspectRatio:false, parsing:false, animation:false,
      interaction:{mode:"nearest", axis:"x", intersect:false},
      plugins:{ legend:{labels:{color:"#e6e9ee"}}, tooltip:tip }, scales } });

  const daily = {};
  pnlR.forEach(r => { const k=dkey(r.t); daily[k]=(daily[k]||0)+r.income; });
  const keys = Object.keys(daily).sort();
  if (charts.d) charts.d.destroy();
  charts.d = new Chart($("cDaily"), { type:"bar",
    data:{ labels:keys, datasets:[{ label:"PnL за день, USDT", data:keys.map(k=>daily[k]),
      backgroundColor:keys.map(k=>daily[k]>=0?"#2ebd85":"#f6465d") }] },
    options:{ responsive:true, maintainAspectRatio:false, animation:false,
      plugins:{ legend:{labels:{color:"#e6e9ee"}} },
      scales:{ x:{ticks:{color:"#8b94a3",maxTicksLimit:10},grid:{display:false}}, y:yScale } } });

  const by = {};
  inR.forEach(r => {
    if (!r.symbol) return;
    const s = by[r.symbol] ||= {symbol:r.symbol,n:0,w:0,real:0,comm:0,fund:0};
    if (r.type==="REALIZED_PNL"){ s.real+=r.income; s.n++; if(r.income>0) s.w++; }
    else if (r.type==="COMMISSION") s.comm+=r.income;
    else if (r.type==="FUNDING_FEE") s.fund+=r.income;
  });
  const list = Object.values(by).map(s => ({...s, win:s.n?s.w/s.n*100:0,
      net:s.real+(incComm?s.comm:0)+(incFund?s.fund:0)}))
    .sort((a,b) => sortKey==="symbol" ? a.symbol.localeCompare(b.symbol) : b[sortKey]-a[sortKey]);
  const c = v => `<span class="${cls(v)}">${fmt(v)}</span>`;
  document.querySelector("#tbl tbody").innerHTML = list.map(s =>
    `<tr><td>${s.symbol}</td><td>${s.n}</td><td>${s.win.toFixed(0)}%</td>
     <td>${c(s.real)}</td><td>${c(s.comm)}</td><td>${c(s.fund)}</td><td>${c(s.net)}</td></tr>`).join("");

  renderPositions(from, to, incComm);
}

// ---------------- аналитика позиций ----------------
// [название, от (мс), до (мс), группа: 0 = минуты, 1 = часы/дни]
const H = 36e5;
const BUCKETS = [
  ["< 1 мин", 0, 6e4, 0], ["1–5 мин", 6e4, 3e5, 0], ["5–15 мин", 3e5, 9e5, 0],
  ["15–30 мин", 9e5, 18e5, 0], ["30–60 мин", 18e5, H, 0],
  ["1–2 ч", H, 2*H, 1], ["2–4 ч", 2*H, 4*H, 1], ["4–8 ч", 4*H, 8*H, 1],
  ["8–24 ч", 8*H, 24*H, 1], ["1–3 дня", 24*H, 72*H, 1], ["> 3 дней", 72*H, Infinity, 1],
];

function renderPositions(from, to, incComm){
  const has = D.positions.length > 0;
  $("posBlock").style.display = has ? "" : "none";
  $("noPos").style.display = has ? "none" : "";
  if (!has) return;

  const lev = Math.max(0.1, +$("lev").value || 1);
  const metric = $("metric").value;
  const P = D.positions.filter(p => p.close>=from && p.close<=to).map(p => {
    const net = p.pnl - (incComm ? p.comm : 0);
    return {...p, net, pct: p.notional>0 ? net/p.notional*100*lev : 0};
  });
  const W = P.filter(p=>p.net>0), L = P.filter(p=>p.net<0);
  const fast = P.filter(p=>p.dur<H), slow = P.filter(p=>p.dur>=4*H);
  const wr = a => a.length ? (a.filter(p=>p.net>0).length/a.length*100).toFixed(0)+"%" : "-";
  const tot = a => a.reduce((s,p)=>s+p.net,0);
  const pc = v => `<span class="${cls(v)}">${fmt(v)}%</span>`;

  $("pStats").innerHTML =
    card("Закрытых позиций", P.length, "", `win ${wr(P)} · итого <span class="${cls(tot(P))}">${fmt(tot(P))}</span>`) +
    card("Среднее время закрытия", P.length ? fmtDur(avg(P.map(p=>p.dur))) : "-", "", "медиана " + (P.length ? fmtDur(median(P.map(p=>p.dur))) : "-")) +
    card("Время: прибыльные / убыточные",
         `${W.length ? fmtDur(avg(W.map(p=>p.dur))) : "-"} / ${L.length ? fmtDur(avg(L.map(p=>p.dur))) : "-"}`) +
    card("Средний % на сделку" + (lev!==1 ? " (×"+lev+")" : ""), P.length ? pc(avg(P.map(p=>p.pct))) : "-", "",
         `мед. ${P.length ? fmt(median(P.map(p=>p.pct)))+"%" : "-"}`) +
    card("Ср. % прибыльных / убыточных", `${W.length ? pc(avg(W.map(p=>p.pct))) : "-"} / ${L.length ? pc(avg(L.map(p=>p.pct))) : "-"}`) +
    card("Закрылись до 1 часа", fast.length, "", `win ${wr(fast)} · <span class="${cls(tot(fast))}">${fmt(tot(fast))}</span> USDT`) +
    card("Держались 4 ч и больше", slow.length, "", `win ${wr(slow)} · <span class="${cls(tot(slow))}">${fmt(tot(slow))}</span> USDT`);

  // --- бакеты
  const bk = BUCKETS.map(([name,lo,hi,grp]) => {
    const s = P.filter(p => p.dur>=lo && p.dur<hi), n = s.length;
    return { name, grp, n, win: n ? s.filter(p=>p.net>0).length/n*100 : null,
             avg: n ? avg(s.map(p=>p.pct)) : null, pnl: tot(s) };
  });
  const val = b => !b.n ? null : metric==="avg" ? b.avg : metric==="pnl" ? b.pnl : b.win;
  const mLabel = {avg:"Средний % на сделку", pnl:"Суммарный PnL, USDT", win:"Win rate, %"}[metric];
  const dotColor = b => { const v=val(b); return v==null ? "transparent" : metric==="win" ? "#f0b90b" : v>=0 ? "#2ebd85" : "#f6465d"; };

  if (charts.b) charts.b.destroy();
  charts.b = new Chart($("cBuck"), {
    data:{ labels: bk.map(b => [b.name, b.n + " шт"]),
      datasets:[
        { type:"bar", label:"Позиций закрылось", data:bk.map(b=>b.n),
          backgroundColor:bk.map(b=>b.grp?"rgba(160,108,255,.75)":"rgba(76,141,255,.75)"), yAxisID:"y", order:2 },
        { type:"line", label:mLabel, data:bk.map(val), showLine:false, pointRadius:8, pointHoverRadius:11,
          pointBackgroundColor:bk.map(dotColor), pointBorderColor:"#0e1116", pointBorderWidth:2, yAxisID:"y2", order:1 } ] },
    options:{ responsive:true, maintainAspectRatio:false, animation:false,
      plugins:{ legend:{labels:{color:"#e6e9ee"}},
        tooltip:{ callbacks:{ afterBody:items => { const b=bk[items[0].dataIndex];
          return b.n ? [`Позиций: ${b.n}`, `Win: ${b.win.toFixed(0)}%`, `Ср. %: ${fmt(b.avg)}%`, `Σ PnL: ${fmt(b.pnl)}`] : ["нет позиций"]; } } } },
      scales:{ x:{ticks:{color:"#8b94a3"},grid:{display:false}},
        y:{...yScale, position:"left", beginAtZero:true, title:{display:true,text:"позиций",color:"#8b94a3"}, ticks:{color:"#8b94a3",precision:0}},
        y2:{...yScale, position:"right", grid:{drawOnChartArea:false}, title:{display:true,text:mLabel,color:"#8b94a3"}} } } });

  // --- scatter: каждая позиция точкой
  const pt = p => ({ x:Math.max(p.dur/6e4, 0.5), y:p.pct, p });
  const tickSet = [1,5,10,30,60,120,240,480,1440,4320];
  const tickLbl = v => v<60 ? v+" м" : v<1440 ? (v/60)+" ч" : (v/1440)+" д";
  if (charts.s) charts.s.destroy();
  charts.s = new Chart($("cScatter"), { type:"scatter",
    data:{ datasets:[
      { label:"Прибыль", data:P.filter(p=>p.net>0).map(pt), backgroundColor:"rgba(46,189,133,.65)", pointRadius:4 },
      { label:"Убыток",  data:P.filter(p=>p.net<=0).map(pt), backgroundColor:"rgba(246,70,93,.75)", pointRadius:4 } ] },
    options:{ responsive:true, maintainAspectRatio:false, animation:false, parsing:false,
      plugins:{ legend:{labels:{color:"#e6e9ee"}},
        tooltip:{ callbacks:{ label:c => { const p=c.raw.p;
          return `${p.symbol} ${p.side} · ${fmtDur(p.dur)} · ${fmt(p.pct)}% · ${fmt(p.net)} USDT`; } } } },
      scales:{ x:{ type:"logarithmic", min:0.5, grid:{color:"#262c36"},
          afterBuildTicks: ax => { ax.ticks = tickSet.map(v=>({value:v})); },
          ticks:{ color:"#8b94a3", callback:v=>tickLbl(v) },
          title:{display:true,text:"время удержания (лог. шкала)",color:"#8b94a3"} },
        y:{...yScale, title:{display:true,text:"результат, %",color:"#8b94a3"}} } } });

  const totN = P.length || 1;
  document.querySelector("#tblB tbody").innerHTML = bk.map(b =>
    `<tr><td>${b.name}</td><td>${b.n}</td><td>${(b.n/totN*100).toFixed(1)}%</td>
     <td>${b.n ? b.win.toFixed(0)+"%" : "-"}</td><td>${b.n ? pc(b.avg) : "-"}</td>
     <td>${b.n ? c2(b.pnl) : "-"}</td></tr>`).join("");
}
const c2 = v => `<span class="${cls(v)}">${fmt(v)}</span>`;

setRange(0);
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------
def parse_date(s, end_of_day=False):
    d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if end_of_day:
        d += timedelta(days=1) - timedelta(milliseconds=1)
    return int(d.timestamp() * 1000)


def main():
    ap = argparse.ArgumentParser(description="Binance Futures PnL + аналитика -> HTML")
    ap.add_argument("--env", default=".env", help="путь к .env файлу (по умолчанию .env)")
    ap.add_argument("--days", type=int, default=90, help="сколько дней назад (по умолчанию 90)")
    ap.add_argument("--start", help="начало периода YYYY-MM-DD (UTC), перекрывает --days")
    ap.add_argument("--end", help="конец периода YYYY-MM-DD (UTC), по умолчанию сейчас")
    ap.add_argument("--testnet", action="store_true", help="использовать Futures Testnet")
    ap.add_argument("--no-trades", action="store_true", help="не считать аналитику позиций (быстрее)")
    ap.add_argument("--lookback", type=int, default=7,
                    help="сколько дней до закрытия искать открытие позиции (по умолчанию 7)")
    ap.add_argument("--out", default="binance_pnl.html", help="имя выходного файла")
    ap.add_argument("--open", action="store_true", help="открыть результат в браузере")
    args = ap.parse_args()

    env_path = load_env(args.env)
    if env_path:
        print(f"Ключи из: {env_path}")
    else:
        print(f"Файл {args.env} не найден - беру переменные окружения.")

    key = env_first("BINANCE_API_KEY", "API_KEY")
    secret = env_first("BINANCE_API_SECRET", "API_SECRET")
    if not key or not secret:
        sys.exit("Не найдены BINANCE_API_KEY / BINANCE_API_SECRET (положи их в .env).")
    testnet = args.testnet or os.getenv("BINANCE_TESTNET", "").strip().lower() in ("1", "true", "yes")

    now_ms = int(time.time() * 1000)
    end_ms = min(parse_date(args.end, True) if args.end else now_ms, now_ms)
    start_ms = parse_date(args.start) if args.start else end_ms - args.days * DAY

    api = Binance(key, secret, TESTNET if testnet else MAINNET)

    print(f"[{'TESTNET' if testnet else 'REAL'}] история: "
          f"{datetime.fromtimestamp(start_ms/1000):%Y-%m-%d} -> {datetime.fromtimestamp(end_ms/1000):%Y-%m-%d}")
    raw = api.income(start_ms, end_ms)

    rows, skipped = [], 0
    for it in raw:
        if it.get("asset") not in STABLES:
            skipped += 1
            continue
        rows.append({"t": int(it["time"]), "type": it["incomeType"],
                     "symbol": it.get("symbol") or "", "income": float(it["income"])})
    print(f"Записей начислений: {len(rows)}" + (f" (пропущено не-стейбл: {skipped})" if skipped else ""))

    try:
        bal = api.balance_now()
    except Exception as e:
        print(f"Не удалось получить баланс ({e}) - кривая баланса не будет показана.")
        bal = None

    # ---- позиции
    positions, orphans = [], 0
    if not args.no_trades:
        times_by_symbol = {}
        for r in rows:
            if r["type"] == "REALIZED_PNL" and r["symbol"]:
                times_by_symbol.setdefault(r["symbol"], []).append(r["t"])
        syms = sorted(times_by_symbol)
        print(f"Загружаю исполнения по {len(syms)} символам (это может занять несколько минут) ...")
        for i, sym in enumerate(syms, 1):
            fills = []
            for a, b in merged_windows(times_by_symbol[sym], args.lookback * DAY, now_ms):
                fills += api.user_trades(sym, a, b)
            pos, orph = build_positions(sym, fills)
            orphans += orph
            positions += [p for p in pos if start_ms <= p["close"] <= end_ms]
            print(f"  [{i}/{len(syms)}] {sym}: исполнений {len(fills)}, позиций {len(pos)}")
        print(f"Закрытых позиций: {len(positions)}"
              + (f" (закрытий без известного открытия: {orphans} - попробуй --lookback побольше)" if orphans else ""))

    payload = {"rows": rows, "positions": positions, "balance_now": bal,
               "start": start_ms, "end": end_ms, "testnet": testnet}
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    html = HTML.replace("__DATA__", data)

    Path(args.out).write_text(html, encoding="utf-8")
    path = os.path.abspath(args.out)
    print(f"Готово: {path}")
    if args.open:
        webbrowser.open("file://" + path)


if __name__ == "__main__":
    main()
