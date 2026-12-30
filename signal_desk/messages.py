"""Testi e tasti dei messaggi Telegram (HTML). Il tasto porta `<id>:<azione>`, al massimo due tasti per messaggio."""

from signal_desk.clock import DAY_MS, close_before, close_time_ms, day_start, local


OVER_LIMIT = 'Limite di ordini superato'


def price(value):
    """Prezzo con 6 cifre significative, toccabile per copiarlo: 104000, 2.13457, 0.0123457."""
    digits = f"{value:.6g}"
    if 'e' in digits:
        digits = f"{value:.12f}".rstrip('0').rstrip('.') if value < 1 else f"{value:.0f}"
    return f"<code>{digits}</code>"


def when(ms):
    return local(ms).strftime('%d/%m ore %H:%M')


def closes(p):
    """Quando va chiusa: CLOSE_BEFORE ore prima della mezzanotte che precede `expires_at`."""
    return when(close_time_ms(day_start(p['expires_at']) - DAY_MS, close_before()))


def message(text, position_id=None, *buttons):
    return {'text': text, 'buttons': [{'text': label, 'data': f'{position_id}:{action}'} for label, action in buttons]}


def title(p):
    return f"#{p['id']} {p['symbol']}"


def proposal(p, reminder=False, over_limit=None):
    head = f"🟢 <b>{title(p)}: COMPRA</b>"
    if reminder:
        head = f"❔ <b>{title(p)}</b>: non mi hai detto se l'hai comprata"
    if over_limit:
        head += f"\n⚠️ {OVER_LIMIT}: hai già {over_limit} in corso su {p['symbol']}"
    if p['entry_mode'] == 'market':
        entry, done = f"A mercato, circa {price(p['entry_price'])}", '✅ Comprata'
    else:
        entry = f"Limite di acquisto a {price(p['entry_price'])}, valido fino al {when(p['entry_deadline'])}"
        done = '✅ Limite inserito'
    follow = 'Poi' if p['entry_mode'] == 'market' else 'Quando è eseguito,'
    return message(f"{head}\n{entry}\n{follow} metti il limite di vendita a {price(p['target_price'])}\n"
                   f"Scadenza: {closes(p)}", p['id'], (done, 'comprato'), ('❌ Scarto', 'scarto'))


def entry_filled(p, ending):
    follow = '' if ending else f"\nSe è così, metti il limite di vendita a {price(p['target_price'])}"
    return message(f"📥 <b>{title(p)}</b>\nIl limite di acquisto a {price(p['entry_price'])} dovrebbe essere eseguito"
                   + follow, p['id'], ('✅ Sì, comprata', 'eseguito'), ('Non ancora', 'attendi'))


def entry_expired(p):
    return message(f"⌛ <b>{title(p)}</b>\nIl limite di acquisto a {price(p['entry_price'])} è scaduto: annullalo",
                   p['id'], ('✅ Annullato', 'annullato'), ("L'ho comprata", 'eseguito'))


def waiting(p):
    return message(f"⏳ {title(p)}: limite di acquisto a {price(p['entry_price'])} in attesa "
                   f"fino al {when(p['entry_deadline'])}")


def target_hit(p):
    return message(f"🎯 <b>{title(p)}</b>\nIl prezzo ha superato {price(p['target_price'])}: "
                   "il limite di vendita dovrebbe essere eseguito",
                   p['id'], ('✅ Sì, venduta', 'target'), ('Ancora aperta', 'aperta'))


def expired(p, touched):
    text = f"⏰ <b>{title(p)}: SCADUTA</b>\n"
    if touched:
        return message(text + f"Il prezzo ha superato {price(p['target_price'])}: controlla se il limite è già "
                       "eseguito. Altrimenti annullalo e vendi a mercato",
                       p['id'], ('✅ Venduta al limite', 'target'), ('✅ Venduta a mercato', 'scadenza'))
    return message(text + "Annulla il limite di vendita e vendi a mercato", p['id'], ('✅ Venduta', 'scadenza'))


def open_position(p):
    return message(f"📌 {title(p)}\nLimite di vendita {price(p['target_price'])}, scade il {closes(p)}",
                   p['id'], (f"Ho chiuso #{p['id']}", 'chiusa'))


def header(now, proposals, open_count, notes):
    signals = 'Nessun segnale' if not proposals else 'Un nuovo segnale' if proposals == 1 \
        else f'{proposals} nuovi segnali'
    lines = [f"📋 <b>{local(now).strftime('%d/%m')}</b> · {signals} · operazioni in corso: {open_count}"]
    return message('\n'.join(lines + [f"⚠️ {n}" for n in notes]))


def evening(now, count, notes):
    closing = 'nessuna operazione da chiudere' if not count else "un'operazione da chiudere" if count == 1 \
        else f'{count} operazioni da chiudere'
    return message('\n'.join([f"🌙 <b>{local(now).strftime('%d/%m')}</b> · Stasera {closing}"] + [f"⚠️ {n}" for n in notes]))


def net(p):
    """Rendimento teorico al netto delle fee; None se alla chiusura mancava il prezzo."""
    return None if p['exit_price'] is None else p['exit_price'] / p['entry_price'] - 1.0 - 2.0 * p['fee']


def weekly(closed):
    if not closed:
        return message("🗓 <b>Settimana</b>: nessuna operazione chiusa")
    nets = [n for n in map(net, closed) if n is not None]
    summary = f", {sum(n > 0 for n in nets)} in utile, media {sum(nets) / len(nets):+.2%}" if nets else ''
    lines = [f"{title(p)}: {'prezzo non disponibile' if net(p) is None else format(net(p), '+.2%')}" for p in closed]
    return message(f"🗓 <b>Settimana</b>: {len(closed)} chiuse{summary}\n" + '\n'.join(lines)
                   + "\n<i>Prezzi teorici, fee incluse</i>")


OUTCOME = {
    'IN_ATTESA': '⏳ {t}: limite di acquisto inserito',
    'APERTA': '📌 {t}: aperta. Limite di vendita {target}, scade il {expires}',
    'SCARTATA': '❌ {t}: scartata',
    'SCADUTA': '⌛ {t}: mai comprata, limite annullato',
    'CHIUSA_TARGET': '✅ {t}: venduta al limite, {net}',
    'CHIUSA_SCADENZA': '✅ {t}: venduta alla scadenza, {net}',
    'CHIUSA_MANO': '✅ {t}: chiusa da te, {net}',
}


def outcome(p):
    """Il testo che sostituisce il messaggio dopo il tocco."""
    result = 'prezzo non disponibile' if net(p) is None else f"{net(p):+.2%} (teorico, fee incluse)"
    return message(OUTCOME[p['state']].format(t=title(p), target=price(p['target_price']),
                                              expires=closes(p), net=result))
