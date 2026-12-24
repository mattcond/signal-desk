"""La tabella `positions`: una riga per operazione, dal segnale alla chiusura. Istanti in millisecondi UTC."""

from signal_desk.data import execute, query

ACTIVE = ('PROPOSTA', 'IN_ATTESA', 'APERTA')
CLOSED = ('CHIUSA_TARGET', 'CHIUSA_SCADENZA', 'CHIUSA_MANO')

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id              INT AUTO_INCREMENT PRIMARY KEY,
    symbol          VARCHAR(50)  NOT NULL,
    rule_id         VARCHAR(100) NOT NULL,
    bar_time        BIGINT       NOT NULL COMMENT 'apertura della candela 1d del segnale',
    state           VARCHAR(20)  NOT NULL,
    entry_mode      VARCHAR(10)  NOT NULL COMMENT 'market o limit',
    entry_price     DOUBLE       NOT NULL COMMENT 'prezzo teorico',
    entry_time      BIGINT       NOT NULL,
    entry_deadline  BIGINT       NULL     COMMENT 'solo limit: fine validità dell ordine di acquisto',
    target_price    DOUBLE       NOT NULL COMMENT 'limite di vendita',
    target_h        INT          NOT NULL,
    expires_at      BIGINT       NOT NULL,
    checked_from    BIGINT       NOT NULL COMMENT 'da qui si cerca il tocco del prezzo',
    fee             DOUBLE       NOT NULL,
    exit_price      DOUBLE       NULL,
    exit_time       BIGINT       NULL,
    UNIQUE KEY one_signal_per_bar (symbol, bar_time),
    KEY by_state (state)
)
"""


class Store:
    def __init__(self):
        execute(SCHEMA)

    def active(self):
        return query("SELECT * FROM positions WHERE state IN %s ORDER BY id", (ACTIVE,))

    def get(self, position_id):
        rows = query("SELECT * FROM positions WHERE id = %s", (position_id,))
        return rows[0] if rows else None

    def has_signal(self, symbol, bar_time):
        return bool(query("SELECT id FROM positions WHERE symbol = %s AND bar_time = %s", (symbol, bar_time)))

    def closed_since(self, when):
        return query("SELECT * FROM positions WHERE state IN %s AND exit_time >= %s ORDER BY exit_time",
                     (CLOSED, when))

    def insert(self, row):
        columns = list(row)
        _, new_id = execute(f"INSERT INTO positions ({', '.join(columns)}) "
                            f"VALUES ({', '.join(['%s'] * len(columns))})", [row[c] for c in columns])
        return new_id

    def update(self, position_id, expected_state, **changes):
        """Cambia la riga solo se è ancora nello stato atteso: due tocchi sullo stesso tasto valgono uno."""
        touched, _ = execute(f"UPDATE positions SET {', '.join(f'{c} = %s' for c in changes)} "
                             "WHERE id = %s AND state = %s", [*changes.values(), position_id, expected_state])
        return bool(touched)
