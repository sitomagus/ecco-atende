-- Schema completo do Ecco-Atende (PostgreSQL)
-- Obs.: O sac_store.py tambem executa CREATE TABLE / ALTER TABLE automaticamente ao iniciar.

CREATE TABLE IF NOT EXISTS sac_config (
    chave TEXT PRIMARY KEY,
    valor TEXT NOT NULL
);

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

CREATE INDEX IF NOT EXISTS idx_sac_tickets_cliente_status
    ON sac_tickets (cliente_id, status);

CREATE INDEX IF NOT EXISTS idx_sac_tickets_atendente_status
    ON sac_tickets (atendente_id, status);

CREATE TABLE IF NOT EXISTS sac_mensagens (
    id SERIAL PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES sac_tickets(id) ON DELETE CASCADE,
    remetente_tipo TEXT NOT NULL, -- 'cliente' | 'atendente' | 'sistema'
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

CREATE INDEX IF NOT EXISTS idx_sac_mensagens_ticket
    ON sac_mensagens (ticket_id, id);

CREATE INDEX IF NOT EXISTS idx_sac_mensagens_tg_ids
    ON sac_mensagens (ticket_id, origem_msg_id, destino_msg_id);
