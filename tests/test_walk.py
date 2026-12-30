"""scripts/walk.py: quali regole tornano a ogni passo, su report scritti a mano."""

import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from scripts import mine_rules, walk


def days(*numbers):
    return [f'2024-{1 + n // 28:02d}-{1 + n % 28:02d}' for n in numbers]


class Cuts(unittest.TestCase):
    def test_a_ritroso_dal_giorno_di_holdout(self):
        self.assertEqual(walk.cuts('2026-01-01', 3, 6), ['2025-01-01', '2025-07-01', '2026-01-01'])
        self.assertEqual(walk.cuts('2026-08-31', 2, 6), ['2026-02-28', '2026-08-31'])


class Track(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def step(self, folder, rules):
        """`rules`: {id: (condizione, giorni)}."""
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'signals.json'), 'w', encoding='utf-8') as f:
            json.dump({k: d for k, (_, d) in rules.items()}, f)
        with open(os.path.join(folder, 'rules.csv'), 'w', encoding='utf-8', newline='') as f:
            if rules:
                csv.writer(f).writerows([('alpha_id', 'expression'), *((k, e) for k, (e, _) in rules.items())])

    def test_uguale_simile_assente(self):
        self.step(self.folder, {'A': ('x > 1.5 AND y < 2', days(1, 5, 9)), 'B': ('z > 3', days(*range(10), 200)),
                                'C': ('w crosses_above 0.5', days(3))})
        self.step(walk.step_dir(self.folder, '2024-02-01'), {'1': ('y < 7 AND x > 1.1', days(2)), '2': ('k > 1', days(*range(9)))})
        self.step(walk.step_dir(self.folder, '2024-03-01'), {'3': ('q > 1', days(*range(10), 90))})
        rows = walk.track(self.folder, ['2024-01-01', '2024-02-01', '2024-03-01'])        # il primo passo non è riuscito
        self.assertEqual([(r['alpha_id'], r['2024-02-01'], r['2024-03-01'], r['found'], r['steps'], r['streak']) for r in rows],
                         [('A', 'uguale', '', 2, 4, 1), ('B', 'simile', 'simile', 3, 4, 3), ('C', '', '', 1, 4, 1)])
        self.assertEqual(walk.summary('AAA', rows), 'AAA: 3 regole su 4 passi: 1 –◧◧■, 1 –■·■, 1 –··■\n  ' + walk.LEGEND)
        with open(os.path.join(self.folder, 'walk.csv'), encoding='utf-8') as f:
            self.assertEqual(f.readline().strip(), 'alpha_id,found,steps,streak,2024-01-01,2024-02-01,2024-03-01')

    def test_un_passo_senza_regole_conta(self):
        self.step(self.folder, {'A': ('x > 1', days(1))})
        self.step(walk.step_dir(self.folder, '2024-02-01'), {})
        self.assertEqual(walk.track(self.folder, ['2024-02-01'])[0]['steps'], 2)

    def test_i_giorni_dopo_il_passo_non_contano(self):
        self.step(self.folder, {'A': ('x > 1', days(1, 2, 60, 61, 62))})
        self.step(walk.step_dir(self.folder, '2024-02-01'), {'1': ('k > 1', days(1, 2, 90, 91))})
        self.assertEqual(walk.track(self.folder, ['2024-02-01'])[0]['2024-02-01'], 'simile')


    def test_un_passo_saltato_non_interrompe_la_fila(self):
        same = {'1': ('x > 2', days(1))}
        self.step(self.folder, {'A': ('x > 1', days(1))})
        self.step(walk.step_dir(self.folder, '2024-01-01'), same)
        self.step(walk.step_dir(self.folder, '2024-02-01'), same)
        walk.skip(walk.step_dir(self.folder, '2024-02-01'), 'solo 3 barre\nprima')         # stesso id, ora non riesce
        row = walk.track(self.folder, ['2024-01-01', '2024-02-01'])[0]
        self.assertEqual((walk.symbols(row), row['found'], row['streak']), ('■–■', 2, 2))
        self.assertEqual(walk.skipped_reason(self.folder, '2024-02-01'), 'solo 3 barre prima')
        self.assertEqual(walk.symbols({'alpha_id': 'A', 'found': 2, '2025-01-01': None}), '·■')      # dal file letto dal report


class Command(unittest.TestCase):
    def calls(self, *argv):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(mine_rules.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run, \
                mock.patch.object(walk, 'track', return_value=[]) as track:
            mine_rules.main(['--symbol', 'AAA', '--run-id', 'r', '--rules-dir', folder, *argv])
        return [c.args[0][c.args[0].index('--walk-cut') + 1] if '--walk-cut' in c.args[0] else 'ultimo'
                for c in run.call_args_list], track.call_count

    def test_un_processo_per_passo(self):
        self.assertEqual(self.calls('--walk-steps', '3', '--walk-months', '3'), (['2025-07-01', '2025-10-01', 'ultimo'], 1))
        self.assertEqual(self.calls(), (['ultimo'], 0))

    def test_il_motivo_di_un_passo_non_riuscito_resta_scritto(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()):
            code = mine_rules.main(['--worker', '--symbol', 'AAA', '--csv', 'manca.csv', '--run-id', 'r', '--rules-dir', folder,
                                    '--reports-dir', folder, '--walk-cut', '2025-01-01'])
            self.assertEqual(code, 1)
            self.assertIn('manca.csv', walk.skipped_reason(os.path.join(folder, 'r', 'AAA'), '2025-01-01'))
            with mock.patch.object(mine_rules.subprocess, 'run', side_effect=[mock.Mock(returncode=c) for c in (-9, 1)]):
                mine_rules.main(['--symbol', 'BBB', '--run-id', 'r', '--rules-dir', folder, '--reports-dir', folder,
                                 '--walk-steps', '2'])
            self.assertIn('memoria', walk.skipped_reason(os.path.join(folder, 'r', 'BBB'), '2025-07-01'))


if __name__ == '__main__':
    unittest.main()
