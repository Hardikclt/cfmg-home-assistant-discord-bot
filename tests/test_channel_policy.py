import asyncio
import copy
from datetime import datetime, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/cfmg_occupancy'))
import discord
from bot import COMMAND_CHANNEL_NOTICE, MEMBERS_ONLY, OccupancyBot, member_channel_authorized


TEST_GUILD_ID = 1
TEST_LOGIN_ROLE_ID = 40


def channel_data(ident, category=10, *, private=True, kind=0):
    return {'id': str(ident), 'name': 'test-channel', 'type': kind, 'position': 0, 'parent_id': str(category),
            'permission_overwrites': ([{'id': '1', 'type': 0, 'allow': '0', 'deny': '1024'}] if private else [])}


def make_guild(client, *, administrator=False):
    return discord.Guild(state=client._connection, data={
        'id': '1', 'name': 'Test guild', 'owner_id': '99',
        'roles': [{'id': '1', 'name': '@everyone', 'permissions': str(1024 | (8 if administrator else 0))}],
        'channels': [{'id': '10', 'name': 'Private category', 'type': 4, 'position': 0, 'permission_overwrites': []},
                     {'id': '11', 'name': 'Other private area', 'type': 4, 'position': 1, 'permission_overwrites': []},
                     channel_data(20), channel_data(21, private=False), channel_data(22, category=11)]})


def make_thread(guild, ident=30, parent=20):
    return discord.Thread(guild=guild, state=guild._state, data={
        'id': str(ident), 'parent_id': str(parent), 'owner_id': '99', 'name': 'test thread',
        'type': 11, 'message_count': 0, 'member_count': 0,
        'thread_metadata': {'archived': False, 'auto_archive_duration': 1440,
                            'archive_timestamp': '2026-10-25T12:00:00+00:00', 'locked': False}})


def fresh_payload():
    now = datetime.now(timezone.utc).isoformat()
    return {'state': 'detected', 'attributes': {'schema_version': 1, 'updated_at': now,
            'rooms': {'work_room': {'name': 'Work Room', 'active': True, 'complete': True,
                                    'configured_sources': 1, 'available_sources': 1,
                                    'last_detected_at': now, 'active_detected_at': now}}}}


class ChannelFixture:
    async def asyncSetUp(self):
        self.client = OccupancyBot({'guild_id': '1', 'command_channel_id': '20', 'allowed_category_ids': ['10'],
                                    'printer_login_role_ids': [str(TEST_LOGIN_ROLE_ID)]})
        await self.client.__aenter__()
        self.guild = make_guild(self.client)

    async def asyncTearDown(self):
        await self.client.__aexit__(None, None, None)


class ChannelPolicyTests(ChannelFixture, unittest.IsolatedAsyncioTestCase):
    def test_private_channel_in_approved_category(self):
        self.assertTrue(member_channel_authorized(self.guild, 20, {10}))

    def test_public_channel_inside_members_category_is_denied(self):
        self.assertFalse(member_channel_authorized(self.guild, 21, {10}))

    def test_private_channel_in_another_category_is_denied(self):
        self.assertFalse(member_channel_authorized(self.guild, 22, {10}))

    def test_missing_metadata_or_configuration_fails_closed(self):
        for guild, channel, categories in [(None, 20, {10}), (self.guild, 999, {10}),
                                           (self.guild, 20, set()), (self.guild, 10, {10})]:
            self.assertFalse(member_channel_authorized(guild, channel, categories))
        self.guild._channels.pop(10)
        self.assertFalse(member_channel_authorized(self.guild, 20, {10}))

    def test_unavailable_guild_fails_closed(self):
        self.guild.unavailable = True
        self.assertFalse(member_channel_authorized(self.guild, 20, {10}))

    def test_everyone_administrator_means_channel_is_public(self):
        guild = make_guild(self.client, administrator=True)
        self.assertFalse(member_channel_authorized(guild, 20, {10}))

    def test_live_move_and_permission_change_revoke_access(self):
        self.guild._channels[20] = discord.TextChannel(guild=self.guild, state=self.guild._state,
                                                     data=channel_data(20, category=11))
        self.assertFalse(member_channel_authorized(self.guild, 20, {10}))
        self.guild._channels[20] = discord.TextChannel(guild=self.guild, state=self.guild._state,
                                                     data=channel_data(20, private=False))
        self.assertFalse(member_channel_authorized(self.guild, 20, {10}))

    def test_threads_inherit_current_parent_privacy(self):
        private = make_thread(self.guild)
        public = make_thread(self.guild, ident=31, parent=21)
        self.guild._threads[30] = private
        self.guild._threads[31] = public
        self.assertTrue(member_channel_authorized(self.guild, 30, {10}))
        self.assertFalse(member_channel_authorized(self.guild, 31, {10}))
        self.guild._channels.pop(20)
        self.assertFalse(member_channel_authorized(self.guild, 30, {10}))

    def test_uncached_interaction_thread_still_requires_matching_guild_and_id(self):
        thread = make_thread(self.guild)
        self.assertTrue(member_channel_authorized(self.guild, 30, {10}, thread=thread))
        self.assertFalse(member_channel_authorized(self.guild, 31, {10}, thread=thread))
        wrong = copy.copy(self.guild)
        wrong.id = 2
        self.assertFalse(member_channel_authorized(wrong, 30, {10}, thread=thread))


class CommandChannelTests(ChannelFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client._connection._guilds[1] = self.guild
        self.client.is_ready = lambda: True
        self.client.can_share_member_status = Mock(return_value=True)
        self.client.reader = SimpleNamespace(get=AsyncMock(return_value=fresh_payload()))
        self.command = self.client.tree.get_command('anyone', guild=discord.Object(id=1))
        self.interaction = SimpleNamespace(
            guild_id=1, channel_id=20, user=SimpleNamespace(roles=[]), channel=self.guild.get_channel(20),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            edit_original_response=AsyncMock(), delete_original_response=AsyncMock(),
            followup=SimpleNamespace(send=AsyncMock()))

    async def autocomplete(self):
        return await self.command._params['room'].autocomplete(self.interaction, '')

    def make_public(self):
        self.guild._channels[20] = discord.TextChannel(guild=self.guild, state=self.guild._state,
                                                     data=channel_data(20, private=False))

    async def test_allowed_command_remains_public(self):
        await self.command.callback(self.interaction)
        self.interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        self.assertEqual(self.interaction.edit_original_response.await_args.kwargs['content'], 'Yes, someone is there.')
        self.assertEqual(self.client.in_flight, 0)

    async def test_busy_notice_is_shared_only_when_bot_can_share_in_the_approved_channel(self):
        self.client.in_flight = 20
        self.interaction.user.roles = [discord.Object(id=TEST_LOGIN_ROLE_ID)]
        for can_share in (True, False):
            with self.subTest(can_share=can_share):
                self.client.can_share_member_status.return_value = can_share
                self.interaction.response.send_message.reset_mock()
                await self.command.callback(self.interaction)
                self.interaction.response.send_message.assert_awaited_once_with(
                    'Occupancy checks are busy. Please try again in a moment.', ephemeral=not can_share)
        self.client.reader.get.assert_not_awaited()

    async def test_public_command_denies_without_fetching_ha_or_publishing(self):
        self.interaction.channel_id = 21
        await self.command.callback(self.interaction)
        self.client.reader.get.assert_not_awaited()
        self.interaction.response.send_message.assert_awaited_once_with(MEMBERS_ONLY, ephemeral=True)
        self.interaction.edit_original_response.assert_not_awaited()
        self.assertEqual(await self.autocomplete(), [])
        self.client.reader.get.assert_not_awaited()

    async def test_nonmembers_cannot_read_status_when_bot_cannot_view_the_channel(self):
        self.client.can_share_member_status.return_value = False
        await self.command.callback(self.interaction)
        self.interaction.response.send_message.assert_awaited_once_with(MEMBERS_ONLY, ephemeral=True)
        self.client.reader.get.assert_not_awaited()

    async def test_members_can_read_status_privately_when_bot_cannot_view_the_channel(self):
        self.client.can_share_member_status.return_value = False
        self.interaction.user.roles = [discord.Object(id=TEST_LOGIN_ROLE_ID)]
        await self.command.callback(self.interaction)
        self.interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.assertEqual(self.interaction.edit_original_response.await_args.kwargs['content'], 'Yes, someone is there.')

    async def test_losing_bot_visibility_during_a_public_response_withdraws_it(self):
        self.interaction.user.roles = [discord.Object(id=TEST_LOGIN_ROLE_ID)]

        async def read():
            self.client.can_share_member_status.return_value = False
            return fresh_payload()

        self.client.reader.get.side_effect = read
        await self.command.callback(self.interaction)
        self.interaction.delete_original_response.assert_awaited_once()
        self.interaction.edit_original_response.assert_not_awaited()

    async def test_dm_wrong_guild_and_disconnected_requests_are_denied(self):
        for guild in [None, 2]:
            self.interaction.guild_id = guild
            await self.command.callback(self.interaction)
        self.interaction.guild_id = 1
        self.client.is_ready = lambda: False
        await self.command.callback(self.interaction)
        self.client.reader.get.assert_not_awaited()
        self.interaction.edit_original_response.assert_not_awaited()

    async def test_privacy_change_during_defer_prevents_ha_read(self):
        self.interaction.response.defer.side_effect = lambda **kwargs: self.make_public()
        await self.command.callback(self.interaction)
        self.client.reader.get.assert_not_awaited()
        self.interaction.delete_original_response.assert_awaited_once()
        self.interaction.edit_original_response.assert_not_awaited()

    async def test_privacy_change_during_read_withdraws_result(self):
        async def read():
            self.make_public()
            return fresh_payload()
        self.client.reader.get.side_effect = read
        await self.command.callback(self.interaction)
        self.interaction.delete_original_response.assert_awaited_once()
        self.interaction.edit_original_response.assert_not_awaited()
        self.assertTrue(self.interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertEqual(self.client.in_flight, 0)

    async def test_autocomplete_does_not_leak_after_permission_change(self):
        async def read():
            self.make_public()
            return fresh_payload()
        self.client.reader.get.side_effect = read
        self.assertEqual(await self.autocomplete(), [])

    async def test_error_handler_in_public_channel_uses_private_notice(self):
        self.interaction.channel_id = 21
        with self.assertLogs('occupancy_bot', level='ERROR'):
            await self.client.tree.on_error(self.interaction, RuntimeError('test'))
        self.interaction.response.send_message.assert_awaited_once_with(MEMBERS_ONLY, ephemeral=True)
        self.interaction.edit_original_response.assert_not_awaited()


class AllCommandsChannelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = OccupancyBot({'guild_id': str(TEST_GUILD_ID), 'command_channel_id': '20'})
        await self.enterAsyncContext(self.client)
        self.guild = discord.Object(id=TEST_GUILD_ID)

    def interaction(self, name, *, channel_id=20, guild_id=TEST_GUILD_ID,
                    interaction_type=discord.InteractionType.application_command):
        return SimpleNamespace(
            data={'name': name, 'type': 1, 'guild_id': str(TEST_GUILD_ID)},
            type=interaction_type, channel_id=channel_id, guild_id=guild_id,
            _state=self.client._connection, guild=None, command_failed=False,
            response=SimpleNamespace(send_message=AsyncMock(), autocomplete=AsyncMock()),
        )

    async def test_all_commands_are_blocked_before_dispatch_outside_the_exact_channel(self):
        registered = self.client.tree.get_commands(guild=self.guild)
        self.assertTrue(registered)
        with patch.object(self.client.tree, '_get_app_command_options') as dispatch:
            for command in registered:
                for context in ({'channel_id': 21}, {'channel_id': 30}, {'guild_id': None}, {'guild_id': 2}):
                    with self.subTest(command=command.name, context=context):
                        interaction = self.interaction(command.name, **context)
                        await self.client.tree._call(interaction)
                        self.assertTrue(interaction.command_failed)
                        interaction.response.send_message.assert_awaited_once_with(COMMAND_CHANNEL_NOTICE, ephemeral=True)
            dispatch.assert_not_called()

    async def test_blocked_room_autocomplete_yields_no_results(self):
        interaction = self.interaction('anyone', channel_id=30, interaction_type=discord.InteractionType.autocomplete)
        with patch.object(self.client.tree, '_get_app_command_options') as dispatch:
            await self.client.tree._call(interaction)
            dispatch.assert_not_called()
        interaction.response.autocomplete.assert_awaited_once_with([])
        interaction.response.send_message.assert_not_awaited()

    async def test_help_dispatches_in_the_command_channel(self):
        interaction = self.interaction('help')
        await self.client.tree._call(interaction)
        self.assertFalse(interaction.command_failed)
        help_text = interaction.response.send_message.await_args.args[0]
        self.assertIn('**Bot commands**', help_text)
        self.assertIn('/wishlist add item [price] [priority]', help_text)
        self.assertIn('/wishlist priority item_id [priority]', help_text)
        self.assertLessEqual(len(help_text), 2000)

    async def test_unrelated_commands_are_left_to_their_own_handlers(self):
        interaction = self.interaction('unrelated-command', channel_id=21)
        self.assertTrue(await self.client.tree.interaction_check(interaction))
        interaction.response.send_message.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
