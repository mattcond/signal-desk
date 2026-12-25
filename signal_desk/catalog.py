"""Catalogo delle regole: i manifest scritti dall'estrazione, solo quelle abilitate a mano (`enabled: true`)."""

import glob
import os
import pickle

import pandas as pd
import yaml

RULES_DIR = os.environ.get('RULES_DIR') or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                       'rules')


def load(rules_dir=RULES_DIR):
    """
    Ritorna ({simbolo: [regole]}, avvisi). Una regola è il dizionario del manifest più `candidate` (l'evento),
    `data_first` (ms) e `kpi` (gli indicatori dell'estrazione; None: quelli predefiniti). Un manifest di un'altra versione di forgedge si salta: gli eventi salvati non sono garantiti.
    """
    import forgedge
    rules, notes = {}, []
    for path in sorted(glob.glob(os.path.join(rules_dir, '*', '*', 'manifest.yaml'))):
        with open(path, encoding='utf-8') as f:
            manifest = yaml.safe_load(f)
        enabled = [r for r in manifest['rules'] if r.get('enabled') is True]
        if not enabled:
            continue
        symbol = manifest['symbol']
        if manifest['forgedge'] != forgedge.__version__:
            notes.append(f"{symbol}: regole estratte con forgedge {manifest['forgedge']}, qui c'è "
                         f"{forgedge.__version__}. Saltate")
            continue
        first = int(pd.Timestamp(manifest['data_first']).value // 1_000_000)
        for rule in enabled:
            with open(os.path.join(os.path.dirname(path), f"{rule['alpha_id']}.pkl"), 'rb') as f:
                rules.setdefault(symbol, []).append({**rule, 'data_first': first, 'kpi': manifest.get('kpi'),
                                                     'candidate': pickle.load(f)})
    return rules, notes
