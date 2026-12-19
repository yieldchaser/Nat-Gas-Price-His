#!/usr/bin/env python3
"""
Fetch daily closes for the active Henry Hub and Dutch TTF contract strips from
Yahoo Finance and write data/live_quotes.json (served to the dashboard) plus
data/latest.json, a ~1 KB heartbeat the browser polls to know when to reload.

The feed only needs to cover what the daily archive job has not yet absorbed:
contracts already in the archive get the last 3 months (the archive job merges
the feed into the CSV archive every day); contracts not yet archived — e.g. a
newly listed back month — get their full history so nothing is lost.

Nothing is written when no price changed (weekends, holidays, a repeated run),
so the workflow commits — and GitHub Pages redeploys — only on real updates.

Also refreshes the recent Yahoo window of data/fx_eurusd.json (the daily
EURUSD history built by build_fx.py from Yahoo, FRED and ECB) so TTF can be
converted into USD/MMBtu at each date's own exchange rate.
"""

import concurrent.futures
import json
import os
import urllib.request

from archive_io import csv_path, internal_ticker
from datetime import datetime, timezone

CODES = 'FGHJKMNQUVXZ'
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
OUT = os.path.join(ROOT, 'data', 'live_quotes.json')
FX_OUT = os.path.join(ROOT, 'data', 'fx_eurusd.json')
LATEST = os.path.join(ROOT, 'data', 'latest.json')
RECENT_RANGE = '3mo'
NEW_RANGE = '5y'
HH_MONTHS, TTF_MONTHS = 72, 36


def strip_tickers(prefix, months, now):
    out = []
    for k in range(months):
        idx = now.month - 1 + k
        out.append(f'{prefix}{CODES[idx % 12]}{(now.year + idx // 12) % 100:02d}.NYM')
    return out


def fetch(ticker, rng=RECENT_RANGE):
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range={rng}'
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; nat-gas-feed/2.0)'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode('utf-8'))
        res = (raw.get('chart') or {}).get('result')
        if not res:
            return ticker, None
        ts = res[0].get('timestamp') or []
        closes = ((res[0].get('indicators') or {}).get('quote') or [{}])[0].get('close') or []
        pts, seen = [], set()
        for t, p in zip(ts, closes):
            if p is None or p <= 0:
                continue
            d = datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%d')
            if d in seen:          # Yahoo occasionally repeats the live bar
                pts[-1]['p'] = round(float(p), 4)
                continue
            seen.add(d)
            pts.append({'d': len(pts) + 1, 'p': round(float(p), 4), 'date': d})
        return ticker, pts or None
    except Exception:
        return ticker, None


def update_fx(recent):
    """Merge Yahoo EURUSD closes into fx_eurusd.json, keeping per-date sources.

    The file is built by build_fx.py (Yahoo > FRED > ECB from 1999); here the
    recent Yahoo window overwrites matching dates and is tagged 'Y'. Weekend
    bars are skipped.
    """
    hist, src, meta = {}, {}, {}
    if os.path.exists(FX_OUT):
        with open(FX_OUT) as f:
            old = json.load(f)
        meta = old.get('meta', {})
        hist = dict(zip(old.get('dates', []), old.get('rate', [])))
        src = dict(zip(old.get('dates', []), old.get('src') or 'Y' * len(hist)))
    if not hist or min(hist) > '2005-01-01':      # not yet backfilled
        _, full = fetch('EURUSD=X', 'max')
        recent = (full or []) + (recent or [])
    for p in recent or []:
        if datetime.strptime(p['date'], '%Y-%m-%d').weekday() < 5:
            hist[p['date']] = p['p']
            src[p['date']] = 'Y'
    if not hist:
        return
    dates = sorted(hist)
    meta.update({'pair': 'EURUSD', 'unit': 'USD per EUR', 'updatedAt': datetime.now(timezone.utc).isoformat()})
    meta['counts'] = {c: sum(src[d] == c for d in dates) for c in 'YFE'}
    with open(FX_OUT, 'w') as f:
        json.dump({'meta': meta, 'dates': dates, 'rate': [hist[d] for d in dates],
                   'src': ''.join(src[d] for d in dates)}, f, separators=(',', ':'))


# ── ICE Endex TTF strip (fills months Yahoo does not list) ──────────────
# Yahoo lists only a handful of NYMEX TTF months. ICE publishes delayed
# quotes for every listed ICE Endex TTF month (the same series as this
# archive: Barchart's TG data matches it 519/519 days). The endpoint is
# undocumented (community-known productId 4331 / hubId 7979), so it is used
# defensively: nothing is kept unless the response parses as expected AND
# ICE agrees with Yahoo within 3% on at least 2 months both quote that day.
ICE_TTF_URL = ('https://www.ice.com/marketdata/DelayedMarkets.shtml'
               '?getContractsAsJson=&productId=4331&hubId=7979')
MONTH_ABBR = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def _ice_strip_to_yahoo(strip):
    """'Jan27' / 'Jan 27' / 'Jan-27' -> 'TTFF27.NYM' (None if unrecognised)."""
    import re
    m = re.match(r'^\s*([A-Za-z]{3})[\s\-]?(\d{2})\s*$', str(strip or ''))
    if not m or m.group(1).title() not in MONTH_ABBR:
        return None
    return f"TTF{CODES[MONTH_ABBR.index(m.group(1).title())]}{m.group(2)}.NYM"


def ice_ttf_points(yahoo_quotes, today):
    """{yahoo_ticker: price} for TTF months from ICE, validated against Yahoo."""
    try:
        req = urllib.request.Request(ICE_TTF_URL, headers={'User-Agent': 'Mozilla/5.0 (compatible; nat-gas-feed/2.0)',
                                                           'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=20) as resp:
            rows = json.loads(resp.read().decode('utf-8'))
    except Exception as exc:
        print(f'ICE TTF: unavailable ({exc})')
        return {}
    if not isinstance(rows, list):
        print('ICE TTF: unexpected response shape; ignored')
        return {}
    ice = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        t = _ice_strip_to_yahoo(r.get('marketStrip'))
        px = r.get('lastPrice')
        if t and isinstance(px, (int, float)) and 1 < px < 1000:
            ice[t] = round(float(px), 4)
    common = [t for t in ice if t in yahoo_quotes and yahoo_quotes[t] and yahoo_quotes[t][-1]['date'] == today]
    agree = [t for t in common if abs(ice[t] / yahoo_quotes[t][-1]['p'] - 1) <= 0.03]
    if len(common) < 2 or len(agree) < len(common):
        print(f'ICE TTF: {len(ice)} months parsed but cross-check failed '
              f'({len(agree)}/{len(common)} of the months Yahoo also quotes today agree within 3%); ignored')
        return {}
    extra = {t: p for t, p in ice.items() if t not in yahoo_quotes}
    print(f'ICE TTF: validated on {len(common)} months; adding {len(extra)} months Yahoo lacks')
    return extra


def fetch_range(ticker):
    """Short window for archived contracts, full history for unarchived ones."""
    t = internal_ticker(ticker)
    if t and not os.path.exists(csv_path(t)):
        return ticker, NEW_RANGE
    return ticker, RECENT_RANGE


def front_summary(quotes):
    """Nearest HH contract's last two closes, for the heartbeat file."""
    hh = sorted((k for k in quotes if k.startswith('NG') and k.endswith('.NYM')),
                key=lambda k: (int(k[3:5]), 'FGHJKMNQUVXZ'.index(k[2])))
    for k in hh:
        pts = quotes[k]
        if len(pts) >= 2:
            return {'ticker': k[:-4], 'date': pts[-1]['date'], 'p': pts[-1]['p'],
                    'prevDate': pts[-2]['date'], 'prev': pts[-2]['p']}
    return None


def main():
    now = datetime.now(timezone.utc)
    tickers = ['EURUSD=X'] + strip_tickers('NG', HH_MONTHS, now) + strip_tickers('TTF', TTF_MONTHS, now)
    quotes = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for ticker, pts in pool.map(lambda a: fetch(*a), map(fetch_range, tickers)):
            if pts:
                quotes[ticker] = pts
    # Months Yahoo lacks: one point per day from ICE (archive accumulates history).
    today_iso = now.strftime('%Y-%m-%d')
    for t, px in ice_ttf_points(quotes, today_iso).items():
        prev = []
        try:
            with open(OUT, encoding='utf-8') as f:
                prev = [p for p in json.load(f).get('quotes', {}).get(t, []) if p.get('date') != today_iso]
        except (OSError, ValueError):
            pass
        quotes[t] = (prev + [{'d': len(prev) + 1, 'p': px, 'date': today_iso, 'src': 'ICE'}])[-70:]
    if len(quotes) < 10:
        # Do not overwrite a good feed with a failed sweep.
        raise SystemExit(f'Only {len(quotes)} tickers fetched; keeping previous feed')

    previous = None
    if os.path.exists(OUT):
        try:
            with open(OUT, encoding='utf-8') as f:
                previous = json.load(f).get('quotes')
        except ValueError:
            previous = None
    if previous == quotes:
        print('No price changes since the last run; nothing written')
        return

    meta = {'updatedAt': now.replace(microsecond=0).isoformat(), 'updatedTimestamp': int(now.timestamp() * 1000),
            'tickerCount': len(quotes), 'source': 'Yahoo Finance (NYMEX quotes are delayed ~10 min)'}
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump({'meta': meta, 'quotes': quotes}, f, separators=(',', ':'))
    with open(LATEST, 'w', encoding='utf-8') as f:
        json.dump({**meta, 'front': front_summary(quotes)}, f, separators=(',', ':'))
    update_fx(quotes.get('EURUSD=X'))
    print(f'Compiled {len(quotes)}/{len(tickers)} quotes into {OUT} ({os.path.getsize(OUT) / 1e3:.0f} KB)')


if __name__ == '__main__':
    main()
