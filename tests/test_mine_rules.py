"""
scripts/mine_rules.py: le funzioni pure (date, controllo delle candele, criteri, argomenti) e la lettura da CSV.
Il mining vero richiede forgedge e qualche minuto: non si prova qui.

Esecuzione, dalla root della repo:
    python -m unittest tests.test_mine_rules -v
"""

import importlib.util
import io
import os
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from signal_desk import data

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    spec = importlib.util.spec_from_file_location('mine_rules', os.path.join(ROOT, 'scripts', 'mine_rules.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mr = load_module()
HOUR = 3_600_000
T0 = 1_700_000_000_000 // HOUR * HOUR


def candles(n, drop=()):
    rows = [{'open_time': T0 + i * HOUR, 'open': 1.0, 'high': 1.1, 'low': 0.9, 'close': 1.0, 'volume': 5.0}
            for i in range(n) if i not in drop]
    return pd.DataFrame(rows)


class DatesAndTimeframes(unittest.TestCase):
    def test_parse_utc_formats(self):
        self.assertEqual(mr.parse_utc('2026-01-01'), pd.Timestamp('2026-01-01'))
        self.assertEqual(mr.parse_utc('2026-01-01 08:30'), pd.Timestamp('2026-01-01 08:30'))
        with self.assertRaises(ValueError):
            mr.parse_utc('01/01/2026')

    def test_timeframe(self):
        self.assertEqual(mr.timeframe_ms('1h'), HOUR)
        self.assertEqual(mr.timeframe_ms('15m'), 900_000)
        with self.assertRaises(ValueError):
            mr.timeframe_ms('1x')
        self.assertEqual(mr.forge_timeframe('1h'), '1H')
        self.assertEqual(mr.forge_timeframe('15m'), '15m')


class CheckCandles(unittest.TestCase):
    def cut_at(self, n_train):
        return pd.Timestamp(T0 + n_train * HOUR, unit='ms')

    def test_ok(self):
        info = mr.check_candles(candles(3000), '1h', self.cut_at(2300), 2000, 500)
        self.assertEqual((info['n_train'], info['n_holdout'], info['missing_bars']), (2300, 700, 0))

    def test_gaps_over_threshold_stop(self):
        with self.assertRaisesRegex(ValueError, 'mancano'):
            mr.check_candles(candles(3000, drop=range(100, 160)), '1h', self.cut_at(2300))

    def test_small_gap_is_reported_not_fatal(self):
        info = mr.check_candles(candles(3000, drop=[500, 501]), '1h', self.cut_at(2300))
        self.assertEqual(info['missing_bars'], 2)

    def test_short_train_or_holdout(self):
        with self.assertRaisesRegex(ValueError, 'prima di'):
            mr.check_candles(candles(3000), '1h', self.cut_at(1000), 2000, 500)
        with self.assertRaisesRegex(ValueError, 'dopo'):
            mr.check_candles(candles(3000), '1h', self.cut_at(2800), 2000, 500)

    def test_gaps_can_be_allowed(self):
        info = mr.check_candles(candles(3000, drop=range(100, 160)), '1h', self.cut_at(2300), max_gap=None)
        self.assertEqual(info['missing_bars'], 60)

    def test_duplicates_and_empty(self):
        dup = pd.concat([candles(3000), candles(3000).iloc[[5]]]).sort_values('open_time').reset_index(drop=True)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            mr.check_candles(dup, '1h', self.cut_at(2300))
        with self.assertRaisesRegex(ValueError, 'nessuna'):
            mr.check_candles(candles(0), '1h', self.cut_at(2300))


class Helpers(unittest.TestCase):
    def test_jaccard_clusters(self):
        a = np.array([1, 1, 1, 1, 0, 0, 0, 0], bool)
        b = np.array([1, 1, 1, 0, 0, 0, 0, 0], bool)      # Jaccard con a = 0.75 -> stesso cluster
        c = np.array([0, 0, 0, 0, 1, 1, 0, 0], bool)      # disgiunta -> nuovo cluster
        out = mr.jaccard_clusters({'a': a, 'b': b, 'c': c}, ['a', 'b', 'c'])
        self.assertEqual(out, {'a': 0, 'b': 0, 'c': 1})

    def test_jaccard_empty_signals(self):
        z = np.zeros(4, bool)
        self.assertEqual(mr.jaccard_clusters({'x': z, 'y': z}, ['x', 'y']), {'x': 0, 'y': 1})

    def test_strip_symbols(self):
        argv = ['--symbol', 'A', '--holdout-start', '2026-01-01', '--symbol=B', '--n-jobs', '2']
        self.assertEqual(mr.strip_symbols(argv), ['--holdout-start', '2026-01-01', '--n-jobs', '2'])


class Selection(unittest.TestCase):
    def row(self, alpha_id, direction='long', n=30, exp=0.01):
        return {'alpha_id': alpha_id, 'direction': direction, 'oos_n': n, 'oos_exp': exp}

    def test_criteria_and_duplicates(self):
        a = np.array([1, 1, 1, 1, 0, 0, 0, 0], bool)
        c = np.array([0, 0, 0, 0, 1, 1, 0, 0], bool)
        rows = [self.row('dup', exp=0.01), self.row('best', exp=0.02), self.row('other', exp=0.005),
                self.row('short', direction='short', exp=0.9), self.row('few', n=19, exp=0.9),
                self.row('loser', exp=-0.01)]
        signals = {'dup': a, 'best': a, 'other': c, 'few': c, 'loser': c}
        self.assertEqual(mr.select_rules(rows, signals), ['best', 'other'])


class HoldoutVeto(unittest.TestCase):
    def test_positiva_e_con_abbastanza_operazioni(self):
        for n, exp, expected in ((10, 0.001, True), (9, 0.5, False), (30, 0.0, False), (30, -0.01, False),
                                 (0, None, False)):
            self.assertEqual(mr.survives_holdout({'ho_one_n': n, 'ho_one_exp': exp}), expected)


class Sources(unittest.TestCase):
    def test_table_name_is_validated(self):
        with mock.patch.dict(os.environ, {'CANDLE_TABLE': 'qhf_db.candle'}):
            self.assertEqual(data.table_name('CANDLE_TABLE', 'candle'), 'qhf_db.candle')
        with mock.patch.dict(os.environ, {'CANDLE_TABLE': 'candle; DROP TABLE x'}):
            with self.assertRaises(ValueError):
                data.table_name('CANDLE_TABLE', 'candle')

    def test_missing_database_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, 'DB_HOST'):
                data.query('SELECT 1')


class Source(unittest.TestCase):
    def choose(self, *argv, **env):
        args = mr.build_parser().parse_args(argv)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mr, 'list_symbols', return_value=['dalla tabella dei simboli']), \
                mock.patch.object(mr, 'candle_symbols', return_value=['dalle candele']):
            mr.choose_source(args)
            return os.environ.get('CANDLE_TABLE'), mr.all_symbols(args)[0]

    def test_la_tabella_indicata_prevale_su_env(self):
        self.assertEqual(self.choose('--candle-table', 'qhf.candle', CANDLE_TABLE='x', SYMBOL_TABLE='y'),
                         ('qhf.candle', 'dalla tabella dei simboli'))
        self.assertEqual(self.choose('--candle-table', 'qhf.candle'), ('qhf.candle', 'dalle candele'))
        self.assertEqual(self.choose(CANDLE_TABLE='x'), ('x', 'dalla tabella dei simboli'))

    def test_tabella_e_csv_si_escludono(self):
        with self.assertRaisesRegex(ValueError, 'non entrambi'):
            self.choose('--candle-table', 'candle', '--csv', 'c.csv')
        with self.assertRaisesRegex(ValueError, 'non valido'):
            self.choose('--candle-table', 'candle; DROP TABLE x')


class KilledWorker(unittest.TestCase):
    def test_il_motivo_si_vede_e_si_prosegue(self):
        codes = [mock.Mock(returncode=c) for c in (-9, 0)]
        with mock.patch.object(mr.subprocess, 'run', side_effect=codes) as run, \
                mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(mr.main(['--csv', 'x.csv', '--symbol', 'AAA', '--symbol', 'BBB']), 1)
        self.assertEqual(run.call_count, 2)
        self.assertIn('AAA: interrotto dal sistema (SIGKILL), quasi sempre per memoria esaurita', err.getvalue())
        self.assertIn('Falliti: AAA\n', err.getvalue())


class CsvReading(unittest.TestCase):
    def test_reads_one_symbol_and_timeframe(self):
        rows = ['symbol;timeframe;open_time;close_time;open;high;low;close;volume;server_time']
        for sym in ('ADAUSDC', 'SOLUSDC'):
            for i in (2, 0, 1):                              # disordinate
                t = T0 + i * HOUR
                rows.append(f'{sym};"1h";{t};{t + HOUR - 1};1.0;1.1;0.9;1.0;5.0;0')
        rows.append(f'ADAUSDC;"4h";{T0};{T0 + 4 * HOUR - 1};1;1;1;1;1;0')
        with tempfile.NamedTemporaryFile('w', suffix='.csv', delete=False) as f:
            f.write('\n'.join(rows) + '\n')
        try:
            df = mr.read_candles_csv(f.name, 'ADAUSDC', '1h')
        finally:
            os.unlink(f.name)
        self.assertEqual(list(df['open_time']), [T0, T0 + HOUR, T0 + 2 * HOUR])
        self.assertEqual(list(df.columns), data.CANDLE_COLUMNS)



class Timeframe(unittest.TestCase):
    def setUp(self):
        n = 72
        self.hours = pd.DataFrame({'open_time': np.arange(n) * 3_600_000, 'open': np.arange(n) + 100.0,
                                   'high': np.arange(n) + 101.0, 'low': np.arange(n) + 99.0,
                                   'close': np.arange(n) + 100.5, 'volume': 2.0})

    def test_candele_composte_dalle_1h(self):
        bars = mr.aggregate(self.hours.drop(index=5), '4h')            # manca un'ora: quella candela si scarta
        self.assertEqual(bars['open_time'].tolist()[:2], [0, 8 * 3_600_000])
        self.assertEqual(bars.iloc[1][['open', 'high', 'low', 'close', 'volume']].tolist(), [108.0, 112.0, 107.0, 111.5, 8.0])

    def test_la_fonte_ha_la_precedenza(self):
        empty, own = self.hours.iloc[:0], self.hours.iloc[:3]
        read = {'1h': self.hours, '4h': own, '6h': empty, '1d': empty}.get
        self.assertIs(mr.read_bars(read, '4h')[0], own)
        self.assertEqual(len(mr.read_bars(read, '6h')[0]), 12)
        self.assertTrue(mr.read_bars(read, '1d')[0].empty)              # le 1d devono esserci
        self.assertIs(mr.read_bars(read, '1h')[0], self.hours)

    def test_valori_ammessi(self):
        for good in ('1h', '4h', '12h', '1d'):
            mr.check_timeframe(good)
        for bad in ('5h', '15m', '2d', 'ora'):
            with self.assertRaises(ValueError):
                mr.check_timeframe(bad)

    @staticmethod
    def arguments(*argv, **forge):
        args = mr.build_parser().parse_args(argv)
        args.forge, args.composition = forge, {}
        return args

    def test_soglie_passate_a_forge(self):
        def configs(*argv, **forge):
            with mock.patch('forgedge.forge') as run:
                mr.run_forge(None, 'AAA', self.arguments(*argv, **forge))
            sent = run.call_args.kwargs
            return sent['event_discovery_config'].gate_params, sent['rule_discovery_config'].criteria, sent['timeframe']
        gate, plain, _ = configs('--min-tpm', '2', '--dispersion-margin', '2')
        self.assertEqual((gate.tpm_mode, gate.min_tpm, gate.dispersion_margin), ('floor', 2.0, 2.0))
        gate, capped, _ = configs('--min-tpm', '2', '--max-tpm', '8')
        self.assertEqual((gate.tpm_mode, gate.min_tpm, gate.tpm_tolerance), ('ranged', 5.0, 3.0))
        self.assertEqual(capped.min_tpm, plain.min_tpm)                         # il tetto non allenta il backtest
        self.assertEqual(configs('--max-tpm', '8', '--rd-min-tpm', '3')[1].min_tpm, 3.0)
        gate, _, timeframe = configs('--timeframe', '4h')
        self.assertEqual((timeframe, gate.min_tpm), ('4H', 6.0))
        with self.assertRaisesRegex(ValueError, 'indicato due volte'):
            mr.density(self.arguments('--rd-min-tpm', '3', rd_min_tpm=2))

    def test_densita(self):
        def density(*argv):
            return mr.density(self.arguments(*argv))
        self.assertEqual(density()[:2], ('floor', 1.0))
        self.assertEqual(density('--timeframe', '4h')[:2], ('floor', None))       # decide il preset
        self.assertEqual(density('--min-tpm', '2', '--max-tpm', '8'), ('ranged', 5.0, 3.0))
        for argv, expected in ((('--max-tpm', '1'), 'più basso'), (('--timeframe', '1h', '--max-tpm', '40'), 'serve anche min_tpm'),
                               (('--tpm-mode', 'ranged', '--max-tpm', '9'), 'solo con tpm_mode floor'),
                               (('--timeframe', '1h', '--tpm-mode', 'ranged'), 'serve min_tpm')):
            with self.assertRaisesRegex(ValueError, expected):
                density(*argv)


if __name__ == '__main__':
    unittest.main()
