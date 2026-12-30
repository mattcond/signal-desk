# signal-desk

Ogni mattina un messaggio Telegram dice cosa comprare, a che prezzo mettere il limite di vendita e cosa fare sulle
operazioni aperte, secondo regole giornaliere estratte con forgedge. Gli ordini li esegui tu; al programma rispondi
con dei tasti. Processo e architettura: [`docs/architettura.md`](docs/architettura.md).

## Installazione

**1. Database.** Uno schema per signal-desk e un utente che legge solo le due tabelle sorgente:
candele 1d e 1h (`symbol, timeframe, open_time, close_time, open, high, low, close, volume`) e simboli (`symbol`).

```sql
CREATE DATABASE signal_desk;
CREATE USER 'signal_desk'@'%' IDENTIFIED BY '...';
GRANT ALL ON signal_desk.* TO 'signal_desk'@'%';
GRANT SELECT ON <schema>.candle  TO 'signal_desk'@'%';
GRANT SELECT ON <schema>.symbols TO 'signal_desk'@'%';
```

**2. Servizio.**

```bash
cp .env.example .env      # e compilarlo
docker compose up -d --build
docker compose exec signal_desk python -m scripts.mine_rules --dry-run    # controlla database e candele
```

**3. n8n.** Importare `n8n/giro_quotidiano.json` (alle 8:05) e `n8n/chiusura_serale.json` (alle 22), poi in ciascuno:
- nel nodo *Configurazione* scrivere `chat_id` e l'indirizzo del servizio (nome del container e porta 8000);
- nei nodi Telegram scegliere le credenziali del bot;
- attivare il flusso.

**4. Tasti.** Li ascolta il container `signal_desk_bot`, con il token e la chat indicati in `.env`. Usa solo connessioni in
uscita. Il bot non deve avere un webhook: nessun flusso n8n attivo con un *Telegram Trigger* sullo stesso bot.

## Uso

**Ogni tre mesi: le regole.**

```bash
docker compose exec signal_desk python -m scripts.mine_rules
```

I parametri si passano da riga di comando (`--help`) **oppure** da un file, non insieme:

```bash
cp config/mining.example.yaml config/mining.yaml      # e modificarlo
docker compose exec signal_desk python -m scripts.mine_rules --config config/mining.yaml
```

Nel file ci sono anche gli indicatori della KPI Table e le soglie di forgedge, che da riga di comando non si possono
cambiare. Con `--config` si possono aggiungere solo `--suggest-config`, `--dry-run`, che controlla file e candele, e `--list-kpi`, che stampa i
nomi dei KPI costruiti da quella configurazione, da usare in `kpi.lags`.

Prima di cambiare timeframe, `--suggest-config` conta gli eventi che forgedge genera sul train e propone `min_tpm`,
`dispersion_margin`, `walk_steps` e `walk_months`, senza estrarre nulla. Dice con quali soglie ci sono dati a sufficienza, non
quali guadagnano.

`--timeframe 4h` cerca le regole su candele più brevi, da 1h a 12h: se la tabella non le ha, si compongono dalle 1h. Periodi,
durate e orizzonti diventano numeri di candele. Il servizio gira una volta al giorno, quindi queste regole si possono studiare
ma non attivare. `--min-tpm` dice quante volte al mese deve scattare una regola, con `--tpm-mode ranged` anche al massimo;
`--dispersion-margin` quanto le attivazioni possono addensarsi in pochi mesi.

Con `--walk-steps 4` l'estrazione viene rifatta anticipando l'holdout di sei mesi alla volta (`--walk-months`), e il report
mostra con un simbolo per passo dove ogni regola veniva già estratta (`scripts.report <run> --sort steps`): `–·◧■` è un passo
saltato, uno in cui non c'era, uno con una regola simile, e l'ultimo. Una regola che torna a ogni passo
è stabile, non per questo guadagnerà. Il tempo cresce con i passi; quelli con meno di `min_train_bars` candele vengono saltati.

Per provare una configurazione e poter tornare indietro:

```bash
docker compose exec signal_desk python -m scripts.mine_rules --backup-config      # config/backup/mining_<data-ora>.yaml
docker compose exec signal_desk python -m scripts.mine_rules --restore-config     # elenca le copie
docker compose exec signal_desk python -m scripts.mine_rules --restore-config 20260101-090000
```

Il ripristino sovrascrive `config/mining.yaml`; se il file attuale non è in nessuna copia, prima lo salva. Per un altro file
si aggiunge `--config`.

Senza Docker, per esempio da un altro computer, `uv` non legge `.env` da solo e va indicato:

```bash
uv run --env-file .env python -m scripts.mine_rules      # dal database: DB_HOST deve essere raggiungibile da qui
uv run python -m scripts.mine_rules --csv candle.csv.gz  # da un export delle candele: .env non serve
```

Per leggere i risultati nel terminale:

```bash
docker compose exec signal_desk python -m scripts.report                    # elenco delle estrazioni
docker compose exec signal_desk python -m scripts.report <run>              # riepilogo e regole nel catalogo
docker compose exec signal_desk python -m scripts.report <run> --years      # rendimenti anno per anno
docker compose exec signal_desk python -m scripts.report <run> --rule DOGEUSDC-12592   # dettaglio di una regola
```

Gli stessi dati sono nei file:

- `reports/<run>/<simbolo>/rules.csv`: per ogni regola il walk-forward di forge, il backtest (`bt_`), il replay "come si
  opera" sugli stessi segnali (`op_`) e con una operazione alla volta (`one_`), prima (`is_`) e dopo (`ho_`) l'inizio
  dell'holdout.
- `reports/<run>/<simbolo>/limits.csv`: lo stesso replay con al massimo 1, 2, 3 e infinite operazioni insieme. Serve a
  scegliere `MAX_PER_SYMBOL` in `.env`; `tot` e `dd` sono in multipli dell'importo di una operazione, `max_open` è
  quante ne servono insieme.
- `rules/<run>/mining.yaml`: la configurazione con cui è stata eseguita. Per ripeterla: `mine_rules --config` con quel file.
  Riusando lo stesso `run_id` con una configurazione diversa la nuova diventa `mining_2.yaml`.
- `rules/<run>/<simbolo>/`: il catalogo dell'estrazione. Contiene solo le regole positive e con almeno 10 operazioni
  nell'holdout (`--min-holdout-trades`; `--no-holdout-filter` per averle tutte): le altre restano in `rules.csv`, con
  `exported` falso. È un veto, non una garanzia.

**Le strategie attive** sono quelle nella cartella `strategies/`, tre file ciascuna: l'evento (`.pkl`), i parametri
(`.yaml`) e i soli indicatori che le servono (`.kpi_recipe.json`). Il servizio legge solo questa cartella.

```bash
docker compose exec signal_desk python -m scripts.activate <run> SUIUSDC-15293 --name SUI-3    # attiva una regola
docker compose exec signal_desk python -m scripts.activate                             # elenco, in ordine di precedenza
```

- Per spegnerne una, togliere i suoi tre file dalla cartella. Vale dal giro successivo, senza riavvii, e le operazioni
  già aperte non cambiano.
- Ogni strategia calcola i propri indicatori: aggiungerne una non richiede di modificare le altre.
- `scripts.activate --trades` rigioca le strategie presenti in `strategies/` e riscrive `strategies/trades.csv`: le operazioni
  simulate di ognuna, da sola e nel portafoglio. Va rilanciato dopo aver copiato o tolto dei file a mano; se non è allineato,
  l'elenco lo segnala.
- Una regola si indica con titolo e ultime cifre: le cifre da sole possono ripetersi su più titoli della stessa estrazione.
- Si possono anche copiare a mano i tre file scritti da forgedge, con lo stesso nome. Senza `walk_forward_expectancy` nel
  `.yaml`, la strategia cede la precedenza alle altre dello stesso titolo.

**Il portafoglio** nel suo insieme, rigiocato con il motore del servizio:

```bash
docker compose exec signal_desk python -m scripts.portfolio                      # profilo, vantaggio, composizione, correlazioni
docker compose exec signal_desk python -m scripts.portfolio --extended           # anche perché ogni strategia serve, o no
docker compose exec signal_desk python -m scripts.portfolio --add <run>:SUIUSDC-15293    # una regola porta vantaggio? se no, perché?
docker compose exec signal_desk python -m scripts.portfolio --without SUI-1      # o togliendola
```

`--add` accetta anche il percorso dei tre file di una regola, senza estensione, e si può ripetere: ogni candidata è
confrontata da sola e tutte insieme. Sotto il confronto c'è il dettaglio del portafoglio modificato. Non attiva nulla.

I `.pkl` eseguono codice quando vengono letti: usare solo regole estratte da te.

**Ogni giorno: nulla da lanciare.** Il messaggio arriva alle 8:05, anche quando non ci sono segnali. Se non arriva,
qualcosa è fermo. Alle 22 ne arriva un altro con le operazioni che scadono quel giorno, da chiudere subito; se non rispondi,
la mattina dopo viene ripetuto. L'ora si cambia con `CLOSE_BEFORE` in `.env` (ore prima della mezzanotte di Roma) e nel
flusso; `scripts.portfolio --close-before 4` mostra prima come cambierebbero i risultati, e `close_before` fa lo stesso per
l'estrazione. Per provarlo subito, eseguire a mano il flusso *giro quotidiano* in n8n: ripeterlo non duplica i
segnali.

## Sviluppo

```bash
uv run python -m pytest tests                                                # crea da solo l'ambiente
uv pip compile pyproject.toml --python-version 3.12 --universal --upgrade -o requirements.txt    # aggiorna le versioni
```

Le dipendenze si dichiarano in `pyproject.toml`; `requirements.txt` ne fissa le versioni e lo genera uv.

Con una versione nuova di forgedge le strategie estratte con la precedente vengono saltate, finché non si verifica che
diano gli stessi segnali e non la si aggiunge a `SAME_SIGNALS` in `signal_desk/catalog.py`.
