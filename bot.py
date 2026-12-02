import os
import sys
import time
import sqlite3
import requests

# ================= الإعدادات =================
TG_TOKEN = os.environ.get('TG_TOKEN', '')
TG_CHAT = os.environ.get('TG_CHAT', '')

POSITION_USD = 50        # حجم افتراضي للحساب فقط؛ البوت لا ينفذ صفقات
RR = 1.5                 # الهدف = 1.5 ضعف المخاطرة
MAX_STOP_PCT = 6.0       # أقصى مسافة لوقف الخسارة %
MIN_STOP_PCT = 0.3       # أقل مسافة لوقف الخسارة %
MIN_VOL_RATIO = 2.0      # الفوليوم الحالي مقارنة بمتوسط 20 شمعة
MIN_LIQUIDITY = 100000   # أقل سيولة بالدولار
MIN_VOL24H = 300000      # أقل حجم تداول 24 ساعة
TOP_N = 60               # عدد العملات التي يفحصها (الأعلى حجماً)
TRADE_COOLDOWN_H = 4     # مدة منع تكرار إشارة الصفقة
RADAR_COOLDOWN_H = 2     # مدة منع تكرار تنبيه الرادار
EXPIRE_H = 24            # تنتهي الإشارة بعد هذه المدة
DB = os.environ.get('DB_PATH', 'signals.db')

BASE = 'https://www.binance.com/bapi/defi/v1/public'
TOKENS_URL = BASE + '/wallet-direct/buw/wallet/cex/alpha/all/token/list'
KLINES_URL = BASE + '/alpha-trade/klines'
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}


def get_json(url, params=None):
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, headers=HEADERS, timeout=15)
            if response.status_code == 200:
                return response.json()
            print('HTTP', response.status_code, url)
        except (requests.RequestException, ValueError) as exc:
            print('ERR', exc)
        if attempt < 2:
            time.sleep(1)
    return None


def tg(text):
    if not TG_TOKEN or not TG_CHAT:
        print(text)
        return
    try:
        response = requests.post(
            'https://api.telegram.org/bot' + TG_TOKEN + '/sendMessage',
            data={'chat_id': TG_CHAT, 'text': text},
            timeout=15,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        print('TG ERR', exc)


def fnum(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def fp(value):
    if value >= 1:
        result = '{:.4f}'.format(value)
    elif value >= 0.01:
        result = '{:.6f}'.format(value)
    else:
        result = '{:.10f}'.format(value)
    return result.rstrip('0').rstrip('.')


# ================= جلب البيانات =================
def get_tokens():
    data = get_json(TOKENS_URL)
    if not data or not data.get('data'):
        print('no token data:', str(data)[:200])
        return []

    tokens = []
    for token in data['data']:
        if not token.get('alphaId'):
            continue
        if token.get('offline') or token.get('cexOffDisplay'):
            continue
        if fnum(token.get('liquidity')) < MIN_LIQUIDITY:
            continue
        if fnum(token.get('volume24h')) < MIN_VOL24H:
            continue
        tokens.append(token)

    tokens.sort(key=lambda token: fnum(token.get('volume24h')), reverse=True)
    return tokens[:TOP_N]


def get_klines(pair, interval, limit=200):
    data = get_json(KLINES_URL, {'symbol': pair, 'interval': interval, 'limit': limit})
    time.sleep(0.15)
    if not data or not data.get('data'):
        return None

    candles = []
    try:
        for row in data['data']:
            candles.append({
                't': int(row[0]),
                'o': float(row[1]),
                'h': float(row[2]),
                'l': float(row[3]),
                'c': float(row[4]),
                'v': float(row[5]),
            })
    except (IndexError, TypeError, ValueError) as exc:
        print('Invalid kline data for', pair, interval, exc)
        return None
    # حذف الشمعة الأخيرة لأنها قد لا تكون اكتملت.
    return candles[:-1]


def to_10m(candles_5m):
    # فريم 10 دقائق غير متاح هنا، لذلك نبنيه من كل شمعتين 5 دقائق.
    result = []
    index = 0
    while index < len(candles_5m) and (candles_5m[index]['t'] // 60000) % 10 != 0:
        index += 1
    while index + 1 < len(candles_5m):
        first, second = candles_5m[index], candles_5m[index + 1]
        result.append({
            't': first['t'],
            'o': first['o'],
            'h': max(first['h'], second['h']),
            'l': min(first['l'], second['l']),
            'c': second['c'],
            'v': first['v'] + second['v'],
        })
        index += 2
    return result


# ================= المؤشرات =================
def ema(values, period):
    if not values:
        return []
    multiplier = 2.0 / (period + 1)
    current = values[0]
    result = [current]
    for value in values[1:]:
        current = value * multiplier + current * (1 - multiplier)
        result.append(current)
    return result


def atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0
    true_ranges = []
    for index in range(1, len(candles)):
        current = candles[index]
        previous = candles[index - 1]
        true_ranges.append(max(
            current['h'] - current['l'],
            abs(current['h'] - previous['c']),
            abs(current['l'] - previous['c']),
        ))
    recent = true_ranges[-period:]
    return sum(recent) / len(recent)


def bandwidth(closes, period=20):
    segment = closes[-period:]
    if len(segment) < period:
        return 0.0
    mean = sum(segment) / period
    if not mean:
        return 0.0
    deviation = (sum((value - mean) ** 2 for value in segment) / period) ** 0.5
    return 4 * deviation / mean


def squeeze_1h(candles_1h):
    # عرض البولنجر الحالي ضمن أقل 25% من القيم المحسوبة.
    closes = [candle['c'] for candle in candles_1h]
    if len(closes) < 60:
        return False
    widths = [bandwidth(closes[:index], 20) for index in range(20, len(closes) + 1)]
    current = widths[-1]
    sorted_widths = sorted(widths)
    return current <= sorted_widths[int(len(sorted_widths) * 0.25)]


def trend_up(candles, period=20):
    closes = [candle['c'] for candle in candles]
    if len(closes) < period + 5:
        return False
    averages = ema(closes, period)
    return closes[-1] > averages[-1] and averages[-1] > averages[-4]


# ================= التحليل =================
def analyze(token):
    pair = token['alphaId'] + 'USDT'
    symbol = token.get('symbol') or token['alphaId']

    candles_5m = get_klines(pair, '5m', 200)
    if not candles_5m or len(candles_5m) < 60:
        return None

    price = candles_5m[-1]['c']
    previous_high = max(candle['h'] for candle in candles_5m[-21:-1])
    average_volume = sum(candle['v'] for candle in candles_5m[-21:-1]) / 20
    volume_ratio = candles_5m[-1]['v'] / average_volume if average_volume else 0

    breakout = price > previous_high and volume_ratio >= MIN_VOL_RATIO
    near = price <= previous_high and price >= previous_high * 0.985 and volume_ratio >= 1.5
    if not breakout and not near:
        return None

    # الاتجاه العام يجب أن يكون صاعداً على 4 ساعات وساعة.
    candles_1h = get_klines(pair, '1h', 200)
    candles_4h = get_klines(pair, '4h', 200)
    if not candles_1h or not candles_4h:
        return None
    if not (trend_up(candles_4h) and trend_up(candles_1h)):
        return None

    result = {
        'symbol': symbol,
        'pair': pair,
        'price': price,
        'vol_ratio': volume_ratio,
        'squeeze': squeeze_1h(candles_1h),
        'resistance': previous_high,
    }

    if near:
        result['kind'] = 'RADAR'
        return result

    # للدخول الافتراضي: تأكيد الاتجاه على 10 دقائق و5 دقائق.
    if not (trend_up(to_10m(candles_5m)) and trend_up(candles_5m)):
        return None

    average_true_range = atr(candles_5m, 14)
    swing_low = min(candle['l'] for candle in candles_5m[-10:])
    stop = max(swing_low, price - 2 * average_true_range)
    if stop >= price:
        stop = price - 1.5 * average_true_range
    risk = price - stop
    if price <= 0 or risk <= 0:
        return None
    stop_pct = risk / price * 100
    if stop_pct > MAX_STOP_PCT or stop_pct < MIN_STOP_PCT:
        return None

    target = price + RR * risk
    result.update({
        'kind': 'TRADE',
        'entry': price,
        'stop': stop,
        'target': target,
        'stop_pct': stop_pct,
        'tp_pct': (target - price) / price * 100,
    })
    return result


# ================= قاعدة البيانات =================
def db():
    connection = sqlite3.connect(DB)
    connection.execute(
        'CREATE TABLE IF NOT EXISTS signals ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, symbol TEXT, '
        'pair TEXT, kind TEXT, entry REAL, stop REAL, target REAL, '
        'status TEXT, closed_ts INTEGER)'
    )
    connection.commit()
    return connection


def recently(connection, pair, kind, hours):
    since = int(time.time()) - hours * 3600
    row = connection.execute(
        'SELECT 1 FROM signals WHERE pair=? AND kind=? AND ts>? LIMIT 1',
        (pair, kind, since),
    ).fetchone()
    return row is not None


def has_open(connection, pair):
    row = connection.execute(
        "SELECT 1 FROM signals WHERE pair=? AND kind='TRADE' AND status='OPEN' LIMIT 1",
        (pair,),
    ).fetchone()
    return row is not None


def save(connection, signal, status):
    connection.execute(
        'INSERT INTO signals (ts,symbol,pair,kind,entry,stop,target,status) '
        'VALUES (?,?,?,?,?,?,?,?)',
        (int(time.time()), signal['symbol'], signal['pair'], signal['kind'],
         signal.get('entry', signal['price']), signal.get('stop'),
         signal.get('target'), status),
    )
    connection.commit()


# ================= متابعة الإشارات =================
def track(connection):
    rows = connection.execute(
        "SELECT id, ts, symbol, pair, entry, stop, target FROM signals "
        "WHERE kind='TRADE' AND status='OPEN'"
    ).fetchall()
    now = int(time.time())
    for signal_id, timestamp, symbol, pair, entry, stop, target in rows:
        candles = get_klines(pair, '5m', 200) or []
        result = None
        for candle in candles:
            if candle['t'] / 1000.0 <= timestamp:
                continue
            # إذا لمست الشمعة الوقف والهدف معاً، نحتسبها خسارة بشكل محافظ.
            if candle['l'] <= stop:
                result = 'LOSS'
                break
            if candle['h'] >= target:
                result = 'WIN'
                break
        if not result and now - timestamp > EXPIRE_H * 3600:
            result = 'EXPIRED'
        if not result:
            continue

        connection.execute(
            'UPDATE signals SET status=?, closed_ts=? WHERE id=?',
            (result, now, signal_id),
        )
        connection.commit()
        if result == 'WIN':
            profit = (target - entry) / entry * POSITION_USD
            tg('✅ ضرب الهدف | {}\nالربح التقريبي {:.2f}$ (على صفقة {}$)'.format(
                symbol, profit, POSITION_USD))
        elif result == 'LOSS':
            loss = (entry - stop) / entry * POSITION_USD
            tg('❌ ضرب وقف الخسارة | {}\nالخسارة التقريبية {:.2f}$ (على صفقة {}$)'.format(
                symbol, loss, POSITION_USD))
        else:
            tg('⏱ انتهت الإشارة بدون هدف ولا وقف | {}'.format(symbol))


def stats(connection):
    rows = connection.execute(
        "SELECT status, COUNT(*) FROM signals WHERE kind='TRADE' GROUP BY status"
    ).fetchall()
    counts = dict(rows)
    wins, losses = counts.get('WIN', 0), counts.get('LOSS', 0)
    completed = wins + losses
    win_rate = wins / completed * 100 if completed else 0
    tg('📊 إحصائيات البوت\nرابحة: {}\nخاسرة: {}\nمنتهية: {}\nمفتوحة: {}\nنسبة النجاح: {:.0f}%'.format(
        wins, losses, counts.get('EXPIRED', 0), counts.get('OPEN', 0), win_rate))


# ================= رسائل التنبيه =================
def msg_trade(signal):
    estimated_profit = signal['tp_pct'] / 100 * POSITION_USD
    estimated_loss = signal['stop_pct'] / 100 * POSITION_USD
    return (
        '🚀 إشارة شراء افتراضية | {sym}\n'
        'الدخول: {entry}\n'
        'وقف الخسارة: {stop} (-{stop_pct:.2f}%)\n'
        'الهدف: {target} (+{target_pct:.2f}%)\n'
        'ربح/خسارة مستهدف: 1:{rr}\n'
        'تقدير على حجم {position}$: ربح ≈ {profit:.2f}$ / خسارة ≈ {loss:.2f}$\n'
        'الفريمات: 4h ✅ 1h ✅ 10m ✅ 5m ✅\n'
        'الفوليوم: x{volume:.1f} | ضغط تذبذب: {squeeze}\n'
        'تنبيه: إشارة تحليلية وليست توصية أو تنفيذ صفقة.'
    ).format(
        sym=signal['symbol'], entry=fp(signal['entry']), stop=fp(signal['stop']),
        stop_pct=signal['stop_pct'], target=fp(signal['target']),
        target_pct=signal['tp_pct'], rr=RR, position=POSITION_USD,
        profit=estimated_profit, loss=estimated_loss,
        volume=signal['vol_ratio'], squeeze='✅' if signal['squeeze'] else '❌',
    )


def msg_radar(signal):
    return (
        '📡 رادار: السعر قريب من المقاومة | {sym}\n'
        'السعر: {price}\n'
        'المقاومة القريبة: {resistance}\n'
        'الفوليوم: x{volume:.1f} | ضغط تذبذب: {squeeze}\n'
        'الاتجاه 4h و1h صاعد. راقب كسر المقاومة؛ هذا تنبيه تحليلي فقط.'
    ).format(
        sym=signal['symbol'], price=fp(signal['price']),
        resistance=fp(signal['resistance']), volume=signal['vol_ratio'],
        squeeze='✅' if signal['squeeze'] else '❌',
    )


def main():
    connection = db()
    try:
        if len(sys.argv) > 1 and sys.argv[1] == 'stats':
            stats(connection)
            return

        track(connection)
        tokens = get_tokens()
        print('tokens to scan:', len(tokens))

        for token in tokens:
            try:
                signal = analyze(token)
            except Exception as exc:
                print('ERR', token.get('symbol'), exc)
                continue
            if not signal:
                continue

            if signal['kind'] == 'TRADE':
                if has_open(connection, signal['pair']) or recently(
                    connection, signal['pair'], 'TRADE', TRADE_COOLDOWN_H
                ):
                    continue
                save(connection, signal, 'OPEN')
                tg(msg_trade(signal))
            else:
                if recently(connection, signal['pair'], 'RADAR', RADAR_COOLDOWN_H):
                    continue
                save(connection, signal, 'INFO')
                tg(msg_radar(signal))
    finally:
        connection.close()


if __name__ == '__main__':
    main()
