"""
scripts/mine_rules.py: le funzioni pure (date, controllo delle candele, YAML, cluster, argomenti) e la lettura da CSV.
Il mining vero richiede forgedge e molti minuti: non si prova qui (vedi la descrizione della PR).

Esecuzione, dalla root della repo:
    python -m unittest tests.test_mine_rules -v
"""

import importlib.util
import os
import tempfile
import unittest
from types import SimpleNamespace

import numpy as np
import pandas as pd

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
        info = mr.check_candles(candles(3000), '1h', self.cut_at(2300))
        self.assertEqual((info['n_train'], info['n_holdout'], info['missing_bars']), (2300, 700, 0))

    def test_gaps_over_threshold_stop(self):
        with self.assertRaisesRegex(ValueError, 'mancano'):
            mr.check_candles(candles(3000, drop=range(100, 160)), '1h', self.cut_at(2300))

    def test_small_gap_is_reported_not_fatal(self):
        info = mr.check_candles(candles(3000, drop=[500, 501]), '1h', self.cut_at(2300))
        self.assertEqual(info['missing_bars'], 2)

    def test_short_train_or_holdout(self):
        with self.assertRaisesRegex(ValueError, 'prima di'):
            mr.check_candles(candles(3000), '1h', self.cut_at(1000))
        with self.assertRaisesRegex(ValueError, 'dopo'):
            mr.check_candles(candles(3000), '1h', self.cut_at(2800))

    def test_duplicates_and_empty(self):
        dup = pd.concat([candles(3000), candles(3000).iloc[[5]]]).sort_values('open_time').reset_index(drop=True)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            mr.check_candles(dup, '1h', self.cut_at(2300))
        with self.assertRaisesRegex(ValueError, 'nessuna'):
            mr.check_candles(candles(0), '1h', self.cut_at(2300))


class Helpers(unittest.TestCase):
    def test_read_yaml_flat(self):
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            f.write("expression: a > 1 AND b < 2\ndirection: long\ntarget_h: 24\n")
        try:
            self.assertEqual(mr.read_yaml_flat(f.name),
                             {'expression': 'a > 1 AND b < 2', 'direction': 'long', 'target_h': '24'})
        finally:
            os.unlink(f.name)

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


class Duplicates(unittest.TestCase):
    def registry(self, skipped):
        return SimpleNamespace(matrices=SimpleNamespace(skipped=skipped))

    def test_skipped_correlations_stop_the_run(self):
        with self.assertRaisesRegex(RuntimeError, 'max-correlation-pool'):
            mr.check_registry(self.registry(True), 500)

    def test_computed_or_empty_registry_is_fine(self):
        mr.check_registry(self.registry(False), 500)
        mr.check_registry(None, 500)

    def test_defaults_discard_duplicates(self):
        args = mr.build_parser().parse_args(['--holdout-start', '2026-01-01'])
        self.assertFalse(args.keep_duplicates)
        self.assertEqual((args.overlap_threshold, args.max_correlation_pool), (0.70, 5000))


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
        self.assertEqual(list(df.columns), mr.CANDLE_COLUMNS)


if __name__ == '__main__':
    unittest.main()
