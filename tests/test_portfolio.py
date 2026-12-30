"""scripts/simulation.py e scripts/portfolio.py su candele costruite a mano: prezzi piatti a 100 salvo i movimenti scritti."""

import argparse
import csv
import os
import re
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from scripts import activate, portfolio, simulation
from scripts.report import Style
from signal_desk.clock import DAY_MS as DAY, HOUR_MS as HOUR

START = int(pd.Timestamp('2026-01-01').value // 1_000_000)
DAYS = 60


def frame(step, changes=None):
    times = START + np.arange(DAYS * DAY // step) * step
    out = pd.DataFrame({'open_time': times, **{c: 100.0 for c in ('open', 'high', 'low', 'close')}, 'volume': 1.0})
    for when, values in (changes or {}).items():
        for column, value in values.items():
            out.loc[out['open_time'] >= when if column == 'da qui' else out['open_time'] == when,
                    ['open', 'high', 'low', 'close'] if column == 'da qui' else column] = value
    return out


class Recipe:
    """Ricetta finta: la KPI Table è quella delle candele."""

    def rebuild(self, candles):
        return candles


class Fires:
    def __init__(self, *days):
        self.times = [START + d * DAY for d in days]

    def apply(self, table):
        return table['open_time'].isin(self.times).astype(float)


def strategy(name, *days, ticker='AAA', **over):
    return {'name': name, 'ticker': ticker, 'expression': name, 'candidate': Fires(*days), 'recipe': Recipe(),
            'entry_mode': 'market', 'buy_drop_pct': 0.0, 'buy_delay_bar': 1, 'buy_price_anchor': 'close',
            'sell_pct': 0.10, 'target_h': 1, 'fee': 0.0, 'walk_forward_expectancy': 0.01, **over}


def run_at(day):
    """Le 8:05 di Roma del giorno dopo la candela `day`."""
    return START + (day + 1) * DAY + 7 * HOUR + simulation.RUN_DELAY_MS


class Base(unittest.TestCase):
    def build(self, strategies, hourly=None):
        moves = hourly or {}
        read = lambda symbol, timeframe: frame(DAY) if timeframe == '1d' else frame(HOUR, moves.get(symbol))
        return portfolio.Portfolio(strategies, read)


class Simulation(Base):
    def test_target_scadenza_e_limite_per_titolo(self):
        target_hour = START + 4 * DAY
        p = self.build([strategy('A', 2, 3, 10)], {'AAA': {target_hour: {'high': 111.0}}})
        rows = p.operations(['A'])
        self.assertEqual([(r['entry_time'], r['state']) for r in rows],
                         [(run_at(2), 'CHIUSA_TARGET'), (run_at(3), 'CHIUSA_SCADENZA'), (run_at(10), 'CHIUSA_SCADENZA')])
        self.assertAlmostEqual(portfolio.net(rows[0]), 0.10)
        p = self.build([strategy('A', 2, 3, 10)])            # senza target il 3 è ancora occupato
        self.assertEqual([r['entry_time'] for r in p.operations(['A'])], [run_at(2), run_at(10)])
        with mock.patch.dict(os.environ, {'MAX_PER_SYMBOL': '2'}):
            self.assertEqual(len(self.build([strategy('A', 2, 3, 10)]).operations(['A'])), 3)

    def test_precedenza_sullo_stesso_titolo(self):
        p = self.build([strategy('A', 2), strategy('B', 2, 20, walk_forward_expectancy=0.02)])
        self.assertEqual([r['rule_id'] for r in p.operations(['A', 'B'])], ['B', 'B'])
        self.assertEqual([r['rule_id'] for r in p.operations(['A'])], ['A'])

    def test_ora_di_chiusura(self):
        evening = START + 4 * DAY + 21 * HOUR                    # le 22 di Roma dell'ultimo giorno
        for before, end, net in (('2', evening, -0.03), ('4', evening - 2 * HOUR, 0.0), ('-8', run_at(4), -0.05)):
            moves = {'AAA': {evening - HOUR: {'da qui': 97.0}, evening + HOUR: {'da qui': 95.0}}}
            with mock.patch.dict(os.environ, {'CLOSE_BEFORE': before}):
                row, = self.build([strategy('A', 2)], moves).operations(['A'])
            self.assertEqual((row['state'], row['exit_time']), ('CHIUSA_SCADENZA', end))
            self.assertAlmostEqual(portfolio.net(row), net)
        with mock.patch.dict(os.environ, {'CLOSE_BEFORE': '20'}), self.assertRaisesRegex(ValueError, 'da 0 a 14'):
            self.build([strategy('A', 2)]).operations(['A'])

    def test_senza_candele_la_sera_si_chiude_la_mattina_dopo(self):
        hours = frame(HOUR)
        gap = hours[(hours['open_time'] < START + 4 * DAY + 15 * HOUR) | (hours['open_time'] >= START + 5 * DAY)]
        p = portfolio.Portfolio([strategy('A', 2)], lambda s, tf: frame(DAY) if tf == '1d' else gap)
        self.assertEqual([(r['exit_time'], r['exit_price']) for r in p.operations(['A'])], [(run_at(4), 100.0)])

    def test_candele_con_buchi_sono_un_errore(self):
        read = lambda symbol, tf: frame(DAY).drop(index=range(5, 15)) if tf == '1d' else frame(HOUR)
        with self.assertRaisesRegex(ValueError, 'mancano 10 candele 1d'):
            portfolio.Portfolio([strategy('A', 40)], read).operations(['A'])


class Profile(Base):
    def test_discesa_misurata_anche_a_operazione_aperta(self):
        moves = {'AAA': {START + 4 * DAY: {'da qui': 80.0}, START + 5 * DAY: {'da qui': 100.0}}}
        p = self.build([strategy('A', 2, target_h=3)], moves)
        whole = portfolio.profile(p, ['A'])
        self.assertAlmostEqual(whole['total'], 0.0)
        self.assertAlmostEqual(whole['drawdown'], 0.20)
        self.assertEqual((whole['n'], whole['max_open']), (1, 1))

    def test_totale_mesi_e_anni_coincidono(self):
        moves = {'AAA': {START + 4 * DAY: {'high': 111.0}}, 'BBB': {START + 35 * DAY: {'da qui': 95.0}}}
        p = self.build([strategy('A', 2), strategy('B', 2, 33, ticker='BBB')], moves)
        whole = portfolio.profile(p, ['A', 'B'])
        self.assertAlmostEqual(whole['total'], 0.10 - 0.05)
        self.assertAlmostEqual(sum(whole['months'].values()), whole['total'])
        self.assertAlmostEqual(whole['months']['2026-02'], -0.05)
        self.assertEqual((whole['negative'], whole['worst_month'], whole['max_open']), (1, '2026-02', 2))
        (day, change, parts), = portfolio.worst_weeks(whole, p)
        self.assertEqual((day, list(parts)), ('2026-02-02', ['B']))
        self.assertAlmostEqual(change, -0.05)

    def test_cascata(self):
        # A e B sullo stesso titolo: B guadagna di più da sola, ma A copre quasi le stesse occasioni
        up = lambda day: {START + day * DAY: {'high': 111.0}}
        moves = {'AAA': {**up(4), **up(12), **up(22)}, 'BBB': {START + 35 * DAY: {'da qui': 95.0}, **up(9)}}
        p = self.build([strategy('A', 2, 10), strategy('B', 2, 10, 20), strategy('C', 7, 33, ticker='BBB')], moves)
        names = ['A', 'B', 'C']
        steps = portfolio.cascade(names, p.total)
        self.assertEqual([name for name, _ in steps], ['B', 'C', 'A'])
        for (_, after), expected in zip(steps, (0.30, 0.35, 0.35)):
            self.assertAlmostEqual(after, expected)
        self.assertAlmostEqual(p.total(names), portfolio.profile(p, names)['total'])
        self.assertAlmostEqual(p.drawdown(names), portfolio.profile(p, names)['drawdown'])
        text = '\n'.join(portfolio.return_lines(p, names, Style(False)))
        self.assertIn('Da dove vengono i +35% del portafoglio', text)
        self.assertRegex(text, r'AAA: \+30%, il 86% del totale\n  se .* passa la prima fra: A > B\n  B +\+30% +- +\+30% +█{28}\n  A +\+20% +-20% +\+0% +░{19}\n')
        self.assertRegex(text, r'BBB: \+5%, il 14% del totale\n  C +\+5% +- +\+5%')
        text = '\n'.join(portfolio.cascade_lines(p, names, Style(False), 'totale'))
        self.assertRegex(text, r'B +30% +\+30% +30% .*\nC +5% +\+5% +35% .*\nA +20% +\+0% +35%.*\nportafoglio +35%')
        text = '\n'.join(portfolio.cascade_lines(p, names, Style(False), 'discesa'))
        self.assertRegex(text, r'Da dove viene la discesa massima(.*\n)+C +5% +\+5% +5%')

    def test_un_titolo_in_perdita_non_ha_quote(self):
        p = self.build([strategy('A', 2), strategy('B', 2, 33, ticker='BBB')],
                       {'AAA': {START + 4 * DAY: {'high': 111.0}}, 'BBB': {START + 35 * DAY: {'da qui': 95.0}}})
        text = '\n'.join(portfolio.return_lines(p, ['A', 'B'], Style(False)))
        self.assertRegex(text, r'AAA: \+10%\n')
        self.assertRegex(text, r'BBB: -5%\n  B +-5% +- +-5%$')

    def test_barra(self):
        with mock.patch.object(portfolio, 'BAR_WIDTH', 10):
            self.assertEqual([portfolio.bar(a, b, 0.0, 1.0) for a, b in ((0, 0.5), (0.5, 1), (1, 0.7), (1, 1.001), (1, 1))],
                             ['█████     ', '     █████', '       ░░░', '         █', '          '])


class Advantage(Base):
    def judge(self, new, others, moves=None):
        p = self.build([new, *others], moves)
        a = portfolio.advantage(p, new['name'], [o['name'] for o in others])
        self.assertAlmostEqual(a['alone'] - a['covered'] - a['displaced'], a['gain'])       # i conti tornano sempre
        return p, a

    @staticmethod
    def up(*days, level=111.0):
        return {START + d * DAY: {'high': level} for d in days}

    def test_porta_vantaggio(self):
        p, a = self.judge(strategy('N', 2, 10), [strategy('B', 20, ticker='BBB')], {'AAA': self.up(4, 12)})
        self.assertEqual((a['answer'], a['why']), ('sì', ''))
        self.assertAlmostEqual(a['gain'], 0.20)
        self.assertEqual(portfolio.advantage(p, 'N', [])['answer'], 'sì')        # anche da un portafoglio vuoto

    def test_arriva_tardi(self):
        better = strategy('B', 2, 10, walk_forward_expectancy=0.02)
        p, a = self.judge(strategy('N', 2, 10), [better], {'AAA': self.up(4, 12)})
        self.assertEqual((a['answer'], a['why'], a['taken_by'], a['n_own']), ('no', 'arriva tardi', {'B': 2}, 0))
        self.assertAlmostEqual(a['covered'], 0.20)
        text = '\n'.join(portfolio.advantage_text(p, 'N', a, Style(False)))
        self.assertIn('N su AAA: porta vantaggio? no: arriva tardi', text)
        self.assertRegex(text, r'-20%  con AAA già occupato da altre \(B 2\)')
        self.assertRegex(text, r'da sola +\+20%\n +aggiunge +\+0%  \(aggiunge in 0 su 1\)')      # rende, ma non qui

    def test_toglie_il_posto(self):
        # N entra il giorno prima e occupa il titolo quando B avrebbe guadagnato lo stesso
        new = strategy('N', 2, sell_pct=0.5, target_h=5)
        moves = {'AAA': {START + 5 * DAY: {'high': 111.0}, START + 8 * DAY: {'da qui': 112.0}}}
        _, a = self.judge(new, [strategy('B', 3)], moves)
        self.assertEqual((a['answer'], a['why']), ('no', 'toglie il posto'))
        self.assertAlmostEqual(a['displaced'], 0.10)

    def test_rende_poco(self):
        self.assertEqual(self.judge(strategy('N', 2), [strategy('B', 20)])[1]['why'], 'rende poco')

    def test_rischia_troppo(self):
        moves = {'AAA': {START + 4 * DAY: {'da qui': 60.0}, START + 5 * DAY: {'da qui': 100.0}, **self.up(9)},
                 'BBB': self.up(22)}
        _, a = self.judge(strategy('N', 2, target_h=3, sell_pct=0.105), [strategy('B', 20, ticker='BBB')],
                          {**moves, 'AAA': {**moves['AAA'], START + 6 * DAY: {'high': 111.0}}})
        self.assertEqual((a['answer'], a['why']), ('no', 'rischia troppo'))

    def test_incostante(self):
        with mock.patch.object(portfolio, 'period_changes', side_effect=lambda p, v, form: (
                {'2025': 0.0, '2026': float(v[-1])} if form == '%Y' else {'2026-01': float(v[-1])})):
            _, a = self.judge(strategy('N', 2), [strategy('B', 20)], {'AAA': self.up(4)})
        self.assertEqual((a['answer'], a['why']), ('incerto', 'incostante'))

    def test_valore_annuo(self):
        p = self.build([strategy('A', 2)])                                         # 60 giorni
        self.assertAlmostEqual(portfolio.per_year(p, 0.60), 0.01 * 365.25)


class Trades(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.path = folder.name, os.path.join(folder.name, 'trades.csv')
        moves = {START + 4 * DAY: {'high': 111.0}}
        self.read = lambda symbol, timeframe: frame(DAY) if timeframe == '1d' else frame(HOUR, moves)

    def rebuild(self, *strategies, read=None):
        groups = {}
        for s in strategies:
            groups.setdefault(s['ticker'], []).append(s)
        with mock.patch.object(activate.catalog, 'load', return_value=(groups, [])):
            activate.rebuild_trades(self.folder, read or self.read)
        with open(self.path, encoding='utf-8', newline='') as f:
            return [(r['strategy'], r['mode'], r['date'], r['closed'], r['net']) for r in csv.DictReader(f)]

    def test_da_sola_e_nel_portafoglio(self):
        rows = self.rebuild(strategy('A', 2), strategy('B', 2, 20, 58, walk_forward_expectancy=0.02))
        self.assertEqual(rows, [('A', 'sola', '2026-01-04', '2026-01-05', '0.1'),            # nel portafoglio passa B
                                ('B', 'sola', '2026-01-04', '2026-01-05', '0.1'),
                                ('B', 'sola', '2026-01-22', '2026-01-23', '0.0'),
                                ('B', 'sola', '2026-03-01', '', ''),                          # ancora aperta
                                ('B', 'portafoglio', '2026-01-04', '2026-01-05', '0.1'),
                                ('B', 'portafoglio', '2026-01-22', '2026-01-23', '0.0'),
                                ('B', 'portafoglio', '2026-03-01', '', '')])
        with mock.patch.dict(os.environ, {'CLOSE_BEFORE': '-8'}):
            last = self.rebuild(strategy('B', 57))[0]                    # scade dove finiscono le candele: niente prezzo
        self.assertEqual((last[2], last[4]), ('2026-02-28', ''))

    def test_segue_la_cartella(self):
        self.rebuild(strategy('A', 2), strategy('B', 10, ticker='BBB'))
        self.assertEqual(activate.trades_note(self.folder, ['A', 'B']), [])
        self.assertIn('manca C; non è più attiva B', activate.trades_note(self.folder, ['A', 'C'])[0])
        self.assertEqual({r[0] for r in self.rebuild(strategy('A', 2))}, {'A'})
        self.assertEqual(self.rebuild(), [])
        os.remove(self.path)
        self.assertEqual(activate.trades_note(self.folder, ['A']), [])                       # chi non lo usa non vede avvisi

    def test_un_errore_lascia_il_file_di_prima(self):
        before = self.rebuild(strategy('A', 2))
        with self.assertRaisesRegex(ValueError, 'mancano le candele'):
            self.rebuild(strategy('A', 2), read=lambda symbol, timeframe: frame(DAY).iloc[:0])
        with open(self.path, encoding='utf-8') as f:
            self.assertEqual(len(f.readlines()), len(before) + 1)
        self.assertEqual(os.listdir(self.folder), ['trades.csv'])


class MarketFit(Base):
    """AAA sale per metà del periodo e scende per l'altra metà; ogni operazione dura un giorno."""

    def setUp(self):
        step = mock.patch.object(portfolio, 'PHASE_DAYS', 5)
        step.start()
        self.addCleanup(step.stop)

    def fit(self, days, path, **over):
        level, hourly, daily = 100.0, {}, frame(DAY)
        for i, change in enumerate(path):
            level *= 1 + change
            hourly[START + i * DAY + 12 * HOUR] = {'da qui': level}
            daily.loc[i, ['open', 'high', 'low', 'close']] = level
        read = lambda symbol, timeframe: daily if timeframe == '1d' else frame(HOUR, hourly)
        p = portfolio.Portfolio([strategy('A', *days, **{'target_h': 0, 'sell_pct': 9.0, **over})], read)
        return portfolio.market_fit(p, 'A'), p

    def test_chi_segue_il_titolo_dipende_dalla_fase(self):
        fit, _ = self.fit(range(2, 55), [0.01] * 30 + [-0.01] * 30)
        self.assertAlmostEqual(fit['alpha'], 0.0, delta=0.001)
        self.assertAlmostEqual(fit['beta'], 0.1 / 30, delta=0.0005)       # 10% al mese è un terzo di punto al giorno
        self.assertLess(fit['beta_p'], 0.001)
        self.assertAlmostEqual(fit['phases']['in salita'][1], 0.01, delta=0.001)
        self.assertAlmostEqual(fit['phases']['in discesa'][1], -0.01, delta=0.001)

    def test_chi_guadagna_in_ogni_fase_ha_alpha_e_non_beta(self):
        path = [0.01, 0.01, 0.01, -0.01] * 7 + [0.0, 0.0] + [-0.02, -0.02, 0.01, -0.01] * 7      # compra prima dei +1%
        fit, p = self.fit([i - 1 for i, change in enumerate(path) if change > 0 and 2 < i < 55], path)
        self.assertAlmostEqual(fit['alpha'], 0.01, places=4)
        self.assertAlmostEqual(fit['beta'], 0.0, places=4)
        self.assertLess(fit['alpha_p'], 0.001)
        text = '\n'.join(portfolio.advantage_table(p, ['A'], Style(False), extended=True))
        self.assertRegex(text, r'\nA +\+1\.0%\* +\+0\.0% ')
        self.assertRegex(text, r'con il titolo in discesa \+1\.0% \(\d+ op\.\)')

    def test_p_value(self):                                                  # dalle tavole della t di Student
        for t, freedom, expected in ((2.228, 10, 0.05), (-2.228, 10, 0.05), (2.750, 30, 0.01), (2.000, 60, 0.05), (0, 9, 1)):
            self.assertAlmostEqual(portfolio.p_value(t, freedom), expected, places=4)

    def test_poche_operazioni(self):
        fit, p = self.fit([3, 9], [0.01] * DAYS)
        self.assertIsNone(fit)
        self.assertRegex('\n'.join(portfolio.advantage_table(p, ['A'], Style(False))), r'\nA +- +- ')


class Correlation(Base):
    def setUp(self):
        # AAA e BBB fanno lo stesso percorso, CCC quello opposto
        path = [0, 3, -2, 4, 1, -3, 5, 0, 2, -4] * 5
        def moves(sign):
            return {START + (3 + i) * DAY: {'da qui': 100.0 + sign * v} for i, v in enumerate(path)}
        self.hourly = {'AAA': moves(1), 'BBB': moves(1), 'CCC': moves(-1)}

    def open_long(self, name, day, ticker, days=30):
        return strategy(name, day, ticker=ticker, target_h=days, sell_pct=9.0)

    def test_stesso_percorso_opposto_e_mai_insieme(self):
        p = self.build([self.open_long('A', 2, 'AAA'), self.open_long('B', 2, 'BBB'), self.open_long('C', 2, 'CCC'),
                        self.open_long('D', 40, 'BBB', days=5), strategy('E', ticker='CCC')], self.hourly)
        found = portfolio.correlations(p, ['A', 'B', 'C', 'D', 'E'])
        for pair, expected in ((('A', 'B'), 1.0), (('A', 'C'), -1.0)):
            always, share, together = found[pair]
            self.assertAlmostEqual(always, expected, places=1)
            self.assertAlmostEqual(together, expected, places=1)
            self.assertAlmostEqual(share, 31 / 60, delta=0.03)
        self.assertEqual(found['A', 'D'][1:], (0.0, None))                 # mai aperte insieme
        self.assertEqual(found['A', 'E'], (None, 0.0, None))               # E non ha mai operato

    def test_ferma_quasi_sempre_nasconde_il_legame(self):
        p = self.build([self.open_long('A', 2, 'AAA', days=45), self.open_long('B', 2, 'BBB', days=21)], self.hourly)
        always, _, together = portfolio.correlations(p, ['A', 'B'])['A', 'B']
        self.assertLess(always, together - 0.1)

    def test_testo(self):
        p = self.build([self.open_long('A', 2, 'AAA'), self.open_long('B', 2, 'BBB'), self.open_long('Z', 2, 'AAA')],
                       self.hourly)
        text = '\n'.join(portfolio.correlation_lines(p, ['A', 'B', 'Z'], Style(False)))
        self.assertRegex(text, r' 1 A\n 2 Z +1\.00\n 3 B +1\.00 +1\.00\n')      # prima le strategie dello stesso titolo
        self.assertRegex(text, r'A e B +1\.00 +5\d% dei giorni +1\.00')
        self.assertNotIn('A e Z', text)


class Text(Base):
    def test_profilo_e_confronto(self):
        p = self.build([strategy('A', 2, 10), strategy('B', 3, ticker='BBB'), strategy('+N', 30)])
        text = portfolio.main_text(p, ['A', 'B'], Style(False), 120)
        self.assertNotIn(': porta vantaggio?', text)
        self.assertIn('rende poco: guadagna poco già da sola', text)                 # gli esiti restano comprensibili
        self.assertIn('con --extended', text)
        text = portfolio.main_text(p, ['A', 'B'], Style(False), 120, extended=True)
        self.assertIn('\nVantaggio, strategia per strategia\n', text)
        for expected in ('Da dove vengono i', 'Come si arriva al totale', 'Quali strategie si muovono insieme?',
                         'Quali strategie portano vantaggio?', 'senza reinvestire', 'servono fino a 2 importi'):
            self.assertIn(expected, text)
        rows, blocks = (re.findall(pattern, text, re.M) for pattern in (r'^(\w) .*│ (?:sì|no|incerto)', r'^(\w) su \w+: porta'))
        self.assertEqual((sorted(rows), rows), (['A', 'B'], blocks))                 # spiegate tutte, nello stesso ordine
        text = portfolio.change_text(p, ['A', 'B'], ['+N'], ['B'], Style(False), 120, extended=True)
        self.assertEqual(text.count('+N su AAA: porta vantaggio?'), 1)               # già spiegata in cima
        short = portfolio.change_text(p, ['A', 'B'], ['+N'], ['B'], Style(False), 120)
        self.assertEqual(short.count(': porta vantaggio?'), 1)                       # la candidata si spiega sempre
        self.assertRegex(text, r'oggi +3 .*\nsenza B +2 .*\ncon \+N +3 ')
        self.assertTrue(text.startswith('+N su AAA: porta vantaggio? no: rende poco'))
        detail = text[text.index('Il portafoglio senza B e con +N'):]
        self.assertIn('Da dove viene la discesa massima', detail)
        self.assertNotRegex(detail, r'\nB ')
        only = portfolio.change_text(p, ['A'], [], ['A'], Style(False), 120)       # non resta nulla da dettagliare
        self.assertNotIn('Il portafoglio senza', only)

    def test_candidate_con_lo_stesso_id(self):
        def names(*found):
            args = argparse.Namespace(strategies_dir='x', rules_dir='x', csv=None, candle_table=None, start=None, end=None,
                                      limit=None, close_before=None, extended=False, add=['x'] * len(found), without=[])
            with mock.patch.object(portfolio.catalog, 'load', return_value=({}, [])), \
                    mock.patch.object(portfolio, 'reader', return_value=lambda s, tf: frame(DAY if tf == '1d' else HOUR)), \
                    mock.patch.object(portfolio, 'candidate', side_effect=found):
                return re.findall(r'^con (\S+) ', portfolio.run(args, Style(False), 120), re.M)[:3]      # la prima tabella
        self.assertEqual(names(strategy('+AAA-7', 5), strategy('+BBB-7', 5, ticker='BBB')), ['+AAA-7', '+BBB-7', 'tutte'])
        self.assertEqual(names(strategy('+AAA-7', 5, expression='x'), strategy('+AAA-7', 9)), ['+AAA-7', '+AAA-7#2', 'tutte'])
        with self.assertRaisesRegex(ValueError, 'AAA-7 è indicata due volte'):
            names(strategy('+AAA-7', 5), strategy('+AAA-7', 5))

    def test_errori(self):
        def call(**over):
            args = {'strategies_dir': 'x', 'rules_dir': 'x', 'csv': None, 'candle_table': None, 'start': None, 'end': None,
                    'limit': None, 'close_before': None, 'extended': False, 'add': [], 'without': [], **over}
            with mock.patch.object(portfolio.catalog, 'load', return_value=({'AAA': [strategy('A', 2)]}, [])), \
                    mock.patch.object(portfolio, 'reader', return_value=lambda s, tf: frame(DAY if tf == '1d' else HOUR)), \
                    mock.patch.object(portfolio, 'candidate', return_value=strategy('+N', 5, expression='A')):
                return portfolio.run(argparse.Namespace(**args), Style(False), 120)
        self.assertIn('1 strategie su 1 titoli', call())
        for over, expected in (({'without': ['Z']}, 'Z non è fra le strategie attive: A'),
                               ({'add': ['r:1']}, 'N è già attiva come A'),
                               ({'start': '2030-01-01'}, 'non ha candele')):
            with self.assertRaisesRegex(ValueError, expected):
                call(**over)


if __name__ == '__main__':
    unittest.main()
