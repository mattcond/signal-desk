# signal-desk

## Prima di ogni push: niente host né password

- Controllare tutto ciò che si sta per pubblicare: file, output dei notebook e ogni commit non ancora sul remoto.
- Non pubblicare password, token, chiavi API o stringhe di connessione con credenziali.
- Non pubblicare indirizzi di server (IP o nomi di dominio). È ammesso solo `localhost`.
- I valori veri stanno in variabili d'ambiente o in un file `.env` escluso da git; negli esempi usare segnaposto.
- Se la verifica trova qualcosa, fermarsi e avvisare, senza riportare il valore.

## Keep simple BUT smart

- Tutto quello che si sviluppa deve funzionare in modo semplice.
- Prima di scrivere codice, cercare cosa esiste già (QHF, forgedge, n8n, MySQL) e riusarlo il più possibile.
- Aggiungere un componente solo se senza di esso il processo operativo non funziona.
