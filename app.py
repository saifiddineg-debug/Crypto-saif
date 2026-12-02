import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, render_template, request

import bot as strategy

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
DB_PATH = os.environ.get('DB_PATH', 'signals.db')
SCAN_SECONDS = 90
TIMEFRAMES = [('15m', '15 دقيقة'), ('1h', 'ساعة'), ('4h', '4 ساعات')]

_state_lock = threading.RLock()
_state = {
    'assets': [], 'signals': [], 'updated_at': None, 'error': None,
    'scanning': False, 'threshold': 70,
}
_telegram = {'token': '', 'chat_id': ''}  # ذاكرة العملية فقط، لا تخزن بيانات الاعتماد في SQLite.
_scan_requested = threading.Event()


def connect_db():
    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute('''CREATE TABLE IF NOT EXISTS web_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        pair TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        score INTEGER NOT NULL,
        entry REAL NOT NULL,
        stop REAL NOT NULL,
        target REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'OPEN',
        closed_at INTEGER,
        close_price REAL
    )''')
    connection.commit()
    return connection


def price_text(value):
    return strategy.fp(float(value))


def score_setup(candles, higher_trend, current_trend):
    closes = [c['c'] for c in candles]
    if len(candles) < 30:
        return None
    average = strategy.ema(closes, 20)
    trend = closes[-1] > average[-1] and average[-1] > average[-4]
    prev_high = max(c['h'] for c in candles[-21:-1])
    avg_vol = sum(c['v'] for c in candles[-21:-1]) / 20
    volume_ratio = candles[-1]['v'] / avg_vol if avg_vol else 0
    breakout = closes[-1] > prev_high
    score = 0
    score += 40 if trend else 0
    score += 20 if higher_trend else 0
    score += 20 if volume_ratio >= 1.5 else (10 if volume_ratio >= 1.0 else 0)
    score += 20 if breakout else 0
    # لا تعرض إلا إعدادًا صعوديًا؛ الدرجة ليست احتمال نجاح.
    buy = trend and current_trend and (breakout or volume_ratio >= 1.5)
    atr = strategy.atr(candles, 14)
    price = closes[-1]
    swing_low = min(c['l'] for c in candles[-10:])
    stop = max(swing_low, price - 2 * atr)
    if stop >= price and atr > 0:
        stop = price - 1.5 * atr
    risk = price - stop
    if risk <= 0 or price <= 0:
        buy = False
        stop = price
        target = price
    else:
        target = price + 1.5 * risk
    return {
        'score': min(score, 100), 'buy': buy, 'price': price,
        'stop': stop, 'target': target, 'volume_ratio': volume_ratio,
        'breakout': breakout, 'trend': trend,
    }


def send_telegram(text):
    with _state_lock:
        token, chat_id = _telegram['token'], _telegram['chat_id']
    if not token or not chat_id:
        return
    try:
        response = requests.post(
            'https://api.telegram.org/bot{}/sendMessage'.format(token),
            data={'chat_id': chat_id, 'text': text}, timeout=12,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        print('Telegram send failed:', exc)


def save_signal(asset, timeframe, setup):
    now = int(time.time())
    conn = connect_db()
    try:
        open_row = conn.execute(
            "SELECT id FROM web_signals WHERE pair=? AND timeframe=? AND status='OPEN' LIMIT 1",
            (asset['pair'], timeframe),
        ).fetchone()
        if open_row:
            return None
        cursor = conn.execute(
            'INSERT INTO web_signals (created_at,symbol,pair,timeframe,score,entry,stop,target,status) '
            "VALUES (?,?,?,?,?,?,?,?,'OPEN')",
            (now, asset['symbol'], asset['pair'], timeframe, setup['score'],
             setup['price'], setup['stop'], setup['target']),
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def close_open_trades(candles_by_pair):
    conn = connect_db()
    try:
        rows = conn.execute("SELECT * FROM web_signals WHERE status='OPEN'").fetchall()
        now = int(time.time())
        for row in rows:
            candles = candles_by_pair.get((row['pair'], row['timeframe']), [])
            later = [c for c in candles if c['t'] // 1000 > row['created_at']]
            for candle in later:
                # إذا لامست الشمعة الوقف والهدف معًا، نسجل الوقف أولاً بشكل محافظ.
                if candle['l'] <= row['stop']:
                    conn.execute("UPDATE web_signals SET status='LOSS',closed_at=?,close_price=? WHERE id=?",
                                 (now, row['stop'], row['id']))
                    break
                if candle['h'] >= row['target']:
                    conn.execute("UPDATE web_signals SET status='WIN',closed_at=?,close_price=? WHERE id=?",
                                 (now, row['target'], row['id']))
                    break
            else:
                if now - row['created_at'] > 24 * 3600:
                    conn.execute("UPDATE web_signals SET status='EXPIRED',closed_at=? WHERE id=?",
                                 (now, row['id']))
        conn.commit()
    finally:
        conn.close()


def perform_scan():
    with _state_lock:
        _state['scanning'] = True
        threshold = _state['threshold']
    try:
        tokens = strategy.get_tokens()
        assets, candles_by_pair, new_alerts = [], {}, []
        for token in tokens:
            alpha_id = token.get('alphaId')
            if not alpha_id:
                continue
            pair = alpha_id + 'USDT'
            symbol = token.get('symbol') or alpha_id
            token_asset = {
                'symbol': symbol, 'pair': pair,
                'price': float(token.get('price') or token.get('priceUsd') or 0),
                'volume24h': float(token.get('volume24h') or 0),
                'liquidity': float(token.get('liquidity') or 0),
                'timeframes': {},
            }
            all_candles = {}
            for interval, label in TIMEFRAMES:
                candles = strategy.get_klines(pair, interval, 100) or []
                candles_by_pair[(pair, interval)] = candles
                all_candles[interval] = candles
            trends = {}
            for interval, _ in TIMEFRAMES:
                data = all_candles[interval]
                trends[interval] = strategy.trend_up(data, 20) if data else False
            for interval, label in TIMEFRAMES:
                candles = all_candles[interval]
                if not candles:
                    token_asset['timeframes'][interval] = {'label': label, 'status': 'NO_DATA'}
                    continue
                higher = [trends[t] for t, _ in TIMEFRAMES if t != interval]
                setup = score_setup(candles, sum(higher) >= 1, trends[interval])
                if not setup:
                    token_asset['timeframes'][interval] = {'label': label, 'status': 'WAIT'}
                    continue
                item = {
                    'label': label, 'status': 'WAIT', 'score': setup['score'],
                    'price': setup['price'], 'volume_ratio': setup['volume_ratio'],
                    'breakout': setup['breakout'], 'trend': setup['trend'],
                }
                if setup['buy'] and setup['score'] >= threshold:
                    item.update({'status': 'BUY', 'entry': setup['price'],
                                 'stop': setup['stop'], 'target': setup['target']})
                    signal_id = save_signal(token_asset, interval, setup)
                    if signal_id:
                        new_alerts.append((symbol, interval, label, setup))
                token_asset['timeframes'][interval] = item
            if token_asset['price'] <= 0:
                # استخدم آخر سعر شمعة متاح إذا لم تعرض قائمة الرموز سعرًا.
                token_asset['price'] = next((all_candles[t][-1]['c'] for t, _ in TIMEFRAMES
                                             if all_candles[t]), 0)
            assets.append(token_asset)
        close_open_trades(candles_by_pair)
        for symbol, interval, label, setup in new_alerts:
            send_telegram(
                '🚀 إشارة شراء افتراضية: {}\nالفريم: {}\nالدخول: {}\nوقف الخسارة: {}\nالهدف: {}\nدرجة الترشيح: {}% (ليست احتمال نجاح).'.format(
                    symbol, label, price_text(setup['price']), price_text(setup['stop']),
                    price_text(setup['target']), setup['score'])
            )
        with _state_lock:
            _state.update({'assets': assets, 'updated_at': datetime.now(timezone.utc).isoformat(), 'error': None})
    except Exception as exc:
        with _state_lock:
            _state['error'] = str(exc)[:300]
        print('Market scan failed:', exc)
    finally:
        with _state_lock:
            _state['scanning'] = False


def scan_worker():
    while True:
        _scan_requested.wait(SCAN_SECONDS)
        _scan_requested.clear()
        perform_scan()


def rows_to_dict(rows):
    return [dict(row) for row in rows]


@app.get('/')
def index():
    return render_template('index.html')


@app.get('/api/dashboard')
def dashboard():
    conn = connect_db()
    try:
        trades = rows_to_dict(conn.execute(
            'SELECT * FROM web_signals ORDER BY created_at DESC LIMIT 100'
        ).fetchall())
    finally:
        conn.close()
    with _state_lock:
        payload = dict(_state)
        payload['assets'] = list(_state['assets'])
    wins = sum(1 for trade in trades if trade['status'] == 'WIN')
    losses = sum(1 for trade in trades if trade['status'] == 'LOSS')
    payload['trades'] = trades
    payload['stats'] = {
        'wins': wins, 'losses': losses,
        'open': sum(1 for trade in trades if trade['status'] == 'OPEN'),
        'win_rate': round(wins * 100 / (wins + losses)) if wins + losses else 0,
    }
    return jsonify(payload)


@app.post('/api/settings')
def settings():
    data = request.get_json(silent=True) or {}
    try:
        threshold = int(data.get('threshold', 70))
    except (TypeError, ValueError):
        return jsonify({'error': 'حد الثقة غير صالح'}), 400
    if threshold not in (40, 50, 70):
        return jsonify({'error': 'الخيارات المتاحة هي 40 و50 و70'}), 400
    with _state_lock:
        _state['threshold'] = threshold
    return jsonify({'ok': True, 'threshold': threshold})


@app.post('/api/telegram')
def telegram_settings():
    data = request.get_json(silent=True) or {}
    token = str(data.get('token', '')).strip()
    chat_id = str(data.get('chat_id', '')).strip()
    if bool(token) != bool(chat_id):
        return jsonify({'error': 'أدخل Bot Token وChat ID معًا'}), 400
    if token:
        with _state_lock:
            _telegram.update({'token': token, 'chat_id': chat_id})
        send_telegram('✅ تم ربط تنبيهات Crypto-saif. هذه رسالة اختبار.')
    else:
        with _state_lock:
            _telegram.update({'token': '', 'chat_id': ''})
    return jsonify({'ok': True, 'connected': bool(token)})


@app.post('/api/scan')
def request_scan():
    with _state_lock:
        if _state['scanning']:
            return jsonify({'ok': True, 'message': 'الفحص جارٍ بالفعل'})
    threading.Thread(target=perform_scan, daemon=True).start()
    return jsonify({'ok': True, 'message': 'بدأ الفحص'})


if __name__ == '__main__':
    connect_db().close()
    threading.Thread(target=scan_worker, daemon=True).start()
    threading.Thread(target=perform_scan, daemon=True).start()
    # Loopback only: لا تعرض لوحة الإعدادات العامة على الإنترنت دون إضافة مصادقة.
    app.run(host='127.0.0.1', port=int(os.environ.get('PORT', '5000')), debug=False, threaded=True)
