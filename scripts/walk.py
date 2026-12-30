"""
Mining a passi (mine_rules --walk-steps N): la stessa estrazione rifatta con l'holdout anticipato di --walk-months mesi alla
volta, per vedere quali regole vengono estratte a ogni passo e non solo all'ultimo.

L'ultimo passo è l'estrazione normale, con il suo catalogo. I precedenti stanno in <reports>/<run>/<simbolo>/walk/<data>/ e
non finiscono nel catalogo. walk.csv, accanto a rules.csv, dice per ogni regola dell'ultimo passo dove c'era già:

    uguale   una regola promossa con le stesse condizioni, anche con soglie diverse
    simile   una regola promossa che scatta in almeno SIMILAR dei suoi stessi giorni, contati prima dell'holdout di quel passo
    saltato  quel passo non è riuscito (poca storia, configurazione troppo stringente): il motivo è in skipped.txt

Che una regola torni a ogni passo dice che è stabile, non che guadagnerà.
"""

import csv
import itertools
import json
import os
import re
from collections import Counter

SIMILAR = 0.8
WALK_FILE = 'walk.csv'
SKIPPED_FILE = 'skipped.txt'
SYMBOLS = {'uguale': '■', 'simile': '◧', '': '·', 'saltato': '–'}
LEGEND = "passi, dal più vecchio: ■ uguale  ◧ simile  · non c'era  – saltato"
DATE = re.compile(r'^\d{4}-\d\d-\d\d$')
CONDITION = re.compile(r'^(.*?) (>|<|crosses_above|crosses_below) -?[\d.e+-]+$')


def cuts(holdout_start, steps, months):
    """Le date di inizio holdout, dalla più vecchia a `holdout_start`: 'YYYY-MM-DD'."""
    import pandas as pd
    last = pd.Timestamp(holdout_start)
    return [str((last - pd.DateOffset(months=months * k)).date()) for k in range(steps - 1, -1, -1)]


def step_dir(report_dir, cut):
    return os.path.join(report_dir, 'walk', cut)


def conditions(expression):
    """Le condizioni di una regola senza le soglie: {'close_rsi_14 >', ...}."""
    found = [CONDITION.match(part) for part in expression.split(' AND ')]
    return frozenset(f'{m.group(1)} {m.group(2)}' if m else part for m, part in zip(found, expression.split(' AND ')))


def overlap(a, b):
    return len(a & b) / len(a | b) if a or b else 0.0


def read_step(folder):
    """(regole, {alpha_id: giorni in cui scatta}) di un passo; None se non è stato estratto."""
    path = os.path.join(folder, 'signals.json')
    if not os.path.exists(path):
        return None
    with open(path, encoding='utf-8') as f:
        signals = {k: set(days) for k, days in json.load(f).items()}
    rules = []
    if signals:                                          # senza regole rules.csv è vuoto
        with open(os.path.join(folder, 'rules.csv'), encoding='utf-8', newline='') as f:
            rules = list(csv.DictReader(f))
    return rules, signals


def skip(folder, reason):
    """Segna che il passo in `folder` non è riuscito e perché. Toglie i segnali di un'esecuzione precedente con lo stesso id."""
    os.makedirs(folder, exist_ok=True)
    if os.path.exists(os.path.join(folder, 'signals.json')):
        os.remove(os.path.join(folder, 'signals.json'))
    with open(os.path.join(folder, SKIPPED_FILE), 'w', encoding='utf-8') as f:
        f.write(' '.join(str(reason).split()) + '\n')


def skipped_reason(report_dir, cut):
    path = os.path.join(step_dir(report_dir, cut), SKIPPED_FILE)
    if not os.path.exists(path):
        return 'motivo non registrato'
    with open(path, encoding='utf-8') as f:
        return f.read().strip()


def outcomes(row):
    """{data: esito} di una riga di walk.csv, dal passo più vecchio. I file più vecchi non hanno le colonne dei passi saltati."""
    return {k: v or '' for k, v in sorted(row.items()) if DATE.match(k)}


def symbols(row):
    """Un simbolo per passo, dal più vecchio; l'ultimo è l'estrazione da cui si parte: '–·◧■'."""
    return ''.join(SYMBOLS[v] for v in outcomes(row).values()) + SYMBOLS['uguale']


def track(report_dir, earlier):
    """
    Confronta l'ultimo passo, in `report_dir`, con quelli delle date `earlier` e scrive walk.csv. Restituisce le righe: una
    per regola, con in quanti passi c'era, da quanti di fila arriva fino all'ultimo, e per ogni data uguale, simile, niente o
    saltato. Un passo saltato non aggiunge e non interrompe la fila.
    """
    rules, signals = read_step(report_dir)
    steps = {cut: read_step(step_dir(report_dir, cut)) for cut in earlier}
    rows = []
    for rule in rules:
        mine, days, found = conditions(rule['expression']), signals[rule['alpha_id']], {}
        for cut, step in steps.items():
            if step is None:
                found[cut] = 'saltato'
                continue
            others, theirs = step
            before = {d for d in days if d < cut}
            if any(conditions(o['expression']) == mine for o in others):
                found[cut] = 'uguale'
            elif any(overlap(before, {d for d in theirs[o['alpha_id']] if d < cut}) >= SIMILAR for o in others):
                found[cut] = 'simile'
            else:
                found[cut] = ''
        compared = [v for _, v in sorted(found.items(), reverse=True) if v != 'saltato']
        rows.append({'alpha_id': rule['alpha_id'], 'found': 1 + sum(map(bool, compared)), 'steps': 1 + len(found),
                     'streak': 1 + len(list(itertools.takewhile(bool, compared))), **found})
    with open(os.path.join(report_dir, WALK_FILE), 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, ['alpha_id', 'found', 'steps', 'streak', *steps])
        writer.writeheader()
        writer.writerows(rows)
    return rows


def summary(symbol, rows):
    if not rows:
        return f'{symbol}: nessuna regola da seguire nei passi precedenti'
    counts = Counter((-r['found'], -r['streak'], symbols(r)) for r in rows)
    return f"{symbol}: {len(rows)} regole su {rows[0]['steps']} passi: " \
           + ', '.join(f'{n} {marks}' for (_, _, marks), n in sorted(counts.items())) + f'\n  {LEGEND}'
