r"""
Fase 0: mining di regole 1d con forgedge, con un periodo di holdout mai visto dalla discovery, e replay
"come si opera" (scripts/replay.py).

Per ogni simbolo:

1. legge le candele chiuse 1d e 1h dalla tabella delle candele (o da un CSV con le stesse colonne);
2. costruisce la KPI Table 1d con `forgedge.kpi_builder`;
3. lancia `forgedge.forge()` **solo sulle barre precedenti a --holdout-start**, con il target preso al tocco
   (`target_hit_col="high"`, come un limite di vendita lasciato sul book);
4. tiene le regole EDGE/PARTIAL-EDGE solo long, con almeno --min-oos-trades trade fuori campione (walk-forward),
   expectancy netta positiva e non duplicate (segnali sovrapposti oltre --overlap-threshold con una regola migliore);
5. rigioca ogni regola tenuta come si opererà davvero: acquisto alle 8 di Roma, limite di vendita subito attivo;
6. copia la configurazione usata in <rules-dir>/<run-id>/mining.yaml: per ripetere un'estrazione basta passarla a --config;
7. scrive il report di tutte in <reports-dir>/<run-id>/<simbolo>/ e il catalogo in <rules-dir>/<run-id>/<simbolo>/.
   Nel catalogo entrano solo le regole che nell'holdout, rigiocate con una operazione alla volta, sono positive e
   hanno almeno --min-holdout-trades operazioni (--no-holdout-filter per averle tutte). Per
   usarne una: scripts.activate.

Con --timeframe la ricerca si fa su candele più brevi di 1d. Il replay allora compra e chiude appena finisce la candela, a
qualunque ora: le regole si possono studiare, ma il servizio, che gira una volta al giorno, esegue solo quelle 1d.

Non scrive nel database e non chiama l'exchange.

Dal database (variabili d'ambiente in .env.example; bastano permessi di SELECT sulle due tabelle):

    python -m scripts.mine_rules                        # tutti i simboli della tabella dei simboli
    python -m scripts.mine_rules --symbol BTCUSDC

Con tutti i parametri, indicatori compresi, in un file (in alternativa alle opzioni, non insieme):

    cp config/mining.example.yaml config/mining.yaml
    python -m scripts.mine_rules --config config/mining.yaml --list-kpi     # i nomi dei KPI, da usare nei lag
    python -m scripts.mine_rules --config config/mining.yaml --suggest-config   # quali soglie provare, senza estrarre
    python -m scripts.mine_rules --config config/mining.yaml
    python -m scripts.mine_rules --backup-config                            # copia in config/backup/mining_<data-ora>.yaml
    python -m scripts.mine_rules --restore-config 20260101-090000           # la rimette in config/mining.yaml

Da CSV (colonne symbol;timeframe;open_time;open;high;low;close;volume, con righe 1d e 1h):

    python -m scripts.mine_rules --csv candle.csv --symbol BTCUSDC

Report, per simbolo:
    signals.json    i giorni in cui scatta ogni regola tenuta
    walk.csv        con --walk-steps: in quali passi ogni regola veniva già estratta (scripts/walk.py)
    summary.csv     una riga per candidato valutato da forge
    rules.csv       per ogni regola tenuta: walk-forward, backtest e replay, prima e dopo --holdout-start
    limits.csv      lo stesso replay con al massimo 1, 2, 3 e infinite operazioni insieme: serve a scegliere
                    MAX_PER_SYMBOL
    trades.csv      le singole operazioni del replay, una alla volta: da qui i rendimenti per anno di scripts.report
    run.json        parametri, versioni, qualità dei dati e conteggi

Avvertenze:
- bt_* è il backtest di forgedge (compra alle 00:00 UTC), op_* il replay sugli stessi segnali, one_* il replay con
  una sola operazione aperta alla volta, che è quello che vedrai.
- I numeri "is_" sono sul periodo su cui la regola è stata scelta: contano il walk-forward e "ho_".
- Il filtro sull'holdout è un veto: i numeri "ho_" delle regole nel catalogo sono scelti fra i positivi, quindi
  gonfiati. La verifica vera è sui dati successivi.
- Le regole di uno stesso run sono correlate, e un holdout è un solo regime di mercato.

Codice di uscita: 0 se tutti i simboli sono andati bene, 1 se almeno uno è fallito.
"""

import argparse
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
import warnings
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts import mining_config, replay, suggest, walk
from signal_desk.clock import CLOSE_BEFORE, DAY_MS, HOUR_MS, NEXT_MORNING, check_close_before, local
from signal_desk.data import (build_kpi, candle_symbols, lag_columns, list_symbols, normalize, read_candles, signal_of,
                              table_name)

DATE_FORMATS = ('%Y-%m-%d', '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S')
TIMEFRAME_MS = {'m': 60_000, 'h': 3_600_000, 'd': 86_400_000, 'w': 7 * 86_400_000}
MIN_TRAIN_BARS = 700         # barre 1d: circa due anni
MIN_HOLDOUT_BARS = 180       # sei mesi
MAX_GAP_FRACTION = 0.01      # oltre l'1% di barre mancanti si ferma (--allow-gaps per andare avanti)
OVERLAP_THRESHOLD = 0.70     # due regole con segnali sovrapposti più di così sono duplicate
MIN_OOS_TRADES = 20
MIN_HOLDOUT_TRADES = 10
LIMITS = (1, 2, 3, None)     # operazioni insieme da confrontare in limits.csv (None: nessun limite)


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


def bars_per_day(timeframe):
    return DAY_MS // timeframe_ms(timeframe)


def check_timeframe(timeframe):
    """Solo durate che si compongono con candele 1h e dividono il giorno in parti uguali: 1h, 2h, 3h, 4h, 6h, 8h, 12h, 1d."""
    step = timeframe_ms(timeframe)
    if step < HOUR_MS or step > DAY_MS or step % HOUR_MS or DAY_MS % step:
        raise ValueError(f"timeframe '{timeframe}' non valido: scegli fra 1h, 2h, 3h, 4h, 6h, 8h, 12h e 1d")


def aggregate(hours, timeframe):
    """Candele di `timeframe` da quelle 1h, allineate a mezzanotte UTC. Quelle con qualche ora mancante si scartano."""
    step = timeframe_ms(timeframe)
    groups = hours.groupby(hours['open_time'] // step * step)
    bars = groups.agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'})
    return bars[groups.size() == step // HOUR_MS].rename_axis('open_time').reset_index()[list(hours.columns)]


def read_bars(read, timeframe):
    """(candele della ricerca, candele 1h del replay). Un timeframe che la fonte non ha si compone dalle 1h."""
    hours = read('1h')
    if timeframe == '1h':
        return hours, hours
    bars = read(timeframe)
    return (aggregate(hours, timeframe) if bars.empty and timeframe != '1d' and not hours.empty else bars), hours


def forge_timeframe(timeframe):
    """Nome del timeframe come lo vuole forgedge: '1h' -> '1H', '15m' -> '15m' (i minuti restano minuscoli)."""
    return timeframe if timeframe[-1] == 'm' else timeframe.upper()


def check_candles(frame, timeframe, cut, min_train=0, min_holdout=0, max_gap=MAX_GAP_FRACTION):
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
    if max_gap is not None and info['missing_fraction'] > max_gap:
        raise ValueError(f"mancano {missing} barre su {expected} ({info['missing_fraction']:.1%}): "
                         f"completa le candele, o usa --allow-gaps")
    if n_train < min_train:
        raise ValueError(f"solo {n_train} barre prima di {cut}: servono almeno {min_train}")
    if n_holdout < min_holdout:
        raise ValueError(f"solo {n_holdout} barre dopo {cut}: servono almeno {min_holdout} per un holdout")
    return info


def jaccard_clusters(signals, order, threshold=OVERLAP_THRESHOLD):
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


def select_rules(rows, signals, min_trades=MIN_OOS_TRADES, overlap=OVERLAP_THRESHOLD):
    """
    Applica i criteri: solo long, abbastanza trade fuori campione, expectancy netta positiva, non duplicata.
    `rows` sono dizionari con alpha_id, direction, oos_n, oos_exp; `signals` {alpha_id: array booleano}.
    Ritorna gli alpha_id tenuti, dal migliore per expectancy fuori campione.
    """
    good = [r for r in rows if r['direction'] == 'long' and r['oos_n'] >= min_trades and r['oos_exp'] > 0]
    order = [r['alpha_id'] for r in sorted(good, key=lambda r: (-r['oos_exp'], r['alpha_id']))]
    clusters = jaccard_clusters(signals, order, overlap)
    seen, kept = set(), []
    for rule_id in order:
        if clusters[rule_id] not in seen:
            seen.add(clusters[rule_id])
            kept.append(rule_id)
    return kept


def survives_holdout(numbers, min_trades=MIN_HOLDOUT_TRADES):
    """
    Veto dell'holdout, sul replay con una operazione alla volta: abbastanza operazioni e rendimento medio positivo.
    Toglie le regole che hanno già fallito; non dimostra che le altre funzionino.
    """
    return numbers['ho_one_n'] >= min_trades and numbers['ho_one_exp'] > 0


# ---------------------------------------------------------------------------------------------------------------
# Lettura delle candele
# ---------------------------------------------------------------------------------------------------------------

def read_candles_csv(path, symbol, timeframe):
    import pandas as pd
    df = pd.read_csv(path, sep=None, engine='python')
    df = df[(df['symbol'] == symbol) & (df['timeframe'] == timeframe)]
    return normalize(df)


# ---------------------------------------------------------------------------------------------------------------
# Mining (richiede forgedge)
# ---------------------------------------------------------------------------------------------------------------

def density(args):
    """
    Le soglie sulla frequenza degli eventi da passare a forge_preset, che le distribuisce ai moduli di forge(). Quelle non
    indicate mancano: decidono il preset e il timeframe.
    """
    given = {'min_tpm': args.min_tpm, 'dispersion_margin': args.dispersion_margin, 'rd_min_tpm': args.rd_min_tpm}
    out = {'tpm_mode': args.tpm_mode, **{k: v for k, v in given.items() if v is not None}}
    twice = sorted(set(out) & set(args.forge))
    if twice:
        raise ValueError(f"{', '.join(twice)} è indicato due volte: toglilo da forge")
    if args.timeframe == '1d':
        out.setdefault('min_tpm', 1.0)
    if args.tpm_mode == 'ranged':
        if 'min_tpm' not in out:
            raise ValueError("con tpm_mode ranged e questo timeframe serve min_tpm, il centro della banda")
        out['tpm_tolerance'] = args.tpm_tolerance
    return out


def forge_configs(symbol, args):
    """Le configurazioni dei tre moduli di forge(), come le usa l'estrazione."""
    from forgedge import forge_preset

    overrides = {**density(args), **args.forge}
    disc, alpha, rule = forge_preset(args.preset, timeframe=forge_timeframe(args.timeframe), asset=symbol, **overrides)
    alpha = dataclasses.replace(alpha, fee_per_side=args.fee)      # vale anche per il backtest
    rule = dataclasses.replace(rule, base_params=dataclasses.replace(rule.base_params, target_hit_col='high'))
    if args.tpm_mode == 'ranged' and 'rd_min_tpm' not in overrides:
        # il preset chiederebbe al backtest più trade del centro della banda: si usa il suo bordo basso
        floor = max(overrides['min_tpm'] - args.tpm_tolerance, 0.5)
        rule = dataclasses.replace(rule, criteria=dataclasses.replace(rule.criteria, min_tpm=floor))
    return disc, alpha, rule


def run_forge(train, symbol, args):
    from forgedge import forge
    from forgedge.composition import GradePairingConfig

    disc, alpha, rule = forge_configs(symbol, args)
    grades = None if args.grades.lower() == 'all' else tuple(g.strip().upper() for g in args.grades.split(','))
    return forge(train, ticker=symbol, asset=symbol, timeframe=forge_timeframe(args.timeframe), event_discovery_config=disc,
                 alpha_config=alpha, rule_discovery_config=rule, rule_discovery_grades=grades,
                 grade_pairing_config=GradePairingConfig(max_components=args.max_components, **args.composition),
                 n_jobs=args.n_jobs, progress=True, run_registry=False)


def candidates_of(result, kpi_train):
    """Righe e segnali (sul periodo di discovery) delle regole tradeable, per select_rules."""
    by_id = {c.event_id: c for c in result.candidates}
    rows, signals = [], {}
    for contract, response in result.edges():
        candidate = by_id.get(contract.event_candidate_id)
        rule = response.validated_rule
        if candidate is None or rule is None or response.walk_forward is None:
            continue
        oos = response.walk_forward.oos_summary
        rows.append({'alpha_id': contract.alpha_id, 'direction': rule.params.direction, 'verdict': response.verdict,
                     'oos_n': int(oos.total_trades), 'oos_exp': float(oos.expectancy), 'rule': rule,
                     'candidate': candidate})
        if rule.params.direction == 'long':
            signals[contract.alpha_id] = signal_of(candidate, kpi_train)
    return rows, signals


def export_kept(result, kept, export_dir, kpi):
    """Scrive .pkl, .yaml e ricetta KPI delle sole regole tenute, con export_rules di forgedge."""
    from forgedge.deployment import PromotionGateConfig, export_rules
    chosen = set(kept)
    subset = dataclasses.replace(
        result, rule_responses=[(c, r) for c, r in result.rule_responses if c.alpha_id in chosen])
    gate = PromotionGateConfig(block_duplicate=False, block_isolated=False, block_rotation_only=False,
                               require_consistency=False)
    return export_rules([subset], export_dir, config=gate, promotable_only=False, kpi_config=kpi['indicators'])


def compare_rule(row, kpi, hourly, cut, args):
    """
    Backtest di forgedge e replay sugli stessi segnali, prima (is_) e dopo (ho_) il taglio. Ritorna le colonne di
    rules.csv, le righe di limits.csv (il replay con 1, 2, 3 e infinite operazioni insieme) e quelle di trades.csv (le
    operazioni, una alla volta).
    """
    from forgedge.rule_discovery.backtest import run_backtest

    params = row['rule'].params
    signal = signal_of(row['candidate'], kpi)
    p = {'entry_mode': params.buy_type, 'buy_drop_pct': float(params.buy_drop_pct),
         'buy_delay_bar': int(params.buy_delay_bar), 'sell_pct': float(params.sell_pct),
         'target_h': int(params.target_h), 'fee': float(params.fee)}
    open_time = kpi['open_time'].to_numpy()
    anchor = kpi[params.buy_price_anchor].to_numpy(dtype=float)

    replayed = []                               # (indice della barra, esito), solo dove le 1h bastano
    for i in signal.nonzero()[0]:
        res = replay.replay_signal(hourly, int(open_time[i]), anchor[i], p, hour=args.run_hour, step=timeframe_ms(args.timeframe),
                                   before=args.close_before)
        if res is not None:
            replayed.append((int(i), res))

    frame = kpi.copy()
    frame['signal'] = signal.astype(int)
    _, trades = run_backtest(frame, 'signal', params, timestamp_col='open_dt', return_trades=True)

    out, limits, trade_rows = {}, [], []
    dates = kpi['open_dt']
    usable = {i for i, _ in replayed}
    for label, mask in (('is', (dates < cut).to_numpy()), ('ho', (dates >= cut).to_numpy())):
        bt = trades[[rn in usable and bool(mask[rn]) for rn in trades['signal_rn']]] if len(trades) else trades
        out[f'{label}_bt_n'] = int(len(bt))
        out[f'{label}_bt_exp'] = round(float(bt['net_pct_gain'].mean()), 6) if len(bt) else None
        sub = [res for i, res in replayed if mask[i]]
        for prefix, values in (('op', replay.stats(sub)), ('one', replay.stats(replay.at_most(sub, 1)))):
            out.update({f'{label}_{prefix}_{k}': v for k, v in values.items()})
        for res in replay.at_most(sub, 1):
            if res['filled']:
                trade_rows.append({'alpha_id': row['alpha_id'], 'period': label,
                                   'date': local(res['run']).strftime('%Y-%m-%d'),
                                   'closed': local(res['end']).strftime('%Y-%m-%d'), 'entry': float(f"{res['entry']:.8g}"),
                                   'exit': float(f"{res['exit']:.8g}"), 'net': round(res['net'], 6), 'target_hit': res['target_hit']})
        for n in LIMITS:
            limits.append({'alpha_id': row['alpha_id'], 'period': label, 'limit': n or 'nessuno',
                           **replay.stats(replay.at_most(sub, n))})
    return out, limits, trade_rows


def manifest_rule(row, numbers):
    params = row['rule'].params
    return {'alpha_id': row['alpha_id'], 'expression': row['rule'].expression,
            'direction': params.direction, 'entry_mode': params.buy_type,
            'buy_drop_pct': float(params.buy_drop_pct), 'buy_delay_bar': int(params.buy_delay_bar),
            'buy_price_anchor': params.buy_price_anchor, 'sell_pct': float(params.sell_pct),
            'target_h': int(params.target_h), 'target_hit_col': params.target_hit_col, 'fee': float(params.fee),
            'verdict': row['verdict'], 'walk_forward': {'trades': row['oos_n'], 'expectancy': round(row['oos_exp'], 6)},
            'replay_holdout': {k[len('ho_one_'):]: v for k, v in numbers.items() if k.startswith('ho_one_')}}


def mine_symbol(symbol, args, daily, hours, run_id):
    import pandas as pd
    import yaml
    import forgedge

    cut = parse_utc(args.walk_cut or args.holdout_start)
    max_gap = None if args.allow_gaps else MAX_GAP_FRACTION
    per_day = bars_per_day(args.timeframe)
    info = check_candles(daily, args.timeframe, cut, args.min_train_bars * per_day, args.min_holdout_bars * per_day, max_gap)
    info_1h = check_candles(hours, '1h', cut, max_gap=max_gap)
    print(f"{symbol}: {info['n_bars']} barre {args.timeframe} dal {info['first']} al {info['last']}, train {info['n_train']}, "
          f"holdout {info['n_holdout']}; 1h mancanti {info_1h['missing_fraction']:.1%}", flush=True)
    if info_1h['missing_fraction'] > MAX_GAP_FRACTION:
        print(f"{symbol}: ATTENZIONE, buchi nelle candele 1h: il replay salta segnali e può non vedere il target")

    rules_dir = os.path.join(args.rules_dir, run_id, symbol)
    report_dir = os.path.join(args.reports_dir, run_id, symbol)
    if args.walk_cut:                                # un passo intermedio: solo il report, niente catalogo
        report_dir = walk.step_dir(report_dir, args.walk_cut)
    else:
        os.makedirs(rules_dir, exist_ok=True)
    os.makedirs(report_dir, exist_ok=True)

    t0 = time.monotonic()
    kpi = build_kpi(daily, args.kpi)
    train = kpi[kpi['open_dt'] < cut].reset_index(drop=True)
    assert train['open_dt'].max() < cut, "la discovery vedrebbe barre dell'holdout"

    result = run_forge(train, symbol, args)
    seconds = round(time.monotonic() - t0)
    result.summary().to_csv(os.path.join(report_dir, 'summary.csv'), index=False)
    rows, signals = candidates_of(result, train)
    kept = select_rules(rows, signals, args.min_oos_trades, args.overlap_threshold)

    hourly = replay.Hourly(hours)
    by_id = {r['alpha_id']: r for r in rows}
    table, rules, limits, operations = [], [], [], []
    for alpha_id in kept:
        row = by_id[alpha_id]
        numbers, by_limit, trades = compare_rule(row, kpi, hourly, cut, args)
        limits += by_limit
        operations += trades
        params = row['rule'].params
        exported = not args.walk_cut and (args.no_holdout_filter or survives_holdout(numbers, args.min_holdout_trades))
        table.append({'alpha_id': alpha_id, 'exported': exported, 'verdict': row['verdict'], 'expression': row['rule'].expression,
                      'entry_mode': params.buy_type, 'sell_pct': float(params.sell_pct),
                      'target_h': int(params.target_h), 'wf_n': row['oos_n'], 'wf_exp': row['oos_exp'], **numbers})
        if exported:
            rules.append(manifest_rule(row, numbers))
    if rules:
        export_kept(result, [r['alpha_id'] for r in rules], rules_dir, args.kpi)
    opened = kpi['open_dt'].dt.strftime('%Y-%m-%d' if args.timeframe == '1d' else '%Y-%m-%d %H:%M').to_numpy()
    with open(os.path.join(report_dir, 'signals.json'), 'w', encoding='utf-8') as f:     # i giorni in cui scatta ogni regola
        json.dump({alpha_id: opened[signal_of(by_id[alpha_id]['candidate'], kpi)].tolist() for alpha_id in kept}, f)
    pd.DataFrame(table).to_csv(os.path.join(report_dir, 'rules.csv'), index=False)
    pd.DataFrame(limits).to_csv(os.path.join(report_dir, 'limits.csv'), index=False)
    pd.DataFrame(operations).to_csv(os.path.join(report_dir, 'trades.csv'), index=False)

    meta = {'symbol': symbol, 'timeframe': args.timeframe, 'holdout_start': str(cut), 'data_first': info['first'],
            'data_last': info['last'], 'run_hour': args.run_hour, 'close_before': args.close_before, 'timezone': replay.TIMEZONE,
            'created_at': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
            'forgedge': forgedge.__version__}
    if not args.walk_cut:
        with open(os.path.join(rules_dir, 'manifest.yaml'), 'w', encoding='utf-8') as f:
            yaml.safe_dump({**meta, 'kpi': args.kpi, 'rules': rules}, f, sort_keys=False, allow_unicode=True, width=200)

    def positive(column):
        return int(sum(1 for r in table if (r.get(column) or 0) > 0))

    counts = {'candidates': len(result.candidates), 'tradeable': len(rows), 'kept': len(kept),
              'exported': len(rules), 'holdout_positive_backtest': positive('ho_bt_exp'), 'holdout_positive_replay': positive('ho_one_exp')}
    with open(os.path.join(report_dir, 'run.json'), 'w', encoding='utf-8') as f:
        json.dump({**meta, 'data_1d': info, 'data_1h': info_1h, 'seconds_forge': seconds, 'counts': counts,
                   'params': {k: v for k, v in vars(args).items() if k not in ('symbol', 'run_id', 'csv', 'worker')},
                   'python': sys.version.split()[0]}, f, indent=2, ensure_ascii=False, default=str)
    print(f"{symbol}: {json.dumps(counts)}\n" + (f'  regole in {rules_dir}\n' if not args.walk_cut else '')
          + f'  report in {report_dir}', flush=True)


# ---------------------------------------------------------------------------------------------------------------
# Riga di comando
# ---------------------------------------------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description="Mining di regole 1d con forgedge e replay 'come si opera'.",
                                allow_abbrev=False)
    p.add_argument('--config', help="file YAML con tutti i parametri, in alternativa alle altre opzioni "
                                    "(si combina solo con --dry-run). Esempio: config/mining.example.yaml")
    p.add_argument('--symbol', action='append', default=[], help="si può ripetere; senza: tutti")
    p.add_argument('--holdout-start', default='2026-01-01', help="la discovery vede solo le barre precedenti")
    p.add_argument('--candle-table', help="tabella delle candele, anche schema.tabella (predefinita: CANDLE_TABLE in .env)")
    p.add_argument('--symbol-table', help="tabella dei simboli (predefinita: SYMBOL_TABLE in .env)")
    p.add_argument('--csv', help="legge le candele da un CSV invece che dal database")
    p.add_argument('--walk-steps', type=int, default=0,
                   help="rifà l'estrazione anticipando l'holdout, per vedere quali regole tornano a ogni passo: numero di "
                        "passi, compreso quello di --holdout-start (0: spento)")
    p.add_argument('--walk-months', type=int, default=6, help="mesi fra un passo e l'altro")
    p.add_argument('--walk-cut', help=argparse.SUPPRESS)
    p.add_argument('--preset', default='balanced', choices=['sniper', 'balanced', 'sweep', 'burst'])
    p.add_argument('--timeframe', default='1d',
                   help="candele su cui cercare le regole: 1h, 2h, 3h, 4h, 6h, 8h, 12h o 1d. Quelle che la fonte non ha si "
                        "compongono dalle 1h. Il servizio esegue solo regole 1d")
    p.add_argument('--min-tpm', type=float,
                   help="attivazioni al mese: minimo con floor, centro della banda con ranged (predefinito: 1 con 1d, "
                        "altrimenti quello del preset per il timeframe)")
    p.add_argument('--dispersion-margin', type=float,
                   help="quanto le attivazioni possono addensarsi in pochi mesi, con floor e con ranged: vicino a 1 solo eventi "
                        "distribuiti in modo regolare, 3 anche a grappoli (predefinito: quello del preset, balanced 1.3)")
    p.add_argument('--rd-min-tpm', type=float,
                   help="operazioni al mese minime nel backtest (predefinito: circa 1,5 volte min_tpm con balanced)")
    p.add_argument('--tpm-mode', default='floor', choices=['floor', 'ranged'])
    p.add_argument('--tpm-tolerance', type=float, default=2.0, help="semi-ampiezza della banda con ranged")
    p.add_argument('--grades', default='A,B', help="gradi Alpha ammessi al backtest; all per tutti")
    p.add_argument('--max-components', type=int, default=2, choices=[2, 3],
                   help="condizioni per regola: 2 solo coppie, 3 anche triple")
    p.add_argument('--min-oos-trades', type=int, default=MIN_OOS_TRADES)
    p.add_argument('--min-holdout-trades', type=int, default=MIN_HOLDOUT_TRADES,
                   help="operazioni minime nell'holdout per entrare nel catalogo")
    p.add_argument('--no-holdout-filter', action='store_true',
                   help="mette nel catalogo anche le regole che nell'holdout perdono o operano poco")
    p.add_argument('--overlap-threshold', type=float, default=OVERLAP_THRESHOLD)
    p.add_argument('--run-hour', type=int, default=replay.RUN_HOUR, help="ora di Roma in cui operi")
    p.add_argument('--close-before', type=int, default=CLOSE_BEFORE,
                   help="ore prima della mezzanotte di Roma in cui chiudi un'operazione che scade: 2 = alle 22; -8 = alle 8 del giorno "
                        "dopo. Solo con 1d; usa lo stesso valore di CLOSE_BEFORE in .env")
    p.add_argument('--min-train-bars', type=int, default=MIN_TRAIN_BARS, help="giorni di storia minimi prima dell'holdout")
    p.add_argument('--min-holdout-bars', type=int, default=MIN_HOLDOUT_BARS, help="e dopo")
    p.add_argument('--allow-gaps', action='store_true', help="va avanti anche se mancano più dell'1%% di candele")
    p.add_argument('--fee', type=float, default=0.002, help="fee per lato: 0.002 = 0,2%%")
    p.add_argument('--n-jobs', type=int, default=4)
    p.add_argument('--rules-dir', default=os.path.join(ROOT, 'rules'))
    p.add_argument('--reports-dir', default=os.path.join(ROOT, 'reports'))
    p.add_argument('--run-id')
    p.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--list-kpi', action='store_true',
                   help="stampa solo i nomi dei KPI che verrebbero costruiti, da usare in kpi.lags; non legge le candele")
    p.add_argument('--suggest-config', action='store_true',
                   help="non estrae: conta gli eventi e propone min_tpm, dispersion_margin, walk_steps e walk_months per questi "
                        "simboli e questo timeframe")
    copies = p.add_mutually_exclusive_group()
    copies.add_argument('--backup-config', action='store_true',
                        help="copia il file di configurazione (--config, o config/mining.yaml) in config/backup/")
    copies.add_argument('--restore-config', nargs='?', const='', metavar='COPIA',
                        help="rimette al suo posto una copia, indicata per nome o data-ora; senza nome le elenca")
    p.add_argument('--dry-run', action='store_true', help="legge e controlla i dati, senza lanciare forge")
    return p


def choose_source(args):
    """Tabelle o CSV: le tabelle indicate qui prevalgono su quelle di .env. Solleva ValueError se sono ambigue."""
    if args.csv:
        if args.candle_table or args.symbol_table:
            raise ValueError("indica le tabelle oppure csv, non entrambi")
        return
    for variable, table in (('CANDLE_TABLE', args.candle_table), ('SYMBOL_TABLE', args.symbol_table)):
        if table:
            os.environ[variable] = table
            table_name(variable, table)


def all_symbols(args):
    if args.csv:
        import pandas as pd
        df = pd.read_csv(args.csv, sep=None, engine='python', usecols=['symbol', 'timeframe'])
        return sorted(df[df['timeframe'].isin(['1d', args.timeframe])]['symbol'].unique())
    return list_symbols() if os.environ.get('SYMBOL_TABLE') or not args.candle_table else candle_symbols()


def killed_reason(number):
    """Perché un processo è morto senza poter scrivere un errore, dal numero del segnale."""
    name = signal.Signals(number).name
    if number == signal.SIGKILL:
        return f"interrotto dal sistema ({name}), quasi sempre per memoria esaurita. Prova con --n-jobs 1"
    return f"interrotto dal segnale {name}"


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


def copy_config(args):
    path = os.path.abspath(args.config or mining_config.DEFAULT_CONFIG_FILE)
    try:
        if args.backup_config:
            print(f"Copiato in {os.path.relpath(mining_config.backup(path))}")
        elif not args.restore_config:
            print(mining_config.listing(path))
        else:
            source, saved = mining_config.restore(path, args.restore_config)
            if saved:
                print(f"Il file attuale non era in nessuna copia: salvato in {os.path.relpath(saved)}")
            print(f"{os.path.relpath(path)} ripristinato da {os.path.basename(source)}")
    except (OSError, ValueError) as e:
        print(f"Errore: {e}", file=sys.stderr)
        return 1
    return 0


def candle_reader(symbol, args):
    return (lambda tf: read_candles_csv(args.csv, symbol, tf)) if args.csv else (lambda tf: read_candles(symbol, tf))


def suggest_config(symbols, args, cut):
    """--suggest-config: statistiche per simbolo e una proposta comune. 1 se nessun simbolo è utilizzabile."""
    warnings.filterwarnings('ignore')
    bars = args.min_train_bars * bars_per_day(args.timeframe)
    trains, found, picks = {}, [], []
    for symbol in symbols:
        try:
            candles, _ = read_bars(candle_reader(symbol, args), args.timeframe)
            info = check_candles(candles, args.timeframe, cut, bars, args.min_holdout_bars * bars_per_day(args.timeframe),
                                 None if args.allow_gaps else MAX_GAP_FRACTION)
            kpi = build_kpi(candles, args.kpi)
            train = kpi[kpi['open_dt'] < cut].reset_index(drop=True)
            text, events, pick = suggest.symbol_report(symbol, args, train, info, forge_configs)
        except Exception as e:
            print(f"{symbol}: errore: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        print(text + '\n', flush=True)
        trains[symbol] = train
        found.append(events)
        picks.append(pick)
    if not trains:
        return 1
    rate, margin = suggest.advice(args, found, picks)
    text, steps, months = suggest.walk_text(args, trains, rate, margin, forge_configs, forge_timeframe(args.timeframe), bars)
    print(text + '\n\n' + suggest.advice_text(args, rate, margin, steps, months))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = mining_config.parse(parser, argv)
    if args.backup_config or args.restore_config is not None:
        return copy_config(args)
    if args.list_kpi:
        print('\n'.join(lag_columns(args.kpi)))
        return 0
    try:
        cut = parse_utc(args.holdout_start)
        check_timeframe(args.timeframe)
        if check_close_before(args.close_before) != NEXT_MORNING and 24 - args.close_before <= args.run_hour:
            raise ValueError(f"close_before {args.close_before}: si chiuderebbe prima di comprare, alle {args.run_hour}")
        if not args.suggest_config:
            density(args)
        choose_source(args)
        symbols = args.symbol or all_symbols(args)
    except Exception as e:                           # parametri, file o database
        print(f"Errore: {e}", file=sys.stderr)
        return 1
    if not symbols:
        print("Errore: nessun simbolo da analizzare", file=sys.stderr)
        return 1
    if args.suggest_config:
        return suggest_config(symbols, args, cut)
    run_id = args.run_id or datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')

    # Un processo per simbolo: la memoria si libera a ogni giro e, se uno viene ucciso, lo si vede da qui.
    if not args.worker and not args.dry_run:
        failed = []
        saved = mining_config.save_run(parser, args, os.path.join(args.rules_dir, run_id))
        # tutti i simboli leggono la copia: modificare il file durante l'estrazione non la cambia a metà
        base = (['--config', saved] if args.config else strip_symbols(argv)) + ['--run-id', run_id, '--worker']
        print(f'Estrazione {run_id}, configurazione in {saved}', flush=True)
        dates = walk.cuts(args.holdout_start, args.walk_steps, args.walk_months)[:-1] if args.walk_steps > 1 else []
        for symbol in symbols:
            command = [sys.executable, os.path.abspath(__file__)] + base + ['--symbol', symbol]
            for date in dates:                           # un passo che non riesce non toglie l'estrazione
                step = subprocess.run(command + ['--walk-cut', date]).returncode
                if step < 0:                             # ucciso: non ha potuto scrivere il motivo
                    walk.skip(walk.step_dir(os.path.join(args.reports_dir, run_id, symbol), date), killed_reason(-step))
            code = subprocess.run(command).returncode
            if dates and not code:
                print(walk.summary(symbol, walk.track(os.path.join(args.reports_dir, run_id, symbol), dates)), flush=True)
            if code:
                failed.append(symbol)
                if code < 0:
                    print(f"{symbol}: {killed_reason(-code)}", file=sys.stderr, flush=True)
        if failed:
            print(f"Falliti: {', '.join(failed)}", file=sys.stderr)
        return 1 if failed else 0

    code = 0
    for symbol in symbols:
        try:
            daily, hours = read_bars(candle_reader(symbol, args), args.timeframe)
            if args.dry_run:
                max_gap = None if args.allow_gaps else MAX_GAP_FRACTION
                per_day = bars_per_day(args.timeframe)
                info = check_candles(daily, args.timeframe, cut, args.min_train_bars * per_day,
                                     args.min_holdout_bars * per_day, max_gap)
                print(f"{symbol}: {args.timeframe} {json.dumps(info)}\n  1h {json.dumps(check_candles(hours, '1h', cut, max_gap=max_gap))}\n"
                      f"  KPI Table: {build_kpi(daily, args.kpi).shape[1]} colonne")
                continue
            warnings.filterwarnings('ignore')
            mine_symbol(symbol, args, daily, hours, run_id)
        except Exception as e:
            step = f' (passo {args.walk_cut}, saltato)' if args.walk_cut else ''
            print(f"{symbol}: errore{step}: {type(e).__name__}: {e}", file=sys.stderr)
            code = 1
            if args.walk_cut:
                walk.skip(walk.step_dir(os.path.join(args.reports_dir, run_id, symbol), args.walk_cut), e)
    return code


if __name__ == '__main__':
    sys.exit(main())
