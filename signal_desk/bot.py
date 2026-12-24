"""
Ascolta i tasti di Telegram: chiede a Telegram se ce ne sono di nuovi (long polling) e registra il tocco.

Usa solo connessioni in uscita: nessun webhook, nessun indirizzo pubblico. Avvio: python -m signal_desk.bot
"""

import json
import logging
import os
import time
import urllib.error
import urllib.request

from signal_desk import engine
from signal_desk.clock import now_ms
from signal_desk.store import Store

log = logging.getLogger('signal_desk.bot')
WAIT_S = 50            # quanto Telegram tiene aperta la richiesta se non ci sono tocchi
RETRY_S = 10


def telegram(method, **params):
    """Una chiamata al Bot API. Gli errori non riportano l'indirizzo, che contiene il token."""
    url = f"{os.environ['TELEGRAM_API_URL'].rstrip('/')}/bot{os.environ['TELEGRAM_TOKEN']}/{method}"
    request = urllib.request.Request(url, json.dumps(params).encode(), {'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=WAIT_S + 15) as response:
        return json.load(response)['result']


def handle(update, call, store, source, now):
    """Registra un tocco e aggiorna il messaggio. I tocchi da altre chat si ignorano."""
    tap = update.get('callback_query') or {}
    chat = str(tap.get('message', {}).get('chat', {}).get('id'))
    if chat != os.environ['TELEGRAM_CHAT_ID'].strip():
        return
    try:
        position_id, _, action = tap['data'].partition(':')
        reply = engine.act(store(), source, int(position_id), action, now)
    except Exception:
        log.exception('tocco non registrato')
        call('answerCallbackQuery', callback_query_id=tap['id'], show_alert=True,
             text='Non registrato: riprova fra poco')
        return
    log.info('tocco %s registrato', tap['data'])
    keyboard = [[{'text': b['text'], 'callback_data': b['data']} for b in reply['buttons']]] if reply['buttons'] else []
    for method, params in (
            ('editMessageText', {'chat_id': chat, 'message_id': tap['message']['message_id'], 'text': reply['text'],
                                 'parse_mode': 'HTML', 'reply_markup': {'inline_keyboard': keyboard}}),
            ('answerCallbackQuery', {'callback_query_id': tap['id']})):
        try:                                         # il tocco è già registrato: un errore qui non lo annulla
            call(method, **params)
        except Exception as e:
            log.warning('%s non riuscito: %s', method, e)


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    missing = [v for v in ('TELEGRAM_API_URL', 'TELEGRAM_TOKEN', 'TELEGRAM_CHAT_ID') if not os.environ.get(v)]
    if missing:
        raise SystemExit(f"variabili d'ambiente mancanti: {', '.join(missing)} (vedi .env.example)")
    log.info('in ascolto dei tasti')
    offset = 0
    while True:
        try:
            for update in telegram('getUpdates', offset=offset, timeout=WAIT_S, allowed_updates=['callback_query']):
                offset = update['update_id'] + 1
                handle(update, telegram, Store, engine.Source, now_ms())
        except urllib.error.HTTPError as e:
            log.error({401: 'token non valido', 404: 'token non valido',
                       409: 'il bot è usato altrove: disattivare il flusso n8n con il Telegram Trigger'}
                      .get(e.code, f'Telegram risponde {e.code}'))
            time.sleep(RETRY_S)
        except Exception as e:
            log.error('Telegram non raggiungibile: %s', e)
            time.sleep(RETRY_S)


if __name__ == '__main__':
    main()
