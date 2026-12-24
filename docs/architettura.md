# Piano: segnali manuali 1d (forge → n8n → Telegram)

> Solo architettura e intenzioni: nessun codice. Le scelte aperte sono in fondo.

## Obiettivo

Operare **a mano** su regole 1d estratte con forgedge. Ogni giorno, a candela chiusa, un messaggio Telegram dice se
aprire, come, e cosa fare sulle posizioni già aperte.

Fuori perimetro: ordini automatici, chiavi dell'exchange, modifiche al live di QHF.

## Scelta di fondo

n8n **orchestra**, non calcola. La valutazione sta in un piccolo servizio Python (`signal_desk`) che usa forgedge,
perché la regola va rigiocata con `EventCandidate.apply`: riscrivere soglie e indicatori in n8n produrrebbe segnali
diversi da quelli testati.

`signal_desk` vive in un **repository a parte**, con il suo container sulla stessa rete Docker di n8n e la sua versione
fissata di forgedge. Non dipende dal codice di QHF. Usa lo **stesso server MySQL**, in uno **schema dedicato**, e legge le candele già
storicizzate da QHF.

## Flusso

```mermaid
flowchart LR
    subgraph OFF["Offline, lanciato a mano (mensile o trimestrale)"]
        D1[M1 Dati] --> EX[M2 Estrazione] --> CAT[(M3 Catalogo regole)]
    end
    subgraph ON["Ogni giorno"]
        N8N[M7 n8n<br/>00:10 UTC] --> API[M6 API] --> EV[M4 Valutatore]
        EV --> PL[M5 Piano operativo] --> API --> N8N --> TG[Telegram]
    end
    QHF[(MySQL<br/>QHF: candle)] --> D1
    D1 --> EV
    CAT --> EV
    PL <--> ST[(MySQL<br/>schema signal_desk)]
```

## Moduli

### M1 — Dati
- **Non importa nulla**: legge dalla tabella `candle` di QHF le candele 1d **chiuse** (chiusura 00:00 UTC).
- Estrazione e valutazione hanno così la stessa fonte, quella del `market_data_exchange` di QHF.
- Lo storico e l'aggiornamento restano compito di QHF. Servono, una volta, le candele `1d` dei simboli scelti (se
  mancano: in QHF, `scripts.load_candles <data> --timeframe 1d --force`) e, ogni giorno, il loro allineamento (vedi M7).
- Dipendenza da rispettare: se cambia lo schema di `candle`, va adeguato M1.
- La valutazione ricalcola sempre dalla stessa data di inizio usata in estrazione: con dati 1d sono poche migliaia di
  righe, e spariscono i problemi di warm-up di EMA e finestre mobili.
- Si ferma se mancano barre o se l'ultima chiusa non è quella di ieri.

### M2 — Estrazione
- Script offline: candele → KPI Table → `forge()` su 1D → `export_rules`.
- **Non riusare `scripts/mine_rules.py` di QHF così com'è**: è tarato sull'1h. Chiede 2000 barre di train e 500 di holdout
  (quasi 7 anni in 1d) e una frequenza di 4–10 episodi al mese.
- Il preset 1D di forgedge può rifiutare uno storico di 2–3 anni (`oos_span_too_short`). Preset e frequenza minima
  vanno scelti sui dati, non ereditati.
- Solo regole **long** (spot).
- `target_hit_col="high"`: il backtest considera preso il target quando il prezzo lo **tocca**, come fa un ordine
  limite di vendita lasciato sul book. Il default (`close`) descrive un'altra operatività.

### M3 — Catalogo regole
Un "pacchetto" per ogni estrazione, immutabile:

| File | Contenuto |
|---|---|
| `<alpha_id>.pkl` | evento, da `export_rules` |
| `<alpha_id>.yaml` | parametri operativi, da `export_rules` |
| `manifest.yaml` | versione di forgedge, fonte e data di inizio dei dati, `target_hit_col`, `buy_price_anchor`, statistiche OOS, `enabled` per regola |

- `target_hit_col` e `buy_price_anchor` **non** sono nel YAML esportato: li deve salvare M2.
- Una regola entra in uso solo se la abiliti a mano nel manifest.
- Il servizio rifiuta un pacchetto creato con una versione diversa di forgedge. I pickle si caricano solo se prodotti
  da noi.

### M4 — Valutatore
- Input: catalogo + candele. Output: per ogni regola `attiva` / `non attiva` sull'ultima barra chiusa.
- Funzione pura, senza stato: la stessa data dà lo stesso risultato. Si può rigiocare un giorno passato.
- Una regola che va in errore è segnalata nel messaggio e non ferma le altre.

### M5 — Piano operativo e stato
Traduce le attivazioni in **azioni**:

| Azione | Quando | Contenuto |
|---|---|---|
| `APRI` | evento attivo e nessuna posizione sul simbolo | market o limite, prezzo, importo, validità dell'ordine |
| `METTI_TP` | dal giorno dopo l'eseguito | limite di vendita a `entrata × (1 + sell_pct)` |
| `CHIUDI` | scadenza dell'holding (`target_h`) | vendita a mercato, annulla il TP |
| `ANNULLA` | limite non eseguito entro `buy_delay_bar` | cancella l'ordine |

- **Una posizione per simbolo.** Il backtest ne apre una a ogni barra attiva; a mano non ha senso.
- Più regole attive sullo stesso simbolo danno **un solo** messaggio: comanda quella con expectancy OOS migliore, le
  altre sono riportate come concordi.
- Importo: capitale fisso per operazione, da configurazione.
- Il TP parte dal giorno dopo l'eseguito perché il backtest non lo cerca sulla barra di fill.
- **Le regole non hanno stop loss**: forgedge non lo simula. Il messaggio riporta la perdita peggiore storica. Se ne
  metti uno, stai operando una strategia diversa da quella testata.
- Stato su MySQL (vedi sotto): segnali emessi e posizioni, senza duplicati per `(simbolo, data barra)`.
- Fase 1: le posizioni sono **teoriche** (si assume che tu abbia seguito il messaggio). Fase 2: conferma da Telegram
  con i tuoi prezzi veri.

#### Database
- Schema `signal_desk` sul server MySQL di QHF, con un utente dedicato.
- Permessi dell'utente: completi sullo schema `signal_desk`, **solo `SELECT`** sulla tabella `candle` di QHF, nient'altro
  (`GRANT SELECT ON qhf_db.candle`, con il nome di `DATABASE_NAME`).
- Il servizio crea e aggiorna le proprie tabelle; `init_db` di QHF non le conosce.
- Connessione da variabili d'ambiente proprie (`.env` di `signal_desk`).

| Tabella | Contenuto |
|---|---|
| `runs` | una riga per valutazione: data barra, esito, errori |
| `signals` | attivazioni per regola: unica su `(alpha_id, bar_date)` |
| `actions` | azioni emesse: unica su `(symbol, bar_date, type)` |
| `positions` | posizioni e ordini in attesa (teorici in fase 1) |

Il catalogo delle regole (M3) resta su file.

### M6 — API

| Endpoint | Uso |
|---|---|
| `GET /health` | servizio vivo, catalogo caricato |
| `POST /evaluate` | `{date?, dry_run?}` → azioni del giorno |
| `GET /positions` | posizioni e ordini in attesa |
| `GET /rules` | regole del catalogo e stato |
| `POST /actions/{id}/ack` | fase 2: eseguito / saltato, prezzo |

Risposta di `/evaluate` (valori di fantasia):

```json
{
  "bar_date": "2027-01-14",
  "status": "ok",
  "actions": [
    {
      "id": "BTCUSDC-20270114-APRI",
      "type": "APRI",
      "symbol": "BTCUSDC",
      "order": "market",
      "reference_price": 100000.0,
      "amount": 150.0,
      "sell_pct": 0.04,
      "exit_by": "2027-01-21T00:00:00Z",
      "rules": ["ALPHA-..."]
    }
  ],
  "message": "testo già pronto per Telegram"
}
```

Il testo lo compone il servizio, così n8n si limita a inoltrarlo.

### M7 — n8n
1. Schedule: ogni giorno alle 00:10 UTC.
2. Allinea le candele con l'endpoint di QHF già esistente: `GET /api/v1/data/align_candles?timeframes=1d&days=3`
   (riguarda i simboli con `is_active = 1`).
3. `POST /evaluate`, con 3 tentativi.
4. Telegram: invia `message`.
5. Error workflow: se la chiamata fallisce, messaggio Telegram di errore.

Il messaggio arriva **anche quando non c'è nulla da fare** ("nessun segnale, 2 posizioni aperte"): il silenzio deve
voler dire guasto.

## Esempio di messaggio (valori di fantasia)

```
🟢 APRI  BTCUSDC  (barra 14/01)
Ordine: MARKET adesso (riferimento 100 000)
Importo: 150 USDC
Da domani: limite di vendita a +4% sul tuo prezzo di entrata
Se non preso: vendi a mercato il 21/01 alle 00:00 UTC
Stop: nessuno (peggior trade storico -9,3%)
Regola: ALPHA-… | OOS 38 trade, win 61% | PARTIAL-EDGE
```

## Fasi

| Fase | Contenuto | Si passa oltre quando |
|---|---|---|
| 0 | M1 + M2 + M3: estrazione 1d su pochi simboli | c'è almeno una regola che accetti di operare |
| 1 | M4–M7, posizioni teoriche | 2–4 settimane di messaggi coerenti con il replay |
| 2 | conferme da Telegram, posizioni reali | — |
| 3 | confronto periodico regole vs mercato (`RuleDiscovery` sulle barre nuove) | — |

## Rischio principale

Non è tecnico. In 1d i campioni sono piccoli: pochi trade per regola, verdetti spesso `PARTIAL-EDGE`, holdout
debole. La fase 0 può concludersi con "nessuna regola convince", ed è un esito valido. Parti con importi piccoli.

## Deciso

- Codice in questo repository (non in QHF né in forgedge).
- Database: stesso server MySQL di QHF, schema dedicato.
- Candele: lette dalla tabella `candle` di QHF, in sola lettura.

## Da decidere

1. **Simboli**: quali? (proposta: BTCUSDC, ETHUSDC e due o tre che già segui)
2. **Importo per operazione** e numero massimo di posizioni insieme.
3. **Conferme da Telegram** subito o in fase 2 (proposta: fase 2).
