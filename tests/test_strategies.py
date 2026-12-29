"""strategies/: il catalogo del servizio e scripts.activate, con una regola vera trovata da Event Discovery."""

import contextlib
import functools
import io
import json
import os
import pickle
import shutil
import tempfile
import unittest
from unittest import mock

import forgedge
import numpy as np
import pandas as pd
import yaml
from forgedge import DiscoveryConfig, EventDiscovery
from forgedge.deployment import minimal_kpi_recipe
from forgedge.kpi_builder import DEFAULT_CONFIG

from scripts import activate
from signal_desk import catalog, data
from signal_desk.clock import DAY_MS


def candles(seed=0, n=400):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(rng.normal(0, 0.03, n).cumsum())
    wide = 1 + np.abs(rng.normal(0, 0.03, n))
    return pd.DataFrame({'open_time': np.arange(n) * DAY_MS, 'open': np.roll(close, 1), 'high': close * wide * 1.02,
                         'low': close / wide * 0.98, 'close': close, 'volume': rng.uniform(1, 9, n)})


@functools.lru_cache(maxsize=None)
def discovered():
    """(candele, configurazione KPI, KPI Table, eventi): due regole su indicatori diversi, trovate una volta sola."""
    frame = candles()
    only = {name: False for name in DEFAULT_CONFIG}
    config = data.resolve_kpi({'candle_features': False, 'indicators': {
        **only, 'rsi': {'periods': [7]}, 'ema': {'periods': [3, 9], 'columns': ['close']}}})
    table = data.build_kpi(frame, config)
    single = [c for c in EventDiscovery(table, config=DiscoveryConfig(train_ratio=1.0)).run() if len(c.components) == 1]
    return frame, config, table, {'101': next(c for c in single if 'rsi_07' in c.expression),
                                  '102': next(c for c in single if 'ema' in c.expression)}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.candles, cls.kpi_config, cls.table, cls.events = discovered()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.rules_dir, self.strategies_dir = (os.path.join(folder.name, d) for d in ('rules', 'strategies'))
        run = os.path.join(self.rules_dir, 'run', 'AAA')
        os.makedirs(run)
        rules = []
        for number, (short, event) in enumerate(self.events.items()):
            alpha_id = f'ALPHA-AAA-1D-1-{short}'
            with open(os.path.join(run, alpha_id + '.pkl'), 'wb') as f:
                pickle.dump(event, f)
            with open(os.path.join(run, alpha_id + '.kpi_recipe.json'), 'w', encoding='utf-8') as f:
                json.dump(minimal_kpi_recipe(event, self.kpi_config['indicators']).to_dict(), f)
            rules.append({'alpha_id': alpha_id, 'expression': event.expression, 'direction': 'long',
                          'entry_mode': 'market', 'buy_drop_pct': 0.01, 'buy_delay_bar': 1,
                          'buy_price_anchor': 'close', 'sell_pct': 0.05, 'target_h': 2, 'fee': 0.002,
                          'verdict': 'PARTIAL-EDGE', 'walk_forward': {'trades': 30, 'expectancy': 0.01 * (number + 1)}})
        self.manifest = {'symbol': 'AAA', 'forgedge': forgedge.__version__, 'rules': rules}
        with open(os.path.join(run, 'manifest.yaml'), 'w', encoding='utf-8') as f:
            yaml.safe_dump(self.manifest, f)

    def activate(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = activate.main([*argv, '--rules-dir', self.rules_dir, '--strategies-dir', self.strategies_dir])
        return code, out.getvalue() + err.getvalue()

    def edit(self, name, **changes):
        path = os.path.join(self.strategies_dir, name + '.yaml')
        with open(path, encoding='utf-8') as f:
            content = {**yaml.safe_load(f), **changes}
        with open(path, 'w', encoding='utf-8') as f:
            yaml.safe_dump({k: v for k, v in content.items() if v is not None}, f)


class ActivateTest(Base):
    def test_copia_i_tre_file_e_il_servizio_la_vede(self):
        code, text = self.activate('run', 'AAA-101', '--name', 'AAA-1')
        self.assertEqual(code, 0, text)
        self.assertEqual(sorted(os.listdir(self.strategies_dir)),
                         ['AAA-1.kpi_recipe.json', 'AAA-1.pkl', 'AAA-1.yaml'])
        strategies, notes = catalog.load(self.strategies_dir)
        self.assertEqual(notes, [])
        self.assertEqual([(s['name'], s['walk_forward_expectancy'], s['extracted_from']) for s in strategies['AAA']],
                         [('AAA-1', 0.01, 'run')])

    def test_errori_senza_lasciare_file(self):
        self.activate('run', 'AAA-101', '--name', 'AAA-1')
        for argv, expected in ((('run', 'AAA-101', '--name', 'altra'), 'già attiva come AAA-1'),
                               (('run', 'AAA-102', '--name', 'AAA-1'), 'esiste già una strategia AAA-1'),
                               (('run', 'AAA-102', '--name', '../x'), 'nome non valido'),
                               (('run', 'AAA-999'), "'AAA-999' non è nel catalogo"), (('boh', '1'), 'nessun catalogo')):
            code, text = self.activate(*argv)
            self.assertEqual(code, 1)
            self.assertIn(expected, text)
        os.remove(os.path.join(self.rules_dir, 'run', 'AAA', 'ALPHA-AAA-1D-1-102.kpi_recipe.json'))
        self.assertEqual(self.activate('run', 'AAA-102', '--name', 'AAA-2')[0], 1)
        self.assertEqual(catalog.names(self.strategies_dir), ['AAA-1'])
        self.assertEqual(len(os.listdir(self.strategies_dir)), 3)

    def test_le_ultime_cifre_da_sole_non_bastano(self):
        other = os.path.join(self.rules_dir, 'run', 'BBB')
        shutil.copytree(os.path.join(self.rules_dir, 'run', 'AAA'), other)
        with open(os.path.join(other, 'manifest.yaml'), 'w', encoding='utf-8') as f:
            yaml.safe_dump({**self.manifest, 'symbol': 'BBB'}, f)
        for tickers in ('AAA-101, BBB-101', 'BBB-101'):             # poi quella di AAA è stata scartata dal filtro
            code, text = self.activate('run', '101', '--name', 'AAA-1')
            self.assertEqual((code, catalog.names(self.strategies_dir)), (1, []))
            self.assertIn(f'Nel catalogo di run: {tickers}', text)
            shutil.rmtree(os.path.join(self.rules_dir, 'run', 'AAA'), ignore_errors=True)
        self.assertIn('non è nel catalogo', self.activate('run', 'AAA-101')[1])
        self.assertEqual(self.activate('run', 'BBB-101', '--name', 'B')[0], 0)
        self.assertEqual(catalog.read_parameters('B', self.strategies_dir)['ticker'], 'BBB')

    def test_elenco_in_ordine_di_precedenza(self):
        self.assertIn('Nessuna strategia attiva', self.activate()[1])
        self.activate('run', 'AAA-101', '--name', 'AAA-1')
        text = self.activate('run', 'AAA-102', '--name', 'AAA-2')[1]
        self.assertLess(text.index('\nAAA-2'), text.index('\nAAA-1'))


class CatalogTest(Base):
    def setUp(self):
        super().setUp()
        for short in self.events:
            self.activate('run', f'AAA-{short}', '--name', f'AAA-{short}')

    def test_ogni_strategia_calcola_i_propri_indicatori(self):
        for strategy in catalog.load(self.strategies_dir)[0]['AAA']:
            event = self.events[strategy['name'][-3:]]
            table = data.recipe_table(self.candles, strategy['recipe'])
            self.assertLess(table.shape[1], self.table.shape[1])
            signal = data.signal_of(strategy['candidate'], table)
            self.assertGreater(signal.sum(), 0)
            np.testing.assert_array_equal(signal, data.signal_of(event, self.table))

    def test_versione_con_gli_stessi_segnali(self):
        self.edit('AAA-101', forgedge='0.1.0')
        with mock.patch.dict(catalog.SAME_SIGNALS, {forgedge.__version__: ('0.1.0',)}):
            catalog.read_strategy('AAA-101', self.strategies_dir)
        with self.assertRaisesRegex(ValueError, 'estratta con forgedge 0.1.0'):
            catalog.read_strategy('AAA-101', self.strategies_dir)

    def test_solo_regole_1d(self):
        self.edit('AAA-101', extracted_as='ALPHA-AAA-4H-1-101')                      # copiata a mano
        with self.assertRaisesRegex(ValueError, 'è una regola 4h'):
            catalog.read_parameters('AAA-101', self.strategies_dir)
        with self.assertRaisesRegex(ValueError, "l'estrazione r è a 4h"):
            activate.parameters('r', {**self.manifest, 'timeframe': '4h'}, self.manifest['rules'][0])

    def test_i_file_di_forgedge_bastano(self):
        self.edit('AAA-101', buy_price_anchor=None, walk_forward_expectancy=None, forgedge=None, extracted_from=None,
                  extracted_as=None, alpha_id='ALPHA-AAA-1D-1-101')
        strategies, notes = catalog.load(self.strategies_dir)
        self.assertEqual(notes, [])
        first = next(s for s in strategies['AAA'] if s['name'] == 'AAA-101')
        self.assertEqual((first['buy_price_anchor'], first['walk_forward_expectancy'], first['extracted_as']),
                         ('close', 0.0, 'ALPHA-AAA-1D-1-101'))

    def test_una_strategia_rotta_non_ferma_le_altre(self):
        for changes, expected in (({'forgedge': '0.1.0'}, 'estratta con forgedge 0.1.0'),
                                  ({'direction': 'short'}, 'si opera solo long'), ({'sell_pct': None}, 'manca sell_pct'),
                                  ({'expression': 'x > 1'}, "di un'altra regola")):
            self.setUp()
            self.edit('AAA-101', **changes)
            strategies, notes = catalog.load(self.strategies_dir)
            self.assertEqual([s['name'] for s in strategies['AAA']], ['AAA-102'])
            self.assertEqual(len(notes), 1)
            self.assertIn('Strategia AAA-101 saltata', notes[0])
            self.assertIn(expected, notes[0])

    def test_cartella_assente(self):
        shutil.rmtree(self.strategies_dir)
        self.assertEqual(catalog.load(self.strategies_dir), ({}, []))


if __name__ == '__main__':
    unittest.main()
