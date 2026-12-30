"""
Le strategie rigiocate nel passato con il motore del servizio (signal_desk.engine): il giro del mattino e, quando
un'operazione scade, quello serale.

Limite per titolo, precedenze, limiti di acquisto e scadenze sono quindi quelli reali. Si suppone che l'utente segua ogni
messaggio appena arriva, e che scarti i segnali "limite di ordini superato". Il limite vale per titolo, quindi ogni titolo
si simula da solo.
"""

import numpy as np
import pandas as pd

from signal_desk import data, engine, messages
from signal_desk.clock import DAY_MS, HOUR_MS, NEXT_MORNING, close_before, close_time_ms, run_time_ms
from signal_desk.store import ACTIVE, CLOSED

RUN_DELAY_MS = 5 * 60_000            # il giro è alle 8:05: l'ultima candela 1h chiusa è quella delle 7


class MemoryStore:
    """La tabella `positions` in memoria, con gli stessi metodi di signal_desk.store.Store."""

    def __init__(self):
        self.rows = {}

    def active(self):
        return [dict(r) for r in self.rows.values() if r['state'] in ACTIVE]

    def get(self, i):
        return dict(self.rows[i]) if i in self.rows else None

    def has_signal(self, symbol, bar_time):
        return any(r['symbol'] == symbol and r['bar_time'] == bar_time for r in self.rows.values())

    def closed_since(self, when):
        return [dict(r) for r in self.rows.values() if r['state'] in CLOSED and r['exit_time'] >= when]

    def insert(self, row):
        i = len(self.rows) + 1
        self.rows[i] = {'exit_price': None, 'exit_time': None, **row, 'id': i}
        return i

    def update(self, i, expected, **changes):
        if self.rows[i]['state'] != expected:
            return False
        self.rows[i].update(changes)
        return True


class Known:
    """Un evento di cui si conoscono già i segnali: gli indicatori guardano solo indietro, basta tagliare la serie."""

    def __init__(self, signal):
        self.signal = signal

    def apply(self, frame):
        return pd.Series(self.signal[:len(frame)], dtype=float)


class Market:
    """Le candele di un titolo come le vedrebbe il servizio all'istante `now`."""

    def __init__(self, symbol, daily, hourly):
        self.symbol, self.now = symbol, 0
        self.frames = {'1d': (daily, DAY_MS), '1h': (hourly, HOUR_MS)}
        self.times = {tf: frame['open_time'].to_numpy() for tf, (frame, _) in self.frames.items()}

    def symbols(self):
        return [self.symbol]

    def candles(self, symbol, timeframe, since=0):
        frame, step = self.frames[timeframe]
        times = self.times[timeframe]
        return frame.iloc[np.searchsorted(times, since):np.searchsorted(times, self.now - step, 'right')]

    def kpi(self, daily, table):
        return table.iloc[:len(daily)]

    def price_at(self, when):
        """Chiusura dell'ultima candela 1h chiusa a ciascun istante (NaN prima della prima)."""
        i = np.searchsorted(self.times['1h'] + HOUR_MS, when, 'right') - 1
        close = self.frames['1h'][0]['close'].to_numpy()
        return np.where(i >= 0, close[np.maximum(i, 0)], np.nan)


def prepare(strategy, market):
    """La strategia con indicatori e segnali già calcolati su tutta la storia."""
    table = data.recipe_table(market.frames['1d'][0], strategy['recipe'])
    signal = data.signal_of(strategy['candidate'], table)
    return {**strategy, 'recipe': table, 'candidate': Known(signal), 'signal': signal}


def answer(store, market, message, now):
    """L'utente che segue le istruzioni: preme sempre il primo tasto, tranne quando non c'è nulla da fare."""
    while message['buttons']:
        position_id, _, action = message['buttons'][0]['data'].partition(':')
        if action == 'chiusa':                           # "Ho chiuso": solo se vende di sua iniziativa
            return
        if action == 'comprato' and messages.OVER_LIMIT in message['text']:
            action = 'scarto'
        message = engine.act(store, market, int(position_id), action, now)


def simulate(strategies, market, start, end):
    """
    Le operazioni (chiuse e ancora aperte) di un titolo, con le `strategies` già preparate, per i segnali delle candele
    1d da `start` a `end` (ms). L'ultimo giorno si ferma al mattino. Solleva ValueError se il motore segnala un problema con le candele.
    """
    store, catalog = MemoryStore(), ({market.symbol: strategies}, [])
    days = market.times['1d']
    any_signal = np.any([s['signal'] for s in strategies], axis=0) if strategies else np.zeros(len(days), bool)
    before, last = close_before(), np.searchsorted(days, end, 'right') - 1
    for i in range(np.searchsorted(days, start), last + 1):
        if not any_signal[i] and not store.active():
            continue                                     # il giro non avrebbe nulla da fare
        now = run_time_ms(int(days[i]) + DAY_MS) + RUN_DELAY_MS
        market.now = now
        header, *rest = engine.evaluate(store, market, catalog, now)
        if '\n' in header['text']:
            raise ValueError(header['text'].split('\n', 1)[1])
        for message in rest:
            answer(store, market, message, now)
        today = int(days[i]) + DAY_MS
        if i < last and before != NEXT_MORNING and any(r['state'] == 'APERTA' and engine.due(today + DAY_MS, r['expires_at'])
                                                       for r in store.active()):
            market.now = now = close_time_ms(today, before)
            try:
                engine.last_price(market, market.symbol, now)
            except ValueError:                           # senza candele la sera si chiude la mattina dopo
                continue
            for message in engine.closing(store, market, now)[1:]:
                answer(store, market, message, now)
    return [r for r in store.rows.values() if r['state'] in CLOSED or r['state'] == 'APERTA']
