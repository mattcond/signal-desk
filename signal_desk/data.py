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
        raise ValueError(f"variabili d'ambiente mancanti: {', '.join(missing)} (vedi .env.example)")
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


def list_symbols():
    rows = query(f"SELECT DISTINCT symbol FROM {table_name('SYMBOL_TABLE', 'symbols')} ORDER BY symbol")
    return [r['symbol'] for r in rows]


def build_kpi(candles):
    """KPI Table dall'intera storia: gli indicatori sono causali."""
    from forgedge import build_features, candle_features
    return candle_features(build_features(candles, timestamp_col='open_time'))


def signal_of(candidate, kpi):
    return candidate.apply(kpi.copy()).fillna(0).to_numpy(dtype=bool)
