"""
Il profilo del portafoglio di strategie: tutto ciò che c'è in strategies/, rigiocato insieme con il motore del servizio.

    python -m scripts.portfolio                                  # profilo, vantaggio di ogni strategia, composizione
    python -m scripts.portfolio --add ID:SUIUSDC-15293           # queste regole di un'estrazione portano vantaggio?
    python -m scripts.portfolio --add cartella/NOME              # o con i tre file di una regola
    python -m scripts.portfolio --extended                       # anche la spiegazione, strategia per strategia
    python -m scripts.portfolio --without SUI-1                  # come sarebbe senza

Le candele vengono dal database (--env-file .env con uv) o da --csv, come per l'estrazione.

Come leggere i numeri: ogni operazione vale 100, quindi +50% è metà dell'importo di una operazione. La discesa si misura
ogni mattina e comprende le operazioni ancora aperte. Acquisti alle 8, fee comprese, target preso appena toccato. Le operazioni
che scadono si chiudono CLOSE_BEFORE ore prima della mezzanotte (--close-before per provarne altre).
"""

import argparse
import itertools
import math
import os
import pickle
import shutil
import sys

import numpy as np
import pandas as pd

from scripts import activate, simulation
from scripts.report import Style, clip
from signal_desk import catalog, clock, engine
from signal_desk.clock import DAY_MS, day_start, local, run_time_ms
from signal_desk.data import read_candles

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BAR_WIDTH = 28
MIN_GAIN = 0.10              # quanto deve aggiungere una strategia, in totale sul periodo, per portare vantaggio
RATIO_TOLERANCE = 0.01       # totale/discesa è peggiorato solo oltre questa quota
HIGH_CORRELATION = 0.5       # da qui in su due strategie sono quasi la stessa scommessa
MIN_TRADES = 10               # con meno operazioni alpha e beta non dicono nulla
SIGNIFICANT_P = 0.05
PHASE_DAYS = 45              # la fase di mercato si misura nei giorni prima e dopo un'operazione
PHASE_STEP = 0.10            # beta si legge per ogni 10% al mese di movimento del titolo
FLAT = 0.5                   # fase ferma: entro mezzo PHASE_STEP al mese
MIN_DAYS_TOGETHER = 20       # con meno giorni la correlazione non dice nulla
PAIRS_SHOWN = 8
DETAIL_TITLE = 'Vantaggio, strategia per strategia'
VERDICTS = {
    '': 'aggiunge in più di metà degli anni, senza peggiorare totale/discesa',
    'rende poco': 'guadagna poco già da sola',
    'arriva tardi': 'le sue occasioni sono già prese da altre strategie sullo stesso titolo',
    'toglie il posto': 'fa saltare operazioni di altre strategie che valgono quanto le sue, o di più',
    'rischia troppo': 'guadagna, ma la discesa cresce di più',
    'incostante': 'aggiunge nel totale, ma non in più di metà degli anni',
}


# --- strategie e candele ------------------------------------------------------------------------------------------

def candidate(text, rules_dir):
    """Una strategia non attiva: `estrazione:regola` oppure il percorso dei suoi tre file, senza estensione."""
    if ':' in text:
        run_id, rule_id = text.split(':', 1)
        folder, manifest, rule = activate.find(run_id, rule_id, rules_dir)
        recipe, event = (os.path.join(folder, rule['alpha_id'] + e) for e in ('.kpi_recipe.json', '.pkl'))
        with open(event, 'rb') as f:
            return {**activate.parameters(run_id, manifest, rule), 'name': f"+{activate.short_id(manifest['symbol'], rule['alpha_id'])}",
                    'recipe': catalog.read_recipe(recipe), 'candidate': pickle.load(f)}
    folder, name = os.path.split(text)
    for extension in ('.yaml', '.pkl'):
        name = name.removesuffix(extension)
    try:
        strategy = catalog.read_strategy(name, folder or '.')
    except FileNotFoundError:
        raise ValueError(f"'{text}': non è estrazione:titolo-cifre né un file {name}.yaml") from None
    return {**strategy, 'name': f"+{activate.short_id(strategy['ticker'], name) if name.startswith('ALPHA-') else name}"}


class Portfolio:
    """Le strategie preparate e le simulazioni già fatte: cambiarne una rifà solo il suo titolo."""

    def __init__(self, strategies, read, start=None, end=None):
        self.markets = {}
        for symbol in sorted({s['ticker'] for s in strategies}):
            daily, hourly = read(symbol, '1d'), read(symbol, '1h')
            if daily.empty or hourly.empty:
                raise ValueError(f"{symbol}: mancano le candele 1d o 1h")
            self.markets[symbol] = simulation.Market(symbol, daily, hourly)
        self.strategies = {s['name']: simulation.prepare(s, self.markets[s['ticker']]) for s in strategies}
        first = max(int(m.times['1d'][0]) for m in self.markets.values())       # da quando ci sono tutti i titoli
        last = min(int(m.times['1d'][-1]) for m in self.markets.values())
        self.start, self.end = max(first, start or first), min(last, end or last)
        if self.start >= self.end:
            raise ValueError("il periodo scelto non ha candele per tutti i titoli")
        self.runs = np.array([run_time_ms(d) + simulation.RUN_DELAY_MS
                              for d in range(self.start + DAY_MS, day_start(self.end) + 2 * DAY_MS, DAY_MS)])
        self.prices = {s: m.price_at(self.runs) for s, m in self.markets.items()}
        self.cache, self.curves = {}, {}

    def operations(self, names):
        """Le operazioni del portafoglio formato da `names`."""
        out = []
        for symbol, market in self.markets.items():
            own = tuple(sorted(n for n in names if self.strategies[n]['ticker'] == symbol))
            if own and own not in self.cache:
                self.cache[own] = simulation.simulate([self.strategies[n] for n in own], market, self.start, self.end)
            out += self.cache.get(own, [])
        return sorted(out, key=lambda r: r['entry_time'])

    def curve(self, names):
        """La curva del guadagno del portafoglio formato da `names`: la somma di quelle dei suoi titoli."""
        out = np.zeros(len(self.runs))
        for symbol in self.markets:
            own = tuple(sorted(n for n in names if self.strategies[n]['ticker'] == symbol))
            if own:
                if own not in self.curves:
                    self.curves[own] = self.equity(self.operations(own))[0]
                out = out + self.curves[own]
        return out

    def total(self, names):
        return float(self.curve(names)[-1])

    def drawdown(self, names):
        return drawdown(self.curve(names))

    def equity(self, operations):
        """Guadagno accumulato a ogni giro, con le operazioni aperte al prezzo del momento, e quante sono aperte."""
        value, is_open = np.zeros(len(self.runs)), np.zeros(len(self.runs), int)
        for r in operations:
            end = r['exit_time'] or np.inf
            held = (self.runs >= r['entry_time']) & (self.runs < end)
            value[held] += self.prices[r['symbol']][held] / r['entry_price'] - 1 - r['fee']
            value[self.runs >= end] += net(r) or 0.0
            is_open += held
        return value, is_open


def drawdown(value):
    """La massima discesa di una curva dal suo punto più alto, partendo da zero."""
    return float((np.maximum.accumulate(np.maximum(value, 0)) - value).max())


def net(r):
    return None if not r['exit_price'] else r['exit_price'] / r['entry_price'] - 1 - 2 * r['fee']


# --- misure -------------------------------------------------------------------------------------------------------

def period_changes(portfolio, value, form):
    """Guadagno per mese o anno (`form` di strftime), dalla curva giornaliera."""
    keys = np.array([local(int(t)).strftime(form) for t in portfolio.runs])
    last = {k: value[keys == k][-1] for k in dict.fromkeys(keys)}
    changes = np.diff([0.0, *last.values()])
    return dict(zip(last, changes))


def profile(portfolio, names):
    operations = portfolio.operations(names)
    value, is_open = portfolio.equity(operations)
    nets = np.array([net(r) for r in operations if net(r) is not None])
    months = period_changes(portfolio, value, '%Y-%m')
    worst = min(months, key=months.get)
    return {'operations': operations, 'value': value, 'n': len(nets), 'total': float(value[-1]),
            'mean': float(nets.mean()) if len(nets) else None, 'win': float((nets > 0).mean()) if len(nets) else None,
            'worst': float(nets.min()) if len(nets) else None,
            'drawdown': drawdown(value),
            'months': months, 'negative': sum(v < -1e-9 for v in months.values()), 'worst_month': worst,
            'max_open': int(is_open.max()), 'mean_open': float(is_open.mean()),
            'years': period_changes(portfolio, value, '%Y')}


def cascade(names, value):
    """
    Il valore di un gruppo costruito un gradino alla volta: [(strategia, valore dopo averla aggiunta)]. A ogni gradino
    entra quella che lo fa crescere di più, dato chi c'è già: la somma dei gradini è il valore del gruppo intero.
    """
    steps, inside, left = [], [], sorted(names)
    while left:
        best = max(left, key=lambda n: value(inside + [n]))
        inside.append(best)
        left.remove(best)
        steps.append((best, value(inside)))
    return steps


def advantage(portfolio, name, others):
    """
    Aggiungere `name` al portafoglio `others` porta vantaggio? E se no, perché? (vedi VERDICTS)

    "sì" se aggiunge almeno MIN_GAIN, senza peggiorare il rapporto totale/discesa e in più di metà degli anni. Quello che
    fa da sola si divide sempre così: alone = covered + own (le sue operazioni nel portafoglio), e gain = own - displaced.
    """
    before, after = profile(portfolio, others), profile(portfolio, [*others, name])
    alone, by_itself = portfolio.operations([name]), profile(portfolio, [name])
    mine = [r for r in after['operations'] if r['rule_id'] == name]
    out = {'before': before, 'after': after, 'alone': portfolio.total([name]), 'n_alone': len(alone), 'n_own': len(mine),
           'own': float(portfolio.equity(mine)[0][-1]), 'gain': after['total'] - before['total'],
           'years': {y: v - before['years'][y] for y, v in after['years'].items()}, 'taken_by': {},
           'years_alone': by_itself['years']}
    out['covered'], out['displaced'] = out['alone'] - out['own'], out['own'] - out['gain']
    entries = {r['entry_time'] for r in mine}
    rivals = [r for r in after['operations'] if r['symbol'] == portfolio.strategies[name]['ticker'] and r['rule_id'] != name]
    for r in alone:                                      # chi occupava il titolo quando sarebbe entrata
        if r['entry_time'] not in entries:
            for who in {x['rule_id'] for x in rivals if x['entry_time'] <= r['entry_time'] < (x['exit_time'] or np.inf)}:
                out['taken_by'][who] = out['taken_by'].get(who, 0) + 1
    out['good_years'] = sum(v >= 0.005 for v in out['years'].values())
    if out['gain'] < MIN_GAIN:
        out['answer'] = 'no'
        out['why'] = 'rende poco' if out['alone'] < MIN_GAIN else \
            'arriva tardi' if out['covered'] >= out['displaced'] else 'toglie il posto'
    elif others and ratio(after) < ratio(before) * (1 - RATIO_TOLERANCE):
        out['answer'], out['why'] = 'no', 'rischia troppo'
    elif out['good_years'] * 2 <= len(out['years']):
        out['answer'], out['why'] = 'incerto', 'incostante'
    else:
        out['answer'], out['why'] = 'sì', ''
    return out


def p_value(t, freedom):
    """Probabilità di un valore almeno così lontano da zero per caso (t di Student, due code)."""
    angle = np.linspace(0.0, math.atan(abs(t) / math.sqrt(freedom)), 2001)
    density = np.cos(angle) ** (freedom - 1)
    area = float(((density[1:] + density[:-1]) / 2 * np.diff(angle)).sum())
    scale = math.exp(math.lgamma((freedom + 1) / 2) - math.lgamma(freedom / 2)) / math.sqrt(math.pi)
    return min(1.0, max(0.0, 1.0 - 2 * scale * area))


def phases(market, starts, ends):
    """
    La fase del titolo attorno a ogni operazione: quanto si muoveva al mese nei PHASE_DAYS giorni prima e dopo, senza i
    giorni dell'operazione, che altrimenti spiegherebbe sé stessa. NaN se le candele attorno non bastano.
    """
    closed, price = market.times['1d'] + DAY_MS, np.log(market.frames['1d'][0]['close'].to_numpy(dtype=float))

    def at(when):
        return np.searchsorted(closed, when, 'right') - 1

    first, last = at(starts), at(ends)
    before, after = np.maximum(first - PHASE_DAYS, 0), np.minimum(last + PHASE_DAYS, len(price) - 1)
    days = (first - before) + (after - last)
    change = (price[first] - price[before]) + (price[after] - price[last])
    return np.where((first > 0) & (days >= PHASE_DAYS), change / np.maximum(days, 1) * 30, np.nan)


def market_fit(portfolio, name):
    """
    La strategia guadagna a prescindere dal regime di mercato? Regressione Y = alpha + beta * X sulle operazioni della
    strategia presa da sola:

        Y       rendimento netto dell'operazione
        X       fase del titolo in quel periodo (phases)

    alpha è quanto rende un'operazione in una fase ferma, beta quanto rende in più per ogni PHASE_STEP di movimento del
    titolo al mese: vicino a zero la strategia rende allo stesso modo in salita e in discesa. *_p: p-value, con errori HC3
    che reggono le operazioni estreme. `phases`: {fase: (operazioni, rendimento medio)}. None con meno di MIN_TRADES
    operazioni.
    """
    market = portfolio.markets[portfolio.strategies[name]['ticker']]
    done = [r for r in portfolio.operations([name]) if net(r) is not None]
    if not done:
        return None
    y = np.array([net(r) for r in done])
    x = phases(market, np.array([r['entry_time'] for r in done]), np.array([r['exit_time'] for r in done]))
    y, x = y[~np.isnan(x)], x[~np.isnan(x)] / PHASE_STEP
    if len(y) < MIN_TRADES or x.std() < 1e-9:
        return None
    groups = {'in discesa': x < -FLAT, 'ferma': np.abs(x) <= FLAT, 'in salita': x > FLAT}
    design = np.column_stack([np.ones(len(x)), x])
    inverse = np.linalg.inv(design.T @ design)
    coefficients = inverse @ design.T @ y
    residual = y - design @ coefficients
    leverage = ((design @ inverse) * design).sum(axis=1)
    weights = (residual / (1 - leverage).clip(1e-9)) ** 2
    errors = np.sqrt(np.diag(inverse @ (design.T * weights) @ design @ inverse)).clip(1e-12)
    p_values = [p_value(t, len(y) - 2) for t in coefficients / errors]
    return {'phases': {k: (int(m.sum()), float(y[m].mean()) if m.any() else None) for k, m in groups.items()},
            'alpha': float(coefficients[0]), 'alpha_p': p_values[0], 'beta': float(coefficients[1]),
            'beta_p': p_values[1], 'n': len(y),
            'r2': float(1 - (residual ** 2).sum() / ((y - y.mean()) ** 2).sum()) if y.std() > 1e-9 else 0.0}


def ratio(p):
    return p['total'] / p['drawdown'] if p['drawdown'] > 1e-9 else math.inf


def per_year(portfolio, value):
    """Un totale riportato all'anno, senza reinvestire."""
    return value * 365.25 * DAY_MS / (portfolio.end - portfolio.start + DAY_MS)


def worst_weeks(p, portfolio, n=5):
    """Le settimane peggiori: [(lunedì, variazione, {strategia: variazione})]."""
    by_rule = {}
    for r in p['operations']:
        by_rule.setdefault(r['rule_id'], []).append(r)
    curves = {k: portfolio.equity(v)[0] for k, v in by_rule.items()}
    monday = np.array([(day_start(int(t)) // DAY_MS + 3) // 7 for t in portfolio.runs])       # l'epoca è un giovedì
    ends = np.flatnonzero(np.diff(np.append(monday, monday[-1] + 1)))
    total = np.diff(np.append(0.0, p['value'][ends]))
    out = []
    for i in np.argsort(total)[:n]:
        if total[i] >= 0:
            break
        parts = {k: float(c[ends[i]] - (c[ends[i - 1]] if i else 0.0)) for k, c in curves.items()}
        out.append((local(int((monday[ends[i]] * 7 - 3) * DAY_MS)).strftime('%Y-%m-%d'), float(total[i]),
                    {k: v for k, v in sorted(parts.items(), key=lambda kv: kv[1]) if abs(v) > 1e-4}))
    return out


# --- testo --------------------------------------------------------------------------------------------------------

def pct(value, digits=0):
    if value is None:
        return '-'
    return f'{round(value, digits + 2) + 0.0:+.{digits}%}'              # + 0.0: mai "-0%"


def comparison(rows, style, first='portafoglio'):
    """Una riga di misure per portafoglio."""
    wide = max([len(first), *(len(name) for name, _ in rows)]) + 2
    lines = [style.dim(f"{first:<{wide}}{'op.':>5}{'media':>8}{'vinte':>7}{'totale':>8}{'discesa':>9}{'tot/disc':>10}"
                       f"{'mesi neg.':>11}{'aperte max':>12}{'in media':>10}")]
    for name, p in rows:
        ratio = f"{p['total'] / p['drawdown']:.1f}" if p['drawdown'] > 1e-9 else '-'
        win = '-' if p['win'] is None else f"{p['win']:.0%}"
        lines.append(f"{name:<{wide}}{p['n']:>5}{style.signed(p['mean'], 8)}{win:>7}{pct(p['total']):>8}"
                     f"{p['drawdown']:>9.0%}{ratio:>10}{str(p['negative']) + '/' + str(len(p['months'])):>11}"
                     f"{p['max_open']:>12}{p['mean_open']:>10.1f}")
    return lines


def years_lines(rows, style):
    years = list(rows[0][1]['years'])
    wide = max(len(name) for name, _ in rows) + 2
    return [style.dim(f"{'per anno':<{max(wide, 10)}}" + ''.join(f'{y:>9}' for y in years))] + [
        f"{name:<{max(wide, 10)}}" + ''.join(style.signed(p['years'][y], 9, 0) for y in years) for name, p in rows]


def bar(before, after, low, high):
    """Il gradino da `before` ad `after` su una scala da `low` a `high`, in BAR_WIDTH caratteri."""
    scale = BAR_WIDTH / ((high - low) or 1.0)
    a, b = sorted(round((v - low) * scale) for v in (before, after))
    b = max(b, a + 1) if abs(after - before) > 1e-9 else b      # un contributo piccolo resta visibile
    a = min(a, BAR_WIDTH - 1) if b > a else a
    return (' ' * a + ('█' if after >= before else '░') * (min(b, BAR_WIDTH) - a)).ljust(BAR_WIDTH)


def return_lines(portfolio, names, style):
    """
    Da dove viene il rendimento, un titolo alla volta: i titoli non si tolgono operazioni fra loro, le strategie dello
    stesso titolo sì. Per ognuna: quanto farebbe da sola, quanto hanno già preso quelle sopra, quanto porta in più.
    """
    tickers = {}
    for n in names:
        tickers.setdefault(portfolio.strategies[n]['ticker'], []).append(n)
    totals = {t: portfolio.total(own) for t, own in tickers.items()}
    whole, wide = sum(totals.values()), max(map(len, names)) + 4
    rows = {}
    for t, own in tickers.items():
        before = 0.0
        for n, after in cascade(own, portfolio.total):
            rows.setdefault(t, []).append((n, portfolio.total([n]), after - before))
            before = after
    scale = BAR_WIDTH / (max(max(alone, more) for own in rows.values() for _, alone, more in own) or 1.0)
    lines = ['', style.bold(f'Da dove vengono i {pct(whole)} del portafoglio'),
             style.dim('█ guadagno in più   ░ farebbe anche questo, ma lo hanno già preso le strategie sopra'),
             style.dim("L'ordine delle righe è per guadagno. Chi entra, se ne scattano più d'una, lo decide il walk-forward"), '',
             style.dim(f"{'':<{wide}}{'da sola':>9}{'già preso':>12}{'in più':>9}")]
    for t in sorted(rows, key=lambda t: -totals[t]):
        share = f', il {totals[t] / whole:.0%} del totale' if min(totals.values()) >= 0 and whole > 0 else ''
        lines.append(style.bold(f'{t}: {pct(totals[t])}') + share)
        if len(tickers[t]) > 1:                          # come engine.best_signal
            first = sorted(sorted(tickers[t]), key=lambda n: -portfolio.strategies[n]['walk_forward_expectancy'])
            lines.append(style.dim(f"  se scattano insieme passa la prima fra: {' > '.join(first)}"))
        for n, alone, more in rows[t]:
            full = max(0, round(more * scale))
            taken = max(0, round(max(alone, 0.0) * scale) - full)
            gone = round(more, 2) - round(alone, 2)      # sui valori mostrati, così il conto della riga torna
            lines.append(f"{'  ' + n:<{wide}}{pct(alone):>9}{pct(gone) if abs(gone) >= 0.005 else '-':>12}"
                         f"{style.signed(more, 9, 0)}   {'█' * full}{'░' * taken}".rstrip())
        lines.append('')
    return lines[:-1]


def cascade_lines(portfolio, names, style, what):
    """La cascata di tutto il portafoglio, una strategia alla volta: `what` è 'totale' o 'discesa'."""
    value = portfolio.total if what == 'totale' else portfolio.drawdown
    title, legend, good = {
        'totale': ('Come si arriva al totale', '█ lo aumenta   ░ lo riduce', 1),
        'discesa': ('Da dove viene la discesa massima',
                    '█ la aumenta   ░ la riduce, perché non perde insieme alle strategie sopra', -1)}[what]
    steps = cascade(names, value)
    wide = max(len('portafoglio'), *map(len, names)) + 2
    levels = [0.0, *(v for _, v in steps)]
    low, high = min(levels), max(levels)
    lines = ['', style.bold(title), style.dim(legend), '', style.dim(f"{'':<{wide}}{'da sola':>9}{'in più':>9}{what:>10}")]
    before = 0.0
    for n, after in steps:
        change = round(after, 2) - round(before, 2)
        more = pct(change).rjust(9)
        if abs(change) >= 0.005:
            more = style('32' if change * good > 0 else '31', more)
        lines.append(f'{n:<{wide}}{value([n]):>9.0%}{more}{after:>10.0%}   {bar(before, after, low, high)}'.rstrip())
        before = after
    return lines + [f"{'portafoglio':<{wide}}{'':>18}{before:>10.0%}   {bar(0.0, before, low, high)}".rstrip()]


def correlations(portfolio, names):
    """
    Quanto si muovono insieme i guadagni giornalieri di ogni coppia, ogni strategia presa da sola:
    {(a, b): (correlazione, quota di giorni in cui sono aperte insieme, correlazione in quei soli giorni)}. None: non si
    può calcolare, o i giorni insieme sono meno di MIN_DAYS_TOGETHER.
    """
    def pearson(x, y):
        return float(np.corrcoef(x, y)[0, 1]) if x.std() > 1e-12 and y.std() > 1e-12 else None

    gains, is_open = {}, {}
    for n in names:
        value, count = portfolio.equity(portfolio.operations([n]))
        gains[n] = np.diff(np.append(0.0, value))
        is_open[n] = np.append(False, count[:-1] > 0)        # il guadagno di oggi è di chi era aperto da ieri
    out = {}
    for a, b in itertools.combinations(names, 2):
        both = is_open[a] & is_open[b]
        together = pearson(gains[a][both], gains[b][both]) if both.sum() >= MIN_DAYS_TOGETHER else None
        out[a, b] = pearson(gains[a], gains[b]), float(both.mean()), together
    return out


def correlation_lines(portfolio, names, style):
    names = sorted(names, key=lambda n: (portfolio.strategies[n]['ticker'], n))
    found = correlations(portfolio, names)
    wide = max(map(len, names)) + 5

    def cell(v, width=6):
        text = ('-' if v is None else f'{v + 0.0:.2f}').rjust(width)
        return style('31', text) if v is not None and v >= HIGH_CORRELATION else text

    lines = ['', style.bold('Quali strategie si muovono insieme?'),
             style.dim('correlazione fra i guadagni giornalieri: 0 indipendenti, 1 guadagnano e perdono insieme, sotto 0 si '
                       'compensano'), '', ' ' * wide + ''.join(f'{i:>6}' for i in range(1, len(names)))]
    for i, a in enumerate(names):
        lines.append((f'{i + 1:>2} {a:<{wide - 3}}' + ''.join(cell(found[b, a][0]) for b in names[:i])).rstrip())
    tickers = {n: portfolio.strategies[n]['ticker'] for n in names}
    pairs = [(k, v) for k, v in found.items() if tickers[k[0]] != tickers[k[1]] and v[2] is not None]
    pairs.sort(key=lambda kv: -(kv[1][0] or 0.0))
    if pairs:
        label = max(len(f'{a} e {b}') for (a, b), _ in pairs[:PAIRS_SHOWN]) + 2
        lines += ['', 'Su titoli diversi, le coppie più legate',
                  style.dim(f"{'':<{label}}{'sempre':>8}{'aperte insieme':>17}{'in quei giorni':>17}")]
        lines += [f"{f'{a} e {b}':<{label}}{cell(always, 8)}{f'{share:.0%} dei giorni':>17}{cell(together, 17)}"
                  for (a, b), (always, share, together) in pairs[:PAIRS_SHOWN]]
        lines.append(style.dim('"sempre" conta anche i giorni in cui una delle due è ferma, e quindi abbassa il numero. '
                               '"in quei giorni"\ndice cosa succede quando rischi su entrambe'))
    return lines


def ratio_text(p):
    return f'{ratio(p):.1f}' if ratio(p) < math.inf else '-'


def advantage_table(portfolio, names, style, extended=False, explained=()):
    """
    Ogni strategia giudicata come se fosse la nuova, rispetto a tutte le altre. Con `extended` segue, nello stesso ordine,
    la spiegazione di ogni esito, tranne per quelle in `explained`, già spiegate sopra.
    """
    fits = {n: market_fit(portfolio, n) for n in names}
    found = {n: advantage(portfolio, n, [o for o in names if o != n]) for n in names}
    years = list(found[names[0]]['years'])
    wide = max(map(len, names)) + 2
    lines = ['', style.bold('Quali strategie portano vantaggio?'),
             style.dim('ognuna come se fosse la nuova, aggiunta a tutte le altre. Gli anni dicono quanto aggiunge al portafoglio, '
                       'non quanto\nrende: una strategia che guadagna può avere un anno negativo, se prende il posto di altre che '
                       'avrebbero reso di più'),
             style.dim(' ' * (wide + 63) + '  │' + 'aggiunge, per anno'.center(6 * len(years)) + '  │'),
             style.dim(f"{'':<{wide}}{'alpha':>8}{'beta':>8}  {'da sola':>8}{'aggiunge':>10}{'discesa':>13}{'tot/disc':>14}  │"
                       + ''.join(f'{y:>6}' for y in years) + '  │ vantaggio?')]
    order = {'sì': 0, 'incerto': 1, 'no': 2}
    ranked = sorted(found.items(), key=lambda kv: (order[kv[1]['answer']], -kv[1]['gain']))
    for n, a in ranked:
        before, after = a['before'], a['after']
        lines.append(f"{n:<{wide}}{fit_cells(fits[n], style)}  {pct(a['alone']):>8}{style.signed(a['gain'], 10, 0)}"
                     f"{f'{before['drawdown']:.0%} → {after['drawdown']:.0%}':>13}"
                     f"{f'{ratio_text(before)} → {ratio_text(after)}':>14}  │"
                     + ''.join(f'{100 * v:>+6.0f}'.replace('-0', '+0') if abs(v) < 0.005 else f'{100 * v:>+6.0f}'
                               for v in a['years'].values()) + f"  │ {verdict(a, style)}")
    lines.append(style.dim(f'sì: aggiunge almeno {MIN_GAIN:.0%} in totale, in più di metà degli anni, senza peggiorare '
                           'totale/discesa'))
    lines += [style.dim(text) for text in (
        "alpha: quanto rende un'operazione a prescindere dalla fase di mercato. beta: quanto rende in più per ogni "
        f'+{PHASE_STEP:.0%} al mese del titolo',
        '(vicino a 0: stabile in ogni fase; alto: vive dei rialzi). '
        f'*: significativo, p-value sotto {SIGNIFICANT_P}')]
    if not extended:
        reasons = dict.fromkeys(a['why'] for _, a in ranked if a['why'])
        return lines + [style.dim(f'{why}: {VERDICTS[why]}') for why in reasons] \
            + [style.dim(f'"{DETAIL_TITLE}": con --extended')]
    left = [(n, a) for n, a in ranked if n not in explained]
    if left:
        lines += ['', style.bold(DETAIL_TITLE)]
    for n, a in left:
        lines += ['', *advantage_text(portfolio, n, a, style)]
    return lines


def fit_cells(fit, style):
    if fit is None:
        return f"{'-':>7} {'-':>7} "
    star = {k: '*' if fit[k + '_p'] < SIGNIFICANT_P else ' ' for k in ('alpha', 'beta')}
    alpha = f"{pct(fit['alpha'], 1):>7}{star['alpha']}"
    if star['alpha'] == '*':
        alpha = style('32' if fit['alpha'] > 0 else '31', alpha)
    return f"{alpha}{pct(fit['beta'], 1):>7}{star['beta']}"


def verdict(a, style):
    colour = {'sì': '32', 'incerto': '33', 'no': '31'}[a['answer']]
    return style(colour, a['answer']) + (f": {a['why']}" if a['why'] else '')


def market_text(portfolio, name):
    fit = market_fit(portfolio, name)
    if fit is None:
        return []
    parts = ' · '.join(f"{k} {pct(mean, 1)} ({n} op.)" for k, (n, mean) in fit['phases'].items())
    return [f"  mercato    alpha {pct(fit['alpha'], 1)} (p {fit['alpha_p']:.3f}) · beta {pct(fit['beta'], 1)} "
            f"(p {fit['beta_p']:.3f}) · R² {fit['r2']:.2f}",
            f"             con il titolo {parts}"]


def advantage_text(portfolio, name, a, style):
    """Perché una strategia porta vantaggio, o no. `a` è il risultato di advantage."""
    s, before, after = portfolio.strategies[name], a['before'], a['after']
    ticker = s['ticker']
    who = ', '.join(f'{k} {v}' for k, v in sorted(a['taken_by'].items(), key=lambda kv: -kv[1]))
    steps = [(a['alone'], f"da sola, {a['n_alone']} operazioni"),
             (-a['covered'], f'con {ticker} già occupato da altre' + (f' ({who})' if who else '') if a['covered'] > 0
              else 'entrando in giorni diversi da quelli che avrebbe da sola'),
             (-a['displaced'], 'operazioni che toglie alle altre' if a['displaced'] > 0
              else 'operazioni che le altre fanno in più')]
    return [style.bold(f'{name} su {ticker}: porta vantaggio? ') + verdict(a, style),
            style.dim('  ' + s['expression']),
            f"  {VERDICTS[a['why']]}",
            f"  guadagno   {pct(before['total'])} → {pct(after['total'])}  ({pct(a['gain'])}, "
            f"{pct(per_year(portfolio, a['gain']))} all'anno)",
            '  per anno   ' + ' ' * 10 + ''.join(f'{y:>7}' for y in a['years']),
            '    da sola  ' + ' ' * 10 + ''.join(f'{pct(v):>7}' for v in a['years_alone'].values()),
            '    aggiunge ' + ' ' * 10 + ''.join(f'{pct(v):>7}' for v in a['years'].values())
            + f"  (aggiunge in {a['good_years']} su {len(a['years'])})",
            f"  rischio    discesa {before['drawdown']:.0%} → {after['drawdown']:.0%} · totale/discesa "
            f"{ratio_text(before)} → {ratio_text(after)}",
            *market_text(portfolio, name),
            '  da dove viene',
            *(f'    {pct(v):>6}  {text}' for k, (v, text) in enumerate(steps) if k == 0 or abs(v) >= 0.005),
            f"    {pct(a['gain']):>6}  aggiunge, con {a['n_own']} operazioni nel portafoglio"]


def detail_lines(portfolio, names, whole, style, width, extended=False, explained=()):
    """Di cosa è fatto un portafoglio: rischi, vantaggio di ogni strategia, composizione e settimane peggiori."""
    lines = [f"operazione peggiore {pct(whole['worst'], 1)} · mese peggiore {whole['worst_month']} "
             f"({pct(whole['months'][whole['worst_month']])}) · servono fino a {whole['max_open']} importi insieme",
             f"all'anno {pct(per_year(portfolio, whole['total']))}, senza reinvestire"
             + (f": {pct(per_year(portfolio, whole['total']) / whole['max_open'])} del capitale che serve"
                if whole['max_open'] else '')]
    if len(names) > 1:
        lines += advantage_table(portfolio, names, style, extended, explained) \
            + return_lines(portfolio, names, style) + cascade_lines(portfolio, names, style, 'totale') \
            + cascade_lines(portfolio, names, style, 'discesa') \
            + correlation_lines(portfolio, names, style)
    weeks = worst_weeks(whole, portfolio)
    if weeks:
        lines += ['', style.bold('Settimane peggiori')]
        for day, change, parts in weeks:
            lines.append(clip(f"{day}  {pct(change):>6}   " + ', '.join(f'{k} {pct(v)}' for k, v in parts.items()), width))
    return lines


def main_text(portfolio, names, style, width, extended=False):
    whole = profile(portfolio, names)
    return '\n'.join([*comparison([('oggi', whole)], style), '', *years_lines([('totale', whole)], style), '',
                      *detail_lines(portfolio, names, whole, style, width, extended)])


def change_text(portfolio, base, added, removed, style, width, extended=False):
    """
    Prima la risposta per ogni candidata, poi oggi contro: ogni candidata aggiunta da sola, tutte insieme, e senza quelle
    da togliere. In fondo il dettaglio del portafoglio con tutte le modifiche.
    """
    kept = [n for n in base if n not in removed]
    rows = [('oggi', profile(portfolio, base))] if base else []
    if removed:
        rows.append((f"senza {', '.join(removed)}", profile(portfolio, kept)))
    rows += [(f'con {n}', profile(portfolio, kept + [n])) for n in added]
    if len(added) > 1:
        rows.append(('con tutte', profile(portfolio, kept + added)))
    lines = []
    for n in added:
        lines += [*advantage_text(portfolio, n, advantage(portfolio, n, kept), style), '']
    lines += [*comparison(rows, style), '', *years_lines(rows, style)]
    final = kept + added
    if final:
        changes = [f"senza {', '.join(removed)}"] * bool(removed) + [f"con {', '.join(added)}"] * bool(added)
        lines += ['', style.bold(f"Il portafoglio {' e '.join(changes)}"), '',
                  *detail_lines(portfolio, final, profile(portfolio, final), style, width, extended,
                                explained=added if len(added) == 1 else ())]     # con più candidate cambia il confronto
    return '\n'.join(lines)


# --- riga di comando ----------------------------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description="Profilo del portafoglio di strategie in strategies/.")
    p.add_argument('--add', action='append', default=[], metavar='REGOLA',
                   help="confronta aggiungendo una regola: estrazione:titolo-cifre (ID:SUIUSDC-15293), o il percorso dei suoi file (ripetibile)")
    p.add_argument('--without', action='append', default=[], metavar='NOME', help="confronta togliendo una strategia")
    p.add_argument('--extended', action='store_true',
                   help=f'report completo: aggiunge la sezione "{DETAIL_TITLE}", che spiega ogni esito')
    p.add_argument('--start', help="primo giorno, YYYY-MM-DD (predefinito: da quando ci sono candele per tutti i titoli)")
    p.add_argument('--end', help="ultimo giorno, YYYY-MM-DD")
    p.add_argument('--limit', type=int, help="operazioni per titolo (predefinito: MAX_PER_SYMBOL, o 1)")
    p.add_argument('--close-before', type=int, metavar='ORE',
                   help="ore prima della mezzanotte di Roma in cui si chiude un'operazione che scade: 2 = alle 22, -8 = alle 8 del "
                        "giorno dopo (predefinito: CLOSE_BEFORE, o 2)")
    p.add_argument('--csv', help="candele da un CSV invece che dal database")
    p.add_argument('--candle-table', help="tabella delle candele (predefinita: CANDLE_TABLE in .env)")
    p.add_argument('--strategies-dir', default=catalog.STRATEGIES_DIR)
    p.add_argument('--rules-dir', default=os.path.join(ROOT, 'rules'))
    return p


def reader(args):
    if args.csv:
        from scripts.mine_rules import read_candles_csv
        return lambda symbol, timeframe: read_candles_csv(args.csv, symbol, timeframe)
    if args.candle_table:
        os.environ['CANDLE_TABLE'] = args.candle_table
    return read_candles


def to_ms(text):
    from scripts.mine_rules import parse_utc
    return None if text is None else int(parse_utc(text).value // 1_000_000)


def run(args, style, width):
    if args.limit is not None:
        os.environ['MAX_PER_SYMBOL'] = str(args.limit)
    if args.close_before is not None:
        os.environ['CLOSE_BEFORE'] = str(args.close_before)
    limit, before = engine.max_per_symbol(), clock.close_before()
    active, notes = catalog.load(args.strategies_dir)
    active = sorted((s for group in active.values() for s in group), key=lambda s: s['name'])
    base = [s['name'] for s in active]
    unknown = [n for n in args.without if n not in base]
    if unknown:
        raise ValueError(f"{', '.join(unknown)} non è fra le strategie attive: {', '.join(base) or 'nessuna'}")
    extra = [candidate(text, args.rules_dir) for text in args.add]
    for i, s in enumerate(extra):
        if any(all(o[k] == s[k] for k in activate.SAME_RULE) for o in extra[:i]):
            raise ValueError(f"la regola {s['name'][1:]} è indicata due volte")
        if s['name'] in [o['name'] for o in extra[:i]]:      # stesso id in due estrazioni diverse
            s['name'] += f'#{i + 1}'
    added = [s['name'] for s in extra]
    for s in extra:
        same = next((a['name'] for a in active if all(a[k] == s[k] for k in activate.SAME_RULE)), None)
        if same and same not in args.without:
            raise ValueError(f"{s['name'][1:]} è già attiva come {same}")
    if not active and not extra:
        raise ValueError(f"nessuna strategia in {args.strategies_dir}")
    portfolio = Portfolio(active + extra, reader(args), to_ms(args.start), to_ms(args.end))
    first, last = (pd.Timestamp(t, unit='ms').strftime('%d/%m/%Y') for t in (portfolio.start, portfolio.end))
    lines = [style.bold(f'Portafoglio: {len(base)} strategie su '
                        f"{len({s['ticker'] for s in active})} titoli, dal {first} al {last}"),
             f'fino a {limit} operazion{"e" if limit == 1 else "i"} per titolo · 100% = importo di una operazione · scadenze chiuse {clock.close_text(before)}',
             *(f'Attenzione. {n}' for n in notes), '']
    body = change_text(portfolio, base, added, args.without, style, width, args.extended) if added or args.without \
        else main_text(portfolio, base, style, width, args.extended)
    warning = style.dim('\nLe strategie sono state trovate e scelte su questi stessi anni: i totali sono ottimistici. Servono '
                        'a confrontare\nportafogli fra loro, non a prevedere il rendimento.')
    return '\n'.join(lines + [body, warning])


def main(argv=None):
    args = build_parser().parse_args(argv)
    style = Style(sys.stdout.isatty() and 'NO_COLOR' not in os.environ)
    try:
        print(run(args, style, shutil.get_terminal_size((120, 24)).columns))
    except BrokenPipeError:                              # per esempio `| head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except Exception as e:                               # parametri, file o database
        print(f'Errore: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
