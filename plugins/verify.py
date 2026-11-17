import io
import time
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import cast

import discord

from bogobot_core import BotCore
from modlog import ModlogAction, message_entity, modlog_writer
from utils import groups
from utils.captcha import Captcha, generate_captcha
from utils import security_roles


VERIFY_COOLDOWN_SECONDS = 60.0
VERIFY_CAPTCHA_TIMEOUT_SECONDS = 120.0
VERIFY_BUTTON_CUSTOM_ID = "bogobot:verify"
VERIFY_CAPTCHA_FILENAME = "verify_captcha.png"
VERIFY_CAPTCHA_MAX_ATTEMPTS = 1


@dataclass
class VerifyCooldown:
    expires_at: float
    duration: float


@dataclass
class VerifyCaptchaSession:
    captcha: Captcha
    created_at: float
    attempts: int = 0

    def is_expired(self) -> bool:
        return time.monotonic() - self.created_at > VERIFY_CAPTCHA_TIMEOUT_SECONDS


class VerifyPanelView(discord.ui.LayoutView):
    def __init__(
        self,
        *,
        bot: BotCore,
        cooldowns: MutableMapping[int, VerifyCooldown],
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.cooldowns = cooldowns

        verify_button = discord.ui.Button(
            label="Verify",
            style=discord.ButtonStyle.primary,
            custom_id=VERIFY_BUTTON_CUSTOM_ID,
        )
        verify_button.callback = self.verify

        self.add_item(discord.ui.Container(
            discord.ui.Section(
                discord.ui.TextDisplay("## Verification"),
                discord.ui.TextDisplay(
                    "Click the button and answer the captcha to verify."
                ),
                accessory=verify_button,
            )
        ))

    async def verify(self, interaction: discord.Interaction) -> None:
        member = interaction.user
        if interaction.guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Verification only works inside a server.",
                ephemeral=True,
            )
            return

        verified_role = security_roles.verified_role(self.bot, interaction.guild)
        quarantine_role = security_roles.quarantine_role(self.bot, interaction.guild)
        if verified_role is None or quarantine_role is None:
            await interaction.response.send_message(
                "Verification roles are not configured.",
                ephemeral=True,
            )
            return

        blocked_message = self._blocked_message(member)
        if blocked_message is not None:
            await interaction.response.send_message(blocked_message, ephemeral=True)
            return

        now = time.monotonic()
        cooldown = self.cooldowns.get(member.id)
        if cooldown is not None and cooldown.expires_at > now:
            remaining = int(cooldown.expires_at - now + 0.999)
            await interaction.response.send_message(
                f"Please wait {remaining}s before trying verification again.",
                ephemeral=True,
            )
            return

        cooldown_duration = (
            cooldown.duration * 2
            if cooldown is not None else
            VERIFY_COOLDOWN_SECONDS
        )
        self.cooldowns[member.id] = VerifyCooldown(
            expires_at=now + cooldown_duration,
            duration=cooldown_duration,
        )
        captcha = generate_captcha()
        captcha_file = discord.File(
            io.BytesIO(captcha.image),
            filename=VERIFY_CAPTCHA_FILENAME,
        )
        await interaction.response.send_message(
            view=VerifyCaptchaView(
                bot=self.bot,
                cooldowns=self.cooldowns,
                session=VerifyCaptchaSession(captcha=captcha, created_at=now),
            ),
            file=captcha_file,
            ephemeral=True,
        )

    def _blocked_message(self, member: discord.Member) -> str | None:
        if security_roles.has_role_id(member, security_roles.verified_role_id(self.bot, member.guild)):
            return "You are already verified."
        if security_roles.has_role_id(member, security_roles.quarantine_role_id(self.bot, member.guild)):
            return "You cannot verify while quarantined."
        return None


class VerifyCaptchaView(discord.ui.LayoutView):
    def __init__(
        self,
        *,
        bot: BotCore,
        cooldowns: MutableMapping[int, VerifyCooldown],
        session: VerifyCaptchaSession,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.cooldowns = cooldowns
        self.session = session

        enter_button = discord.ui.Button(
            label="Enter code",
            style=discord.ButtonStyle.primary,
        )
        enter_button.callback = self.open_modal

        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## Verification Captcha"),
            discord.ui.TextDisplay("Type the letters shown in the image."),
            discord.ui.MediaGallery(
                discord.MediaGalleryItem(
                    media=f"attachment://{VERIFY_CAPTCHA_FILENAME}",
                    description="Verification captcha",
                )
            ),
            discord.ui.ActionRow(enter_button),
        ))

    async def open_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(VerifyCaptchaModal(self))

    async def answer(self, interaction: discord.Interaction, answer: str) -> None:
        member = interaction.user
        guild = interaction.guild
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Verification only works inside a server.",
                ephemeral=True,
            )
            return

        verified_role = security_roles.verified_role(self.bot, guild)
        quarantine_role = security_roles.quarantine_role(self.bot, guild)
        if verified_role is None or quarantine_role is None:
            await interaction.response.send_message(
                "Verification roles are not configured.",
                ephemeral=True,
            )
            return

        if security_roles.has_role_id(member, verified_role.id):
            await interaction.response.send_message(
                "You are already verified.",
                ephemeral=True,
            )
            return
        if security_roles.has_role_id(member, quarantine_role.id):
            await interaction.response.send_message(
                "You cannot verify while quarantined.",
                ephemeral=True,
            )
            return

        if self.session.is_expired():
            await interaction.response.send_message(
                "That captcha expired. Please try verification again.",
                ephemeral=True,
            )
            return

        if self.session.attempts >= VERIFY_CAPTCHA_MAX_ATTEMPTS:
            await interaction.response.send_message(
                "That captcha has no attempts left. Please try verification again later.",
                ephemeral=True,
            )
            return

        self.session.attempts += 1
        if not self.session.captcha.check(answer):
            await interaction.response.send_message(
                "That captcha answer was not correct. Please try verification again after the cooldown.",
                ephemeral=True,
            )
            return

        try:
            await member.add_roles(
                verified_role,
                reason="Bogobot verification captcha passed",
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                f"I cannot assign {verified_role.mention}.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await interaction.response.send_message(
                "Verification failed while assigning the role.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            f"You are now verified with {verified_role.mention}.",
            ephemeral=True,
        )
        self.cooldowns.pop(member.id, None)


class VerifyCaptchaModal(discord.ui.Modal, title="Verification"):
    def __init__(self, captcha_view: VerifyCaptchaView) -> None:
        super().__init__(timeout=VERIFY_CAPTCHA_TIMEOUT_SECONDS)
        self.captcha_view = captcha_view
        self.code = discord.ui.TextInput(
            placeholder="ABCDE",
            min_length=len(captcha_view.session.captcha.answer),
            max_length=len(captcha_view.session.captcha.answer),
        )
        self.add_item(discord.ui.Label(
            text="Captcha code",
            description="Enter the letters from the image.",
            component=self.code,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.captcha_view.answer(interaction, self.code.value)


async def setup(bot: BotCore) -> None:
    cooldowns: dict[int, VerifyCooldown] = {}
    manage = groups.manage(bot)
    write_verification_create = modlog_writer(ModlogAction("verification.create", "A verification panel was created."))
    bot.add_view(VerifyPanelView(bot=bot, cooldowns=cooldowns))

    @manage.command(
        name="create_verification",
        description="Create a persistent verification message",
        capabilities=["verification.manage"],
    )
    async def create_verification(
        interaction: discord.Interaction,
        verified_role: discord.Role,
        quarantine_role: discord.Role,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await bot.discord.send(
                "Verification can only be created in a server.",
                ephemeral=True,
                response=True,
            )
            return
        if verified_role.guild.id != guild.id or quarantine_role.guild.id != guild.id:
            await bot.discord.send(
                "Verification roles must be from this server.",
                ephemeral=True,
                response=True,
            )
            return
        if verified_role.id == quarantine_role.id:
            await bot.discord.send(
                "Verified and quarantine roles must be different.",
                ephemeral=True,
                response=True,
            )
            return
        role_error = (
            security_roles.manageable_role_error(guild, verified_role, "Verified role") or
            security_roles.manageable_role_error(guild, quarantine_role, "Quarantine role")
        )
        if role_error is not None:
            await bot.discord.send(
                role_error,
                ephemeral=True,
                response=True,
            )
            return
        if not hasattr(interaction.channel, "send"):
            await bot.discord.send(
                "The bot cannot send messages in this channel!",
                ephemeral=True,
                response=True
            )
            return
        previous_roles = dict(security_roles.role_config(bot, guild.id))
        await security_roles.set_roles(
            bot,
            verified=verified_role,
            quarantine=quarantine_role,
        )
        channel = cast('discord.abc.MessageableChannel', interaction.channel)
        message = await channel.send(
            view=VerifyPanelView(bot=bot, cooldowns=cooldowns),
        )
        await write_verification_create(
            interaction,
            target=message_entity(message),
            extra={
                "verified_role_id": verified_role.id,
                "quarantine_role_id": quarantine_role.id,
                "message_id": message.id,
                "channel_id": message.channel.id,
            },
            raw={
                "verification": {
                    "previous_roles": {
                        security_roles.VERIFIED_ROLE_ID_KEY: previous_roles.get(security_roles.VERIFIED_ROLE_ID_KEY),
                        security_roles.QUARANTINE_ROLE_ID_KEY: previous_roles.get(security_roles.QUARANTINE_ROLE_ID_KEY),
                    },
                    "new_roles": {
                        security_roles.VERIFIED_ROLE_ID_KEY: verified_role.id,
                        security_roles.QUARANTINE_ROLE_ID_KEY: quarantine_role.id,
                    },
                    "message_id": message.id,
                    "channel_id": message.channel.id,
                },
            },
        )
        await bot.discord.send(
            "Successfully sent a persistent verification prompt.",
            ephemeral=True,
            response=True
        )
