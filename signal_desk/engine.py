"""
Le decisioni del giro quotidiano (`evaluate`) e dei tasti (`act`).

`store` è la tabella delle operazioni, `source` legge le candele: nei test si sostituiscono con versioni in memoria.
"""

import logging

from signal_desk import data, messages
from signal_desk.clock import DAY_MS, HOUR_MS, day_start, local, run_time_ms

log = logging.getLogger('signal_desk')
MAX_ACTIVE = 3
MAX_GAP_FRACTION = 0.01


class Source:
    candles = staticmethod(data.read_candles)
    symbols = staticmethod(data.list_symbols)
    kpi = staticmethod(data.build_kpi)


def expiry(fill_time, target_h):
    """Primo giro dopo la chiusura della candela 1d in cui il backtest uscirebbe."""
    return run_time_ms(day_start(fill_time) + DAY_MS * (target_h + 1))


# --- operazioni in corso ------------------------------------------------------------------------------------------

def first_touch(source, p, column, level):
    """Apertura della prima candela 1h che ha toccato `level` da `checked_from` in poi, o None."""
    hours = source.candles(p['symbol'], '1h', p['checked_from'] // HOUR_MS * HOUR_MS)
    if hours.empty:
        return None
    hit = hours[hours['low'] <= level] if column == 'low' else hours[hours['high'] >= level]
    return int(hit['open_time'].iloc[0]) if len(hit) else None


def review(p, source, now):
    """Il messaggio di oggi per un'operazione in corso."""
    if p['state'] == 'PROPOSTA':
        return messages.proposal(p, reminder=True)
    if p['state'] == 'IN_ATTESA':
        if first_touch(source, p, 'low', p['entry_price']) is not None:
            return messages.entry_filled(p)
        return messages.entry_expired(p) if now >= p['entry_deadline'] else messages.waiting(p)
    touched = first_touch(source, p, 'high', p['target_price']) is not None
    if now >= p['expires_at']:
        return messages.expired(p, touched)
    return messages.target_hit(p) if touched else messages.open_position(p)


# --- nuovi segnali ------------------------------------------------------------------------------------------------

def daily_candles(source, symbol, since, now):
    """Candele 1d fino a ieri compreso. Solleva ValueError se non sono aggiornate o hanno troppi buchi."""
    daily = source.candles(symbol, '1d', since)
    yesterday = day_start(now) - DAY_MS
    if daily.empty or int(daily['open_time'].iloc[-1]) != yesterday:
        raise ValueError("candele 1d non aggiornate a ieri")
    expected = (yesterday - int(daily['open_time'].iloc[0])) // DAY_MS + 1
    if (expected - len(daily)) / expected > MAX_GAP_FRACTION:
        raise ValueError(f"mancano {expected - len(daily)} candele 1d su {expected}")
    return daily


def last_price(source, symbol, now, max_age=2 * HOUR_MS):
    """Chiusura dell'ultima candela 1h chiusa. `max_age` è il ritardo massimo ammesso (None: nessun limite)."""
    hours = source.candles(symbol, '1h', now - 7 * DAY_MS)
    if hours.empty or (max_age is not None and now - (int(hours['open_time'].iloc[-1]) + HOUR_MS) > max_age):
        raise ValueError("candele 1h non aggiornate")
    return float(hours['close'].iloc[-1])


def best_signal(symbol, rules, source, now):
    """La regola attiva sull'ultima candela 1d con la migliore expectancy fuori campione, come riga da inserire."""
    tables, active = {}, []
    for rule in rules:
        since = rule['data_first']
        if since not in tables:
            tables[since] = source.kpi(daily_candles(source, symbol, since, now))
        if data.signal_of(rule['candidate'], tables[since])[-1]:
            active.append(rule)
    if not active:
        return None
    rule = max(active, key=lambda r: r['walk_forward']['expectancy'])
    kpi = tables[rule['data_first']]
    bar_time = int(kpi['open_time'].iloc[-1])
    entry, deadline = last_price(source, symbol, now), None
    if rule['entry_mode'] == 'limit':
        entry = float(kpi[rule['buy_price_anchor']].iloc[-1]) * (1.0 - rule['buy_drop_pct'])
        deadline = run_time_ms(bar_time + DAY_MS * (1 + rule['buy_delay_bar']))
    return {'expectancy': rule['walk_forward']['expectancy'],
            'row': {'symbol': symbol, 'rule_id': rule['alpha_id'], 'bar_time': bar_time, 'state': 'PROPOSTA',
                    'entry_mode': rule['entry_mode'], 'entry_price': entry, 'entry_time': now,
                    'entry_deadline': deadline, 'target_price': entry * (1.0 + rule['sell_pct']),
                    'target_h': rule['target_h'], 'expires_at': expiry(now, rule['target_h']), 'checked_from': now,
                    'fee': rule['fee']}}


def evaluate(store, source, catalog, now):
    """Il giro quotidiano: prima le operazioni in corso, poi i nuovi segnali. Ritorna la lista dei messaggi."""
    rules, notes = catalog
    notes = list(notes)
    current = store.active()
    reviews = []
    for p in current:
        try:
            reviews.append(review(p, source, now))
        except Exception as e:
            log.exception('operazione %s', p['id'])
            notes.append(f"{messages.title(p)}: non riesco a controllarla ({type(e).__name__})")

    busy = {p['symbol'] for p in current}
    found = []
    for symbol in source.symbols():
        if symbol not in rules or symbol in busy or store.has_signal(symbol, day_start(now) - DAY_MS):
            continue
        try:
            signal = best_signal(symbol, rules[symbol], source, now)
            if signal:
                found.append(signal)
        except ValueError as e:
            notes.append(f"{symbol}: {e}. Saltato")
        except Exception as e:                       # un simbolo in errore non ferma gli altri
            log.exception('simbolo %s', symbol)
            notes.append(f"{symbol}: errore nella valutazione ({type(e).__name__}). Saltato")

    found.sort(key=lambda s: -s['expectancy'])
    free = max(MAX_ACTIVE - len(current), 0)
    proposals = []
    for signal in found[:free]:
        row = signal['row']
        proposals.append(messages.proposal({**row, 'id': store.insert(row)}))
    if found[free:]:
        notes.append(f"Segnale anche su {', '.join(s['row']['symbol'] for s in found[free:])}, "
                     f"non proposto: hai già {MAX_ACTIVE} operazioni")
    if not rules:
        notes.append("Nessuna regola abilitata nel catalogo")

    out = [messages.header(now, len(proposals), len(current), notes), *reviews, *proposals]
    if local(now).weekday() == 0:
        out.append(messages.weekly(store.closed_since(now - 7 * DAY_MS)))
    return out


# --- tasti --------------------------------------------------------------------------------------------------------

# azione: (stato di partenza, stato di arrivo)
ACTIONS = {
    'comprato': ('PROPOSTA', None),
    'scarto': ('PROPOSTA', 'SCARTATA'),
    'eseguito': ('IN_ATTESA', 'APERTA'),
    'attendi': ('IN_ATTESA', 'IN_ATTESA'),
    'annullato': ('IN_ATTESA', 'SCADUTA'),
    'aperta': ('APERTA', 'APERTA'),
    'target': ('APERTA', 'CHIUSA_TARGET'),
    'scadenza': ('APERTA', 'CHIUSA_SCADENZA'),
    'chiusa': ('APERTA', 'CHIUSA_MANO'),
}


def act(store, source, position_id, action, now):
    """Registra il tocco di un tasto. Ritorna il messaggio che sostituisce quello toccato."""
    if action not in ACTIONS:
        raise ValueError(f"azione sconosciuta: {action}")
    p = store.get(position_id)
    if p is None:
        raise ValueError(f"operazione sconosciuta: {position_id}")
    before, after = ACTIONS[action]
    if p['state'] != before:                         # tasto di un messaggio vecchio: si mostra lo stato vero
        return messages.outcome(p) if p['state'] != 'PROPOSTA' else messages.proposal(p)

    changes = {'state': after}
    if action == 'comprato':
        changes['state'] = 'APERTA' if p['entry_mode'] == 'market' else 'IN_ATTESA'
    elif action == 'eseguito':
        touch = first_touch(source, p, 'low', p['entry_price'])
        filled = now if touch is None else touch
        changes.update(entry_time=filled, checked_from=now if touch is None else touch + HOUR_MS,
                       expires_at=expiry(filled, p['target_h']))
    elif action in ('attendi', 'aperta'):
        changes['checked_from'] = (now // HOUR_MS + 1) * HOUR_MS     # dall'ora dopo: questa ha già toccato
    elif action == 'target':
        changes.update(exit_price=p['target_price'], exit_time=now)
    elif action in ('scadenza', 'chiusa'):
        changes.update(exit_price=last_price(source, p['symbol'], now, max_age=None), exit_time=now)
    store.update(position_id, before, **changes)
    return messages.outcome(store.get(position_id))
