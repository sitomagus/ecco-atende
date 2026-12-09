import base64
from datetime import datetime
import html as html_lib
import io
import os
import re
import time
from zoneinfo import ZoneInfo
import psycopg2
from psycopg2.pool import PoolError, ThreadedConnectionPool

TZ_ATENDE = ZoneInfo("America/Sao_Paulo")

TOLERANCIA_INATIVIDADE_SEG = 300  # 5 minutos
INTERVALO_AVISO_INATIVIDADE_SEG = 60  # 1 minuto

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

CATEGORIAS_SLUG = {
    "sac": "SAC_Duvidas",
    "pagamentos": "Comprovante_Pagamento",
    "denuncia": "Denuncia",
    "sugestao": "Sugestao",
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
            queue_chat_id BIGINT,
            queue_msg_id BIGINT,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            aceito_em TIMESTAMPTZ,
            fechado_em TIMESTAMPTZ,
            fechado_por BIGINT
        );

        ALTER TABLE sac_tickets
            ADD COLUMN IF NOT EXISTS queue_chat_id BIGINT;
        ALTER TABLE sac_tickets
            ADD COLUMN IF NOT EXISTS queue_msg_id BIGINT;
        ALTER TABLE sac_tickets
            ADD COLUMN IF NOT EXISTS cli_ctrl_msg_id BIGINT;
        ALTER TABLE sac_tickets
            ADD COLUMN IF NOT EXISTS atd_ctrl_msg_id BIGINT;
        ALTER TABLE sac_tickets
            ADD COLUMN IF NOT EXISTS aguardando_cliente_desde TIMESTAMPTZ;
        ALTER TABLE sac_tickets
            ADD COLUMN IF NOT EXISTS avisos_inatividade INTEGER NOT NULL DEFAULT 0;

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
            reply_to_msg_id BIGINT,
            reply_autor TEXT,
            reply_trecho TEXT,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        ALTER TABLE sac_mensagens
            ADD COLUMN IF NOT EXISTS origem_msg_id BIGINT;
        ALTER TABLE sac_mensagens
            ADD COLUMN IF NOT EXISTS reply_to_msg_id BIGINT;
        ALTER TABLE sac_mensagens
            ADD COLUMN IF NOT EXISTS reply_autor TEXT;
        ALTER TABLE sac_mensagens
            ADD COLUMN IF NOT EXISTS reply_trecho TEXT;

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


def formatar_trecho_reply(midia_tipo: str, conteudo: str, limite: int = 220) -> str:
    rotulos = {
        "photo": "🖼️ Foto",
        "document": "📄 Documento",
        "video": "🎬 Vídeo",
        "voice": "🎤 Mensagem de voz",
        "audio": "🎧 Áudio",
        "animation": "🎞️ GIF",
        "sticker": "💠 Sticker",
    }
    txt = re.sub(r"\s+", " ", (conteudo or "").strip())
    if midia_tipo == "text" or not midia_tipo:
        base = txt or "Mensagem"
    elif midia_tipo == "sticker":
        base = f"💠 Sticker {txt}".strip()
    else:
        prefixo = rotulos.get(midia_tipo, f"📎 {midia_tipo}")
        base = f"{prefixo}: {txt}" if txt else prefixo

    if len(base) > limite:
        return base[: limite - 1].rstrip() + "…"
    return base


def salvar_msg_fila_ticket(ticket_id: int, chat_id: int, message_id: int):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        UPDATE sac_tickets
        SET queue_chat_id = %s, queue_msg_id = %s
        WHERE id = %s
    """, (chat_id, message_id, ticket_id))
    conn.commit()
    cur.close()
    conn.close()


def obter_ctrl_msg_ticket(ticket_id: int, papel: str) -> int | None:
    col = "cli_ctrl_msg_id" if papel == "cliente" else "atd_ctrl_msg_id"
    conn = get_db()
    cur = conn.cursor()
    cur.execute(f"SELECT {col} FROM sac_tickets WHERE id = %s", (ticket_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row[0] if row else None


def salvar_ctrl_msg_ticket(ticket_id: int, papel: str, message_id: int | None):
    col = "cli_ctrl_msg_id" if papel == "cliente" else "atd_ctrl_msg_id"
    conn = get_db()
    cur = conn.cursor()
    cur.execute(f"UPDATE sac_tickets SET {col} = %s WHERE id = %s", (message_id, ticket_id))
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


def obter_contexto_reply_sac(ticket_id: int, chat_id: int, reply_msg_id: int) -> dict | None:
    """Resolve o destino no chat da outra ponta e os metadados da mensagem respondida."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT cli_chat_id, cli_msg_id, atd_chat_id, atd_msg_id
        FROM sac_msg_links
        WHERE ticket_id = %s
          AND (
              (cli_chat_id = %s AND cli_msg_id = %s)
              OR (atd_chat_id = %s AND atd_msg_id = %s)
          )
        ORDER BY id DESC
        LIMIT 1
    """, (ticket_id, chat_id, reply_msg_id, chat_id, reply_msg_id))
    link = cur.fetchone()

    dest_chat_id = None
    dest_msg_id = None
    candidatos_origem = [reply_msg_id]

    if link:
        cli_chat_id, cli_msg_id, atd_chat_id, atd_msg_id = link
        if cli_chat_id == chat_id and cli_msg_id == reply_msg_id:
            dest_chat_id = atd_chat_id
            dest_msg_id = atd_msg_id
        else:
            dest_chat_id = cli_chat_id
            dest_msg_id = cli_msg_id
        candidatos_origem = list(dict.fromkeys([cli_msg_id, atd_msg_id]))

    cur.execute("""
        SELECT id, autor_tipo, autor_id, autor_nome, midia_tipo, conteudo, origem_msg_id
        FROM sac_mensagens
        WHERE ticket_id = %s
          AND origem_msg_id = ANY(%s)
          AND autor_tipo <> 'sistema'
        ORDER BY id DESC
        LIMIT 1
    """, (ticket_id, candidatos_origem))
    orig = cur.fetchone()
    cur.close()
    conn.close()

    if not link and not orig:
        return None

    reply_autor = None
    reply_trecho = None
    origem_msg_id = None

    if orig:
        _, autor_tipo, autor_id, autor_nome, midia_tipo, conteudo, origem_msg_id = orig
        if autor_tipo == "cliente" and autor_id:
            apelido_cli, _ = obter_perfil_jogador_ecco(autor_id)
            reply_autor = apelido_cli
        else:
            reply_autor = autor_nome
        reply_trecho = formatar_trecho_reply(midia_tipo, conteudo)

    return {
        "dest_chat_id": dest_chat_id,
        "dest_msg_id": dest_msg_id,
        "origem_msg_id": origem_msg_id,
        "reply_autor": reply_autor,
        "reply_trecho": reply_trecho,
    }


def obter_destino_reacao_sac(chat_id: int, message_id: int) -> tuple[int, int] | None:
    """Dado um chat privado e message_id onde ocorreu uma reação, retorna (dest_chat_id, dest_msg_id)."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT l.cli_chat_id, l.cli_msg_id, l.atd_chat_id, l.atd_msg_id,
               t.id, t.cliente_id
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
    if not row:
        cur.close()
        conn.close()
        return None

    cli_chat_id, cli_msg_id, atd_chat_id, atd_msg_id, ticket_id, cliente_id = row
    if chat_id == cliente_id:
        cur.execute("""
            UPDATE sac_tickets
            SET aguardando_cliente_desde = NULL, avisos_inatividade = 0
            WHERE id = %s AND status = 'em_atendimento'
        """, (ticket_id,))
        conn.commit()

    cur.close()
    conn.close()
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
               t.criado_em, a.identificador, t.queue_chat_id, t.queue_msg_id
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
        "queue_chat_id": r[7],
        "queue_msg_id": r[8],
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
            "SELECT id, cliente_id, categoria, status, queue_chat_id, queue_msg_id FROM sac_tickets WHERE id = %s FOR UPDATE",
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
            SET status = 'em_atendimento',
                atendente_id = %s,
                aceito_em = NOW(),
                aguardando_cliente_desde = NOW(),
                avisos_inatividade = 0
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
            "queue_chat_id": tk[4],
            "queue_msg_id": tk[5],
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
                SET status = 'aberto',
                    atendente_id = NULL,
                    aguardando_cliente_desde = NULL,
                    avisos_inatividade = 0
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

        cur.execute("""
            UPDATE sac_tickets
            SET atendente_id = %s,
                aguardando_cliente_desde = NOW(),
                avisos_inatividade = 0
            WHERE id = %s
        """, (destino_id, ticket_id))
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
    reply_to_msg_id: int | None = None,
    reply_autor: str | None = None,
    reply_trecho: str | None = None,
):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sac_mensagens (
            ticket_id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id,
            conteudo, origem_msg_id, reply_to_msg_id, reply_autor, reply_trecho
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (
        ticket_id,
        autor_tipo,
        autor_id,
        autor_nome,
        midia_tipo,
        file_id,
        conteudo or "",
        origem_msg_id,
        reply_to_msg_id,
        reply_autor,
        reply_trecho,
    ))

    if autor_tipo == "atendente":
        cur.execute("""
            UPDATE sac_tickets
            SET aguardando_cliente_desde = NOW(), avisos_inatividade = 0
            WHERE id = %s AND status = 'em_atendimento'
        """, (ticket_id,))
    elif autor_tipo == "cliente":
        cur.execute("""
            UPDATE sac_tickets
            SET aguardando_cliente_desde = NULL, avisos_inatividade = 0
            WHERE id = %s AND status = 'em_atendimento'
        """, (ticket_id,))

    conn.commit()
    cur.close()
    conn.close()


def listar_mensagens_ticket(ticket_id: int, limite: int | None = None) -> list[dict]:
    conn = get_db()
    cur = conn.cursor()
    if limite:
        cur.execute("""
            SELECT id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo,
                   origem_msg_id, reply_to_msg_id, reply_autor, reply_trecho, criado_em
            FROM (
                SELECT id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo,
                       origem_msg_id, reply_to_msg_id, reply_autor, reply_trecho, criado_em
                FROM sac_mensagens
                WHERE ticket_id = %s
                ORDER BY id DESC
                LIMIT %s
            ) sub
            ORDER BY id ASC
        """, (ticket_id, limite))
    else:
        cur.execute("""
            SELECT id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo,
                   origem_msg_id, reply_to_msg_id, reply_autor, reply_trecho, criado_em
            FROM sac_mensagens
            WHERE ticket_id = %s
            ORDER BY id ASC
        """, (ticket_id,))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [
        {
            "id": r[0],
            "autor_tipo": r[1],
            "autor_id": r[2],
            "autor_nome": r[3],
            "midia_tipo": r[4],
            "file_id": r[5],
            "conteudo": r[6],
            "origem_msg_id": r[7],
            "reply_to_msg_id": r[8],
            "reply_autor": r[9],
            "reply_trecho": r[10],
            "criado_em": r[11],
        }
        for r in rows
    ]


def verificar_inatividade_tickets() -> dict:
    """Verifica tickets em atendimento aguardando resposta do cliente.
    Retorna {'avisos': [...], 'expirados': [...]}."""
    conn = get_db()
    cur = conn.cursor()
    avisos_para_enviar: list[dict] = []
    tickets_expirados: list[int] = []

    try:
        cur.execute("""
            SELECT id, cliente_id, atendente_id, avisos_inatividade,
                   EXTRACT(EPOCH FROM (NOW() - aguardando_cliente_desde)) AS segs_sem_resposta
            FROM sac_tickets
            WHERE status = 'em_atendimento'
              AND aguardando_cliente_desde IS NOT NULL
              AND EXTRACT(EPOCH FROM (NOW() - aguardando_cliente_desde)) >= %s
            FOR UPDATE SKIP LOCKED
        """, (INTERVALO_AVISO_INATIVIDADE_SEG,))
        rows = cur.fetchall()

        max_avisos = (TOLERANCIA_INATIVIDADE_SEG // INTERVALO_AVISO_INATIVIDADE_SEG) - 1  # 4 avisos (1, 2, 3, 4 min)

        for ticket_id, cliente_id, atendente_id, avisos_atual, segs in rows:
            segs_float = float(segs or 0)
            if segs_float >= TOLERANCIA_INATIVIDADE_SEG:
                tickets_expirados.append(ticket_id)
                continue

            alvo_aviso = min(max_avisos, int(segs_float // INTERVALO_AVISO_INATIVIDADE_SEG))
            if alvo_aviso > (avisos_atual or 0):
                cur.execute("""
                    UPDATE sac_tickets
                    SET avisos_inatividade = %s
                    WHERE id = %s
                """, (alvo_aviso, ticket_id))
                mins_passados = alvo_aviso
                mins_restantes = max(1, (TOLERANCIA_INATIVIDADE_SEG // 60) - mins_passados)
                avisos_para_enviar.append({
                    "ticket_id": ticket_id,
                    "cliente_id": cliente_id,
                    "atendente_id": atendente_id,
                    "aviso_num": alvo_aviso,
                    "total_avisos": max_avisos,
                    "mins_passados": mins_passados,
                    "mins_restantes": mins_restantes,
                })

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    return {"avisos": avisos_para_enviar, "expirados": tickets_expirados}


def encerrar_ticket_no_banco(
    ticket_id: int,
    encerrado_por: int | None,
    papel_encerramento: str,
    motivo_encerramento: str = "manual",
) -> tuple[bool, dict | None, list[dict]]:
    """Marca o ticket como fechado no banco e retorna os metadados completos + todas as mensagens."""
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT t.id, t.cliente_id, t.categoria, t.status, t.atendente_id,
                   t.criado_em, t.aceito_em, a.identificador,
                   t.queue_chat_id, t.queue_msg_id,
                   t.cli_ctrl_msg_id, t.atd_ctrl_msg_id
            FROM sac_tickets t
            LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
            WHERE t.id = %s
            FOR UPDATE OF t
        """, (ticket_id,))
        tk = cur.fetchone()
        if not tk or tk[3] == "fechado":
            conn.rollback()
            return False, None, []

        cur.execute("""
            UPDATE sac_tickets
            SET status = 'fechado',
                fechado_em = NOW(),
                fechado_por = %s,
                aguardando_cliente_desde = NULL,
                avisos_inatividade = 0
            WHERE id = %s
            RETURNING fechado_em
        """, (encerrado_por, ticket_id))
        fechado_em = cur.fetchone()[0]

        if motivo_encerramento == "inatividade":
            msg_sistema = "Ticket encerrado automaticamente por inatividade do cliente (5 minutos sem resposta)."
        else:
            msg_sistema = f"Ticket encerrado por {papel_encerramento}."

        cur.execute("""
            INSERT INTO sac_mensagens (ticket_id, autor_tipo, autor_id, autor_nome, conteudo)
            VALUES (%s, 'sistema', %s, 'SISTEMA', %s)
        """, (ticket_id, encerrado_por, msg_sistema))

        cur.execute("""
            SELECT id, autor_tipo, autor_id, autor_nome, midia_tipo, file_id, conteudo,
                   origem_msg_id, reply_to_msg_id, reply_autor, reply_trecho, criado_em
            FROM sac_mensagens
            WHERE ticket_id = %s
            ORDER BY id ASC
        """, (ticket_id,))
        rows = cur.fetchall()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    apelido_cli, user_cli = obter_perfil_jogador_ecco(tk[1])
    cat_slug = CATEGORIAS_SLUG.get(tk[2], "Atendimento")
    slug_cli = re.sub(r"[^a-zA-Z0-9_-]", "", apelido_cli)[:22] or "jogador"
    nome_arquivo = f"Ticket_#{tk[0]:04d}_-_{cat_slug}_-_{slug_cli}.html"

    info = {
        "id": tk[0],
        "cliente_id": tk[1],
        "atendente_id": tk[4],
        "categoria": tk[2],
        "apelido_cli": apelido_cli,
        "user_cli": user_cli,
        "atendente_nome": tk[7] or "Nenhum",
        "criado_em": tk[5],
        "aceito_em": tk[6],
        "fechado_em": fechado_em,
        "papel_encerramento": papel_encerramento,
        "motivo_encerramento": motivo_encerramento,
        "queue_chat_id": tk[8],
        "queue_msg_id": tk[9],
        "cli_ctrl_msg_id": tk[10],
        "atd_ctrl_msg_id": tk[11],
        "nome_arquivo": nome_arquivo,
    }
    mensagens = [
        {
            "id": r[0],
            "autor_tipo": r[1],
            "autor_id": r[2],
            "autor_nome": r[3],
            "midia_tipo": r[4],
            "file_id": r[5],
            "conteudo": r[6],
            "origem_msg_id": r[7],
            "reply_to_msg_id": r[8],
            "reply_autor": r[9],
            "reply_trecho": r[10],
            "criado_em": r[11],
        }
        for r in rows
    ]
    return True, info, mensagens


def montar_html_arquivo_ticket(
    info: dict,
    mensagens: list[dict],
    midias_embutidas: dict[int, dict],
) -> io.BytesIO:
    """Gera um arquivo HTML autocontido com toda a conversa e imagens/mídias embutidas em Base64."""
    e = html_lib.escape
    ticket_id = info["id"]
    cat_nome = CATEGORIAS_ATENDE.get(info["categoria"], info["categoria"])
    criado_fmt = info["criado_em"].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")
    aceito_fmt = info["aceito_em"].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S") if info["aceito_em"] else "Não assumido"
    fechado_fmt = info["fechado_em"].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")
    eh_inatividade = info.get("motivo_encerramento") == "inatividade"

    total_msgs = sum(1 for m in mensagens if m["autor_tipo"] != "sistema")
    total_midias = sum(1 for m in mensagens if m["autor_tipo"] != "sistema" and m["midia_tipo"] != "text")

    origem_para_dom: dict[int, str] = {}
    for m in mensagens:
        if m["autor_tipo"] != "sistema" and m.get("origem_msg_id"):
            origem_para_dom[m["origem_msg_id"]] = f"msg-{m['id']}"

    blocos_chat = []
    galeria_items = []

    for m in mensagens:
        ts = m["criado_em"].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")
        autor_tipo = m["autor_tipo"]
        midia_tipo = m["midia_tipo"]
        conteudo = m["conteudo"] or ""
        texto_html = e(conteudo).replace("\n", "<br>") if conteudo else ""

        if autor_tipo == "sistema":
            pill_cls = "sys-pill sys-pill-warn" if "inatividade" in conteudo.lower() else "sys-pill"
            blocos_chat.append(
                f'<div class="sys-row"><span class="{pill_cls}">[{e(ts)}] {e(conteudo)}</span></div>'
            )
            continue

        is_cliente = autor_tipo == "cliente"
        lado_cls = "msg-cli" if is_cliente else "msg-atd"
        tag_papel = "JOGADOR" if is_cliente else "EQUIPE"
        nome_exibir = info["apelido_cli"] if is_cliente else m["autor_nome"]

        reply_html = ""
        reply_autor = m.get("reply_autor")
        reply_trecho = m.get("reply_trecho")
        if reply_autor or reply_trecho:
            alvo_dom = origem_para_dom.get(m.get("reply_to_msg_id"))
            autor_label = e(reply_autor) if reply_autor else "Mensagem anterior"
            trecho_label = e(reply_trecho) if reply_trecho else ""
            if alvo_dom:
                reply_html = (
                    f'<a class="reply-quote reply-link" href="#{alvo_dom}" '
                    f'onclick="irParaMensagem(event, \'{alvo_dom}\')">'
                    f'<div class="reply-author">↪️ Respondendo a <b>{autor_label}</b></div>'
                    f'<div class="reply-text">{trecho_label}</div>'
                    f'</a>'
                )
            else:
                reply_html = (
                    f'<div class="reply-quote">'
                    f'<div class="reply-author">↪️ Respondendo a <b>{autor_label}</b></div>'
                    f'<div class="reply-text">{trecho_label}</div>'
                    f'</div>'
                )

        midia_html = ""
        if midia_tipo != "text":
            embutida = midias_embutidas.get(m["id"])
            if embutida and embutida.get("data_uri"):
                data_uri = embutida["data_uri"]
                mime = embutida.get("mime", "")
                arq_nome = embutida.get("filename") or f"anexo_{m['id']}"
                if mime.startswith("image/"):
                    midia_html = (
                        f'<div class="media-box">'
                        f'<img src="{data_uri}" alt="{e(arq_nome)}" onclick="abrirZoom(this.src)" />'
                        f'<div class="media-cap">🖼️ {e(midia_tipo.upper())} · clique para ampliar</div>'
                        f'</div>'
                    )
                    galeria_items.append(
                        f'<div class="gal-card">'
                        f'<img src="{data_uri}" alt="{e(arq_nome)}" onclick="abrirZoom(this.src)" />'
                        f'<div class="gal-meta"><b>[{tag_papel}] {e(nome_exibir)}</b><br>{e(ts)}</div>'
                        f'</div>'
                    )
                elif mime.startswith("video/"):
                    midia_html = (
                        f'<div class="media-box">'
                        f'<video controls src="{data_uri}"></video>'
                        f'<div class="media-cap">🎬 {e(midia_tipo.upper())}</div>'
                        f'</div>'
                    )
                elif mime.startswith("audio/"):
                    midia_html = (
                        f'<div class="media-box">'
                        f'<audio controls src="{data_uri}"></audio>'
                        f'<div class="media-cap">🎧 {e(midia_tipo.upper())}</div>'
                        f'</div>'
                    )
                elif mime == "application/pdf" or arq_nome.lower().endswith(".pdf"):
                    pdf_dom_id = f"pdf-msg-{m['id']}"
                    midia_html = (
                        f'<div class="pdf-box">'
                        f'<div class="pdf-bar">'
                        f'<span class="pdf-name">📄 {e(arq_nome)}</span>'
                        f'<div class="pdf-actions">'
                        f'<button type="button" class="pdf-btn" onclick="abrirPdfNovaAba(\'{pdf_dom_id}\')">🔍 Tela cheia</button>'
                        f'<a class="pdf-btn pdf-btn-dl" download="{e(arq_nome)}" href="{data_uri}">📥 Baixar PDF</a>'
                        f'</div>'
                        f'</div>'
                        f'<object id="{pdf_dom_id}" data="{data_uri}#view=FitH" type="application/pdf" class="pdf-frame">'
                        f'<div class="pdf-fallback">'
                        f'<p>Este navegador não exibe PDF embutido diretamente na página.</p>'
                        f'<a class="dl-btn" download="{e(arq_nome)}" href="{data_uri}">📥 Baixar {e(arq_nome)}</a>'
                        f'</div>'
                        f'</object>'
                        f'</div>'
                    )
                else:
                    midia_html = (
                        f'<div class="media-box">'
                        f'<a class="dl-btn" download="{e(arq_nome)}" href="{data_uri}">📎 Baixar {e(arq_nome)}</a>'
                        f'</div>'
                    )
            else:
                motivo_falha = (embutida or {}).get("erro") or "Arquivo não pôde ser baixado do Telegram"
                midia_html = (
                    f'<div class="media-fallback">📎 [{e(midia_tipo.upper())}] {e(motivo_falha)} '
                    f'· FileID: <code>{e(m.get("file_id") or "-")}</code></div>'
                )

        eh_pdf = bool(midia_html and 'class="pdf-box"' in midia_html)
        bubble_cls = "bubble bubble-pdf" if eh_pdf else "bubble"
        corpo_msg = f'<div class="msg-text">{texto_html}</div>' if texto_html else ""
        blocos_chat.append(f"""
        <div id="msg-{m['id']}" class="msg-row {lado_cls}">
            <div class="{bubble_cls}">
                <div class="msg-head">
                    <span class="badge">{tag_papel}</span>
                    <span class="author">{e(nome_exibir)}</span>
                    <span class="uid">(ID {e(str(m['autor_id'] or '-'))})</span>
                    <span class="time">{e(ts)}</span>
                </div>
                {reply_html}
                {midia_html}
                {corpo_msg}
            </div>
        </div>
        """)

    galeria_secao = ""
    if galeria_items:
        galeria_secao = f"""
        <section class="gallery-sec">
            <h2>🖼️ Imagens Enviadas no Atendimento ({len(galeria_items)})</h2>
            <div class="gallery-grid">
                {''.join(galeria_items)}
            </div>
        </section>
        """

    banner_inatividade = (
        '<div class="inactivity-banner">⏰ Encerrado por inatividade (5 minutos sem resposta do cliente)</div>'
        if eh_inatividade
        else ""
    )

    html_final = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Ticket #{ticket_id:04d} · {e(cat_nome)} · {e(info['apelido_cli'])}</title>
<style>
  :root {{
    --bg: #0d1117;
    --card: #161b22;
    --border: #30363d;
    --text: #e6edf3;
    --muted: #8b949e;
    --cli-bg: #1c2430;
    --cli-border: #2f4b6e;
    --atd-bg: #172b29;
    --atd-border: #25685f;
    --accent: #58a6ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 20px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 920px; margin: 0 auto; }}
  .header-card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 20px 24px;
    margin-bottom: 20px;
  }}
  .header-card h1 {{
    margin: 0 0 6px 0;
    font-size: 20px;
    color: #fff;
  }}
  .sub {{ color: var(--accent); font-weight: 600; font-size: 14px; margin-bottom: 10px; }}
  .inactivity-banner {{
    display: inline-block;
    background: rgba(240, 136, 62, 0.14);
    border: 1px solid rgba(240, 136, 62, 0.45);
    color: #f0883e;
    font-size: 12.5px;
    font-weight: 600;
    padding: 5px 12px;
    border-radius: 8px;
    margin-bottom: 12px;
  }}
  .meta-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
    gap: 10px 18px;
    font-size: 13px;
    border-top: 1px solid var(--border);
    padding-top: 14px;
  }}
  .meta-item span {{ color: var(--muted); display: block; font-size: 11px; text-transform: uppercase; }}
  .chat-box {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}
  .sys-row {{ text-align: center; margin: 4px 0; }}
  .sys-pill {{
    display: inline-block;
    background: #21262d;
    border: 1px solid var(--border);
    color: var(--muted);
    font-size: 12px;
    padding: 4px 12px;
    border-radius: 999px;
  }}
  .sys-pill-warn {{
    background: rgba(240, 136, 62, 0.12);
    border-color: rgba(240, 136, 62, 0.4);
    color: #f0883e;
    font-weight: 600;
  }}
  .msg-row {{ display: flex; width: 100%; border-radius: 12px; transition: box-shadow 0.25s ease; }}
  .msg-row.msg-highlight .bubble {{
    box-shadow: 0 0 0 2px var(--accent);
  }}
  .msg-cli {{ justify-content: flex-start; }}
  .msg-atd {{ justify-content: flex-end; }}
  .bubble {{
    max-width: 82%;
    border-radius: 12px;
    padding: 10px 14px;
    border: 1px solid var(--border);
  }}
  .bubble-pdf {{
    width: 100%;
    max-width: 94%;
  }}
  .msg-cli .bubble {{ background: var(--cli-bg); border-color: var(--cli-border); }}
  .msg-atd .bubble {{ background: var(--atd-bg); border-color: var(--atd-border); }}
  .msg-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    margin-bottom: 6px;
  }}
  .badge {{
    font-size: 10px;
    font-weight: 700;
    padding: 2px 6px;
    border-radius: 5px;
    background: rgba(255,255,255,0.12);
  }}
  .author {{ font-weight: 700; color: #fff; }}
  .uid, .time {{ color: var(--muted); font-size: 11px; }}
  .time {{ margin-left: auto; }}
  .reply-quote {{
    display: block;
    border-left: 3px solid var(--accent);
    background: rgba(255, 255, 255, 0.05);
    border-radius: 6px;
    padding: 6px 10px;
    margin-bottom: 8px;
    text-decoration: none;
    color: inherit;
  }}
  .reply-link:hover {{
    background: rgba(88, 166, 255, 0.12);
  }}
  .reply-author {{
    font-size: 11.5px;
    color: var(--accent);
    margin-bottom: 2px;
  }}
  .reply-text {{
    font-size: 12.5px;
    color: var(--muted);
    word-break: break-word;
  }}
  .msg-text {{ font-size: 14px; word-break: break-word; }}
  .media-box {{ margin: 6px 0; }}
  .media-box img {{
    max-width: 100%;
    max-height: 440px;
    border-radius: 8px;
    border: 1px solid rgba(255,255,255,0.15);
    cursor: zoom-in;
    display: block;
  }}
  .media-box video {{ max-width: 100%; max-height: 360px; border-radius: 8px; }}
  .media-cap {{ font-size: 11px; color: var(--muted); margin-top: 4px; }}
  .media-fallback {{
    font-size: 12px;
    color: #f0883e;
    background: rgba(240,136,62,0.1);
    padding: 6px 10px;
    border-radius: 6px;
    margin-bottom: 4px;
  }}
  .dl-btn {{
    display: inline-block;
    padding: 7px 12px;
    background: #238636;
    color: #fff;
    text-decoration: none;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 600;
  }}
  .pdf-box {{
    margin: 8px 0;
    border: 1px solid rgba(255,255,255,0.16);
    border-radius: 10px;
    overflow: hidden;
    background: #0d1117;
  }}
  .pdf-bar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 12px;
    background: #161b22;
    border-bottom: 1px solid var(--border);
  }}
  .pdf-name {{
    font-size: 13px;
    font-weight: 600;
    color: #fff;
    word-break: break-all;
  }}
  .pdf-actions {{
    display: flex;
    gap: 6px;
    flex-wrap: wrap;
  }}
  .pdf-btn {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 5px 10px;
    background: #21262d;
    color: #e6edf3;
    border: 1px solid var(--border);
    border-radius: 6px;
    font-size: 12px;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;
  }}
  .pdf-btn:hover {{ background: #30363d; }}
  .pdf-btn-dl {{ background: #238636; border-color: #2ea043; color: #fff; }}
  .pdf-btn-dl:hover {{ background: #2ea043; }}
  .pdf-frame {{
    width: 100%;
    height: 580px;
    border: 0;
    display: block;
    background: #1e242c;
  }}
  .pdf-fallback {{
    padding: 18px;
    text-align: center;
    color: var(--muted);
    font-size: 13px;
  }}
  .gallery-sec {{
    margin-top: 22px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
  }}
  .gallery-sec h2 {{ margin: 0 0 14px 0; font-size: 16px; }}
  .gallery-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
    gap: 12px;
  }}
  .gal-card {{
    background: #0d1117;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 8px;
  }}
  .gal-card img {{
    width: 100%;
    height: 150px;
    object-fit: cover;
    border-radius: 6px;
    cursor: zoom-in;
  }}
  .gal-meta {{ font-size: 11px; color: var(--muted); margin-top: 6px; }}
  #lightbox {{
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0,0,0,0.9);
    z-index: 9999;
    align-items: center;
    justify-content: center;
    padding: 20px;
    cursor: zoom-out;
  }}
  #lightbox img {{ max-width: 96vw; max-height: 94vh; border-radius: 8px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header-card">
    <h1>📄 Ticket #{ticket_id:04d} · {e(cat_nome)}</h1>
    <div class="sub">Ecco-Atende · Registro Completo de Atendimento ({total_msgs} mensagens · {total_midias} mídias)</div>
    {banner_inatividade}
    <div class="meta-grid">
      <div class="meta-item"><span>Jogador</span><b>{e(info['apelido_cli'])}</b> ({e(info['user_cli'])}) · ID {info['cliente_id']}</div>
      <div class="meta-item"><span>Atendente</span><b>{e(info['atendente_nome'])}</b> · ID {info['atendente_id'] or '-'}</div>
      <div class="meta-item"><span>Aberto em</span>{e(criado_fmt)}</div>
      <div class="meta-item"><span>Assumido em</span>{e(aceito_fmt)}</div>
      <div class="meta-item"><span>Concluído em</span>{e(fechado_fmt)}</div>
      <div class="meta-item"><span>Encerrado por</span>{e(info['papel_encerramento'])}</div>
    </div>
  </div>

  <div class="chat-box">
    {''.join(blocos_chat)}
  </div>

  {galeria_secao}
</div>

<div id="lightbox" onclick="this.style.display='none'">
  <img id="lb-img" src="" alt="Ampliação" />
</div>
<script>
function abrirZoom(src) {{
  document.getElementById('lb-img').src = src;
  document.getElementById('lightbox').style.display = 'flex';
}}
function irParaMensagem(ev, domId) {{
  const alvo = document.getElementById(domId);
  if (!alvo) return;
  ev.preventDefault();
  alvo.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
  alvo.classList.add('msg-highlight');
  setTimeout(() => alvo.classList.remove('msg-highlight'), 1800);
}}
function abrirPdfNovaAba(objId) {{
  const el = document.getElementById(objId);
  if (!el) return;
  const rawData = el.getAttribute('data') || '';
  const base64Part = rawData.split(',')[1];
  if (!base64Part) return;
  const cleanB64 = base64Part.split('#')[0];
  const byteChars = atob(cleanB64);
  const byteNumbers = new Array(byteChars.length);
  for (let i = 0; i < byteChars.length; i++) {{
    byteNumbers[i] = byteChars.charCodeAt(i);
  }}
  const blob = new Blob([new Uint8Array(byteNumbers)], {{ type: 'application/pdf' }});
  const blobUrl = URL.createObjectURL(blob);
  window.open(blobUrl, '_blank');
}}
</script>
</body>
</html>
"""
    buf = io.BytesIO(html_final.encode("utf-8"))
    buf.name = info["nome_arquivo"]
    buf.seek(0)
    return buf



PROMPT_ANALISE_IA_LOG = (
    "====================================================================\n"
    "INSTRUÇÕES DE ANÁLISE PARA IA (LEIA ANTES DE PROCESSAR OS TICKETS)\n"
    "====================================================================\n"
    "Atue como um Analista Sênior de Produto, Operações de Suporte e Engenharia de Software.\n"
    "Analise profundamente o arquivo de log abaixo do sistema Ecco-Atende (suporte oficial do bot Ecco-Mix Trick no Telegram).\n\n"
    "REGRAS ESTRITAS:\n"
    "- Baseie-se EXCLUSIVAMENTE nos dados e conversas presentes neste arquivo.\n"
    "- Não invente métricas ou ocorrências; se algum dado não estiver no log, sinalize como \"Não observado nesta amostra\".\n"
    "- Cite sempre os números dos tickets (#0001, etc.) como evidência.\n\n"
    "ESTRUTURE O RELATÓRIO EXATAMENTE NOS 6 BLOCOS ABAIXO:\n\n"
    "1. PANORAMA OPERACIONAL E MÉTRICAS (KPIs)\n"
    "- Volume total de tickets, mensagens e distribuição percentual por assunto (SAC/Dúvidas, Pagamentos, Denúncias, Sugestões).\n"
    "- Tempo de espera na fila (diferença entre ABERTO EM e ASSUMIDO EM): média, menor tempo, maior tempo e tickets que demoraram demais.\n"
    "- Duração total dos atendimentos: média geral e por categoria.\n"
    "- Taxa de abandono/inatividade (encerrados em 5 min): quantos ocorreram, em que momento da conversa o jogador sumiu e se houve falha de abordagem antes do abandono.\n\n"
    "2. DIAGNÓSTICO DE INFRAESTRUTURA, BUGS E UX DO BOT PRINCIPAL (ECCO-MIX TRICK)\n"
    "- Mapeie todos os bugs técnicos, falhas de sincronização, erros de comando, problemas de entrega de itens/VIP ou falhas de fluxo relatados pelos jogadores.\n"
    "- Identifique problemas de usabilidade (UX): comandos que os jogadores não entendem como usar, parâmetros confusos ou falta de feedback visual no bot.\n"
    "- Classifique cada problema por SEVERIDADE (Crítica, Alta, Média, Baixa) e FREQUÊNCIA.\n\n"
    "3. RAIO-X DOS ASSUNTOS E DÚVIDAS RECORRENTES\n"
    "- Agrupe os tickets por tema real (além da categoria escolhida pelo usuário) e aponte se jogadores estão abrindo tickets na categoria errada.\n"
    "- Liste as dúvidas mais frequentes que poderiam ser eliminadas com mensagens automáticas, comandos de ajuda ou FAQ.\n"
    "- Consolide todas as sugestões de funcionalidades feitas pelos jogadores, avaliando impacto vs. esforço de implementação.\n\n"
    "4. SEGURANÇA, MODERAÇÃO E RISCOS\n"
    "- Analise denúncias de golpes (scams), fraudes em trocas, abusos ou comportamentos suspeitos.\n"
    "- Aponte vulnerabilidades nas regras de troca/economia do bot evidenciadas pelos relatos.\n\n"
    "5. AUDITORIA DE QUALIDADE DO ATENDIMENTO (EQUIPE ECCO-ATENDE)\n"
    "- Avalie individualmente cada atendente identificado no log (clareza, cordialidade, assertividade técnica, uso de respostas citadas e resolutividade no primeiro contato).\n"
    "- Destaque boas práticas observadas e aponte falhas de comunicação, respostas vagas ou demoras evitáveis.\n\n"
    "6. PLANO DE AÇÃO PRIORIZADO (ROADMAP PRÁTICO)\n"
    "- Entregue uma lista objetiva dividida em:\n"
    "  a) Correções imediatas (Hotfixes / Bugs críticos)\n"
    "  b) Melhorias de UX e textos no Ecco-Mix Trick (para reduzir volume de tickets)\n"
    "  c) Melhorias no fluxo/treinamento da equipe Ecco-Atende\n"
    "====================================================================\n\n"
)

def gerar_log_consolidado_ia(
    categoria: str | None = None,
    dias: int | None = None,
) -> tuple[io.BytesIO, dict]:
    """Gera um arquivo .txt/.log estruturado e limpo com todas as conversas para análise em IA."""
    conn = get_db()
    cur = conn.cursor()

    filtros = ["t.status = 'fechado'"]
    params: list = []

    if categoria and categoria in CATEGORIAS_ATENDE:
        filtros.append("t.categoria = %s")
        params.append(categoria)

    if dias and dias > 0:
        filtros.append("t.fechado_em >= NOW() - (%s * INTERVAL '1 day')")
        params.append(dias)

    where_sql = " AND ".join(filtros)

    cur.execute(f"""
        SELECT t.id, t.cliente_id, t.categoria, t.atendente_id,
               t.criado_em, t.aceito_em, t.fechado_em, a.identificador
        FROM sac_tickets t
        LEFT JOIN sac_atendentes a ON a.user_id = t.atendente_id
        WHERE {where_sql}
        ORDER BY t.id ASC
    """, tuple(params))
    tickets_rows = cur.fetchall()

    ticket_ids = [r[0] for r in tickets_rows]
    msgs_por_ticket: dict[int, list[tuple]] = {tid: [] for tid in ticket_ids}

    if ticket_ids:
        cur.execute("""
            SELECT ticket_id, autor_tipo, autor_id, autor_nome, midia_tipo,
                   conteudo, reply_autor, reply_trecho, criado_em
            FROM sac_mensagens
            WHERE ticket_id = ANY(%s)
            ORDER BY ticket_id ASC, id ASC
        """, (ticket_ids,))
        for mrow in cur.fetchall():
            msgs_por_ticket[mrow[0]].append(mrow[1:])

    cur.close()
    conn.close()

    agora_str = datetime.now(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")
    cat_titulo = CATEGORIAS_ATENDE.get(categoria, "Todas as categorias") if categoria else "Todas as categorias"
    periodo_titulo = f"Últimos {dias} dia(s)" if dias and dias > 0 else "Todo o histórico"

    total_tickets = len(tickets_rows)
    total_msgs_humanas = 0
    total_inatividade = 0
    contagem_cats: dict[str, int] = {k: 0 for k in CATEGORIAS_ATENDE}

    blocos_tickets: list[str] = []

    for r in tickets_rows:
        tid, cli_id, cat, atd_id, criado_em, aceito_em, fechado_em, atd_ident = r
        contagem_cats[cat] = contagem_cats.get(cat, 0) + 1
        apelido_cli, user_cli = obter_perfil_jogador_ecco(cli_id)
        cat_nome = CATEGORIAS_ATENDE.get(cat, cat)

        criado_fmt = criado_em.astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S")
        aceito_fmt = aceito_em.astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S") if aceito_em else "Não assumido"
        fechado_fmt = fechado_em.astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M:%S") if fechado_em else "-"
        duracao_min = round((fechado_em - criado_em).total_seconds() / 60, 1) if (fechado_em and criado_em) else 0.0

        msgs = msgs_por_ticket.get(tid, [])
        encerrado_inatividade = any(
            m[0] == "sistema" and "inatividade" in (m[4] or "").lower()
            for m in msgs
        )
        if encerrado_inatividade:
            total_inatividade += 1

        linhas_conversa: list[str] = []
        qtd_msgs_tk = 0

        for m in msgs:
            autor_tipo, autor_id, autor_nome, midia_tipo, conteudo, reply_autor, reply_trecho, m_ts = m
            ts_fmt = m_ts.astimezone(TZ_ATENDE).strftime("%H:%M:%S")

            if autor_tipo == "sistema":
                linhas_conversa.append(f"[{ts_fmt}] [SISTEMA] {conteudo}")
                continue

            qtd_msgs_tk += 1
            total_msgs_humanas += 1

            if autor_tipo == "cliente":
                papel = f"JOGADOR ({apelido_cli})"
            else:
                papel = f"ATENDENTE ({autor_nome})"

            prefixo_reply = ""
            if reply_trecho:
                r_aut = reply_autor or "mensagem"
                prefixo_reply = f" (em resposta a {r_aut}: \"{reply_trecho}\")"

            if midia_tipo == "text":
                corpo = (conteudo or "").strip()
            else:
                legenda = (conteudo or "").strip()
                corpo = f"[ANEXO: {midia_tipo.upper()}]" + (f" {legenda}" if legenda else "")

            linhas_conversa.append(f"[{ts_fmt}] {papel}{prefixo_reply}: {corpo}")

        motivo_txt = "Inatividade (5 min sem resposta)" if encerrado_inatividade else "Encerramento normal"
        bloco = (
            "====================================================================\n"
            f"TICKET #{tid:04d} | ASSUNTO: {cat_nome}\n"
            f"JOGADOR: {apelido_cli} ({user_cli}) | ID: {cli_id}\n"
            f"ATENDENTE: {atd_ident or 'Nenhum'} | ID: {atd_id or '-'}\n"
            f"ABERTO EM: {criado_fmt} | ASSUMIDO EM: {aceito_fmt} | FECHADO EM: {fechado_fmt}\n"
            f"DURAÇÃO TOTAL: {duracao_min} min | MENSAGENS: {qtd_msgs_tk} | DESFECHO: {motivo_txt}\n"
            "--------------------------------------------------------------------\n"
            + ("\n".join(linhas_conversa) if linhas_conversa else "[Sem mensagens registradas]")
            + "\n"
        )
        blocos_tickets.append(bloco)

    cabecalho_geral = (
        "####################################################################\n"
        "# ECCO-ATENDE · LOG CONSOLIDADO DE ATENDIMENTOS PARA ANÁLISE DE IA #\n"
        "####################################################################\n"
        f"Gerado em: {agora_str} (America/Sao_Paulo)\n"
        f"Filtro de categoria: {cat_titulo}\n"
        f"Período: {periodo_titulo}\n"
        f"Total de tickets encerrados: {total_tickets}\n"
        f"Total de mensagens trocadas: {total_msgs_humanas}\n"
        f"Encerrados por inatividade (5 min): {total_inatividade}\n"
        "Distribuição por assunto:\n"
        + "\n".join(
            f"  - {CATEGORIAS_ATENDE[k]}: {contagem_cats.get(k, 0)}"
            for k in CATEGORIAS_ATENDE
        )
        + "\n\n"
    )

    if not blocos_tickets:
        corpo_final = cabecalho_geral + PROMPT_ANALISE_IA_LOG + "Nenhum ticket encerrado encontrado para este filtro.\n"
    else:
        corpo_final = cabecalho_geral + PROMPT_ANALISE_IA_LOG + "\n".join(blocos_tickets)

    slug_cat = CATEGORIAS_SLUG.get(categoria, "Todos") if categoria else "Todos"
    slug_per = f"{dias}d" if dias and dias > 0 else "Completo"
    stamp_arq = datetime.now(TZ_ATENDE).strftime("%Y%m%d_%H%M")
    nome_arquivo = f"EccoAtende_Log_IA_{slug_cat}_{slug_per}_{stamp_arq}.log"

    buf = io.BytesIO(corpo_final.encode("utf-8"))
    buf.name = nome_arquivo
    buf.seek(0)

    stats = {
        "total_tickets": total_tickets,
        "total_msgs": total_msgs_humanas,
        "total_inatividade": total_inatividade,
        "nome_arquivo": nome_arquivo,
        "cat_titulo": cat_titulo,
        "periodo_titulo": periodo_titulo,
    }
    return buf, stats


def gerar_log_teste_ia() -> tuple[io.BytesIO, dict]:
    """Gera um arquivo .log simulado com conversas realistas do Ecco-Mix Trick sem tocar no banco."""
    agora = datetime.now(TZ_ATENDE)
    agora_str = agora.strftime("%d/%m/%Y %H:%M:%S")
    data_base = agora.strftime("%d/%m/%Y")

    cabecalho_geral = (
        "####################################################################\n"
        "# ECCO-ATENDE · LOG CONSOLIDADO DE ATENDIMENTOS PARA ANÁLISE DE IA #\n"
        "# [MODO DEMONSTRAÇÃO / DADOS FICTÍCIOS DE TESTE]                   #\n"
        "####################################################################\n"
        f"Gerado em: {agora_str} (America/Sao_Paulo)\n"
        "Filtro de categoria: Todas as categorias\n"
        "Período: Simulação de teste (4 tickets fictícios)\n"
        "Total de tickets encerrados: 4\n"
        "Total de mensagens trocadas: 22\n"
        "Encerrados por inatividade (5 min): 1\n"
        "Distribuição por assunto:\n"
        "  - 🫧 SAC / Dúvidas: 1\n"
        "  - 💳 Comprovante de Pagamento: 1\n"
        "  - 🛡️ Denúncia: 1\n"
        "  - 💡 Sugestão: 1\n\n"
    )

    blocos_ficticios = (
        "====================================================================\n"
        "TICKET #0001 | ASSUNTO: 🫧 SAC / Dúvidas\n"
        "JOGADOR: MikuLover (@mikulover_rs) | ID: 900100101\n"
        "ATENDENTE: Luna | ID: 800200201\n"
        f"ABERTO EM: {data_base} 14:10:05 | ASSUMIDO EM: {data_base} 14:11:12 | FECHADO EM: {data_base} 14:17:40\n"
        "DURAÇÃO TOTAL: 6.6 min | MENSAGENS: 7 | DESFECHO: Encerramento normal\n"
        "--------------------------------------------------------------------\n"
        f"[14:10:05] [SISTEMA] Ticket #1 aberto por MikuLover (@mikulover_rs) (🫧 SAC / Dúvidas).\n"
        "[14:10:18] JOGADOR (MikuLover): oi!! acabei de girar no gacha e tirei uma carta tier 5 mas n apareceu na minha colecao quando dei /colecao\n"
        "[14:11:12] [SISTEMA] Atendimento assumido por Luna.\n"
        "[14:11:34] ATENDENTE (Luna): Oi MikuLover! Tudo bem? Vou te ajudar a verificar isso agora mesmo.\n"
        "[14:11:52] ATENDENTE (Luna): Você lembra qual era o nome do personagem ou a coleção da carta?\n"
        "[14:12:25] JOGADOR (MikuLover): era a Kanade de Project Sekai! quando eu digito /colecao Project Sekai ela nao lista\n"
        "[14:13:10] ATENDENTE (Luna) (em resposta a MikuLover: \"era a Kanade de Project Sekai! quando eu digito /colecao Project Sekai ela nao lista\"): Entendi! Para cartas de subcoleção, use /colecao Jogos • Project Sekai ou pesquise direto pelo ID da carta com /carta.\n"
        "[14:14:02] JOGADOR (MikuLover): aaah apareceu aqui!! muito obrigado pelo atendimento rapido 💖\n"
        "[14:14:30] ATENDENTE (Luna): Por nada! Bom jogo e boas tiragens ✨\n"
        f"[14:17:40] [SISTEMA] Ticket encerrado por Jogador.\n\n"
        "====================================================================\n"
        "TICKET #0002 | ASSUNTO: 💳 Comprovante de Pagamento\n"
        "JOGADOR: DilucMain (@diluc_pyro) | ID: 900100102\n"
        "ATENDENTE: Aqua | ID: 800200202\n"
        f"ABERTO EM: {data_base} 15:02:10 | ASSUMIDO EM: {data_base} 15:03:00 | FECHADO EM: {data_base} 15:08:15\n"
        "DURAÇÃO TOTAL: 6.1 min | MENSAGENS: 6 | DESFECHO: Encerramento normal\n"
        "--------------------------------------------------------------------\n"
        f"[15:02:10] [SISTEMA] Ticket #2 aberto por DilucMain (@diluc_pyro) (💳 Comprovante de Pagamento).\n"
        "[15:02:22] JOGADOR (DilucMain): [ANEXO: PHOTO] segue o comprovante do pix do pacote VIP mensal + 5 boosters\n"
        "[15:03:00] [SISTEMA] Atendimento assumido por Aqua.\n"
        "[15:03:20] ATENDENTE (Aqua): Olá DilucMain! Recebi seu comprovante aqui, só um minutinho enquanto valido na conta.\n"
        "[15:05:44] ATENDENTE (Aqua): Tudo certinho! Seu VIP mensal e os 5 boosters já foram creditados na sua conta.\n"
        "[15:06:15] JOGADOR (DilucMain): ja caiu aqui, valeu demais!!\n"
        "[15:06:40] ATENDENTE (Aqua): Aproveite os benefícios! Qualquer coisa estamos à disposição.\n"
        f"[15:08:15] [SISTEMA] Ticket encerrado por Ecco-Atende (Aqua).\n\n"
        "====================================================================\n"
        "TICKET #0003 | ASSUNTO: 🛡️ Denúncia\n"
        "JOGADOR: NingguangGeo (@ning_jade) | ID: 900100103\n"
        "ATENDENTE: Sol | ID: 800200203\n"
        f"ABERTO EM: {data_base} 16:20:00 | ASSUMIDO EM: {data_base} 16:21:05 | FECHADO EM: {data_base} 16:26:05\n"
        "DURAÇÃO TOTAL: 6.1 min | MENSAGENS: 3 | DESFECHO: Inatividade (5 min sem resposta)\n"
        "--------------------------------------------------------------------\n"
        f"[16:20:00] [SISTEMA] Ticket #3 aberto por NingguangGeo (@ning_jade) (🛡️ Denúncia).\n"
        "[16:20:14] JOGADOR (NingguangGeo): quero denunciar um player que tentou me passar a perna numa troca de SS+\n"
        "[16:21:05] [SISTEMA] Atendimento assumido por Sol.\n"
        "[16:21:25] ATENDENTE (Sol): Olá! Sinto muito pelo ocorrido. Pode me enviar o @ ou ID do jogador e os prints da conversa?\n"
        f"[16:26:05] [SISTEMA] Ticket encerrado automaticamente por inatividade do cliente (5 minutos sem resposta).\n\n"
        "====================================================================\n"
        "TICKET #0004 | ASSUNTO: 💡 Sugestão\n"
        "JOGADOR: JellyFan (@jelly_aero) | ID: 900100104\n"
        "ATENDENTE: Luna | ID: 800200201\n"
        f"ABERTO EM: {data_base} 18:05:30 | ASSUMIDO EM: {data_base} 18:06:10 | FECHADO EM: {data_base} 18:10:50\n"
        "DURAÇÃO TOTAL: 5.3 min | MENSAGENS: 6 | DESFECHO: Encerramento normal\n"
        "--------------------------------------------------------------------\n"
        f"[18:05:30] [SISTEMA] Ticket #4 aberto por JellyFan (@jelly_aero) (💡 Sugestão).\n"
        "[18:05:45] JOGADOR (JellyFan): seria muito legal ter um comando pra ver quantas cartas faltam pra completar uma colecao especifica\n"
        "[18:06:10] [SISTEMA] Atendimento assumido por Luna.\n"
        "[18:06:35] ATENDENTE (Luna): Oi JellyFan! Adoramos a ideia, facilita bastante acompanhar o progresso de cada coleção.\n"
        "[18:07:12] JOGADOR (JellyFan): sim!! principalmente nas colecoes maiores de jogos e musica\n"
        "[18:07:50] ATENDENTE (Luna): Vou registrar sua sugestão para a equipe de desenvolvimento avaliar nas próximas atualizações!\n"
        "[18:08:15] JOGADOR (JellyFan): obrigadoo 💚\n"
        f"[18:10:50] [SISTEMA] Ticket encerrado por Ecco-Atende (Luna).\n"
    )

    corpo_final = cabecalho_geral + PROMPT_ANALISE_IA_LOG + blocos_ficticios
    stamp_arq = agora.strftime("%Y%m%d_%H%M")
    nome_arquivo = f"EccoAtende_Log_TESTE_IA_{stamp_arq}.log"

    buf = io.BytesIO(corpo_final.encode("utf-8"))
    buf.name = nome_arquivo
    buf.seek(0)

    stats = {
        "total_tickets": 4,
        "total_msgs": 22,
        "total_inatividade": 1,
        "nome_arquivo": nome_arquivo,
    }
    return buf, stats
