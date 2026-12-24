r"""
Mining di regole con forgedge sulle candele di QHF, con un periodo di holdout mai visto dalla discovery.

Per ogni simbolo:

1. legge le candele chiuse (dal database di QHF, oppure da un CSV con lo stesso formato dell'export della tabella
   `candle`);
2. costruisce la KPI Table con `forgedge.kpi_builder` (opzionalmente anche con indicatori su timeframe superiori);
3. lancia `forgedge.forge()` **solo sulle barre precedenti a --holdout-start**: soglie degli eventi, orizzonti e
   parametri operativi sono scelti lì e poi non cambiano;
4. esporta le regole EDGE/PARTIAL-EDGE (`export_rules`: evento in pickle, parametri operativi in YAML, ricetta KPI),
   scartando quelle che il Rule Registry di forgedge (M4) marca come duplicate: segnali sovrapposti oltre
   --overlap-threshold con una regola dal profit factor più alto;
5. rigioca ogni regola esportata sul periodo di holdout (`run_backtest`, con i parametri esportati) e scrive i
   risultati accanto a quelli in-sample.

Non scrive nel database di QHF e non chiama l'exchange. Non è un modulo del live: forgedge non è una dipendenza di
QHF (`pip install forgedge`, oppure `pip install -e <checkout di forgedge>`), e un run completo su 1h con ~30k barre
richiede alcuni GB di RAM e 15-20 minuti con --n-jobs 2 (misurato su 4 core; il default è 4). Con più simboli ogni simbolo gira in un
processo separato, così la memoria si libera a ogni giro.

Uso, dalla radice della repo (database: serve l'ambiente di QHF, vedi docs/Configurazione.md):

    python -m scripts.mine_rules --symbol ADAUSDC --holdout-start 2026-01-01
    python -m scripts.mine_rules --symbol ADAUSDC --symbol SOLUSDC --holdout-start 2026-01-01 --out-dir runs/mining

Da un export CSV delle candele (colonne symbol;timeframe;open_time;close_time;open;high;low;close;volume;server_time):

    python -m scripts.mine_rules --csv candle.csv --symbol ADAUSDC --holdout-start 2026-01-01

Opzioni:
    --symbol S           simbolo da analizzare (si può ripetere). Senza: tutti i simboli attivi (database) o tutti
                         quelli del CSV
    --timeframe T        timeframe delle candele (default 1h)
    --holdout-start D    inizio dell'holdout, UTC (YYYY-MM-DD o "YYYY-MM-DD HH:MM"). La discovery vede solo le
                         barre con open_time < D. Obbligatoria: senza holdout non c'è modo di sapere se le regole
                         valgono
    --csv FILE           legge le candele da FILE invece che dal database
    --preset P           preset di forgedge: sniper, balanced (default), sweep, burst
    --min-tpm N          centro della banda di attivazione in episodi/mese (default 7)
    --tpm-tolerance N    semi-ampiezza della banda (default 3: 4-10 episodi/mese). --tpm-mode floor la ignora
    --tpm-mode M         ranged (default) o floor (min_tpm è un minimo, senza tetto)
    --grades G           gradi Alpha ammessi al backtest di Rule Discovery (default A,B; "all" li ammette tutti)
    --multi-timeframe L  indicatori anche su timeframe superiori, es. 4H,1D (default: nessuno)
    --n-jobs N           processi worker di forgedge (default 4; -1 = tutti i core). Più worker, più memoria
    --overlap-threshold X  sovrapposizione (Jaccard) oltre la quale M4 considera due regole duplicate (default 0.70)
    --max-correlation-pool N  numero massimo di regole su cui M4 calcola le sovrapposizioni (default 5000; il default
                         di forgedge è 500). Oltre il limite il run si ferma: i duplicati non sarebbero marcati
    --keep-duplicates    esporta anche le regole duplicate
    --promotable-only    applica tutti i filtri di promotion_gate (isolate, consistenza, duplicate), non solo lo
                         scarto dei duplicati
    --out-dir DIR        cartella dei risultati (default runs/mining)
    --run-id ID          nome della cartella del run (default: data e ora UTC)
    --dry-run            legge i dati, controlla la qualità e stampa il piano, senza lanciare forge

Risultati, in <out-dir>/<run-id>/<simbolo>/:
    summary.csv     una riga per candidato valutato (verdetto, grado, statistiche di Alpha Discovery)
    export/         per ogni regola: <alpha_id>.pkl, .yaml e .kpi_recipe.json
    holdout.csv     per ogni regola: trade, win rate, profit factor ed expectancy in-sample e nell'holdout
    run.json        parametri, versioni, qualità dei dati, conteggi e aggregati: serve a rifare lo stesso run

Avvertenze sui numeri dell'holdout:
- Il backtest di forgedge apre una posizione a ogni barra in cui l'evento è attivo, senza controllare se ce n'è già
  una aperta: numero di trade e metriche per trade non sono quelli che vedrebbe QHF con max_active_trades.
- Le regole di uno stesso run sono molto correlate (condividono pochi feature): contarle come indipendenti
  sopravvaluta l'evidenza. `holdout.csv` ha anche `cluster`, il gruppo di sovrapposizione dei segnali nell'holdout.
- Un holdout è un solo regime di mercato: una regola va giudicata su più simboli e più periodi.

Codice di uscita: 0 se tutti i simboli sono andati bene, 1 se almeno uno è fallito.
"""

import argparse
import glob
import hashlib
import json
import os
import pickle
import subprocess
import sys
import time
import warnings
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATE_FORMATS = ('%Y-%m-%d', '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S')
TIMEFRAME_MS = {'m': 60_000, 'h': 3_600_000, 'd': 86_400_000, 'w': 7 * 86_400_000}
MIN_TRAIN_BARS = 2000        # sotto questa soglia la discovery non ha abbastanza storia
MIN_HOLDOUT_BARS = 500       # sotto questa soglia l'holdout non dice nulla
MAX_GAP_FRACTION = 0.01      # oltre l'1% di barre mancanti si ferma: gli indicatori sarebbero falsati
JACCARD_CLUSTER = 0.5        # due regole con segnali sovrapposti più di così stanno nello stesso cluster
OVERLAP_THRESHOLD = 0.70     # soglia di M4 per marcare una regola come duplicata (default di forgedge)
MAX_CORRELATION_POOL = 5000  # forgedge si ferma a 500: oltre salta le sovrapposizioni con un solo warning
CANDLE_COLUMNS = ['open_time', 'open', 'high', 'low', 'close', 'volume']


# ---------------------------------------------------------------------------------------------------------------
# Funzioni pure (si provano senza database e senza forgedge)
# ---------------------------------------------------------------------------------------------------------------

def parse_utc(value):
    """Data UTC come pandas.Timestamp senza fuso. Solleva ValueError se il formato non è tra quelli ammessi."""
    import pandas as pd
    for fmt in DATE_FORMATS:
        try:
            return pd.Timestamp(datetime.strptime(value, fmt))
        except ValueError:
            continue
    raise ValueError(f"data '{value}' non valida: usa YYYY-MM-DD, 'YYYY-MM-DD HH:MM' o 'YYYY-MM-DD HH:MM:SS' (UTC)")


def timeframe_ms(timeframe):
    """Durata di una barra in millisecondi: '1h' -> 3600000. Solleva ValueError se il formato non è n + m/h/d/w."""
    unit = timeframe[-1:].lower()
    if unit not in TIMEFRAME_MS or not timeframe[:-1].isdigit():
        raise ValueError(f"timeframe '{timeframe}' non valido: usa un numero e m, h, d o w (es. 1h)")
    return int(timeframe[:-1]) * TIMEFRAME_MS[unit]


def forge_timeframe(timeframe):
    """Nome del timeframe come lo vuole forgedge: '1h' -> '1H', '15m' -> '15m' (i minuti restano minuscoli)."""
    return timeframe if timeframe[-1] == 'm' else timeframe.upper()


def check_candles(frame, timeframe, cut):
    """
    Controlla la qualità delle candele (ordinate per open_time). Ritorna un dizionario con i conteggi e solleva
    ValueError se i dati non permettono un esperimento onesto: storia o holdout troppo corti, troppe barre mancanti.
    """
    import pandas as pd
    step = timeframe_ms(timeframe)
    if frame.empty:
        raise ValueError("nessuna candela")
    ot = frame['open_time'].astype('int64')
    if ot.duplicated().any():
        raise ValueError("candele duplicate (stesso open_time)")
    if not ot.is_monotonic_increasing:
        raise ValueError("candele non ordinate per open_time")
    expected = int((ot.iloc[-1] - ot.iloc[0]) // step) + 1
    missing = expected - len(frame)
    cut_ms = int(cut.value // 1_000_000)
    n_train = int((ot < cut_ms).sum())
    n_holdout = len(frame) - n_train
    info = {
        'n_bars': len(frame),
        'first': str(pd.to_datetime(ot.iloc[0], unit='ms')),
        'last': str(pd.to_datetime(ot.iloc[-1], unit='ms')),
        'missing_bars': missing,
        'missing_fraction': round(missing / expected, 6),
        'n_train': n_train,
        'n_holdout': n_holdout,
    }
    if info['missing_fraction'] > MAX_GAP_FRACTION:
        raise ValueError(f"mancano {missing} barre su {expected} ({info['missing_fraction']:.1%}): "
                         f"ricarica le candele (scripts.load_candles) prima di cercare regole")
    if n_train < MIN_TRAIN_BARS:
        raise ValueError(f"solo {n_train} barre prima di {cut}: servono almeno {MIN_TRAIN_BARS}")
    if n_holdout < MIN_HOLDOUT_BARS:
        raise ValueError(f"solo {n_holdout} barre dopo {cut}: servono almeno {MIN_HOLDOUT_BARS} per un holdout")
    return info


def read_yaml_flat(path):
    """Legge i YAML piatti `chiave: valore` scritti da export_rules (nessuna struttura annidata)."""
    out = {}
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            key, sep, value = line.rstrip('\n').partition(': ')
            if sep:
                out[key] = value.strip()
    return out


def jaccard_clusters(signals, order, threshold=JACCARD_CLUSTER):
    """
    Assegna un cluster a ogni regola. `signals` è {id: array booleano}, `order` la lista degli id dal più al meno
    prioritario: una regola entra nel primo cluster il cui rappresentante ha Jaccard > threshold con lei, altrimenti
    ne apre uno nuovo. Ritorna {id: numero di cluster}.
    """
    reps, assignment = [], {}
    for rule_id in order:
        sig = signals[rule_id]
        for number, rep in enumerate(reps):
            union = (sig | signals[rep]).sum()
            if union and (sig & signals[rep]).sum() / union > threshold:
                assignment[rule_id] = number
                break
        else:
            assignment[rule_id] = len(reps)
            reps.append(rule_id)
    return assignment


def check_registry(registry, max_pool):
    """
    Solleva RuntimeError se M4 ha saltato il calcolo delle sovrapposizioni (troppe regole): senza, nessuna regola
    risulta duplicata e lo scarto non avverrebbe, senza che nessuno se ne accorga.
    """
    matrices = getattr(registry, 'matrices', None)
    if matrices is not None and getattr(matrices, 'skipped', False):
        raise RuntimeError(f"M4 non ha calcolato le sovrapposizioni: più di {max_pool} regole tradeable. Alza "
                           f"--max-correlation-pool oppure usa --keep-duplicates")


def file_sha1(path):
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------------------------------------------
# Lettura delle candele
# ---------------------------------------------------------------------------------------------------------------

def read_candles_csv(path, symbol, timeframe):
    import pandas as pd
    df = pd.read_csv(path, sep=None, engine='python')
    df = df[(df['symbol'] == symbol) & (df['timeframe'] == timeframe)]
    return _normalize(df)


def read_candles_db(symbol, timeframe):
    """Candele chiuse dal database di QHF (tabella candle). Gli import caricano .env e la configurazione."""
    import pandas as pd
    os.chdir(ROOT)  # i percorsi della configurazione (config/...) sono relativi alla radice
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from core.market_data.market_data import get_stored_candles
    from core.utils.time import now_ms
    rows = get_stored_candles(symbol, timeframe) or []
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df[df['close_time'] < now_ms()]   # solo candele chiuse
    return _normalize(df)


def _normalize(df):
    if df.empty:
        return df
    df = df.sort_values('open_time').drop_duplicates('open_time')
    out = df[CANDLE_COLUMNS].copy()
    for col in CANDLE_COLUMNS[1:]:
        out[col] = out[col].astype(float)           # il database restituisce Decimal
    out['open_time'] = out['open_time'].astype('int64')
    return out.reset_index(drop=True)


def list_symbols_db(timeframe):
    os.chdir(ROOT)
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from core.market_data.market_data import get_symbols
    return sorted({s['symbol'] for s in get_symbols(active_only=True) if s['timeframe'] == timeframe})


# ---------------------------------------------------------------------------------------------------------------
# Mining e holdout (richiedono forgedge)
# ---------------------------------------------------------------------------------------------------------------

def build_kpi(candles, timeframe, multi_timeframe):
    """KPI Table dall'intera storia: gli indicatori sono causali, la discovery ne vedrà solo la parte < holdout."""
    from forgedge import build_features, candle_features
    mt = None
    if multi_timeframe:
        from forgedge.kpi_builder import MultiTimeframeConfig
        mt = MultiTimeframeConfig(base_timeframe=forge_timeframe(timeframe), timeframes=multi_timeframe,
                                  mode='censored')
    return candle_features(build_features(candles, timestamp_col='open_time', multi_timeframe=mt))


def run_forge(train, symbol, timeframe, args):
    from forgedge import RegistryConfig, forge, forge_preset
    overrides = {'min_tpm': args.min_tpm, 'tpm_mode': args.tpm_mode}
    if args.tpm_mode == 'ranged':
        overrides['tpm_tolerance'] = args.tpm_tolerance
    disc, alpha, rule = forge_preset(args.preset, timeframe=forge_timeframe(timeframe), asset=symbol, **overrides)
    grades = None if args.grades.lower() == 'all' else tuple(g.strip().upper() for g in args.grades.split(','))
    return forge(train, ticker=symbol, asset=symbol, timeframe=forge_timeframe(timeframe),
                 event_discovery_config=disc, alpha_config=alpha, rule_discovery_config=rule,
                 rule_discovery_grades=grades, n_jobs=args.n_jobs, progress=True,
                 registry_config=RegistryConfig(overlap_threshold=args.overlap_threshold,
                                                max_correlation_pool=args.max_correlation_pool))


def export_selected(result, export_dir, args):
    """
    Esporta le regole tradeable. Di default scarta solo i duplicati marcati da M4; con --keep-duplicates li tiene;
    con --promotable-only applica tutti i filtri di promotion_gate. Ritorna il manifest di export_rules.
    """
    from forgedge.deployment import PromotionGateConfig, export_rules
    registries = [result.registry] if result.registry is not None else None
    if not args.keep_duplicates:
        check_registry(result.registry, args.max_correlation_pool)
    if args.promotable_only:
        gate = PromotionGateConfig(block_duplicate=not args.keep_duplicates)
    else:
        gate = PromotionGateConfig(block_duplicate=not args.keep_duplicates, block_isolated=False,
                                   block_rotation_only=False, require_consistency=False)
    return export_rules([result], export_dir, registries=registries, config=gate, promotable_only=True)


def evaluate_holdout(kpi, export_dir, cut):
    """
    Rigioca ogni regola esportata sull'intera storia e ne misura i risultati prima e dopo `cut`.
    La parte prima di `cut` è in-sample; quella dopo è l'holdout (le soglie dell'evento sono già fissate).
    Ritorna un DataFrame con una riga per regola.
    """
    import pandas as pd
    from forgedge.rule_discovery.backtest import run_backtest
    from forgedge.rule_discovery.models import BacktestParams

    rows, signals = [], {}
    start = kpi['open_dt'].iloc[0]
    in_holdout = (kpi['open_dt'] >= cut).to_numpy()
    for pkl in sorted(glob.glob(os.path.join(export_dir, '*.pkl'))):
        alpha_id = os.path.basename(pkl)[:-4]
        meta = read_yaml_flat(pkl[:-4] + '.yaml')
        row = {'alpha_id': alpha_id, 'expression': meta['expression'], 'entry_mode': meta['entry_mode'],
               'target_h': int(float(meta['target_h'])), 'sell_pct': float(meta['sell_pct']),
               'verdict': meta.get('verdict')}
        try:
            with open(pkl, 'rb') as f:
                candidate = pickle.load(f)
            frame = kpi.copy()
            frame['signal'] = candidate.apply(frame).fillna(0).astype(int)
            params = BacktestParams(direction=meta['direction'], buy_type=meta['entry_mode'],
                                    buy_drop_pct=float(meta['buy_drop_pct']),
                                    buy_delay_bar=int(float(meta['buy_delay_bar'])), sell_pct=float(meta['sell_pct']),
                                    target_h=row['target_h'], fee=float(meta['fee']))
            for label, a, b in (('is', start, cut), ('ho', cut, None)):
                s = run_backtest(frame, 'signal', params, timerange_from=str(a), timerange_to=None if b is None else str(b),
                                 timestamp_col='open_dt')
                row.update({f'{label}_n': s.total_trades, f'{label}_win': s.win_rate_pct,
                            f'{label}_pf': s.profit_factor, f'{label}_exp': s.expectancy,
                            f'{label}_net': s.total_net_gain})
            signals[alpha_id] = frame['signal'].to_numpy(dtype=bool)[in_holdout]
        except Exception as e:                       # una regola che non si rigioca non ferma le altre
            row['error'] = f"{type(e).__name__}: {e}"[:200]
        rows.append(row)
    result = pd.DataFrame(rows)
    if signals:
        # ordine di priorità dei cluster: expectancy in-sample (mai quella dell'holdout)
        order = list(result[result['alpha_id'].isin(signals)].sort_values('is_exp', ascending=False)['alpha_id'])
        assignment = jaccard_clusters(signals, order)
        result['cluster'] = result['alpha_id'].map(assignment)
    return result


def aggregate_holdout(result):
    """Aggregati per il run.json: sul pool intero e sui cluster (un rappresentante per cluster, il primo per IS)."""
    ok = result[result['error'].isna()] if 'error' in result else result
    if ok.empty:
        return {}

    def block(x):
        return {'n_rules': int(len(x)), 'ho_expectancy_mean': round(float(x['ho_exp'].mean()), 6),
                'ho_share_positive': round(float((x['ho_exp'] > 0).mean()), 4),
                'ho_profit_factor_median': round(float(x['ho_pf'].median()), 4)}
    out = {'all_rules': block(ok)}
    if 'cluster' in ok:
        reps = ok.sort_values('is_exp', ascending=False).drop_duplicates('cluster')
        out['cluster_representatives'] = block(reps)
    return out


def mine_symbol(symbol, args, candles, run_dir):
    import pandas as pd
    import forgedge

    cut = parse_utc(args.holdout_start)
    sym_dir = os.path.join(run_dir, symbol)
    os.makedirs(sym_dir, exist_ok=True)
    info = check_candles(candles, args.timeframe, cut)
    print(f"{symbol}: {info['n_bars']} barre dal {info['first']} al {info['last']}, "
          f"train {info['n_train']}, holdout {info['n_holdout']}, mancanti {info['missing_bars']}", flush=True)

    t0 = time.monotonic()
    kpi = build_kpi(candles, args.timeframe, args.multi_timeframe)
    train = kpi[kpi['open_dt'] < cut].reset_index(drop=True)
    assert train['open_dt'].max() < cut, "la discovery vedrebbe barre dell'holdout"

    result = run_forge(train, symbol, args.timeframe, args)
    t_forge = time.monotonic() - t0
    result.summary().to_csv(os.path.join(sym_dir, 'summary.csv'), index=False)
    export_dir = os.path.join(sym_dir, 'export')
    n_tradeable = len(result.edges())
    manifest = export_selected(result, export_dir, args)
    manifest.to_csv(os.path.join(sym_dir, 'manifest.csv'), index=False)
    n_rules = len(manifest)
    del result                                       # libera la memoria prima del backtest sull'holdout

    holdout = evaluate_holdout(kpi, export_dir, cut) if n_rules else pd.DataFrame()
    holdout.to_csv(os.path.join(sym_dir, 'holdout.csv'), index=False)
    aggregates = aggregate_holdout(holdout) if n_rules else {}

    summary = pd.read_csv(os.path.join(sym_dir, 'summary.csv'))
    run = {
        'symbol': symbol, 'timeframe': args.timeframe, 'holdout_start': str(cut), 'data': info,
        'candles_source': 'csv' if args.csv else 'database',
        'candles_sha1': file_sha1(args.csv) if args.csv else None,
        'params': {k: v for k, v in vars(args).items() if k not in ('symbol', 'run_id', 'out_dir', 'dry_run')},
        'versions': {'forgedge': getattr(forgedge, '__version__', None), 'python': sys.version.split()[0],
                     'pandas': pd.__version__},
        'seconds_forge': round(t_forge), 'candidates': int(len(summary)),
        'verdicts': {str(k): int(v) for k, v in summary['rule_verdict'].value_counts(dropna=False).items()}
        if 'rule_verdict' in summary else {},
        'tradeable_rules': int(n_tradeable), 'discarded_rules': int(n_tradeable - n_rules),
        'exported_rules': int(n_rules), 'holdout': aggregates,
        'notes': ["il backtest apre una posizione a ogni barra attiva (nessun controllo di posizione aperta)",
                  "le regole sono correlate: guardare i cluster, non il pool",
                  "un solo holdout è un solo regime di mercato"],
    }
    with open(os.path.join(sym_dir, 'run.json'), 'w', encoding='utf-8') as f:
        json.dump(run, f, indent=2, ensure_ascii=False, default=str)
    print(f"{symbol}: {n_rules} regole esportate su {n_tradeable} tradeable, in {export_dir}; aggregati holdout: {json.dumps(aggregates)}",
          flush=True)


# ---------------------------------------------------------------------------------------------------------------
# Riga di comando
# ---------------------------------------------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description="Mining di regole con forgedge sulle candele di QHF, con holdout.")
    p.add_argument('--symbol', action='append', default=[])
    p.add_argument('--timeframe', default='1h')
    p.add_argument('--holdout-start', required=True)
    p.add_argument('--csv')
    p.add_argument('--preset', default='balanced', choices=['sniper', 'balanced', 'sweep', 'burst'])
    p.add_argument('--min-tpm', type=float, default=7.0)
    p.add_argument('--tpm-tolerance', type=float, default=3.0)
    p.add_argument('--tpm-mode', default='ranged', choices=['ranged', 'floor'])
    p.add_argument('--grades', default='A,B')
    p.add_argument('--multi-timeframe', type=lambda s: [t.strip().upper() for t in s.split(',') if t.strip()],
                   default=None)
    p.add_argument('--n-jobs', type=int, default=4)
    p.add_argument('--overlap-threshold', type=float, default=OVERLAP_THRESHOLD)
    p.add_argument('--max-correlation-pool', type=int, default=MAX_CORRELATION_POOL)
    p.add_argument('--keep-duplicates', action='store_true')
    p.add_argument('--promotable-only', action='store_true')
    p.add_argument('--out-dir', default=os.path.join('runs', 'mining'))
    p.add_argument('--run-id')
    p.add_argument('--dry-run', action='store_true')
    return p


def strip_symbols(argv):
    """argv senza i --symbol (e il loro valore): serve a rilanciare lo script un simbolo alla volta."""
    out, skip = [], False
    for token in argv:
        if skip:
            skip = False
        elif token == '--symbol':
            skip = True
        elif not token.startswith('--symbol='):
            out.append(token)
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)
    try:
        cut = parse_utc(args.holdout_start)
        timeframe_ms(args.timeframe)
    except ValueError as e:
        print(f"Errore: {e}", file=sys.stderr)
        return 1

    # I percorsi si risolvono prima di qualunque os.chdir fatto dall'accesso al database.
    args.out_dir = os.path.abspath(args.out_dir)
    if args.csv:
        args.csv = os.path.abspath(args.csv)
    run_id = args.run_id or datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    run_dir = os.path.join(args.out_dir, run_id)

    symbols = args.symbol
    if not symbols:
        if args.csv:
            import pandas as pd
            df = pd.read_csv(args.csv, sep=None, engine='python', usecols=['symbol', 'timeframe'])
            symbols = sorted(df[df['timeframe'] == args.timeframe]['symbol'].unique())
        else:
            symbols = list_symbols_db(args.timeframe)
    if not symbols:
        print("Errore: nessun simbolo da analizzare", file=sys.stderr)
        return 1

    # Più simboli: un processo per simbolo, così la memoria si libera a ogni giro.
    if len(symbols) > 1 and not args.dry_run:
        failed = []
        base = strip_symbols(argv) + ['--out-dir', args.out_dir, '--run-id', run_id]
        for symbol in symbols:
            code = subprocess.run([sys.executable, os.path.abspath(__file__)] + base + ['--symbol', symbol]).returncode
            if code:
                failed.append(symbol)
        if failed:
            print(f"Falliti: {', '.join(failed)}", file=sys.stderr)
        return 1 if failed else 0

    code = 0
    for symbol in symbols:
        try:
            candles = read_candles_csv(args.csv, symbol, args.timeframe) if args.csv \
                else read_candles_db(symbol, args.timeframe)
            if args.dry_run:
                info = check_candles(candles, args.timeframe, cut)
                print(f"{symbol}: {json.dumps(info)}\n  preset {args.preset}, {args.tpm_mode} "
                      f"{args.min_tpm}±{args.tpm_tolerance if args.tpm_mode == 'ranged' else 0}, gradi {args.grades}, "
                      f"multi-timeframe {args.multi_timeframe}, n_jobs {args.n_jobs}, risultati in {run_dir}")
                continue
            warnings.filterwarnings('ignore')
            mine_symbol(symbol, args, candles, run_dir)
        except Exception as e:
            print(f"{symbol}: errore: {type(e).__name__}: {e}", file=sys.stderr)
            code = 1
    return code


if __name__ == '__main__':
    sys.exit(main())
