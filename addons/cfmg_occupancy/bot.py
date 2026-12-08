"""Discord commands and Home Assistant monitoring."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time

import aiohttp
from aiohttp import web
import discord
from discord import app_commands

from guild_points import GuildPoints, InsufficientPoints
from laser_monitor import LaserMonitor, LaserObservation
from laser_status import PanelCalibration
from occupancy import label, render, valid_rooms
from printer_login import code_at, decode_setup_key
from wishlist import EquipmentWishlist, WishlistInputError, equipment_name, format_price, price_in_cents


LOG = logging.getLogger('occupancy_bot')
UNAVAILABLE = 'Occupancy check unavailable; I could not get current Home Assistant data. Please try again shortly.'
COMMAND_CHANNEL_NOTICE = 'Use bot commands in the configured command channel.'
MEMBERS_ONLY = 'Use /anyone in the configured private command channel.'
LASER_MEMBERS_ONLY = 'Use /laser in the configured private command channel.'
POINTS_COMMANDS = ('points', 'leaderboard', 'points-history', 'award-points', 'remove-points')
WISHLIST_PAGE_SIZE = 7
WISHLIST_PRIORITIES = [
    app_commands.Choice(name='High', value='high'),
    app_commands.Choice(name='Medium', value='medium'),
    app_commands.Choice(name='Low', value='low'),
]
WELCOME_TEXT = 'Welcome {mention}! Please tell us a little about {reflexive}. Glad to have you here!'


def discord_id(value, setting):
    if not re.fullmatch(r'[0-9]+', str(value)) or int(value) <= 0:
        raise ValueError(f'{setting} must contain positive Discord IDs.')
    return int(value)


def discord_ids(configuration, setting):
    values = configuration.get(setting, [])
    if not isinstance(values, list):
        raise ValueError(f'{setting} must be a list of Discord IDs.')
    return {discord_id(value, setting) for value in values}


def entity_id(configuration, setting, domain):
    value = configuration.get(setting, '')
    if not isinstance(value, str) or (value and not re.fullmatch(rf'{domain}\.[a-z0-9_]+', value)):
        raise ValueError(f'{setting} must be a {domain} entity ID.')
    return value


class StateReader:
    def __init__(self, session, base_url, entity):
        self.session = session
        self.url = f"{base_url.rstrip('/')}/states/{entity}"
        self._task = None
        self._expires = 0.0

    async def _fetch(self):
        try:
            async with self.session.get(self.url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=5, connect=2)) as response:
                if response.status != 200:
                    raise RuntimeError('Home Assistant state request failed')
                if response.content_length and response.content_length > 128 * 1024:
                    raise RuntimeError('Occupancy state is unexpectedly large')
                data = bytearray()
                async for chunk in response.content.iter_chunked(16 * 1024):
                    data.extend(chunk)
                    if len(data) > 128 * 1024:
                        raise RuntimeError('Occupancy state is unexpectedly large')
                return json.loads(data)
        finally:
            self._expires = time.monotonic() + 2

    async def get(self):
        # Assignment is atomic between awaits: overlapping commands share one fetch.
        if self._task is None or (self._task.done() and time.monotonic() >= self._expires):
            self._task = asyncio.create_task(self._fetch())
        return await asyncio.wait_for(asyncio.shield(self._task), timeout=6)


class PointsCommandError(app_commands.CheckFailure):
    """A guild points error safe to display in Discord."""


class BotCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        data = interaction.data or {}
        guild = discord.Object(id=self.client.guild_id)
        if data.get('type', 1) != 1 or self.get_command(data.get('name'), guild=guild) is None:
            return True  # Leave unrelated commands in the shared application to their own handlers.
        if self.client.in_command_channel(interaction):
            return True
        try:
            if interaction.type is discord.InteractionType.autocomplete:
                await interaction.response.autocomplete([])
            else:
                await interaction.response.send_message(COMMAND_CHANNEL_NOTICE, ephemeral=True)
        except discord.HTTPException as error:
            LOG.warning('Could not deliver command channel notice (%s)', type(error).__name__)
        return False


def authorized(guild_id, member_roles, expected_guild, allowed_roles):
    return guild_id == expected_guild and (not allowed_roles or bool(set(member_roles) & allowed_roles))


def points_reason_suffix(reason):
    return ' · ' + discord.utils.escape_mentions(discord.utils.escape_markdown(reason)) if reason else ''


def wishlist_item_label(item_id, name, price_cents=None, priority=None):
    name = discord.utils.escape_mentions(discord.utils.escape_markdown(name))
    price = f' · {format_price(price_cents)}' if price_cents is not None else ''
    level = f' · {priority.capitalize()} priority' if priority is not None else ''
    return f'`#{item_id}` {name}{price}{level}'


def member_channel_authorized(guild, channel_id, allowed_categories, *, thread=None):
    """Use current gateway metadata; a category name alone is not a privacy gate."""
    if guild is None or guild.unavailable or not allowed_categories:
        return False
    channel = guild.get_channel_or_thread(channel_id)
    if channel is None and isinstance(thread, discord.Thread) and thread.guild.id == guild.id and thread.id == channel_id:
        channel = thread
    if isinstance(channel, discord.Thread):
        # Threads inherit their parent's visibility. Resolve the current parent,
        # rather than retaining an old permissions object across an HA request.
        channel = guild.get_channel(channel.parent_id)
    if not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel, discord.StageChannel)):
        return False
    if not isinstance(guild.get_channel(channel.category_id), discord.CategoryChannel) or guild.default_role is None:
        return False
    return (channel.category_id in allowed_categories
            and not channel.permissions_for(guild.default_role).view_channel)


def printer_channel_is_restricted(channel, expected_guild_id, bot_user_id, expected_channel_id,
                                  login_roles, viewer_roles, viewer_users):
    """Allow a shared reply only for the approved Discord channel and readers."""
    if not isinstance(channel, discord.TextChannel) or channel.id != expected_channel_id:
        return False
    guild = channel.guild
    default_role = guild.default_role
    if guild.id != expected_guild_id or guild.unavailable or default_role is None:
        return False
    if default_role.permissions.administrator or channel.overwrites_for(default_role).view_channel is not False:
        return False
    if not any(role is not None and channel.overwrites_for(role).view_channel is True
               for role in map(guild.get_role, login_roles)):
        return False
    allowed_roles = login_roles | viewer_roles
    allowed_members = viewer_users | {bot_user_id}
    if guild.self_role is not None:
        allowed_roles.add(guild.self_role.id)
    for target, overwrite in channel.overwrites.items():
        if overwrite.view_channel is not True:
            continue
        is_role = isinstance(target, discord.Role) or (
            isinstance(target, discord.Object) and target.type is discord.Role
        )
        if target.id not in (allowed_roles if is_role else allowed_members):
            return False
    return True


class OccupancyBot(discord.Client):
    def __init__(self, configuration, *, points_path=Path('/data/guild_points.sqlite3'),
                 wishlist_path=Path('/data/equipment_wishlist.sqlite3')):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.guild_id = discord_id(configuration.get('guild_id'), 'guild_id')
        self.command_channel_id = discord_id(configuration.get('command_channel_id'), 'command_channel_id')
        self.guild_points = GuildPoints(points_path)
        self.wishlist = EquipmentWishlist(wishlist_path)
        self.allowed_roles = discord_ids(configuration, 'allowed_role_ids')
        self.allowed_categories = discord_ids(configuration, 'allowed_category_ids')
        self.admin_roles = discord_ids(configuration, 'admin_role_ids')
        self.printer_login_roles = discord_ids(configuration, 'printer_login_role_ids')
        self.printer_viewer_roles = discord_ids(configuration, 'printer_login_viewer_role_ids')
        self.printer_viewer_users = discord_ids(configuration, 'printer_login_user_ids')
        self.private_status_roles = self.allowed_roles | self.admin_roles | self.printer_login_roles | self.printer_viewer_roles
        if self.guild_id in self.private_status_roles:
            raise ValueError('Configured role IDs must exclude the @everyone role.')
        welcome_channel = configuration.get('welcome_channel_id', '')
        self.welcome_channel_id = discord_id(welcome_channel, 'welcome_channel_id') if welcome_channel else None
        self.occupancy_entity_id = entity_id(configuration, 'occupancy_entity_id', 'sensor')
        self.laser_camera_entity_id = entity_id(configuration, 'laser_camera_entity_id', 'camera')
        self.laser_room_key = configuration.get('laser_room_key', '')
        calibration = configuration.get('laser_panel_calibration', '')
        self.laser_calibration = PanelCalibration.from_json(calibration) if calibration else None
        self.laser_enabled = bool(self.occupancy_entity_id and self.laser_camera_entity_id
                                  and self.laser_room_key and self.laser_calibration)
        self.bambu_setup_key = None
        if configuration.get('bambu_login_enabled'):
            try:
                self.bambu_setup_key = decode_setup_key(configuration.get('bambu_totp_setup_key', ''))
            except ValueError:
                LOG.warning('Bambu setup key is missing or invalid. /printer-login is disabled.')
        self.tree = BotCommandTree(self)
        self.in_flight = 0
        self.started = time.monotonic()
        self.last_ha_ok = 0.0
        self.http_session = None
        self.reader = None
        self.health_runner = None
        self.poller = None
        self.laser_monitor = None
        self.laser_poller = None

        guild = discord.Object(id=self.guild_id)

        @self.tree.command(name='anyone', description='Check current person detections', guild=guild)
        @app_commands.describe(room='Optional room; omit to check all configured rooms')
        async def anyone(interaction: discord.Interaction, room: str | None = None):
            if not self.interaction_authorized(interaction):
                await self.send_channel_reply(interaction, MEMBERS_ONLY)
                return
            if self.reader is None:
                await self.send_channel_reply(interaction, 'Occupancy checks are not configured.')
                return
            if self.in_flight >= 20:
                await self.send_channel_reply(interaction, 'Occupancy checks are busy. Please try again in a moment.')
                return
            self.in_flight += 1
            try:
                # Acknowledge before any HA request to satisfy Discord's 3-second limit.
                share_in_channel = self.can_share_member_status()
                await interaction.response.defer(thinking=True, ephemeral=not share_in_channel)
                if not self.interaction_authorized(interaction) or (share_in_channel and not self.can_share_member_status()):
                    await self.withdraw_response(interaction)
                    return
                try:
                    snapshot = await self.reader.get()
                    answer = render(snapshot, room)
                except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError, KeyError, TypeError) as error:
                    LOG.warning('Occupancy query failed (%s)', type(error).__name__)
                    answer = UNAVAILABLE
                if not self.interaction_authorized(interaction) or (share_in_channel and not self.can_share_member_status()):
                    await self.withdraw_response(interaction)
                    return
                await interaction.edit_original_response(content=answer, allowed_mentions=discord.AllowedMentions.none())
            finally:
                self.in_flight -= 1

        @anyone.autocomplete('room')
        async def rooms_autocomplete(interaction: discord.Interaction, current: str):
            if self.reader is None or not self.interaction_authorized(interaction):
                return []
            try:
                # Autocomplete cannot defer its three-second Discord response.
                rooms = valid_rooms(await asyncio.wait_for(self.reader.get(), timeout=2)) or {}
                if not self.interaction_authorized(interaction):
                    return []
                return [app_commands.Choice(name=label(r['name']), value=key) for key, r in rooms.items()
                    if current.lower() in r['name'].lower() or current.lower() in key.lower()][:25]
            except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError, TypeError):
                return []

        @self.tree.command(name='welcome', description='Welcome members in the configured welcome channel', guild=guild,
                           extras={'help_options': 'member [additional members]',
                                   'help_note': 'Admins only. Select up to 10 members.'})
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.describe(member='The server member to welcome')
        async def welcome(interaction: discord.Interaction, member: discord.Member,
                          member_2: discord.Member | None = None, member_3: discord.Member | None = None,
                          member_4: discord.Member | None = None, member_5: discord.Member | None = None,
                          member_6: discord.Member | None = None, member_7: discord.Member | None = None,
                          member_8: discord.Member | None = None, member_9: discord.Member | None = None,
                          member_10: discord.Member | None = None):
            members = list({m.id: m for m in (member, member_2, member_3, member_4, member_5,
                                                member_6, member_7, member_8, member_9, member_10)
                            if m is not None}.values())
            if interaction.guild_id != self.guild_id or any(m.guild.id != self.guild_id for m in members):
                await self.send_channel_reply(interaction, 'This command is only available in the configured server.')
                return
            roles = {role.id for role in getattr(interaction.user, 'roles', [])}
            if not interaction.permissions.administrator and not roles.intersection(self.admin_roles):
                await self.send_channel_reply(interaction, 'Only configured admins can use /welcome.')
                return
            if any(m.bot for m in members):
                await self.send_channel_reply(interaction, 'Please choose people rather than bots.')
                return
            await interaction.response.defer(ephemeral=self.reply_is_private(interaction), thinking=True)
            sent = await self.send_welcome(members)
            await interaction.edit_original_response(content='Welcome sent.' if sent else
                                                      'I could not send the welcome message.',
                                                     allowed_mentions=discord.AllowedMentions.none())

        @self.tree.command(name='printer-login', description='Get a Bambu Studio sign-in code',
                           guild=guild, extras={'help_note': 'Requires a configured printer login role.'})
        async def printer_login(interaction: discord.Interaction):
            private_reply = self.reply_is_private(interaction)
            role_ids = {role.id for role in getattr(interaction.user, 'roles', ())}
            if not self.in_command_channel(interaction) or not role_ids.intersection(self.printer_login_roles):
                message = 'Use /printer-login in the configured command channel with an approved role.'
            elif self.bambu_setup_key is None:
                message = 'Bambu printer sign-in codes are not set up yet.'
            else:
                channel_is_restricted = await self.can_share_printer_code()
                now = time.time()
                code, expires_at = code_at(self.bambu_setup_key, now)
                if expires_at - now < 5:
                    message = f'The code refreshes <t:{expires_at}:R>. Run /printer-login after it refreshes.'
                else:
                    message = f'Bambu Studio code: `{code}` · Expires <t:{expires_at}:R>'
                    private_reply = not channel_is_restricted
            try:
                await interaction.response.send_message(message, ephemeral=private_reply)
            except discord.HTTPException:
                LOG.warning('Could not deliver the Bambu printer sign-in response')

        @self.tree.command(name='points', description='Show a guild points total', guild=guild,
                           extras={'help_note': 'Omit member to see your own total.'})
        @app_commands.describe(member='Omit to see your own points')
        async def points(interaction: discord.Interaction, member: discord.Member | None = None):
            member = self.points_member(interaction, member)
            await interaction.response.defer(thinking=True)
            balance = await asyncio.to_thread(self.guild_points.balance, self.guild_id, member.id)
            await interaction.edit_original_response(content=f'{member.mention} has **{balance:,}** guild points.')

        @self.tree.command(name='leaderboard', description='Show the top 10 guild points totals', guild=guild)
        async def leaderboard(interaction: discord.Interaction):
            server = self.points_member(interaction).guild
            await interaction.response.defer(thinking=True)
            leaders = await asyncio.to_thread(self.guild_points.leaderboard, self.guild_id)
            if not leaders:
                await interaction.edit_original_response(content='No one has earned guild points yet.',
                                                         allowed_mentions=discord.AllowedMentions.none())
                return
            lines = ['**Guild points leaderboard**']
            rank = 0
            previous_balance = None
            for position, (member_id, balance) in enumerate(leaders, start=1):
                if balance != previous_balance:
                    rank = position
                    previous_balance = balance
                member = server.get_member(member_id) or self.get_user(member_id)
                name = member.display_name if member else f'Member {member_id}'
                name = discord.utils.escape_mentions(discord.utils.escape_markdown(' '.join(name.split())))
                lines.append(f'**{rank}.** {name} · **{balance:,}**')
            await interaction.edit_original_response(content='\n'.join(lines),
                                                     allowed_mentions=discord.AllowedMentions.none())

        @self.tree.command(name='points-history', description='Show the latest guild points changes', guild=guild,
                           extras={'help_note': 'See up to five changes and their public reasons. '
                                                'Omit member to see your own history.'})
        @app_commands.describe(member='Omit to see your own points history')
        async def points_history(interaction: discord.Interaction, member: discord.Member | None = None):
            member = self.points_member(interaction, member)
            await interaction.response.defer(thinking=True)
            entries = await asyncio.to_thread(self.guild_points.history, self.guild_id, member.id)
            if not entries:
                await interaction.edit_original_response(content=f'{member.mention} has no guild points history yet.')
                return
            lines = [f'**Recent guild points changes for** {member.mention}']
            for change, reason, timestamp in entries:
                lines.append(f'<t:{timestamp}:d> · **{change:+,}**{points_reason_suffix(reason)}')
            await interaction.edit_original_response(content='\n'.join(lines))

        @self.tree.command(name='award-points', description='Award guild points to a member', guild=guild,
                           extras={'help_note': 'Admins only. The optional reason is public.'})
        @app_commands.check(self.check_points_admin)
        @app_commands.describe(member='Member who earned the points', amount='Number of points',
                               reason='Public reason for the award')
        async def award_points(interaction: discord.Interaction, member: discord.Member,
                               amount: app_commands.Range[int, 1], reason: app_commands.Range[str, 1, 100] | None = None):
            await self.change_points(interaction, member, amount, reason)

        @self.tree.command(name='remove-points', description='Correct a member’s guild points total', guild=guild,
                           extras={'help_note': 'Admins only. Removes points down to zero. '
                                                'The optional reason is public.'})
        @app_commands.check(self.check_points_admin)
        @app_commands.describe(member='Member whose total needs a correction', amount='Number of points to remove',
                               reason='Public reason for the correction')
        async def remove_points(interaction: discord.Interaction, member: discord.Member,
                                amount: app_commands.Range[int, 1], reason: app_commands.Range[str, 1, 100] | None = None):
            await self.change_points(interaction, member, amount, reason, remove=True)

        wishlist_group = app_commands.Group(name='wishlist', description='Manage the equipment wishlist')

        @wishlist_group.command(name='list', description='Show the equipment wishlist')
        @app_commands.describe(page='Page number (defaults to 1)')
        async def wishlist_list(interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1):
            private = self.reply_is_private(interaction)
            await interaction.response.defer(thinking=True, ephemeral=private)
            offset = (page - 1) * WISHLIST_PAGE_SIZE
            items = await asyncio.to_thread(self.wishlist.list_items, self.guild_id, WISHLIST_PAGE_SIZE + 1, offset)
            if not items:
                message = ('The equipment wishlist is empty. Use `/wishlist add` to add an item.' if page == 1
                           else 'There are no items on that page. Use `/wishlist list` to start at page 1.')
            else:
                lines = ['**Equipment wishlist**']
                lines.extend(wishlist_item_label(*item) for item in items[:WISHLIST_PAGE_SIZE])
                if len(items) > WISHLIST_PAGE_SIZE:
                    lines.append(f'Page {page:,} · Use `/wishlist list page:{page + 1}` for the next page')
                elif page > 1:
                    lines.append(f'Page {page:,}')
                message = '\n'.join(lines)
            await self.send_wishlist_result(interaction, message, private=private)

        @wishlist_group.command(name='add', description='Add equipment to the wishlist')
        @app_commands.describe(item='Equipment name', price='Optional estimated price in USD, for example 129.95',
                               priority='Optional buying priority')
        @app_commands.choices(priority=WISHLIST_PRIORITIES)
        async def wishlist_add(interaction: discord.Interaction, item: app_commands.Range[str, 1, 100],
                               price: app_commands.Range[str, 1, 32] | None = None,
                               priority: app_commands.Choice[str] | None = None):
            name = equipment_name(item)
            cents = price_in_cents(price)
            level = priority.value if priority is not None else None
            private = self.reply_is_private(interaction)
            await interaction.response.defer(thinking=True, ephemeral=private)
            item_id = await asyncio.to_thread(self.wishlist.add, self.guild_id, name, cents, level)
            if item_id is None:
                message = 'That item is already on the wishlist. Use `/wishlist list` to find its ID.'
            else:
                message = f'Added {wishlist_item_label(item_id, name, cents, level)} to the wishlist.'
            await self.send_wishlist_result(interaction, message, private=private)

        @wishlist_group.command(name='remove', description='Remove equipment from the wishlist')
        @app_commands.describe(item_id='Item ID shown in /wishlist list')
        async def wishlist_remove(interaction: discord.Interaction, item_id: app_commands.Range[int, 1]):
            private = self.reply_is_private(interaction)
            await interaction.response.defer(thinking=True, ephemeral=private)
            name = await asyncio.to_thread(self.wishlist.remove, self.guild_id, item_id)
            message = (f'Removed {wishlist_item_label(item_id, name)} from the wishlist.' if name is not None
                       else f'Wishlist item `#{item_id}` was not found.')
            await self.send_wishlist_result(interaction, message, private=private)

        @wishlist_group.command(name='price', description='Set or clear a wishlist item’s estimated price',
                                extras={'help_note': 'Omit price to clear it.'})
        @app_commands.describe(item_id='Item ID shown in /wishlist list', price='Estimated price in USD; omit to clear it')
        async def wishlist_price(interaction: discord.Interaction, item_id: app_commands.Range[int, 1],
                                 price: app_commands.Range[str, 1, 32] | None = None):
            cents = price_in_cents(price)
            private = self.reply_is_private(interaction)
            await interaction.response.defer(thinking=True, ephemeral=private)
            name = await asyncio.to_thread(self.wishlist.set_price, self.guild_id, item_id, cents)
            if name is None:
                message = f'Wishlist item `#{item_id}` was not found.'
            else:
                action = 'Cleared the price for' if cents is None else 'Updated the price for'
                message = f'{action} {wishlist_item_label(item_id, name, cents)}.'
            await self.send_wishlist_result(interaction, message, private=private)

        @wishlist_group.command(name='priority', description='Set or clear a wishlist item’s buying priority',
                                extras={'help_note': 'Omit priority to clear it.'})
        @app_commands.describe(item_id='Item ID shown in /wishlist list', priority='Buying priority; omit to clear it')
        @app_commands.choices(priority=WISHLIST_PRIORITIES)
        async def wishlist_priority(interaction: discord.Interaction, item_id: app_commands.Range[int, 1],
                                    priority: app_commands.Choice[str] | None = None):
            level = priority.value if priority is not None else None
            private = self.reply_is_private(interaction)
            await interaction.response.defer(thinking=True, ephemeral=private)
            name = await asyncio.to_thread(self.wishlist.set_priority, self.guild_id, item_id, level)
            if name is None:
                message = f'Wishlist item `#{item_id}` was not found.'
            else:
                item = wishlist_item_label(item_id, name, priority=level)
                message = f'Cleared the priority for {item}.' if level is None else f'Updated the priority for {item}.'
            await self.send_wishlist_result(interaction, message, private=private)

        self.tree.add_command(wishlist_group, guild=guild)

        @self.tree.command(name='help', description='List bot commands and how to use them', guild=guild)
        async def help_command(interaction: discord.Interaction):
            if interaction.guild_id != self.guild_id:
                await interaction.response.send_message('Use /help in the configured server.', ephemeral=True)
                return
            lines = ['**Bot commands**', 'Use these in the configured command channel. Options in brackets are optional.', '']
            optional = {
                'anyone': self.occupancy_entity_id,
                'welcome': self.welcome_channel_id,
                'printer-login': self.bambu_setup_key and self.printer_login_roles,
            }
            for command in self.tree.walk_commands(guild=guild):
                if not isinstance(command, app_commands.Command):
                    continue
                if command.name in optional and not optional[command.name]:
                    continue
                options = command.extras.get('help_options')
                if options is None:
                    options = ' '.join(param.display_name if param.required else f'[{param.display_name}]'
                                       for param in command.parameters)
                usage = f'/{command.qualified_name} {options}'.rstrip()
                note = command.extras.get('help_note', '')
                lines.append(f'`{usage}` · {command.description}. {note}'.rstrip())
            await interaction.response.send_message('\n'.join(lines), allowed_mentions=discord.AllowedMentions.none())

        if self.laser_enabled:
            @self.tree.command(name='laser', description='Check whether the laser cutter appears to be in use', guild=guild,
                               extras={'help_note': 'Status is estimated.'})
            async def laser(interaction: discord.Interaction):
                if not self.interaction_authorized(interaction):
                    await self.send_channel_reply(interaction, LASER_MEMBERS_ONLY)
                    return
                status = self.laser_monitor.current() if self.laser_monitor else LaserObservation()
                await interaction.response.send_message(status.discord_message(),
                                                        ephemeral=not self.can_share_member_status(),
                                                        allowed_mentions=discord.AllowedMentions.none())

        @welcome.error
        async def welcome_error(interaction: discord.Interaction, error):
            LOG.error('Welcome command failed (%s)', type(error).__name__)
            try:
                if interaction.response.is_done():
                    await interaction.edit_original_response(content='I could not send the welcome message.',
                                                             allowed_mentions=discord.AllowedMentions.none())
                else:
                    await self.send_channel_reply(interaction, 'I could not send the welcome message.')
            except discord.HTTPException:
                LOG.warning('Could not deliver the welcome command response')

        @self.tree.error
        async def command_error(interaction: discord.Interaction, error):
            # A shared Discord application can have commands handled elsewhere.
            command = getattr(interaction, 'command', None)
            name = getattr(command, 'name', None)
            if isinstance(error, app_commands.CommandNotFound) or name == 'welcome':
                return
            if name in ('help', 'laser'):
                LOG.warning('Could not deliver /%s (%s)', name, type(error).__name__)
                return
            if name in POINTS_COMMANDS:
                await self.points_error(interaction, error)
                return
            if getattr(command, 'parent', None) is wishlist_group:
                await self.wishlist_error(interaction, error)
                return
            LOG.error('Command error (%s)', type(error).__name__)
            try:
                if not self.interaction_authorized(interaction):
                    if interaction.response.is_done():
                        await self.withdraw_response(interaction)
                    else:
                        await self.send_channel_reply(interaction, MEMBERS_ONLY)
                    return
                if interaction.response.is_done():
                    await interaction.edit_original_response(content=UNAVAILABLE, allowed_mentions=discord.AllowedMentions.none())
                else:
                    await self.send_channel_reply(interaction, UNAVAILABLE)
            except discord.HTTPException:
                LOG.warning('Could not deliver an occupancy response')

    def points_member(self, interaction, member=None):
        if interaction.guild_id != self.guild_id:
            raise PointsCommandError('Use guild points commands in the configured server.')
        if member is None:
            member = interaction.user
        if not isinstance(member, discord.Member) or member.guild.id != self.guild_id or member.bot:
            raise PointsCommandError('Choose a person in this server.')
        return member

    def check_points_admin(self, interaction):
        member = self.points_member(interaction)
        if interaction.permissions.administrator or any(role.id in self.admin_roles for role in member.roles):
            return True
        raise PointsCommandError('Only configured admins can change guild points.')

    async def change_points(self, interaction, member, amount, reason, *, remove=False):
        self.check_points_admin(interaction)
        member = self.points_member(interaction, member)
        admin_id = interaction.user.id
        if member.id == admin_id:
            raise PointsCommandError('Ask another admin to change your points.')
        if type(amount) is not int or amount < 1:
            raise PointsCommandError('Enter a positive whole number of points.')

        reason = ' '.join((reason or '').split()) or None
        await interaction.response.defer(thinking=True)
        change = -amount if remove else amount
        try:
            balance = await asyncio.to_thread(
                self.guild_points.record, self.guild_id, member.id, admin_id, interaction.id,
                change, reason, int(interaction.created_at.timestamp()),
            )
        except InsufficientPoints:
            await interaction.edit_original_response(content=f'{member.mention} has fewer than {amount:,} guild points.')
            return
        action = f'Removed **{amount:,}** points from' if remove else f'Awarded **{amount:,}** points to'
        await interaction.edit_original_response(
            content=f'{action} {member.mention}. New total: **{balance:,}**.{points_reason_suffix(reason)}',
        )

    async def points_error(self, interaction, error):
        if isinstance(error, PointsCommandError):
            message = str(error)
        elif isinstance(error, app_commands.TransformerError):
            message = 'Check the member, amount, and reason and try again.'
        else:
            LOG.error('Guild points command failed (%s)', type(getattr(error, 'original', error)).__name__)
            message = 'Guild points are unavailable right now.'
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=message)
            else:
                await interaction.response.send_message(message)
        except discord.HTTPException:
            LOG.warning('Could not deliver a guild points response')

    async def send_wishlist_result(self, interaction, message, *, private):
        if not private and self.reply_is_private(interaction):
            await self.withdraw_response(interaction, COMMAND_CHANNEL_NOTICE)
            return
        await interaction.edit_original_response(content=message, allowed_mentions=discord.AllowedMentions.none())

    async def wishlist_error(self, interaction, error):
        cause = getattr(error, 'original', error)
        if isinstance(cause, WishlistInputError):
            message = str(cause)
        elif isinstance(error, app_commands.TransformerError):
            message = 'Check the equipment name, item ID, page, price or priority and try again.'
        else:
            LOG.error('Wishlist command failed (%s)', type(cause).__name__)
            message = 'The equipment wishlist is unavailable right now.'
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=message)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            LOG.warning('Could not deliver a wishlist response')

    async def can_share_printer_code(self):
        if self.user is None:
            return False
        try:
            channel = await asyncio.wait_for(self.fetch_channel(self.command_channel_id), timeout=1.5)
        except (TimeoutError, aiohttp.ClientError, discord.DiscordException):
            return False
        return printer_channel_is_restricted(
            channel, self.guild_id, self.user.id, self.command_channel_id,
            self.printer_login_roles, self.printer_viewer_roles, self.printer_viewer_users,
        )

    def in_command_channel(self, interaction):
        return interaction.guild_id == self.guild_id and interaction.channel_id == self.command_channel_id

    def reply_is_private(self, interaction):
        return not (self.in_command_channel(interaction) and self.can_share_member_status())

    async def send_channel_reply(self, interaction, message):
        await interaction.response.send_message(message, ephemeral=self.reply_is_private(interaction))

    def can_share_member_status(self):
        guild = self.get_guild(self.guild_id)
        if not member_channel_authorized(guild, self.command_channel_id, self.allowed_categories):
            return False
        channel = guild.get_channel(self.command_channel_id)
        if guild.me is None or not isinstance(channel, discord.TextChannel):
            return False
        permissions = channel.permissions_for(guild.me)
        return permissions.view_channel and permissions.send_messages

    def interaction_authorized(self, interaction):
        role_ids = {role.id for role in getattr(interaction.user, 'roles', [])}
        if not (self.is_ready() and self.in_command_channel(interaction)
                and authorized(interaction.guild_id, role_ids, self.guild_id, self.allowed_roles)
                and member_channel_authorized(self.get_guild(self.guild_id), interaction.channel_id,
                                              self.allowed_categories, thread=getattr(interaction, 'channel', None))):
            return False
        # Discord can leave only redacted channel metadata when the bot cannot
        # view the channel. In that case deliver status privately to members.
        permissions = getattr(interaction, 'permissions', discord.Permissions.none())
        return (self.can_share_member_status() or bool(role_ids & self.private_status_roles)
                or permissions.administrator)

    async def withdraw_response(self, interaction, notice=MEMBERS_ONLY):
        # A channel may have moved or become public during a request. Remove
        # the placeholder and use only a private notice; never publish the result.
        await interaction.delete_original_response()
        await interaction.followup.send(notice, ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def setup_hook(self):
        api_base = os.environ.get('OCCUPANCY_BOT_HA_API', 'http://supervisor/core/api')
        if self.occupancy_entity_id:
            ha_token = os.environ.get('SUPERVISOR_TOKEN') or os.environ.get('OCCUPANCY_BOT_HA_TOKEN')
            if not ha_token:
                raise RuntimeError('Home Assistant API credential is not configured')
            self.http_session = aiohttp.ClientSession(headers={'Authorization': 'Bearer ' + ha_token})
            self.reader = StateReader(self.http_session, api_base, self.occupancy_entity_id)
        health = web.Application()

        async def check(_request):
            starting = time.monotonic() - self.started < 120
            guild = self.get_guild(self.guild_id)
            okay = self.is_ready() and guild is not None and not guild.unavailable
            if self.reader is not None:
                okay = (okay and member_channel_authorized(guild, self.command_channel_id, self.allowed_categories)
                        and time.monotonic() - self.last_ha_ok < 180)
            return web.Response(text='ready' if okay else 'starting' if starting else 'reconnecting', status=200 if okay or starting else 503)

        health.router.add_get('/health', check)
        if self.laser_enabled:
            self.laser_monitor = LaserMonitor(
                self.http_session, api_base, self.reader,
                camera_entity_id=self.laser_camera_entity_id,
                room_key=self.laser_room_key,
                calibration=self.laser_calibration,
            )

            async def laser_status(_request):
                status = self.laser_monitor.current()
                return web.json_response({'panel': status.panel, 'presence': status.presence,
                                          'camera_reachable': status.camera_reachable})

            health.router.add_get('/laser-status', laser_status)
        self.health_runner = web.AppRunner(health, access_log=None)
        await self.health_runner.setup()
        await web.TCPSite(self.health_runner, '0.0.0.0', 8099).start()
        if self.reader is not None:
            self.poller = asyncio.create_task(self.poll_home_assistant())
        if self.laser_monitor:
            self.laser_poller = asyncio.create_task(self.laser_monitor.run())
        if self.reader is not None:
            await self.register_occupancy_command()
            LOG.info('Registered /anyone in the configured server')
        if self.welcome_channel_id is not None:
            await self.register_welcome_command()
            LOG.info('Registered /welcome in the configured server')
        try:
            await asyncio.to_thread(self.guild_points.initialize)
        except (OSError, sqlite3.Error) as error:
            LOG.error('Could not initialize guild points storage (%s)', type(error).__name__)
        else:
            LOG.info('Guild points storage ready')
        try:
            await asyncio.to_thread(self.wishlist.initialize)
        except (OSError, sqlite3.Error) as error:
            LOG.error('Could not initialize equipment wishlist storage (%s)', type(error).__name__)
        else:
            LOG.info('Equipment wishlist storage ready')
        commands = (*POINTS_COMMANDS, 'help', 'wishlist')
        if self.laser_monitor:
            commands += ('laser',)
        for name in commands:
            try:
                await self.register_guild_command(name)
            except discord.HTTPException as error:
                LOG.error('Could not register /%s (%s)', name, type(error).__name__)
            else:
                LOG.info('Registered /%s in the configured server', name)
        if self.bambu_setup_key is not None and self.printer_login_roles:
            try:
                await self.register_guild_command('printer-login')
            except discord.HTTPException as error:
                LOG.warning('Could not register /printer-login (%s)', type(error).__name__)
            else:
                LOG.info('Registered /printer-login in the configured server')

    async def register_occupancy_command(self):
        await self.register_guild_command('anyone')

    async def register_welcome_command(self):
        await self.register_guild_command('welcome')

    async def register_guild_command(self, name):
        command = self.tree.get_command(name, guild=discord.Object(id=self.guild_id))
        if command is None or self.application_id is None:
            raise RuntimeError(f'The /{name} command or Discord application is not initialized')
        # The single-command POST preserves unrelated commands.
        await self.http.upsert_guild_command(self.application_id, self.guild_id,
                                            payload=command.to_dict(self.tree))

    async def poll_home_assistant(self):
        while not self.is_closed():
            try:
                snapshot = await self.reader.get()
                if valid_rooms(snapshot) and 'out of date' not in render(snapshot):
                    self.last_ha_ok = time.monotonic()
            except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError, TypeError):
                pass
            await asyncio.sleep(30)

    async def on_ready(self):
        LOG.info('Discord connected; command restricted to the configured server')
        guild = self.get_guild(self.guild_id)
        count = sum(member_channel_authorized(guild, channel.id, self.allowed_categories)
                    for channel in guild.channels) if guild else 0
        LOG.info('Members-only channel policy ready: %d private channels', count)
        if member_channel_authorized(guild, self.command_channel_id, self.allowed_categories):
            LOG.info('Command channel ready: %d', self.command_channel_id)
        else:
            LOG.warning('Cannot confirm the configured command channel is private in an allowed category')

    async def on_disconnect(self):
        LOG.warning('Discord disconnected; automatic reconnection will continue')

    async def on_member_join(self, member):
        if self.welcome_channel_id is None or member.guild.id != self.guild_id or member.bot:
            return
        await self.send_welcome([member])

    async def send_welcome(self, members):
        if self.welcome_channel_id is None:
            return False
        channel = members[0].guild.get_channel(self.welcome_channel_id)
        if not isinstance(channel, discord.TextChannel):
            LOG.error('Welcome channel is unavailable')
            return False
        try:
            await channel.send(
                WELCOME_TEXT.format(mention=' '.join(member.mention for member in members),
                                    reflexive='yourself' if len(members) == 1 else 'yourselves'),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=members, replied_user=False),
            )
            return True
        except discord.HTTPException as error:
            LOG.error('Could not send welcome message (%s)', type(error).__name__)
            return False

    async def close(self):
        if self.laser_poller:
            self.laser_poller.cancel()
            await asyncio.gather(self.laser_poller, return_exceptions=True)
        if self.poller:
            self.poller.cancel()
            await asyncio.gather(self.poller, return_exceptions=True)
        if self.health_runner:
            await self.health_runner.cleanup()
        if self.http_session:
            if self.reader._task and not self.reader._task.done():
                self.reader._task.cancel()
                await asyncio.gather(self.reader._task, return_exceptions=True)
            await self.http_session.close()
        await super().close()


def load_configuration():
    path = Path(os.environ.get('OCCUPANCY_BOT_OPTIONS_FILE', '/data/options.json'))
    configuration = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(configuration, dict):
        raise ValueError('App options must be a JSON object.')
    token = configuration.get('discord_token')
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError('Enter the Discord bot token in the app configuration')
    return configuration


async def main():
    configuration = load_configuration()
    async with OccupancyBot(configuration) as client:
        await client.start(configuration['discord_token'].strip(), reconnect=True)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logging.getLogger('discord.http').setLevel(logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as error:
        # Do not log exception messages, HTTP request URLs, or credentials.
        LOG.error('Bot stopped (%s). Check app credentials and connectivity.', type(error).__name__)
        raise SystemExit(1) from None
