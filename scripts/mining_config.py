"""
Parametri dell'estrazione: da riga di comando oppure da un file YAML (`--config`), mai mescolati, così un file
descrive da solo un'intera estrazione. Nel file le chiavi sono le stesse opzioni con `_` al posto di `-`, più:

    symbols   lista dei simboli (senza: tutti)
    kpi       indicatori della KPI Table (signal_desk.data.resolve_kpi)
    forge     soglie dei preset di forgedge (FORGE_KEYS)
"""

from signal_desk.data import resolve_kpi

ALONE_WITH_CONFIG = {'config', 'dry_run'}
INTERNAL = {'config', 'dry_run', 'worker', 'symbol', 'help'}
# soglie di forge_preset; frequenza e colonne hanno già le loro opzioni
FORGE_KEYS = {'max_dispersion', 'dispersion_margin', 'min_episodes', 'event_counting', 'min_lift', 'min_cohens_d',
              'fdr_q', 'oos_max_p', 'horizon_grid', 'rd_min_tpm', 'min_profit_factor', 'min_win_rate',
              'min_pf_score_tpm', 'min_fill_rate_opt'}


def parse(parser, argv):
    """Come parser.parse_args, con il file di --config al posto delle opzioni. Aggiunge `kpi` e `forge`."""
    args = parser.parse_args(argv)
    args.kpi, args.forge = None, {}
    if args.config:
        given = {a.dest for a in parser._actions
                 if any(t == o or t.startswith(o + '=') for t in argv for o in a.option_strings)}
        extra = given - ALONE_WITH_CONFIG
        if extra and not args.worker:
            parser.error(f"--config non si combina con altri parametri ({', '.join(sorted(extra))}): mettili nel file")
        try:
            apply(parser, args, read(args.config))
        except ValueError as e:
            parser.error(f"{args.config}: {e}")
    args.kpi = args.kpi or resolve_kpi()
    return args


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
        elif key not in actions:
            raise ValueError(f"chiave sconosciuta: {key}. Disponibili: "
                             f"{', '.join(['symbols', 'kpi', 'forge', *sorted(actions)])}")
        elif not (args.worker and key == 'run_id'):  # deciso dal processo principale
            setattr(args, key, convert(actions[key], key, value))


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
