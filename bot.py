import asyncio
import base64
import html
import io
import mimetypes
import os
import re
from aiohttp import web
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    filters,
)
from telegram.request import HTTPXRequest
from sac_store import (
    CATEGORIAS_ATENDE,
    CATEGORIAS_CURTAS,
    TZ_ATENDE,
    abrir_ticket,
    aceitar_ticket,
    adicionar_atendente,
    contar_fila_por_categoria,
    criar_schema_sac,
    definir_identificador,
    encerrar_ticket_no_banco,
    formatar_trecho_reply,
    gerar_log_consolidado_ia,
    gerar_log_teste_ia,
    listar_atendentes_status,
    listar_mensagens_ticket,
    listar_tickets_fila,
    montar_html_arquivo_ticket,
    obter_atendente,
    obter_config_sac,
    obter_contexto_reply_sac,
    obter_ctrl_msg_ticket,
    obter_destino_reacao_sac,
    obter_perfil_jogador_ecco,
    obter_ticket_atendente,
    obter_ticket_cliente,
    obter_ticket_por_id,
    registrar_mensagem_sac,
    remover_atendente,
    salvar_config_sac,
    salvar_ctrl_msg_ticket,
    salvar_link_mensagem_sac,
    salvar_msg_fila_ticket,
    transferir_ticket,
    validar_identificador,
    verificar_inatividade_tickets,
)

TOKEN = os.environ["BOT_TOKEN"].strip().strip('"').strip("'")
_webhook_raw = (
    os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or ""
).strip().strip('"').strip("'").rstrip("/")
if _webhook_raw and not _webhook_raw.startswith("http"):
    _webhook_raw = f"https://{_webhook_raw}"
WEBHOOK_URL = _webhook_raw

_port_raw = os.environ.get("PORT", "").strip()
PORT = int(_port_raw) if _port_raw else 8080

_super_raw = os.environ.get("SUPER_ADMIN_IDS", "").strip()
SUPER_ADMINS = list(
    dict.fromkeys(int(v) for v in re.split(r"[,;\s]+", _super_raw) if v.strip())
)
if not SUPER_ADMINS:
    raise RuntimeError("Configure SUPER_ADMIN_IDS nas variáveis de ambiente.")

_queue_raw = os.environ.get("ATENDE_QUEUE_CHAT_ID", "").strip()
DEFAULT_QUEUE_CHAT_ID = int(_queue_raw) if _queue_raw else -5316431616

_log_raw = os.environ.get("ATENDE_LOG_CHAT_ID", "").strip()
DEFAULT_LOG_CHAT_ID = int(_log_raw) if _log_raw else None


def _esc(texto: str) -> str:
    return html.escape(str(texto or ""), quote=False)


def _eh_superadmin(uid: int) -> bool:
    return uid in SUPER_ADMINS


def _get_queue_chat_id() -> int:
    salvo = obter_config_sac("queue_chat_id")
    if salvo:
        try:
            return int(salvo)
        except ValueError:
            pass
    return DEFAULT_QUEUE_CHAT_ID


def _get_log_chat_id() -> int | None:
    """Retorna um chat de log separado apenas se for genuinamente diferente do grupo principal."""
    queue_id = _get_queue_chat_id()
    salvo = obter_config_sac("log_chat_id")
    candidato = None
    if salvo:
        try:
            candidato = int(salvo)
        except ValueError:
            candidato = None
    elif DEFAULT_LOG_CHAT_ID:
        candidato = DEFAULT_LOG_CHAT_ID

    if not candidato or candidato in (queue_id, DEFAULT_QUEUE_CHAT_ID):
        return None
    return candidato


def _get_separator_sticker_id() -> str | None:
    val = obter_config_sac("separator_sticker_id")
    return val.strip() if val and val.strip() else None


async def _enviar_sticker_separador(bot, chat_id: int) -> int:
    """Envia o sticker separador configurado antes de um novo bloco de mensagem no grupo.
    Retorna o chat_id efetivo (atualizado se o grupo migrou para supergrupo)."""
    sticker_id = await asyncio.to_thread(_get_separator_sticker_id)
    if not sticker_id:
        return chat_id
    try:
        await bot.send_sticker(chat_id=chat_id, sticker=sticker_id)
        return chat_id
    except Exception as exc:
        novo_id = getattr(exc, "new_chat_id", None)
        if novo_id:
            await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(novo_id))
            try:
                await bot.send_sticker(chat_id=novo_id, sticker=sticker_id)
            except Exception as exc2:
                print(f"⚠️ Falha ao enviar sticker separador após migração ({novo_id}): {exc2}", flush=True)
            return novo_id
        print(f"⚠️ Falha ao enviar sticker separador em {chat_id}: {exc}", flush=True)
        return chat_id


async def _enviar_grupo_seguro(
    bot,
    chat_id: int,
    text: str,
    reply_markup=None,
    com_separador: bool = False,
) -> Message | None:
    """Envia mensagem no grupo tratando migração de supergrupo e, opcionalmente, o sticker separador antes."""
    destino_id = chat_id
    if com_separador:
        destino_id = await _enviar_sticker_separador(bot, destino_id)

    try:
        return await bot.send_message(
            chat_id=destino_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
    except Exception as exc:
        novo_id = getattr(exc, "new_chat_id", None)
        if novo_id:
            await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(novo_id))
            try:
                return await bot.send_message(
                    chat_id=novo_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            except Exception as exc2:
                print(f"⚠️ Erro ao enviar após migração ({novo_id}): {exc2}", flush=True)
                return None
        print(f"⚠️ Falha ao enviar no grupo {destino_id}: {exc}", flush=True)
        return None


async def _enviar_doc_grupo_seguro(
    bot,
    chat_id: int,
    file_bytes: bytes,
    filename: str,
    caption: str,
    reply_to_message_id: int | None = None,
    chats_ja_enviados: set[int] | None = None,
) -> Message | None:
    """Envia documento no grupo evitando duplicação em caso de migração de grupo -> supergrupo."""
    if chats_ja_enviados and chat_id in chats_ja_enviados:
        return None

    async def _disparar(destino_id: int, reply_id: int | None) -> Message:
        buf = io.BytesIO(file_bytes)
        buf.name = filename
        sent = await bot.send_document(
            chat_id=destino_id,
            document=buf,
            filename=filename,
            caption=caption[:1020],
            parse_mode="HTML",
            reply_to_message_id=reply_id,
        )
        if chats_ja_enviados is not None:
            chats_ja_enviados.add(destino_id)
        return sent

    try:
        return await _disparar(chat_id, reply_to_message_id)
    except Exception as exc:
        novo_id = getattr(exc, "new_chat_id", None)
        if novo_id:
            await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(novo_id))
            if chats_ja_enviados and novo_id in chats_ja_enviados:
                return None
            try:
                return await _disparar(novo_id, None)
            except Exception as exc2:
                print(f"⚠️ Erro ao enviar arquivo após migração ({novo_id}): {exc2}", flush=True)
                return None
        if reply_to_message_id is not None:
            try:
                return await _disparar(chat_id, None)
            except Exception as exc3:
                print(f"⚠️ Falha ao enviar arquivo no grupo {chat_id}: {exc3}", flush=True)
                return None
        print(f"⚠️ Falha ao enviar arquivo no grupo {chat_id}: {exc}", flush=True)
        return None


async def _notificar_equipe_fila(
    bot,
    ticket_id: int,
    categoria: str,
    apelido_cli: str,
    user_cli: str,
    cliente_id: int,
    motivo: str = "novo",
):
    cat_label = CATEGORIAS_ATENDE.get(categoria, categoria)
    titulo = (
        f"🎫 <b>Novo ticket · Ecco-Atende #{ticket_id}</b>"
        if motivo == "novo"
        else f"🔄 <b>Ticket #{ticket_id} devolvido à fila</b>"
    )
    texto_gp = (
        f"{titulo}\n\n"
        f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
        f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)}) · <code>{cliente_id}</code>\n"
        "⏳ Aguardando atendente livre (1 por vez):"
    )

    queue_id = await asyncio.to_thread(_get_queue_chat_id)
    sent_gp = await _enviar_grupo_seguro(
        bot,
        queue_id,
        texto_gp,
        reply_markup=_teclado_fila(ticket_id),
        com_separador=True,
    )

    if sent_gp:
        await asyncio.to_thread(salvar_msg_fila_ticket, ticket_id, sent_gp.chat.id, sent_gp.message_id)
    else:
        equipe = await asyncio.to_thread(listar_atendentes_status)
        for membro in equipe:
            if not membro["ticket_ativo"] and membro["identificador"]:
                try:
                    await bot.send_message(
                        chat_id=membro["user_id"],
                        text=(
                            f"{titulo}\n\n"
                            f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                            f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)})\n"
                            "⚠️ <i>(Aviso direto no PV porque o grupo de fila não respondeu)</i>"
                        ),
                        reply_markup=_teclado_fila(ticket_id),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass


def _extrair_conteudo_mensagem(msg) -> tuple[str, str | None, str]:
    if msg.photo:
        return "photo", msg.photo[-1].file_id, msg.caption or ""
    if msg.document:
        return "document", msg.document.file_id, msg.caption or ""
    if msg.animation:
        return "animation", msg.animation.file_id, msg.caption or ""
    if msg.video:
        return "video", msg.video.file_id, msg.caption or ""
    if msg.voice:
        return "voice", msg.voice.file_id, msg.caption or ""
    if msg.audio:
        return "audio", msg.audio.file_id, msg.caption or ""
    if msg.sticker:
        return "sticker", msg.sticker.file_id, msg.sticker.emoji or ""
    return "text", None, msg.text or ""


async def _resolver_reply_privado(
    ticket_id: int | None,
    msg: Message,
    remetente_id: int,
    remetente_nome: str,
) -> dict | None:
    """Resolve destino e prévia quando o usuário responde (Reply) a uma mensagem no PV."""
    r_msg = msg.reply_to_message
    if not r_msg:
        return None

    ctx_db = None
    if ticket_id:
        ctx_db = await asyncio.to_thread(
            obter_contexto_reply_sac, ticket_id, msg.chat.id, r_msg.message_id
        )

    dest_chat_id = ctx_db["dest_chat_id"] if ctx_db else None
    dest_msg_id = ctx_db["dest_msg_id"] if ctx_db else None
    origem_msg_id = ctx_db["origem_msg_id"] if ctx_db else None
    reply_autor = ctx_db["reply_autor"] if ctx_db else None
    reply_trecho = ctx_db["reply_trecho"] if ctx_db else None

    if not reply_trecho:
        m_tipo, _, m_cont = _extrair_conteudo_mensagem(r_msg)
        if r_msg.from_user and r_msg.from_user.is_bot and m_cont:
            linhas = m_cont.splitlines()
            if len(linhas) > 1 and (linhas[0].startswith("💠 ") or linhas[0].startswith("🫧 ")):
                if not reply_autor:
                    reply_autor = linhas[0].split("·")[0].lstrip("💠🫧 ").strip()
                m_cont = "\n".join(linhas[1:]).strip()
        if not reply_autor:
            if r_msg.from_user and r_msg.from_user.id == remetente_id:
                reply_autor = remetente_nome
            else:
                reply_autor = "Ecco-Atende"
        reply_trecho = formatar_trecho_reply(m_tipo, m_cont)

    return {
        "dest_chat_id": dest_chat_id,
        "dest_msg_id": dest_msg_id,
        "origem_msg_id": origem_msg_id,
        "reply_autor": reply_autor,
        "reply_trecho": reply_trecho,
    }


def _anexar_reply_no_quote(quote_header: str, reply_ctx: dict | None) -> str:
    if not reply_ctx or not reply_ctx.get("reply_trecho"):
        return quote_header
    autor = _esc(reply_ctx.get("reply_autor") or "Mensagem")
    trecho = reply_ctx["reply_trecho"]
    if len(trecho) > 100:
        trecho = trecho[:99].rstrip() + "…"
    return f"{quote_header}\n↪️ <i>Em resposta a <b>{autor}</b>: {_esc(trecho)}</i>"


async def _baixar_midias_para_arquivo(bot, mensagens: list[dict]) -> dict[int, dict]:
    """Baixa imagens e anexos enviados durante o ticket para embutir direto no arquivo final."""
    resultado: dict[int, dict] = {}
    limite_bytes = 12 * 1024 * 1024  # 12 MB por anexo

    for m in mensagens:
        if m["autor_tipo"] == "sistema" or m["midia_tipo"] == "text" or not m.get("file_id"):
            continue
        msg_db_id = m["id"]
        fid = m["file_id"]
        tipo = m["midia_tipo"]
        try:
            tg_file = await bot.get_file(fid)
            if tg_file.file_size and tg_file.file_size > limite_bytes:
                resultado[msg_db_id] = {"erro": f"Arquivo acima de 12 MB ({tg_file.file_size // (1024*1024)} MB)"}
                continue
            raw = bytes(await tg_file.download_as_bytearray())
            file_path = tg_file.file_path or ""
            ext = os.path.splitext(file_path)[1].lower()

            if tipo == "photo":
                mime = "image/jpeg" if ext not in (".png", ".webp", ".gif") else f"image/{ext.lstrip('.')}"
            elif tipo == "sticker":
                if ext == ".webm":
                    mime = "video/webm"
                elif ext == ".tgs":
                    mime = "application/octet-stream"
                else:
                    mime = "image/webp"
            elif tipo == "animation":
                mime = "video/mp4" if ext != ".gif" else "image/gif"
            elif tipo == "video":
                mime = "video/mp4"
            elif tipo == "voice":
                mime = "audio/ogg"
            elif tipo == "audio":
                mime = mimetypes.guess_type(file_path)[0] or "audio/mpeg"
            else:
                mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
                if ext == ".pdf" or raw.startswith(b"%PDF-"):
                    mime = "application/pdf"

            b64 = base64.b64encode(raw).decode("ascii")
            nome_arq = os.path.basename(file_path) if file_path else f"anexo_{msg_db_id}{ext or ''}"
            if mime == "application/pdf" and not nome_arq.lower().endswith(".pdf"):
                nome_arq = f"{nome_arq}.pdf"
            resultado[msg_db_id] = {
                "data_uri": f"data:{mime};base64,{b64}",
                "mime": mime,
                "filename": nome_arq,
            }
        except Exception as exc:
            resultado[msg_db_id] = {"erro": f"Não disponível ({type(exc).__name__})"}

    return resultado


async def _enviar_com_quote(
    bot,
    chat_id: int,
    quote_header: str,
    midia_tipo: str,
    file_id: str | None,
    conteudo: str,
    reply_markup=None,
    reply_to_message_id: int | None = None,
) -> Message | None:
    """Envia a mensagem com cabeçalho em quote e retorna o objeto Message enviado (ou None se falhar)."""
    quote_block = f"<blockquote>{quote_header}</blockquote>"
    texto_esc = _esc(conteudo) if conteudo else ""
    corpo = f"{quote_block}\n{texto_esc}" if texto_esc else quote_block

    async def _disparar(destino_id: int, target_reply_id: int | None) -> Message:
        if midia_tipo == "text":
            return await bot.send_message(
                chat_id=destino_id,
                text=corpo[:4090],
                parse_mode="HTML",
                reply_markup=reply_markup,
                reply_to_message_id=target_reply_id,
            )

        if midia_tipo == "sticker":
            await bot.send_message(
                chat_id=destino_id,
                text=quote_block,
                parse_mode="HTML",
                reply_markup=reply_markup,
                reply_to_message_id=target_reply_id,
            )
            return await bot.send_sticker(
                chat_id=destino_id,
                sticker=file_id,
                reply_to_message_id=target_reply_id,
            )

        legenda_curta = len(corpo) <= 1000
        caption_envio = corpo if legenda_curta else quote_block

        if midia_tipo == "photo":
            sent = await bot.send_photo(chat_id=destino_id, photo=file_id, caption=caption_envio, parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)
        elif midia_tipo == "document":
            sent = await bot.send_document(chat_id=destino_id, document=file_id, caption=caption_envio, parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)
        elif midia_tipo == "animation":
            sent = await bot.send_animation(chat_id=destino_id, animation=file_id, caption=caption_envio, parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)
        elif midia_tipo == "video":
            sent = await bot.send_video(chat_id=destino_id, video=file_id, caption=caption_envio, parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)
        elif midia_tipo == "voice":
            sent = await bot.send_voice(chat_id=destino_id, voice=file_id, caption=caption_envio, parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)
        elif midia_tipo == "audio":
            sent = await bot.send_audio(chat_id=destino_id, audio=file_id, caption=caption_envio, parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)
        else:
            sent = await bot.send_message(chat_id=destino_id, text=corpo[:4090], parse_mode="HTML", reply_markup=reply_markup, reply_to_message_id=target_reply_id)

        if not legenda_curta and texto_esc:
            await bot.send_message(chat_id=destino_id, text=texto_esc[:4090], parse_mode="HTML")
        return sent

    try:
        return await _disparar(chat_id, reply_to_message_id)
    except Exception as exc:
        novo_id = getattr(exc, "new_chat_id", None)
        if novo_id:
            await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(novo_id))
            try:
                return await _disparar(novo_id, None)
            except Exception as exc2:
                print(f"⚠️ Falha após migração ({novo_id}): {exc2}", flush=True)
                return None
        if reply_to_message_id is not None:
            try:
                return await _disparar(chat_id, None)
            except Exception as exc3:
                print(f"⚠️ Falha ao enviar ({midia_tipo}) para {chat_id}: {exc3}", flush=True)
                return None
        print(f"⚠️ Falha ao enviar ({midia_tipo}) para {chat_id}: {exc}", flush=True)
        return None


def _teclado_atendente(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Transferir", callback_data=f"sac|transferir|{ticket_id}"),
            InlineKeyboardButton("✅ Encerrar ticket", callback_data=f"sac|fechar_ask|{ticket_id}"),
        ],
        [
            InlineKeyboardButton("📋 Fila de tickets", callback_data="sac|fila|todas"),
        ],
    ])


def _teclado_cliente(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Encerrar atendimento", callback_data=f"sac|fechar_ask|{ticket_id}")]
    ])


def _teclado_fila(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🎧 Aceitar ticket #{ticket_id}", callback_data=f"sac|aceitar|{ticket_id}")]
    ])


_CTRL_BAR_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _get_ctrl_lock(ticket_id: int, papel: str) -> asyncio.Lock:
    chave = (ticket_id, papel)
    lock = _CTRL_BAR_LOCKS.get(chave)
    if lock is None:
        lock = asyncio.Lock()
        _CTRL_BAR_LOCKS[chave] = lock
    return lock


async def _remover_barra_controle(
    bot,
    ticket_id: int,
    chat_id: int,
    papel: str,
    preservar_msg_id: int | None = None,
):
    """Apaga (ou remove os botões de) a barra de controle anterior para não deixar botões velhos espalhados."""
    lock = _get_ctrl_lock(ticket_id, papel)
    async with lock:
        old_id = await asyncio.to_thread(obter_ctrl_msg_ticket, ticket_id, papel)
        if old_id and old_id != preservar_msg_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=old_id)
            except Exception:
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=old_id,
                        reply_markup=None,
                    )
                except Exception:
                    pass
        await asyncio.to_thread(salvar_ctrl_msg_ticket, ticket_id, papel, None)


async def _atualizar_barra_controle(
    bot,
    ticket_id: int,
    chat_id: int,
    papel: str,
    texto: str | None = None,
):
    """Mantém a mensagem com o botão de encerrar/gerenciar sempre como a mais recente no fim do chat."""
    lock = _get_ctrl_lock(ticket_id, papel)
    async with lock:
        old_id = await asyncio.to_thread(obter_ctrl_msg_ticket, ticket_id, papel)
        if old_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=old_id)
            except Exception:
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=old_id,
                        reply_markup=None,
                    )
                except Exception:
                    pass

        if papel == "atendente":
            corpo = texto or f"🎧 <b>Ticket #{ticket_id} ativo</b> · Ações rápidas:"
            markup = _teclado_atendente(ticket_id)
        else:
            corpo = texto or f"🫧 <b>Ticket #{ticket_id} aberto</b> · Toque abaixo para encerrar:"
            markup = _teclado_cliente(ticket_id)

        try:
            sent = await bot.send_message(
                chat_id=chat_id,
                text=corpo,
                reply_markup=markup,
                parse_mode="HTML",
                disable_notification=True,
            )
            await asyncio.to_thread(salvar_ctrl_msg_ticket, ticket_id, papel, sent.message_id)
        except Exception as exc:
            print(f"⚠️ Falha ao atualizar barra de controle ({papel}, ticket #{ticket_id}): {exc}", flush=True)


async def _finalizar_e_arquivar_ticket(
    bot,
    info: dict,
    mensagens: list[dict],
    notificar_cliente: bool = True,
    notificar_atendente: bool = True,
    preservar_cli_msg_id: int | None = None,
    preservar_atd_msg_id: int | None = None,
):
    """Executa limpeza das barras de controle, notifica as partes, gera o HTML e envia no grupo/log."""
    ticket_id = info["id"]
    eh_inatividade = info.get("motivo_encerramento") == "inatividade"

    await _remover_barra_controle(
        bot, ticket_id, info["cliente_id"], "cliente", preservar_msg_id=preservar_cli_msg_id
    )
    if info.get("atendente_id"):
        await _remover_barra_controle(
            bot, ticket_id, info["atendente_id"], "atendente", preservar_msg_id=preservar_atd_msg_id
        )

    if notificar_cliente:
        texto_cli = (
            f"⏰ <b>Atendimento encerrado por inatividade</b>\n\n"
            f"O ticket <b>#{ticket_id}</b> foi encerrado automaticamente após <b>5 minutos</b> sem resposta. "
            "Caso ainda precise de ajuda, envie /start para abrir um novo chamado."
            if eh_inatividade
            else f"✅ O ticket <b>#{ticket_id}</b> foi encerrado."
        )
        try:
            await bot.send_message(
                chat_id=info["cliente_id"],
                text=texto_cli,
                parse_mode="HTML",
            )
        except Exception:
            pass

    if notificar_atendente and info.get("atendente_id"):
        texto_atd = (
            f"⏰ <b>Ticket #{ticket_id} encerrado por inatividade</b>\n\n"
            "O jogador ficou <b>5 minutos</b> sem responder e o atendimento foi finalizado automaticamente. "
            "Você está livre para atender o próximo ticket!"
            if eh_inatividade
            else f"✅ O ticket <b>#{ticket_id}</b> foi encerrado."
        )
        try:
            await bot.send_message(
                chat_id=info["atendente_id"],
                text=texto_atd,
                parse_mode="HTML",
            )
        except Exception:
            pass

    cat_nome = CATEGORIAS_ATENDE.get(info["categoria"], info["categoria"])
    criado_fmt = info["criado_em"].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M")
    fechado_fmt = info["fechado_em"].astimezone(TZ_ATENDE).strftime("%d/%m/%Y %H:%M")
    linha_motivo_card = "\n⏰ <b>Motivo:</b> Encerrado por inatividade" if eh_inatividade else ""

    # 1. Atualiza o card original no grupo
    if info.get("queue_chat_id") and info.get("queue_msg_id"):
        try:
            await bot.edit_message_text(
                chat_id=info["queue_chat_id"],
                message_id=info["queue_msg_id"],
                text=(
                    f"🏁 <b>Ticket #{ticket_id} concluído</b>\n\n"
                    f"📂 <b>Assunto:</b> {_esc(cat_nome)}\n"
                    f"🫧 <b>Jogador:</b> {_esc(info['apelido_cli'])} ({_esc(info['user_cli'])})\n"
                    f"💠 <b>Atendente:</b> {_esc(info['atendente_nome'])}\n"
                    f"🕒 <b>Concluído em:</b> {fechado_fmt}"
                    f"{linha_motivo_card}"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

    # 2. Baixa todas as imagens/anexos e monta o arquivo HTML único (sem msgs de 1 min)
    midias_embutidas = await _baixar_midias_para_arquivo(bot, mensagens)
    arq_buf = await asyncio.to_thread(
        montar_html_arquivo_ticket, info, mensagens, midias_embutidas
    )
    arq_bytes = arq_buf.getvalue()
    nome_arq = info["nome_arquivo"]

    total_msgs = sum(1 for m in mensagens if m["autor_tipo"] != "sistema")
    total_imgs = sum(
        1 for m in mensagens
        if m["autor_tipo"] != "sistema" and m["midia_tipo"] != "text"
    )

    # 3. Envia: [sticker separatório] -> [Atendimento Concluído] -> [Arquivo HTML sem sticker entre eles]
    queue_id = await asyncio.to_thread(_get_queue_chat_id)
    linha_encerramento = (
        "⏰ <b>Status:</b> Encerrado por inatividade (5 min sem resposta do cliente)"
        if eh_inatividade
        else f"✅ <b>Encerrado por:</b> {_esc(info['papel_encerramento'])}"
    )
    texto_concluido = (
        f"🏁 <b>Atendimento Concluído · Ticket #{ticket_id:04d}</b>\n\n"
        f"📂 <b>Assunto:</b> {_esc(cat_nome)}\n"
        f"🫧 <b>Jogador:</b> {_esc(info['apelido_cli'])} ({_esc(info['user_cli'])}) · <code>{info['cliente_id']}</code>\n"
        f"💠 <b>Atendente:</b> {_esc(info['atendente_nome'])}\n"
        f"🕒 <b>Aberto:</b> {criado_fmt} · <b>Concluído:</b> {fechado_fmt}\n"
        f"{linha_encerramento}"
    )
    msg_concluido = await _enviar_grupo_seguro(
        bot,
        queue_id,
        texto_concluido,
        com_separador=True,
    )

    efetivo_queue_id = msg_concluido.chat.id if msg_concluido else await asyncio.to_thread(_get_queue_chat_id)
    chats_enviados: set[int] = set()

    extra_legenda = " · ⏰ <b>Encerrado por inatividade</b>" if eh_inatividade else ""
    legenda_arquivo = (
        f"📁 <b>Arquivo do Ticket #{ticket_id:04d}</b> ({_esc(cat_nome)})\n"
        f"💬 <b>{total_msgs}</b> mensagem(ns) · 🖼️ <b>{total_imgs}</b> mídia(s) salva(s) dentro do arquivo"
        f"{extra_legenda}"
    )
    await _enviar_doc_grupo_seguro(
        bot,
        efetivo_queue_id,
        arq_bytes,
        nome_arq,
        legenda_arquivo,
        reply_to_message_id=msg_concluido.message_id if msg_concluido else None,
        chats_ja_enviados=chats_enviados,
    )

    log_id = await asyncio.to_thread(_get_log_chat_id)
    if log_id and log_id not in chats_enviados:
        await _enviar_doc_grupo_seguro(
            bot,
            log_id,
            arq_bytes,
            nome_arq,
            legenda_arquivo,
            chats_ja_enviados=chats_enviados,
        )


async def _monitor_inatividade_loop(bot):
    """Monitora tickets em atendimento sem resposta do cliente (avisos a cada 1 min e encerramento em 5 min)."""
    await asyncio.sleep(5)
    while True:
        try:
            resultado = await asyncio.to_thread(verificar_inatividade_tickets)

            for aviso in resultado.get("avisos", []):
                tid = aviso["ticket_id"]
                cid = aviso["cliente_id"]
                mins_rest = aviso["mins_restantes"]
                unidade = "minuto" if mins_rest == 1 else "minutos"
                try:
                    await bot.send_message(
                        chat_id=cid,
                        text=(
                            f"⏳ <b>Aviso de ausência de resposta ({aviso['aviso_num']}/{aviso['total_avisos']})</b>\n\n"
                            f"Ainda aguardando sua resposta no ticket <b>#{tid}</b>. "
                            f"Se não houver resposta, o atendimento será encerrado automaticamente em <b>{mins_rest} {unidade}</b>."
                        ),
                        parse_mode="HTML",
                    )
                    await _atualizar_barra_controle(bot, tid, cid, "cliente")
                except Exception as exc:
                    print(f"⚠️ Falha ao enviar aviso de inatividade (ticket #{tid}): {exc}", flush=True)

            for ticket_id in resultado.get("expirados", []):
                ok, info, mensagens = await asyncio.to_thread(
                    encerrar_ticket_no_banco,
                    ticket_id,
                    None,
                    "Sistema (encerrado por inatividade)",
                    "inatividade",
                )
                if ok and info:
                    await _finalizar_e_arquivar_ticket(
                        bot,
                        info,
                        mensagens,
                        notificar_cliente=True,
                        notificar_atendente=True,
                    )
        except Exception as exc:
            print(f"⚠️ Erro no monitor de inatividade Ecco-Atende: {exc}", flush=True)

        await asyncio.sleep(10)


async def _montar_painel_fila_pv(filtro: str = "todas", ocupado_com: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    if filtro != "todas" and filtro not in CATEGORIAS_ATENDE:
        filtro = "todas"

    tickets = await asyncio.to_thread(listar_tickets_fila, filtro)
    contagem = await asyncio.to_thread(contar_fila_por_categoria)
    total_abertos = sum(contagem.values())

    titulo_filtro = "Todos os assuntos" if filtro == "todas" else CATEGORIAS_ATENDE[filtro]
    linhas = [
        f"📋 <b>Fila Ecco-Atende · {_esc(titulo_filtro)}</b>",
        f"⏳ Aguardando na fila agora: <b>{total_abertos}</b>",
    ]
    if ocupado_com:
        linhas.append(f"🎧 <i>Você está atendendo o ticket #{ocupado_com} no momento.</i>")
    linhas.append("")

    if not tickets:
        linhas.append("<i>Nenhum ticket aberto ou em atendimento neste filtro.</i>")
    else:
        for t in tickets[:12]:
            cat_curta = CATEGORIAS_CURTAS.get(t["categoria"], t["categoria"])
            hora = t["criado_em"].astimezone(TZ_ATENDE).strftime("%H:%M")
            if t["status"] == "aberto":
                status_str = "🟡 Na fila"
            else:
                status_str = f"🟢 Com {_esc(t['atendente_identificador'] or 'equipe')}"
            linhas.append(
                f"• <b>#{t['id']}</b> · {cat_curta} · <b>{_esc(t['apelido_cli'])}</b> ({hora}) — {status_str}"
            )

    def _lbl_filtro(chave: str, base: str) -> str:
        marca = "✓ " if filtro == chave else ""
        if chave == "todas":
            return f"{marca}{base} ({total_abertos})"
        qtd = contagem.get(chave, 0)
        return f"{marca}{base} ({qtd})" if qtd else f"{marca}{base}"

    botoes = [
        [
            InlineKeyboardButton(_lbl_filtro("todas", "🌐 Todas"), callback_data="sac|fila|todas"),
            InlineKeyboardButton(_lbl_filtro("sac", "🫧 SAC"), callback_data="sac|fila|sac"),
            InlineKeyboardButton(_lbl_filtro("pagamentos", "💳 Pagto"), callback_data="sac|fila|pagamentos"),
        ],
        [
            InlineKeyboardButton(_lbl_filtro("denuncia", "🛡️ Denúncia"), callback_data="sac|fila|denuncia"),
            InlineKeyboardButton(_lbl_filtro("sugestao", "💡 Sugestão"), callback_data="sac|fila|sugestao"),
        ],
    ]

    for t in tickets[:8]:
        cat_curta = CATEGORIAS_CURTAS.get(t["categoria"], t["categoria"])
        icone = "🟡" if t["status"] == "aberto" else "🟢"
        botoes.append([
            InlineKeyboardButton(
                f"{icone} #{t['id']} · {cat_curta} · {t['apelido_cli'][:18]}",
                callback_data=f"sac|ver_tk|{t['id']}|{filtro}",
            )
        ])

    botoes.append([InlineKeyboardButton("🔄 Atualizar lista", callback_data=f"sac|fila|{filtro}")])
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or msg.chat.type != "private":
        return

    atd = await asyncio.to_thread(obter_atendente, user.id)
    if atd:
        if not atd["identificador"]:
            context.user_data["aguardando_identificador"] = True
            await msg.reply_text(
                "🎉 <b>Parabéns por integrar a equipe do Ecco-Atende!</b>\n\n"
                "Para manter seu anonimato durante os atendimentos, digite agora o seu <b>identificador</b> "
                "(o apelido que os jogadores vão ver, ex.: <i>Luna</i>, <i>Aqua</i>, <i>Sol</i>):",
                parse_mode="HTML",
            )
            return

        tk_ativo = await asyncio.to_thread(obter_ticket_atendente, user.id)
        if tk_ativo:
            apelido_cli, user_cli = await asyncio.to_thread(obter_perfil_jogador_ecco, tk_ativo["cliente_id"])
            await msg.reply_text(
                f"🎧 <b>Ecco-Atende · {_esc(atd['identificador'])}</b>\n\n"
                f"Você está atendendo o ticket <b>#{tk_ativo['id']}</b> ({_esc(CATEGORIAS_ATENDE.get(tk_ativo['categoria'], tk_ativo['categoria']))}).\n"
                f"🫧 Jogador: <b>{_esc(apelido_cli)}</b> ({_esc(user_cli)})\n\n"
                "Tudo o que você enviar aqui vai direto para o jogador.",
                parse_mode="HTML",
            )
            await _atualizar_barra_controle(context.bot, tk_ativo["id"], user.id, "atendente")
            return

        contagem = await asyncio.to_thread(contar_fila_por_categoria)
        total_abertos = sum(contagem.values())
        await msg.reply_text(
            f"💠 <b>Ecco-Atende · {_esc(atd['identificador'])}</b>\n\n"
            f"Você está livre no momento. Há <b>{total_abertos}</b> ticket(s) aguardando na fila.\n"
            "Use os atalhos abaixo para filtrar por assunto e assumir direto pelo PV (1 por vez):\n\n"
            "• <code>/fila</code> — abrir painel de tickets e filtros\n"
            "• <code>/identificador NovoApelido</code> — alterar apelido anônimo"
            + ("\n• <code>/log ajuda</code> — exportar logs e filtros para IA" if _eh_superadmin(user.id) else ""),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"📋 Ver fila de tickets ({total_abertos})", callback_data="sac|fila|todas")],
                [
                    InlineKeyboardButton(f"🫧 SAC ({contagem['sac']})", callback_data="sac|fila|sac"),
                    InlineKeyboardButton(f"💳 Pagamentos ({contagem['pagamentos']})", callback_data="sac|fila|pagamentos"),
                ],
                [
                    InlineKeyboardButton(f"🛡️ Denúncias ({contagem['denuncia']})", callback_data="sac|fila|denuncia"),
                    InlineKeyboardButton(f"💡 Sugestões ({contagem['sugestao']})", callback_data="sac|fila|sugestao"),
                ],
            ]),
            parse_mode="HTML",
        )
        return

    tk_cli = await asyncio.to_thread(obter_ticket_cliente, user.id)
    if tk_cli:
        status_txt = (
            f"em atendimento com <b>{_esc(tk_cli['atendente_identificador'])}</b>"
            if tk_cli["status"] == "em_atendimento"
            else "aguardando um atendente da equipe"
        )
        await msg.reply_text(
            f"🫧 Você já possui o ticket <b>#{tk_cli['id']}</b> aberto ({status_txt}).\n\n"
            "Envie sua mensagem ou print por aqui:",
            parse_mode="HTML",
        )
        await _atualizar_barra_controle(context.bot, tk_cli["id"], user.id, "cliente")
        return

    botoes = [
        [InlineKeyboardButton(label, callback_data=f"sac|abrir|{chave}")]
        for chave, label in CATEGORIAS_ATENDE.items()
    ]
    rascunhos = context.user_data.get("rascunhos_ticket") or []
    aviso_rascunho = (
        f"\n\n📎 <i>Sua mensagem/anexo ({len(rascunhos)}) já está pronta e será enviada assim que você escolher o assunto.</i>"
        if rascunhos
        else ""
    )
    await msg.reply_text(
        "🫧 <b>Ecco-Atende · Central do Ecco-Mix Trick</b>\n\n"
        "Escolha abaixo o assunto do seu atendimento para abrir um ticket:"
        f"{aviso_rascunho}",
        reply_markup=InlineKeyboardMarkup(botoes),
        parse_mode="HTML",
    )


async def cmd_encerrar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Atalho /encerrar (ou /fechar) para encerrar o ticket ativo sem precisar rolar a tela."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or msg.chat.type != "private":
        return

    tk_atd = await asyncio.to_thread(obter_ticket_atendente, user.id)
    if tk_atd:
        await _remover_barra_controle(context.bot, tk_atd["id"], user.id, "atendente")
        sent = await msg.reply_text(
            f"Tem certeza que deseja encerrar o ticket <b>#{tk_atd['id']}</b>?",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ Sim, encerrar", callback_data=f"sac|fechar_ok|{tk_atd['id']}"),
                    InlineKeyboardButton("🔙 Voltar", callback_data=f"sac|cancel_close|{tk_atd['id']}"),
                ]
            ]),
            parse_mode="HTML",
        )
        await asyncio.to_thread(salvar_ctrl_msg_ticket, tk_atd["id"], "atendente", sent.message_id)
        return

    tk_cli = await asyncio.to_thread(obter_ticket_cliente, user.id)
    if tk_cli:
        await _remover_barra_controle(context.bot, tk_cli["id"], user.id, "cliente")
        sent = await msg.reply_text(
            f"Tem certeza que deseja encerrar o ticket <b>#{tk_cli['id']}</b>?",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ Sim, encerrar", callback_data=f"sac|fechar_ok|{tk_cli['id']}"),
                    InlineKeyboardButton("🔙 Voltar", callback_data=f"sac|cancel_close|{tk_cli['id']}"),
                ]
            ]),
            parse_mode="HTML",
        )
        await asyncio.to_thread(salvar_ctrl_msg_ticket, tk_cli["id"], "cliente", sent.message_id)
        return

    await msg.reply_text("Você não possui nenhum ticket aberto no momento.")


async def cmd_fila(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Atalho /fila (e /tickets) para a equipe ver e filtrar tickets no PV."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    atd = await asyncio.to_thread(obter_atendente, user.id)
    if not atd and not _eh_superadmin(user.id):
        return

    filtro = "todas"
    if context.args:
        arg = context.args[0].lower().strip()
        mapa_arg = {
            "sac": "sac",
            "duvida": "sac",
            "duvidas": "sac",
            "pag": "pagamentos",
            "pagto": "pagamentos",
            "pagamento": "pagamentos",
            "pagamentos": "pagamentos",
            "comprovante": "pagamentos",
            "denuncia": "denuncia",
            "denuncias": "denuncia",
            "sugestao": "sugestao",
            "sugestoes": "sugestao",
        }
        filtro = mapa_arg.get(arg, "todas")

    tk_ativo = await asyncio.to_thread(obter_ticket_atendente, user.id)
    texto, markup = await _montar_painel_fila_pv(filtro, tk_ativo["id"] if tk_ativo else None)

    if msg.chat.type != "private":
        try:
            await context.bot.send_message(chat_id=user.id, text=texto, reply_markup=markup, parse_mode="HTML")
            await msg.reply_text("📩 Enviei o painel da fila e filtros no seu privado!")
        except Exception:
            await msg.reply_text("⚠️ Abra o privado do bot e envie /start primeiro.")
        return

    await msg.reply_text(texto, reply_markup=markup, parse_mode="HTML")



TUTORIAL_LOG_HTML = (
    "📘 <b>Como exportar logs para análise em IA:</b>\n"
    "• <code>/log</code> — exporta todos os tickets encerrados do histórico completo.\n"
    "• <code>/log 7</code> ou <code>/log 30d</code> — exporta apenas os últimos 7 ou 30 dias.\n"
    "• <code>/log sac</code>, <code>/log pagamentos</code>, <code>/log denuncia</code> ou <code>/log sugestao</code> — filtra por assunto.\n"
    "• <code>/log sac 15d</code> — combina assunto e período.\n"
    "• <code>/logteste</code> — gera um log fictício de demonstração (não mexe no banco).\n\n"
    "💡 <i>O arquivo <code>.log</code> já vai com o prompt de auditoria embutido no topo: basta anexar em qualquer IA e pedir para analisar.</i>"
)


async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Gera e envia um arquivo .log consolidado com todas as conversas para análise em IA (apenas SUPER_ADMINS)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return

    args_raw = [a.lower().strip() for a in (context.args or []) if a.strip()]
    if any(t in ("ajuda", "help", "tutorial", "info", "?") for t in args_raw):
        await msg.reply_text(TUTORIAL_LOG_HTML, parse_mode="HTML")
        return

    categoria = None
    dias = None
    invalido = False

    mapa_cat = {
        "sac": "sac",
        "duvida": "sac",
        "duvidas": "sac",
        "pag": "pagamentos",
        "pagto": "pagamentos",
        "pagamento": "pagamentos",
        "pagamentos": "pagamentos",
        "denuncia": "denuncia",
        "denuncias": "denuncia",
        "sugestao": "sugestao",
        "sugestoes": "sugestao",
    }

    for token in args_raw:
        if token in mapa_cat:
            categoria = mapa_cat[token]
        elif re.fullmatch(r"\d+d?", token):
            dias = int(token.rstrip("d"))
        else:
            invalido = True

    if invalido:
        await msg.reply_text(
            "⚠️ Parâmetro não reconhecido.\n\n" + TUTORIAL_LOG_HTML,
            parse_mode="HTML",
        )
        return

    aviso = await msg.reply_text("📦 Gerando log consolidado de atendimentos para análise...")
    buf, stats = await asyncio.to_thread(gerar_log_consolidado_ia, categoria, dias)

    legenda = (
        f"🧠 <b>Log Consolidado Ecco-Atende</b>\n\n"
        f"📂 <b>Filtro:</b> {_esc(stats['cat_titulo'])}\n"
        f"🗓️ <b>Período:</b> {_esc(stats['periodo_titulo'])}\n"
        f"🎫 <b>Tickets encerrados:</b> {stats['total_tickets']}\n"
        f"💬 <b>Mensagens registradas:</b> {stats['total_msgs']}\n"
        f"⏰ <b>Por inatividade:</b> {stats['total_inatividade']}\n\n"
        "<i>Prompt de análise já embutido no arquivo — basta anexar em qualquer IA e pedir para analisar.</i>\n"
        "<i>Envie <code>/log ajuda</code> para ver filtros por período e assunto.</i>"
    )

    destino_chat = user.id if msg.chat.type != "private" else msg.chat.id
    try:
        await context.bot.send_document(
            chat_id=destino_chat,
            document=buf,
            filename=stats["nome_arquivo"],
            caption=legenda,
            parse_mode="HTML",
        )
        if msg.chat.type != "private":
            await aviso.edit_text("📩 Enviei o arquivo <code>.log</code> atualizado no seu privado!", parse_mode="HTML")
        else:
            await aviso.delete()
    except Exception:
        await aviso.edit_text("⚠️ Abra o privado do bot e envie /start primeiro para receber o arquivo.")



async def cmd_logteste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Gera e envia um arquivo .log de demonstração com conversas fictícias para testar análise em IA."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return

    aviso = await msg.reply_text("🧪 Gerando arquivo <code>.log</code> de teste com conversas simuladas...", parse_mode="HTML")
    buf, stats = await asyncio.to_thread(gerar_log_teste_ia)

    legenda = (
        "🧪 <b>Log de Teste · Ecco-Atende (Simulação)</b>\n\n"
        f"🎫 <b>Tickets simulados:</b> {stats['total_tickets']}\n"
        f"💬 <b>Mensagens registradas:</b> {stats['total_msgs']}\n"
        f"⏰ <b>Por inatividade:</b> {stats['total_inatividade']}\n\n"
        "<i>Prompt de análise já embutido no topo do arquivo — basta anexar em qualquer IA e pedir para analisar.</i>\n\n"
        + TUTORIAL_LOG_HTML
    )

    destino_chat = user.id if msg.chat.type != "private" else msg.chat.id
    try:
        await context.bot.send_document(
            chat_id=destino_chat,
            document=buf,
            filename=stats["nome_arquivo"],
            caption=legenda,
            parse_mode="HTML",
        )
        if msg.chat.type != "private":
            await aviso.edit_text("📩 Enviei o <code>.log</code> de teste no seu privado!", parse_mode="HTML")
        else:
            await aviso.delete()
    except Exception:
        await aviso.edit_text("⚠️ Abra o privado do bot e envie /start primeiro para receber o arquivo.")


async def cmd_setgrupo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Define o grupo atual (ou ID informado) como grupo oficial de notificações/fila."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return

    if msg.chat.type in ("group", "supergroup"):
        novo_id = msg.chat.id
        await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(novo_id))
        await msg.reply_text(
            f"✅ Este grupo (<code>{novo_id}</code>) foi salvo como o grupo oficial do <b>Ecco-Atende</b>!",
            parse_mode="HTML",
        )
        return

    if context.args and re.fullmatch(r"-?\d+", context.args[0].strip()):
        novo_id = int(context.args[0].strip())
        await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(novo_id))
        await msg.reply_text(
            f"✅ Grupo da fila atualizado para <code>{novo_id}</code>.",
            parse_mode="HTML",
        )
        return

    atual = await asyncio.to_thread(_get_queue_chat_id)
    await msg.reply_text(
        f"Grupo atual configurado: <code>{atual}</code>\n\n"
        "Envie <code>/setgrupo</code> dentro do grupo da equipe ou use <code>/setgrupo -100...</code> no privado.",
        parse_mode="HTML",
    )


async def cmd_setsticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Configura o sticker separatório entre mensagens/blocos no grupo."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return

    if msg.reply_to_message and msg.reply_to_message.sticker:
        fid = msg.reply_to_message.sticker.file_id
        await asyncio.to_thread(salvar_config_sac, "separator_sticker_id", fid)
        context.user_data.pop("aguardando_sticker_separador", None)
        await msg.reply_text(
            "✅ <b>Sticker separatório configurado com sucesso!</b>\n"
            "Ele será enviado no grupo antes de cada novo ticket ou encerramento.",
            parse_mode="HTML",
        )
        return

    if msg.chat.type == "private":
        context.user_data["aguardando_sticker_separador"] = True
        atual = await asyncio.to_thread(_get_separator_sticker_id)
        status_atual = (
            "<i>(Já existe um sticker ativo no momento; o novo vai substituí-lo.)</i>\n\n"
            if atual
            else ""
        )
        await msg.reply_text(
            f"💠 <b>Configurar Sticker Separatório</b>\n\n{status_atual}"
            "Envie agora o <b>sticker</b> que você quer usar para separar as mensagens no grupo "
            "(ou envie <code>cancelar</code>).\n\n"
            "💡 <i>Dica: você também pode responder qualquer sticker com <code>/setsticker</code> ou usar <code>/remsticker</code> para remover.</i>",
            parse_mode="HTML",
        )
        return

    await msg.reply_text(
        "Responda ao sticker desejado com <code>/setsticker</code> ou envie <code>/setsticker</code> no meu privado.",
        parse_mode="HTML",
    )


async def cmd_remsticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remove o sticker separatório do grupo."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return

    await asyncio.to_thread(salvar_config_sac, "separator_sticker_id", "")
    context.user_data.pop("aguardando_sticker_separador", None)
    await msg.reply_text("✅ Sticker separatório removido.")


async def cmd_addatende(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return

    alvo_id = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        alvo_id = msg.reply_to_message.from_user.id
    elif context.args and context.args[0].isdigit():
        alvo_id = int(context.args[0])

    if not alvo_id:
        await msg.reply_text("Use <code>/addatende ID_DO_USUARIO</code> ou responda à mensagem da pessoa.", parse_mode="HTML")
        return

    ident = await asyncio.to_thread(adicionar_atendente, alvo_id, user.id)
    try:
        if ident:
            await context.bot.send_message(
                chat_id=alvo_id,
                text=(
                    f"🎉 <b>Parabéns! Você foi reativado na equipe do Ecco-Atende!</b>\n\n"
                    f"Seu identificador anônimo atual é <b>{_esc(ident)}</b>. "
                    "Use <code>/fila</code> para ver os tickets ou <code>/identificador NovoNome</code> para trocar."
                ),
                parse_mode="HTML",
            )
        else:
            await context.bot.send_message(
                chat_id=alvo_id,
                text=(
                    "🎉 <b>Parabéns! Você agora faz parte da equipe do Ecco-Atende!</b>\n\n"
                    "Para manter seu anonimato durante os atendimentos, digite agora o seu <b>identificador</b> "
                    "(o apelido que os jogadores vão ver):"
                ),
                parse_mode="HTML",
            )
        await msg.reply_text(f"✅ Usuário <code>{alvo_id}</code> adicionado à equipe Ecco-Atende e notificado no privado.", parse_mode="HTML")
    except Exception:
        await msg.reply_text(
            f"✅ Usuário <code>{alvo_id}</code> adicionado à equipe Ecco-Atende, mas ainda não iniciou este bot. "
            "Peça para abrir o bot e enviar /start para cadastrar o identificador anônimo.",
            parse_mode="HTML",
        )


async def cmd_rematende(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text("Use <code>/rematende ID_DO_USUARIO</code>.", parse_mode="HTML")
        return
    alvo_id = int(context.args[0])
    ok = await asyncio.to_thread(remover_atendente, alvo_id)
    if not ok:
        await msg.reply_text("Não foi possível remover (usuário não é atendente ou está com ticket ativo no momento).")
        return
    await msg.reply_text(f"✅ Usuário <code>{alvo_id}</code> removido da equipe Ecco-Atende.", parse_mode="HTML")


async def cmd_veratendentes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not _eh_superadmin(user.id):
        return
    equipe = await asyncio.to_thread(listar_atendentes_status)
    if not equipe:
        await msg.reply_text("Nenhum atendente cadastrado no Ecco-Atende.")
        return
    linhas = ["💠 <b>Equipe Ecco-Atende</b>\n"]
    for item in equipe:
        ident = _esc(item["identificador"]) if item["identificador"] else "<i>sem identificador</i>"
        estado = f"🔴 atendendo #{item['ticket_ativo']}" if item["ticket_ativo"] else "🟢 livre"
        linhas.append(f"• <b>{ident}</b> (<code>{item['user_id']}</code>) — {estado}")
    await msg.reply_text("\n".join(linhas), parse_mode="HTML")


async def cmd_identificador(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or msg.chat.type != "private":
        return
    atd = await asyncio.to_thread(obter_atendente, user.id)
    if not atd:
        return
    if await asyncio.to_thread(obter_ticket_atendente, user.id):
        await msg.reply_text("Encerre ou transfira seu ticket atual antes de trocar o identificador.")
        return
    novo = " ".join(context.args).strip()
    if not novo:
        context.user_data["aguardando_identificador"] = True
        await msg.reply_text("Digite o novo identificador anônimo que deseja usar:")
        return
    valido, res = validar_identificador(novo)
    if not valido:
        await msg.reply_text(res)
        return
    ok, info = await asyncio.to_thread(definir_identificador, user.id, res)
    context.user_data.pop("aguardando_identificador", None)
    await msg.reply_text(f"✅ Identificador definido como <b>{_esc(info)}</b>." if ok else info, parse_mode="HTML")


async def callback_sac(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    partes = q.data.split("|")
    acao = partes[1]
    uid = q.from_user.id

    if acao == "abrir":
        cat = partes[2]
        if cat not in CATEGORIAS_ATENDE:
            await q.answer("Assunto inválido.", show_alert=True)
            return
        apelido_cli, user_cli = await asyncio.to_thread(
            obter_perfil_jogador_ecco, uid, q.from_user.username or ""
        )
        criado, tk = await asyncio.to_thread(abrir_ticket, uid, cat, f"{apelido_cli} ({user_cli})")
        if not criado:
            await q.answer("Você já tem um ticket aberto.", show_alert=True)
            return

        ticket_id = tk["id"]
        cat_label = CATEGORIAS_ATENDE[cat]
        rascunhos = context.user_data.pop("rascunhos_ticket", [])
        context.user_data.pop("avisado_fila_ticket", None)

        await q.answer("Ticket aberto!")
        extra_enviado = (
            "\n✅ Sua mensagem/anexo anterior já foi anexado ao chamado."
            if rascunhos
            else ""
        )
        await q.edit_message_text(
            f"🫧 <b>Ticket #{ticket_id} aberto!</b>\n"
            f"📂 Assunto: <b>{_esc(cat_label)}</b>{extra_enviado}\n\n"
            "<blockquote>"
            "Pode enviar suas mensagens, comprovantes ou prints aqui mesmo. "
            "Assim que alguém da equipe assumir, você será respondido neste chat.\n\n"
            "⏳ <b>Atenção ao tempo de resposta:</b> como atendemos <b>1 pessoa por vez</b>, "
            "após o início do atendimento há uma tolerância de <b>5 minutos sem resposta</b> "
            "(com avisos a cada 1 minuto) antes do chat ser encerrado automaticamente por inatividade."
            "</blockquote>",
            parse_mode="HTML",
        )

        await _notificar_equipe_fila(
            context.bot,
            ticket_id,
            cat,
            apelido_cli,
            user_cli,
            uid,
            motivo="novo",
        )

        for item in rascunhos:
            await asyncio.to_thread(
                registrar_mensagem_sac,
                ticket_id,
                "cliente",
                uid,
                f"{apelido_cli} ({user_cli})",
                item["conteudo"],
                item["midia_tipo"],
                item["file_id"],
                item.get("msg_id"),
                item.get("reply_to_msg_id"),
                item.get("reply_autor"),
                item.get("reply_trecho"),
            )

        await _atualizar_barra_controle(context.bot, ticket_id, uid, "cliente")
        return

    if acao == "fila":
        atd = await asyncio.to_thread(obter_atendente, uid)
        if not atd and not _eh_superadmin(uid):
            await q.answer("Apenas a equipe Ecco-Atende pode acessar a fila.", show_alert=True)
            return
        filtro = partes[2] if len(partes) > 2 else "todas"
        tk_ativo = await asyncio.to_thread(obter_ticket_atendente, uid)
        texto, markup = await _montar_painel_fila_pv(filtro, tk_ativo["id"] if tk_ativo else None)
        await q.answer()
        try:
            await q.edit_message_text(texto, reply_markup=markup, parse_mode="HTML")
        except Exception:
            pass
        return

    if acao == "ver_tk":
        atd = await asyncio.to_thread(obter_atendente, uid)
        if not atd and not _eh_superadmin(uid):
            await q.answer("Apenas a equipe Ecco-Atende.", show_alert=True)
            return
        ticket_id = int(partes[2])
        filtro = partes[3] if len(partes) > 3 else "todas"
        tk = await asyncio.to_thread(obter_ticket_por_id, ticket_id)
        if not tk or tk["status"] == "fechado":
            await q.answer("Esse ticket já foi encerrado.", show_alert=True)
            return

        cat_label = CATEGORIAS_ATENDE.get(tk["categoria"], tk["categoria"])
        hora = tk["criado_em"].astimezone(TZ_ATENDE).strftime("%d/%m %H:%M")
        historico = await asyncio.to_thread(listar_mensagens_ticket, ticket_id, 6)
        previa_linhas = []
        for m in historico:
            if m["autor_tipo"] == "sistema":
                continue
            quem = tk["apelido_cli"] if m["autor_tipo"] == "cliente" else m["autor_nome"]
            txt = m["conteudo"] or f"[{m['midia_tipo']}]"
            previa_linhas.append(f"• <b>{_esc(quem)}:</b> {_esc(txt[:140])}")
        bloco_previa = "\n".join(previa_linhas) if previa_linhas else "<i>Jogador ainda não enviou mensagem.</i>"

        status_desc = (
            "🟡 <b>Aguardando atendente</b>"
            if tk["status"] == "aberto"
            else f"🟢 <b>Em atendimento com {_esc(tk['atendente_identificador'] or 'equipe')}</b>"
        )

        botoes = []
        if tk["status"] == "aberto":
            botoes.append([InlineKeyboardButton(f"🎧 Assumir ticket #{ticket_id}", callback_data=f"sac|aceitar|{ticket_id}")])
        botoes.append([InlineKeyboardButton("🔙 Voltar para a fila", callback_data=f"sac|fila|{filtro}")])

        await q.answer()
        await q.edit_message_text(
            f"🎫 <b>Detalhes do Ticket #{ticket_id}</b>\n\n"
            f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
            f"🫧 <b>Jogador:</b> {_esc(tk['apelido_cli'])} ({_esc(tk['user_cli'])}) · <code>{tk['cliente_id']}</code>\n"
            f"🕒 <b>Aberto em:</b> {hora}\n"
            f"📌 <b>Status:</b> {status_desc}\n\n"
            f"<blockquote>💬 <b>Prévia da conversa:</b>\n{bloco_previa}</blockquote>",
            reply_markup=InlineKeyboardMarkup(botoes),
            parse_mode="HTML",
        )
        return

    if acao == "aceitar":
        ticket_id = int(partes[2])
        ok, erro, tk = await asyncio.to_thread(aceitar_ticket, ticket_id, uid)
        if not ok:
            await q.answer(erro, show_alert=True)
            return

        await q.answer("Ticket assumido!")
        apelido_cli, user_cli = await asyncio.to_thread(obter_perfil_jogador_ecco, tk["cliente_id"])
        cat_label = CATEGORIAS_ATENDE.get(tk["categoria"], tk["categoria"])

        eh_privado = bool(q.message and q.message.chat and q.message.chat.type == "private")
        texto_gp_atendendo = (
            f"✅ <b>Ticket #{ticket_id} em atendimento</b>\n\n"
            f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
            f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)})\n"
            f"💠 <b>Atendente:</b> {_esc(tk['identificador'])}"
        )

        if eh_privado:
            try:
                await q.edit_message_text(
                    f"🎧 <b>Você assumiu o ticket #{ticket_id}</b>\n\n"
                    f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                    f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)}) · <code>{tk['cliente_id']}</code>\n\n"
                    "Tudo o que você digitar aqui vai direto para o jogador com o identificador "
                    f"<b>{_esc(tk['identificador'])}</b>.",
                    parse_mode="HTML",
                )
            except Exception:
                pass

            if tk.get("queue_chat_id") and tk.get("queue_msg_id"):
                try:
                    await context.bot.edit_message_text(
                        chat_id=tk["queue_chat_id"],
                        message_id=tk["queue_msg_id"],
                        text=texto_gp_atendendo,
                        parse_mode="HTML",
                    )
                except Exception:
                    queue_id = await asyncio.to_thread(_get_queue_chat_id)
                    await _enviar_grupo_seguro(
                        context.bot,
                        queue_id,
                        f"✅ <b>Ticket #{ticket_id}</b> ({_esc(cat_label)}) assumido no PV por <b>{_esc(tk['identificador'])}</b>.",
                        com_separador=True,
                    )
            else:
                queue_id = await asyncio.to_thread(_get_queue_chat_id)
                await _enviar_grupo_seguro(
                    context.bot,
                    queue_id,
                    f"✅ <b>Ticket #{ticket_id}</b> ({_esc(cat_label)}) assumido no PV por <b>{_esc(tk['identificador'])}</b>.",
                    com_separador=True,
                )
        else:
            try:
                await q.edit_message_text(texto_gp_atendendo, parse_mode="HTML")
            except Exception:
                pass

            await context.bot.send_message(
                chat_id=uid,
                text=(
                    f"🎧 <b>Você assumiu o ticket #{ticket_id}</b>\n\n"
                    f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                    f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)}) · <code>{tk['cliente_id']}</code>\n\n"
                    "Tudo o que você digitar aqui vai direto para o jogador com o identificador "
                    f"<b>{_esc(tk['identificador'])}</b>."
                ),
                parse_mode="HTML",
            )

        historico = await asyncio.to_thread(listar_mensagens_ticket, ticket_id)
        mapa_origem_para_atd: dict[int, int] = {}
        for m in historico:
            if m["autor_tipo"] == "cliente":
                header = _anexar_reply_no_quote(
                    f"🫧 <b>{_esc(apelido_cli)}</b> · {_esc(user_cli)}",
                    m if m.get("reply_trecho") else None,
                )
                target_reply = (
                    mapa_origem_para_atd.get(m["reply_to_msg_id"])
                    if m.get("reply_to_msg_id")
                    else None
                )
                sent_msg = await _enviar_com_quote(
                    context.bot,
                    uid,
                    header,
                    m["midia_tipo"],
                    m["file_id"],
                    m["conteudo"],
                    reply_to_message_id=target_reply,
                )
                if sent_msg and m.get("origem_msg_id"):
                    mapa_origem_para_atd[m["origem_msg_id"]] = sent_msg.message_id
                    await asyncio.to_thread(
                        salvar_link_mensagem_sac,
                        ticket_id,
                        tk["cliente_id"],
                        m["origem_msg_id"],
                        uid,
                        sent_msg.message_id,
                    )

        await _atualizar_barra_controle(context.bot, ticket_id, uid, "atendente")

        try:
            await context.bot.send_message(
                chat_id=tk["cliente_id"],
                text=f"💠 <b>{_esc(tk['identificador'])}</b> assumiu o seu atendimento (<b>#{ticket_id}</b>). Pode enviar suas mensagens por aqui!",
                parse_mode="HTML",
            )
            await _atualizar_barra_controle(context.bot, ticket_id, tk["cliente_id"], "cliente")
        except Exception:
            pass
        return

    if acao == "transferir":
        ticket_id = int(partes[2])
        tk = await asyncio.to_thread(obter_ticket_atendente, uid)
        if not tk or tk["id"] != ticket_id:
            await q.answer("Este ticket não está mais com você.", show_alert=True)
            return

        equipe = await asyncio.to_thread(listar_atendentes_status)
        botoes = []
        for membro in equipe:
            if membro["user_id"] == uid or not membro["identificador"]:
                continue
            if membro["ticket_ativo"]:
                botoes.append([
                    InlineKeyboardButton(
                        f"🔴 {membro['identificador']} (ocupado)",
                        callback_data="sac|noop",
                    )
                ])
            else:
                botoes.append([
                    InlineKeyboardButton(
                        f"🟢 {membro['identificador']}",
                        callback_data=f"sac|trans_to|{ticket_id}|{membro['user_id']}",
                    )
                ])
        botoes.append([InlineKeyboardButton("📥 Devolver para a fila", callback_data=f"sac|trans_to|{ticket_id}|0")])
        botoes.append([InlineKeyboardButton("🔙 Cancelar", callback_data=f"sac|painel|{ticket_id}")])

        await q.answer()
        await q.edit_message_text(
            f"🔄 <b>Transferir ticket #{ticket_id}</b>\n\nEscolha um atendente livre ou devolva o chamado para a fila:",
            reply_markup=InlineKeyboardMarkup(botoes),
            parse_mode="HTML",
        )
        return

    if acao == "trans_to":
        ticket_id = int(partes[2])
        dest_raw = int(partes[3])
        destino_id = dest_raw if dest_raw > 0 else None
        ok, erro, res = await asyncio.to_thread(transferir_ticket, ticket_id, uid, destino_id)
        if not ok:
            await q.answer(erro, show_alert=True)
            return

        await q.answer("Ticket transferido!")
        apelido_cli, user_cli = await asyncio.to_thread(obter_perfil_jogador_ecco, res["cliente_id"])
        cat_label = CATEGORIAS_ATENDE.get(res["categoria"], res["categoria"])

        msg_origem_id = q.message.message_id if q.message else None
        await _remover_barra_controle(context.bot, ticket_id, uid, "atendente", preservar_msg_id=msg_origem_id)

        if destino_id is None:
            await q.edit_message_text(f"📥 Ticket <b>#{ticket_id}</b> devolvido para a fila. Você está livre novamente.", parse_mode="HTML")
            await _notificar_equipe_fila(
                context.bot,
                ticket_id,
                res["categoria"],
                apelido_cli,
                user_cli,
                res["cliente_id"],
                motivo="devolvido",
            )
            try:
                await context.bot.send_message(
                    chat_id=res["cliente_id"],
                    text=f"🔄 Seu atendimento <b>#{ticket_id}</b> retornou para a fila e logo será assumido por outro membro da equipe.",
                    parse_mode="HTML",
                )
                await _atualizar_barra_controle(context.bot, ticket_id, res["cliente_id"], "cliente")
            except Exception:
                pass
            return

        await q.edit_message_text(
            f"✅ Ticket <b>#{ticket_id}</b> transferido para <b>{_esc(res['novo_identificador'])}</b>. Você está livre novamente.",
            parse_mode="HTML",
        )

        historico = await asyncio.to_thread(listar_mensagens_ticket, ticket_id, 10)
        resumo_linhas = []
        for m in historico:
            if m["autor_tipo"] == "sistema":
                continue
            quem = apelido_cli if m["autor_tipo"] == "cliente" else m["autor_nome"]
            txt = m["conteudo"] or f"[{m['midia_tipo']}]"
            resumo_linhas.append(f"• <b>{_esc(quem)}:</b> {_esc(txt[:180])}")
        bloco_hist = "\n".join(resumo_linhas) if resumo_linhas else "<i>Sem mensagens anteriores.</i>"

        await context.bot.send_message(
            chat_id=destino_id,
            text=(
                f"🔄 <b>Ticket #{ticket_id} transferido para você!</b>\n\n"
                f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)}) · <code>{res['cliente_id']}</code>\n\n"
                f"<blockquote>📜 <b>Últimas mensagens:</b>\n{bloco_hist}</blockquote>\n\n"
                "Envie suas mensagens normalmente aqui no privado."
            ),
            parse_mode="HTML",
        )
        await _atualizar_barra_controle(context.bot, ticket_id, destino_id, "atendente")

        try:
            await context.bot.send_message(
                chat_id=res["cliente_id"],
                text=f"🔄 Seu atendimento <b>#{ticket_id}</b> foi transferido para <b>{_esc(res['novo_identificador'])}</b>.",
                parse_mode="HTML",
            )
            await _atualizar_barra_controle(context.bot, ticket_id, res["cliente_id"], "cliente")
        except Exception:
            pass
        return

    if acao == "painel":
        ticket_id = int(partes[2])
        tk = await asyncio.to_thread(obter_ticket_atendente, uid)
        if not tk or tk["id"] != ticket_id:
            await q.answer("Ticket não está mais ativo com você.", show_alert=True)
            return
        apelido_cli, user_cli = await asyncio.to_thread(obter_perfil_jogador_ecco, tk["cliente_id"])
        await q.answer()
        await q.edit_message_text(
            f"🎧 <b>Atendendo ticket #{ticket_id}</b>\n"
            f"🫧 Jogador: <b>{_esc(apelido_cli)}</b> ({_esc(user_cli)})",
            reply_markup=_teclado_atendente(ticket_id),
            parse_mode="HTML",
        )
        return

    if acao == "fechar_ask":
        ticket_id = int(partes[2])
        await q.answer()
        await q.edit_message_text(
            f"Tem certeza que deseja encerrar o ticket <b>#{ticket_id}</b>?",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ Sim, encerrar", callback_data=f"sac|fechar_ok|{ticket_id}"),
                    InlineKeyboardButton("🔙 Voltar", callback_data=f"sac|cancel_close|{ticket_id}"),
                ]
            ]),
            parse_mode="HTML",
        )
        return

    if acao == "cancel_close":
        ticket_id = int(partes[2])
        tk_atd = await asyncio.to_thread(obter_ticket_atendente, uid)
        await q.answer()
        if tk_atd and tk_atd["id"] == ticket_id:
            apelido_cli, user_cli = await asyncio.to_thread(obter_perfil_jogador_ecco, tk_atd["cliente_id"])
            await q.edit_message_text(
                f"🎧 <b>Atendendo ticket #{ticket_id}</b>\n🫧 Jogador: <b>{_esc(apelido_cli)}</b> ({_esc(user_cli)})",
                reply_markup=_teclado_atendente(ticket_id),
                parse_mode="HTML",
            )
        else:
            await q.edit_message_text(
                f"🫧 Ticket <b>#{ticket_id}</b> continua aberto.",
                reply_markup=_teclado_cliente(ticket_id),
                parse_mode="HTML",
            )
        return

    if acao == "fechar_ok":
        ticket_id = int(partes[2])
        atd = await asyncio.to_thread(obter_atendente, uid)
        papel = f"Ecco-Atende ({atd['identificador']})" if atd else "Jogador"
        ok, info, mensagens = await asyncio.to_thread(
            encerrar_ticket_no_banco, ticket_id, uid, papel, "manual"
        )
        if not ok:
            await q.answer("Esse ticket já estava encerrado.", show_alert=True)
            return

        await q.answer("Ticket encerrado!")
        msg_clicada_id = q.message.message_id if q.message else None
        await q.edit_message_text(
            f"✅ Ticket <b>#{ticket_id}</b> encerrado com sucesso.\n"
            "📦 Gerando e enviando o arquivo completo da conversa no grupo...",
            parse_mode="HTML",
        )

        eh_atendente = bool(atd)
        await _finalizar_e_arquivar_ticket(
            context.bot,
            info,
            mensagens,
            notificar_cliente=eh_atendente,
            notificar_atendente=not eh_atendente,
            preservar_cli_msg_id=msg_clicada_id if not eh_atendente else None,
            preservar_atd_msg_id=msg_clicada_id if eh_atendente else None,
        )

        try:
            await q.edit_message_text(
                f"✅ Ticket <b>#{ticket_id}</b> encerrado com sucesso!\n"
                f"📁 Arquivo <code>{_esc(info['nome_arquivo'])}</code> enviado no grupo.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    if acao == "noop":
        await q.answer("Este atendente já está em outro atendimento no momento.", show_alert=True)


async def handler_migracao_grupo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Atualiza automaticamente o ID do grupo no banco se o Telegram migrar o grupo para supergrupo."""
    msg = update.effective_message
    if not msg:
        return
    if msg.migrate_to_chat_id:
        await asyncio.to_thread(salvar_config_sac, "queue_chat_id", str(msg.migrate_to_chat_id))
        print(f"ℹ️ Grupo migrado para supergrupo: {msg.migrate_to_chat_id}", flush=True)


async def handler_reacao_privada(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Espelha exatamente a reação de emoji feita pelo cliente ou atendente no PV do outro."""
    mr = update.message_reaction
    if not mr or not mr.chat or mr.chat.type != "private":
        return
    if mr.user and mr.user.is_bot:
        return

    destino = await asyncio.to_thread(obter_destino_reacao_sac, mr.chat.id, mr.message_id)
    if not destino:
        return

    dest_chat_id, dest_msg_id = destino
    novas = list(mr.new_reaction or [])

    if not novas:
        try:
            await context.bot.set_message_reaction(
                chat_id=dest_chat_id,
                message_id=dest_msg_id,
                reaction=[],
            )
        except Exception:
            pass
        return

    try:
        await context.bot.set_message_reaction(
            chat_id=dest_chat_id,
            message_id=dest_msg_id,
            reaction=novas,
        )
    except Exception:
        emojis_padrao = [
            ReactionTypeEmoji(emoji=r.emoji)
            for r in novas
            if getattr(r, "emoji", None)
        ]
        if emojis_padrao:
            try:
                await context.bot.set_message_reaction(
                    chat_id=dest_chat_id,
                    message_id=dest_msg_id,
                    reaction=emojis_padrao,
                )
            except Exception:
                pass


async def handler_mensagem_privada(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or msg.chat.type != "private":
        return

    # 0. Superadmin configurando sticker separatório via /setsticker
    if _eh_superadmin(user.id) and context.user_data.get("aguardando_sticker_separador"):
        if msg.sticker:
            fid = msg.sticker.file_id
            await asyncio.to_thread(salvar_config_sac, "separator_sticker_id", fid)
            context.user_data.pop("aguardando_sticker_separador", None)
            await msg.reply_text(
                "✅ <b>Sticker separatório salvo!</b>\n"
                "Agora ele vai aparecer no grupo separando cada novo bloco de mensagem.",
                parse_mode="HTML",
            )
            return
        if msg.text and msg.text.strip().lower() in ("cancelar", "sair"):
            context.user_data.pop("aguardando_sticker_separador", None)
            await msg.reply_text("❌ Configuração de sticker cancelada.")
            return
        await msg.reply_text("Envie um <b>sticker</b> válido agora ou digite <code>cancelar</code>.", parse_mode="HTML")
        return

    # 1. Equipe Ecco-Atende
    atd = await asyncio.to_thread(obter_atendente, user.id)
    if atd:
        if not atd["identificador"] or context.user_data.get("aguardando_identificador"):
            valido, res = validar_identificador(msg.text or "")
            if not valido:
                await msg.reply_text(res)
                return
            ok, info = await asyncio.to_thread(definir_identificador, user.id, res)
            if not ok:
                await msg.reply_text(info)
                return
            context.user_data.pop("aguardando_identificador", None)
            await msg.reply_text(
                f"✅ Perfeito! Seu identificador anônimo agora é <b>{_esc(info)}</b>.\n\n"
                "Use <code>/fila</code> a qualquer momento para ver e filtrar os tickets no privado.",
                parse_mode="HTML",
            )
            return

        tk_ativo = await asyncio.to_thread(obter_ticket_atendente, user.id)
        if not tk_ativo:
            contagem = await asyncio.to_thread(contar_fila_por_categoria)
            total_abertos = sum(contagem.values())
            await msg.reply_text(
                f"🫧 Você não está com nenhum ticket ativo agora (<b>{total_abertos}</b> na fila).\n"
                "Toque abaixo para abrir a fila e filtrar por assunto:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"📋 Abrir fila de tickets ({total_abertos})", callback_data="sac|fila|todas")]
                ]),
                parse_mode="HTML",
            )
            return

        midia_tipo, file_id, conteudo = _extrair_conteudo_mensagem(msg)
        reply_ctx = await _resolver_reply_privado(
            tk_ativo["id"], msg, user.id, atd["identificador"]
        )
        await asyncio.to_thread(
            registrar_mensagem_sac,
            tk_ativo["id"],
            "atendente",
            user.id,
            atd["identificador"],
            conteudo,
            midia_tipo,
            file_id,
            msg.message_id,
            reply_ctx["origem_msg_id"] if reply_ctx else None,
            reply_ctx["reply_autor"] if reply_ctx else None,
            reply_ctx["reply_trecho"] if reply_ctx else None,
        )
        header = _anexar_reply_no_quote(
            f"💠 <b>{_esc(atd['identificador'])}</b> · Ecco-Atende",
            reply_ctx,
        )
        target_reply_id = (
            reply_ctx["dest_msg_id"]
            if reply_ctx and reply_ctx.get("dest_chat_id") == tk_ativo["cliente_id"]
            else None
        )
        sent_msg = await _enviar_com_quote(
            context.bot,
            tk_ativo["cliente_id"],
            header,
            midia_tipo,
            file_id,
            conteudo,
            reply_to_message_id=target_reply_id,
        )
        if not sent_msg:
            await msg.reply_text("⚠️ Não foi possível entregar ao jogador (ele pode ter bloqueado o bot).")
        else:
            await asyncio.to_thread(
                salvar_link_mensagem_sac,
                tk_ativo["id"],
                tk_ativo["cliente_id"],
                sent_msg.message_id,
                user.id,
                msg.message_id,
            )
            await _atualizar_barra_controle(context.bot, tk_ativo["id"], tk_ativo["cliente_id"], "cliente")
        await _atualizar_barra_controle(context.bot, tk_ativo["id"], user.id, "atendente")
        return

    # 2. Jogador
    tk_cli = await asyncio.to_thread(obter_ticket_cliente, user.id)
    if not tk_cli:
        midia_tipo, file_id, conteudo = _extrair_conteudo_mensagem(msg)
        apelido_cli, _ = await asyncio.to_thread(
            obter_perfil_jogador_ecco, user.id, user.username or ""
        )
        reply_ctx = await _resolver_reply_privado(None, msg, user.id, apelido_cli)
        rascunhos = context.user_data.setdefault("rascunhos_ticket", [])
        if len(rascunhos) < 10:
            rascunhos.append({
                "midia_tipo": midia_tipo,
                "file_id": file_id,
                "conteudo": conteudo,
                "msg_id": msg.message_id,
                "reply_to_msg_id": msg.reply_to_message.message_id if msg.reply_to_message else None,
                "reply_autor": reply_ctx["reply_autor"] if reply_ctx else None,
                "reply_trecho": reply_ctx["reply_trecho"] if reply_ctx else None,
            })
        if len(rascunhos) == 1:
            await cmd_start(update, context)
        return

    apelido_cli, user_cli = await asyncio.to_thread(
        obter_perfil_jogador_ecco, user.id, user.username or ""
    )
    midia_tipo, file_id, conteudo = _extrair_conteudo_mensagem(msg)
    reply_ctx = await _resolver_reply_privado(
        tk_cli["id"], msg, user.id, apelido_cli
    )
    await asyncio.to_thread(
        registrar_mensagem_sac,
        tk_cli["id"],
        "cliente",
        user.id,
        f"{apelido_cli} ({user_cli})",
        conteudo,
        midia_tipo,
        file_id,
        msg.message_id,
        reply_ctx["origem_msg_id"] if reply_ctx else None,
        reply_ctx["reply_autor"] if reply_ctx else None,
        reply_ctx["reply_trecho"] if reply_ctx else None,
    )

    if tk_cli["status"] == "em_atendimento" and tk_cli["atendente_id"]:
        header = _anexar_reply_no_quote(
            f"🫧 <b>{_esc(apelido_cli)}</b> · {_esc(user_cli)}",
            reply_ctx,
        )
        target_reply_id = (
            reply_ctx["dest_msg_id"]
            if reply_ctx and reply_ctx.get("dest_chat_id") == tk_cli["atendente_id"]
            else None
        )
        sent_msg = await _enviar_com_quote(
            context.bot,
            tk_cli["atendente_id"],
            header,
            midia_tipo,
            file_id,
            conteudo,
            reply_to_message_id=target_reply_id,
        )
        if sent_msg:
            await asyncio.to_thread(
                salvar_link_mensagem_sac,
                tk_cli["id"],
                user.id,
                msg.message_id,
                tk_cli["atendente_id"],
                sent_msg.message_id,
            )
            await _atualizar_barra_controle(context.bot, tk_cli["id"], tk_cli["atendente_id"], "atendente")
        await _atualizar_barra_controle(context.bot, tk_cli["id"], user.id, "cliente")
    else:
        if context.user_data.get("avisado_fila_ticket") != tk_cli["id"]:
            context.user_data["avisado_fila_ticket"] = tk_cli["id"]
            await msg.reply_text(
                f"📩 Recebido no ticket <b>#{tk_cli['id']}</b>! Pode enviar mais mensagens ou prints se precisar; "
                "assim que alguém da equipe assumir, você será respondido por aqui.",
                parse_mode="HTML",
            )
        await _atualizar_barra_controle(context.bot, tk_cli["id"], user.id, "cliente")


async def _keepalive_loop(url: str):
    """Faz ping leve a cada 10 min na própria URL pública para reduzir cold start no Render."""
    if not url:
        return
    ping_url = f"{url.rstrip('/')}/ping"
    await asyncio.sleep(300)
    while True:
        try:
            async with web.ClientSession() as sess:
                async with sess.get(ping_url, timeout=8) as resp:
                    _ = resp.status
        except Exception:
            pass
        await asyncio.sleep(600)


async def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .request(HTTPXRequest(connection_pool_size=16, connect_timeout=30, read_timeout=30, write_timeout=30))
        .updater(None)
        .build()
    )

    app.add_handler(CommandHandler(["start", "suporte", "ticket", "atendimento"], cmd_start))
    app.add_handler(CommandHandler(["encerrar", "fechar"], cmd_encerrar))
    app.add_handler(CommandHandler(["fila", "tickets"], cmd_fila))
    app.add_handler(CommandHandler(["log", "exportarlog", "logs"], cmd_log))
    app.add_handler(CommandHandler("logteste", cmd_logteste))
    app.add_handler(CommandHandler("setgrupo", cmd_setgrupo))
    app.add_handler(CommandHandler("setsticker", cmd_setsticker))
    app.add_handler(CommandHandler("remsticker", cmd_remsticker))
    app.add_handler(CommandHandler(["addatende", "addsac"], cmd_addatende))
    app.add_handler(CommandHandler(["rematende", "remsac"], cmd_rematende))
    app.add_handler(CommandHandler(["veratendentes", "versac"], cmd_veratendentes))
    app.add_handler(CommandHandler("identificador", cmd_identificador))
    app.add_handler(CallbackQueryHandler(callback_sac, pattern=r"^sac\|"))
    app.add_handler(MessageReactionHandler(handler_reacao_privada))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, handler_migracao_grupo))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, handler_mensagem_privada))

    async def handle_webhook(request):
        try:
            data = await request.json()
            update = Update.de_json(data, app.bot)
            await app.update_queue.put(update)
        except Exception as exc:
            print(f"⚠️ Erro no webhook Ecco-Atende: {exc}", flush=True)
        return web.Response(text="OK")

    async def handle_health(request):
        return web.Response(text="Ecco-Atende online!")

    web_app = web.Application()
    web_app.router.add_post("/webhook", handle_webhook)
    web_app.router.add_get("/", handle_health)
    web_app.router.add_get("/ping", handle_health)

    runner = web.AppRunner(web_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await asyncio.to_thread(criar_schema_sac)
    await app.initialize()
    await app.start()
    await app.bot.set_my_commands([
        BotCommand("start", "Abrir central de atendimento"),
        BotCommand("encerrar", "Encerrar ticket em andamento"),
        BotCommand("fila", "Ver e filtrar tickets abertos (equipe)"),
        BotCommand("identificador", "Alterar apelido anônimo (equipe)"),
        BotCommand("log", "Exportar log de conversas para IA (admin)"),
        BotCommand("logteste", "Gerar log fictício de teste para IA (admin)"),
        BotCommand("setsticker", "Definir sticker separatório do grupo (admin)"),
    ])
    await app.bot.set_webhook(url=f"{WEBHOOK_URL}/webhook", allowed_updates=Update.ALL_TYPES)
    keepalive_task = asyncio.create_task(_keepalive_loop(WEBHOOK_URL))
    inatividade_task = asyncio.create_task(_monitor_inatividade_loop(app.bot))
    print(f"✅ Ecco-Atende online em {WEBHOOK_URL}/webhook", flush=True)

    try:
        await asyncio.Event().wait()
    finally:
        for t in (keepalive_task, inatividade_task):
            try:
                t.cancel()
            except Exception:
                pass
        await runner.shutdown()
        await app.stop()
        await runner.cleanup()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
