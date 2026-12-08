from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
import discord
from bot import POINTS_COMMANDS, OccupancyBot, PointsCommandError
from guild_points import GuildPoints


GUILD_ID = 100
ADMIN_ROLE_IDS = (103, 104)


class StoreTests(unittest.TestCase):
    def test_concurrent_updates_and_duplicates_survive_reopening(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'points.sqlite3'
            store = GuildPoints(path)
            store.initialize()

            def award(interaction_id):
                return store.record(1, 10, 20, interaction_id, 5, 'Cleaned the shop', interaction_id)

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(award, [1, 2, 3, 4, 4, 4]))

            reopened = GuildPoints(path)
            reopened.initialize()
            self.assertEqual(reopened.balance(1, 10), 20)
            self.assertEqual(len(reopened.history(1, 10)), 4)
            self.assertEqual(reopened.balance(2, 10), 0)
            self.assertEqual(reopened.leaderboard(2), [])

    def test_store_refuses_self_adjustments(self):
        with TemporaryDirectory() as folder:
            store = GuildPoints(Path(folder) / 'points.sqlite3')
            store.initialize()
            store.record(1, 10, 20, 1, 5, None, 1)
            for change in (5, -5):
                with self.assertRaisesRegex(ValueError, 'another administrator'):
                    store.record(1, 10, 10, 2, change, None, 2)
            self.assertEqual(store.balance(1, 10), 5)


class PointsCommandsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.client = OccupancyBot({
            'guild_id': str(GUILD_ID),
            'command_channel_id': '200',
            'admin_role_ids': [str(role) for role in ADMIN_ROLE_IDS],
        }, points_path=Path(folder) / 'points.sqlite3')
        await self.enterAsyncContext(self.client)
        self.client.guild_points.initialize()
        permissions = {GUILD_ID: 0, 101: 32, 102: 8, **dict.fromkeys(ADMIN_ROLE_IDS, 32)}
        self.guild = discord.Guild(state=self.client._connection, data={
            'id': str(GUILD_ID), 'name': 'Test server', 'owner_id': '999', 'roles': [
                {'id': str(role), 'name': str(role), 'permissions': str(bits)} for role, bits in permissions.items()
            ],
        })
        self.admin = self.member(10, [102])
        self.you = self.member(20)
        self.other = self.member(21)
        self.next_interaction = 200

    def member(self, member_id, roles=(), *, bot=False, nick=None):
        return discord.Member(state=self.client._connection, guild=self.guild, data={
            'user': {'id': str(member_id), 'username': str(member_id), 'discriminator': '0', 'avatar': None, 'bot': bot},
            'roles': [str(role) for role in roles], 'flags': 0, 'nick': nick,
        })

    async def invoke(self, name, user, *args, guild_id=GUILD_ID, permissions=None):
        command = self.client.tree.get_command(name, guild=discord.Object(id=GUILD_ID))
        options = SimpleNamespace(**dict(zip(('member', 'amount', 'reason'), args)))
        self.next_interaction += 1
        interaction = SimpleNamespace(
            id=self.next_interaction << 22, command=command, user=user, guild_id=guild_id, channel_id=999,
            created_at=datetime.now(timezone.utc), namespace=options,
            permissions=user.guild_permissions if permissions is None else permissions,
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            edit_original_response=AsyncMock(),
        )
        try:
            await command._invoke_with_namespace(interaction, options)
        except PointsCommandError as error:
            await self.client.tree.on_error(interaction, error)
            if interaction.response.send_message.await_count:
                reply_args, reply_kwargs = interaction.response.send_message.await_args
                self.assertEqual(reply_kwargs, {})  # Permission failures are also public.
                interaction.response.defer.assert_not_awaited()
                return reply_args[0]
        interaction.response.defer.assert_awaited_once_with(thinking=True)
        reply = interaction.edit_original_response.await_args.kwargs
        if name == 'leaderboard':
            self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        return reply['content']

    async def test_members_even_with_manage_guild_cannot_change_points(self):
        manager = self.member(30, [101])
        for user in (self.you, manager):
            for target in (user, self.other):
                for command in ('award-points', 'remove-points'):
                    self.assertEqual(await self.invoke(command, user, target, 5),
                                     'Only configured admins can change guild points.')
        self.assertEqual(self.client.guild_points.leaderboard(GUILD_ID), [])

    async def test_admins_cannot_change_their_own_points(self):
        role_admin = self.member(30, [ADMIN_ROLE_IDS[0]])
        await self.invoke('award-points', self.admin, role_admin, 25, 'Helped at the open house')
        await self.invoke('award-points', role_admin, self.admin, 10, 'Set up the event')
        history = self.client.guild_points.history(GUILD_ID, role_admin.id)

        for admin in (self.admin, role_admin):
            for command in ('award-points', 'remove-points'):
                self.assertEqual(await self.invoke(command, admin, admin, 5),
                                 'Ask another admin to change your points.')

        self.assertEqual(self.client.guild_points.history(GUILD_ID, role_admin.id), history)
        self.assertIn('has **25**', await self.invoke('points', role_admin))
        self.assertIn('has **10**', await self.invoke('points', self.admin))

    async def test_a_cached_admin_permission_does_not_override_discords_interaction_permissions(self):
        denial = await self.invoke('award-points', self.admin, self.you, 5, permissions=discord.Permissions.none())
        self.assertEqual(denial, 'Only configured admins can change guild points.')
        self.assertEqual(self.client.guild_points.balance(GUILD_ID, self.you.id), 0)

    async def test_admins_receive_public_awards_and_correction_replies_in_any_server_channel(self):
        for index, role in enumerate(ADMIN_ROLE_IDS):
            role_admin = self.member(30 + index, [role])
            self.assertIn('Awarded **10**', await self.invoke('award-points', role_admin, self.you, 10, 'Open house'))
        self.assertIn('Removed **5**', await self.invoke('remove-points', self.admin, self.you, 5, 'Correction'))
        self.assertIn('fewer than 16', await self.invoke('remove-points', self.admin, self.you, 16))
        self.assertIn('has **15**', await self.invoke('points', self.you))
        self.assertIn('has **15**', await self.invoke('points', self.other, self.you))
        history = await self.invoke('points-history', self.other, self.you)
        self.assertIn('**-5** · Correction', history)
        self.assertEqual(history.count('**+10** · Open house'), 2)

    async def test_invalid_targets_and_amounts_are_denied(self):
        self.assertIn('Choose a person', await self.invoke('award-points', self.admin, self.member(22, bot=True), 15))
        self.assertIn('positive whole number', await self.invoke('remove-points', self.admin, self.you, -2))
        self.assertIn('positive whole number', await self.invoke('remove-points', self.admin, self.you, True))
        self.assertEqual(await self.invoke('award-points', self.admin, self.you, 15, guild_id=2),
                         'Use guild points commands in the configured server.')
        self.assertEqual(await self.invoke('leaderboard', self.you, guild_id=None),
                         'Use guild points commands in the configured server.')
        self.assertEqual(self.client.guild_points.leaderboard(GUILD_ID), [])

    async def test_leaderboard_is_public_and_shows_names_without_mentions(self):
        self.assertIn('No one', await self.invoke('leaderboard', self.you))
        self.you.nick = 'Avery'
        self.other.nick = '@everyone **Morgan**'
        third = self.member(22, nick='Harper')
        for member in (self.you, self.other, third):
            self.guild._add_member(member)
        await self.invoke('award-points', self.admin, self.other, 10)
        await self.invoke('award-points', self.admin, self.you, 10)
        await self.invoke('award-points', self.admin, third, 5)
        leaderboard = await self.invoke('leaderboard', self.you)
        self.assertEqual(leaderboard.splitlines()[1:], [
            '**1.** Avery · **10**',
            '**1.** @\u200beveryone \\*\\*Morgan\\*\\* · **10**',
            '**3.** Harper · **5**',
        ])

    def test_command_definitions_keep_registration_guild_only(self):
        self.assertEqual(self.client.tree.get_commands(), [])
        for name in POINTS_COMMANDS:
            command = self.client.tree.get_command(name, guild=discord.Object(id=GUILD_ID))
            payload = command.to_dict(self.client.tree)
            self.assertIsNone(payload['default_member_permissions'])
            self.assertEqual(bool(command.checks), name in ('award-points', 'remove-points'))
