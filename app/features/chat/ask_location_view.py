"""Bind an /ask continuation to the selector shared with /weather."""
from __future__ import annotations

import asyncio
import logging

import discord

from app.features.chat.ask_normalization import AskPlan
from app.features.weather.commands import LocationSelectionView
from app.features.world_time.geography import zone_city

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()


async def choose_ask_location(
    interaction, plan: AskPlan, *, timeout: float, handler, labels=None,
    lifecycle_controller=None, maintenance_gate=None, tos_gate=None,
) -> None:
    question = plan.question
    title = question.message("📍 Có nhiều địa điểm. Hãy chọn kết quả chính xác:",
                             "📍 Multiple locations match. Choose the exact location:")
    placeholder = question.message("Chọn địa điểm hoặc múi giờ", "Choose a location or timezone")
    expired_text = question.message("Menu đã hết hạn.", "The selector has expired.")
    if labels:
        title, placeholder, expired_text, options = labels
    else:
        options = tuple((zone_city(zone), zone) for zone in plan.zones)
    view = LocationSelectionView(
        candidates=plan.zones or plan.candidates, expected_user_id=interaction.user.id,
        handler=handler, locale="vi" if question.original_language.startswith("vi") else "en",
        public_result=True, retryable=True, timeout=timeout,
        labels=options, placeholder=placeholder, channel_id=getattr(interaction, "channel_id", None),
        lifecycle_controller=lifecycle_controller, maintenance_gate=maintenance_gate, tos_gate=tos_gate,
    )
    try:
        view.message = await interaction.followup.send(
            title, view=view, wait=True, ephemeral=False, allowed_mentions=NO_MENTIONS,
        )
        log.info("LOCATION_SELECT_CREATED id=%s", plan.request_id)
        try:
            await asyncio.wait_for(view.wait(), timeout=timeout)
        except TimeoutError:
            view.stop()
        await view.idle.wait()
        if view.succeeded:
            log.info("LOCATION_SELECT_COMPLETED id=%s", plan.request_id)
        else:
            log.info("LOCATION_SELECT_EXPIRED id=%s", plan.request_id)
            await view.message.edit(content=expired_text, view=None, allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        if view.message is None:
            raise
        log.warning("Location selector expiry edit failed id=%s", plan.request_id)
    finally:
        view.stop()
