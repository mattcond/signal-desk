"""
Report nel terminale delle regole di un'estrazione (scripts.mine_rules), dai file in reports/. Per usarne una:
scripts.activate.

    python -m scripts.report                             # elenco delle estrazioni
    python -m scripts.report ID                          # riepilogo e regole nel catalogo
    python -m scripts.report ID --symbol DOGEUSDC --all  # anche le regole scartate dal filtro sull'holdout
    python -m scripts.report ID --years                  # rendimenti anno per anno
    python -m scripts.report ID --rule 12592             # dettaglio di una regola (bastano le ultime cifre)

Rendimenti medi per operazione, al netto delle fee, con acquisto all'ora in cui operi e una operazione alla volta.
"train" è il periodo su cui la regola è stata scelta, "holdout" quello successivo.

Solidità: il rendimento medio meno il suo errore standard. È alta solo se la regola ha reso in modo regolare e su
abbastanza operazioni. `solid` la calcola sul train; `solid-ho`, l'ordine predefinito, anche sull'holdout, e tiene il
risultato peggiore fra i due.
"""

import argparse
import csv
import json
import os
import shutil
import statistics
import sys

if __package__ in (None, ''):                          # lanciato come file
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import walk
from signal_desk.clock import NEXT_MORNING, close_text

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIN_TRADES = 5       # sotto, in un periodo, la solidità non si calcola
SORTS = {'solid-ho': 'solid_ho', 'solid': 'solid', 'wf': 'wf_exp', 'train': 'is_one_exp', 'holdout': 'ho_one_exp', 'trades': 'ho_one_n',
         'steps': 'walk_rank'}
COLUMNS = (('regola', 7, '<'), ('acquisto', 8, '<'), ('target', 7, '>'), ('durata', 6, '>'), ('solid', 8, '>'),
           ('solid-ho', 8, '>'),
           ('walk-fwd', 9, '>'),
           ('train', 8, '>'), ('op.', 5, '>'), ('holdout', 8, '>'), ('op.', 5, '>'), ('vinte', 6, '>'),
           ('peggiore', 9, '>'))


# --- lettura ------------------------------------------------------------------------------------------------------

def number(text):
    """Numero da una cella del CSV; None se vuota, il testo se non è un numero."""
    if text in ('', None):
        return None
    if text in ('True', 'False'):
        return text == 'True'
    try:
        return float(text)
    except ValueError:
        return text


def read_csv(path):
    if not os.path.exists(path) or os.path.getsize(path) < 3:       # nessuna regola: file senza colonne
        return []
    with open(path, encoding='utf-8', newline='') as f:
        return [{k: number(v) for k, v in row.items()} for row in csv.DictReader(f)]


def folders(path):
    return sorted(d for d in os.listdir(path) if os.path.isdir(os.path.join(path, d))) if os.path.isdir(path) else []


def active_rules(strategies_dir, run_id):
    """Gli id delle regole di questa estrazione che oggi sono in strategies/."""
    from signal_desk import catalog
    out = set()
    for name in catalog.names(strategies_dir):
        try:
            strategy = catalog.read_parameters(name, strategies_dir)
        except ValueError:
            continue
        if strategy['extracted_from'] in (None, run_id):
            out.add(strategy['extracted_as'])
    return out


def solidity(trades, periods):
    """Il peggiore fra i `periods` di (rendimento medio - errore standard); None se in uno le operazioni sono poche."""
    worst = []
    for period in periods:
        nets = [t['net'] for t in trades if t['period'] == period]
        if len(nets) < MIN_TRADES:
            return None
        worst.append(statistics.mean(nets) - statistics.stdev(nets) / len(nets) ** 0.5)
    return min(worst)


def by_year(trades):
    """{anno: [rendimenti]} in base alla data di acquisto."""
    years = {}
    for t in trades:
        years.setdefault(str(t['date'])[:4], []).append(t['net'])
    return dict(sorted(years.items()))


def load(run_id, reports_dir, strategies_dir):
    """{simbolo: {'run': run.json, 'rules': [...], 'limits': [...], 'active': {...}}} di un'estrazione."""
    out, active = {}, active_rules(strategies_dir, run_id)
    for symbol in folders(os.path.join(reports_dir, run_id)):
        folder = os.path.join(reports_dir, run_id, symbol)
        if os.path.exists(os.path.join(folder, 'run.json')):        # manca se l'estrazione si è interrotta
            with open(os.path.join(folder, 'run.json'), encoding='utf-8') as f:
                run = json.load(f)
            trades = {}
            for t in read_csv(os.path.join(folder, 'trades.csv')):
                trades.setdefault(t['alpha_id'], []).append(t)
            rules = read_csv(os.path.join(folder, 'rules.csv'))
            walked = {w['alpha_id']: w for w in read_csv(os.path.join(folder, walk.WALK_FILE))}
            for r in rules:
                own = trades.get(r['alpha_id'], [])
                w = walked.get(r['alpha_id'])
                r['walk'], r['passi'] = (walk.outcomes(w), walk.symbols(w)) if w else ({}, '')
                r['walk_rank'] = w['found'] + w['streak'] / 1000 if w else None      # a parità di passi, i più consecutivi
                r['solid'], r['solid_ho'] = solidity(own, ['is']), solidity(own, ['is', 'ho'])
            skipped = sorted({cut for r in rules for cut, v in r['walk'].items() if v == 'saltato'})
            out[symbol] = {'run': run, 'skipped': {cut: walk.skipped_reason(folder, cut) for cut in skipped}, 'rules': rules, 'trades': trades,
                           'limits': read_csv(os.path.join(folder, 'limits.csv')),
                           'active': active & {r['alpha_id'] for r in rules}}
    return out


# --- testo --------------------------------------------------------------------------------------------------------

class Style:
    def __init__(self, on):
        self.on = on

    def __call__(self, code, text):
        return f'\033[{code}m{text}\033[0m' if self.on else text

    def bold(self, text):
        return self('1', text)

    def dim(self, text):
        return self('2', text)

    def signed(self, value, width=0, digits=2):
        """Percentuale con segno, verde o rossa; `-` se manca."""
        if value is None:
            return f"{'-':>{width}}"
        return self('32' if value > 0 else '31' if value < 0 else '0', f'{value:+.{digits}%}'.rjust(width))


def count(value):
    return '-' if value is None else f'{int(value)}'


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def lasting(rule, run):
    """Quanto può restare aperta: '3 giorni', o '12 candele 4h'."""
    bars, timeframe = count(rule['target_h'] + 1), run.get('timeframe', '1d')
    return f'{bars} giorni' if timeframe == '1d' else f'{bars} candele {timeframe}'


def in_catalog(rule):
    return rule.get('exported', True) is not False      # i report più vecchi non hanno la colonna


def short_id(alpha_id):
    return alpha_id.rsplit('-', 1)[-1]


def runs_text(reports_dir, strategies_dir, style):
    lines = [style.bold(f"{'estrazione':<24}{'creata':<18}{'simboli':>8}{'regole':>8}{'catalogo':>10}{'attive':>8}")]
    for run_id in folders(reports_dir):
        data = load(run_id, reports_dir, strategies_dir)
        if data:
            created = max(d['run'].get('created_at', '')[:16] for d in data.values())
            lines.append(f"{run_id:<24}{created:<18}{len(data):>8}{sum(len(d['rules']) for d in data.values()):>8}"
                         f"{sum(in_catalog(r) for d in data.values() for r in d['rules']):>10}"
                         f"{sum(len(d['active']) for d in data.values()):>8}")
    if len(lines) == 1:
        return f"Nessuna estrazione in {reports_dir}"
    return '\n'.join(lines + ['', 'Dettagli: python -m scripts.report <estrazione>'])


def summary_text(run_id, data, style):
    run = next(iter(data.values()))['run']
    p = run.get('params', {})
    band = f" ± {p.get('tpm_tolerance')}" if p.get('tpm_mode') == 'ranged' else ''
    lines = [style.bold(f'Estrazione {run_id}'),
             f"creata {run.get('created_at', '-')} · forgedge {run.get('forgedge', '-')} · holdout dal "
             f"{run.get('holdout_start', '-')[:10]}",
             f"preset {p.get('preset', '-')} · {p.get('tpm_mode', '-')} {p.get('min_tpm', '-')}{band} · gradi "
             f"{p.get('grades', '-')} · fino a {p.get('max_components', 2)} condizioni · fee {p.get('fee', 0.002):.2%}",
             *([f"scadenze chiuse {close_text(p.get('close_before', NEXT_MORNING))}"] if run.get('timeframe', '1d') == '1d' else []),
             '', style.bold(f"{'simbolo':<12}{'dal':<12}{'candidati':>10}{'regole':>8}{'catalogo':>10}{'attive':>8}"
                            f"{'train':>9}{'holdout':>9}{'positive':>10}")]
    for symbol, d in data.items():
        held = [r['ho_one_exp'] for r in d['rules'] if r['ho_one_exp'] is not None]
        positive = f'{sum(v > 0 for v in held) / len(held):.0%}' if held else '-'
        lines.append(f"{symbol:<12}{d['run']['data_first'][:10]:<12}{d['run']['counts']['candidates']:>10}"
                     f"{len(d['rules']):>8}{sum(map(in_catalog, d['rules'])):>10}{len(d['active']):>8}"
                     f"{style.signed(mean(r['is_one_exp'] for r in d['rules']), 9)}"
                     f"{style.signed(mean(held), 9)}{positive:>10}")
    return '\n'.join(lines + [style.dim('train, holdout e positive: su tutte le regole trovate, non solo sul catalogo')])


def rules_text(symbol, d, args, style):
    rules = [r for r in d['rules'] if args.all or in_catalog(r)]
    rules.sort(key=lambda r: (r[SORTS[args.sort]] is None, -(r[SORTS[args.sort]] or 0)))
    kind = 'trovate' if args.all else 'nel catalogo'
    timeframe = d['run'].get('timeframe', '1d')
    lines = ['', style.bold(f'{symbol}: {len(rules)} regole {kind}')
             + (f', durata in candele {timeframe}' if timeframe != '1d' else ', durata in giorni')]
    if not rules:
        return '\n'.join(lines + ([f"(--all per vedere le {len(d['rules'])} scartate)"] if d['rules'] else []))
    shown = rules if args.top == 0 else rules[:args.top]
    lines += [style.dim(clip(f'  passo {cut} saltato: {why}', args.width)) for cut, why in d['skipped'].items()]
    legend = [style.dim('  ' + walk.LEGEND)] if any(r['passi'] for r in shown) else []
    if args.years:
        return '\n'.join(lines + years_table(shown, d, args, style) + more(rules, shown, style) + legend)
    wide = steps_width(shown)
    columns = COLUMNS + ((('passi', wide, '>'),) if wide else ())
    lines.append(style.dim('  ' + ' '.join(f'{name:{align}{width}}' for name, width, align in columns)))
    for r in shown:
        mark = '●' if r['alpha_id'] in d['active'] else ' ' if in_catalog(r) else '✗'
        cells = [f"{short_id(r['alpha_id']):<7}", f"{'mercato' if r['entry_mode'] == 'market' else 'limite':<8}",
                 f"{r['sell_pct']:.1%}".rjust(7), count(r['target_h'] + 1).rjust(6), style.signed(r['solid'], 8), style.signed(r['solid_ho'], 8),
                 style.signed(r['wf_exp'], 9),
                 style.signed(r['is_one_exp'], 8), count(r['is_one_n']).rjust(5), style.signed(r['ho_one_exp'], 8),
                 count(r['ho_one_n']).rjust(5),
                 ('-' if r['ho_one_win'] is None else f"{r['ho_one_win']:.0%}").rjust(6),
                 style.signed(r['ho_one_worst'], 9)] + ([r['passi'].rjust(wide)] if wide else [])
        lines += [f'{mark} ' + ' '.join(cells), '  ' + style.dim(clip(r['expression'], args.width - 2))]
    return '\n'.join(lines + more(rules, shown, style) + legend)


def more(rules, shown, style):
    left = len(rules) - len(shown)
    return [style.dim(f'  … altre {left}: --top 0 per vederle tutte')] if left else []


def steps_width(rules):
    longest = max(len(r['passi']) for r in rules)
    return max(longest, len('passi')) if longest else 0


def years_table(rules, d, args, style):
    """Una riga per regola e una colonna per anno: rendimento medio e, tra parentesi, le operazioni."""
    if not d['trades']:
        return ['  (manca trades.csv: rilancia l\'estrazione per avere i rendimenti per anno)']
    split = d['run']['holdout_start'][:4]
    years = sorted({y for r in rules for y in by_year(d['trades'].get(r['alpha_id'], []))})
    wide = steps_width(rules)
    lines = [style.dim(f"  {'regola':<7} {'solid':>8} {'solid-ho':>8} " + (f"{'passi':>{wide}} " if wide else '') + ' '.join(f"{y + ('*' if y >= split else ''):>12}" for y in years))]
    for r in rules:
        values = by_year(d['trades'].get(r['alpha_id'], []))
        cells = [style.signed(mean(values.get(y, [])), 7) + f"{f'({len(values.get(y, []))})':>5}" for y in years]
        mark = '●' if r['alpha_id'] in d['active'] else ' ' if in_catalog(r) else '✗'
        lines += [f"{mark} {short_id(r['alpha_id']):<7} {style.signed(r['solid'], 8)} {style.signed(r['solid_ho'], 8)} "
                  + (r['passi'].rjust(wide) + ' ' if wide else '') + ' '.join(cells),
                  '  ' + style.dim(clip(r['expression'], args.width - 2))]
    return lines


def clip(text, width):
    return text if len(text) <= width else text[:max(width - 1, 1)] + '…'


def detail_text(symbol, r, d, style):
    entry = 'a mercato' if r['entry_mode'] == 'market' else 'con un limite'
    where = 'attiva' if r['alpha_id'] in d['active'] else 'nel catalogo, non attiva' if in_catalog(r) \
        else "scartata dal filtro sull'holdout"
    lines = ['', style.bold(f"{symbol} · {r['alpha_id']}"), f"{r['verdict']} · {where}", '',
             *(('quando  ' if i == 0 else '     e  ') + c for i, c in enumerate(r['expression'].split(' AND '))),
             f"compra  {entry}",
             f"vende   a {r['sell_pct']:+.1%}, o dopo {lasting(r, d['run'])} al massimo", '',
             f"walk-forward: {count(r['wf_n'])} trade, {style.signed(r['wf_exp'])} in media · solid {style.signed(r['solid'])} · "
             f"solid-ho {style.signed(r['solid_ho'])}",
             *([f"passi: {r['passi']}  " + ' · '.join(f"{cut} {v or 'non c’era'}" for cut, v in r['walk'].items())]
               if r['passi'] else []), '',
             style.bold(f"{'':<34}{'op.':>6}{'vinte':>8}{'media':>9}{'peggiore':>10}")]
    for period, name in (('is', 'train'), ('ho', 'holdout')):
        lines.append(f"{name + ', backtest di forge':<34}{count(r[period + '_bt_n']):>6}{'':>8}"
                     f"{style.signed(r[period + '_bt_exp'], 9)}")
        for limit in (x for x in d['limits'] if x['alpha_id'] == r['alpha_id'] and x['period'] == period):
            n = limit['limit'] if isinstance(limit['limit'], str) else f"{limit['limit']:.0f} alla volta"
            label = 'senza limite' if n == 'nessuno' else n
            win = '-' if limit['win'] is None else f"{limit['win']:.0%}"
            lines.append(f"{name + ', ' + label:<34}{count(limit['n']):>6}{win:>8}"
                         f"{style.signed(limit['exp'], 9)}{style.signed(limit['worst'], 10)}")
    trades = d['trades'].get(r['alpha_id'], [])
    if trades:
        lines += ['', style.bold(f"{'per anno, 1 alla volta':<34}{'op.':>6}{'vinte':>8}{'media':>9}{'peggiore':>10}{'somma':>10}")]
        for year, nets in by_year(trades).items():
            label = year + (' (holdout)' if year >= d['run']['holdout_start'][:4] else '')
            lines.append(f"{label:<34}{len(nets):>6}{f'{sum(n > 0 for n in nets) / len(nets):.0%}':>8}"
                         f"{style.signed(mean(nets), 9)}{style.signed(min(nets), 10)}{style.signed(sum(nets), 10)}")
    return '\n'.join(lines)


# --- riga di comando ----------------------------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description="Report nel terminale delle regole di un'estrazione.")
    p.add_argument('run_id', nargs='?', help="id dell'estrazione; senza: elenco")
    p.add_argument('--symbol', action='append', default=[], help="solo questi simboli (si può ripetere)")
    p.add_argument('--rule', help="dettaglio di una regola: id intero, titolo e ultime cifre (SUIUSDC-15293) o solo le ultime cifre")
    p.add_argument('--all', action='store_true', help="anche le regole scartate dal filtro sull'holdout (✗)")
    p.add_argument('--years', action='store_true', help="rendimento medio e operazioni anno per anno")
    p.add_argument('--sort', default='solid-ho', choices=list(SORTS),
                   help="ordine: steps mette prima le regole estratte in più passi (--walk-steps); solid guarda solo il train, solid-ho (predefinito) anche l'holdout")
    p.add_argument('--top', type=int, default=10, help="regole per simbolo; 0 per tutte")
    p.add_argument('--width', type=int, default=0, help="larghezza delle righe (predefinita: il terminale)")
    p.add_argument('--reports-dir', default=os.path.join(ROOT, 'reports'))
    p.add_argument('--strategies-dir', default=os.path.join(ROOT, 'strategies'))
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.width = args.width or shutil.get_terminal_size((110, 24)).columns
    style = Style(sys.stdout.isatty() and 'NO_COLOR' not in os.environ)
    if not args.run_id:
        print(runs_text(args.reports_dir, args.strategies_dir, style))
        return 0
    data = load(args.run_id, args.reports_dir, args.strategies_dir)
    if not data:
        print(f"Errore: estrazione '{args.run_id}' non trovata in {args.reports_dir}. "
              f"Disponibili: {', '.join(folders(args.reports_dir)) or 'nessuna'}", file=sys.stderr)
        return 1
    missing = [s for s in args.symbol if s not in data]
    if missing:
        print(f"Errore: {', '.join(missing)} non è in questa estrazione. Ci sono: {', '.join(data)}", file=sys.stderr)
        return 1
    data = {s: d for s, d in data.items() if not args.symbol or s in args.symbol}

    if args.rule:
        found = [(s, r, d) for s, d in data.items() for r in d['rules']
                 if args.rule in (r['alpha_id'], short_id(r['alpha_id']), f"{s}-{short_id(r['alpha_id'])}")]
        if not found:
            print(f"Errore: nessuna regola '{args.rule}' in {args.run_id}", file=sys.stderr)
            return 1
        if len(found) > 1:
            print(f"Attenzione: '{args.rule}' è su {len(found)} titoli. Per una sola: --rule {found[0][0]}-{args.rule}")
        print('\n'.join(detail_text(s, r, d, style) for s, r, d in found))
        return 0
    if args.sort.startswith('solid') and not any(d['trades'] for d in data.values()):
        args.sort = 'wf'
        print("Nota: senza trades.csv la solidità non si calcola, ordino per walk-forward. Rilancia l'estrazione.\n")
    print(summary_text(args.run_id, data, style))
    for symbol, d in data.items():
        print(rules_text(symbol, d, args, style))
    print(style.dim('\n● attiva   ✗ scartata   * holdout   Dettaglio di una regola: --rule <titolo>-<id>'))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except BrokenPipeError:                              # per esempio `| head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
