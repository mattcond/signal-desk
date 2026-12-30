"""scripts/suggest.py: le statistiche devono coincidere con ciò che forgedge fa davvero in un'estrazione."""

import contextlib
import dataclasses
import io
import os
import tempfile
import unittest

import numpy as np
import pandas as pd

from scripts import mine_rules, mining_config, suggest
from signal_desk.data import build_kpi

DAY = 86_400_000


def candles(n=900, start='2023-07-01', step=DAY):
    g = np.random.default_rng(3)
    close = 100 * np.exp(np.cumsum(g.normal(0, 0.03, n)))
    opened = np.r_[100, close[:-1]]
    return pd.DataFrame({'open_time': pd.Timestamp(start).value // 10 ** 6 + np.arange(n) * step, 'open': opened,
                         'high': np.maximum(opened, close) * 1.01, 'low': np.minimum(opened, close) * 0.99, 'close': close,
                         'volume': g.lognormal(3, 0.5, n)})


def arguments(*argv):
    args = mine_rules.build_parser().parse_args(argv)
    args.forge, args.composition = {}, {}
    args.kpi = mining_config.resolve_kpi({'indicators': {'moving_average': {'periods': [3, 9]}, 'min': False, 'max': False,
                                                         'ema': False, 'bollinger_bands': False, 'max_drawdown': False}})
    return args


class Counts(unittest.TestCase):
    def test_gli_stessi_eventi_di_un_estrazione(self):
        from forgedge import EventDiscovery
        args = arguments('--min-tpm', '1.5', '--dispersion-margin', '1.1')
        train = build_kpi(candles(400), args.kpi)
        config = mine_rules.forge_configs('AAA', args)[0]
        found = suggest.events(train, (config,))
        for change in ({}, {'min_tpm': 0.8, 'dispersion_margin': 2.0}, {'tpm_mode': 'ranged', 'tpm_tolerance': 0.5}):
            gate = dataclasses.replace(config.gate_params, **change)
            real = EventDiscovery(train, config=dataclasses.replace(config, gate_params=gate, max_and_components=1)).run()
            self.assertEqual(suggest.passing(found, gate), len(real))
        self.assertGreater(len(real), 0)


class Proposal(unittest.TestCase):
    def test_soglie(self):
        def pick(rates, spread, trades=10):
            rates = np.array(rates, dtype=float)
            return suggest.thresholds({'months': 31, 'count': rates * 31, 'rate': rates,
                                       'dispersion': np.full(len(rates), spread)}, 12, trades)[1:]
        self.assertEqual(pick([0, 0.2, 0.5, 0.9], 1.0), (0.9, 1.0))            # serve almeno 10/12 al mese
        self.assertEqual(pick([2, 3.1, 4], 1.9), (3.5, 1.4))                   # la mediana; 1.9 / 1.46 del caso
        self.assertEqual(pick([2, 3, 4], 99), (3.0, 3.0))

    def test_mesi_fra_i_passi(self):
        self.assertEqual([suggest.months_for(r) for r in (0.3, 0.9, 4)], [12, 6, 3])


class Command(unittest.TestCase):
    def test_propone_senza_scrivere_nulla(self):
        with tempfile.TemporaryDirectory() as folder:
            source, config = os.path.join(folder, 'c.csv'), os.path.join(folder, 'm.yaml')
            pd.concat([candles(1200).assign(symbol='AAA', timeframe='1d'),
                       candles(1200 * 24, step=DAY // 24).assign(symbol='AAA', timeframe='1h')]).to_csv(source, sep=';', index=False)
            with open(config, 'w', encoding='utf-8') as f:
                f.write(f'csv: {source}\nsymbols: [AAA, MANCA]\nrules_dir: {folder}/r\nreports_dir: {folder}/p\n'
                        'kpi: {indicators: {min: false, max: false, ema: false, bollinger_bands: false, max_drawdown: false}}\n')
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = mine_rules.main(['--config', config, '--suggest-config'])
            self.assertEqual((code, sorted(os.listdir(folder))), (0, ['c.csv', 'm.yaml']))
        self.assertIn('MANCA: errore: ValueError: nessuna candela', err.getvalue())
        for text in ('← proposto', 'timeframe: 1d', 'min_tpm: 1.1', 'walk_steps: 2', 'walk_months: 6', 'min_train_bars ne chiede 700'):
            self.assertIn(text, out.getvalue())


if __name__ == '__main__':
    unittest.main()
