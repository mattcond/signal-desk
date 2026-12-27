"""
Attiva una regola di un'estrazione: ne copia i tre file in strategies/, con il nome scelto.

    python -m scripts.activate                                 # strategie attive
    python -m scripts.activate ID SUIUSDC-15293 --name SUI-3   # titolo e ultime cifre della regola

Le ultime cifre da sole non bastano: la stessa estrazione può averle su più titoli.
Vale dal giro successivo, senza riavvii. Per spegnere una strategia, togliere i suoi tre file da strategies/.
"""

import argparse
import glob
import os
import re
import shutil
import sys

import yaml

from signal_desk import catalog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,49}$')
SAME_RULE = ('ticker', 'expression', 'entry_mode', 'buy_drop_pct', 'sell_pct', 'target_h')


def short_id(ticker, alpha_id):
    """L'id corto di una regola: unico in un'estrazione solo insieme al titolo."""
    return f"{ticker}-{alpha_id.rsplit('-', 1)[-1]}"


def find(run_id, rule_id, rules_dir):
    """(cartella, manifest, regola) nel catalogo dell'estrazione. `rule_id`: id intero, o titolo-ultime cifre."""
    paths = sorted(glob.glob(os.path.join(rules_dir, run_id, '*', 'manifest.yaml')))
    if not paths:
        raise ValueError(f"nessun catalogo per l'estrazione '{run_id}' in {rules_dir}")
    found, digits = [], []
    for path in paths:
        with open(path, encoding='utf-8') as f:
            manifest = yaml.safe_load(f)
        for r in manifest['rules']:
            short = short_id(manifest['symbol'], r['alpha_id'])
            if rule_id in (r['alpha_id'], short):
                found.append((os.path.dirname(path), manifest, r))
            elif rule_id == r['alpha_id'].rsplit('-', 1)[-1]:
                digits.append(short)
    if not found and rule_id.isdigit():
        # anche se nel catalogo è una sola: quella che si cercava può essere stata scartata, e questa è di un altro titolo
        raise ValueError(f"indica anche il titolo, per esempio SUIUSDC-{rule_id}: le ultime cifre possono ripetersi su più "
                         f"titoli. Nel catalogo di {run_id}: {', '.join(digits) or 'nessuna'}")
    if not found:
        raise ValueError(f"la regola '{rule_id}' non è nel catalogo di {run_id}. Se è stata scartata dal filtro "
                         "sull'holdout, rifare l'estrazione con --no-holdout-filter")
    return found[0]


def parameters(run_id, manifest, rule):
    return {'ticker': manifest['symbol'], **{k: rule[k] for k in (
        'expression', 'direction', 'entry_mode', 'buy_drop_pct', 'buy_delay_bar', 'buy_price_anchor', 'sell_pct',
        'target_h', 'fee', 'verdict')}, 'walk_forward_expectancy': rule['walk_forward']['expectancy'],
        'forgedge': manifest['forgedge'], 'extracted_from': run_id, 'extracted_as': rule['alpha_id']}


def duplicate_of(params, strategies_dir):
    """Il nome della strategia attiva con la stessa condizione, lo stesso ingresso e la stessa uscita, se c'è."""
    for name in catalog.names(strategies_dir):
        try:
            other = catalog.read_parameters(name, strategies_dir)
        except ValueError:
            continue
        if all(other[k] == params[k] for k in SAME_RULE):
            return name
    return None


def activate(run_id, rule_id, name, rules_dir, strategies_dir):
    folder, manifest, rule = find(run_id, rule_id, rules_dir)
    name = name or rule['alpha_id']
    if not NAME.match(name):
        raise ValueError(f"nome non valido: '{name}'. Lettere, cifre, - e _")
    if name in catalog.names(strategies_dir):
        raise ValueError(f"esiste già una strategia {name}: scegli un altro nome o togli i suoi file")
    params = parameters(run_id, manifest, rule)
    same = duplicate_of(params, strategies_dir)
    if same:
        raise ValueError(f"questa regola è già attiva come {same}")
    source, target = os.path.join(folder, rule['alpha_id']), os.path.join(strategies_dir, name)
    os.makedirs(strategies_dir, exist_ok=True)
    try:
        for extension in ('.pkl', '.kpi_recipe.json'):
            shutil.copyfile(source + extension, target + extension)
        with open(target + '.yaml', 'w', encoding='utf-8') as f:
            yaml.safe_dump(params, f, sort_keys=False, allow_unicode=True, width=200)
        catalog.read_strategy(name, strategies_dir)      # gli stessi controlli del servizio
    except Exception:
        for extension in ('.yaml', '.pkl', '.kpi_recipe.json'):
            if os.path.exists(target + extension):
                os.remove(target + extension)
        raise
    return name


def listing(strategies_dir):
    wide = max([10, *map(len, catalog.names(strategies_dir))]) + 2
    lines = [f"{'strategia':<{wide}}{'titolo':<12}{'ingresso':<14}{'target':>8}{'giorni':>8}{'walk-fwd':>10}  condizione"]
    strategies, notes = catalog.load(strategies_dir)
    for symbol in sorted(strategies):                    # nell'ordine in cui hanno la precedenza sul titolo
        for s in sorted(strategies[symbol], key=lambda s: -s['walk_forward_expectancy']):
            entry = 'mercato' if s['entry_mode'] == 'market' else f"limite -{s['buy_drop_pct']:.1%}"
            lines.append(f"{s['name']:<{wide}}{symbol:<12}{entry:<14}{s['sell_pct']:>8.1%}{s['target_h'] + 1:>8}"
                         f"{s['walk_forward_expectancy']:>+10.2%}  {s['expression']}")
    if len(lines) == 1:
        lines = [f"Nessuna strategia attiva in {strategies_dir}"]
    return '\n'.join(lines + [f'Attenzione. {n}' for n in notes])


def main(argv=None):
    p = argparse.ArgumentParser(description="Attiva una regola di un'estrazione, copiandola in strategies/.")
    p.add_argument('run_id', nargs='?', help="estrazione; senza: elenco delle strategie attive")
    p.add_argument('rule', nargs='?', help="id della regola, o titolo e ultime cifre: SUIUSDC-15293")
    p.add_argument('--name', help="nome della strategia, per esempio SUI-3 (predefinito: l'id della regola)")
    p.add_argument('--rules-dir', default=os.path.join(ROOT, 'rules'))
    p.add_argument('--strategies-dir', default=catalog.STRATEGIES_DIR)
    args = p.parse_args(argv)
    if args.run_id and not args.rule:
        p.error("indica anche la regola da attivare")
    try:
        if args.run_id:
            print(f"Attivata {activate(args.run_id, args.rule, args.name, args.rules_dir, args.strategies_dir)}\n")
        print(listing(args.strategies_dir))
    except BrokenPipeError:                              # per esempio `| head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (ValueError, OSError) as e:
        print(f"Errore: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
