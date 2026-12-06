import os
import json
import html
import hashlib
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List, Tuple

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

BRT = timezone(timedelta(hours=-3))


def _normalize_db_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


def formatar_data_br(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BRT).strftime("%d/%m/%Y %H:%M:%S")


def formatar_hora_br(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BRT).strftime("%H:%M")


def gerar_codigo_atendente(user_id: int) -> str:
    digest = hashlib.sha256(f"ecco-atende-{user_id}".encode("utf-8")).hexdigest()[:4].upper()
    return f"Atendente #{digest}"


def gerar_preview_mensagem(
    tipo_conteudo: str,
    texto: Optional[str] = None,
    arquivo_nome: Optional[str] = None,
    limite: int = 110,
) -> str:
    icones = {
        "foto": "📷 Foto",
        "documento": f"📄 {arquivo_nome or 'Documento'}",
        "audio": f"🎵 {arquivo_nome or 'Áudio'}",
        "voz": "🎙️ Mensagem de voz",
        "video": "🎬 Vídeo",
        "sticker": "🎭 Sticker",
        "animacao": "🎞️ GIF",
    }
    prefixo = icones.get(tipo_conteudo, "")
    corpo = (texto or "").strip().replace("\n", " ")

    if prefixo and corpo:
        resumo = f"{prefixo} — {corpo}"
    elif prefixo:
        resumo = prefixo
    elif corpo:
        resumo = corpo
    else:
        resumo = "Mensagem"

    if len(resumo) > limite:
        return resumo[: limite - 1].rstrip() + "…"
    return resumo


class SacStore:
    def __init__(self, database_url: Optional[str] = None):
        raw_url = database_url or os.getenv("DATABASE_URL", "")
        if not raw_url:
            raise RuntimeError("DATABASE_URL não configurada.")
        self.db_url = _normalize_db_url(raw_url)
        self.pool = ConnectionPool(
            conninfo=self.db_url,
            min_size=1,
            max_size=5,
            kwargs={"autocommit": True, "row_factory": dict_row},
        )

    def init_db(self) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sac_config (
                        chave TEXT PRIMARY KEY,
                        valor TEXT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sac_tickets (
                        id SERIAL PRIMARY KEY,
                        protocolo TEXT UNIQUE NOT NULL,
                        cliente_id BIGINT NOT NULL,
                        cliente_nome TEXT,
                        cliente_username TEXT,
                        atendente_id BIGINT,
                        atendente_codigo TEXT,
                        status TEXT NOT NULL DEFAULT 'aberto',
                        assunto TEXT,
                        criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        assumido_em TIMESTAMPTZ,
                        encerrado_em TIMESTAMPTZ,
                        encerrado_por TEXT
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sac_mensagens (
                        id SERIAL PRIMARY KEY,
                        ticket_id INTEGER NOT NULL REFERENCES sac_tickets(id) ON DELETE CASCADE,
                        remetente_tipo TEXT NOT NULL,
                        remetente_rotulo TEXT NOT NULL,
                        remetente_id BIGINT,
                        origem_msg_id BIGINT,
                        destino_msg_id BIGINT,
                        reply_to_db_id INTEGER,
                        reply_to_autor TEXT,
                        reply_to_preview TEXT,
                        tipo_conteudo TEXT NOT NULL DEFAULT 'texto',
                        texto TEXT,
                        arquivo_nome TEXT,
                        mime_type TEXT,
                        midia_base64 TEXT,
                        reacoes JSONB NOT NULL DEFAULT '[]'::jsonb,
                        criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                # Migrações automáticas para bancos já existentes no Render
                cur.execute("ALTER TABLE sac_mensagens ADD COLUMN IF NOT EXISTS destino_msg_id BIGINT;")
                cur.execute("ALTER TABLE sac_mensagens ADD COLUMN IF NOT EXISTS reply_to_db_id INTEGER;")
                cur.execute("ALTER TABLE sac_mensagens ADD COLUMN IF NOT EXISTS reply_to_autor TEXT;")
                cur.execute("ALTER TABLE sac_mensagens ADD COLUMN IF NOT EXISTS reply_to_preview TEXT;")
                cur.execute("ALTER TABLE sac_mensagens ADD COLUMN IF NOT EXISTS reacoes JSONB NOT NULL DEFAULT '[]'::jsonb;")

                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_sac_tickets_cliente_status
                        ON sac_tickets (cliente_id, status);
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_sac_tickets_atendente_status
                        ON sac_tickets (atendente_id, status);
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_sac_mensagens_tg_ids
                        ON sac_mensagens (ticket_id, origem_msg_id, destino_msg_id);
                    """
                )

    # ---------------- Configurações ---------------- #

    def get_config(self, chave: str, default: Optional[str] = None) -> Optional[str]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT valor FROM sac_config WHERE chave = %s;", (chave,))
                row = cur.fetchone()
                return row["valor"] if row else default

    def set_config(self, chave: str, valor: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO sac_config (chave, valor)
                    VALUES (%s, %s)
                    ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor;
                    """,
                    (chave, valor),
                )

    # ---------------- Tickets ---------------- #

    def obter_ticket_ativo_cliente(self, cliente_id: int) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM sac_tickets
                    WHERE cliente_id = %s AND status IN ('aberto', 'em_atendimento')
                    ORDER BY id DESC LIMIT 1;
                    """,
                    (cliente_id,),
                )
                return cur.fetchone()

    def obter_ticket_ativo_atendente(self, atendente_id: int) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM sac_tickets
                    WHERE atendente_id = %s AND status = 'em_atendimento'
                    ORDER BY assumido_em DESC NULLS LAST, id DESC LIMIT 1;
                    """,
                    (atendente_id,),
                )
                return cur.fetchone()

    def obter_ticket_por_id(self, ticket_id: int) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM sac_tickets WHERE id = %s;", (ticket_id,))
                return cur.fetchone()

    def obter_ticket_por_protocolo(self, protocolo: str) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM sac_tickets WHERE UPPER(protocolo) = UPPER(%s);",
                    (protocolo.strip(),),
                )
                return cur.fetchone()

    def listar_tickets_abertos(self) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM sac_tickets
                    WHERE status IN ('aberto', 'em_atendimento')
                    ORDER BY id ASC;
                    """
                )
                return list(cur.fetchall())

    def criar_ticket(
        self,
        cliente_id: int,
        cliente_nome: str,
        cliente_username: Optional[str],
        assunto: Optional[str] = None,
    ) -> Dict[str, Any]:
        existente = self.obter_ticket_ativo_cliente(cliente_id)
        if existente:
            return existente

        hoje = datetime.now(BRT).strftime("%Y%m%d")
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO sac_tickets (protocolo, cliente_id, cliente_nome, cliente_username, assunto)
                    VALUES ('TEMP', %s, %s, %s, %s)
                    RETURNING id;
                    """,
                    (cliente_id, cliente_nome, cliente_username, assunto),
                )
                new_id = cur.fetchone()["id"]
                protocolo = f"ECCO-{hoje}-{new_id:04d}"
                cur.execute(
                    "UPDATE sac_tickets SET protocolo = %s WHERE id = %s RETURNING *;",
                    (protocolo, new_id),
                )
                return cur.fetchone()

    def assumir_ticket_atomico(self, ticket_id: int, atendente_id: int) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        codigo = gerar_codigo_atendente(atendente_id)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE sac_tickets
                    SET status = 'em_atendimento',
                        atendente_id = %s,
                        atendente_codigo = %s,
                        assumido_em = NOW()
                    WHERE id = %s AND status = 'aberto'
                    RETURNING *;
                    """,
                    (atendente_id, codigo, ticket_id),
                )
                row = cur.fetchone()
                if row:
                    return True, row, "Ticket assumido com sucesso."

                cur.execute("SELECT * FROM sac_tickets WHERE id = %s;", (ticket_id,))
                atual = cur.fetchone()
                if not atual:
                    return False, None, "Ticket não encontrado."
                if atual["status"] == "encerrado":
                    return False, atual, "Este ticket já foi encerrado."
                if atual["atendente_id"] == atendente_id:
                    return True, atual, "Você já está atendendo este ticket."
                return False, atual, f"Este ticket já está sendo atendido por {atual.get('atendente_codigo') or 'outro atendente'}."

    def transferir_ticket(self, ticket_id: int, novo_atendente_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                if novo_atendente_id:
                    codigo = gerar_codigo_atendente(novo_atendente_id)
                    cur.execute(
                        """
                        UPDATE sac_tickets
                        SET status = 'em_atendimento',
                            atendente_id = %s,
                            atendente_codigo = %s,
                            assumido_em = NOW()
                        WHERE id = %s AND status IN ('aberto', 'em_atendimento')
                        RETURNING *;
                        """,
                        (novo_atendente_id, codigo, ticket_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE sac_tickets
                        SET status = 'aberto',
                            atendente_id = NULL,
                            atendente_codigo = NULL
                        WHERE id = %s AND status IN ('aberto', 'em_atendimento')
                        RETURNING *;
                        """,
                        (ticket_id,),
                    )
                return cur.fetchone()

    def encerrar_ticket(self, ticket_id: int, encerrado_por: str) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE sac_tickets
                    SET status = 'encerrado',
                        encerrado_em = NOW(),
                        encerrado_por = %s
                    WHERE id = %s AND status IN ('aberto', 'em_atendimento')
                    RETURNING *;
                    """,
                    (encerrado_por, ticket_id),
                )
                return cur.fetchone()

    # ---------------- Mensagens & Replies ---------------- #

    def buscar_mensagem_por_tg_id(self, ticket_id: int, tg_message_id: int) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, remetente_tipo, remetente_rotulo, origem_msg_id, destino_msg_id,
                           tipo_conteudo, texto, arquivo_nome
                    FROM sac_mensagens
                    WHERE ticket_id = %s
                      AND (origem_msg_id = %s OR destino_msg_id = %s)
                    ORDER BY id DESC
                    LIMIT 1;
                    """,
                    (ticket_id, tg_message_id, tg_message_id),
                )
                return cur.fetchone()

    def registrar_mensagem(
        self,
        ticket_id: int,
        remetente_tipo: str,
        remetente_rotulo: str,
        remetente_id: Optional[int] = None,
        origem_msg_id: Optional[int] = None,
        destino_msg_id: Optional[int] = None,
        reply_to_db_id: Optional[int] = None,
        reply_to_autor: Optional[str] = None,
        reply_to_preview: Optional[str] = None,
        tipo_conteudo: str = "texto",
        texto: Optional[str] = None,
        arquivo_nome: Optional[str] = None,
        mime_type: Optional[str] = None,
        midia_base64: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO sac_mensagens (
                        ticket_id, remetente_tipo, remetente_rotulo, remetente_id,
                        origem_msg_id, destino_msg_id,
                        reply_to_db_id, reply_to_autor, reply_to_preview,
                        tipo_conteudo, texto, arquivo_nome, mime_type, midia_base64
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *;
                    """,
                    (
                        ticket_id,
                        remetente_tipo,
                        remetente_rotulo,
                        remetente_id,
                        origem_msg_id,
                        destino_msg_id,
                        reply_to_db_id,
                        reply_to_autor,
                        reply_to_preview,
                        tipo_conteudo,
                        texto,
                        arquivo_nome,
                        mime_type,
                        midia_base64,
                    ),
                )
                return cur.fetchone()

    def atualizar_destino_msg_id(self, msg_db_id: int, destino_msg_id: int) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE sac_mensagens SET destino_msg_id = %s WHERE id = %s;",
                    (destino_msg_id, msg_db_id),
                )

    def registrar_reacao_por_tg_id(
        self,
        tg_message_id: int,
        autor_rotulo: str,
        emojis: List[str],
    ) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM sac_mensagens
                    WHERE origem_msg_id = %s OR destino_msg_id = %s
                    ORDER BY id DESC LIMIT 1;
                    """,
                    (tg_message_id, tg_message_id),
                )
                msg = cur.fetchone()
                if not msg:
                    return None

                reacoes = msg.get("reacoes") or []
                if isinstance(reacoes, str):
                    reacoes = json.loads(reacoes)

                reacoes = [r for r in reacoes if r.get("autor") != autor_rotulo]
                for em in emojis:
                    reacoes.append({"autor": autor_rotulo, "emoji": em})

                cur.execute(
                    "UPDATE sac_mensagens SET reacoes = %s::jsonb WHERE id = %s RETURNING *;",
                    (json.dumps(reacoes, ensure_ascii=False), msg["id"]),
                )
                return cur.fetchone()

    def listar_mensagens_ticket(self, ticket_id: int) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM sac_mensagens
                    WHERE ticket_id = %s
                    ORDER BY id ASC;
                    """,
                    (ticket_id,),
                )
                return list(cur.fetchall())

    # ---------------- Exportação HTML Autocontida ---------------- #

    def gerar_html_ticket(self, ticket_id: int) -> Tuple[str, str]:
        ticket = self.obter_ticket_por_id(ticket_id)
        if not ticket:
            raise ValueError(f"Ticket #{ticket_id} não encontrado.")

        mensagens = self.listar_mensagens_ticket(ticket_id)
        protocolo = ticket["protocolo"]
        cliente_nome = html.escape(ticket.get("cliente_nome") or "Cliente")
        cliente_user = ticket.get("cliente_username")
        cliente_sub = f"@{html.escape(cliente_user)} • ID {ticket['cliente_id']}" if cliente_user else f"ID {ticket['cliente_id']}"
        atendente = html.escape(ticket.get("atendente_codigo") or "Não atribuído")
        status_label = {
            "aberto": "Aberto (Na fila)",
            "em_atendimento": "Em atendimento",
            "encerrado": "Encerrado",
        }.get(ticket.get("status", ""), ticket.get("status", ""))

        criado_str = formatar_data_br(ticket.get("criado_em"))
        encerrado_str = formatar_data_br(ticket.get("encerrado_em"))
        encerrado_por = html.escape(ticket.get("encerrado_por") or "—")

        # Mapa rápido de IDs internos para fallback caso reply_to_db_id exista
        mapa_msgs = {m["id"]: m for m in mensagens}

        blocos_mensagens: List[str] = []
        for m in mensagens:
            msg_id = m["id"]
            tipo_rem = m.get("remetente_tipo", "cliente")
            rotulo = html.escape(m.get("remetente_rotulo") or "Usuário")
            hora = formatar_hora_br(m.get("criado_em"))
            data_completa = formatar_data_br(m.get("criado_em"))
            tipo_cont = m.get("tipo_conteudo", "texto")
            texto_raw = m.get("texto") or ""
            texto_html = html.escape(texto_raw).replace("\n", "<br>")
            arquivo_nome = html.escape(m.get("arquivo_nome") or "arquivo")
            mime_type = m.get("mime_type") or "application/octet-stream"
            b64 = m.get("midia_base64") or ""

            # Bloco de resposta a mensagem específica (Quote / Reply)
            reply_html = ""
            rep_db_id = m.get("reply_to_db_id")
            rep_autor = m.get("reply_to_autor")
            rep_preview = m.get("reply_to_preview")

            if not rep_autor and rep_db_id and rep_db_id in mapa_msgs:
                orig = mapa_msgs[rep_db_id]
                rep_autor = orig.get("remetente_rotulo")
                rep_preview = gerar_preview_mensagem(
                    orig.get("tipo_conteudo", "texto"),
                    orig.get("texto"),
                    orig.get("arquivo_nome"),
                )

            if rep_autor or rep_preview:
                autor_esc = html.escape(rep_autor or "Mensagem anterior")
                prev_esc = html.escape(rep_preview or "Mensagem")
                if rep_db_id and rep_db_id in mapa_msgs:
                    reply_html = f"""
                    <a class="reply-quote" href="#msg-{rep_db_id}" onclick="destacarMensagem('msg-{rep_db_id}'); return false;" title="Ir para a mensagem respondida">
                        <div class="reply-author">{autor_esc}</div>
                        <div class="reply-snippet">{prev_esc}</div>
                    </a>
                    """
                else:
                    reply_html = f"""
                    <div class="reply-quote reply-quote-static">
                        <div class="reply-author">{autor_esc}</div>
                        <div class="reply-snippet">{prev_esc}</div>
                    </div>
                    """

            # Conteúdo de mídia embutida em Base64
            midia_html = ""
            if b64:
                data_uri = f"data:{mime_type};base64,{b64}"
                if tipo_cont in ("foto", "sticker"):
                    extra_cls = "media-sticker" if tipo_cont == "sticker" else "media-photo"
                    midia_html = f'<div class="media-box"><img class="{extra_cls}" src="{data_uri}" alt="{arquivo_nome}" loading="lazy" onclick="abrirModalImagem(this.src)" /></div>'
                elif tipo_cont == "video" or (tipo_cont == "animacao" and "webm" in mime_type or "mp4" in mime_type):
                    midia_html = f'<div class="media-box"><video class="media-video" controls preload="metadata" src="{data_uri}"></video></div>'
                elif tipo_cont == "animacao":
                    midia_html = f'<div class="media-box"><img class="media-photo" src="{data_uri}" alt="{arquivo_nome}" /></div>'
                elif tipo_cont in ("audio", "voz"):
                    midia_html = f'<div class="media-box"><audio class="media-audio" controls src="{data_uri}"></audio></div>'
                elif tipo_cont == "documento":
                    if "pdf" in mime_type.lower() or arquivo_nome.lower().endswith(".pdf"):
                        midia_html = f"""
                        <div class="doc-card">
                            <div class="doc-header">
                                <span>📄 {arquivo_nome}</span>
                                <a class="doc-btn" href="{data_uri}" download="{arquivo_nome}">Baixar PDF</a>
                            </div>
                            <iframe class="pdf-frame" src="{data_uri}" title="{arquivo_nome}"></iframe>
                        </div>
                        """
                    else:
                        midia_html = f"""
                        <div class="doc-card">
                            <div class="doc-header">
                                <span>📎 {arquivo_nome}</span>
                                <a class="doc-btn" href="{data_uri}" download="{arquivo_nome}">Baixar arquivo</a>
                            </div>
                        </div>
                        """

            # Reações
            reacoes_raw = m.get("reacoes") or []
            if isinstance(reacoes_raw, str):
                reacoes_raw = json.loads(reacoes_raw)
            reacoes_html = ""
            if reacoes_raw:
                contagem: Dict[str, int] = {}
                for r in reacoes_raw:
                    em = r.get("emoji", "")
                    if em:
                        contagem[em] = contagem.get(em, 0) + 1
                chips = "".join(
                    f'<span class="reaction-chip">{html.escape(em)} {qtd}</span>'
                    for em, qtd in contagem.items()
                )
                reacoes_html = f'<div class="reactions-row">{chips}</div>'

            if tipo_rem == "sistema":
                blocos_mensagens.append(
                    f"""
                    <div id="msg-{msg_id}" class="msg-row sistema" data-search="{html.escape(texto_raw.lower())}">
                        <div class="system-pill">{texto_html} <span class="sys-time">• {hora}</span></div>
                    </div>
                    """
                )
            else:
                lado = "atendente" if tipo_rem == "atendente" else "cliente"
                search_blob = html.escape(f"{rotulo} {texto_raw} {rep_autor or ''} {rep_preview or ''} {arquivo_nome}".lower())
                corpo_texto = f'<div class="msg-text">{texto_html}</div>' if texto_html else ""
                blocos_mensagens.append(
                    f"""
                    <div id="msg-{msg_id}" class="msg-row {lado}" data-search="{search_blob}">
                        <div class="bubble">
                            <div class="sender-name">{rotulo}</div>
                            {reply_html}
                            {midia_html}
                            {corpo_texto}
                            <div class="bubble-footer">
                                {reacoes_html}
                                <span class="msg-time" title="{data_completa}">{hora}</span>
                            </div>
                        </div>
                    </div>
                    """
                )

        mensagens_renderizadas = "\n".join(blocos_mensagens) or '<div class="empty-state">Nenhuma mensagem registrada neste ticket.</div>'

        html_final = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Histórico {html.escape(protocolo)} • Ecco-Atende</title>
<style>
  :root {{
    --bg-page: #0b1118;
    --bg-chat: #101822;
    --bg-card: #16212e;
    --border-subtle: rgba(255, 255, 255, 0.09);
    --bubble-client: #1b2736;
    --bubble-staff: #123c3a;
    --accent-client: #4fd1c5;
    --accent-staff: #68d391;
    --text-main: #f1f5f9;
    --text-muted: #94a3b8;
  }}

  * {{ box-sizing: border-box; }}

  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: radial-gradient(circle at top, #132234 0%, var(--bg-page) 65%);
    color: var(--text-main);
    min-height: 100vh;
    padding: 20px 14px 48px;
  }}

  .container {{
    max-width: 860px;
    margin: 0 auto;
  }}

  .header-card {{
    background: var(--bg-card);
    border: 1px solid var(--border-subtle);
    border-radius: 16px;
    padding: 18px 20px;
    margin-bottom: 16px;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.35);
  }}

  .header-top {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    border-bottom: 1px solid var(--border-subtle);
    padding-bottom: 12px;
    margin-bottom: 14px;
  }}

  .brand-title {{
    font-size: 1.15rem;
    font-weight: 700;
    letter-spacing: 0.2px;
    color: #e2e8f0;
  }}

  .badge-protocolo {{
    background: rgba(79, 209, 197, 0.14);
    color: #5eead4;
    border: 1px solid rgba(94, 234, 212, 0.3);
    padding: 4px 12px;
    border-radius: 999px;
    font-size: 0.85rem;
    font-weight: 600;
  }}

  .meta-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 10px 16px;
    font-size: 0.86rem;
  }}

  .meta-item span {{
    display: block;
    color: var(--text-muted);
    font-size: 0.76rem;
    margin-bottom: 2px;
  }}

  .search-bar {{
    margin-top: 14px;
    display: flex;
    gap: 8px;
  }}

  .search-bar input {{
    flex: 1;
    background: #0d1520;
    border: 1px solid var(--border-subtle);
    border-radius: 10px;
    padding: 9px 12px;
    color: var(--text-main);
    font-size: 0.88rem;
    outline: none;
  }}

  .search-bar input:focus {{
    border-color: #4fd1c5;
  }}

  .chat-box {{
    background: var(--bg-chat);
    border: 1px solid var(--border-subtle);
    border-radius: 16px;
    padding: 18px 16px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.3);
  }}

  .msg-row {{
    display: flex;
    width: 100%;
    transition: background-color 0.3s ease;
    border-radius: 12px;
    padding: 2px;
  }}

  .msg-row.cliente {{
    justify-content: flex-start;
  }}

  .msg-row.atendente {{
    justify-content: flex-end;
  }}

  .msg-row.sistema {{
    justify-content: center;
    margin: 4px 0;
  }}

  .system-pill {{
    background: rgba(148, 163, 184, 0.14);
    color: #cbd5e1;
    border: 1px solid rgba(148, 163, 184, 0.22);
    border-radius: 999px;
    padding: 5px 14px;
    font-size: 0.8rem;
    text-align: center;
  }}

  .sys-time {{
    color: var(--text-muted);
    font-size: 0.75rem;
  }}

  .bubble {{
    max-width: 78%;
    min-width: 150px;
    padding: 9px 13px 8px;
    border-radius: 14px;
    position: relative;
    border: 1px solid rgba(255, 255, 255, 0.06);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.22);
  }}

  .cliente .bubble {{
    background: var(--bubble-client);
    border-bottom-left-radius: 4px;
  }}

  .atendente .bubble {{
    background: var(--bubble-staff);
    border-bottom-right-radius: 4px;
  }}

  .sender-name {{
    font-size: 0.8rem;
    font-weight: 700;
    margin-bottom: 5px;
  }}

  .cliente .sender-name {{
    color: var(--accent-client);
  }}

  .atendente .sender-name {{
    color: var(--accent-staff);
  }}

  /* Bloco de citação (Responder mensagem específica - estilo Telegram) */
  .reply-quote {{
    display: block;
    text-decoration: none;
    background: rgba(255, 255, 255, 0.08);
    border-left: 3.5px solid #4fd1c5;
    border-radius: 7px;
    padding: 6px 10px;
    margin-bottom: 7px;
    cursor: pointer;
    transition: background 0.18s ease, transform 0.12s ease;
  }}

  .atendente .reply-quote {{
    background: rgba(255, 255, 255, 0.10);
    border-left-color: #68d391;
  }}

  .reply-quote:hover {{
    background: rgba(255, 255, 255, 0.16);
  }}

  .reply-quote-static {{
    cursor: default;
  }}

  .reply-author {{
    font-size: 0.77rem;
    font-weight: 700;
    color: #5eead4;
    margin-bottom: 2px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}

  .atendente .reply-author {{
    color: #9ae6b4;
  }}

  .reply-snippet {{
    font-size: 0.81rem;
    color: #e2e8f0;
    opacity: 0.9;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    word-break: break-word;
  }}

  @keyframes pulseHighlight {{
    0% {{ background-color: rgba(94, 234, 212, 0.28); }}
    100% {{ background-color: transparent; }}
  }}

  .highlight-target {{
    animation: pulseHighlight 1.8s ease-out;
  }}

  .msg-text {{
    font-size: 0.93rem;
    line-height: 1.44;
    word-break: break-word;
  }}

  .bubble-footer {{
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 5px;
  }}

  .msg-time {{
    font-size: 0.72rem;
    color: rgba(226, 232, 240, 0.65);
    white-space: nowrap;
  }}

  .reactions-row {{
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    margin-right: auto;
  }}

  .reaction-chip {{
    background: rgba(255, 255, 255, 0.1);
    border-radius: 999px;
    padding: 2px 7px;
    font-size: 0.75rem;
  }}

  .media-box {{
    margin: 4px 0 6px;
  }}

  .media-photo {{
    max-width: 100%;
    max-height: 340px;
    border-radius: 10px;
    cursor: zoom-in;
    display: block;
  }}

  .media-sticker {{
    max-width: 160px;
    max-height: 160px;
    display: block;
  }}

  .media-video {{
    max-width: 100%;
    max-height: 320px;
    border-radius: 10px;
  }}

  .media-audio {{
    width: 260px;
    max-width: 100%;
  }}

  .doc-card {{
    background: rgba(0, 0, 0, 0.24);
    border: 1px solid var(--border-subtle);
    border-radius: 10px;
    padding: 8px 10px;
    margin: 4px 0 6px;
  }}

  .doc-header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    font-size: 0.84rem;
  }}

  .doc-btn {{
    background: rgba(79, 209, 197, 0.18);
    color: #5eead4;
    text-decoration: none;
    padding: 4px 10px;
    border-radius: 8px;
    font-size: 0.78rem;
    font-weight: 600;
    white-space: nowrap;
  }}

  .pdf-frame {{
    width: 100%;
    height: 360px;
    border: none;
    border-radius: 8px;
    margin-top: 8px;
    background: #fff;
  }}

  .empty-state {{
    text-align: center;
    color: var(--text-muted);
    padding: 32px 12px;
  }}

  .modal-img {{
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.86);
    align-items: center;
    justify-content: center;
    z-index: 999;
    padding: 20px;
  }}

  .modal-img img {{
    max-width: 95vw;
    max-height: 92vh;
    border-radius: 12px;
  }}

  @media (max-width: 640px) {{
    .bubble {{ max-width: 90%; }}
  }}
</style>
</head>
<body>
<div class="container">
  <div class="header-card">
    <div class="header-top">
      <div class="brand-title">Ecco-Atende • Transcrição de Suporte</div>
      <div class="badge-protocolo">{html.escape(protocolo)}</div>
    </div>
    <div class="meta-grid">
      <div class="meta-item"><span>Cliente</span><strong>{cliente_nome}</strong> ({cliente_sub})</div>
      <div class="meta-item"><span>Atendente</span><strong>{atendente}</strong></div>
      <div class="meta-item"><span>Status</span><strong>{html.escape(status_label)}</strong></div>
      <div class="meta-item"><span>Abertura</span>{criado_str}</div>
      <div class="meta-item"><span>Encerramento</span>{encerrado_str}</div>
      <div class="meta-item"><span>Encerrado por</span>{encerrado_por}</div>
    </div>
    <div class="search-bar">
      <input type="text" id="filtroMsg" placeholder="Filtrar mensagens, respostas ou arquivos neste ticket..." oninput="filtrarMensagens()" />
    </div>
  </div>

  <div class="chat-box" id="chatBox">
    {mensagens_renderizadas}
  </div>
</div>

<div class="modal-img" id="modalImg" onclick="this.style.display='none'">
  <img id="modalImgSrc" src="" alt="Visualização ampliada" />
</div>

<script>
  function destacarMensagem(elId) {{
    const alvo = document.getElementById(elId);
    if (!alvo) return;
    alvo.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    alvo.classList.remove('highlight-target');
    void alvo.offsetWidth;
    alvo.classList.add('highlight-target');
  }}

  function filtrarMensagens() {{
    const termo = (document.getElementById('filtroMsg').value || '').toLowerCase().trim();
    const linhas = document.querySelectorAll('#chatBox .msg-row');
    linhas.forEach((linha) => {{
      const conteudo = linha.getAttribute('data-search') || '';
      linha.style.display = (!termo || conteudo.includes(termo)) ? 'flex' : 'none';
    }});
  }}

  function abrirModalImagem(src) {{
    const modal = document.getElementById('modalImg');
    const img = document.getElementById('modalImgSrc');
    img.src = src;
    modal.style.display = 'flex';
  }}
</script>
</body>
</html>
"""
        nome_arquivo = f"{protocolo}.html"
        return nome_arquivo, html_final
