import os
import io
import base64
import logging
from typing import Optional, Tuple, Dict, Any

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    MessageReactionHandler,
    ContextTypes,
    filters,
)

from sac_store import SacStore, gerar_codigo_atendente, gerar_preview_mensagem

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("ecco-atende")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_GROUP_ID = int(os.getenv("ADMIN_GROUP_ID", "0"))
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "10000"))

store: Optional[SacStore] = None


def get_store() -> SacStore:
    global store
    if store is None:
        store = SacStore()
        store.init_db()
    return store


# ---------------- Extração de Mídia & Reply ---------------- #

async def extrair_conteudo_mensagem(
    msg: Message,
    context: ContextTypes.DEFAULT_TYPE,
) -> Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str]]:
    """
    Retorna: (tipo_conteudo, texto, arquivo_nome, mime_type, midia_base64)
    """
    texto = msg.text or msg.caption or ""
    file_id = None
    tipo = "texto"
    arquivo_nome = None
    mime_type = None

    if msg.photo:
        tipo = "foto"
        foto = msg.photo[-1]
        file_id = foto.file_id
        arquivo_nome = f"foto_{msg.message_id}.jpg"
        mime_type = "image/jpeg"
    elif msg.document:
        tipo = "documento"
        doc = msg.document
        file_id = doc.file_id
        arquivo_nome = doc.file_name or f"documento_{msg.message_id}"
        mime_type = doc.mime_type or "application/octet-stream"
    elif msg.voice:
        tipo = "voz"
        file_id = msg.voice.file_id
        arquivo_nome = f"voz_{msg.message_id}.ogg"
        mime_type = msg.voice.mime_type or "audio/ogg"
    elif msg.audio:
        tipo = "audio"
        file_id = msg.audio.file_id
        arquivo_nome = msg.audio.file_name or f"audio_{msg.message_id}.mp3"
        mime_type = msg.audio.mime_type or "audio/mpeg"
    elif msg.video:
        tipo = "video"
        file_id = msg.video.file_id
        arquivo_nome = msg.video.file_name or f"video_{msg.message_id}.mp4"
        mime_type = msg.video.mime_type or "video/mp4"
    elif msg.animation:
        tipo = "animacao"
        file_id = msg.animation.file_id
        arquivo_nome = msg.animation.file_name or f"animacao_{msg.message_id}.mp4"
        mime_type = msg.animation.mime_type or "video/mp4"
    elif msg.sticker:
        tipo = "sticker"
        file_id = msg.sticker.file_id
        if msg.sticker.is_video:
            arquivo_nome = f"sticker_{msg.message_id}.webm"
            mime_type = "video/webm"
        else:
            arquivo_nome = f"sticker_{msg.message_id}.webp"
            mime_type = "image/webp"

    midia_b64 = None
    if file_id:
        try:
            tg_file = await context.bot.get_file(file_id)
            buf = io.BytesIO()
            await tg_file.download_to_memory(out=buf)
            # Limite de 12 MB para manter o HTML portátil e rápido
            if buf.tell() <= 12 * 1024 * 1024:
                midia_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as exc:
            logger.warning("Falha ao baixar mídia %s para Base64: %s", file_id, exc)

    return tipo, texto, arquivo_nome, mime_type, midia_b64


def extrair_info_reply_telegram(
    reply_msg: Message,
    ticket: Dict[str, Any],
    remetente_atual_tipo: str,
) -> Tuple[str, str]:
    """
    Fallback caso a mensagem respondida não esteja indexada pelo message_id no banco.
    Preserva o anonimato do atendente.
    """
    cliente_id = ticket["cliente_id"]
    atendente_rotulo = ticket.get("atendente_codigo") or "Atendente"

    if reply_msg.from_user and reply_msg.from_user.is_bot:
        # Mensagem espelhada pelo próprio bot: se quem respondeu é o cliente, a msg original veio do atendente (e vice-versa)
        autor = atendente_rotulo if remetente_atual_tipo == "cliente" else "Cliente"
    elif reply_msg.from_user and reply_msg.from_user.id == cliente_id:
        autor = "Cliente"
    else:
        autor = atendente_rotulo

    if reply_msg.photo:
        tipo = "foto"
        nome = None
    elif reply_msg.document:
        tipo = "documento"
        nome = reply_msg.document.file_name
    elif reply_msg.voice:
        tipo = "voz"
        nome = None
    elif reply_msg.audio:
        tipo = "audio"
        nome = reply_msg.audio.file_name
    elif reply_msg.video:
        tipo = "video"
        nome = None
    elif reply_msg.sticker:
        tipo = "sticker"
        nome = None
    elif reply_msg.animation:
        tipo = "animacao"
        nome = None
    else:
        tipo = "texto"
        nome = None

    texto_ref = reply_msg.text or reply_msg.caption or ""
    preview = gerar_preview_mensagem(tipo, texto_ref, nome)
    return autor, preview


def resolver_contexto_reply(
    db: SacStore,
    ticket: Dict[str, Any],
    msg: Message,
    remetente_atual_tipo: str,
) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[int]]:
    """
    Resolve tanto o contexto de citação para o HTML (reply_to_db_id, reply_to_autor, reply_to_preview)
    quanto o target_reply_msg_id no chat de destino do Telegram!
    """
    reply = msg.reply_to_message
    if not reply:
        return None, None, None, None

    ticket_id = ticket["id"]
    ref_db = db.buscar_mensagem_por_tg_id(ticket_id, reply.message_id)

    target_reply_tg_id: Optional[int] = None
    if ref_db:
        reply_db_id = ref_db["id"]
        reply_autor = ref_db["remetente_rotulo"]
        reply_preview = gerar_preview_mensagem(
            ref_db.get("tipo_conteudo", "texto"),
            ref_db.get("texto"),
            ref_db.get("arquivo_nome"),
        )
        # Descobre qual ID usar no chat do destinatário ao espelhar o reply no Telegram
        if ref_db.get("origem_msg_id") == reply.message_id:
            target_reply_tg_id = ref_db.get("destino_msg_id")
        elif ref_db.get("destino_msg_id") == reply.message_id:
            target_reply_tg_id = ref_db.get("origem_msg_id")
        return reply_db_id, reply_autor, reply_preview, target_reply_tg_id

    reply_autor, reply_preview = extrair_info_reply_telegram(reply, ticket, remetente_atual_tipo)
    return None, reply_autor, reply_preview, None


# ---------------- Envio de Espelho & Exportação ---------------- #

async def enviar_copia_mensagem(
    context: ContextTypes.DEFAULT_TYPE,
    chat_destino: int,
    msg: Message,
    prefixo: str = "",
    reply_to_message_id: Optional[int] = None,
) -> Optional[Message]:
    kwargs: Dict[str, Any] = {}
    if reply_to_message_id:
        kwargs["reply_to_message_id"] = reply_to_message_id
        kwargs["allow_sending_without_reply"] = True

    legenda = msg.caption or ""
    texto_completo_legenda = f"{prefixo}{legenda}".strip() if prefixo else legenda

    if msg.text:
        corpo = f"{prefixo}{msg.text}" if prefixo else msg.text
        return await context.bot.send_message(chat_id=chat_destino, text=corpo, **kwargs)
    if msg.photo:
        return await context.bot.send_photo(
            chat_id=chat_destino,
            photo=msg.photo[-1].file_id,
            caption=texto_completo_legenda or None,
            **kwargs,
        )
    if msg.document:
        return await context.bot.send_document(
            chat_id=chat_destino,
            document=msg.document.file_id,
            caption=texto_completo_legenda or None,
            **kwargs,
        )
    if msg.voice:
        return await context.bot.send_voice(
            chat_id=chat_destino,
            voice=msg.voice.file_id,
            caption=texto_completo_legenda or None,
            **kwargs,
        )
    if msg.audio:
        return await context.bot.send_audio(
            chat_id=chat_destino,
            audio=msg.audio.file_id,
            caption=texto_completo_legenda or None,
            **kwargs,
        )
    if msg.video:
        return await context.bot.send_video(
            chat_id=chat_destino,
            video=msg.video.file_id,
            caption=texto_completo_legenda or None,
            **kwargs,
        )
    if msg.animation:
        return await context.bot.send_animation(
            chat_id=chat_destino,
            animation=msg.animation.file_id,
            caption=texto_completo_legenda or None,
            **kwargs,
        )
    if msg.sticker:
        if prefixo:
            await context.bot.send_message(chat_id=chat_destino, text=prefixo.strip())
        return await context.bot.send_sticker(
            chat_id=chat_destino,
            sticker=msg.sticker.file_id,
            **kwargs,
        )
    return None


async def enviar_exportacao_html_admin(
    db: SacStore,
    context: ContextTypes.DEFAULT_TYPE,
    ticket: Dict[str, Any],
    chat_destino: Optional[int] = None,
) -> None:
    destino = chat_destino or ADMIN_GROUP_ID
    if not destino:
        return
    try:
        nome_arq, conteudo_html = db.gerar_html_ticket(ticket["id"])
        bio = io.BytesIO(conteudo_html.encode("utf-8"))
        bio.name = nome_arq
        caption = (
            f"📁 Histórico do ticket {ticket['protocolo']}\n"
            f"👤 Cliente: {ticket.get('cliente_nome') or 'Cliente'} (ID {ticket['cliente_id']})\n"
            f"🎧 Atendente: {ticket.get('atendente_codigo') or 'Não atribuído'}"
        )
        await context.bot.send_document(chat_id=destino, document=bio, caption=caption)
    except Exception as exc:
        logger.exception("Erro ao exportar HTML do ticket %s: %s", ticket["id"], exc)


# ---------------- Comandos ---------------- #

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or msg.chat.type != "private":
        return

    db = get_store()
    ativo = db.obter_ticket_ativo_cliente(user.id)
    if ativo:
        await msg.reply_text(
            f"Você já possui um atendimento aberto ({ativo['protocolo']}).\n"
            "Pode enviar sua mensagem por aqui ou usar /encerrar para finalizar."
        )
        return

    await msg.reply_text(
        "Olá! Bem-vindo(a) ao suporte Ecco-Atende.\n"
        "Envie sua dúvida, print ou arquivo aqui mesmo para abrir um ticket com a nossa equipe."
    )


async def cmd_fila(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    db = get_store()
    abertos = db.listar_tickets_abertos()
    if not abertos:
        await msg.reply_text("Nenhum ticket aberto ou em andamento no momento.")
        return

    linhas = ["📋 Tickets ativos:"]
    botoes = []
    for t in abertos:
        st = "🟡 Aguardando" if t["status"] == "aberto" else f"🟢 {t.get('atendente_codigo')}"
        linhas.append(f"• {t['protocolo']} — {t.get('cliente_nome') or 'Cliente'} ({st})")
        if t["status"] == "aberto":
            botoes.append([
                InlineKeyboardButton(
                    f"Assumir {t['protocolo']}",
                    callback_data=f"assumir:{t['id']}",
                )
            ])

    markup = InlineKeyboardMarkup(botoes) if botoes else None
    await msg.reply_text("\n".join(linhas), reply_markup=markup)


async def cmd_historico(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    if not context.args:
        await msg.reply_text("Uso: /historico ECCO-YYYYMMDD-0001 (ou ID numérico do ticket)")
        return

    ref = context.args[0].strip()
    db = get_store()
    ticket = db.obter_ticket_por_id(int(ref)) if ref.isdigit() else db.obter_ticket_por_protocolo(ref)
    if not ticket:
        await msg.reply_text("Ticket não encontrado.")
        return

    await enviar_exportacao_html_admin(db, context, ticket, chat_destino=msg.chat_id)


async def cmd_set_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or msg.chat.id != ADMIN_GROUP_ID:
        return
    if not msg.reply_to_message or not msg.reply_to_message.sticker:
        await msg.reply_text("Responda a um sticker com /setsticker para defini-lo como separador.")
        return
    db = get_store()
    db.set_config("separator_sticker_id", msg.reply_to_message.sticker.file_id)
    await msg.reply_text("Sticker separador salvo com sucesso!")


async def cmd_transferir(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    db = get_store()
    ticket = db.obter_ticket_ativo_atendente(user.id)
    if not ticket:
        await msg.reply_text("Você não está atendendo nenhum ticket no momento.")
        return

    atualizado = db.transferir_ticket(ticket["id"], novo_atendente_id=None)
    if not atualizado:
        await msg.reply_text("Não foi possível transferir o ticket.")
        return

    db.registrar_mensagem(
        ticket_id=ticket["id"],
        remetente_tipo="sistema",
        remetente_rotulo="Sistema",
        texto="Atendimento devolvido para a fila de espera.",
    )
    await msg.reply_text(f"Ticket {ticket['protocolo']} devolvido para a fila.")

    if ADMIN_GROUP_ID:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Assumir {ticket['protocolo']}", callback_data=f"assumir:{ticket['id']}")]
        ])
        await context.bot.send_message(
            chat_id=ADMIN_GROUP_ID,
            text=f"🔄 Ticket {ticket['protocolo']} ({ticket.get('cliente_nome')}) voltou para a fila.",
            reply_markup=kb,
        )


async def cmd_encerrar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    db = get_store()
    ticket_cliente = db.obter_ticket_ativo_cliente(user.id)
    ticket_atendente = db.obter_ticket_ativo_atendente(user.id)

    ticket = ticket_atendente or ticket_cliente
    if not ticket:
        await msg.reply_text("Nenhum atendimento ativo encontrado para encerrar.")
        return

    quem = gerar_codigo_atendente(user.id) if ticket_atendente else "Cliente"
    encerrado = db.encerrar_ticket(ticket["id"], encerrado_por=quem)
    if not encerrado:
        await msg.reply_text("Este ticket já estava encerrado.")
        return

    db.registrar_mensagem(
        ticket_id=ticket["id"],
        remetente_tipo="sistema",
        remetente_rotulo="Sistema",
        texto=f"Ticket encerrado por {quem}.",
    )

    await context.bot.send_message(
        chat_id=ticket["cliente_id"],
        text=f"✅ Atendimento {ticket['protocolo']} encerrado. Se precisar novamente, basta enviar uma nova mensagem!",
    )
    if ticket.get("atendente_id") and ticket["atendente_id"] != ticket["cliente_id"]:
        await context.bot.send_message(
            chat_id=ticket["atendente_id"],
            text=f"✅ Ticket {ticket['protocolo']} encerrado ({quem}).",
        )

    await enviar_exportacao_html_admin(db, context, encerrado)

    sep_sticker = db.get_config("separator_sticker_id")
    if sep_sticker and ADMIN_GROUP_ID:
        try:
            await context.bot.send_sticker(chat_id=ADMIN_GROUP_ID, sticker=sep_sticker)
        except Exception:
            pass


# ---------------- Callbacks ---------------- #

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return

    await query.answer()
    db = get_store()

    if query.data.startswith("assumir:"):
        ticket_id = int(query.data.split(":", 1)[1])
        ocupado = db.obter_ticket_ativo_atendente(user.id)
        if ocupado and ocupado["id"] != ticket_id:
            await query.message.reply_text(
                f"Você já está atendendo {ocupado['protocolo']}. Encerre ou use /transferir antes."
            )
            return

        ok, ticket, aviso = db.assumir_ticket_atomico(ticket_id, user.id)
        if not ok or not ticket:
            await query.message.reply_text(aviso)
            return

        codigo = ticket["atendente_codigo"]
        db.registrar_mensagem(
            ticket_id=ticket_id,
            remetente_tipo="sistema",
            remetente_rotulo="Sistema",
            texto=f"{codigo} iniciou o atendimento.",
        )

        try:
            await query.edit_message_text(
                f"🟢 Ticket {ticket['protocolo']} assumido por {codigo}."
            )
        except Exception:
            pass

        await context.bot.send_message(
            chat_id=ticket["cliente_id"],
            text=f"🎧 {codigo} entrou no seu atendimento ({ticket['protocolo']}).",
        )

        # Reenvia histórico pendente ao atendente
        mensagens = db.listar_mensagens_ticket(ticket_id)
        await context.bot.send_message(
            chat_id=user.id,
            text=(
                f"📂 Você assumiu o ticket {ticket['protocolo']} "
                f"de {ticket.get('cliente_nome') or 'Cliente'}.\n"
                "Responda aqui no privado para falar com o cliente. Use /encerrar ou /transferir quando precisar."
            ),
        )
        for m in mensagens:
            if m["remetente_tipo"] == "cliente":
                texto_item = m.get("texto") or f"[{m.get('tipo_conteudo')}]"
                rep_info = ""
                if m.get("reply_to_preview"):
                    rep_info = f"↪️ Em resposta a {m.get('reply_to_autor')}: {m.get('reply_to_preview')}\n"
                await context.bot.send_message(
                    chat_id=user.id,
                    text=f"👤 Cliente:\n{rep_info}{texto_item}",
                )


# ---------------- Roteamento de Mensagens & Reações ---------------- #

async def rotear_mensagem_privada(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or msg.chat.type != "private":
        return

    db = get_store()

    # 1) Verifica se o remetente é um atendente com ticket ativo
    ticket_atendente = db.obter_ticket_ativo_atendente(user.id)
    if ticket_atendente:
        codigo = ticket_atendente.get("atendente_codigo") or gerar_codigo_atendente(user.id)
        rep_db_id, rep_autor, rep_preview, target_reply_id = resolver_contexto_reply(
            db, ticket_atendente, msg, remetente_atual_tipo="atendente"
        )
        tipo, texto, arq_nome, mime, b64 = await extrair_conteudo_mensagem(msg, context)

        enviada = await enviar_copia_mensagem(
            context=context,
            chat_destino=ticket_atendente["cliente_id"],
            msg=msg,
            prefixo=f"🎧 {codigo}:\n",
            reply_to_message_id=target_reply_id,
        )

        db.registrar_mensagem(
            ticket_id=ticket_atendente["id"],
            remetente_tipo="atendente",
            remetente_rotulo=codigo,
            remetente_id=user.id,
            origem_msg_id=msg.message_id,
            destino_msg_id=enviada.message_id if enviada else None,
            reply_to_db_id=rep_db_id,
            reply_to_autor=rep_autor,
            reply_to_preview=rep_preview,
            tipo_conteudo=tipo,
            texto=texto,
            arquivo_nome=arq_nome,
            mime_type=mime,
            midia_base64=b64,
        )
        return

    # 2) Fluxo do cliente (abre ticket se não houver ativo)
    ticket = db.obter_ticket_ativo_cliente(user.id)
    novo_ticket = False
    if not ticket:
        nome_completo = " ".join(filter(None, [user.first_name, user.last_name])) or "Cliente"
        assunto = (msg.text or msg.caption or "Atendimento via mídia")[:120]
        ticket = db.criar_ticket(
            cliente_id=user.id,
            cliente_nome=nome_completo,
            cliente_username=user.username,
            assunto=assunto,
        )
        novo_ticket = True

    rotulo_cliente = f"Cliente ({ticket.get('cliente_nome') or 'Cliente'})"
    rep_db_id, rep_autor, rep_preview, target_reply_id = resolver_contexto_reply(
        db, ticket, msg, remetente_atual_tipo="cliente"
    )
    tipo, texto, arq_nome, mime, b64 = await extrair_conteudo_mensagem(msg, context)

    enviada = None
    if ticket.get("atendente_id"):
        enviada = await enviar_copia_mensagem(
            context=context,
            chat_destino=ticket["atendente_id"],
            msg=msg,
            prefixo=f"👤 {ticket.get('cliente_nome') or 'Cliente'}:\n",
            reply_to_message_id=target_reply_id,
        )

    db.registrar_mensagem(
        ticket_id=ticket["id"],
        remetente_tipo="cliente",
        remetente_rotulo=rotulo_cliente,
        remetente_id=user.id,
        origem_msg_id=msg.message_id,
        destino_msg_id=enviada.message_id if enviada else None,
        reply_to_db_id=rep_db_id,
        reply_to_autor=rep_autor,
        reply_to_preview=rep_preview,
        tipo_conteudo=tipo,
        texto=texto,
        arquivo_nome=arq_nome,
        mime_type=mime,
        midia_base64=b64,
    )

    if novo_ticket:
        await msg.reply_text(
            f"🎫 Ticket {ticket['protocolo']} aberto!\n"
            "Aguarde um instante que um atendente já vai assumir seu chamado."
        )
        if ADMIN_GROUP_ID:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"Assumir {ticket['protocolo']}", callback_data=f"assumir:{ticket['id']}")]
            ])
            preview = gerar_preview_mensagem(tipo, texto, arq_nome)
            await context.bot.send_message(
                chat_id=ADMIN_GROUP_ID,
                text=(
                    f"🆕 Novo ticket: {ticket['protocolo']}\n"
                    f"👤 Cliente: {ticket.get('cliente_nome')} (ID {user.id})\n"
                    f"💬 Mensagem: {preview}"
                ),
                reply_markup=kb,
            )


async def espelhar_reacao(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reaction = update.message_reaction
    if not reaction or not reaction.user:
        return

    db = get_store()
    user = reaction.user
    emojis = [
        r.emoji for r in reaction.new_reaction
        if isinstance(r, ReactionTypeEmoji) and r.emoji
    ]

    ticket_at = db.obter_ticket_ativo_atendente(user.id)
    if ticket_at:
        autor = ticket_at.get("atendente_codigo") or gerar_codigo_atendente(user.id)
        alvo_chat = ticket_at["cliente_id"]
    else:
        ticket_cl = db.obter_ticket_ativo_cliente(user.id)
        if not ticket_cl:
            return
        autor = f"Cliente ({ticket_cl.get('cliente_nome') or 'Cliente'})"
        alvo_chat = ticket_cl.get("atendente_id")

    atualizada = db.registrar_reacao_por_tg_id(reaction.message_id, autor, emojis)
    if not atualizada or not alvo_chat:
        return

    msg_alvo_id = (
        atualizada["destino_msg_id"]
        if atualizada.get("origem_msg_id") == reaction.message_id
        else atualizada.get("origem_msg_id")
    )
    if msg_alvo_id:
        try:
            await context.bot.set_message_reaction(
                chat_id=alvo_chat,
                message_id=msg_alvo_id,
                reaction=[ReactionTypeEmoji(emoji=e) for e in emojis[:1]],
            )
        except Exception:
            pass


# ---------------- Inicialização ---------------- #

def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN não configurado.")

    get_store()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("fila", cmd_fila))
    app.add_handler(CommandHandler("historico", cmd_historico))
    app.add_handler(CommandHandler("setsticker", cmd_set_sticker))
    app.add_handler(CommandHandler("transferir", cmd_transferir))
    app.add_handler(CommandHandler("encerrar", cmd_encerrar))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageReactionHandler(espelhar_reacao))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, rotear_mensagem_privada))

    if WEBHOOK_URL:
        logger.info("Iniciando Ecco-Atende em modo Webhook na porta %s...", PORT)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path="webhook",
            webhook_url=f"{WEBHOOK_URL}/webhook",
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        logger.info("Iniciando Ecco-Atende em modo Polling...")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
