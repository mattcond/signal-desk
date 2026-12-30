"""scripts/replay.py su candele 1h costruite a mano: prezzi piatti a 100, con i movimenti scritti nel test."""

import unittest
from datetime import datetime, timezone

import pandas as pd

from scripts import replay

HOUR, DAY = replay.HOUR_MS, replay.DAY_MS


def ms(*args):
    return int(datetime(*args, tzinfo=timezone.utc).timestamp() * 1000)


D0 = ms(2026, 1, 5)          # la candela 1d del segnale; a gennaio le 8 di Roma sono le 07:00 UTC


def hourly(changes=None, days=8):
    rows = [{'open_time': D0 + h * HOUR, 'open': 100.0, 'high': 100.0, 'low': 100.0} for h in range(24 * days)]
    for when, values in (changes or {}).items():
        rows[(when - D0) // HOUR].update(values)
    return replay.Hourly(pd.DataFrame(rows))


def params(**over):
    base = {'entry_mode': 'market', 'buy_drop_pct': 0.0, 'buy_delay_bar': 1, 'sell_pct': 0.05, 'target_h': 2,
            'fee': 0.001}
    return {**base, **over}


class RunTimeTest(unittest.TestCase):
    def test_segue_l_ora_legale(self):
        self.assertEqual(replay.run_time_ms(ms(2026, 1, 5)), ms(2026, 1, 5, 7))
        self.assertEqual(replay.run_time_ms(ms(2026, 7, 5)), ms(2026, 7, 5, 6))


class ShorterBarsTest(unittest.TestCase):
    STEP = 4 * HOUR

    def play(self, changes=None, **over):
        return replay.replay_signal(hourly(changes), D0, 100.0, params(**over), step=self.STEP)

    def test_compra_alla_chiusura_della_candela_a_qualunque_ora(self):
        res = self.play()                                          # segnale 00-04, comprato alle 4, tenuto 3 candele
        self.assertEqual((res['run'], res['end'], res['target_hit']), (D0 + 4 * HOUR, D0 + 16 * HOUR, False))
        res = self.play({D0 + 9 * HOUR: {'high': 106.0}})
        self.assertEqual((res['end'], res['target_hit']), (D0 + 9 * HOUR, True))

    def test_il_limite_vale_per_le_candele_indicate(self):
        limit = {'entry_mode': 'limit', 'buy_drop_pct': 0.02}
        self.assertFalse(self.play({D0 + 8 * HOUR: {'low': 97.0}}, **limit)['filled'])          # una candela: 04-08
        res = self.play({D0 + 7 * HOUR: {'low': 97.0}}, **limit)
        self.assertEqual((res['filled'], res['entry'], res['end']), (True, 98.0, D0 + 16 * HOUR))


class MarketTest(unittest.TestCase):
    def test_compra_alle_8_del_giorno_dopo_e_chiude_alla_scadenza(self):
        entry = D0 + DAY + 7 * HOUR
        for before, expiry in ((2, D0 + 3 * DAY + 21 * HOUR), (5, D0 + 3 * DAY + 18 * HOUR), (0, D0 + 3 * DAY + 23 * HOUR),
                               (-8, D0 + 4 * DAY + 7 * HOUR)):                 # -8: alle 8 del giorno dopo
            res = replay.replay_signal(hourly({entry: {'open': 101.0, 'high': 101.0}, expiry: {'open': 102.0}}),
                                       D0, 100.0, params(), before=before)
            self.assertEqual((res['run'], res['end'], res['entry'], res['exit']), (entry, expiry, 101.0, 102.0))
            self.assertFalse(res['target_hit'])
            self.assertAlmostEqual(res['net'], 102.0 / 101.0 - 1 - 0.002)

    def test_le_22_restano_le_22_con_l_ora_legale(self):
        self.assertEqual(replay.close_time_ms(ms(2026, 7, 5), 2), ms(2026, 7, 5, 20))
        self.assertEqual(replay.close_time_ms(ms(2026, 3, 29), 2), ms(2026, 3, 29, 20))
        self.assertEqual(replay.close_time_ms(ms(2026, 3, 28), -8), replay.run_time_ms(ms(2026, 3, 29)))

    def test_il_limite_di_vendita_vale_dalla_stessa_candela(self):
        entry = D0 + DAY + 7 * HOUR
        res = replay.replay_signal(hourly({entry: {'high': 106.0}}), D0, 100.0, params())
        self.assertTrue(res['target_hit'])
        self.assertEqual((res['exit'], res['end']), (105.0, entry))

    def test_un_massimo_prima_dell_acquisto_non_conta(self):
        res = replay.replay_signal(hourly({D0 + DAY + 3 * HOUR: {'high': 200.0}}), D0, 100.0, params())
        self.assertFalse(res['target_hit'])

    def test_non_ancora_scaduta_si_scarta(self):
        self.assertIsNone(replay.replay_signal(hourly(days=3), D0, 100.0, params()))


class LimitTest(unittest.TestCase):
    def test_eseguito_quando_il_prezzo_scende_e_target_solo_dall_ora_dopo(self):
        fill = D0 + DAY + 10 * HOUR
        res = replay.replay_signal(hourly({fill: {'low': 98.0, 'high': 110.0}}), D0, 100.0,
                                   params(entry_mode='limit', buy_drop_pct=0.02))
        self.assertEqual(res['entry'], 98.0)
        self.assertFalse(res['target_hit'])

    def test_un_limite_eseguito_si_scopre_la_mattina_dopo(self):
        res = replay.replay_signal(hourly({D0 + DAY + 22 * HOUR: {'low': 98.0}}), D0, 100.0,
                                   params(entry_mode='limit', buy_drop_pct=0.02, target_h=0))
        self.assertEqual(res['end'], D0 + 2 * DAY + 7 * HOUR)

    def test_gia_sotto_il_limite_alle_8_si_esegue_al_prezzo_del_momento(self):
        entry = D0 + DAY + 7 * HOUR
        res = replay.replay_signal(hourly({entry: {'open': 95.0, 'low': 95.0}}), D0, 100.0,
                                   params(entry_mode='limit', buy_drop_pct=0.02))
        self.assertEqual(res['entry'], 95.0)

    def test_mai_toccato_scade_al_giro_dopo_la_finestra(self):
        res = replay.replay_signal(hourly(), D0, 100.0, params(entry_mode='limit', buy_drop_pct=0.02))
        self.assertFalse(res['filled'])
        self.assertEqual(res['end'], D0 + 2 * DAY + 7 * HOUR)


class AggregateTest(unittest.TestCase):
    def test_una_operazione_alla_volta(self):
        runs = [{'run': 0, 'end': 10, 'filled': True, 'net': 0.1}, {'run': 5, 'end': 20, 'filled': True, 'net': 9.0},
                {'run': 10, 'end': 30, 'filled': True, 'net': -0.05}]
        kept = replay.at_most(runs, 1)
        self.assertEqual([r['run'] for r in kept], [0, 10])
        self.assertEqual(replay.stats(kept), {'n': 2, 'win': 0.5, 'exp': 0.025, 'pf': 2.0, 'worst': -0.05,
                                              'tot': 0.05, 'dd': 0.05, 'max_open': 1})

    def test_piu_operazioni_insieme(self):
        runs = [{'run': t, 'end': t + 25, 'filled': True, 'net': 0.01} for t in range(0, 50, 10)]
        self.assertEqual([[r['run'] for r in replay.at_most(runs, n)] for n in (1, 2, None)],
                         [[0, 30], [0, 10, 30, 40], [0, 10, 20, 30, 40]])
        self.assertEqual([replay.stats(replay.at_most(runs, n))['max_open'] for n in (1, 2, None)], [1, 2, 3])

    def test_i_limiti_non_eseguiti_non_sono_operazioni(self):
        self.assertEqual(replay.stats([{'filled': False}])['n'], 0)


if __name__ == '__main__':
    unittest.main()
