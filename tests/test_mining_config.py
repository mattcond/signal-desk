"""Il file di configurazione dell'estrazione (scripts/mining_config.py) e la KPI Table configurabile."""

import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from forgedge.composition import GradePairingConfig

from scripts import mine_rules, mining_config
from signal_desk import data
from signal_desk.clock import DAY_MS

EXAMPLE = os.path.join(mine_rules.ROOT, 'config', 'mining.example.yaml')


def parse(*argv):
    return mining_config.parse(mine_rules.build_parser(), list(argv))


class ConfigCopies(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, 'mining.yaml')
        self.write('fee: 0.001  # commento\n')

    def write(self, text):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(text)

    def read(self):
        with open(self.path, encoding='utf-8') as f:
            return f.read()

    def copies(self):
        return [os.path.basename(p) for p in mining_config.backups(self.path)]

    def run_with(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = mine_rules.main(['--config', self.path, *argv])
        return code, out.getvalue()

    def test_copia_e_ripristino(self):
        self.assertEqual(self.run_with('--backup-config')[0], 0)
        (first,) = self.copies()
        self.assertRegex(first, r'^mining_\d{8}-\d{6}\.yaml$')
        self.write('rotto: [')                                       # funziona anche con un file illeggibile
        code, text = self.run_with('--restore-config', first[7:-5])
        self.assertEqual((code, self.read()), (0, 'fee: 0.001  # commento\n'))
        self.assertIn('salvato in', text)                            # la versione rotta non era in nessuna copia
        self.assertEqual(len(self.copies()), 2)
        code, text = self.run_with('--restore-config', first)        # ora è già al sicuro: nessuna copia in più
        self.assertEqual((code, 'salvato in' in text, len(self.copies())), (0, False, 2))
        os.remove(self.path)
        self.assertEqual((self.run_with('--restore-config', first)[0], os.path.exists(self.path)), (0, True))

    def test_senza_nome_elenca_e_non_tocca_nulla(self):
        self.assertIn('Non ci sono copie', self.run_with('--restore-config')[1])
        self.run_with('--backup-config')
        self.write('fee: 0.002\n')
        code, text = self.run_with('--restore-config')
        self.assertEqual((code, self.read()), (0, 'fee: 0.002\n'))
        self.assertIn(self.copies()[0], text)

    def test_errori(self):
        self.run_with('--backup-config')
        for name in ('20000101-000000', '../mining.yaml'):
            code, text = self.run_with('--restore-config', name)
            self.assertEqual(code, 1)
            self.assertIn('nessuna copia', text)
        os.remove(self.path)
        self.assertEqual(self.run_with('--backup-config')[0], 1)
        for argv in (['--backup-config', '--restore-config', 'x'], ['--backup-config', '--dry-run']):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                mine_rules.main(argv)


class RunConfig(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.saved = folder.name, os.path.join(folder.name, 'r', 'mining.yaml')

    def mine(self, *argv):
        """Lancia main senza estrarre: restituisce i comandi dei processi, uno per simbolo."""
        with mock.patch.object(mine_rules.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mine_rules.main(list(argv)), 0)
        return [call.args[0][2:] for call in run.call_args_list]

    def test_copia_del_file_letta_da_tutti_i_simboli(self):
        source, text = os.path.join(self.folder, 'mia.yaml'), f'# nota\nsymbols: [AAA, BBB]\nrun_id: r\nrules_dir: {self.folder}\n'
        with open(source, 'w', encoding='utf-8') as f:
            f.write(text)
        self.assertEqual([c[:2] for c in self.mine('--config', source)], [['--config', self.saved]] * 2)
        with open(self.saved, encoding='utf-8') as f:
            self.assertEqual(f.read(), text)
        self.assertEqual(len(self.mine('--config', self.saved)), 2)                 # si ripete dalla copia stessa

    def test_stesso_id_con_un_altra_configurazione(self):
        given = ['--rules-dir', self.folder, '--run-id', 'r', '--symbol']
        for symbol in ('AAA', 'BBB', 'AAA'):
            self.mine(*given, symbol)
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.saved))), ['mining.yaml', 'mining_2.yaml'])
        self.assertEqual(parse('--config', self.saved).symbol, ['AAA'])            # la prima non si tocca

    def test_dalle_opzioni_si_ottiene_un_file_equivalente(self):
        given = ['--symbol', 'AAA', '--min-tpm', '3', '--grades', 'A,B,C', '--timeframe', '4h', '--no-holdout-filter',
                 '--rules-dir', self.folder, '--run-id', 'r']
        self.assertEqual(self.mine(*given)[0][:2], ['--min-tpm', '3'])
        same, original = parse('--config', self.saved), parse(*given)
        same.config = None
        self.assertEqual(vars(same), vars(original))

    def test_una_prova_non_scrive_nulla(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            mine_rules.main(['--dry-run', '--symbol', 'AAA', '--csv', 'manca.csv', '--rules-dir', self.folder, '--run-id', 'r'])
        self.assertEqual(os.listdir(self.folder), [])


class ConfigFile(unittest.TestCase):
    def config(self, text, *argv):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'c.yaml')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
            return parse('--config', path, *argv)

    def error(self, text, *argv):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.config(text, *argv)
        return err.getvalue()

    def test_l_esempio_corrisponde_ai_valori_predefiniti(self):
        example, default = vars(parse('--config', EXAMPLE)), vars(parse())
        composition = example.pop('composition')
        self.assertEqual(default.pop('composition'), {})
        self.assertEqual({**example, 'config': None}, default)
        self.assertEqual(GradePairingConfig(**composition), GradePairingConfig())

    def test_l_esempio_elenca_tutte_le_opzioni(self):
        known = {a.dest for a in mine_rules.build_parser()._actions} - mining_config.INTERNAL
        self.assertEqual(set(mining_config.read(EXAMPLE)), known | {'symbols', 'kpi', 'forge', 'composition'})

    def test_valori_dal_file(self):
        args = self.config('symbols: [AAA]\nmin_tpm: 4\ntpm_mode: ranged\ngrades: [A, B, C]\nallow_gaps: true\n'
                           'holdout_start: 2025-06-01\nforge: {min_win_rate: 0.5, horizon_grid: [1, 2]}\n')
        self.assertEqual((args.symbol, args.min_tpm, args.tpm_mode, args.grades, args.allow_gaps, args.holdout_start),
                         (['AAA'], 4.0, 'ranged', 'A,B,C', True, '2025-06-01'))
        self.assertEqual(args.forge, {'min_win_rate': 0.5, 'horizon_grid': (1, 2)})

    def test_file_e_parametri_si_escludono(self):
        self.assertIn('--config non si combina con altri parametri (min_tpm)', self.error('fee: 0.001', '--min-tpm=2'))
        self.assertTrue(self.config('fee: 0.001', '--dry-run').dry_run)

    def test_il_processo_di_un_simbolo_tiene_il_suo(self):
        args = self.config('symbols: [AAA, BBB]\nrun_id: x', '--run-id', 'y', '--worker', '--symbol', 'BBB')
        self.assertEqual((args.symbol, args.run_id), (['BBB'], 'y'))

    def test_composizione(self):
        args = self.config('composition: {adjacency: {A: [A], B: [A, B]}, exhaustive_grades: [A], '
                           'per_stratum_pair_cap: 0}')
        self.assertEqual(args.composition, {'adjacency': {'A': ('A',), 'B': ('A', 'B')},
                                            'exhaustive_grades': frozenset('A'), 'per_stratum_pair_cap': 0})
        for text, expected in (('{adjacency: {A: [E]}}', 'fra A, B, C, D'), ('{adjacency: {X: [A]}}', 'fra A, B, C, D'),
                               ('{per_stratum_pair_cap: -1}', 'intero da 0'), ('{max_components: 3}', 'usa max_components'),
                               ('{max_constituent_jaccard: 2}', 'fra 0 e 1')):
            self.assertIn(expected, self.error(f'composition: {text}'))

    def test_errori_chiari(self):
        for text, expected in (('min_tmp: 3', 'chiave sconosciuta: min_tmp'), ('preset: forte', "'forte' non valido"),
                               ('min_tpm: tanto', 'non è un numero'), ('allow_gaps: 3', 'true o false'),
                               ('forge: {pippo: 1}', 'forge: sconosciuti pippo'), ('- a', 'chiave: valore'),
                               ('kpi: {indicators: {rsii: true}}', 'sconosciuti rsii'),
                               ('kpi: {indicators: {rsi: {periods: [0]}}}', 'interi positivi'),
                               ('kpi: {indicators: {rsi: {columns: [prezzo]}}}', 'columns fra')):
            self.assertIn(expected, self.error(text))


class KpiTable(unittest.TestCase):
    def setUp(self):
        close = 100 * np.exp(np.random.default_rng(0).normal(0, 0.03, 300).cumsum())
        self.candles = pd.DataFrame({'open_time': np.arange(300) * DAY_MS, 'open': close, 'high': close * 1.02,
                                     'low': close * 0.98, 'close': close, 'volume': 1.0 + np.arange(300)})

    def test_si_cambia_solo_cio_che_si_indica(self):
        base = set(data.build_kpi(self.candles))
        table = set(data.build_kpi(self.candles, data.resolve_kpi(
            {'indicators': {'rsi': {'periods': [7]}, 'aroon': True, 'bollinger_bands': False},
             'lags': [{'columns': ['close_rsi_07'], 'periods': [1]}]})))
        self.assertEqual({c for c in base - table if 'rsi' not in c and 'bb' not in c}, set())
        self.assertTrue(any('aroon' in c for c in table - base))
        self.assertTrue({'close_rsi_07'} < {c for c in table if 'rsi' in c})
        self.assertFalse(any('rsi_14' in c or 'bb_' in c for c in table))

    def test_nomi_per_i_lag(self):
        kpi = data.resolve_kpi({'candle_features': False, 'indicators': {'rsi': {'periods': [7]}, 'min': False},
                                'lags': [{'columns': ['sbagliata'], 'periods': [1]}]})
        names = data.lag_columns(kpi)
        self.assertTrue({'close', 'volume', 'close_rsi_07'} <= set(names))
        self.assertFalse({'open_time', 'open_dt', 'close_rsi_14', 'close_min_03', 'range_pct'} & set(names))
        lagged = data.build_kpi(self.candles, {**kpi, 'lags': [{'columns': names, 'periods': [1]}]})
        self.assertEqual(len(lagged.columns), len(names) * 2 + 2)       # ogni nome si può davvero ritardare
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(mine_rules.main(['--config', EXAMPLE, '--list-kpi']), 0)
        self.assertEqual(out.getvalue().split(), data.lag_columns())

    def test_indicatori_sulla_geometria_della_candela(self):
        kpi = data.resolve_kpi({'indicators': {'moving_average': {'periods': [3], 'columns': ['close', 'body_abs']}},
                                'lags': [{'columns': ['body_abs_sma_03'], 'periods': [1]}]})
        table = data.build_kpi(self.candles, kpi)
        self.assertTrue({'body_abs', 'body_abs_sma_03', 'body_abs_sma_03_prev_01'} <= set(table))
        self.assertIn('body_abs_sma_03', data.lag_columns(kpi))
        self.assertNotIn('body_abs', data.lag_columns())                 # solo se richiesta
        with self.assertRaisesRegex(ValueError, 'atr: columns fra open, high, low, close, volume$'):
            data.resolve_kpi({'indicators': {'atr': {'columns': ['body']}}})       # forgedge la salterebbe

    def test_colonna_di_lag_inesistente(self):
        with self.assertRaisesRegex(ValueError, 'colonne inesistenti: pippo'):
            data.build_kpi(self.candles, data.resolve_kpi({'lags': [{'columns': ['pippo'], 'periods': [1]}]}))


if __name__ == '__main__':
    unittest.main()
