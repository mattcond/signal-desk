"""
mine_rules --suggest-config: cosa conviene mettere in min_tpm, dispersion_margin, walk_steps e walk_months, prima di estrarre.

Non cerca regole. Per ogni simbolo fa generare a forgedge gli eventi a una condizione sul train e chiede a lui quanti
passerebbero con altre soglie; poi gli chiede quali passi potrebbero partire. Le soglie proposte seguono tre criteri:

* min_tpm: almeno la frequenza che serve per avere --min-holdout-trades operazioni nell'holdout; se gli eventi sono più
  frequenti, la mediana osservata;
* dispersion_margin: 1 (non più a grappoli del caso), o di più se serve a tenere metà degli eventi;
* walk_months: abbastanza perché ogni passo aggiunga almeno NEW_EVENTS attivazioni; walk_steps: quelli che possono partire.

Dicono con quali soglie l'estrazione ha dati a sufficienza, non quali soglie guadagnano.
"""

import copy
import math

from scripts import walk

MARGINS = (0.8, 1.0, 1.3, 2.0, 3.0)
RATES = (0.3, 0.5, 0.7, 1, 1.5, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256)
NEW_EVENTS = 5             # come il minimo di operazioni con cui il report calcola solid
WALK_MONTHS = (3, 6, 12)
MAX_STEPS = 4              # di più costa tempo e confronta estrazioni quasi uguali
MONTH_DAYS = 30.44


def events(train, configs):
    """Frequenza (attivazioni al mese), numero e dispersione degli eventi a una condizione, come li misura forgedge."""
    import numpy as np
    from dataclasses import replace
    from forgedge import EventDiscovery
    found = EventDiscovery(train, config=replace(configs[0], max_and_components=1, retain_raw_events=True))
    found.run()
    gates = [e.gate_result for e in found.raw_events]
    months = len(train['open_dt'].dt.to_period('M').unique())
    count = np.array([g.n_episodes for g in gates], dtype=float)
    return {'months': months, 'count': count, 'rate': count / months,
            'dispersion': np.array([g.episode_index_of_dispersion for g in gates], dtype=float),
            'bar_rate': np.array([g.mean_tpm for g in gates]), 'bar_dispersion': np.array([g.index_of_dispersion for g in gates])}


def passing(found, gate):
    """Quanti eventi supererebbero la selezione di forgedge con queste soglie."""
    from forgedge.event_discovery.consistency_gate import _eff_max_dispersion, _gate_pass
    return int(_gate_pass(gate, mean_tpm=found['bar_rate'], id_score=found['bar_dispersion'], episode_tpm=found['rate'],
                          n_episodes=found['count'], episode_id=found['dispersion'], n_total_months=found['months'],
                          eff_max_dispersion=_eff_max_dispersion(found['months'], gate.dispersion_margin)).sum())


def round_up(value, step):
    return round(math.ceil(value / step - 1e-9) * step, 2)


def tidy(rate):
    """Arrotonda per eccesso: 0.83 -> 0.9, 3.29 -> 3.5, 17.2 -> 18."""
    return round_up(rate, 0.1 if rate < 2 else 0.5 if rate < 10 else 1)


def thresholds(found, holdout_months, min_trades):
    """(min_tpm necessario per l'holdout, min_tpm proposto, dispersion_margin proposto)."""
    import numpy as np
    from forgedge.event_discovery.consistency_gate import _eff_max_dispersion
    needed = min_trades / holdout_months
    active = found['count'] > 0
    median = float(np.median(found['rate'][active])) if active.any() else 0.0
    spread = found['dispersion'][active & (found['rate'] >= needed)]
    spread = spread[~np.isnan(spread)]
    chance = _eff_max_dispersion(found['months'], 1.0)
    margin = float(np.median(spread)) / chance if len(spread) and chance else 1.0
    return needed, tidy(max(needed, median)), min(max(round_up(margin, 0.1), 1.0), 3.0)


def months_for(rate):
    return next((m for m in WALK_MONTHS if m * rate >= NEW_EVENTS), WALK_MONTHS[-1])


def with_thresholds(args, rate, margin):
    """Gli stessi parametri con queste soglie e solo il minimo di frequenza; None: quella predefinita."""
    out = copy.copy(args)
    out.forge = {k: v for k, v in args.forge.items() if k not in ('min_tpm', 'dispersion_margin')}
    out.tpm_mode, out.min_tpm, out.dispersion_margin = 'floor', rate, margin
    return out


def blocked(train, cut, configs, timeframe, needed_bars, needed_days):
    """Perché l'estrazione con holdout da `cut` non partirebbe; None se può partire. Il giudizio è di config_report."""
    import pandas as pd
    from forgedge import config_report
    from forgedge.resolver import PipelineContext
    frame = train[train['open_dt'] < pd.Timestamp(cut)].reset_index(drop=True)
    if len(frame) < needed_bars:
        return f'{len(frame) * needed_days // needed_bars} giorni di storia, min_train_bars ne chiede {needed_days}'
    report = config_report(*configs, ctx=PipelineContext.from_frame(frame, timeframe=timeframe), timeframe=timeframe)
    return next((f'forgedge si fermerebbe: {f.code}' for f in report.findings if f.level == 'FAIL'), None)


def grid_text(found, gate, needed, proposed, margin, now):
    """Tabella: eventi che passano per min_tpm (righe) e dispersion_margin (colonne)."""
    import numpy as np
    from dataclasses import replace
    low, high = np.percentile(found['rate'], [25, 95])
    rates = sorted({proposed, *([now] if now else []), *(r for r in RATES if low * 0.9 <= r <= max(high, needed))})
    margins = sorted({margin, *MARGINS})
    lines = ['  eventi che passano, su ' + str(len(found['rate'])) + ':',
             '  ' + 'min_tpm'.rjust(8) + ''.join(f'margin {m:g}'.rjust(12) for m in margins) + 'op. holdout'.rjust(14)]
    for rate in rates:
        counts = [passing(found, replace(gate, tpm_mode='floor', min_tpm=rate, dispersion_margin=m)) for m in margins]
        note = ('  ← proposto' if rate == proposed else '') + ('  ← adesso' if rate == now else '') \
            + ('  poche per il catalogo' if rate < needed else '')
        lines.append(f'  {rate:>8g}' + ''.join(f'{n:>12}' for n in counts) + f"{found['holdout'] * rate:>14.0f}" + note)
    return lines


def percentiles_text(found):
    import numpy as np
    def row(name, values):
        return f'  {name:<34}' + ''.join(f'{v:>8.2f}' for v in np.percentile(values, [10, 25, 50, 75, 90]))
    spread = found['dispersion'][~np.isnan(found['dispersion'])]
    lines = [f"  {'':<34}" + ''.join(f'{p}%'.rjust(8) for p in (10, 25, 50, 75, 90)), row('attivazioni al mese', found['rate'])]
    return lines + ([row('dispersione (1 = come a caso)', spread)] if len(spread) else [])


def symbol_report(symbol, args, train, info, configs_for):
    """Statistiche di un simbolo. Restituisce (testo, eventi, soglie proposte)."""
    import pandas as pd
    configs = configs_for(symbol, with_thresholds(args, args.min_tpm, args.dispersion_margin))
    found = events(train, configs)
    found['holdout'] = (pd.Timestamp(info['last']) - pd.Timestamp(args.holdout_start)).days / MONTH_DAYS
    needed, rate, margin = thresholds(found, found['holdout'], args.min_holdout_trades)
    text = [f"{symbol} {args.timeframe}: train {info['n_train']} candele ({found['months']} mesi), holdout {found['holdout']:.0f} mesi",
            *percentiles_text(found), *grid_text(found, configs[0].gate_params, needed, rate, margin,
                       configs[0].gate_params.min_tpm if args.tpm_mode == 'floor' else None)]
    return '\n'.join(text), found, (rate, margin)


def walk_text(args, trains, rate, margin, configs_for, timeframe, needed_bars):
    """(testo, passi proposti, mesi proposti): quali estrazioni potrebbero partire, dalla più recente, per ogni simbolo."""
    months = months_for(rate)
    dates = walk.cuts(args.holdout_start, MAX_STEPS, months)[::-1]
    proposed, lines, reasons = with_thresholds(args, rate, margin), [], []
    most = 1
    for symbol, train in trains.items():
        why = [blocked(train, d, configs_for(symbol, proposed), timeframe, needed_bars, args.min_train_bars) for d in dates]
        ok = next((i for i, w in enumerate(why) if w), len(dates))
        most = max(most, ok)
        lines.append(f'  {symbol:<12}' + ''.join(('sì' if w is None else 'no').rjust(12) for w in why))
        reasons += [f'  {symbol} {d}: {w}' for d, w in zip(dates, why) if w]
    head = [f'Passi che potrebbero partire con min_tpm {rate:g} e dispersion_margin {margin:g}, holdout dal:',
            '  ' + ' ' * 12 + ''.join(d.rjust(12) for d in dates)]
    return '\n'.join(head + lines + reasons), most if most > 1 else 0, months


def advice(args, found, picks):
    """Le righe da mettere nel file di configurazione, uguali per tutti i simboli."""
    import statistics
    rate = tidy(max(statistics.median(r for r, _ in picks), max(args.min_holdout_trades / f['holdout'] for f in found)))
    return rate, round(statistics.median(m for _, m in picks), 1)


def advice_text(args, rate, margin, steps, months):
    lines = ['Proposta per questi simboli e questo timeframe:', '', f'timeframe: {args.timeframe}', 'tpm_mode: floor',
             f'min_tpm: {rate:g}', f'dispersion_margin: {margin:g}', f'walk_steps: {steps}', f'walk_months: {months}', '',
             'Con queste soglie ci sono dati a sufficienza; non vuol dire che le regole trovate guadagneranno.']
    twice = sorted({'min_tpm', 'dispersion_margin', 'rd_min_tpm'} & set(args.forge))
    if twice:
        lines.append(f"Attenzione: togli {', '.join(twice)} dalla sezione forge.")
    if args.rd_min_tpm is not None:
        lines.append(f'Attenzione: rd_min_tpm è {args.rd_min_tpm:g}. Lasciandolo vuoto segue min_tpm.')
    return '\n'.join(lines)
