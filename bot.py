import asyncio
import html
import os
import re
from aiohttp import web
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest
from sac_store import (
    CATEGORIAS_ATENDE,
    abrir_ticket,
    aceitar_ticket,
    adicionar_atendente,
    criar_schema_sac,
    definir_identificador,
    encerrar_ticket_e_gerar_txt,
    listar_atendentes_status,
    listar_mensagens_ticket,
    obter_atendente,
    obter_perfil_jogador_ecco,
    obter_ticket_atendente,
    obter_ticket_cliente,
    registrar_mensagem_sac,
    remover_atendente,
    transferir_ticket,
    validar_identificador,
)

TOKEN = os.environ["BOT_TOKEN"].strip()
WEBHOOK_URL = os.environ["WEBHOOK_URL"].strip().rstrip("/")
_port_raw = os.environ.get("PORT", "").strip()
PORT = int(_port_raw) if _port_raw else 8080

_super_raw = os.environ.get("SUPER_ADMIN_IDS", "").strip()
SUPER_ADMINS = list(
    dict.fromkeys(int(v) for v in re.split(r"[,;\s]+", _super_raw) if v.strip())
)
if not SUPER_ADMINS:
    raise RuntimeError("Configure SUPER_ADMIN_IDS nas variáveis de ambiente.")

_queue_raw = os.environ.get("ATENDE_QUEUE_CHAT_ID", "").strip()
QUEUE_CHAT_ID = int(_queue_raw) if _queue_raw else -5316431616

_log_raw = os.environ.get("ATENDE_LOG_CHAT_ID", "").strip()
LOG_CHAT_ID = int(_log_raw) if _log_raw else QUEUE_CHAT_ID


def _esc(texto: str) -> str:
    return html.escape(str(texto or ""), quote=False)


def _eh_superadmin(uid: int) -> bool:
    return uid in SUPER_ADMINS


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


async def _enviar_com_quote(
    bot,
    chat_id: int,
    quote_header: str,
    midia_tipo: str,
    file_id: str | None,
    conteudo: str,
    reply_markup=None,
):
    corpo = f"<blockquote>{quote_header}</blockquote>"
    if conteudo:
        corpo += f"\n{_esc(conteudo)}"

    if midia_tipo == "text":
        await bot.send_message(chat_id=chat_id, text=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "photo":
        await bot.send_photo(chat_id=chat_id, photo=file_id, caption=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "document":
        await bot.send_document(chat_id=chat_id, document=file_id, caption=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "animation":
        await bot.send_animation(chat_id=chat_id, animation=file_id, caption=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "video":
        await bot.send_video(chat_id=chat_id, video=file_id, caption=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "voice":
        await bot.send_voice(chat_id=chat_id, voice=file_id, caption=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "audio":
        await bot.send_audio(chat_id=chat_id, audio=file_id, caption=corpo, parse_mode="HTML", reply_markup=reply_markup)
    elif midia_tipo == "sticker":
        await bot.send_message(chat_id=chat_id, text=corpo, parse_mode="HTML", reply_markup=reply_markup)
        await bot.send_sticker(chat_id=chat_id, sticker=file_id)


def _teclado_atendente(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Transferir", callback_data=f"sac|transferir|{ticket_id}"),
            InlineKeyboardButton("✅ Encerrar ticket", callback_data=f"sac|fechar_ask|{ticket_id}"),
        ]
    ])


def _teclado_cliente(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Encerrar atendimento", callback_data=f"sac|fechar_ask|{ticket_id}")]
    ])


def _teclado_fila(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🎧 Aceitar ticket #{ticket_id}", callback_data=f"sac|aceitar|{ticket_id}")]
    ])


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
                reply_markup=_teclado_atendente(tk_ativo["id"]),
                parse_mode="HTML",
            )
            return

        await msg.reply_text(
            f"💠 <b>Ecco-Atende · {_esc(atd['identificador'])}</b>\n\n"
            "Você está livre no momento. Quando um jogador abrir chamado no grupo da equipe, "
            "toque em <b>Aceitar ticket</b> para atendê-lo aqui no privado (1 por vez).\n\n"
            "• <code>/identificador NovoApelido</code> — alterar seu nome anônimo",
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
            "Envie sua mensagem ou print por aqui, ou encerre o chamado abaixo:",
            reply_markup=_teclado_cliente(tk_cli["id"]),
            parse_mode="HTML",
        )
        return

    botoes = [
        [InlineKeyboardButton(label, callback_data=f"sac|abrir|{chave}")]
        for chave, label in CATEGORIAS_ATENDE.items()
    ]
    await msg.reply_text(
        "🫧 <b>Ecco-Atende · Central do Ecco-Mix Trick</b>\n\n"
        "Escolha abaixo o assunto do seu atendimento para abrir um ticket:",
        reply_markup=InlineKeyboardMarkup(botoes),
        parse_mode="HTML",
    )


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
                    "Se quiser trocar, use <code>/identificador NovoNome</code>."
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
        await q.answer("Ticket aberto!")
        await q.edit_message_text(
            f"🫧 <b>Ticket #{ticket_id} aberto!</b>\n"
            f"📂 Assunto: <b>{_esc(cat_label)}</b>\n\n"
            "Já pode escrever sua mensagem ou enviar comprovantes/prints aqui mesmo. "
            "Assim que alguém da equipe assumir, você será respondido neste chat.",
            reply_markup=_teclado_cliente(ticket_id),
            parse_mode="HTML",
        )

        await context.bot.send_message(
            chat_id=QUEUE_CHAT_ID,
            text=(
                f"🎫 <b>Novo ticket · Ecco-Atende #{ticket_id}</b>\n\n"
                f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)}) · <code>{uid}</code>\n"
                "⏳ Aguardando atendente livre (1 por vez):"
            ),
            reply_markup=_teclado_fila(ticket_id),
            parse_mode="HTML",
        )
        return

    if acao == "aceitar":
        ticket_id = int(partes[2])
        ok, erro, tk = await asyncio.to_thread(aceitar_ticket, ticket_id, uid)
        if not ok:
            await q.answer(erro, show_alert=True)
            return

        await q.answer("Ticket assumido! Confira seu privado.")
        apelido_cli, user_cli = await asyncio.to_thread(obter_perfil_jogador_ecco, tk["cliente_id"])
        cat_label = CATEGORIAS_ATENDE.get(tk["categoria"], tk["categoria"])

        try:
            await q.edit_message_text(
                f"✅ <b>Ticket #{ticket_id} em atendimento</b>\n\n"
                f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)})\n"
                f"💠 <b>Atendente:</b> {_esc(tk['identificador'])}",
                parse_mode="HTML",
            )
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
            reply_markup=_teclado_atendente(ticket_id),
            parse_mode="HTML",
        )

        historico = await asyncio.to_thread(listar_mensagens_ticket, ticket_id)
        for m in historico:
            if m["autor_tipo"] == "cliente":
                header = f"🫧 <b>{_esc(apelido_cli)}</b> · {_esc(user_cli)}"
                await _enviar_com_quote(context.bot, uid, header, m["midia_tipo"], m["file_id"], m["conteudo"])

        try:
            await context.bot.send_message(
                chat_id=tk["cliente_id"],
                text=f"💠 <b>{_esc(tk['identificador'])}</b> assumiu o seu atendimento (<b>#{ticket_id}</b>). Pode enviar suas mensagens por aqui!",
                parse_mode="HTML",
            )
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

        if destino_id is None:
            await q.edit_message_text(f"📥 Ticket <b>#{ticket_id}</b> devolvido para a fila. Você está livre novamente.", parse_mode="HTML")
            await context.bot.send_message(
                chat_id=QUEUE_CHAT_ID,
                text=(
                    f"🔄 <b>Ticket #{ticket_id} devolvido à fila</b>\n\n"
                    f"📂 <b>Assunto:</b> {_esc(cat_label)}\n"
                    f"🫧 <b>Jogador:</b> {_esc(apelido_cli)} ({_esc(user_cli)})"
                ),
                reply_markup=_teclado_fila(ticket_id),
                parse_mode="HTML",
            )
            try:
                await context.bot.send_message(
                    chat_id=res["cliente_id"],
                    text=f"🔄 Seu atendimento <b>#{ticket_id}</b> retornou para a fila e logo será assumido por outro membro da equipe.",
                    parse_mode="HTML",
                )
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
            reply_markup=_teclado_atendente(ticket_id),
            parse_mode="HTML",
        )

        try:
            await context.bot.send_message(
                chat_id=res["cliente_id"],
                text=f"🔄 Seu atendimento <b>#{ticket_id}</b> foi transferido para <b>{_esc(res['novo_identificador'])}</b>.",
                parse_mode="HTML",
            )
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
        ok, info, txt_buf, nome_arq = await asyncio.to_thread(
            encerrar_ticket_e_gerar_txt, ticket_id, uid, papel
        )
        if not ok:
            await q.answer("Esse ticket já estava encerrado.", show_alert=True)
            return

        await q.answer("Ticket encerrado!")
        await q.edit_message_text(f"✅ Ticket <b>#{ticket_id}</b> encerrado com sucesso.", parse_mode="HTML")

        outro_id = info["cliente_id"] if uid != info["cliente_id"] else info["atendente_id"]
        if outro_id:
            try:
                await context.bot.send_message(
                    chat_id=outro_id,
                    text=f"✅ O ticket <b>#{ticket_id}</b> foi encerrado.",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        try:
            await context.bot.send_document(
                chat_id=LOG_CHAT_ID,
                document=txt_buf,
                filename=nome_arq,
                caption=(
                    f"📄 <b>Histórico Ecco-Atende · Ticket #{ticket_id:04d}</b>\n"
                    f"📂 Assunto: {_esc(CATEGORIAS_ATENDE.get(info['categoria'], info['categoria']))}\n"
                    f"🫧 Jogador: {_esc(info['apelido_cli'])} ({_esc(info['user_cli'])})\n"
                    f"💠 Atendente: {_esc(info['atendente_nome'])}"
                ),
                parse_mode="HTML",
            )
        except Exception as exc:
            print(f"⚠️ Falha ao enviar TXT do ticket #{ticket_id}: {exc}", flush=True)
        return

    if acao == "noop":
        await q.answer("Este atendente já está em outro atendimento no momento.", show_alert=True)


async def handler_mensagem_privada(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or msg.chat.type != "private":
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
                "Você já pode aceitar tickets no grupo da equipe (1 por vez).",
                parse_mode="HTML",
            )
            return

        tk_ativo = await asyncio.to_thread(obter_ticket_atendente, user.id)
        if not tk_ativo:
            await msg.reply_text(
                "🫧 Você não está com nenhum ticket ativo agora. "
                "Aceite um chamado no grupo da equipe para responder."
            )
            return

        midia_tipo, file_id, conteudo = _extrair_conteudo_mensagem(msg)
        await asyncio.to_thread(
            registrar_mensagem_sac,
            tk_ativo["id"],
            "atendente",
            user.id,
            atd["identificador"],
            conteudo,
            midia_tipo,
            file_id,
        )
        header = f"💠 <b>{_esc(atd['identificador'])}</b> · Ecco-Atende"
        try:
            await _enviar_com_quote(context.bot, tk_ativo["cliente_id"], header, midia_tipo, file_id, conteudo)
        except Exception:
            await msg.reply_text("⚠️ Não foi possível entregar ao jogador (ele pode ter bloqueado o bot).")
        return

    # 2. Jogador
    tk_cli = await asyncio.to_thread(obter_ticket_cliente, user.id)
    if not tk_cli:
        await cmd_start(update, context)
        return

    apelido_cli, user_cli = await asyncio.to_thread(
        obter_perfil_jogador_ecco, user.id, user.username or ""
    )
    midia_tipo, file_id, conteudo = _extrair_conteudo_mensagem(msg)
    await asyncio.to_thread(
        registrar_mensagem_sac,
        tk_cli["id"],
        "cliente",
        user.id,
        f"{apelido_cli} ({user_cli})",
        conteudo,
        midia_tipo,
        file_id,
    )

    if tk_cli["status"] == "em_atendimento" and tk_cli["atendente_id"]:
        header = f"🫧 <b>{_esc(apelido_cli)}</b> · {_esc(user_cli)}"
        try:
            await _enviar_com_quote(context.bot, tk_cli["atendente_id"], header, midia_tipo, file_id, conteudo)
        except Exception:
            pass
    else:
        await msg.reply_text(
            f"📩 Mensagem salva no ticket <b>#{tk_cli['id']}</b>. Assim que um atendente assumir, ele verá tudo.",
            parse_mode="HTML",
        )


async def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .request(HTTPXRequest(connection_pool_size=16, connect_timeout=30, read_timeout=30, write_timeout=30))
        .updater(None)
        .build()
    )

    app.add_handler(CommandHandler(["start", "suporte", "ticket", "atendimento"], cmd_start))
    app.add_handler(CommandHandler(["addatende", "addsac"], cmd_addatende))
    app.add_handler(CommandHandler(["rematende", "remsac"], cmd_rematende))
    app.add_handler(CommandHandler(["veratendentes", "versac"], cmd_veratendentes))
    app.add_handler(CommandHandler("identificador", cmd_identificador))
    app.add_handler(CallbackQueryHandler(callback_sac, pattern=r"^sac\|"))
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

    runner = web.AppRunner(web_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await asyncio.to_thread(criar_schema_sac)
    await app.initialize()
    await app.start()
    await app.bot.set_my_commands([
        BotCommand("start", "Abrir central de atendimento"),
        BotCommand("identificador", "Alterar apelido anônimo (equipe)"),
    ])
    await app.bot.set_webhook(url=f"{WEBHOOK_URL}/webhook", allowed_updates=Update.ALL_TYPES)
    print(f"✅ Ecco-Atende online em {WEBHOOK_URL}/webhook", flush=True)

    try:
        await asyncio.Event().wait()
    finally:
        await runner.shutdown()
        await app.stop()
        await runner.cleanup()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
