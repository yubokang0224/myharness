"""Channel manager for coordinating chat channels."""

from __future__ import annotations

import asyncio
import logging
from typing import Any


from openharness.channels.bus.queue import MessageBus
from openharness.channels.impl.base import BaseChannel
from openharness.config.schema import (
    Config,
    DingTalkBotConfig,
    DingTalkConfig,
    FeishuBotConfig,
    FeishuConfig,
    WecomBotConfig,
    WecomConfig,
    WeixinBotConfig,
    WeixinConfig,
)

logger = logging.getLogger(__name__)


class ChannelManager:
    """
    Manages chat channels and coordinates message routing.

    Responsibilities:
    - Initialize enabled channels (Telegram, WhatsApp, Feishu, DingTalk, Weixin, WeCom, etc.)
    - Start/stop channels
    - Route outbound messages
    """

    def __init__(self, config: Config, bus: MessageBus):
        self.config = config
        self.bus = bus
        self.channels: dict[str, BaseChannel] = {}
        self._dispatch_task: asyncio.Task | None = None

        self._init_channels()

    def _init_channels(self) -> None:
        """Initialize channels based on config."""

        # Telegram channel
        if self.config.channels.telegram.enabled:
            try:
                from openharness.channels.impl.telegram import TelegramChannel
                self.channels["telegram"] = TelegramChannel(
                    self.config.channels.telegram,
                    self.bus,
                    groq_api_key=self.config.providers.groq.api_key,
                )
                logger.info("Telegram channel enabled")
            except ImportError as e:
                logger.warning("Telegram channel not available: %s", e)

        # WhatsApp channel
        if self.config.channels.whatsapp.enabled:
            try:
                from openharness.channels.impl.whatsapp import WhatsAppChannel
                self.channels["whatsapp"] = WhatsAppChannel(
                    self.config.channels.whatsapp, self.bus
                )
                logger.info("WhatsApp channel enabled")
            except ImportError as e:
                logger.warning("WhatsApp channel not available: %s", e)

        # Discord channel
        if self.config.channels.discord.enabled:
            try:
                from openharness.channels.impl.discord import DiscordChannel
                self.channels["discord"] = DiscordChannel(
                    self.config.channels.discord, self.bus
                )
                logger.info("Discord channel enabled")
            except ImportError as e:
                logger.warning("Discord channel not available: %s", e)

        # Feishu channel(s)
        if self.config.channels.feishu.enabled:
            try:
                from openharness.channels.impl.feishu import FeishuChannel

                feishu_bots = self._resolve_feishu_bots(self.config.channels.feishu)
                for bot in feishu_bots:
                    if not bot.enabled:
                        continue
                    bot_name = bot.name or "default"
                    default_agent = (bot.default_agent or "").strip()
                    if default_agent and not self._agent_exists(default_agent):
                        logger.error(
                            "Feishu bot %s skipped: default_agent %s not found",
                            bot_name,
                            default_agent,
                        )
                        continue
                    channel_name = (
                        "feishu"
                        if len(feishu_bots) == 1 and bot_name in ("default", "feishu-bot")
                        else f"feishu:{bot_name}"
                    )
                    self.channels[channel_name] = FeishuChannel(
                        bot,
                        self.bus,
                        channel_name=channel_name,
                        bot_name=bot_name,
                        default_agent=default_agent or None,
                    )
                    logger.info("Feishu bot %s enabled as %s", bot_name, channel_name)
            except ImportError as e:
                logger.warning("Feishu channel not available: %s", e)

        # Weixin (personal WeChat iLink) channel(s)
        if self.config.channels.weixin.enabled:
            try:
                from openharness.channels.impl.weixin import WeixinChannel

                weixin_bots = self._resolve_weixin_bots(self.config.channels.weixin)
                for bot in weixin_bots:
                    if not bot.enabled:
                        continue
                    bot_name = bot.name or "default"
                    default_agent = (bot.default_agent or "").strip()
                    if default_agent and not self._agent_exists(default_agent):
                        logger.error(
                            "Weixin bot %s skipped: default_agent %s not found",
                            bot_name,
                            default_agent,
                        )
                        continue
                    channel_name = (
                        "weixin"
                        if len(weixin_bots) == 1 and bot_name in ("default", "weixin-bot")
                        else f"weixin:{bot_name}"
                    )
                    self.channels[channel_name] = WeixinChannel(
                        bot,
                        self.bus,
                        channel_name=channel_name,
                        bot_name=bot_name,
                        default_agent=default_agent or None,
                    )
                    logger.info("Weixin bot %s enabled as %s", bot_name, channel_name)
            except ImportError as e:
                logger.warning("Weixin channel not available: %s", e)

        # WeCom (Enterprise WeChat AI Bot) channel(s)
        if self.config.channels.wecom.enabled:
            try:
                from openharness.channels.impl.wecom import WeComChannel

                wecom_bots = self._resolve_wecom_bots(self.config.channels.wecom)
                for bot in wecom_bots:
                    if not bot.enabled:
                        continue
                    bot_name = bot.name or "default"
                    default_agent = (bot.default_agent or "").strip()
                    if default_agent and not self._agent_exists(default_agent):
                        logger.error(
                            "WeCom bot %s skipped: default_agent %s not found",
                            bot_name,
                            default_agent,
                        )
                        continue
                    channel_name = (
                        "wecom"
                        if len(wecom_bots) == 1 and bot_name in ("default", "wecom-bot")
                        else f"wecom:{bot_name}"
                    )
                    self.channels[channel_name] = WeComChannel(
                        bot,
                        self.bus,
                        channel_name=channel_name,
                        bot_name=bot_name,
                        default_agent=default_agent or None,
                    )
                    logger.info("WeCom bot %s enabled as %s", bot_name, channel_name)
            except ImportError as e:
                logger.warning("WeCom channel not available: %s", e)

        # Mochat channel
        if self.config.channels.mochat.enabled:
            try:
                from openharness.channels.impl.mochat import MochatChannel

                self.channels["mochat"] = MochatChannel(
                    self.config.channels.mochat, self.bus
                )
                logger.info("Mochat channel enabled")
            except ImportError as e:
                logger.warning("Mochat channel not available: %s", e)

        # DingTalk channel(s)
        if self.config.channels.dingtalk.enabled:
            try:
                from openharness.channels.impl.dingtalk import DingTalkChannel

                for bot in self._resolve_dingtalk_bots(self.config.channels.dingtalk):
                    bot_name = bot.name or "default"
                    default_agent = (bot.default_agent or "").strip()
                    if default_agent and not self._agent_exists(default_agent):
                        logger.error(
                            "DingTalk bot %s skipped: default_agent %s not found",
                            bot_name,
                            default_agent,
                        )
                        continue
                    channel_name = f"dingtalk:{bot_name}"
                    self.channels[channel_name] = DingTalkChannel(
                        bot,
                        self.bus,
                        channel_name=channel_name,
                        bot_name=bot_name,
                        default_agent=default_agent or None,
                    )
                    logger.info("DingTalk bot %s enabled as %s", bot_name, channel_name)
            except ImportError as e:
                logger.warning("DingTalk channel not available: %s", e)

        # Email channel
        if self.config.channels.email.enabled:
            try:
                from openharness.channels.impl.email import EmailChannel
                self.channels["email"] = EmailChannel(
                    self.config.channels.email, self.bus
                )
                logger.info("Email channel enabled")
            except ImportError as e:
                logger.warning("Email channel not available: %s", e)

        # Slack channel
        if self.config.channels.slack.enabled:
            try:
                from openharness.channels.impl.slack import SlackChannel
                self.channels["slack"] = SlackChannel(
                    self.config.channels.slack, self.bus
                )
                logger.info("Slack channel enabled")
            except ImportError as e:
                logger.warning("Slack channel not available: %s", e)

        # QQ channel
        if self.config.channels.qq.enabled:
            try:
                from openharness.channels.impl.qq import QQChannel
                self.channels["qq"] = QQChannel(
                    self.config.channels.qq,
                    self.bus,
                )
                logger.info("QQ channel enabled")
            except ImportError as e:
                logger.warning("QQ channel not available: %s", e)

        # Matrix channel
        if self.config.channels.matrix.enabled:
            try:
                from openharness.channels.impl.matrix import MatrixChannel
                self.channels["matrix"] = MatrixChannel(
                    self.config.channels.matrix,
                    self.bus,
                )
                logger.info("Matrix channel enabled")
            except ImportError as e:
                logger.warning("Matrix channel not available: %s", e)

        self._validate_allow_from()

    def _validate_allow_from(self) -> None:
        for name, ch in self.channels.items():
            if getattr(ch.config, "allow_from", None) == []:
                logger.warning(
                    '%s channel has empty allow_from; remote access is denied until an operator explicitly adds allowed identities or chooses ["*"].',
                    name,
                )

    @staticmethod
    def _resolve_feishu_bots(config: FeishuConfig) -> list[FeishuBotConfig]:
        if config.bots:
            return [
                bot.model_copy(update={"name": bot.name or f"feishu-bot-{idx + 1}"})
                for idx, bot in enumerate(config.bots)
            ]
        if config.app_id:
            return [
                FeishuBotConfig(
                    name="default",
                    enabled=True,
                    allow_from=list(config.allow_from),
                    app_id=config.app_id,
                    app_secret=config.app_secret,
                    encrypt_key=config.encrypt_key,
                    verification_token=config.verification_token,
                    default_agent=config.default_agent,
                )
            ]
        return []

    @staticmethod
    def _resolve_weixin_bots(config: WeixinConfig) -> list[WeixinBotConfig]:
        if config.bots:
            return [
                bot.model_copy(update={"name": bot.name or f"weixin-bot-{idx + 1}"})
                for idx, bot in enumerate(config.bots)
            ]
        if config.token:
            return [
                WeixinBotConfig(
                    name="default",
                    enabled=True,
                    allow_from=list(config.allow_from) or ["*"],
                    account_id=config.account_id or config.bot_uin or "weixin",
                    token=config.token,
                    base_url=config.base_url or "https://ilinkai.weixin.qq.com",
                    bot_uin=config.bot_uin or config.account_id,
                    user_id=config.user_id,
                    default_agent=config.default_agent,
                )
            ]
        return []

    @staticmethod
    def _resolve_wecom_bots(config: WecomConfig) -> list[WecomBotConfig]:
        if config.bots:
            return [
                bot.model_copy(update={"name": bot.name or f"wecom-bot-{idx + 1}"})
                for idx, bot in enumerate(config.bots)
            ]
        if config.bot_id:
            return [
                WecomBotConfig(
                    name="default",
                    enabled=True,
                    allow_from=list(config.allow_from) or ["*"],
                    bot_id=config.bot_id,
                    secret=config.secret,
                    ws_url=config.ws_url or "wss://openws.work.weixin.qq.com",
                    default_agent=config.default_agent,
                )
            ]
        return []

    @staticmethod
    def _resolve_dingtalk_bots(config: DingTalkConfig) -> list[DingTalkBotConfig]:
        if config.bots:
            resolved: list[DingTalkBotConfig] = []
            for idx, bot in enumerate(config.bots):
                updates: dict[str, Any] = {"name": bot.name or f"bot-{idx + 1}"}
                if not bot.defer_board_images and config.defer_board_images:
                    updates["defer_board_images"] = True
                if not bot.board_business_domain and config.board_business_domain:
                    updates["board_business_domain"] = config.board_business_domain
                resolved.append(bot.model_copy(update=updates))
            return resolved
        if config.client_id:
            return [
                DingTalkBotConfig(
                    name="default",
                    enabled=True,
                    allow_from=list(config.allow_from),
                    client_id=config.client_id,
                    corp_id=config.corp_id,
                    client_secret=config.client_secret,
                    robot_code=config.robot_code,
                    default_agent=config.default_agent,
                    defer_board_images=config.defer_board_images,
                    board_business_domain=config.board_business_domain,
                    board_batch_quiet_seconds=config.board_batch_quiet_seconds,
                )
            ]
        return []

    @staticmethod
    def _agent_exists(name: str) -> bool:
        try:
            from openharness.coordinator.agent_definitions import get_agent_definition

            return get_agent_definition(name) is not None
        except Exception:
            logger.exception("Failed to validate channel default_agent %s", name)
            return False

    async def _start_channel(self, name: str, channel: BaseChannel) -> None:
        """Start a channel and log any exceptions."""
        try:
            await channel.start()
        except Exception as e:
            logger.error("Failed to start channel %s: %s", name, e)

    async def start_all(self) -> None:
        """Start all channels and the outbound dispatcher."""
        if not self.channels:
            logger.warning("No channels enabled")
            return

        # Start outbound dispatcher
        self._dispatch_task = asyncio.create_task(self._dispatch_outbound())

        # Start channels
        tasks = []
        for name, channel in self.channels.items():
            logger.info("Starting %s channel...", name)
            tasks.append(asyncio.create_task(self._start_channel(name, channel)))

        # Wait for all to complete (they should run forever)
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_all(self) -> None:
        """Stop all channels and the dispatcher."""
        logger.info("Stopping all channels...")

        # Stop dispatcher
        if self._dispatch_task:
            self._dispatch_task.cancel()
            try:
                await self._dispatch_task
            except asyncio.CancelledError:
                pass

        # Stop all channels
        for name, channel in self.channels.items():
            try:
                await channel.stop()
                logger.info("Stopped %s channel", name)
            except Exception as e:
                logger.error("Error stopping %s: %s", name, e)

    async def _dispatch_outbound(self) -> None:
        """Dispatch outbound messages to the appropriate channel."""
        logger.info("Outbound dispatcher started")

        while True:
            try:
                msg = await asyncio.wait_for(
                    self.bus.consume_outbound(),
                    timeout=1.0
                )

                if msg.metadata.get("_progress"):
                    if msg.metadata.get("_tool_hint") and not self.config.channels.send_tool_hints:
                        continue
                    if not msg.metadata.get("_tool_hint") and not self.config.channels.send_progress:
                        continue

                channel = self.channels.get(msg.channel)
                if channel:
                    try:
                        await channel.send(msg)
                    except Exception as e:
                        logger.error("Error sending to %s: %s", msg.channel, e)
                else:
                    logger.warning("Unknown channel: %s", msg.channel)

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

    def get_channel(self, name: str) -> BaseChannel | None:
        """Get a channel by name."""
        return self.channels.get(name)

    def get_status(self) -> dict[str, Any]:
        """Get status of all channels."""
        return {
            name: {
                "enabled": True,
                "running": channel.is_running
            }
            for name, channel in self.channels.items()
        }

    @property
    def enabled_channels(self) -> list[str]:
        """Get list of enabled channel names."""
        return list(self.channels.keys())
