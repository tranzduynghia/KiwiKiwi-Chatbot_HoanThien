"""Short-lived, author-only selection for /ask's verified location candidates."""
from __future__ import annotations

import discord

from app.features.chat.ask_normalization import AskPlan

NO_MENTIONS = discord.AllowedMentions.none()


class AskLocationView(discord.ui.View):
    def __init__(self, plan: AskPlan, owner_id: int, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.question = plan.question
        self.owner_id = owner_id
        self.selected: int | None = None
        self._claimed = False
        labels = plan.zones or tuple(
            ", ".join(dict.fromkeys(part for part in (c.name, c.admin, c.country) if part))
            for c in plan.candidates
        )
        self.select = discord.ui.Select(
            placeholder=self.question.message("Chọn địa điểm hoặc múi giờ", "Choose a location or timezone"),
            options=[discord.SelectOption(label=label[:100], value=str(index)) for index, label in enumerate(labels)],
        )
        self.select.callback = self._select_location
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id and not self._claimed and not self.is_finished():
            return True
        await interaction.response.send_message(
            self.question.message("Menu này không còn khả dụng cho bạn.", "This menu is not available to you."),
            ephemeral=True, allowed_mentions=NO_MENTIONS,
        )
        return False

    async def _select_location(self, interaction: discord.Interaction) -> None:
        # Claim before the first await so a double-click cannot claim a second target.
        values = self.select.values
        if self._claimed or self.is_finished() or len(values) != 1:
            return
        allowed = {option.value for option in self.select.options}
        if values[0] not in allowed:
            return
        self._claimed = True
        try:
            await interaction.response.edit_message(
                content=self.question.message("Đã chọn. Đang tra cứu…", "Selected. Looking it up…"),
                view=None, allowed_mentions=NO_MENTIONS,
            )
        except discord.HTTPException:
            self._claimed = False
            return
        self.selected = int(values[0])
        self.stop()


async def choose_ask_location(interaction: discord.Interaction, plan: AskPlan, *, timeout: float) -> int | None:
    view = AskLocationView(plan, interaction.user.id, timeout)
    message = await interaction.followup.send(
        plan.question.message("Bạn chọn địa điểm hoặc múi giờ muốn tra cứu nhé.",
                              "Please choose the location or timezone you meant."),
        view=view, wait=True, allowed_mentions=NO_MENTIONS,
    )
    expired = await view.wait()
    if expired:
        try:
            await message.edit(
                content=plan.question.message("Menu đã hết hạn. Hãy chạy lại /ask để chọn địa điểm.",
                                              "The menu expired. Run /ask again to choose a location."),
                view=None, allowed_mentions=NO_MENTIONS,
            )
        except discord.HTTPException:
            pass
        return None
    return view.selected
