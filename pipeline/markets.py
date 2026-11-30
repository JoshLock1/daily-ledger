"""Market and macro data from free, keyless endpoints.

- Yahoo Finance chart JSON (unofficial, no key; may rate-limit cloud IPs): query1.finance.yahoo.com/v8/finance/chart/<sym>
- FRED public CSV (long macro history): https://fred.stlouisfed.org/graph/fredgraph.csv?id=<series>

Each market tries Alpha Vantage (if configured; ETF stand-ins), then Yahoo, then the FRED series named in config.\nEach series fails independently and is reported in data/health.json.
"""
import csv
import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from datetime import datetime, timezone
from pathlib import Path

from ingest import fetch


def parse_csv_series(raw, value_col):
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8", "replace")))
    out = []
    for r in rows:
        try:
            out.append([r["Date" if "Date" in r else "observation_date" if "observation_date" in r else "DATE"], float(r[value_col])])
        except (KeyError, ValueError, TypeError):
            continue
    return out


BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def parse_yahoo(raw):
    res = json.loads(raw)["chart"]["result"][0]
    out = []
    for ts, close in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
        if close is not None:
            out.append([datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d"), round(float(close), 4)])
    if len(out) < 2:
        raise ValueError("no data returned")
    return out


def yahoo(sym, fetcher=None):
    """Try both Yahoo hosts, pausing between tries (cloud IPs are often rate-limited)."""
    fetcher = fetcher or (lambda u: fetch(u, ua=BROWSER_UA, retries=1))
    last = None
    for host in ("query2", "query1"):
        try:
            return parse_yahoo(fetcher(f"https://{host}.finance.yahoo.com/v8/finance/chart/{quote(sym)}?range=2y&interval=1d"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1)
    raise last


def parse_alphavantage(raw):
    d = json.loads(raw)
    ts = d.get("Time Series (Daily)")
    if not ts:
        msg = d.get("Note") or d.get("Information") or d.get("Error Message") or "unexpected response"
        raise ValueError(f"Alpha Vantage: {msg}"[:160])
    out = [[day, float(v["4. close"])] for day, v in sorted(ts.items())]
    if len(out) < 2:
        raise ValueError("no data returned")
    return out


_AV_LOCK = threading.Lock()


def alphavantage(symbol, fetcher=None):
    key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if not key:
        raise ValueError("ALPHAVANTAGE_API_KEY not set")
    url = f"https://www.alphavantage.co/query?function=TIME_SERIES_DAILY&symbol={quote(symbol)}&outputsize=compact&apikey={key}"
    if fetcher:
        return parse_alphavantage(fetcher(url))
    with _AV_LOCK:  # one at a time, 1s apart, to respect the free tier's burst limit
        raw = fetch(url)
        time.sleep(1.2)
    return parse_alphavantage(raw)


def yoy(series, lag):
    return [[series[i][0], round((series[i][1] / series[i - lag][1] - 1) * 100, 2)] for i in range(lag, len(series))]


def fred(series_id, transform="level", fetcher=fetch):
    raw = fetcher(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}")
    first = raw.decode("utf-8", "replace").splitlines()[0].split(",")
    col = first[1] if len(first) > 1 else series_id
    s = parse_csv_series(raw, col)
    if len(s) < 2:
        raise ValueError("no data returned")
    if transform == "yoy":
        lag = 4 if series_id == "GDPC1" else 12
        s = yoy(s, lag)
    return s


def pct(a, b):
    return round((a / b - 1) * 100, 2) if b else None


def snapshot(series):
    last, prev = series[-1], series[-2]
    def back(n):
        return series[-1 - n][1] if len(series) > n else None
    year = series[-252:]
    return {"date": last[0], "last": last[1], "prev": prev[1], "chg": round(last[1] - prev[1], 4),
            "chg_pct": pct(last[1], prev[1]), "chg_5d_pct": pct(last[1], back(5)), "chg_1m_pct": pct(last[1], back(21)),
            "hi_52w": max(v for _, v in year), "lo_52w": min(v for _, v in year)}


def refresh(config, out_path, health_path, now=None, yahoo_fetch=None, fred_fetch=None, av_fetch=None):
    now = now or datetime.now(timezone.utc)
    result = {"updated": now.isoformat(), "markets": [], "macro": []}
    health = json.loads(Path(health_path).read_text()) if Path(health_path).exists() else {"sources": {}}
    prev = {}
    if Path(out_path).exists():
        try:
            prev = {m["id"]: m for m in json.loads(Path(out_path).read_text()).get("markets", [])}
        except (ValueError, KeyError):
            prev = {}

    cached, todo = {}, []
    for m in config["markets"]:
        old = prev.get(m["id"])
        # Alpha Vantage free tier is ~25 requests/day: reuse a fresh Alpha Vantage result instead of re-fetching.
        if old and old.get("via") == "AlphaVantage" and old.get("fetched"):
            if (now - datetime.fromisoformat(old["fetched"])).total_seconds() < 20 * 3600:
                cached[m["id"]] = old
                continue
        todo.append(m)

    def work(m):
        s, via, errs = None, None, []
        attempts = []
        if m.get("av"):
            attempts.append(("AlphaVantage", lambda: alphavantage(m["av"]["symbol"], **({"fetcher": av_fetch} if av_fetch else {}))))
        if m.get("yahoo"):
            attempts.append(("Yahoo", lambda: yahoo(m["yahoo"], **({"fetcher": yahoo_fetch} if yahoo_fetch else {}))))
        if m.get("fred"):
            attempts.append(("FRED", lambda: fred(m["fred"], "level", **({"fetcher": fred_fetch} if fred_fetch else {}))))
        for label, fn in attempts:
            try:
                s, via = fn(), label
                break
            except Exception as e:  # noqa: BLE001
                errs.append(f"{label}: {type(e).__name__}: {e}")
        return s, via, errs

    with ThreadPoolExecutor(max_workers=4) as ex:  # parallel, so total time is bounded
        fetched = dict(zip([m["id"] for m in todo], ex.map(work, todo)))

    for m in config["markets"]:
        key = f"Market {m['name']}"
        if m["id"] in cached:
            result["markets"].append(cached[m["id"]])
            health["sources"][key] = {"ok": True, "via": "AlphaVantage (cached)", "checked": now.isoformat()}
            continue
        s, via, errs = fetched[m["id"]]
        old = prev.get(m["id"])
        if s:
            name = m["av"]["name"] if via == "AlphaVantage" else m["name"]  # honest label for ETF stand-ins
            snap = snapshot(s)
            result["markets"].append({**m, "name": name, **snap, "via": via, "fetched": now.isoformat(), "spark": [v for _, v in s[-60:]], "history": s[-260:]})
            health["sources"][key] = {"ok": True, "via": via, "checked": now.isoformat()}
        elif old:
            result["markets"].append({**old, "stale": True})
            health["sources"][key] = {"ok": False, "error": ("kept previous data; " + " | ".join(errs))[:200], "checked": now.isoformat()}
        else:
            health["sources"][key] = {"ok": False, "error": " | ".join(errs)[:200], "checked": now.isoformat()}

    def fwork(f):
        try:
            return fred(f["id"], f["transform"], **({"fetcher": fred_fetch} if fred_fetch else {})), None
        except Exception as e:  # noqa: BLE001
            return None, e

    with ThreadPoolExecutor(max_workers=4) as ex:
        macro = list(ex.map(fwork, config["fred"]))
    for f, (s, err) in zip(config["fred"], macro):
        if err is None:
            result["macro"].append({**f, "last": s[-1][1], "date": s[-1][0], "history": s[-720:] if len(s) > 720 else s})
            health["sources"][f"FRED {f['id']}"] = {"ok": True, "checked": now.isoformat()}
        else:
            health["sources"][f"FRED {f['id']}"] = {"ok": False, "error": f"{type(err).__name__}: {err}"[:200], "checked": now.isoformat()}
    health["updated"] = now.isoformat()
    Path(out_path).write_text(json.dumps(result))
    Path(health_path).write_text(json.dumps(health, indent=1))
    return result
