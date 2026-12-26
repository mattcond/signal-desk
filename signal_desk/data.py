"""Accesso al database, candele e KPI Table: usato sia dall'estrazione sia dal servizio."""

import os
import re

from signal_desk.clock import now_ms

CANDLE_COLUMNS = ['open_time', 'open', 'high', 'low', 'close', 'volume']
TABLE_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$')


def table_name(variable, default):
    """Nome di tabella (anche schema.tabella) da variabile d'ambiente, controllato perché finisce nella query."""
    name = os.environ.get(variable) or default
    if not TABLE_NAME.match(name):
        raise ValueError(f"{variable}: nome di tabella non valido")
    return name


def connect():
    import pymysql
    missing = [v for v in ('DB_HOST', 'DB_USER', 'DB_NAME') if not os.environ.get(v)]
    if missing:
        raise ValueError(f"variabili d'ambiente mancanti: {', '.join(missing)} (vedi .env.example). "
                         "Con uv: uv run --env-file .env python -m ...")
    return pymysql.connect(host=os.environ['DB_HOST'], port=int(os.environ.get('DB_PORT') or 3306),
                           user=os.environ['DB_USER'], password=os.environ.get('DB_PASSWORD', ''),
                           database=os.environ['DB_NAME'], cursorclass=pymysql.cursors.DictCursor, autocommit=True)


def query(sql, params=()):
    """Una SELECT. Ritorna le righe come dizionari."""
    conn = connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall())
    finally:
        conn.close()


def execute(sql, params=()):
    """Una scrittura. Ritorna (righe toccate, ultimo id)."""
    conn = connect()
    try:
        with conn.cursor() as cursor:
            return cursor.execute(sql, params), cursor.lastrowid
    finally:
        conn.close()


def normalize(df):
    if df.empty:
        return df
    df = df.sort_values('open_time').drop_duplicates('open_time')
    out = df[CANDLE_COLUMNS].copy()
    for col in CANDLE_COLUMNS[1:]:
        out[col] = out[col].astype(float)           # il database restituisce Decimal
    out['open_time'] = out['open_time'].astype('int64')
    return out.reset_index(drop=True)


def read_candles(symbol, timeframe, since=0):
    """Candele chiuse dalla tabella delle candele, da `since` (ms) in poi."""
    import pandas as pd
    rows = query(f"SELECT {', '.join(CANDLE_COLUMNS)} FROM {table_name('CANDLE_TABLE', 'candle')} "
                 "WHERE symbol = %s AND timeframe = %s AND open_time >= %s AND close_time < %s ORDER BY open_time",
                 (symbol, timeframe, since, now_ms()))
    return normalize(pd.DataFrame(rows))


def candle_symbols():
    """I simboli che hanno candele 1d, quando non c'è una tabella dei simboli."""
    rows = query(f"SELECT DISTINCT symbol FROM {table_name('CANDLE_TABLE', 'candle')} "
                 "WHERE timeframe = %s ORDER BY symbol", ('1d',))
    return [r['symbol'] for r in rows]


def list_symbols():
    rows = query(f"SELECT DISTINCT symbol FROM {table_name('SYMBOL_TABLE', 'symbols')} ORDER BY symbol")
    return [r['symbol'] for r in rows]


def resolve_kpi(kpi=None):
    """
    Configurazione completa della KPI Table a partire da quella, anche parziale, dell'utente:

        indicators:       {rsi: {periods: [7, 14]}, aroon: true, min: false}   il resto resta come in forgedge
                          {moving_average: {columns: [close, body_abs]}}       anche sulla geometria della candela
        candle_features:  true | false                                         geometria della candela
        lags:             [{columns: [close_rsi_14], periods: [1, 2]}]         valori dei giorni prima

    Solleva ValueError su nomi e valori non validi, che forgedge altrimenti salterebbe in silenzio.
    """
    from forgedge.kpi_builder import DEFAULT_CONFIG
    from forgedge.kpi_builder.builder import _NO_GEOMETRY
    from forgedge.kpi_builder.candle import INDICATOR_GEOMETRY_COLUMNS
    kpi = dict(kpi or {})
    user, candle, lags = kpi.pop('indicators', None) or {}, kpi.pop('candle_features', True), kpi.pop('lags', None) or []
    if kpi:
        raise ValueError(f"kpi: chiavi sconosciute: {', '.join(map(str, kpi))}")
    unknown = set(user) - set(DEFAULT_CONFIG)
    if unknown:
        raise ValueError(f"kpi.indicators: sconosciuti {', '.join(sorted(map(str, unknown)))}. "
                         f"Disponibili: {', '.join(DEFAULT_CONFIG)}")
    if not isinstance(candle, bool):
        raise ValueError("kpi.candle_features deve essere true o false")

    def periods_of(where, values):
        if not isinstance(values, list) or not values or not all(type(v) is int and v > 0 for v in values):
            raise ValueError(f"{where}: periods deve essere una lista di interi positivi")
        return values

    indicators = {}
    for name, default in DEFAULT_CONFIG.items():
        choice, params = user.get(name, default['enabled']), {k: list(v) for k, v in default['params'].items()}
        if isinstance(choice, dict):
            extra = set(choice) - {'periods', 'columns'}
            if extra:
                raise ValueError(f"kpi.indicators.{name}: chiavi sconosciute: {', '.join(map(str, extra))}")
            if 'periods' in choice:
                params['periods'] = periods_of(f'kpi.indicators.{name}', choice['periods'])
            if 'columns' in choice:
                params['columns'] = choice['columns']
            allowed = [*CANDLE_COLUMNS[1:], *(() if name in _NO_GEOMETRY else INDICATOR_GEOMETRY_COLUMNS)]
            if not isinstance(params['columns'], list) or not params['columns'] or not set(params['columns']) <= set(allowed):
                raise ValueError(f"kpi.indicators.{name}: columns fra {', '.join(allowed)}")
        elif not isinstance(choice, bool):
            raise ValueError(f"kpi.indicators.{name}: true, false oppure periods e columns")
        indicators[name] = {'enabled': choice is not False, 'params': params}
    for lag in lags:
        if not isinstance(lag, dict) or set(lag) != {'columns', 'periods'} or not isinstance(lag['columns'], list):
            raise ValueError("kpi.lags: ogni voce vuole columns e periods")
        periods_of('kpi.lags', lag['periods'])
    return {'indicators': indicators, 'candle_features': candle, 'lags': lags}


def build_kpi(candles, kpi=None):
    """KPI Table dall'intera storia: gli indicatori sono causali. `kpi` è una configurazione di resolve_kpi."""
    from forgedge import build_features, candle_features, lag_features
    kpi = kpi or resolve_kpi()
    table = build_features(candles, config=kpi['indicators'], timestamp_col='open_time')
    if kpi['candle_features']:
        table = candle_features(table)
    for lag in kpi['lags']:
        missing = [c for c in lag['columns'] if c not in table]
        if missing:
            raise ValueError(f"kpi.lags: colonne inesistenti: {', '.join(missing)}. --list-kpi elenca quelle disponibili")
        table = lag_features(table, *lag['columns'], periods=lag['periods'])
    return table


def lag_columns(kpi=None):
    """
    I nomi che si possono usare in `lags`: le colonne che questa configurazione costruisce, più quelle della candela. Non
    servono dati veri: i nomi dipendono solo dalla configurazione.
    """
    import numpy as np
    import pandas as pd
    n = 60
    close = 100.0 + np.sin(np.arange(n))
    candles = pd.DataFrame({'open_time': np.arange(n) * 86_400_000, 'open': close, 'high': close + 1, 'low': close - 1,
                            'close': close, 'volume': 1.0 + np.arange(n) % 7})
    table = build_kpi(candles, {**(kpi or resolve_kpi()), 'lags': []})
    return [c for c in table if c not in ('open_time', 'open_dt')]


def recipe_table(candles, recipe):
    """La KPI Table ridotta di una strategia: solo gli indicatori della sua ricetta (forgedge, KpiRecipe)."""
    import pandas as pd
    return recipe.rebuild(candles.assign(open_dt=pd.to_datetime(candles['open_time'], unit='ms')))


def signal_of(candidate, kpi):
    return candidate.apply(kpi.copy()).fillna(0).to_numpy(dtype=bool)
