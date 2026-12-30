# signal-desk: processo operativo e architettura

> Stato: le fasi 0 e 1 sono scritte; la fase 2 è ancora piano. Installazione e uso nel README.

## Obiettivo

Operare **a mano** su regole 1d estratte con forgedge. Ogni mattina un messaggio Telegram dice cosa comprare e a che
prezzo mettere il limite di vendita, e cosa fare sulle operazioni aperte. L'utente tocca solo dei tasti: non scrive e
non copia nulla.

Fuori perimetro: ordini automatici, allineamento delle candele, modifiche a QHF.

Principio: **keep simple BUT smart** (vedi `CLAUDE.md`).

## Processo operativo

### Ogni 3 mesi: estrazione
1. Un comando sul server, nel container di `signal_desk`, fa girare forge sulle candele.
2. Il report mostra per ogni regola i risultati fuori campione e il replay "come si opera" (vedi Fase 0).
3. L'utente attiva le regole che lo convincono (`scripts.activate`), che finiscono nella cartella `strategies/`. Le operazioni già aperte restano con la loro regola.

### Ogni giorno alle 8:05 (Europe/Rome)
1. n8n chiama `signal_desk`.
2. Prima le operazioni aperte: target toccato, scadenza, limite di acquisto eseguito o scaduto.
3. Poi i nuovi segnali, calcolati sulla candela 1d chiusa alle 00:00 UTC.
4. n8n manda i messaggi su Telegram, **anche quando non c'è nulla da fare**: il silenzio vuol dire guasto.

### Ogni sera alle 22 (Europe/Rome)
n8n chiama `/closing`: le operazioni aperte che scadono con la candela 1d di oggi, da chiudere subito invece che alle 8 del
giorno dopo. Se l'utente non risponde, il giro del mattino ripete l'avviso. Il messaggio arriva anche quando non c'è nulla da
chiudere. L'ora è `CLOSE_BEFORE`, in ore prima della mezzanotte di Roma; estrazione e analisi del portafoglio simulano la stessa
uscita. I report senza `close_before` in `run.json` sono di quando si chiudeva alle 8 del giorno dopo.

### I messaggi (valori di fantasia)

Un messaggio per ogni decisione. I tasti portano il numero dell'operazione, quindi ingresso e uscita si abbinano da
soli. Dopo il tocco il messaggio si aggiorna e i tasti spariscono.

| Caso | Messaggio | Tasti |
|---|---|---|
| Nuovo segnale | "#12 COMPRA BTCUSDC a mercato, circa 100.000. Limite di vendita a 104.000. Scade il 21/01" | Comprato · Scarto |
| Target toccato | "#12: il prezzo ha superato 104.000, il limite dovrebbe essere eseguito" | Venduta · Ancora aperta |
| Scadenza | "#12 scaduta: annulla il limite e vendi a mercato" | Venduta |
| Aperta, niente da fare | "#12: limite di vendita 104.000, scade il 21/01" | Ho chiuso #12 |

- Se l'utente non tocca nulla, il giorno dopo gli stessi tasti vengono riproposti. Una proposta senza risposta conta fra
  le operazioni in corso di quel simbolo.
- Regole con ingresso a limite: in più "il limite di acquisto risulta eseguito, confermi?" oppure "scaduto, annullalo".
- Il lunedì: riepilogo delle operazioni chiuse.

## Regole operative

| Tema | Decisione |
|---|---|
| Mercato | spot, solo long, coppie in USDC, ordini su Bybit EU |
| Candele | Bybit globale (come in QHF): lo storico EU è troppo corto, i prezzi quasi coincidono |
| Importo | lo decide l'utente quando apre; non è in configurazione né nel messaggio |
| Concorrenza | limite di N operazioni in corso per simbolo (`MAX_PER_SYMBOL`, 1 se non indicato). Oltre il limite il segnale arriva lo stesso, con l'avviso "limite di ordini superato": decide l'utente. N si sceglie con `limits.csv` |
| Più regole sullo stesso simbolo | un solo segnale al giorno, dalla regola con l'expectancy fuori campione migliore |
| Stop loss | nessuno in questa fase |
| Prezzo di riferimento | chiusura dell'ultima candela 1h al momento del messaggio |
| Limite di vendita | riferimento × (1 + `sell_pct`), inserito subito dopo l'acquisto |
| Scadenza | quella della regola (`target_h`); la chiusura si propone al primo giro utile |
| Timeframe | solo 1d |

I prezzi registrati sono **teorici**: misurano la regola, non il saldo del conto.

## Architettura

```mermaid
flowchart LR
    C[(candele 1d e 1h)] --> SD
    S[(simboli)] --> SD
    R[strategie attive<br/>strategies/] --> SD
    N8N[n8n] -->|"mattina /evaluate, sera /closing"| SD[signal_desk]
    SD <--> P[(positions)]
    N8N -->|messaggi| TG[Telegram]
    SD -->|legge i tocchi| TG
```

### Sorgenti, in sola lettura
`signal_desk` dipende da due tabelle con nome configurabile, non da QHF:

| Tabella | Colonne richieste | Nel nostro caso |
|---|---|---|
| candele | `symbol, timeframe, open_time, close_time, open, high, low, close, volume` | `candle` di QHF |
| simboli | `symbol` | `symbols` di QHF, senza filtri |

- Tenere allineate le candele `1d` e `1h` è compito di chi produce la tabella (QHF).
- Se le candele di un simbolo non sono aggiornate, il simbolo viene saltato e segnalato nel messaggio.
- Storico disponibile: dal 2022.

### Stato
Schema `signal_desk` sul MySQL di QHF, con un utente dedicato: completo sul proprio schema, solo `SELECT` sulle due
tabelle sorgente. **Una tabella**, `positions`, una riga per operazione:

| Campo | Contenuto |
|---|---|
| `id` | il numero che compare nei messaggi |
| `symbol`, `rule_id`, `bar_time` | il segnale (unico per simbolo e candela) |
| `state` | `PROPOSTA`, `IN_ATTESA` (limite di acquisto inserito), `APERTA`, `CHIUSA_TARGET`, `CHIUSA_SCADENZA`, `CHIUSA_MANO`, `SCARTATA`, `SCADUTA` (limite mai eseguito) |
| `entry_*` | tipo di ordine, prezzo, istante, validità del limite di acquisto |
| `target_price`, `expires_at` | uscita prevista |
| `exit_price`, `exit_time` | uscita |

Gli istanti sono in millisecondi UTC, come nelle candele. La riga contiene tutto ciò che serve a chiudere l'operazione:
cambiare le strategie non tocca quelle aperte.

### Servizio
| Endpoint | Uso |
|---|---|
| `GET /health` | servizio vivo |
| `POST /evaluate` | valuta operazioni aperte e nuovi segnali, restituisce i messaggi con i tasti |
| `POST /closing` | operazioni aperte da chiudere stasera |

Il servizio non è esposto su internet: lo chiama solo n8n, sulla rete Docker.

### n8n
Due flussi pronti da importare in `n8n/`, mattina e sera: a orario chiamano il servizio e inviano i messaggi. Se la chiamata
fallisce, mandano un messaggio di errore.

### Tasti
Il container `signal_desk_bot` chiede a Telegram i nuovi tocchi, li registra e aggiorna il messaggio. Accetta solo la chat
dell'utente. Usa solo connessioni in uscita, quindi non serve esporre nulla né configurare webhook.

### Estrazione
`scripts/mine_rules.py` (uso nel README):
- discovery fino al 2025, verifica sul 2026;
- solo long, `target_hit_col="high"`;
- catalogo per simbolo: evento e parametri di ogni regola, più un `manifest.yaml` con versione di forgedge e
  statistiche.

Le strategie attive stanno in `strategies/`, tre file ciascuna: evento, parametri e ricetta KPI. Il servizio legge solo
quelle, e per ognuna calcola i soli indicatori della sua ricetta: aggiungerne una non tocca le altre.

`scripts/portfolio.py` rigioca le strategie attive con il motore del servizio (`scripts/simulation.py`): stesso limite per
titolo, stesse precedenze e scadenze. Mostra rendimento, discesa e capitale impegnato, la composizione a cascata di rendimento e
discesa e come cambierebbe il profilo aggiungendo o togliendo una regola.

Quando più strategie dello stesso titolo scattano lo stesso giorno, il servizio propone solo quella con il walk-forward più
alto (`engine.best_signal`). Vale fra le strategie di un titolo: quelle di titoli diversi non si influenzano.

Criteri per entrare nel catalogo: almeno 20 trade fuori campione, expectancy positiva al netto delle fee, non
duplicata. In più, nell'holdout rigiocato con una operazione alla volta: rendimento medio positivo e almeno 10 operazioni.
Chi non passa resta nel report ma non entra nel catalogo.

Nel repository restano le cartelle per regole e report, con il contenuto escluso da git.

## Fasi

| Fase | Contenuto | Si passa oltre quando |
|---|---|---|
| 0 | estrazione 1d e replay "come si opera" | c'è almeno una regola che convince |
| 1 | servizio, tabella, flussi n8n, tasti | alcune settimane di messaggi corretti |
| 2 | lettura del conto, report per tarare lo stop, dashboard Grafana | — |

**Replay "come si opera" (fase 0).** Il backtest compra all'apertura delle 00:00 UTC e cerca il target dal giorno dopo.
L'utente compra alle 8 di Roma e il limite è attivo subito. Le regole si rigiocano con queste condizioni, usando le
candele 1h, e si confrontano con il backtest. Se il vantaggio non regge, l'alternativa è spostare l'ora di taglio
della giornata.

### Fase 2: lettura del conto
Chiave API di **sola lettura** e un tasto "recupera stato". Legge le **esecuzioni** (acquisti e vendite avvenuti) e gli
ordini aperti:
- prezzi veri di entrata e uscita;
- chiusura riconosciuta da qualunque vendita eseguita, limite o mercato, senza inseguire gli annullamenti;
- avviso se un'operazione aperta non ha il limite di vendita.

Da risolvere prima: se sullo stesso conto opera anche QHF, i suoi ordini si confondono con quelli manuali.

## Rischio principale
In 1d i campioni sono piccoli. La fase 0 può concludersi con "nessuna regola convince": è un esito valido.
