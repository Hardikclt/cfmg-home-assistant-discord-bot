import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/cfmg_occupancy'))
import discord
from bot import OccupancyBot, WELCOME_TEXT


COMMAND_CHANNEL_ID = 20
WELCOME_CHANNEL_ID = 21
ADMIN_ROLE_IDS = (30, 31)


class WelcomeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = OccupancyBot({'guild_id': '1', 'command_channel_id': str(COMMAND_CHANNEL_ID),
                                    'welcome_channel_id': str(WELCOME_CHANNEL_ID),
                                    'admin_role_ids': [str(role) for role in ADMIN_ROLE_IDS]})
        await self.client.__aenter__()
        self.guild = discord.Guild(state=self.client._connection, data={
            'id': '1', 'name': 'Test guild', 'owner_id': '99', 'roles': [],
            'channels': [{'id': str(WELCOME_CHANNEL_ID), 'name': 'welcome',
                          'type': 0, 'position': 0, 'permission_overwrites': []}]})
        self.member = SimpleNamespace(id=123, bot=False, guild=self.guild, mention='<@123>')

    async def asyncTearDown(self):
        await self.client.__aexit__(None, None, None)

    async def test_new_human_gets_a_single_mention_in_welcome_channel(self):
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            await self.client.on_member_join(self.member)
        send.assert_awaited_once()
        self.assertIn('Welcome <@123>!', send.call_args.args[0])
        self.assertIn('about yourself.', send.call_args.args[0])
        self.assertEqual(send.call_args.kwargs['allowed_mentions'].to_dict(),
                         {'parse': [], 'users': [123]})

    async def test_bots_other_servers_and_missing_channel_do_not_send(self):
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            self.member.bot = True
            await self.client.on_member_join(self.member)
            self.member.bot = False
            self.member.guild = SimpleNamespace(id=2)
            await self.client.on_member_join(self.member)
            self.member.guild = self.guild
            self.guild._channels.clear()
            await self.client.on_member_join(self.member)
        send.assert_not_awaited()

    def interaction(self, guild_id=1, administrator=True, roles=(), *, channel_id=COMMAND_CHANNEL_ID):
        return SimpleNamespace(guild_id=guild_id, channel_id=channel_id,
                               permissions=discord.Permissions(administrator=administrator),
                               user=SimpleNamespace(roles=[discord.Object(id=role) for role in roles]),
                               response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                               edit_original_response=AsyncMock())

    def test_generic_reply_visibility_requires_the_approved_channel_and_bot_access(self):
        with patch.object(self.client, 'can_share_member_status', return_value=True) as can_share:
            self.assertFalse(self.client.reply_is_private(self.interaction()))
            self.assertTrue(self.client.reply_is_private(self.interaction(channel_id=WELCOME_CHANNEL_ID)))
            self.assertTrue(self.client.reply_is_private(self.interaction(guild_id=2)))
            can_share.return_value = False
            self.assertTrue(self.client.reply_is_private(self.interaction()))

    async def test_command_posts_same_message_and_confirms_privately(self):
        interaction = self.interaction()
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            await command.callback(interaction, self.member)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(send.await_args.args[0], WELCOME_TEXT.format(mention=self.member.mention, reflexive='yourself'))
        self.assertEqual(send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': [], 'users': [123]})
        self.assertEqual(interaction.edit_original_response.await_args.kwargs['content'], 'Welcome sent.')

    async def test_command_acknowledges_in_the_channel_when_sharing_is_available(self):
        interaction = self.interaction()
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with (patch.object(self.client, 'can_share_member_status', return_value=True),
              patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send):
            await command.callback(interaction, self.member)
        send.assert_awaited_once()
        interaction.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
        self.assertEqual(interaction.edit_original_response.await_args.kwargs['content'], 'Welcome sent.')

    async def test_command_rejects_bots_and_wrong_guild(self):
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            interaction = self.interaction(guild_id=2)
            await command.callback(interaction, self.member)
            interaction.response.send_message.assert_awaited_once()
            self.member.bot = True
            interaction = self.interaction()
            await command.callback(interaction, self.member)
            interaction.response.send_message.assert_awaited_once()
        send.assert_not_awaited()

    async def test_multiple_members_use_plural_and_duplicate_is_not_tagged_twice(self):
        other = SimpleNamespace(id=456, bot=False, guild=self.guild, mention='<@456>')
        interaction = self.interaction()
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            await command.callback(interaction, self.member, member_2=other, member_3=self.member)
        self.assertIn('Welcome <@123> <@456>!', send.await_args.args[0])
        self.assertIn('about yourselves.', send.await_args.args[0])
        self.assertEqual(send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': [], 'users': [123, 456]})

    async def test_duplicate_member_alone_uses_singular(self):
        interaction = self.interaction()
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            await command.callback(interaction, self.member, member_2=self.member)
        self.assertIn('about yourself.', send.await_args.args[0])

    async def test_additional_bot_is_rejected(self):
        bot_member = SimpleNamespace(id=456, bot=True, guild=self.guild, mention='<@456>')
        interaction = self.interaction()
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            await command.callback(interaction, self.member, member_2=bot_member)
        send.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()

    async def test_command_reports_missing_channel(self):
        self.guild._channels.clear()
        interaction = self.interaction()
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with self.assertLogs('occupancy_bot', level='ERROR'):
            await command.callback(interaction, self.member)
        self.assertIn('could not send', interaction.edit_original_response.await_args.kwargs['content'])

    async def test_error_before_acknowledgment_shares_only_a_generic_notice(self):
        interaction = self.interaction()
        interaction.response.is_done = lambda: False
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with (patch.object(self.client, 'can_share_member_status', return_value=True),
              self.assertLogs('occupancy_bot', level='ERROR') as logged):
            await command.on_error(interaction, RuntimeError('internal test details'))
        interaction.response.send_message.assert_awaited_once_with(
            'I could not send the welcome message.', ephemeral=False)
        self.assertNotIn('internal test details', '\n'.join(logged.output))

    async def test_non_administrator_cannot_send_even_if_command_is_visible(self):
        interaction = self.interaction(administrator=False)
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
            await command.callback(interaction, self.member)
        send.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once_with(
            'Only configured admins can use /welcome.', ephemeral=True)

    async def test_generic_denial_is_shared_in_the_approved_channel(self):
        interaction = self.interaction(administrator=False)
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        with (patch.object(self.client, 'can_share_member_status', return_value=True),
              patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send):
            await command.callback(interaction, self.member)
        send.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once_with(
            'Only configured admins can use /welcome.', ephemeral=False)

    async def test_each_admin_role_can_welcome_without_administrator_permission(self):
        command = self.client.tree.get_command('welcome', guild=discord.Object(id=1))
        for role in ADMIN_ROLE_IDS:
            interaction = self.interaction(administrator=False, roles=[role])
            with patch.object(discord.TextChannel, 'send', new_callable=AsyncMock) as send:
                await command.callback(interaction, self.member)
            send.assert_awaited_once()
            self.assertEqual(interaction.edit_original_response.await_args.kwargs['content'], 'Welcome sent.')


if __name__ == '__main__':
    unittest.main()
