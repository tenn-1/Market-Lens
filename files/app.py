"""
Market Lens API — live stock data backend using yfinance.

Endpoints:
  GET /api/search?q=apple          -> [{symbol, name, exchange}, ...]
  GET /api/stock/<ticker>?range=6M -> OHLCV + MA20/MA200/RSI/MACD/Bollinger
                                       + golden/death cross dates

range values: 1M, 6M, 1Y, 2Y, 3Y

Data is cached in memory for CACHE_TTL seconds per (ticker, range) so the
dashboard always gets fresh-enough prices without hammering Yahoo on every
click.
"""
import time
import requests
from flask import Flask, jsonify, request
from flask_cors import CORS
import yfinance as yf
import pandas as pd
import numpy as np

app = Flask(__name__)
CORS(app)  # allow the dashboard (any origin, e.g. GitHub Pages) to call this API

CACHE_TTL = 60 * 5  # 5 minutes
_cache = {}

RANGE_MAP = {'1M': '1mo', '6M': '6mo', '1Y': '1y', '2Y': '2y', '3Y': '3y'}


def rsi(series, window=14):
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(window).mean()
    loss = (-delta.clip(upper=0)).rolling(window).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


def macd(series, fast=12, slow=26, signal=9):
    ema_f = series.ewm(span=fast, adjust=False).mean()
    ema_s = series.ewm(span=slow, adjust=False).mean()
    line = ema_f - ema_s
    sig = line.ewm(span=signal, adjust=False).mean()
    return line, sig


def clean(series):
    """Convert a pandas Series to a plain list with real Python None in place
    of NaN. pandas' .where(cond, None) does NOT work for this on float
    columns -- it silently coerces None back to NaN, which then serializes
    as the invalid JSON token `NaN` and breaks the browser's JSON.parse()."""
    return [None if pd.isna(v) else float(v) for v in series]


def find_crosses(ma20, ma200):
    diff = (ma20 - ma200).dropna()
    sign = np.sign(diff)
    flips = sign.diff().fillna(0)
    golden = diff.index[flips == 2].tolist()
    death = diff.index[flips == -2].tolist()
    return golden, death


@app.route('/api/search')
def search():
    q = request.args.get('q', '').strip()
    if len(q) < 1:
        return jsonify([])
    key = f'search:{q.lower()}'
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return jsonify(hit[1])
    try:
        # Yahoo Finance's public (unofficial) search endpoint — returns any ticker, not a fixed list
        r = requests.get(
            'https://query1.finance.yahoo.com/v1/finance/search',
            params={'q': q, 'quotesCount': 8, 'newsCount': 0},
            headers={'User-Agent': 'Mozilla/5.0'}, timeout=5
        )
        quotes = r.json().get('quotes', [])
        results = [{
            'symbol': x.get('symbol'),
            'name': x.get('shortname') or x.get('longname') or x.get('symbol'),
            'exchange': x.get('exchange', '')
        } for x in quotes if x.get('symbol') and x.get('quoteType') == 'EQUITY']
        _cache[key] = (time.time(), results)
        return jsonify(results)
    except Exception as e:
        return jsonify({'error': str(e)}), 502


@app.route('/api/stock/<ticker>')
def stock(ticker):
    ticker = ticker.upper()
    rng = request.args.get('range', '1Y')
    period = RANGE_MAP.get(rng, '1y')
    key = f'stock:{ticker}:{period}'
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return jsonify(hit[1])

    try:
        tk = yf.Ticker(ticker)
        df = tk.history(period='3y', auto_adjust=True)  # fetch 3y once, slice per range
        if df.empty:
            return jsonify({'error': f'No data for {ticker}'}), 404

        close = df['Close']
        ma20, ma200 = close.rolling(20).mean(), close.rolling(200).mean()
        rsi14 = rsi(close)
        macd_line, macd_sig = macd(close)
        bb_mid = close.rolling(20).mean()
        bb_std = close.rolling(20).std()
        golden, death = find_crosses(ma20, ma200)

        payload = {
            'ticker': ticker,
            'name': ticker,
            'sector': 'N/A',
            'dates': df.index.strftime('%Y-%m-%d').tolist(),
            'close': close.round(2).tolist(),
            'volume': df['Volume'].astype(int).tolist(),
            'high': clean(df['High'].round(2)),
            'low': clean(df['Low'].round(2)),
            'ma20': clean(ma20.round(2)),
            'ma200': clean(ma200.round(2)),
            'rsi14': clean(rsi14.round(1)),
            'macd': clean(macd_line.round(3)),
            'macdSignal': clean(macd_sig.round(3)),
            'bbUpper': clean((bb_mid + 2 * bb_std).round(2)),
            'bbLower': clean((bb_mid - 2 * bb_std).round(2)),
            'goldenCrosses': [d.strftime('%Y-%m-%d') for d in golden],
            'deathCrosses': [d.strftime('%Y-%m-%d') for d in death],
            'fetchedAt': int(time.time()),
        }
        _cache[key] = (time.time(), payload)
        return jsonify(payload)
    except Exception as e:
        return jsonify({'error': str(e)}), 502


@app.route('/api/quotes')
def quotes():
    """Latest close for many tickers in ONE Yahoo request (sidebar prices)."""
    symbols = [x.strip().upper() for x in request.args.get('symbols', '').split(',') if x.strip()][:25]
    if not symbols:
        return jsonify({})
    key = 'quotes:' + ','.join(sorted(symbols))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return jsonify(hit[1])
    try:
        df = yf.download(symbols, period='5d', auto_adjust=True, progress=False,
                         group_by='ticker', threads=True)
        out = {}
        for sym in symbols:
            try:
                try:
                    sub = df[sym]
                except KeyError:
                    sub = df
                c = sub['Close']
                if hasattr(c, 'columns'):
                    c = c.iloc[:, 0]
                c = c.dropna()
                if len(c):
                    out[sym] = round(float(c.iloc[-1]), 2)
            except Exception:
                pass
        _cache[key] = (time.time(), out)
        return jsonify(out)
    except Exception as e:
        return jsonify({'error': str(e)}), 502


@app.route('/api/intraday/<ticker>')
def intraday(ticker):
    """Intraday bars for the last N sessions (N=1..5), plus extra history for indicator warm-up.
    1 day -> 5-minute bars; 2-5 days -> 15-minute bars."""
    ticker = ticker.upper()
    days = min(max(request.args.get('days', 1, type=int), 1), 5)
    interval, period = ('5m', '5d') if days == 1 else ('15m', '1mo')
    key = f'intra:{ticker}:{days}'
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return jsonify(hit[1])
    try:
        df = yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=True)
        if df.empty:
            return jsonify({'error': f'No intraday data for {ticker}'}), 404
        dates = list(df.index.date)
        keep = set(sorted(set(dates))[-days:])
        session = sum(1 for d in dates if d in keep)
        close = df['Close']
        payload = {
            'ticker': ticker,
            'interval': interval,
            'ts': [t.isoformat() for t in df.index],
            'labels': df.index.strftime('%H:%M' if days == 1 else '%a %H:%M').tolist(),
            'close': clean(close.round(2)),
            'high': clean(df['High'].round(2)),
            'low': clean(df['Low'].round(2)),
            'volume': df['Volume'].astype(int).tolist(),
            'rsi14': clean(rsi(close).round(1)),
            'sessionBars': session,
            'fetchedAt': int(time.time()),
        }
        _cache[key] = (time.time(), payload)
        return jsonify(payload)
    except Exception as e:
        return jsonify({'error': str(e)}), 502


@app.route('/')
def root():
    return jsonify({
        'service': 'Market Lens API',
        'status': 'running',
        'endpoints': ['/api/health', '/api/search?q=', '/api/stock/<ticker>']
    })


@app.route('/api/health')
def health():
    return jsonify({'status': 'ok', 'cached_items': len(_cache)})


if __name__ == '__main__':
    import os
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)