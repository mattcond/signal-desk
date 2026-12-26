"""scripts/report.py su un'estrazione scritta a mano."""

import contextlib
import io
import json
import os
import tempfile
import unittest

from scripts import report

HEAD = ('alpha_id,exported,verdict,expression,entry_mode,sell_pct,target_h,wf_n,wf_exp,is_bt_n,is_bt_exp,is_one_n,'
        'is_one_exp,ho_bt_n,ho_bt_exp,ho_one_n,ho_one_win,ho_one_exp,ho_one_worst')
RULES = ['ALPHA-AAA-1D-1-101,True,PARTIAL-EDGE,a > 1 AND b < 2,market,0.05,2,30,0.01,40,0.02,35,0.015,12,0.01,11,0.6,0.02,-0.08',
         'ALPHA-AAA-1D-1-102,True,PARTIAL-EDGE,c > 3,limit,0.03,0,25,0.03,40,0.02,35,0.01,12,0.01,12,0.5,0.01,-0.05',
         'ALPHA-AAA-1D-1-103,False,PARTIAL-EDGE,d > 4,market,0.05,2,30,0.02,40,0.02,35,0.02,0,,0,,,']
TRADES = ['alpha_id,period,date,closed,entry,exit,net,target_hit',
          *(f'ALPHA-AAA-1D-1-{i},{p},{d}-0{m}-01,{d}-0{m}-02,1,1,{net},False'
            for i, up in ((101, 0.02), (102, 0.03), (103, 0.09))
            for p, d in (('is', 2024), ('is', 2025), ('ho', 2026)) if (i, p) != (103, 'ho')
            for m, net in enumerate((up, up, up, up, -0.01), 1))]
LIMITS = ['alpha_id,period,limit,n,win,exp,worst', 'ALPHA-AAA-1D-1-101,ho,1,11,0.6,0.02,-0.08',
          'ALPHA-AAA-1D-1-101,ho,nessuno,14,0.5,0.01,-0.09']


class ReportTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        run = {'created_at': '2026-01-01 08:00:00 UTC', 'forgedge': '0.4.1', 'holdout_start': '2026-01-01 00:00:00',
               'data_first': '2022-01-01 00:00:00', 'counts': {'candidates': 1000}, 'params': {}}
        self.write('reports/x/AAA/run.json', json.dumps(run))
        self.write('reports/x/AAA/rules.csv', '\n'.join([HEAD, *RULES]))
        self.write('reports/x/AAA/limits.csv', '\n'.join(LIMITS))
        self.write('reports/x/AAA/trades.csv', '\n'.join(TRADES))
        same = 'ticker: AAA\nexpression: c > 3\ndirection: long\nentry_mode: limit\nbuy_drop_pct: 0.01\n' \
               'buy_delay_bar: 1\nsell_pct: 0.03\ntarget_h: 0\nfee: 0.002\n'
        self.write('strategies/AAA-1.yaml', same + 'extracted_from: x\nextracted_as: ALPHA-AAA-1D-1-102\n')
        self.write('strategies/AAA-2.yaml', same + 'extracted_from: altra\nextracted_as: ALPHA-AAA-1D-1-101\n')
        self.write('reports/x/BBB/run.json', json.dumps(run))
        self.write('reports/x/BBB/rules.csv', '\n')           # nessuna regola trovata
        self.write('reports/x/CCC/summary.csv', '')            # estrazione interrotta

    def write(self, path, text):
        path = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    def run_report(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main([*argv, '--reports-dir', os.path.join(self.root, 'reports'),
                                '--strategies-dir', os.path.join(self.root, 'strategies')])
        return code, out.getvalue() + err.getvalue()

    def test_elenco(self):
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertRegex(text, r'x +2026-01-01 08:00 +2 +3 +2 +1\n')

    def test_solidita(self):
        def trades(period, *nets):
            return [{'period': period, 'net': n} for n in nets]
        steady = trades('is', *[0.02] * 6)
        self.assertAlmostEqual(report.solidity(steady + trades('ho', *[0.01] * 5), ['is', 'ho']), 0.01)
        self.assertAlmostEqual(report.solidity(steady + trades('ho', 0.05, 0.05, 0.05, 0.05, -0.15), ['is', 'ho']), 0.01 - 0.04)
        self.assertIsNone(report.solidity(steady + trades('ho', *[0.5] * 4), ['is', 'ho']))
        self.assertAlmostEqual(report.solidity(steady + trades('ho', *[-0.5] * 4), ['is']), 0.02)

    def test_per_anno(self):
        text = self.run_report('x', '--years')[1]
        self.assertRegex(text, r'regola +solid +solid-ho +2024 +2025 +2026\*')
        self.assertRegex(text, r'● 102 +\+\d\.\d\d% +\+\d\.\d\d% +\+2.20%  \(5\) +\+2.20%  \(5\) +\+2.20%  \(5\)')
        self.assertRegex(self.run_report('x', '--rule', '101')[1], r'2026 \(holdout\) +5 +80% +\+1.40% +-1.00% +\+7.00%')

    def test_senza_operazioni_si_ordina_per_walk_forward(self):
        os.remove(os.path.join(self.root, 'reports/x/AAA/trades.csv'))
        text = self.run_report('x')[1]
        self.assertIn('ordino per walk-forward', text)
        self.assertLess(text.index('● 102'), text.index('  101'))
        self.assertIn("rilancia l'estrazione", self.run_report('x', '--years')[1])

    def test_catalogo_in_ordine_di_solidita(self):
        code, text = self.run_report('x')
        self.assertEqual(code, 0)
        self.assertLess(text.index('● 102'), text.index('  101'))
        self.assertNotIn('103', text)
        self.assertIn('BBB: 0 regole nel catalogo', text)
        self.assertNotIn('\033', text)

    def test_tutte_top_e_ordine(self):
        text = self.run_report('x', '--all', '--sort', 'holdout')[1]
        self.assertLess(text.index('  101'), text.index('● 102'))
        self.assertIn('✗ 103', text)
        self.assertIn('altre 2: --top 0', self.run_report('x', '--all', '--top', '1')[1])

    def test_solid_ignora_l_holdout(self):
        by_train = self.run_report('x', '--all', '--sort', 'solid')[1]
        self.assertLess(by_train.index('✗ 103'), by_train.index('● 102'))
        both = self.run_report('x', '--all')[1]              # senza operazioni nell'holdout va in fondo
        self.assertLess(both.index('  101'), both.index('✗ 103'))

    def test_dettaglio(self):
        text = self.run_report('x', '--rule', '101')[1]
        for expected in ('nel catalogo, non attiva', 'quando  a > 1\n     e  b < 2', 'dopo 3 giorni',
                         'holdout, 1 alla volta', 'holdout, senza limite'):
            self.assertIn(expected, text)

    def test_errori(self):
        for argv, expected in ((['y'], 'Disponibili: x'), (['x', '--symbol', 'ZZZ'], 'Ci sono: AAA, BBB'),
                               (['x', '--rule', '999'], "nessuna regola '999'")):
            code, text = self.run_report(*argv)
            self.assertEqual(code, 1)
            self.assertIn(expected, text)


if __name__ == '__main__':
    unittest.main()
