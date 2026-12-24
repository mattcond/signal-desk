# signal-desk

Segnali giornalieri da regole estratte con forgedge, da eseguire a mano.
Processo e architettura: [`docs/architettura.md`](docs/architettura.md).

## Fase 0: estrazione delle regole

Serve un database con due tabelle, in sola lettura: le candele 1d e 1h
(`symbol, timeframe, open_time, close_time, open, high, low, close, volume`) e i simboli (`symbol`).

```bash
cp .env.example .env      # compilare; dal container, DB_HOST è il nome del server sulla rete Docker
docker build -t signal_desk .
docker run --rm --env-file .env --network <rete> \
    -v "$PWD/rules:/app/rules" -v "$PWD/reports:/app/reports" \
    signal_desk python -m scripts.mine_rules --dry-run    # controlla solo i dati
```

Senza `--dry-run` estrae le regole di tutti i simboli (`--symbol` per sceglierli). Opzioni: `--help`.
Sugli esempi di forgedge, con 4 core, un simbolo richiede circa un minuto e mezzo.

Risultati:

- `reports/<run>/<simbolo>/rules.csv`: per ogni regola il walk-forward di forge, il backtest (`bt_`), il replay
  "come si opera" sugli stessi segnali (`op_`) e con una operazione alla volta (`one_`), prima (`is_`) e dopo (`ho_`)
  l'inizio dell'holdout;
- `rules/<run>/<simbolo>/manifest.yaml`: il catalogo. Le regole nascono con `enabled: false`: si abilitano a mano.

I test: `python -m pytest tests`.
