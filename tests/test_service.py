"""Il servizio: giro quotidiano e tasti, con tabella e candele in memoria (prezzi piatti a 100)."""

import json
import os
import unittest
from datetime import datetime, timezone
from unittest import mock

import numpy as np
import pandas as pd

from scripts import replay
from scripts.simulation import MemoryStore
from signal_desk import bot, engine, messages
from signal_desk.app import create_app
from signal_desk.clock import DAY_MS as DAY, HOUR_MS as HOUR


def ms(*args):
    return int(datetime(*args, tzinfo=timezone.utc).timestamp() * 1000)


START = ms(2026, 1, 1)
BAR = ms(2026, 1, 6)                       # martedì: candela del segnale
RUN = BAR + DAY + 7 * HOUR                 # mercoledì, le 8 di Roma


class Market:
    """Candele piatte a 100 per tutti i simboli; `now` decide quali sono già chiuse."""

    def __init__(self, symbols=('AAA',)):
        self.names, self.now, self.changes, self.stale = list(symbols), RUN, {}, set()

    def symbols(self):
        return self.names

    def kpi(self, candles, recipe):
        return candles

    def candles(self, symbol, timeframe, since=0):
        step = DAY if timeframe == '1d' else HOUR
        end = self.now - (3 * DAY if symbol in self.stale else 0)
        times = [t for t in range(START, end - step + 1, step) if t >= since]
        frame = pd.DataFrame({'open_time': np.array(times, dtype=np.int64)})
        for column in ('open', 'high', 'low', 'close'):
            frame[column] = [self.changes.get((timeframe, t), {}).get(column, 100.0) for t in times]
        return frame


class Fires:
    """Evento finto: attivo solo sulle candele indicate."""

    def __init__(self, *bars):
        self.bars = bars

    def apply(self, frame):
        return frame['open_time'].isin(self.bars).astype(float)


def rule(alpha_id='R1', bars=(BAR,), expectancy=0.01, **over):
    return {'name': alpha_id, 'candidate': Fires(*bars), 'recipe': None, 'entry_mode': 'market',
            'buy_drop_pct': 0.02, 'buy_delay_bar': 1, 'buy_price_anchor': 'close', 'sell_pct': 0.05, 'target_h': 2,
            'fee': 0.001, 'walk_forward_expectancy': expectancy, **over}


class Base(unittest.TestCase):
    def setUp(self):
        self.store, self.market = MemoryStore(), Market()
        self.rules = {'AAA': [rule()]}

    def evaluate(self, now=RUN):
        self.market.now = now
        return engine.evaluate(self.store, self.market, (self.rules, []), now)

    def closing(self, now):
        self.market.now = now
        return engine.closing(self.store, self.market, now)

    def tap(self, data, now=RUN + HOUR):
        self.market.now = now
        i, action = data.split(':')
        return engine.act(self.store, self.market, int(i), action, now)

    def buttons(self, message):
        return [b['data'] for b in message['buttons']]


class DailyRun(Base):
    def test_un_segnale_con_i_due_tasti(self):
        head, proposal = self.evaluate()
        self.assertIn('Un nuovo segnale', head['text'])
        self.assertIn('<code>105</code>', proposal['text'])
        self.assertEqual(self.buttons(proposal), ['1:comprato', '1:scarto'])

    def test_senza_segnali_arriva_comunque_un_messaggio(self):
        self.rules = {'AAA': [rule(bars=())]}
        out = self.evaluate()
        self.assertEqual(len(out), 1)
        self.assertIn('Nessun segnale', out[0]['text'])

    def test_rilanciato_lo_stesso_giorno_non_duplica(self):
        self.evaluate()
        self.assertEqual(self.buttons(self.evaluate()[1]), ['1:comprato', '1:scarto'])
        self.tap('1:scarto')
        self.assertEqual(len(self.evaluate()), 1)
        self.assertEqual(len(self.store.rows), 1)

    def test_candele_vecchie_saltano_solo_quel_simbolo(self):
        self.market = Market(('AAA', 'BBB'))
        self.market.stale = {'AAA'}
        self.rules = {'AAA': [rule()], 'BBB': [rule()]}
        out = self.evaluate()
        self.assertIn('AAA: candele 1d non aggiornate', out[0]['text'])
        self.assertIn('BBB', out[1]['text'])

    def test_nessun_tetto_fra_simboli_diversi(self):
        names = ('AAA', 'BBB', 'CCC', 'DDD')
        self.market, self.rules = Market(names), {n: [rule()] for n in names}
        self.evaluate()
        self.assertEqual([r['symbol'] for r in self.store.rows.values()], list(names))

    def test_oltre_il_limite_il_segnale_arriva_con_l_avviso(self):
        self.rules = {'AAA': [rule(bars=(BAR, BAR + DAY, BAR + 2 * DAY), target_h=9)]}
        for n, expected in (('1', [False, True, True]), ('2', [False, False, True])):
            self.store = MemoryStore()
            with mock.patch.dict(os.environ, {'MAX_PER_SYMBOL': n}):
                last = [self.evaluate(RUN + day * DAY)[-1] for day in range(3)]
            self.assertEqual(['Limite di ordini superato' in m['text'] for m in last], expected)
            self.assertEqual([len(m['buttons']) for m in last], [2, 2, 2])

    def test_chi_si_chiude_stamattina_non_conta_nel_limite(self):
        self.rules = {'AAA': [rule(bars=(BAR, BAR + DAY, BAR + 2 * DAY))]}
        self.evaluate()
        self.tap('1:comprato')
        self.assertIn('Limite di ordini superato', self.evaluate(RUN + DAY)[-1]['text'])
        self.tap('2:scarto', RUN + DAY)
        self.market.changes[('1h', RUN + 30 * HOUR)] = {'high': 110.0}
        out = self.evaluate(RUN + 2 * DAY)
        self.assertEqual(self.buttons(out[1]), ['1:target', '1:aperta'])
        self.assertNotIn('Limite di ordini superato', out[-1]['text'])
        self.assertEqual(self.buttons(out[-1]), ['3:comprato', '3:scarto'])

    def test_fra_piu_regole_vince_la_migliore(self):
        self.rules = {'AAA': [rule('R1', expectancy=0.01), rule('R2', expectancy=0.03),
                              rule('R3', bars=(), expectancy=0.9)]}
        self.evaluate()
        self.assertEqual(self.store.rows[1]['rule_id'], 'R2')

    def test_ogni_messaggio_ha_al_massimo_due_tasti(self):
        self.evaluate()
        self.tap('1:comprato')
        self.market.changes[('1h', RUN + DAY)] = {'high': 110.0}
        for now in (RUN + 2 * DAY, RUN + 5 * DAY):
            self.assertTrue(all(len(m['buttons']) <= 2 for m in self.evaluate(now)))


class MarketTrade(Base):
    def test_target_toccato_lo_conferma_l_utente(self):
        self.evaluate()
        self.assertEqual(self.tap('1:comprato')['buttons'], [])
        self.market.changes[('1h', RUN + 5 * HOUR)] = {'high': 106.0}
        self.assertEqual(self.buttons(self.evaluate(RUN + DAY)[1]), ['1:target', '1:aperta'])
        self.assertEqual(self.store.rows[1]['state'], 'APERTA')
        self.assertIn('+4.80%', self.tap('1:target', RUN + DAY)['text'])
        self.assertEqual(self.store.rows[1]['state'], 'CHIUSA_TARGET')

    def test_ancora_aperta_non_ripropone_lo_stesso_tocco(self):
        self.evaluate()
        self.tap('1:comprato')
        self.market.changes[('1h', RUN + DAY - HOUR)] = {'high': 106.0}
        self.evaluate(RUN + DAY)
        self.tap('1:aperta', RUN + DAY)
        self.assertEqual(self.buttons(self.evaluate(RUN + 2 * DAY)[1]), ['1:chiusa'])

    def test_la_sera_dell_ultima_candela_si_chiude(self):
        self.evaluate()
        self.assertIn('scade il 09/01 ore 22:00', self.tap('1:comprato', RUN)['text'])
        for day, texts in ((0, 1), (1, 1), (2, 2)):                       # comprata il 7, durata 2: ultima candela il 9
            out = self.closing(RUN + day * DAY + 14 * HOUR)
            self.assertEqual(len(out), texts)
        self.assertIn("un'operazione da chiudere", out[0]['text'])
        self.assertEqual(self.buttons(out[1]), ['1:scadenza'])
        self.assertEqual(self.buttons(self.evaluate(RUN + 3 * DAY)[1]), ['1:scadenza'])     # senza risposta si ripete
        evening = RUN + 2 * DAY + 14 * HOUR
        self.tap('1:scadenza', evening)
        self.assertEqual((self.store.get(1)['state'], self.store.get(1)['exit_time']), ('CHIUSA_SCADENZA', evening))
        self.assertIn('nessuna operazione da chiudere', self.closing(evening)[0]['text'])
        self.assertEqual(len(self.evaluate(RUN + 3 * DAY)), 1)

    def test_ora_di_chiusura_diversa(self):
        self.evaluate()
        for before, shown, texts in (('4', '09/01 ore 20:00', 2), ('0', '10/01 ore 00:00', 2), ('-8', '10/01 ore 08:00', 1)):
            with mock.patch.dict(os.environ, {'CLOSE_BEFORE': before}):
                self.assertIn(f'scade il {shown}', self.tap('1:comprato', RUN)['text'])
                self.assertEqual(len(self.closing(RUN + 2 * DAY + 12 * HOUR)), texts)

    def test_la_sera_con_limite_toccato_o_senza_risposta(self):
        self.evaluate()
        evening = RUN + 2 * DAY + 14 * HOUR
        out = self.closing(evening)
        self.assertEqual(len(out), 1)
        self.assertIn("non mi hai detto se l'hai comprata", out[0]['text'])
        self.tap('1:comprato', RUN)
        self.market.changes[('1h', RUN + DAY)] = {'high': 110.0}
        self.assertEqual(self.buttons(self.closing(evening)[1]), ['1:target', '1:scadenza'])
        with mock.patch.object(self.market, 'candles', side_effect=OSError), self.assertLogs('signal_desk', 'ERROR'):
            out = self.closing(evening)                                   # l'avviso arriva anche senza candele
        self.assertIn('non riesco a controllare', out[0]['text'])
        self.assertEqual(self.buttons(out[1]), ['1:scadenza'])

    def test_scadenza_al_prezzo_del_momento(self):
        self.evaluate()
        self.tap('1:comprato')
        day = RUN + 3 * DAY
        self.assertEqual(self.buttons(self.evaluate(day - DAY)[1]), ['1:chiusa'])
        self.assertEqual(self.buttons(self.evaluate(day)[1]), ['1:scadenza'])
        self.market.changes[('1h', day - HOUR)] = {'close': 97.0}
        self.tap('1:scadenza', day)
        self.assertEqual((self.store.rows[1]['state'], self.store.rows[1]['exit_price']), ('CHIUSA_SCADENZA', 97.0))

    def test_chiusura_registrata_anche_senza_candele(self):
        self.evaluate()
        self.tap('1:comprato')
        self.market.stale = {'AAA'}
        with self.assertLogs('signal_desk', 'WARNING'):
            reply = self.tap('1:chiusa')
        self.assertIn('chiusa da te, prezzo non disponibile', reply['text'])
        self.assertEqual((self.store.rows[1]['state'], self.store.rows[1]['exit_price']), ('CHIUSA_MANO', None))
        self.assertIn('1 chiuse\n#1 AAA: prezzo non disponibile', self.evaluate(RUN + 5 * DAY)[-1]['text'])

    def test_tasto_vecchio_o_doppio_non_cambia_nulla(self):
        self.evaluate()
        self.tap('1:scarto')
        self.assertIn('scartata', self.tap('1:comprato')['text'])
        self.assertEqual(self.store.rows[1]['state'], 'SCARTATA')


class LimitTrade(Base):
    def setUp(self):
        super().setUp()
        self.rules = {'AAA': [rule(entry_mode='limit', buy_delay_bar=2)]}

    def test_eseguito_e_confermato(self):
        self.assertIn('Limite di acquisto a <code>98</code>', self.evaluate()[1]['text'])
        self.tap('1:comprato')
        self.assertEqual(self.store.rows[1]['state'], 'IN_ATTESA')
        fill = RUN + 4 * HOUR
        self.market.changes[('1h', fill)] = {'low': 97.0}
        self.assertEqual(self.buttons(self.evaluate(RUN + DAY)[1]), ['1:eseguito', '1:attendi'])
        self.tap('1:eseguito', RUN + DAY)
        row = self.store.rows[1]
        self.assertEqual((row['state'], row['entry_time'], row['expires_at']), ('APERTA', fill, RUN + 3 * DAY))

    def test_prezzo_gia_sotto_il_limite_si_compra_a_mercato(self):
        self.market.changes[('1h', RUN - HOUR)] = {'close': 96.0}
        self.assertIn('A mercato, circa <code>96</code>', self.evaluate()[1]['text'])
        self.assertAlmostEqual(self.store.rows[1]['target_price'], 96 * 1.05)

    def test_comprata_ieri_e_gia_da_vendere(self):
        for target_h, high, expected in ((0, 100.0, ['1:scadenza']), (5, 110.0, ['1:target', '1:aperta'])):
            self.setUp()
            self.rules = {'AAA': [rule(entry_mode='limit', target_h=target_h, bars=(BAR, BAR + DAY))]}
            self.evaluate()
            self.tap('1:comprato')
            self.market.changes = {('1h', RUN + 2 * HOUR): {'low': 97.0}, ('1h', RUN + 5 * HOUR): {'high': high}}
            out = self.evaluate(RUN + DAY)
            self.assertNotIn('limite di vendita', out[1]['text'])
            self.assertNotIn('Limite di ordini superato', out[2]['text'])
            self.assertEqual(self.buttons(self.tap('1:eseguito', RUN + DAY)), expected)

    def test_mai_eseguito_si_annulla(self):
        self.evaluate()
        self.tap('1:comprato')
        self.assertEqual(self.evaluate(RUN + DAY)[1]['buttons'], [])
        self.assertEqual(self.buttons(self.evaluate(RUN + 2 * DAY)[1]), ['1:annullato', '1:eseguito'])
        self.tap('1:annullato', RUN + 2 * DAY)
        self.assertEqual(self.store.rows[1]['state'], 'SCADUTA')


class SameAsReplay(Base):
    """Il servizio e il replay della fase 0 devono raccontare la stessa operazione."""

    def compare(self, over, taps):
        self.rules = {'AAA': [rule(**over)]}
        self.evaluate()
        for data, now in taps:
            self.tap(data, now)
        self.market.now = RUN + 6 * DAY
        r = self.rules['AAA'][0]
        res = replay.replay_signal(replay.Hourly(self.market.candles('AAA', '1h')), BAR, 100.0, r)
        row = self.store.rows[1]
        self.assertEqual(row['entry_price'], res['entry'])
        self.assertEqual(row['exit_price'], res['exit'])
        self.assertAlmostEqual(messages.net(row), res['net'])
        return row, res

    def test_mercato_a_scadenza(self):
        row, res = self.compare({}, [('1:comprato', RUN), ('1:scadenza', RUN + 2 * DAY + 14 * HOUR)])
        self.assertEqual(row['exit_time'], res['end'])

    def test_limite_e_target(self):
        self.market.changes = {('1h', RUN + 2 * HOUR): {'low': 97.0}, ('1h', RUN + 30 * HOUR): {'high': 120.0}}
        self.compare({'entry_mode': 'limit'}, [('1:comprato', RUN), ('1:eseguito', RUN + DAY),
                                               ('1:target', RUN + 2 * DAY)])


class Weekly(Base):
    def test_solo_il_lunedi(self):
        self.evaluate()
        self.tap('1:comprato')
        self.tap('1:chiusa')
        monday = RUN + 5 * DAY
        self.assertIn('Settimana', self.evaluate(monday)[-1]['text'])
        self.assertIn('1 chiuse', self.evaluate(monday)[-1]['text'])
        self.assertNotIn('Settimana', self.evaluate(monday + DAY)[-1]['text'])


class Http(Base):
    def test_giro(self):
        client = create_app(lambda: self.store, self.market, lambda: (self.rules, []), lambda: RUN).test_client()
        self.assertEqual(client.get('/health').status_code, 200)
        self.assertEqual(len(client.post('/evaluate').get_json()['messages'][1]['buttons']), 2)
        self.assertIn('Stasera', client.post('/closing').get_json()['messages'][0]['text'])

    def test_i_flussi_n8n_chiamano_indirizzi_che_esistono(self):
        paths = {r.rule for r in create_app().url_map.iter_rules()}
        for name, cron in (('giro_quotidiano', '5 8 * * *'), ('chiusura_serale', '0 22 * * *')):
            with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'n8n', f'{name}.json'),
                      encoding='utf-8') as f:
                flow = json.load(f)
            nodes = {n['name']: n['parameters'] for n in flow['nodes']}
            self.assertIn(nodes['Valuta']['url'].split('}}')[-1], paths)
            self.assertIn(cron, json.dumps(nodes))
            self.assertEqual(flow['settings']['timezone'], 'Europe/Rome')
            self.assertLessEqual(set(flow['connections']), set(nodes))


class Bot(Base):
    def send(self, data, chat=42, fail=()):
        calls = []

        def call(method, **params):
            calls.append((method, params))
            if method in fail:
                raise OSError('rete')
        update = {'update_id': 1, 'callback_query': {'id': '7', 'data': data,
                                                     'message': {'message_id': 5, 'chat': {'id': chat}}}}
        with mock.patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '42'}):
            bot.handle(update, call, lambda: self.store, self.market, RUN)
        return calls

    def test_tocco_registrato_e_tasti_tolti(self):
        self.evaluate()
        edit, answer = self.send('1:comprato')
        self.assertEqual((edit[0], edit[1]['reply_markup']), ('editMessageText', {'inline_keyboard': []}))
        self.assertEqual(answer[0], 'answerCallbackQuery')
        self.assertEqual(self.store.rows[1]['state'], 'APERTA')

    def test_altra_chat_ignorata(self):
        self.evaluate()
        self.assertEqual(self.send('1:comprato', chat=999), [])
        self.assertEqual(self.store.rows[1]['state'], 'PROPOSTA')

    def test_errori_avvisano_senza_fermarsi(self):
        self.evaluate()
        with self.assertLogs('signal_desk.bot'):
            for bad in ('99:scarto', '1:boh', 'x'):
                self.assertTrue(self.send(bad)[0][1]['show_alert'])
            self.assertEqual(len(self.send('1:comprato', fail=('editMessageText',))), 2)
        self.assertEqual(self.store.rows[1]['state'], 'APERTA')


class Prices(unittest.TestCase):
    def test_formato(self):
        self.assertEqual([messages.price(v) for v in (103999.6, 1234567.0, 2.134567, 0.00001234567)],
                         ['<code>104000</code>', '<code>1234567</code>', '<code>2.13457</code>',
                          '<code>0.00001234567</code>'])


if __name__ == '__main__':
    unittest.main()
