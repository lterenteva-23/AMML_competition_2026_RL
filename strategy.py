"""В train-01 (context) на шаге 1935 вышла новость про «Студпассив» (S02).
В компании отменили 24% заказов при прогнозе 43%. Чем меньше отмен, тем
лучше, поэтому бот засчитывает разницу в 19 п. п. в пользу S02. Если бы
речь шла о заказах конкурента, сигнал для S02 был бы отрицательным.

Чтобы выбрать момент покупки и продажи, я посмотрела, как менялась
середина спреда после хороших новостей. За 48 учебных дней в записях
context нашлось 195 отчётов об одной компании с положительным сигналом
от 6 п. п. и котировками на всех четырёх шагах сравнения. Через 4 секунды
после публикации медианное изменение было нулевым, через 8 секунд
составило +0,55%. Через 20 секунд в 179 случаях из 195 середина спреда
была выше, чем при публикации. Поэтому бот ищет возможность купить
в первые 8 секунд и обычно начинает продавать через 20 секунд.

Перед покупкой бот вычитает из ожидаемого роста две комиссии по 0,05%
и разницу между лучшей ценой продавца и серединой спреда до новости.
Если остаётся меньше 0,2%, бот ждёт.

На шаге 1942 акцию S02 предлагали за 1 148,10 руб. Лимит покупки у бота
был 1 150,10 руб. Заявка дошла бы до биржи не раньше шага 1943. К этому
моменту в записи самая дешёвая акция стоила уже 1 159,90 руб. По такой
цене бот купить не мог, а остаток заявки IOC биржа сразу бы сняла.
"""

import re


_SCOPE = re.compile(
    r'смотрим на (?:свою|конкурирующую) сеть|взяли данные (?:своих площадок|конкурентов)|'
    r'цифры (?:наших точек|соседней сети)'
)
_METRIC = re.compile(
    r'доля (продленных договоров|отмененных заказов|повторных заказов|заявок с доработкой|'
    r'просроченных оплат|заявок без доработки|оплат в срок|расторгнутых договоров)'
)
_BAD = {'отмененных заказов', 'заявок с доработкой', 'просроченных оплат', 'расторгнутых договоров'}
_PCT = re.compile(r'(\d+)\s*%')

_ENTRY = 8
_EXIT = 20
_MAX_USE = 0.85
_SLACK = 18
_EXIT_SLACK = 14
_MIN_DELTA = 6
_MIN_EXPECT = 20
_STOP = 45


def surprise(text):
    body = text.lower().replace('ё', 'е')
    scopes = list(_SCOPE.finditer(body))
    if not scopes:
        return 0

    scope = scopes[-1]
    report = body[scope.end():]
    metric = _METRIC.search(report)
    numbers = list(_PCT.finditer(report))
    if not metric or len(numbers) != 2:
        return 0

    first, second = (int(match.group(1)) for match in numbers)
    prefix = report[:numbers[0].start()]
    if any(word in prefix for word in ('прогнозу', 'ждали', 'план заложили')):
        forecast, actual = first, second
    elif any(word in prefix for word in ('по отчету', 'в реестре', 'составила')):
        actual, forecast = first, second
    else:
        return 0

    delta = actual - forecast
    if metric.group(1) in _BAD:
        delta = -delta
    if any(word in scope.group() for word in ('конкурирующую', 'конкурентов', 'соседней')):
        delta = -delta
    return delta


def init(meta):
    assets = {}
    for symbol, info in meta['instruments'].items():
        assets[symbol] = {
            'tick': info['tick_size_kopecks'],
            'sector': info.get('sector', ''),
            'cap': min(meta.get('max_position', 100), info.get('max_position', 100)),
            'order': min(meta.get('max_order', 10), info.get('max_order', 10)),
            'event': -10000, 'ref': 0.0, 'score': 0.0,
            'buy_until': -1, 'sell_at': -1, 'urgent': False,
            'mid': 0.0, 'mid_t': -2,
        }
    return {
        'assets': assets, 'duration': meta['duration_s'],
        'fee': meta.get('fee_bps', 5), 'last': -1, 'seen': [],
    }


def _midpoint(book):
    bids, asks = book['bids'], book['asks']
    if bids and asks and 0 < bids[0][0] < asks[0][0]:
        return (bids[0][0] + asks[0][0]) / 2
    return 0.0


def _record_news(obs, state):
    t = obs['step']
    assets = state['assets']
    for post in obs.get('news', []):
        ident = post.get('news_id')
        if ident:
            if ident in state['seen']:
                continue
            state['seen'] = (state['seen'] + [ident])[-64:]

        text = post.get('text', '')
        delta = surprise(text)
        if abs(delta) < _MIN_DELTA:
            continue

        names = post.get('mentioned_symbols', [])
        sectors = post.get('mentioned_sectors', [])
        market = '#IKNM' in text.upper()
        symbols = [s for s in assets if market or s in names or assets[s]['sector'] in sectors]
        strength = (30 + 2.6 * abs(delta)) * (0.78 if len(symbols) > 1 else 1)

        for symbol in symbols:
            asset = assets[symbol]
            if delta < 0:
                asset.update(score=0.0, buy_until=-1, sell_at=t, urgent=True)
                continue

            ref = asset['mid'] if asset['mid_t'] == t - 1 else _midpoint(obs['books'][symbol])
            if ref > 0:
                asset.update(event=t, ref=ref, score=strength, buy_until=t + _ENTRY - 1,
                             sell_at=t + _EXIT, urgent=False)


def _command(symbol, side, qty, limit):
    return {
        'type': 'PLACE', 'symbol': symbol, 'side': side, 'tif': 'IOC',
        'qty_lots': int(qty), 'price_ticks': int(limit),
    }


def _buy(symbol, asset, obs, fee):
    book = obs['books'][symbol]
    if not book['bids'] or not book['asks']:
        return None

    bid, ask = int(book['bids'][0][0]), int(book['asks'][0][0])
    low, high = obs['price_bands'].get(symbol, [1, 10**12])
    if not 0 < bid < ask or not low <= ask <= high:
        return None

    ref = asset['ref']
    net_bps = asset['score'] - 2 * fee
    edge = net_bps - 10000 * (ask / ref - 1)
    if edge < _MIN_EXPECT:
        return None

    max_entry = ref * (1 + (net_bps - _MIN_EXPECT) / 10000)
    limit = int(min(high, ask * (1 + _SLACK / 10000), max_entry))
    if limit < ask:
        return None

    portfolio = obs['portfolio']
    capital = max(1, obs['value_half_kopecks'] // 2)
    price = limit * asset['tick']
    commission = (price * fee + 9999) // 10000
    affordable = portfolio['free_cash_kopecks'] // (price + commission)
    max_position = min(asset['cap'], max(1, int(capital * _MAX_USE) // price))
    held = int(portfolio['positions'][symbol]) + int(portfolio['pending_buys'][symbol])
    available = sum(int(q) for p, q in book['asks'] if p <= limit and q > 0)
    qty = min(asset['order'], max_position - held, affordable, available)
    if qty <= 0:
        return None

    priority = (edge - 10000 * (limit - ask) / ask) * qty * ask * asset['tick']
    return priority, _command(symbol, 'BUY', qty, limit)


def _sell(symbol, asset, obs, closing):
    free = int(obs['portfolio']['free_positions'][symbol])
    bids = obs['books'][symbol]['bids']
    if not free or not bids:
        return None

    t = obs['step']
    bid = int(bids[0][0])
    move = 10000 * (bid / asset['ref'] - 1) if asset['ref'] > 0 else 0
    if t - asset['event'] >= _ENTRY and move < -_STOP:
        asset.update(buy_until=-1, sell_at=t, urgent=True)
    urgent = closing or asset['urgent']
    if not urgent and t < asset['sell_at']:
        return None

    low, high = obs['price_bands'].get(symbol, [1, 10**12])
    limit = max(int(low), int(bid * (1 - _EXIT_SLACK / 10000)))
    if limit > min(bid, high):
        return None
    available = sum(int(q) for p, q in bids if p >= limit and q > 0)
    qty = min(free, asset['order'], available)
    if qty <= 0:
        return None

    priority = (1000 + max(0, -move)) * qty * bid * asset['tick']
    return urgent, priority, _command(symbol, 'SELL', qty, limit)


def act(obs, state):
    t = obs['step']
    wait = {'type': 'NOOP'}
    if t <= state['last']:
        return wait, state

    state['last'] = t
    _record_news(obs, state)
    for symbol, asset in state['assets'].items():
        mid = _midpoint(obs['books'][symbol])
        if mid:
            asset.update(mid=mid, mid_t=t)

    remaining = state['duration'] - t
    if remaining <= 1 or any(p.get('command', {}).get('type') == 'PLACE' for p in obs.get('pending', [])):
        return wait, state

    closing = remaining <= 25
    best_sell = best_buy = None
    for symbol, asset in state['assets'].items():
        sale = _sell(symbol, asset, obs, closing)
        if sale:
            if best_sell is None or sale[:2] > best_sell[:2]:
                best_sell = sale
            continue

        if closing or t > asset['buy_until'] or asset['ref'] <= 0:
            continue
        if asset['sell_at'] + 15 >= state['duration']:
            continue
        purchase = _buy(symbol, asset, obs, state['fee'])
        if purchase and (best_buy is None or purchase[0] > best_buy[0]):
            best_buy = purchase

    if best_sell and best_sell[0]:
        return best_sell[2], state
    if best_buy:
        return best_buy[1], state
    if best_sell:
        return best_sell[2], state
    return wait, state
