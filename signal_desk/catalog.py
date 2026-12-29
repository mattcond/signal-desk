"""
Le strategie attive: tutte e sole quelle nella cartella `strategies/`.

Una strategia sono i tre file che forgedge scrive per ogni regola, rinominati:

    NOME.pkl               l'evento
    NOME.yaml              titolo, ingresso, uscita, fee
    NOME.kpi_recipe.json   i soli indicatori che le servono

Aggiungere i tre file la attiva, toglierli la spegne: niente da allineare con le altre. `scripts.activate` li copia da
un'estrazione e completa lo YAML; i file presi così come sono da forgedge funzionano lo stesso (vedi DEFAULTS).
"""

import glob
import os
import re
import pickle

import yaml

STRATEGIES_DIR = os.environ.get('STRATEGIES_DIR') or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'strategies')
REQUIRED = ('ticker', 'expression', 'direction', 'entry_mode', 'buy_drop_pct', 'buy_delay_bar', 'sell_pct', 'target_h',
            'fee')
# campi che forgedge non scrive: senza walk-forward una strategia cede la precedenza alle altre dello stesso titolo
DEFAULTS = {'buy_price_anchor': 'close', 'walk_forward_expectancy': 0.0, 'forgedge': None, 'extracted_from': None,
            'extracted_as': None}

ALPHA_TIMEFRAME = re.compile(r'^ALPHA-.+?-(\d+[A-Za-z])-')       # ALPHA-SUIUSDC-1D-261226-15293

def names(strategies_dir=STRATEGIES_DIR):
    return sorted(os.path.splitext(os.path.basename(p))[0] for p in glob.glob(os.path.join(strategies_dir, '*.yaml')))


def read_parameters(name, strategies_dir=STRATEGIES_DIR):
    """I parametri di una strategia, senza aprire l'evento. Solleva ValueError se mancano o non sono utilizzabili."""
    with open(os.path.join(strategies_dir, f'{name}.yaml'), encoding='utf-8') as f:
        content = yaml.safe_load(f)
    if not isinstance(content, dict):
        raise ValueError("il file .yaml non contiene i parametri")
    missing = [k for k in REQUIRED if content.get(k) is None]
    if missing:
        raise ValueError(f"nel file .yaml manca {', '.join(missing)}")
    if content['direction'] != 'long':
        raise ValueError(f"è {content['direction']}: si opera solo long")
    extracted = content.get('extracted_as') or content.get('alpha_id')
    bars = ALPHA_TIMEFRAME.match(str(extracted))
    if bars and bars.group(1).lower() != '1d':
        raise ValueError(f"è una regola {bars.group(1).lower()}: il servizio gira una volta al giorno ed esegue solo regole 1d")
    return {**DEFAULTS, **content, 'extracted_as': extracted, 'name': name}


# Versioni di forgedge le cui strategie danno gli stessi segnali con quella installata: si aggiungono solo dopo averlo
# verificato, confrontando KPI Table, segnali e operazioni delle strategie attive.
SAME_SIGNALS = {'0.4.2': ('0.4.1',)}


def read_recipe(path):
    from forgedge.deployment import KpiRecipe
    with open(path, encoding='utf-8') as f:
        recipe = KpiRecipe.from_json(f.read())
    if recipe.unresolved_columns:
        raise ValueError(f"la ricetta non sa calcolare {', '.join(recipe.unresolved_columns)}")
    return recipe


def read_strategy(name, strategies_dir=STRATEGIES_DIR):
    """Una strategia completa: i parametri più `candidate` (l'evento) e `recipe` (gli indicatori)."""
    import forgedge
    strategy = read_parameters(name, strategies_dir)
    here = forgedge.__version__
    if strategy['forgedge'] not in (None, here, *SAME_SIGNALS.get(here, ())):   # l'evento salvato non è garantito
        raise ValueError(f"estratta con forgedge {strategy['forgedge']}, qui c'è {here}")
    path = os.path.join(strategies_dir, name)
    for extension in ('.pkl', '.kpi_recipe.json'):
        if not os.path.exists(path + extension):
            raise ValueError(f"manca {name}{extension}")
    recipe = read_recipe(path + '.kpi_recipe.json')
    with open(path + '.pkl', 'rb') as f:
        candidate = pickle.load(f)
    if candidate.expression != strategy['expression']:
        raise ValueError("il file .pkl è di un'altra regola")
    return {**strategy, 'recipe': recipe, 'candidate': candidate}


def load(strategies_dir=STRATEGIES_DIR):
    """({titolo: [strategie]}, avvisi). Una strategia con un problema si salta, le altre restano."""
    strategies, notes = {}, []
    for name in names(strategies_dir):
        try:
            strategy = read_strategy(name, strategies_dir)
        except Exception as e:
            notes.append(f"Strategia {name} saltata: {e}")
            continue
        strategies.setdefault(strategy['ticker'], []).append(strategy)
    return strategies, notes
