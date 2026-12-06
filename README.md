# Ecco-Atende (Suporte via Telegram + Exportação HTML com Respostas Citadas)

## O que foi atualizado nesta versão
1. **Citação visual de respostas específicas no HTML (`reply-quote`)**:
   - Quando o cliente ou o atendente aperta para **responder uma mensagem específica** no Telegram (`reply_to_message`), o bot resolve a mensagem original (tanto pelo ID de origem quanto pelo ID espelhado no chat de destino) e salva no PostgreSQL:
     - `reply_to_db_id` (vínculo direto com a mensagem na transcrição)
     - `reply_to_autor` (nome/código do remetente citado, mantendo o anonimato do atendente)
     - `reply_to_preview` (trecho do texto ou etiqueta da mídia respondida, ex.: `📷 Foto`, `📄 Arquivo.pdf`)
   - No arquivo `.html` exportado, cada mensagem respondida exibe o **bloco de citação estilo Telegram** acima do texto, e **clicar na citação rola suavemente até a mensagem original e destaca o balão**.
2. **Migração automática no PostgreSQL**:
   - Ao subir no Render, `SacStore.init_db()` executa `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` automaticamente, sem apagar nenhum ticket antigo.

## Como atualizar no Render
1. Substitua os arquivos `bot.py`, `sac_store.py`, `requirements.txt` e `schema.sql` no seu repositório GitHub do `ecco-atende`.
2. Faça `git commit` e `git push` — o Render fará o redeploy automático e atualizará as colunas no banco ao iniciar.
