"""
Le decisioni del giro quotidiano (`evaluate`), di quello serale (`closing`) e dei tasti (`act`).

`store` è la tabella delle operazioni, `source` legge le candele: nei test si sostituiscono con versioni in memoria.
"""

import logging
import os
from collections import Counter

from signal_desk import data, messages
from signal_desk.clock import DAY_MS, HOUR_MS, NEXT_MORNING, close_before, day_start, local, run_time_ms

log = logging.getLogger('signal_desk')
MAX_GAP_FRACTION = 0.01


class Source:
    candles = staticmethod(data.read_candles)
    symbols = staticmethod(data.list_symbols)
    kpi = staticmethod(data.recipe_table)


def expiry(fill_time, target_h):
    """
    Primo giro del mattino dopo la chiusura della candela 1d in cui il backtest uscirebbe. L'avviso di chiudere arriva la
    sera prima, con quella candela quasi finita (`closing`); la mattina si ripete se nessuno ha risposto.
    """
    return run_time_ms(day_start(fill_time) + DAY_MS * (target_h + 1))


# --- operazioni in corso ------------------------------------------------------------------------------------------

def due(now, when):
    """È arrivato il giorno di `when`? Conta il giorno e non l'ora, così il giro può essere anche prima delle 8."""
    return day_start(now) >= day_start(when)


def first_touch(source, p, column, level):
    """Apertura della prima candela 1h che ha toccato `level` da `checked_from` in poi, o None."""
    hours = source.candles(p['symbol'], '1h', p['checked_from'] // HOUR_MS * HOUR_MS)
    if hours.empty:
        return None
    hit = hours[hours['low'] <= level] if column == 'low' else hours[hours['high'] >= level]
    return int(hit['open_time'].iloc[0]) if len(hit) else None


def filled(p, source, now):
    """Cosa cambia nella riga quando il limite di acquisto risulta eseguito."""
    touch = first_touch(source, p, 'low', p['entry_price'])
    when = now if touch is None else touch
    return {'state': 'APERTA', 'entry_time': when, 'checked_from': now if touch is None else touch + HOUR_MS,
            'expires_at': expiry(when, p['target_h'])}


def is_ending(p, source, now):
    """L'operazione si chiude stamattina? Vale anche per un limite eseguito ieri e già da vendere, o mai eseguito."""
    if p['state'] == 'PROPOSTA':
        return False
    if p['state'] == 'IN_ATTESA':
        if first_touch(source, p, 'low', p['entry_price']) is None:
            return due(now, p['entry_deadline'])
        p = {**p, **filled(p, source, now)}
    return due(now, p['expires_at']) or first_touch(source, p, 'high', p['target_price']) is not None


def review(p, source, now):
    """Il messaggio di oggi per un'operazione in corso."""
    if p['state'] == 'PROPOSTA':
        return messages.proposal(p, reminder=True)
    if p['state'] == 'IN_ATTESA':
        if first_touch(source, p, 'low', p['entry_price']) is not None:
            return messages.entry_filled(p, is_ending(p, source, now))
        return messages.entry_expired(p) if due(now, p['entry_deadline']) else messages.waiting(p)
    touched = first_touch(source, p, 'high', p['target_price']) is not None
    if due(now, p['expires_at']):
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


def last_price(source, symbol, now):
    """Chiusura dell'ultima candela 1h chiusa. Solleva ValueError se è più vecchia di due ore."""
    hours = source.candles(symbol, '1h', now - DAY_MS)
    if hours.empty or now - (int(hours['open_time'].iloc[-1]) + HOUR_MS) > 2 * HOUR_MS:
        raise ValueError("candele 1h non aggiornate")
    return float(hours['close'].iloc[-1])


def best_signal(symbol, strategies, source, now):
    """La strategia attiva sull'ultima candela 1d con la migliore expectancy fuori campione, come riga da inserire."""
    daily = daily_candles(source, symbol, 0, now)
    active = []
    for strategy in strategies:
        kpi = source.kpi(daily, strategy['recipe'])      # ognuna calcola solo i propri indicatori
        if data.signal_of(strategy['candidate'], kpi)[-1]:
            active.append((strategy, kpi))
    if not active:
        return None
    rule, kpi = max(active, key=lambda a: a[0]['walk_forward_expectancy'])
    bar_time = int(daily['open_time'].iloc[-1])
    mode, entry, deadline = 'market', last_price(source, symbol, now), None
    limit = float(kpi[rule['buy_price_anchor']].iloc[-1]) * (1.0 - rule['buy_drop_pct'])
    if rule['entry_mode'] == 'limit' and entry > limit:       # se il prezzo è già sotto il limite si compra a mercato
        mode, entry = 'limit', limit
        deadline = run_time_ms(bar_time + DAY_MS * (1 + rule['buy_delay_bar']))
    return {'symbol': symbol, 'rule_id': rule['name'], 'bar_time': bar_time, 'state': 'PROPOSTA',
            'entry_mode': mode, 'entry_price': entry, 'entry_time': now, 'entry_deadline': deadline,
            'target_price': entry * (1.0 + rule['sell_pct']), 'target_h': rule['target_h'],
            'expires_at': expiry(now, rule['target_h']), 'checked_from': now, 'fee': rule['fee']}


def max_per_symbol():
    value = os.environ.get('MAX_PER_SYMBOL') or '1'
    if not value.isdigit() or int(value) < 1:
        raise ValueError("MAX_PER_SYMBOL deve essere un intero da 1 in su")
    return int(value)


def evaluate(store, source, catalog, now):
    """Il giro quotidiano: prima le operazioni in corso, poi i nuovi segnali. Ritorna la lista dei messaggi."""
    rules, notes = catalog
    notes = list(notes)
    current = store.active()
    reviews, in_progress = [], Counter()
    for p in current:
        in_progress[p['symbol']] += 1
        try:
            reviews.append(review(p, source, now))
            if is_ending(p, source, now):             # stamattina si chiude: il suo posto è già libero
                in_progress[p['symbol']] -= 1
        except Exception as e:
            log.exception('operazione %s', p['id'])
            notes.append(f"{messages.title(p)}: non riesco a controllarla ({type(e).__name__})")

    limit, proposals = max_per_symbol(), []
    for symbol in source.symbols():
        if symbol not in rules or store.has_signal(symbol, day_start(now) - DAY_MS):
            continue
        try:
            row = best_signal(symbol, rules[symbol], source, now)
            if row:
                over = limit if in_progress[symbol] >= limit else None
                proposals.append(messages.proposal({**row, 'id': store.insert(row)}, over_limit=over))
        except ValueError as e:
            notes.append(f"{symbol}: {e}. Saltato")
        except Exception as e:                       # un simbolo in errore non ferma gli altri
            log.exception('simbolo %s', symbol)
            notes.append(f"{symbol}: errore nella valutazione ({type(e).__name__}). Saltato")

    if not rules:
        notes.append("Nessuna strategia attiva")

    out = [messages.header(now, len(proposals), len(current), notes), *reviews, *proposals]
    if local(now).weekday() == 0:
        out.append(messages.weekly(store.closed_since(now - 7 * DAY_MS)))
    return out


def closing(store, source, now):
    """Il giro serale: le operazioni aperte che scadono con la candela 1d di oggi, da chiudere adesso."""
    endings, notes = [], []
    for p in store.active() if close_before() != NEXT_MORNING else ():
        if not due(now + DAY_MS, p['expires_at']):
            continue
        if p['state'] == 'APERTA':
            try:
                touched = first_touch(source, p, 'high', p['target_price']) is not None
            except Exception as e:                   # l'avviso di chiudere arriva comunque
                log.exception('operazione %s', p['id'])
                touched = False
                notes.append(f"{messages.title(p)}: non riesco a controllare il limite di vendita ({type(e).__name__})")
            endings.append(messages.expired(p, touched))
        elif p['state'] == 'PROPOSTA':
            notes.append(f"{messages.title(p)} scade stasera, ma non mi hai detto se l'hai comprata")
    return [messages.evening(now, len(endings), notes), *endings]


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
        changes.update(filled(p, source, now))
    elif action in ('attendi', 'aperta'):
        changes['checked_from'] = (now // HOUR_MS + 1) * HOUR_MS     # dall'ora dopo: questa ha già toccato
    elif action == 'target':
        changes.update(exit_price=p['target_price'], exit_time=now)
    elif action in ('scadenza', 'chiusa'):
        changes['exit_time'] = now
        try:
            changes['exit_price'] = last_price(source, p['symbol'], now)
        except ValueError as e:                      # la chiusura è un fatto: si registra anche senza prezzo
            log.warning('operazione %s chiusa senza prezzo: %s', position_id, e)
    store.update(position_id, before, **changes)
    p = store.get(position_id)
    if action == 'eseguito' and p['state'] == 'APERTA' and is_ending(p, source, now):
        return review(p, source, now)                # comprata ieri e già da vendere: si passa subito alla chiusura
    return messages.outcome(p)
