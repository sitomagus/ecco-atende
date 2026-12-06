import io
import os
import re
import time
from zoneinfo import ZoneInfo
import psycopg2
from psycopg2.pool import PoolError, ThreadedConnectionPool

TZ_ATENDE = ZoneInfo("America/Sao_Paulo")

CATEGORIAS_ATENDE = {
    "sac": "🫧 SAC / Dúvidas",
    "pagamentos": "💳 Comprovante de Pagamento",
    "denuncia": "🛡️ Denúncia",
    "sugestao": "💡 Sugestão",
}

CATEGORIAS_CURTAS = {
    "sac": "🫧 SAC",
    "pagamentos": "💳 Pagamentos",
    "denuncia": "🛡️ Denúncia",
    "sugestao": "💡 Sugestão",
}

DB_POOL: ThreadedConnectionPool | None = None


class _PooledConn:
    def __init__(self, pool: ThreadedConnectionPool | None, conn, pooled: bool = True):
        self._pool = pool
        self._conn = conn
        self._pooled = pooled
        self._returned = False

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        if self._returned:
            return
        self._returned = True
        if not self._pooled or self._pool is None:
            try:
                self._conn.close()
            except Exception:
                pass
            return
        try:
            if self._conn.closed != 0:
                self._pool.putconn(self._conn, close=True)
            else:
                self._conn.rollback()
                self._pool.putconn(self._conn)
        except Exception:
            try:
                self._pool.putconn(self._conn, close=True)
            except Exception:
                pass


def init_pool():
    global DB_POOL
    if DB_POOL is None:
        dsn = os.environ["DATABASE_URL"].strip()
        DB_POOL = ThreadedConnectionPool(
            minconn=1,
            maxconn=4,
            dsn=dsn,
            connect_timeout=10,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
        )


def get_db():
    init_pool()
    for _ in range(3):
        try:
            conn = DB_POOL.getconn()
        except PoolError:
            time.sleep(0.15)
            continue

        try:
            if conn.closed != 0:
                DB_POOL.putconn(conn, close=True)
                continue
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.rollback()
            return _PooledConn(DB_POOL, conn, pooled=True)
        except Exception:
            try:
                DB_POOL.putconn(conn, close=True)
            except Exception:
                pass

    raw = psycopg2.connect(
        os.environ["DATABASE_URL"].strip(),
        connect_timeout=10,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )
    return _PooledConn(None, raw, pooled=False)


def criar_schema_sac():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sac_atendentes (
            user_id BIGINT PRIMARY KEY,
            identificador TEXT UNIQUE,
            ativo BOOLEAN NOT NULL DEFAULT TRUE,
            adicionado_por BIGINT,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS sac_tickets (
            id SERIAL PRIMARY KEY,
            cliente_id BIGINT NOT NULL,
            categoria TEXT NOT NULL DEFAULT 'sac',
            status TEXT NOT NULL DEFAULT 'aberto'
                CHECK (status IN ('aberto', 'em_atendimento', 'fechado')),
            atendente_id BIGINT REFERENCES sac_atendentes(user_id) ON DELETE SET NULL,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            aceito_em TIMESTAMPTZ,
            fechado_em TIMESTAMPTZ,
            fechado_por BIGINT
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_sac_ticket_cliente_ativo
            ON sac_tickets (cliente_id)
            WHERE status IN ('aberto', 'em_atendimento');

        CREATE UNIQUE INDEX IF NOT EXISTS idx_sac_ticket_atendente_ativo
            ON sac_tickets (atendente_id)
            WHERE status = 'em_atendimento' AND atendente_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS sac_mensagens (
            id SERIAL PRIMARY KEY,
            ticket_id INTEGER NOT NULL REFERENCES sac_tickets(id) ON DELETE CASCADE,
            autor_tipo TEXT NOT NULL CHECK (autor_tipo IN ('cliente', 'atendente', 'sistema')),
            autor_id BIGINT,
            autor_nome TEXT NOT NULL,
            midia_tipo TEXT NOT NULL DEFAULT 'text',
            file_id TEXT,
            conteudo TEXT NOT NULL DEFAULT '',
            origem_msg_id BIGINT,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        ALTER TABLE sac_mensagens
            ADD COLUMN IF NOT EXISTS origem_msg_id BIGINT;

        CREATE INDEX IF NOT EXISTS idx_sac_mensagens_ticket
            ON sac_mensagens (ticket_id, id);

        CREATE TABLE IF NOT EXISTS sac_msg_links (
            id SERIAL PRIMARY KEY,
            ticket_id INTEGER NOT NULL REFERENCES sac_tickets(id) ON DELETE CASCADE,
            cli_chat_id BIGINT NOT NULL,
            cli_msg_id BIGINT NOT NULL,
            atd_chat_id BIGINT NOT NULL,
            atd_msg_id BIGINT NOT NULL,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_sac_msg_links_cli
            ON sac_msg_links (cli_chat_id, cli_msg_id);

        CREATE INDEX IF NOT EXISTS idx_sac_msg_links_atd
            ON sac_msg_links (atd_chat_id, atd_msg_id);

        CREATE TABLE IF NOT EXISTS sac_config (
            chave TEXT PRIMARY KEY,
            valor TEXT NOT NULL
        );
    """)
    conn.commit()
    cur.close()
    conn.close()


def salvar_link_mensagem_sac(
    ticket_id: int,
    cli_chat_id: int,
    cli_msg_id: int,
    atd_chat_id: int,
    atd_msg_id: int,
):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sac_msg_links (ticket_id, cli_chat_id, cli_msg_id, atd_chat_id, atd_msg_id)
        VALUES (%s, %s, %s, %s, %s)
    """, (ticket_id, cli_chat_id, cli_msg_id, atd_chat_id, atd_msg_id))
    conn.commit()
    cur.close()
    conn.close()


def obter_destino_reacao_sac(chat_id: int, message_id: int) -> tuple[int, int] | None:
    """Dado um chat privado e message_id onde ocorreu uma reação, retorna (dest_chat_id, dest_msg_id)."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT l.cli_chat_id, l.cli_msg_id, l.atd_chat_id, l.atd_msg_id
        FROM sac_msg_links l
        JOIN sac_tickets t ON t.id = l.ticket_id
        WHERE t.status IN ('aberto', 'em_atendimento')
          AND (
              (l.cli_chat_id = %s AND l.cli_msg_id = %s)
              OR (l.atd_chat_id = %s AND l.atd_msg_id = %s)
          )
        ORDER BY l.id DESC
        LIMIT 1
    """, (chat_id, message_id, chat_id, message_id))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row:
        return None
    cli_chat_id, cli_msg_id, atd_chat_id, atd_msg_id = row
    if cli_chat_id == chat_id and cli_msg_id == message_id:
        return atd_chat_id, atd_msg_id
    return cli_chat_id, cli_msg_id


def salvar_config_sac(chave: str, valor: str):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sac_config (chave, valor)
        VALUES (%s, %s)
        ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor
    """, (chave, str(valor)))
    conn.commit()
    cur.close()
    conn.close()


def obter_config_sac(chave: str) -> str | None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT valor FROM sac_config WHERE chave = %s", (chave,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row[0] if row else None


def obter_perfil_jogador_ecco(user_id: int, fallback_username: str = "") -> tuple[str, str]:
    """Lê o apelido fixo e @username da tabela usuarios do Ecco-Mix no mesmo banco."""
    row = None
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT apelido, username FROM usuarios WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    except Exception:
        conn.rollback()
    finally:
        cur.close()
        conn.close()

    uname = (fallback_username or "").lstrip("@").strip()
    if row:
        apelido_db, uname_db = row
        if not uname and uname_db:
            uname = uname_db.lstrip("@").strip()
        if apelido_db and apelido_db.strip():
            return apelido_db.strip(), (f"@{uname}" if uname else "sem @")

    apelido_padrao = f"@{uname}" if uname else f"Mixer #{str(user_id)[-4:]}"
    return apelido_padrao, (f"@{uname}" if uname else "sem @")


def validar_identificador(texto: str) -> tuple[bool, str]:
    limpo = re.sub(r"\s+", " ", (texto or "").strip())
    if len(limpo) < 2 or len(limpo) > 24:
        return False, "O identificador precisa ter entre 2 e 24 caracteres."
    if any(ch in limpo for ch in ("@", "/", "<", ">")):
        return False, "Não use @, barras ou símbolos HTML no identificador."
    return True, limpo


def adicionar_atendente(user_id: int, adicionado_por: int) -> str | None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sac_atendentes (user_id, ativo, adicionado_por)
        VALUES (%s, TRUE, %s)
        ON CONFLICT (user_id) DO UPDATE
        SET ativo = TRUE, adicionado_por = EXCLUDED.adicionado_por
        RETURNING identificador
    """, (user_id, adicionado_por))
    ident = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return ident


def remover_atendente(user_id: int) -> bool:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM sac_tickets WHERE atendente_id = %s AND status = 'em_atendimento'", (user_id,))
    if cur.fetchone():
        cur.close()
        conn.close()
        return False
    cur.execute("UPDATE sac_atendentes SET ativo = FALSE WHERE user_id = %s", (user_id,))
    ok = cur.rowcount > 0
    conn.commit()
    cur.close()
    conn.close()
    return ok


def obter_atendente(user_id: int) -> dict | None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, identificador, ativo FROM sac_atendentes WHERE user_id = %s",
        (user_id,),
    )
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row or not row[2]:
        return None
    return {"user_id": row[0], "identificador": row[1], "ativo": row[2]}


def definir_identificador(user_id: int, identificador: str) -> tuple[bool, str]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT 1 FROM sac_atendentes WHERE LOWER(TRIM(identificador)) = LOWER(TRIM(%s)) AND user_id <> %s",
        (identificador, user_id),
    )
    if cur.fetchone():
        cur.close()
        conn.close()
        return False, "Esse identificador já está em uso por outro membro da equipe. Escolha outro."

    cur.execute(
        "UPDATE sac_atendentes SET identificador = %s WHERE user_id = %s AND ativo = TRUE",
        (identificador, user_id),
    )
    ok = cur.rowcount > 0
    conn.commit()
    cur.close()
    conn.close()
    return ok, (identificador if ok else "Você não está cadastrado como atendente ativo.")


def listar_atendentes_status() -> list[dict]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT a.user_id, a.identificador, t.id AS ticket_ativo
        FROM sac_atendentes a
        LEFT JOIN sac_tickets t
            ON t.atendente_id = a.user_id AND t.status = 'em_atendimento'
        WHERE a.ativo = TRUE
        ORDER BY a.identificador NULLS LAST, a.user_id
    """)
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"user_id": r[0], "identificador": r[1], "ticket_ativo": r[2]} for r in rows]


def listar_tickets_fila(categoria: str | None = None) -> list[dict]:
    """Lista tickets abertos na fila ou em atendimento, opcionalmente filtrados por categoria."""
    conn = get_db()
    cur = conn.cursor()
    if categoria and categoria != "todas":
        cur.execute("""
            SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id,
                   t.criado_em, a.identificador
            FROM sac_tickets t
            LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
            WHERE t.status IN ('aberto', 'em_atendimento') AND t.categoria = %s
            ORDER BY (t.status = 'aberto') DESC, t.id ASC
        """, (categoria,))
    else:
        cur.execute("""
            SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id,
                   t.criado_em, a.identificador
            FROM sac_tickets t
            LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
            WHERE t.status IN ('aberto', 'em_atendimento')
            ORDER BY (t.status = 'aberto') DESC, t.id ASC
        """)
    rows = cur.fetchall()
    cur.close()
    conn.close()

    resultado = []
    for r in rows:
        apelido, uname = obter_perfil_jogador_ecco(r[1])
        resultado.append({
            "id": r[0],
            "cliente_id": r[1],
            "categoria": r[2],
            "status": r[3],
            "atendente_id": r[4],
            "criado_em": r[5],
            "atendente_identificador": r[6],
            "apelido_cli": apelido,
            "user_cli": uname,
        })
    return resultado


def obter_ticket_por_id(ticket_id: int) -> dict | None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id,
               t.criado_em, a.identificador
        FROM sac_tickets t
        LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
        WHERE t.id = %s
    """, (ticket_id,))
    r = cur.fetchone()
    cur.close()
    conn.close()
    if not r:
        return None
    apelido, uname = obter_perfil_jogador_ecco(r[1])
    return {
        "id": r[0],
        "cliente_id": r[1],
        "categoria": r[2],
        "status": r[3],
        "atendente_id": r[4],
        "criado_em": r[5],
        "atendente_identificador": r[6],
        "apelido_cli": apelido,
        "user_cli": uname,
    }


def contar_fila_por_categoria() -> dict[str, int]:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT categoria, COUNT(*)
        FROM sac_tickets
        WHERE status = 'aberto'
        GROUP BY categoria
    """)
    contagem = {k: 0 for k in CATEGORIAS_ATENDE}
    for cat, total in cur.fetchall():
        contagem[cat] = total
    cur.close()
    conn.close()
    return contagem


def obter_ticket_cliente(cliente_id: int) -> dict | None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id, a.identificador
        FROM sac_tickets t
        LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
        WHERE t.cliente_id = %s AND t.status IN ('aberto', 'em_atendimento')
        LIMIT 1
    """, (cliente_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row:
        return None
    return {
        "id": row[0],
        "cliente_id": row[1],
        "categoria": row[2],
        "status": row[3],
        "atendente_id": row[4],
        "atendente_identificador": row[5] or "Ecco-Atende",
    }


def obter_ticket_atendente(atendente_id: int) -> dict | None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id, a.identificador
        FROM sac_tickets t
        JOIN sac_atendentes a ON a.user_id = t.atendente_id
        WHERE t.atendente_id = %s AND t.status = 'em_atendimento'
        LIMIT 1
    """, (atendente_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row:
        return None
    return {
        "id": row[0],
        "cliente_id": row[1],
        "categoria": row[2],
        "status": row[3],
        "atendente_id": row[4],
        "atendente_identificador": row[5] or "Ecco-Atende",
    }


def abrir_ticket(cliente_id: int, categoria: str, cliente_label: str) -> tuple[bool, dict]:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT id, categoria, status FROM sac_tickets
            WHERE cliente_id = %s AND status IN ('aberto', 'em_atendimento')
            FOR UPDATE
        """, (cliente_id,))
        existente = cur.fetchone()
        if existente:
            conn.rollback()
            return False, {"id": existente[0], "categoria": existente[1], "status": existente[2]}

        cur.execute("""
            INSERT INTO sac_tickets (cliente_id, categoria, status)
            VALUES (%s, %s, 'aberto')
            RETURNING id
        """, (cliente_id, categoria))
        ticket_id = cur.fetchone()[0]
        cat_nome = CATEGORIAS_ATENDE.get(categoria, categoria)
        cur.execute("""
            INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, conteudo)
            VALUES (%s, 'sistema', %s, 'SISTEMA', %s)
        """, (ticket_id, cliente_id, f"Ticket #{ticket_id} aberto por {cliente_label} ({cat_nome})."))
        conn.commit()
        return True, {"id": ticket_id, "categoria": categoria, "status": "aberto"}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def aceitar_ticket(ticket_id: int, atendente_id: int) -> tuple[bool, str, dict | None]:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT identificador, ativo FROM sac_atendentes WHERE user_id = %s FOR UPDATE",
            (atendente_id,),
        )
        atd = cur.fetchone()
        if not atd or not atd[1]:
            conn.rollback()
            return False, "Apenas membros ativos da equipe Ecco-Atende podem aceitar tickets.", None
        if not atd[0]:
            conn.rollback()
            return False, "Abra o privado do bot e defina seu identificador antes de atender.", None

        cur.execute(
            "SELECT id FROM sac_tickets WHERE atendente_id = %s AND status = 'em_atendimento' FOR UPDATE",
            (atendente_id,),
        )
        ocupado = cur.fetchone()
        if ocupado:
            conn.rollback()
            return False, f"Você já está atendendo o ticket #{ocupado[0]}. Encerre ou transfira antes de pegar outro.", None

        cur.execute(
            "SELECT id, cliente_id, categoria, status FROM sac_tickets WHERE id = %s FOR UPDATE",
            (ticket_id,),
        )
        tk = cur.fetchone()
        if not tk:
            conn.rollback()
            return False, "Ticket não encontrado.", None
        if tk[3] != "aberto":
            conn.rollback()
            return False, "Este ticket já foi assumido ou encerrado.", None

        cur.execute("""
            UPDATE sac_tickets
            SET status = 'em_atendimento', atendente_id = %s, aceito_em = NOW()
            WHERE id = %s
        """, (atendente_id, ticket_id))
        cur.execute("""
            INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, conteudo)
            VALUES (%s, 'sistema', %s, 'SISTEMA', %s)
        """, (ticket_id, atendente_id, f"Atendimento assumido por {atd[0]}."))
        conn.commit()
        return True, "OK", {
            "id": tk[0],
            "cliente_id": tk[1],
            "categoria": tk[2],
            "atendente_id": atendente_id,
            "identificador": atd[0],
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def transferir_ticket(
    ticket_id: int, atual_id: int, destino_id: int | None
) -> tuple[bool, str, dict | None]:
    conn = get_db()
    cur = conn.cursor()
    try:
        ids_lock = sorted({x for x in (atual_id, destino_id) if x is not None})
        cur.execute(
            "SELECT user_id, identificador, ativo FROM sac_atendentes WHERE user_id = ANY(%s) ORDER BY user_id FOR UPDATE",
            (ids_lock,),
        )
        mapa_atd = {r[0]: {"identificador": r[1], "ativo": r[2]} for r in cur.fetchall()}

        cur.execute(
            "SELECT id, cliente_id, categoria, status, atendente_id FROM sac_tickets WHERE id = %s FOR UPDATE",
            (ticket_id,),
        )
        tk = cur.fetchone()
        if not tk or tk[3] != "em_atendimento" or tk[4] != atual_id:
            conn.rollback()
            return False, "Você não é mais o responsável por este ticket.", None

        nome_atual = (mapa_atd.get(atual_id) or {}).get("identificador") or str(atual_id)

        if destino_id is None:
            cur.execute("""
                UPDATE sac_tickets
                SET status = 'aberto', atendente_id = NULL
                WHERE id = %s
            """, (ticket_id,))
            cur.execute("""
                INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, conteudo)
                VALUES (%s, 'sistema', %s, 'SISTEMA', %s)
            """, (ticket_id, atual_id, f"Ticket devolvido para a fila por {nome_atual}."))
            conn.commit()
            return True, "OK", {
                "id": tk[0],
                "cliente_id": tk[1],
                "categoria": tk[2],
                "novo_atendente_id": None,
                "novo_identificador": None,
            }

        dest = mapa_atd.get(destino_id)
        if not dest or not dest["ativo"] or not dest["identificador"]:
            conn.rollback()
            return False, "O atendente escolhido não está disponível.", None

        cur.execute(
            "SELECT id FROM sac_tickets WHERE atendente_id = %s AND status = 'em_atendimento' FOR UPDATE",
            (destino_id,),
        )
        if cur.fetchone():
            conn.rollback()
            return False, f"{dest['identificador']} já está atendendo outro ticket no momento.", None

        cur.execute(
            "UPDATE sac_tickets SET atendente_id = %s WHERE id = %s",
            (destino_id, ticket_id),
        )
        cur.execute("""
            INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, conteudo)
            VALUES (%s, 'sistema', %s, 'SISTEMA', %s)
        """, (ticket_id, atual_id, f"Ticket transferido de {nome_atual} para {dest['identificador']}."))
        conn.commit()
        return True, "OK", {
            "id": tk[0],
            "cliente_id": tk[1],
            "categoria": tk[2],
            "novo_atendente_id": destino_id,
            "novo_identificador": dest["identificador"],
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def registrar_mensagem_sac(
    ticket_id: int,
    autor_tipo: str,
    autor_id: int | None,
    autor_nome: str,
    conteudo: str,
    midia_tipo: str = "text",
    file_id: str | None = None,
    origem_msg_id: int | None = None,
):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo, origem_msg_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """, (ticket_id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo or "", origem_msg_id))
    conn.commit()
    cur.close()
    conn.close()


def listar_mensagens_ticket(ticket_id: int, limite: int | None = None) -> list[dict]:
    conn = get_db()
    cur = conn.cursor()
    if limite:
        cur.execute("""
            SELECT autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo, origem_msg_id, criado_em
            FROM (
                SELECT id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo, origem_msg_id, criado_em
                FROM sac_mensagens
                WHERE ticket_id = %s
                ORDER BY id DESC
                LIMIT %s
            ) sub
            ORDER BY id ASC
        """, (ticket_id, limite))
    else:
        cur.execute("""
            SELECT autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo, origem_msg_id, criado_em
            FROM sac_mensagens
            WHERE ticket_id = %s
            ORDER BY id ASC
        """, (ticket_id,))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [
        {
            "autor_tipo": r[0],
            "autor_id": r[1],
            "autor_nome": r[2],
            "midia_tipo": r[3],
            "file_id": r[4],
            "conteudo": r[5],
            "origem_msg_id": r[6],
            "criado_em": r[7],
        }
        for r in rows
    ]


def encerrar_ticket_e_gerar_txt(
    ticket_id: int, encerrado_por: int, papel_encerramento: str
) -> tuple[bool, dict | None, io.BytesIO | None, str]:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id,
                   t.criado_em, t.aceito_em, a.identificador
            FROM sac_tickets t
            LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
            WHERE t.id = %s
            FOR UPDATE OF t
        """, (ticket_id,))
        tk = cur.fetchone()
        if not tk or tk[3] == "fechado":
            conn.rollback()
            return False, None, None, ""

        cur.execute("""
            UPDATE sac_tickets
            SET status = 'fechado', fechado_em = NOW(), fechado_por = %s
            WHERE id = %s
            RETURNING fechado_em
        """, (encerrado_por, ticket_id))
        fechado_em = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, conteudo)
            VALUES (%s, 'sistema', %s, 'SISTEMA', %s)
        """, (ticket_id, encerrado_por, f"Ticket encerrado por {papel_encerramento}."))

        cur.execute("""
            SELECT autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo, criado_em
            FROM sac_mensagens
            WHERE ticket_id = %s
            ORDER BY id ASC
        """, (ticket_id,))
        msgs = cur.fetchall()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    apelido_cli, user_cli = obter_perfil_jogador_ecco(tk[1])
    cat_nome = CATEGORIAS_ATENDE.get(tk[2], tk[2])
    criado_fmt = tk[5].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")
    aceito_fmt = tk[6].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S") if tk[6] else "Não assumido"
    fechado_fmt = fechado_em.astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")

    linhas = [
        "====================================================",
        f"ECCO-ATENDE · HISTÓRICO DO TICKET #{tk[0]:04d}",
        "====================================================",
        f"Assunto: {cat_nome}",
        f"Jogador: {apelido_cli} ({user_cli}) | ID: {tk[1]}",
        f"Último atendente: {tk[7] or 'Nenhum'} | ID: {tk[4] or '-'}",
        f"Aberto em: {criado_fmt}",
        f"Aceito em: {aceito_fmt}",
        f"Fechado em: {fechado_fmt} (por {papel_encerramento})",
        "----------------------------------------------------",
        "",
    ]

    anexos_registrados = []
    for autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo, criado_em in msgs:
        ts = criado_em.astimezone(TZ_ATENDE).strftime("%d/%m %H:%M:%S")
        if autor_tipo == "sistema":
            linhas.append(f"[{ts}] [SISTEMA] {conteudo}")
        else:
            tag = "JOGADOR" if autor_tipo == "cliente" else "EQUIPE"
            anexo = f" [{midia_tipo.upper()}]" if midia_tipo != "text" else ""
            if midia_tipo != "text" and file_id:
                anexos_registrados.append((ts, tag, autor_nome, autor_id, midia_tipo, file_id, conteudo or ""))
            texto_msg = conteudo if conteudo else "(sem legenda)"
            linhas.append(f"[{ts}] [{tag}] {autor_nome} (ID {autor_id}){anexo}: {texto_msg}")

    if anexos_registrados:
        linhas.extend([
            "",
            "----------------------------------------------------",
            "MÍDIAS / ANEXOS ENVIADOS NO ATENDIMENTO:",
            "----------------------------------------------------",
        ])
        for idx_m, (ts_m, tag_m, nome_m, id_m, tipo_m, fid_m, leg_m) in enumerate(anexos_registrados, 1):
            leg_txt = f" | Legenda: {leg_m}" if leg_m else ""
            linhas.append(f"{idx_m}. [{ts_m}] [{tag_m}] {nome_m} (ID {id_m}) — Tipo: {tipo_m.upper()}{leg_txt} | FileID: {fid_m}")

    conteudo_txt = "\n".join(linhas) + "\n"
    buf = io.BytesIO(conteudo_txt.encode("utf-8"))
    slug_cli = re.sub(r"[^a-zA-Z0-9_-]", "", apelido_cli)[:18] or "jogador"
    nome_arquivo = f"eccoatende_{tk[0]:04d}_{slug_cli}.txt"
    buf.name = nome_arquivo
    buf.seek(0)

    info = {
        "id": tk[0],
        "cliente_id": tk[1],
        "atendente_id": tk[4],
        "categoria": tk[2],
        "apelido_cli": apelido_cli,
        "user_cli": user_cli,
        "atendente_nome": tk[7] or "Nenhum",
    }
    return True, info, buf, nome_arquivo
