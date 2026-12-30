"""
Parametri dell'estrazione: da riga di comando oppure da un file YAML (`--config`), mai mescolati, così un file
descrive da solo un'intera estrazione. Nel file le chiavi sono le stesse opzioni con `_` al posto di `-`, più:

    symbols   lista dei simboli (senza: tutti)
    kpi       indicatori della KPI Table (signal_desk.data.resolve_kpi)
    forge     soglie dei preset di forgedge (FORGE_KEYS)
    composition  quali gradi si combinano e quante combinazioni si provano (GradePairingConfig di forgedge)
"""

import itertools
import os
import re
import shutil
import time

from signal_desk.clock import local, now_ms
from signal_desk.data import resolve_kpi

DEFAULT_CONFIG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config', 'mining.yaml')
RUN_CONFIG = 'mining.yaml'                           # in <rules-dir>/<run-id>/
BACKUP_DIR = 'backup'                                # accanto al file di configurazione
BACKUP_NAME = re.compile(r'(?P<stem>.+)_(?P<when>\d{8}-\d{6})(?P<extension>\.ya?ml)')

ALONE_WITH_CONFIG = {'config', 'dry_run', 'list_kpi', 'suggest_config', 'backup_config', 'restore_config'}
INTERNAL = {'walk_cut', 'config', 'dry_run', 'list_kpi', 'suggest_config', 'backup_config', 'restore_config', 'worker', 'symbol',
            'help'}
# soglie di forge_preset; frequenza e colonne hanno già le loro opzioni
FORGE_KEYS = {'max_dispersion', 'dispersion_margin', 'min_episodes', 'event_counting', 'min_lift', 'min_cohens_d',
              'fdr_q', 'oos_max_p', 'horizon_grid', 'rd_min_tpm', 'min_profit_factor', 'min_win_rate',
              'min_pf_score_tpm', 'min_fill_rate_opt'}


def parse(parser, argv):
    """Come parser.parse_args, con il file di --config al posto delle opzioni. Aggiunge `kpi`, `forge` e `composition`."""
    args = parser.parse_args(argv)
    args.kpi, args.forge, args.composition = None, {}, {}
    copying = args.backup_config or args.restore_config is not None
    if args.config or copying:
        given = {a.dest for a in parser._actions
                 if any(t == o or t.startswith(o + '=') for t in argv for o in a.option_strings)}
        if copying and given - {'config', 'backup_config', 'restore_config'}:
            parser.error("--backup-config e --restore-config si combinano solo con --config")
        extra = given - ALONE_WITH_CONFIG
        if extra and not args.worker:
            parser.error(f"--config non si combina con altri parametri ({', '.join(sorted(extra))}): mettili nel file")
    if copying:
        return args                                  # il file non si legge: può essere proprio quello da sistemare
    if args.config:
        try:
            apply(parser, args, read(args.config))
        except ValueError as e:
            parser.error(f"{args.config}: {e}")
    args.kpi = args.kpi or resolve_kpi()
    return args


# --- la configurazione di un'estrazione, accanto alle sue regole ----------------------------------------------------

def save_run(parser, args, folder):
    """
    Scrive in `folder` la configurazione con cui parte un'estrazione e ne restituisce il percorso: una copia del file di
    --config, commenti compresi, oppure le opzioni della riga di comando nella stessa forma. Se con lo stesso run_id c'è già
    una configurazione diversa non la sostituisce: la nuova diventa mining_2.yaml, mining_3.yaml e così via.
    """
    import yaml
    os.makedirs(folder, exist_ok=True)
    if args.config:
        with open(args.config, 'rb') as f:
            content = f.read()
    else:
        options = {a.dest: getattr(args, a.dest) for a in parser._actions if a.dest not in INTERNAL}
        content = ('# Opzioni della riga di comando con cui è stata lanciata questa estrazione\n' + yaml.safe_dump(
            {'symbols': args.symbol or None, **options}, sort_keys=False, allow_unicode=True)).encode('utf-8')
    stem, ext = os.path.splitext(RUN_CONFIG)
    for n in itertools.count(1):
        path = os.path.join(folder, RUN_CONFIG if n == 1 else f'{stem}_{n}{ext}')
        try:
            with open(path, 'xb') as f:                  # fallisce se esiste, anche con due estrazioni lanciate insieme
                f.write(content)
            return path
        except FileExistsError:
            with open(path, 'rb') as f:
                if f.read() == content:
                    return path


# --- copie del file di configurazione -----------------------------------------------------------------------------

def backups(path):
    """Le copie di `path`, dalla più vecchia alla più recente."""
    folder = os.path.join(os.path.dirname(path), BACKUP_DIR)
    stem = os.path.splitext(os.path.basename(path))[0]
    names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
    return [os.path.join(folder, n) for n in names if (m := BACKUP_NAME.fullmatch(n)) and m['stem'] == stem]


def backup(path):
    """Copia `path` in backup/<nome>_<data-ora di Roma>.yaml e restituisce il percorso della copia."""
    if not os.path.isfile(path):
        raise ValueError(f"{path} non esiste")
    folder = os.path.join(os.path.dirname(path), BACKUP_DIR)
    os.makedirs(folder, exist_ok=True)
    stem, extension = os.path.splitext(os.path.basename(path))
    while True:
        copy = os.path.join(folder, f'{stem}_{local(now_ms()):%Y%m%d-%H%M%S}{extension}')
        if not os.path.exists(copy):
            shutil.copyfile(path, copy)
            return copy
        time.sleep(0.1)                              # due copie nello stesso secondo


def restore(path, name):
    """
    Rimette al suo posto la copia `name` di `path`: il nome del file o solo la sua data-ora. Se il file attuale non è in
    nessuna copia, prima lo salva. Restituisce (copia usata, copia del file attuale o None).
    """
    def content(p):
        with open(p, 'rb') as f:
            return f.read()

    available = backups(path)
    source = next((p for p in available if name in (os.path.basename(p), os.path.splitext(os.path.basename(p))[0],
                                                    BACKUP_NAME.fullmatch(os.path.basename(p))['when'])), None)
    if source is None:
        raise ValueError(f"nessuna copia '{name}' di {os.path.basename(path)}. {listing(path)}")
    saved = None
    if os.path.exists(path) and content(path) not in map(content, available):
        saved = backup(path)
    shutil.copyfile(source, path)
    return source, saved


def listing(path):
    names = [os.path.basename(p) for p in reversed(backups(path))]
    return '\n  '.join(['Copie disponibili, dalla più recente:', *names]) if names else 'Non ci sono copie: --backup-config ne fa una'


# --- lettura del file ---------------------------------------------------------------------------------------------

def read(path):
    import yaml
    try:
        with open(path, encoding='utf-8') as f:
            content = yaml.safe_load(f)
    except OSError as e:
        raise ValueError(f"non leggibile ({e.strerror})") from None
    except yaml.YAMLError as e:
        raise ValueError(f"YAML non valido: {e}") from None
    if content is not None and not isinstance(content, dict):
        raise ValueError("servono coppie chiave: valore")
    return content or {}


def apply(parser, args, config):
    """Copia `config` in `args`. Le chiavi vuote lasciano il valore predefinito, quelle sconosciute sono un errore."""
    actions = {a.dest: a for a in parser._actions if a.dest not in INTERNAL}
    for key, value in config.items():
        if value is None:
            continue
        if key == 'symbols':
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError("symbols deve essere una lista di simboli")
            args.symbol = args.symbol or value       # il processo di un singolo simbolo ha già il suo
        elif key == 'kpi':
            if not isinstance(value, dict):
                raise ValueError("kpi: servono indicators, candle_features o lags")
            args.kpi = resolve_kpi(value)
        elif key == 'forge':
            unknown = set(value) - FORGE_KEYS if isinstance(value, dict) else {value}
            if unknown:
                raise ValueError(f"forge: sconosciuti {', '.join(map(str, unknown))}. "
                                 f"Disponibili: {', '.join(sorted(FORGE_KEYS))}")
            args.forge = {k: tuple(v) if isinstance(v, list) else v for k, v in value.items() if v is not None}
        elif key == 'composition':
            args.composition = composition(value)
        elif key not in actions:
            raise ValueError(f"chiave sconosciuta: {key}. Disponibili: "
                             f"{', '.join(['symbols', 'kpi', 'forge', 'composition', *sorted(actions)])}")
        elif not (args.worker and key == 'run_id'):  # deciso dal processo principale
            setattr(args, key, convert(actions[key], key, value))


def composition(value):
    """Controlla il blocco `composition` e lo prepara per GradePairingConfig."""
    def grades(where, items):
        if not isinstance(items, list) or not set(map(str, items)) <= set('ABCD'):
            raise ValueError(f"composition.{where}: serve una lista di gradi fra A, B, C, D")
        return tuple(items)

    def cap(where, number):
        if type(number) is not int or number < 0:
            raise ValueError(f"composition.{where}: serve un intero da 0 in su")
        return number

    if not isinstance(value, dict):
        raise ValueError("composition: servono coppie chiave: valore")
    out = {}
    for key, v in value.items():
        if v is None:
            continue
        if key == 'adjacency':
            if not isinstance(v, dict):
                raise ValueError("composition.adjacency: serve grado: [gradi]")
            grades(key, list(v))
            out[key] = {g: grades(f'{key}.{g}', partners) for g, partners in v.items()}
        elif key == 'exhaustive_grades':
            out[key] = frozenset(grades(key, v))
        elif key in ('per_stratum_pair_cap', 'per_stratum_triple_cap', 'exhaustive_safety_cap'):
            out[key] = cap(key, v)
        elif key == 'max_constituent_jaccard':
            if type(v) not in (int, float) or not 0 < v <= 1:
                raise ValueError(f"composition.{key}: serve un numero fra 0 e 1")
            out[key] = v
        else:
            raise ValueError(f"composition: chiave sconosciuta: {key}. Per il numero di condizioni usa max_components")
    return out


def convert(action, key, value):
    if action.nargs == 0:                            # opzioni sì/no
        if not isinstance(value, bool):
            raise ValueError(f"{key} deve essere true o false")
        return value
    if key == 'grades' and isinstance(value, list):
        value = ','.join(map(str, value))
    if isinstance(value, (bool, list, dict)):
        raise ValueError(f"{key}: valore non valido")
    try:
        value = action.type(str(value)) if action.type else str(value)
    except ValueError:
        raise ValueError(f"{key}: '{value}' non è un numero valido") from None
    if action.choices and value not in action.choices:
        raise ValueError(f"{key}: '{value}' non valido, scegli fra {', '.join(map(str, action.choices))}")
    return value
