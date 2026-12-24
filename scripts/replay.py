"""
Replay "come si opera": rigioca i segnali di una regola 1d con le mosse che l'utente farà davvero, sulle candele 1h.

Il backtest di forgedge compra all'apertura delle 00:00 UTC, cerca il target dal giorno dopo e chiude a mezzanotte.
Qui invece:

* il messaggio arriva alle RUN_HOUR (Europe/Rome) e si compra a quel prezzo (ordine a mercato), oppure si mette il
  limite di acquisto da quel momento;
* il limite di vendita è attivo subito dopo l'acquisto;
* la scadenza si chiude al primo giro utile dopo la chiusura della candela 1d prevista dal backtest.

Solo long. Nessuna dipendenza da forgedge: sono funzioni pure su array.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
RUN_HOUR = 8
TIMEZONE = 'Europe/Rome'
TOLERANCE_MS = 6 * HOUR_MS   # oltre questo buco nelle 1h il segnale non si può rigiocare


def run_time_ms(utc_day_ms, hour=RUN_HOUR, tz=TIMEZONE):
    """Istante (ms) del giro delle `hour` locali nel giorno che inizia, in UTC, a `utc_day_ms`."""
    day = datetime.fromtimestamp(utc_day_ms / 1000, tz=timezone.utc)
    local = datetime(day.year, day.month, day.day, hour, tzinfo=ZoneInfo(tz))
    return int(local.timestamp() * 1000)


class Hourly:
    """Candele 1h ordinate, come array."""

    def __init__(self, frame):
        self.t = frame['open_time'].to_numpy(dtype=np.int64)
        self.open = frame['open'].to_numpy(dtype=float)
        self.high = frame['high'].to_numpy(dtype=float)
        self.low = frame['low'].to_numpy(dtype=float)

    def first_at_or_after(self, when):
        """Indice della prima candela da `when` in poi, entro la tolleranza; None se non c'è."""
        i = int(np.searchsorted(self.t, when))
        if i >= len(self.t) or self.t[i] - when > TOLERANCE_MS:
            return None
        return i


def replay_signal(hourly, day_open_ms, anchor_price, params, hour=RUN_HOUR, tz=TIMEZONE):
    """
    Rigioca il segnale della candela 1d aperta a `day_open_ms`.

    `params` è un dizionario con entry_mode, buy_drop_pct, buy_delay_bar, sell_pct, target_h, fee.
    Ritorna None se i dati 1h non bastano (buco o storia finita), altrimenti un dizionario con:
    run (istante del messaggio), end (istante in cui l'operazione si libera), filled, entry, exit, net, target_hit.
    """
    t0 = run_time_ms(day_open_ms + DAY_MS, hour, tz)
    i = hourly.first_at_or_after(t0)
    if i is None:
        return None

    if params['entry_mode'] == 'market':
        fill_i, price, first_tp = i, hourly.open[i], i
    else:
        limit = anchor_price * (1.0 - params['buy_drop_pct'])
        if hourly.open[i] <= limit:            # alle 8 il prezzo è già sotto il limite: si esegue subito
            fill_i, price, first_tp = i, hourly.open[i], i
        else:
            stop = run_time_ms(day_open_ms + DAY_MS * (1 + params['buy_delay_bar']), hour, tz)
            end_i = hourly.first_at_or_after(stop)
            if end_i is None:
                return None
            touched = np.flatnonzero(hourly.low[i:end_i] <= limit)
            if not len(touched):
                return {'run': t0, 'end': int(hourly.t[end_i]), 'filled': False}
            fill_i, price = i + int(touched[0]), limit
            first_tp = fill_i + 1              # dentro la stessa ora l'ordine degli eventi non si conosce

    fill_day = int(hourly.t[fill_i]) // DAY_MS * DAY_MS
    expiry = run_time_ms(fill_day + DAY_MS * (params['target_h'] + 1), hour, tz)
    exp_i = hourly.first_at_or_after(expiry)
    if exp_i is None:                          # non ancora scaduta: si scarta, anche se il target fosse già preso
        return None

    target = price * (1.0 + params['sell_pct'])
    hits = np.flatnonzero(hourly.high[first_tp:exp_i] >= target)
    if len(hits):
        exit_i, exit_price, hit = first_tp + int(hits[0]), target, True
    else:
        exit_i, exit_price, hit = exp_i, hourly.open[exp_i], False
    return {'run': t0, 'end': int(hourly.t[exit_i]), 'filled': True, 'entry': float(price),
            'exit': float(exit_price), 'net': float(exit_price / price - 1.0 - 2.0 * params['fee']),
            'target_hit': hit}


def one_at_a_time(results):
    """Tiene solo le operazioni che si sarebbero proposte con una sola operazione aperta per simbolo."""
    kept, busy_until = [], None
    for res in results:
        if busy_until is None or res['run'] >= busy_until:
            kept.append(res)
            busy_until = res['end']
    return kept


def stats(results):
    """n, win rate, expectancy netta per operazione e profit factor delle operazioni eseguite."""
    nets = np.array([r['net'] for r in results if r.get('filled')], dtype=float)
    if not len(nets):
        return {'n': 0, 'win': None, 'exp': None, 'pf': None, 'worst': None}
    loss = -nets[nets < 0].sum()
    return {'n': int(len(nets)), 'win': round(float((nets > 0).mean()), 4), 'exp': round(float(nets.mean()), 6),
            'pf': round(float(nets[nets > 0].sum() / loss), 4) if loss > 0 else None,
            'worst': round(float(nets.min()), 6)}
