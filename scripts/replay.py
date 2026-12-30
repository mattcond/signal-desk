"""
Replay "come si opera": rigioca i segnali di una regola 1d con le mosse che l'utente farà davvero, sulle candele 1h.

Il backtest di forgedge compra all'apertura delle 00:00 UTC, cerca il target dal giorno dopo e chiude a mezzanotte.
Qui invece:

* il messaggio arriva alle RUN_HOUR (Europe/Rome) e si compra a quel prezzo (ordine a mercato), oppure si mette il
  limite di acquisto da quel momento;
* il limite di vendita è attivo subito dopo l'acquisto;
* la scadenza si chiude il giorno dell'ultima candela 1d prevista dal backtest, `before` ore prima della mezzanotte di Roma
  (predefinito: alle 22), oppure alle 8 del giorno dopo.

Con un timeframe più breve (`step`) non c'è un giro a ora fissa: si compra appena chiude la candela del segnale e si chiude
appena finisce quella della scadenza. È ciò che farebbe un automatismo, non una persona.

Solo long. Nessuna dipendenza da forgedge: sono funzioni pure su array.
"""

import numpy as np

from signal_desk.clock import CLOSE_BEFORE, DAY_MS, HOUR_MS, RUN_HOUR, TIMEZONE, close_time_ms, run_time_ms

TOLERANCE_MS = 6 * HOUR_MS   # oltre questo buco nelle 1h il segnale non si può rigiocare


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


def replay_signal(hourly, bar_open_ms, anchor_price, params, hour=RUN_HOUR, tz=TIMEZONE, step=DAY_MS,
                  before=CLOSE_BEFORE):
    """
    Rigioca il segnale della candela aperta a `bar_open_ms` e lunga `step` (1d se non indicato).

    `params` è un dizionario con entry_mode, buy_drop_pct, buy_delay_bar, sell_pct, target_h, fee.
    Ritorna None se i dati 1h non bastano (buco o storia finita), altrimenti un dizionario con:
    run (istante del messaggio), end (istante in cui l'operazione si libera), filled, entry, exit, net, target_hit.
    """
    def act(bar_ms):                           # quando si può agire dopo l'inizio di una candela
        return run_time_ms(bar_ms, hour, tz) if step == DAY_MS else bar_ms

    t0 = act(bar_open_ms + step)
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
            stop = act(bar_open_ms + step * (1 + params['buy_delay_bar']))
            end_i = hourly.first_at_or_after(stop)
            if end_i is None:
                return None
            touched = np.flatnonzero(hourly.low[i:end_i] <= limit)
            if not len(touched):
                return {'run': t0, 'end': int(hourly.t[end_i]), 'filled': False}
            fill_i, price = i + int(touched[0]), limit
            first_tp = fill_i + 1              # dentro la stessa ora l'ordine degli eventi non si conosce

    fill_bar = int(hourly.t[fill_i]) // step * step
    expiry = close_time_ms(fill_bar + step * params['target_h'], before, tz) if step == DAY_MS \
        else act(fill_bar + step * (params['target_h'] + 1))
    if step == DAY_MS and price != hourly.open[i]:     # un limite eseguito più tardi si scopre solo la mattina dopo
        expiry = max(expiry, act(fill_bar + step))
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


def at_most(results, n):
    """Tiene solo le operazioni che si sarebbero aperte con al massimo `n` in corso insieme (None: nessun limite)."""
    if n is None:
        return list(results)
    kept, ends = [], []
    for res in results:
        ends = [e for e in ends if e > res['run']]
        if len(ends) < n:
            kept.append(res)
            ends.append(res['end'])
    return kept


def stats(results):
    """
    Operazioni eseguite: n, win rate, expectancy netta, profit factor, peggiore. Più, in multipli dell'importo di una
    singola operazione: `tot` la somma dei rendimenti, `dd` la massima discesa della somma, `max_open` quante
    operazioni sono state in corso insieme (cioè il capitale che serve).
    """
    done = sorted((r for r in results if r.get('filled')), key=lambda r: r['end'])
    nets = np.array([r['net'] for r in done], dtype=float)
    if not len(nets):
        return {'n': 0, 'win': None, 'exp': None, 'pf': None, 'worst': None, 'tot': 0.0, 'dd': 0.0, 'max_open': 0}
    loss = -nets[nets < 0].sum()
    total = np.concatenate([[0.0], nets.cumsum()])
    return {'n': int(len(nets)), 'win': round(float((nets > 0).mean()), 4), 'exp': round(float(nets.mean()), 6),
            'pf': round(float(nets[nets > 0].sum() / loss), 4) if loss > 0 else None,
            'worst': round(float(nets.min()), 6), 'tot': round(float(total[-1]), 6),
            'dd': round(float((np.maximum.accumulate(total) - total).max()), 6),
            'max_open': max(sum(o['run'] <= r['run'] < o['end'] for o in done) for r in done)}
