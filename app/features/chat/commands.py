"""Slash command Discord `/ask` và autocomplete gợi ý model Gemini theo cấu hình động."""
from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import replace
from collections import OrderedDict
from datetime import datetime
from typing import Any, Literal, Optional
from urllib.parse import urlsplit

import discord
from discord import app_commands
from google.genai import errors as genai_errors
from google.genai import types

from app.core.concurrency import DynamicSemaphore, UserLockManager
from app.core.errors import UserError
from app.core.gemini_routing import FailureKind
from app.core.settings import PACIFIC_TZ
from app.core.utils import chunk_text, clean_title
from app.features.chat.attachments import read_attachment
from app.features.chat.ask_location_view import choose_ask_location
from app.features.chat.ask_normalization import (
    fallback_is_english,
    fallback_normalized_ask,
    looks_like_live_lookup,
    requires_verified_context,
    resolve_ask_language,
)
from app.features.chat.cooldown import UserCooldownTracker
from app.features.chat.gemini_service import GeminiChatService, NormalizationFailure
from app.features.chat.parser import ParsedResponse, explain_error, parse_response
from app.features.config.repository import ConfigRepository
from app.features.models.cooldown import ModelCooldownTracker
from app.features.models.registry import ModelRegistry
from app.features.models.validators import normalize_model_id
from app.features.monitoring.stats import UsageStats
from app.features.sessions.history import history_to_contents
from app.features.sessions.repository import SessionRepository
from app.features.weather.presentation import WeatherEmbedRenderer
from app.features.legal.defaults import LEGAL_DOC_LABELS
from app.features.legal.urls import get_legal_urls
from app.features.world_time.presentation import build_time_embeds
from app.features.world_time.service import is_direct_time_request

log = logging.getLogger("gemini-bot.chat")
NO_MENTIONS = discord.AllowedMentions.none()
MAX_GROUNDING_URI_LENGTH = 384
MAX_SOURCE_FOOTER_CHARS = 1000
MAX_REPLY_TAIL_CHARS = 1800
LEGAL_POLICY_INSTRUCTION = (
    "Khi người dùng hỏi về chính sách sử dụng, Điều khoản Dịch vụ (ToS), quyền riêng tư, "
    "quy tắc hoặc nội quy của bot, BẮT BUỘC gọi function tool get_tos_policy_links trước khi "
    "trả lời. Dùng đúng các URL tool trả về và luôn chèn URL /toslinks thật vào câu trả lời. "
    "Không tự bịa domain, không dùng localhost và không thay URL bằng một domain suy đoán. "
    "Nếu tool chỉ trả về đường dẫn tương đối do chưa cấu hình DASHBOARD_PUBLIC_URL, hãy nêu "
    "đường dẫn đó đúng nguyên văn thay vì tự ghép domain."
)


def _build_system_instruction(
    cfg: dict[str, Any], *, ocr: bool, live_time: bool = False, legal_tool: bool = True,
) -> str:
    """Ghép System Instruction chính, ngày hiện tại và OCR Instruction theo cấu hình động."""
    system_prompt = cfg.get("system_prompt") or ""
    if not live_time and cfg.get("append_current_date", True):
        system = f"{system_prompt}\nHôm nay là {datetime.now(PACIFIC_TZ):%d/%m/%Y}."
    else:
        system = system_prompt
    if ocr:
        ocr_instruction = cfg.get("ocr_instruction") or ""
        system = f"{ocr_instruction}\n\n{system}"
    return f"{system.strip()}\n\n{LEGAL_POLICY_INSTRUCTION}".strip() if legal_tool else system.strip()


def _response_triggered_legal_embed(response: Any) -> bool:
    """Check Gemini's automatic function-call history for the legal-link tool."""
    history = [
        getattr(response, "automatic_function_calling_history", None) or (),
        getattr(response, "manual_tool_calls", None) or (),
    ]
    seen: set[int] = set()

    def contains_tool_call(value: Any) -> bool:
        if value is None or id(value) in seen:
            return False
        seen.add(id(value))
        if isinstance(value, str):
            return value == "get_tos_policy_links"
        if isinstance(value, dict):
            if value.get("name") == "get_tos_policy_links":
                return True
            return any(contains_tool_call(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(contains_tool_call(item) for item in value)
        if getattr(value, "name", None) == "get_tos_policy_links":
            return True
        for attr in ("function_call", "parts", "content", "response", "manual_tool_calls"):
            nested = getattr(value, attr, None)
            if nested is not None and contains_tool_call(nested):
                return True
        return False

    return contains_tool_call(history)


def _build_legal_embed() -> discord.Embed:
    """Build the Discord embed containing all five current public legal-page links."""
    urls = get_legal_urls()
    embed = discord.Embed(
        title="📜 Điều khoản & chính sách KiwiKiwi",
        description="Các trang pháp lý chính thức của Dashboard:",
        color=0x5865F2,
    )
    for key, label in LEGAL_DOC_LABELS.items():
        url = urls.get(key, "")
        value = f"[Mở trang]({url})" if url.startswith(("https://", "http://")) else f"`{url}`"
        embed.add_field(name=label, value=value, inline=False)
    return embed


def _ensure_tos_link_in_answer(parsed: ParsedResponse) -> None:
    """Guarantee a tool-triggered answer includes the exact current public ToS index URL."""
    url = get_legal_urls().get("toslinks", "")
    if not url or url in parsed.text:
        return
    link = f"<{url}>" if url.startswith(("https://", "http://")) else url
    parsed.text = f"{parsed.text.rstrip()}\n\nTài liệu pháp lý: {link}".strip()


def _safe_grounding_uri(uri: Any) -> str | None:
    """Accept only short HTTP(S) grounding links safe for Discord markdown."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_GROUNDING_URI_LENGTH:
        return None
    if any(ord(char) < 33 or char in "<>\\" for char in uri):
        return None
    try:
        parts = urlsplit(uri)
        hostname = parts.hostname
        if (parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not hostname
                or parts.username is not None or parts.password is not None):
            return None
    except ValueError:
        return None
    return uri


def _build_reply_tail(
    *,
    model_label: str,
    elapsed: float,
    use_web: bool,
    thinking_used: Optional[str],
    ocr: bool,
    parsed: ParsedResponse,
    turns: int,
    acfg: dict[str, Any],
    notes: list[str],
) -> str:
    """Tạo dòng chân trang chứa thông tin model, thời gian phản hồi, nguồn tra cứu và cảnh báo."""
    meta = [f"🤖 {model_label}", f"⏱ {elapsed:.1f}s"]
    meta += [
        label
        for label, active in (
            ("🌐 web", use_web),
            (f"🧠 {thinking_used}", bool(thinking_used)),
            ("🔎 OCR", ocr),
        )
        if active
    ]
    if parsed.tokens:
        meta.append(f"{parsed.tokens:,} tokens")
    if turns:
        meta.append("🆕 phiên mới" if turns == 1 else f"💬 phiên: {turns} lượt")

    footer = "-# " + " · ".join(meta)
    extras: list[str] = []
    if acfg.get("show_sources", True):
        if parsed.queries:
            queries = [query[:60] for query in parsed.queries[:3] if isinstance(query, str)]
            if queries:
                extras.append("-# 🔎 Đã tìm: " + "; ".join(queries))
        if parsed.sources:
            source_prefix = "-# 📚 Nguồn: "
            links: list[str] = []
            for source in parsed.sources[:4]:
                if not isinstance(source, (tuple, list)) or len(source) != 2:
                    continue
                title, uri = source
                safe_uri = _safe_grounding_uri(uri)
                if safe_uri is None:
                    continue
                safe_title = clean_title(title if isinstance(title, str) else safe_uri)
                link = f"[{safe_title}](<{safe_uri}>)"
                candidate = source_prefix + " · ".join((*links, link))
                if len(candidate) > MAX_SOURCE_FOOTER_CHARS:
                    break
                links.append(link)
            if links:
                extras.append(source_prefix + " · ".join(links))
    extras += [f"-# ⚠️ {note}" for note in notes]
    tail_parts = [footer[:MAX_REPLY_TAIL_CHARS]]
    for extra in extras:
        candidate = "\n".join((*tail_parts, extra))
        if len(candidate) <= MAX_REPLY_TAIL_CHARS:
            tail_parts.append(extra)
    return "\n".join(tail_parts)


async def _send_reply(
    interaction: discord.Interaction,
    *,
    parsed: ParsedResponse,
    tail: str,
    acfg: dict[str, Any],
    triggered_legal_embed: bool = False,
    time_embeds: list[discord.Embed] | None = None,
) -> None:
    """Send only user-facing answer content; model thought text is never rendered."""
    chunk_limit = int(acfg.get("chunk_char_limit", 1900))
    max_chunks = int(acfg.get("max_reply_chunks", 6))
    files: list[discord.File] = []
    chunks = chunk_text(parsed.text, limit=chunk_limit)
    if len(chunks) > max_chunks:
        files.append(discord.File(io.BytesIO(parsed.text.encode()), filename="answer.md"))
        marker = "\n…\n*(Câu trả lời dài — xem đầy đủ trong file `answer.md`)*"
        chunks = [chunks[0][:max(0, 2000 - len(marker))] + marker]
    safe_tail = tail if len(tail) <= MAX_REPLY_TAIL_CHARS else ""
    if safe_tail:
        if chunks and len(chunks[-1]) + len(safe_tail) + 1 <= 2000:
            chunks[-1] += "\n" + safe_tail
        else:
            chunks.append(safe_tail)

    for idx, content in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        legal_embed = _build_legal_embed() if idx == 0 and triggered_legal_embed else None
        send_kwargs: dict[str, Any] = {
            "content": content,
            "files": files if is_last else [],
            "allowed_mentions": NO_MENTIONS,
        }
        if legal_embed is not None:
            send_kwargs["embed"] = legal_embed
        await interaction.followup.send(**send_kwargs)
    for embed in time_embeds or ():
        await interaction.followup.send(embed=embed, allowed_mentions=NO_MENTIONS)


async def _safe_followup(interaction: discord.Interaction, message: str, *, public: bool = False) -> None:
    """Report errors without masking the original failure."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=not public, allowed_mentions=NO_MENTIONS)
        else:
            await interaction.response.send_message(message, ephemeral=not public, allowed_mentions=NO_MENTIONS)
    except Exception:
        log.exception("Không gửi được thông báo lỗi ephemeral cho /ask")


def register_chat_commands(
    tree: app_commands.CommandTree,
    *,
    config_repo: ConfigRepository,
    model_registry: ModelRegistry,
    model_cooldowns: ModelCooldownTracker,
    gemini_service: GeminiChatService,
    session_repo: SessionRepository,
    usage_stats: UsageStats,
    user_cooldowns: UserCooldownTracker,
    user_locks: UserLockManager,
    gemini_semaphore: DynamicSemaphore,
    maintenance_gate: Any = None,
    lifecycle_controller: Any = None,
    tos_gate: Any = None,
) -> None:
    """Đăng ký lệnh `/ask` cùng autocomplete cho tùy chọn `model` lên cây lệnh Discord."""
    verified_turns = OrderedDict()

    @tree.command(name="ask", description="Hỏi AI Gemini: OCR, suy nghĩ sâu, tra cứu web")
    @app_commands.describe(
        prompt="Câu hỏi / yêu cầu của bạn",
        file="Ảnh hoặc PDF đính kèm để hỏi / OCR",
        model="Chọn model; bỏ trống = tự động (theo chuỗi cấu hình trên Dashboard)",
        web="Tra cứu thông tin mới trên web (Google Search)",
        thinking_level="Suy nghĩ sâu: auto / low / medium / high / xhigh",
        ocr="Chỉ trích xuất chữ từ file đính kèm (OCR)",
    )
    async def ask_command(
        interaction: discord.Interaction,
        prompt: app_commands.Range[str, 1, 4000],
        file: Optional[discord.Attachment] = None,
        model: Optional[str] = None,
        web: Optional[bool] = None,
        thinking_level: Optional[Literal["auto", "low", "medium", "high", "xhigh"]] = None,
        ocr: bool = False,
    ):
        likely_live = not ocr and (looks_like_live_lookup(prompt) or is_direct_time_request(prompt))
        # Cổng bảo trì: chặn người dùng thường NGAY TRƯỚC defer()/Gemini (cả phiên mới lẫn phiên đang tiếp diễn);
        # bình thường `DndCommandTree.interaction_check` đã kiểm tra, đây là lớp phòng thủ khi cây lệnh bị nạp lại.
        if maintenance_gate is not None and not interaction.extras.get("gates_passed"):
            if not await maintenance_gate.check_interaction(interaction):
                return

        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            log.exception("Không defer được /ask")
            return
        started = time.perf_counter()
        deadline = time.monotonic() + 90.0
        try:
            cfg = await config_repo.get_config()
        except Exception:
            log.exception("Không đọc được cấu hình /ask")
            return await _safe_followup(interaction, "⚠️ Có lỗi khi xử lý lệnh, hãy thử lại.", public=likely_live)
        acfg = cfg.get("ask", {})
        scfg = cfg.get("session", {})

        uid = interaction.user.id
        user_cooldown = float(acfg.get("user_cooldown", 5.0))
        wait = user_cooldowns.remaining_seconds(uid, user_cooldown)
        if wait > 0:
            return await _safe_followup(interaction, f"⏳ Chậm lại chút nhé, thử lại sau {wait:.0f}s.", public=likely_live)

        # Kiểm tra các công tắc tính năng cấu hình trên Dashboard
        use_web = bool(acfg.get("default_web_search", False)) if web is None else bool(web)
        eff_thinking = thinking_level if thinking_level is not None else (acfg.get("default_thinking_level") or None)

        if file and not acfg.get("allow_file", True):
            return await _safe_followup(interaction, "🚫 Tính năng đính kèm ảnh/PDF hiện đang tắt.", public=likely_live)
        if ocr and not acfg.get("allow_ocr", True):
            return await _safe_followup(interaction, "🚫 Tính năng OCR hiện đang tắt.")
        if ocr and not file:
            return await _safe_followup(interaction, "❌ OCR cần đính kèm file ảnh/PDF vào option `file`.")
        if use_web and not acfg.get("allow_web_search", True):
            if web is True:
                return await _safe_followup(interaction, "🚫 Tính năng tra cứu web hiện đang tắt.", public=likely_live)
            use_web = False
        if eff_thinking and not acfg.get("allow_thinking", True):
            if thinking_level is not None:
                return await _safe_followup(interaction, "🚫 Tính năng suy nghĩ sâu hiện đang tắt.", public=likely_live)
            eff_thinking = None

        user_cooldowns.mark_used(uid)
        notes: list[str] = []
        features = ["chat"] + [
            name
            for name, active in (("web", use_web), ("think", bool(eff_thinking)), ("ocr", ocr), ("file", bool(file)))
            if active
        ]
        model_id = (model or "auto").strip() or "auto"
        lock = None
        question = None
        normalization_failure: NormalizationFailure | None = None

        async def localize_error(message: str) -> str:
            if (question is None or question.intent == "other" or normalization_failure is not None
                    or question.original_language.split("-")[0] in {"en", "vi"}):
                return message
            try:
                async with asyncio.timeout(min(3, deadline - time.monotonic())), gemini_semaphore:
                    return await gemini_service.localize_ask_error(message, question.original_language, deadline=deadline)
            except TimeoutError:
                return message

        try:
            # Chọn model hoặc chuỗi Auto
            is_auto = not model or model.strip().lower() == "auto"
            if not is_auto:
                try:
                    model_id = normalize_model_id(model)
                except ValueError as exc:
                    raise UserError("Model đã chọn không hợp lệ.") from exc
                if not model_registry.is_model_selectable(model_id):
                    raise UserError(f"Model `{model.strip()}` hiện đang bị ẩn hoặc không khả dụng.")
            chain = model_registry.auto_chain() if is_auto else [model_id]
            model_id = chain[0]

            lock = user_locks.get(uid)
            await asyncio.wait_for(lock.acquire(), timeout=deadline - time.monotonic())
        except Exception as exc:
            log.exception("Lỗi khởi tạo /ask sau defer")
            await _safe_followup(interaction, explain_error(exc), public=likely_live)
            return

        try:
            user_parts: list = []
            if file:
                max_file_mb = float(acfg.get("max_file_mb", 10.0))
                user_parts.append(await read_attachment(file, max_file_mb))
            user_parts.append(types.Part(text=prompt))

            # Nạp ngữ cảnh phiên hội thoại của người dùng
            session_doc = await session_repo.load(uid) if session_repo.enabled else None
            can_save = session_repo.enabled and session_repo.ok
            if session_repo.enabled and not session_repo.ok:
                notes.append("Không kết nối được bộ nhớ phiên — lần trả lời này không có ngữ cảnh cũ")

            history = history_to_contents(
                session_doc,
                max_history_messages=int(scfg.get("max_history_messages", 20)),
                max_history_chars=int(scfg.get("max_history_chars", 24000)),
            )
            contents = history + [types.Content(role="user", parts=user_parts)]
            errors: dict[str, str] = {}
            plan = None
            request_id = getattr(interaction, "id", 0)
            context_key = (uid, getattr(interaction, "channel_id", None))
            session_id = session_doc.get("session_id") if session_doc else None
            recent = ()
            cached = verified_turns.pop(context_key, None)
            verified = None
            if cached and cached[0] > time.monotonic() and cached[1] == session_id:
                recent, verified = cached[2:]
            async with asyncio.timeout(deadline - time.monotonic()), gemini_semaphore:
                try:
                    question = await gemini_service.normalize_ask(
                        prompt, deadline=deadline, request_id=request_id, history=recent, verified=verified,
                    )
                except NormalizationFailure as exc:
                    normalization_failure = exc
                    question = fallback_normalized_ask(
                        prompt, locale=str(getattr(interaction, "locale", "")), verified=verified,
                    )
                    log.warning(
                        "NORMALIZATION_FALLBACK id=%s status=%s extracted_lookup=%s verified_context=%s",
                        request_id, exc.status, bool(question and question.intent != "other"), bool(verified),
                    )
                    if question is None or question.intent == "other":
                        english = fallback_is_english(prompt, str(getattr(interaction, "locale", "")))
                        if requires_verified_context(prompt) and verified is None:
                            return await _safe_followup(interaction, (
                                "I no longer have fresh verified information for that place. Repeat the original weather or time lookup first."
                                if english else
                                "Mình không còn đủ dữ liệu mới đã xác minh cho địa điểm đó. Bạn hãy hỏi lại thời tiết hoặc giờ tại địa điểm đó trước nhé."
                            ), public=likely_live)
                        if exc.status == "NORMALIZATION_INVALID_RESPONSE":
                            message = (
                                "⚠️ I couldn't safely interpret this request. Please try again."
                                if english else "⚠️ Mình chưa thể phân tích yêu cầu một cách an toàn. Bạn hãy thử lại nhé."
                            )
                        elif exc.status == "NORMALIZATION_QUOTA_EXHAUSTED":
                            if likely_live:
                                message = (
                                    "⚠️ The Gemini API quota is exhausted. Use `/weather` for live weather while the quota resets."
                                    if english else
                                    "⚠️ Hạn mức Gemini đã hết. Dùng `/weather` để tra cứu thời tiết trong lúc chờ hạn mức được khôi phục."
                                )
                            else:
                                message = (
                                    "⚠️ The Gemini API quota is exhausted. Please try again later."
                                    if english else "⚠️ Hạn mức Gemini đã hết. Vui lòng thử lại sau."
                                )
                        elif exc.status == "NORMALIZATION_RATE_LIMITED":
                            message = (
                                "⚠️ The AI service is currently rate-limited. Please try again later."
                                if english else "⚠️ Dịch vụ AI đang bị giới hạn tần suất truy cập. Vui lòng thử lại sau."
                            )
                        else:
                            message = (
                                "⚠️ The AI service is temporarily unavailable. Please try again later."
                                if english else "⚠️ Dịch vụ AI tạm thời không khả dụng. Vui lòng thử lại sau."
                            )
                        return await _safe_followup(interaction, message, public=likely_live)
            if question is None and not ocr and (verified or likely_live):
                english = fallback_is_english(prompt, str(getattr(interaction, "locale", "")))
                return await _safe_followup(interaction, (
                    "I couldn't identify the lookup. Please try again with the city or region."
                    if english else "Không thể xác định yêu cầu tra cứu. Hãy thử lại với tên thành phố hoặc khu vực."
                ), public=True)
            if question is not None:
                preference = (
                    acfg.get("response_language")
                    or acfg.get("preferred_language")
                    or acfg.get("language")
                )
                app_default = cfg.get("default_language") or acfg.get("default_language") or "vi"
                resolved_language = resolve_ask_language(
                    prompt,
                    question_language=question.original_language,
                    preference=preference if isinstance(preference, str) else None,
                    discord_locale=str(getattr(interaction, "locale", "") or getattr(interaction, "user_locale", "")),
                    app_default=app_default if isinstance(app_default, str) else "vi",
                )
                question = question.model_copy(update={"original_language": resolved_language})
            if question is not None:
                if ocr:
                    question = question.model_copy(update={"intent": "other", "legal_links": False})
                plan = await gemini_service.plan_ask(question, deadline=deadline, request_id=request_id, verified=verified)
                if question.intent != "other":
                    use_web = False
                    features = [feature for feature in features if feature != "web"]
                    contents = [types.Content(role="user", parts=[types.Part(text=prompt)])]

            async def finish(ready_plan):
                nonlocal model_id, errors
                system_instruction = _build_system_instruction(
                    cfg, ocr=ocr, live_time=(question.intent in {"time", "both"} if question else is_direct_time_request(prompt)),
                    legal_tool=question is None,
                )
                plan_kwargs = {"ask_plan": ready_plan} if ready_plan is not None else {
                    "legacy_english": fallback_is_english(prompt, str(getattr(interaction, "locale", ""))),
                    "allow_legacy_live": False,
                }
                direct_reason = None
                if ready_plan and ready_plan.question.intent != "other" and normalization_failure is not None:
                    direct_reason = normalization_failure.status
                else:
                    try:
                        async with asyncio.timeout(deadline - time.monotonic()), gemini_semaphore:
                            if is_auto:
                                resp, thinking_used, model_id, errors = await gemini_service.call_with_fallback(
                                    chain,
                                    contents,
                                    system=system_instruction,
                                    thinking_level=eff_thinking,
                                    web_search=use_web,
                                    deadline=deadline,
                                    **plan_kwargs,
                                )
                            else:
                                try:
                                    resp, thinking_used = await gemini_service.call_model(
                                        model_id,
                                        contents,
                                        system=system_instruction,
                                        thinking_level=eff_thinking,
                                        web_search=use_web,
                                        deadline=deadline,
                                        **plan_kwargs,
                                    )
                                    model_cooldowns.clear_model(model_id)
                                except (genai_errors.APIError, asyncio.TimeoutError) as exc:
                                    model_cooldowns.mark_failure(model_id, exc)
                                    raise
                    except asyncio.CancelledError:
                        raise
                    except (genai_errors.APIError, asyncio.TimeoutError) as exc:
                        if (ready_plan and ready_plan.question.intent != "other"
                                and (isinstance(exc, asyncio.TimeoutError)
                                     or getattr(exc, "code", None) in (429, 500, 502, 503, 504))):
                            classification = getattr(exc, "_gemini_error_classification", None)
                            direct_reason = ("NORMALIZATION_QUOTA_EXHAUSTED"
                                             if getattr(classification, "kind", None) is FailureKind.QUOTA
                                             else "NORMALIZATION_RATE_LIMITED" if getattr(exc, "code", None) == 429
                                             else "GEMINI_TIMEOUT" if isinstance(exc, asyncio.TimeoutError)
                                             else "GEMINI_PROVIDER_ERROR")
                            log.warning("DEGRADED_RESPONSE id=%s reason=%s stage=tool_execution", request_id,
                                        direct_reason)
                        else:
                            raise
                if direct_reason is not None:
                    log.info("DEGRADED_RESPONSE id=%s reason=%s source=verified_weather_time_services", request_id,
                             direct_reason)
                    resp = await gemini_service.direct_ask(ready_plan, deadline=deadline)
                    thinking_used = None
                    notes.append(ready_plan.question.message(
                        "Hạn mức Gemini đã hết; kết quả dùng dữ liệu trực tiếp đã xác minh. Dùng `/weather` để tra cứu nhanh."
                        if direct_reason == "NORMALIZATION_QUOTA_EXHAUSTED" else
                        "Gemini không khả dụng; kết quả được lấy trực tiếp từ dịch vụ đã xác minh",
                        "Gemini quota is exhausted; this answer uses verified live data. Use `/weather` for a direct weather lookup."
                        if direct_reason == "NORMALIZATION_QUOTA_EXHAUSTED" else
                        "Gemini was unavailable; live data was returned by verified services",
                    ))

                parsed = parse_response(resp)
                weather_advisory = getattr(resp, "weather_advisory", None)
                if weather_advisory is not None:
                    # Keep Gemini's prose outside the deterministic metric/session text.
                    parsed.weather_advisory = weather_advisory
                weather_data = getattr(resp, "weather_data", None)
                if weather_data is not None:
                    parsed.weather_data = weather_data
                    parsed.weather_advisories = getattr(resp, "weather_advisories", None)
                if getattr(resp, "live_failed", False) is True:
                    raise UserError(parsed.text)
                live_result = bool(ready_plan and ready_plan.question.intent != "other")
                contextual_weather = bool(
                    ready_plan and ready_plan.question.intent in {"weather", "both"}
                    and ready_plan.question.uses_conversation_context
                )
                if contextual_weather:
                    advisory = getattr(parsed, "weather_advisory", None)
                    if advisory is None:
                        advisories = getattr(parsed, "weather_advisories", None) or ()
                        advisory = next((item for item in advisories if getattr(item, "text", "").strip()), None)
                    parsed.text = (
                        advisory.text if advisory is not None else
                        question.message(
                            "Dự báo đã xác minh chưa có đủ dữ liệu để trả lời chắc chắn.",
                            "The verified forecast does not contain enough information to answer that reliably.",
                        )
                    )
                time_embeds = build_time_embeds(
                    getattr(resp, "time_results", ()) or (),
                    language=question.original_language if question else (
                        "en" if fallback_is_english(prompt, str(getattr(interaction, "locale", ""))) else "vi"
                    ),
                )
                triggered_legal_embed = bool(question and question.legal_links and question.intent == "other") or _response_triggered_legal_embed(resp)
                if triggered_legal_embed:
                    _ensure_tos_link_in_answer(parsed)
                if is_auto and model_id in chain:
                    failed = [f"`{mid}` ({errors[mid]})" for mid in chain[: chain.index(model_id)] if mid in errors]
                    if failed:
                        notes.append("Tự động chuyển model: " + ", ".join(failed) + f" → `{model_id}`")
                if eff_thinking and not thinking_used:
                    notes.append(f"Model `{model_id}` không hỗ trợ `thinking_level` ({eff_thinking}) nên đã bỏ qua")
                elif eff_thinking and thinking_used != eff_thinking:
                    notes.append(f"Model `{model_id}` không có mức `{eff_thinking}`, đã dùng mức `{thinking_used}`")

                if not parsed.text:
                    if not time_embeds or parsed.blocked:
                        reason = f"bị chặn ({parsed.blocked})" if parsed.blocked else f"finish_reason={parsed.finish}"
                        raise UserError(question.message("Model không trả về nội dung. Hãy thử diễn đạt lại.",
                                                         "The model returned no answer. Please try rephrasing.") if question
                                        else f"Model không trả về nội dung — {reason}. Hãy thử diễn đạt lại.")
                    parsed.text = question.message("Mình đã tra cứu giờ hiện tại cho bạn.", "I looked up the current time for you.") if question else "Mình đã tra cứu giờ hiện tại cho bạn."

                if live_result:
                    # One awaited message is the commit point for selector cleanup. Do not
                    # send speculative model text, intermediate embeds or partial chunks.
                    display_text = parsed.text
                    if (not contextual_weather and getattr(parsed, "weather_data", None) is not None
                            and question is not None and question.intent == "weather"):
                        display_text = question.message(
                            "Chi tiết thời tiết đã được hiển thị bên dưới.",
                            "Weather details are shown below.",
                        )
                    send_kwargs = {
                        "content": display_text if len(display_text) <= 2000 else None,
                        "files": [] if len(display_text) <= 2000 else [
                            discord.File(io.BytesIO(display_text.encode()), filename="lookup.txt")
                        ],
                        "ephemeral": False,
                        "wait": True,
                        "allowed_mentions": NO_MENTIONS,
                    }
                    if not contextual_weather and getattr(parsed, "weather_data", None) is not None:
                        weather_data = parsed.weather_data
                        locale = "vi" if question and question.original_language.split("-", 1)[0].casefold() == "vi" else "en"
                        advisories = getattr(parsed, "weather_advisories", None)
                        if advisories is None and getattr(parsed, "weather_advisory", None) is not None:
                            advisories = (parsed.weather_advisory,)
                        embeds = WeatherEmbedRenderer.render(
                            location=weather_data.location,
                            locale=locale,
                            current=weather_data.current,
                            forecast=weather_data.forecast,
                            air_quality=weather_data.air_quality,
                            advisories=advisories,
                            forecast_day=weather_data.forecast_day,
                            include_empty_advisory=True,
                        )
                        if embeds:
                            send_kwargs["embeds"] = list(embeds)
                    await interaction.followup.send(**send_kwargs)

                # Lưu lượt hội thoại kèm thông tin người dùng (username, avatar, vai trò server) vào MongoDB
                turns = 0
                if can_save:
                    stored_user = ("[OCR] " if ocr else "") + (f"[Đính kèm: {file.filename}] " if file else "") + prompt
                    member_roles = []
                    for server_role in getattr(interaction.user, "roles", []) or []:
                        if server_role.name == "@everyone":
                            continue
                        color_hex = str(server_role.color) if getattr(server_role.color, "value", 0) else "#64748b"
                        member_roles.append({"id": str(server_role.id), "name": server_role.name, "color": color_hex})
                    user_meta = {
                        "username": getattr(interaction.user, "name", ""),
                        "display_name": getattr(interaction.user, "display_name", "") or getattr(interaction.user, "name", ""),
                        "avatar_url": str(getattr(interaction.user.display_avatar, "url", "") or ""),
                        "guild_id": str(interaction.guild.id) if interaction.guild else "",
                        "guild_name": interaction.guild.name if interaction.guild else "",
                        "server_roles": member_roles,
                    }
                    try:
                        turns = await session_repo.save_turn(
                            uid, stored_user, parsed.text, session_doc, model_id, user_meta=user_meta,
                        ) or 0
                    except Exception:
                        if not live_result:
                            raise
                        log.warning("Could not save delivered lookup id=%s", request_id, exc_info=True)
                    if not turns:
                        notes.append("Không lưu được phiên/lưu trữ (lỗi MongoDB) — tin nhắn này sẽ không được nhớ")

                tail = _build_reply_tail(
                    model_label=model_registry.display_name_for(model_id),
                    elapsed=time.perf_counter() - started,
                    use_web=use_web,
                    thinking_used=thinking_used,
                    ocr=ocr,
                    parsed=parsed,
                    turns=turns,
                    acfg=acfg,
                    notes=notes,
                )
                if not live_result:
                    await _send_reply(
                        interaction, parsed=parsed, tail=tail, acfg=acfg,
                        triggered_legal_embed=triggered_legal_embed, time_embeds=time_embeds,
                    )
                if ready_plan and (ready_plan.location or ready_plan.timezone):
                    identity = session_repo.cached_session_id(uid) if turns else session_id
                    verified_turns[context_key] = (time.monotonic() + 900, identity,
                                                   (*recent[-2:], ("user", prompt[:500]), ("model", parsed.text[:500])), ready_plan)
                log.info("FINAL_RESPONSE_SENT id=%s live=%s", request_id, bool(ready_plan and ready_plan.question.intent != "other"))
                if direct_reason is None:
                    try:
                        usage_stats.record(model_id, True, features)
                    except Exception:
                        log.warning("Could not record usage for delivered answer id=%s", request_id, exc_info=True)


            if plan and (plan.candidates or plan.zones):
                selection_plan = plan
                async def continue_lookup(_component, candidate):
                    try:
                        ready = (replace(selection_plan, timezone=candidate, zones=()) if isinstance(candidate, str)
                                 else await gemini_service.select_ask_location(selection_plan, candidate, deadline=deadline))
                        await finish(ready)
                        return True
                    except Exception as exc:
                        log.warning("FUNCTION_CALL_FAILED id=%s retryable_failure=%s", request_id, type(exc).__name__)
                        message = question.message("Không thể hoàn tất tra cứu. Hãy chọn lại khi menu còn hiệu lực.",
                                                   "The lookup failed. Choose again while the selector is active.")
                        await _safe_followup(interaction, await localize_error(message), public=True)
                        return False

                selection_timeout = min(40.0, deadline - time.monotonic() - 15.0)
                if selection_timeout <= 0:
                    raise TimeoutError
                if normalization_failure is None:
                    async with asyncio.timeout(deadline - time.monotonic()), gemini_semaphore:
                        localized = await gemini_service.localize_selector(plan, deadline=deadline)
                else:
                    localized = await gemini_service.localize_selector(
                        plan, deadline=deadline, use_model=False,
                    )
                await choose_ask_location(
                    interaction, plan, timeout=selection_timeout, handler=continue_lookup, labels=localized,
                    lifecycle_controller=lifecycle_controller, maintenance_gate=maintenance_gate, tos_gate=tos_gate,
                )
            else:
                await finish(plan)

        except Exception as exc:
            try:
                from app.core.security import redact_secrets

                usage_stats.record(model_id, False, features, redact_secrets(f"{type(exc).__name__}: {exc}", max_len=200))
            except Exception:
                log.exception("Không ghi được thống kê lỗi /ask")
            if not isinstance(exc, UserError):
                log.exception("Lỗi /ask")
            try:
                if question is not None and question.intent != "other" and not isinstance(exc, UserError):
                    message = question.message("Không thể hoàn tất tra cứu lúc này. Bạn hãy thử lại nhé.",
                                               "I couldn't complete the lookup. Please try again.")
                else:
                    message = explain_error(exc)
            except Exception:
                message = "⚠️ Có lỗi khi xử lý lệnh, hãy thử lại."
            if question and question.intent != "other" and isinstance(exc, UserError) and plan is None:
                verified_turns[context_key] = (time.monotonic() + 900, session_id,
                                               (*recent[-2:], ("user", prompt[:500]), ("model", message[:500])), None)
            await _safe_followup(interaction, await localize_error(message),
                                 public=question.intent != "other" if question else likely_live)
        finally:
            while len(verified_turns) > 128:
                verified_turns.popitem(last=False)
            if lock is not None:
                lock.release()

    @ask_command.autocomplete("model")
    async def model_autocomplete(_interaction: discord.Interaction, current: str):
        await config_repo.get_config()
        query = current.lower().strip()
        choices: list[app_commands.Choice[str]] = []
        if not query or any(query in keyword for keyword in ("auto", "tự động", "tu dong")):
            chain_preview = " → ".join(model_registry.auto_chain()[:3])
            choices.append(app_commands.Choice(name=f"🤖 Tự động ({chain_preview})"[:100], value="auto"))
        for info in model_registry.choices():
            if query in info.id.lower() or query in info.display.lower():
                label = f"{info.badge} {info.display}" if info.display != info.id else f"{info.badge} {info.id}"
                choices.append(app_commands.Choice(name=label[:100], value=info.id))
            if len(choices) >= 25:
                break
        return choices
