import base64
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/cfmg_occupancy'))
import discord
from bot import OccupancyBot, printer_channel_is_restricted
from printer_login import code_at, decode_setup_key


RFC_SECRET = b'12345678901234567890'
TEST_COMMAND_CHANNEL_ID = 49
BOT_ID = 50
BOT_ROLE_ID = 51
OTHER_ROLE_ID = 52
OTHER_MEMBER_ID = 53
PRINTER_LOGIN_ROLE_ID = 57
APPROVED_MENTOR_ROLE_ID = 58
APPROVED_DIRECT_MEMBER_ID = 59
VIEW_CHANNEL = discord.Permissions(view_channel=True).value


def view_overwrite(target_id, *, allow, target_type=0):
    return {
        'id': str(target_id),
        'type': target_type,
        'allow': str(VIEW_CHANNEL if allow else 0),
        'deny': str(0 if allow else VIEW_CHANNEL),
    }


def approved_reader_overwrites():
    return (
        view_overwrite(APPROVED_MENTOR_ROLE_ID, allow=True),
        view_overwrite(APPROVED_DIRECT_MEMBER_ID, allow=True, target_type=1),
    )


def make_printer_channel(client, *, guild_id=1, channel_id=TEST_COMMAND_CHANNEL_ID,
                         deny_everyone=True, allow_members=True, administrator=False,
                         extra_overwrites=()):
    client._connection.user = SimpleNamespace(id=BOT_ID)
    default_permissions = discord.Permissions(view_channel=True, administrator=administrator)
    guild = discord.Guild(state=client._connection, data={
        'id': str(guild_id),
        'name': 'Test guild',
        'owner_id': '99',
        'roles': [
            {'id': str(guild_id), 'name': '@everyone', 'permissions': str(default_permissions.value)},
            {'id': str(PRINTER_LOGIN_ROLE_ID), 'name': 'Member', 'permissions': '0'},
            {'id': str(BOT_ROLE_ID), 'name': 'Test bot role', 'permissions': '0',
             'tags': {'bot_id': str(BOT_ID)}},
            {'id': str(OTHER_ROLE_ID), 'name': 'Other role', 'permissions': '0'},
            {'id': str(APPROVED_MENTOR_ROLE_ID), 'name': 'Approved reader', 'permissions': '0'},
        ],
        'members': [
            {'user': {'id': str(OTHER_MEMBER_ID), 'username': 'other_member',
                      'avatar': None, 'discriminator': '0'},
             'roles': [], 'flags': 0},
            {'user': {'id': str(APPROVED_DIRECT_MEMBER_ID), 'username': 'approved_member',
                      'avatar': None, 'discriminator': '0'},
             'roles': [], 'flags': 0},
        ],
    })
    overwrites = []
    if deny_everyone:
        overwrites.append(view_overwrite(guild_id, allow=False))
    if allow_members:
        overwrites.append(view_overwrite(PRINTER_LOGIN_ROLE_ID, allow=True))
    overwrites.extend(extra_overwrites)
    return discord.TextChannel(guild=guild, state=client._connection, data={
        'id': str(channel_id), 'name': 'test-command-channel', 'type': 0, 'position': 0,
        'permission_overwrites': overwrites,
    })


class PrinterLoginTests(unittest.TestCase):
    def test_rfc6238_sha1_vectors_truncated_to_six_digits(self):
        vectors = {
            59: '287082',
            1_111_111_109: '081804',
            1_111_111_111: '050471',
            1_234_567_890: '005924',
            2_000_000_000: '279037',
            20_000_000_000: '353130',
        }
        for timestamp, expected in vectors.items():
            with self.subTest(timestamp=timestamp):
                code, _ = code_at(RFC_SECRET, timestamp)
                self.assertEqual(code, expected)

    def test_code_and_expiry_change_at_period_boundary(self):
        next_code, expiry = code_at(RFC_SECRET, 60.0)
        self.assertEqual(code_at(RFC_SECRET, 59.999), ('287082', 60))
        self.assertNotEqual(next_code, '287082')
        self.assertEqual(expiry, 90)
        self.assertEqual(code_at(RFC_SECRET, 89.999), (next_code, 90))

    def test_setup_key_accepts_case_spaces_and_optional_padding(self):
        secret = RFC_SECRET[:-1]
        padded = base64.b32encode(secret).decode('ascii')
        unpadded = padded.rstrip('=').lower()
        spaced = ' \n'.join(unpadded[offset:offset + 4] for offset in range(0, len(unpadded), 4))
        self.assertEqual(decode_setup_key(padded), secret)
        self.assertEqual(decode_setup_key(spaced), secret)

    def test_invalid_setup_keys_are_rejected_without_disclosing_value(self):
        for invalid in ('', ' ', 'example-key', 'ABC=', 'ABC0', 'ß23', None):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, '^The authenticator setup key must be valid Base32$'):
                    decode_setup_key(invalid)


class PrinterChannelPermissionTests(unittest.TestCase):
    def setUp(self):
        self.bot = OccupancyBot({'guild_id': '1', 'command_channel_id': str(TEST_COMMAND_CHANNEL_ID)})

    def can_share(self, channel):
        return printer_channel_is_restricted(
            channel, 1, BOT_ID, TEST_COMMAND_CHANNEL_ID,
            {PRINTER_LOGIN_ROLE_ID}, {APPROVED_MENTOR_ROLE_ID}, {APPROVED_DIRECT_MEMBER_ID},
        )

    def test_member_only_channel_and_bots_exact_grants_are_allowed(self):
        channel = make_printer_channel(self.bot, extra_overwrites=(
            view_overwrite(BOT_ROLE_ID, allow=True),
            view_overwrite(BOT_ID, allow=True, target_type=1),
            view_overwrite(OTHER_ROLE_ID, allow=False),
        ))
        self.assertTrue(self.can_share(channel))

    def test_exact_approved_mentor_role_and_direct_member_grants_are_allowed(self):
        channel = make_printer_channel(self.bot, extra_overwrites=approved_reader_overwrites())
        self.assertTrue(self.can_share(channel))

    def test_missing_everyone_denial_or_member_grant_is_refused(self):
        for stale_permissions in ({'deny_everyone': False}, {'allow_members': False}):
            with self.subTest(stale_permissions=stale_permissions):
                channel = make_printer_channel(self.bot, **stale_permissions)
                self.assertFalse(self.can_share(channel))

    def test_extra_view_grants_are_refused_even_with_uncached_targets(self):
        for target, target_type, expected_class in (
            (OTHER_ROLE_ID, 0, discord.Role),
            (OTHER_MEMBER_ID, 1, discord.Member),
            (54, 0, discord.Object),
            (55, 1, discord.Object),
        ):
            with self.subTest(target=target):
                channel = make_printer_channel(self.bot, extra_overwrites=(
                    *approved_reader_overwrites(),
                    view_overwrite(target, allow=True, target_type=target_type),
                ))
                overwrite_target = next(item for item in channel.overwrites if item.id == target)
                self.assertIsInstance(overwrite_target, expected_class)
                self.assertFalse(self.can_share(channel))

    def test_wrong_channel_wrong_guild_and_administrator_everyone_are_refused(self):
        for invalid_context in ({'channel_id': 2}, {'guild_id': 2}, {'administrator': True}):
            with self.subTest(invalid_context=invalid_context):
                channel = make_printer_channel(self.bot, **invalid_context)
                self.assertFalse(self.can_share(channel))


class PrinterLoginCommandTests(unittest.IsolatedAsyncioTestCase):
    async def make_bot(self, **options):
        configuration = {
            'guild_id': '1',
            'command_channel_id': str(TEST_COMMAND_CHANNEL_ID),
            'printer_login_role_ids': [str(PRINTER_LOGIN_ROLE_ID)],
            'printer_login_viewer_role_ids': [str(APPROVED_MENTOR_ROLE_ID)],
            'printer_login_user_ids': [str(APPROVED_DIRECT_MEMBER_ID)],
            'bambu_login_enabled': True,
            'bambu_totp_setup_key': base64.b32encode(RFC_SECRET).decode('ascii'),
        }
        configuration.update(options)
        bot = await self.enterAsyncContext(OccupancyBot(configuration))
        return bot

    async def command(self, **options):
        bot = await self.make_bot(**options)
        return bot.tree.get_command('printer-login', guild=discord.Object(id=1))

    def interaction(self, *, guild_id=1, channel_id=TEST_COMMAND_CHANNEL_ID, user_id=56,
                    roles=(PRINTER_LOGIN_ROLE_ID,)):
        return SimpleNamespace(
            guild_id=guild_id,
            channel_id=channel_id,
            user=SimpleNamespace(id=user_id, roles=[discord.Object(id=role) for role in roles]),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

    async def test_code_without_verified_channel_permissions_is_visible_to_requester_only(self):
        command = await self.command()
        interaction = self.interaction()
        with patch('bot.time.time', return_value=40.0):
            await command.callback(interaction)
        interaction.response.send_message.assert_awaited_once_with(
            'Bambu Studio code: `287082` · Expires <t:60:R>', ephemeral=True)

    async def test_shared_reply_uses_fresh_permissions_and_falls_back_if_the_channel_opens(self):
        bot = await self.make_bot()
        reader_overwrites = approved_reader_overwrites()
        restricted = make_printer_channel(bot, extra_overwrites=reader_overwrites)
        open_to_everyone = make_printer_channel(bot, deny_everyone=False, extra_overwrites=reader_overwrites)
        command = bot.tree.get_command('printer-login', guild=discord.Object(id=1))
        with patch.object(bot, 'fetch_channel', side_effect=(restricted, open_to_everyone)) as fetch:
            with patch('bot.time.time', return_value=40.0):
                shared = self.interaction()
                await command.callback(shared)
                private = self.interaction()
                await command.callback(private)
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(fetch.await_args.args, (TEST_COMMAND_CHANNEL_ID,))
        shared.response.send_message.assert_awaited_once_with(
            'Bambu Studio code: `287082` · Expires <t:60:R>', ephemeral=False)
        private.response.send_message.assert_awaited_once_with(
            'Bambu Studio code: `287082` · Expires <t:60:R>', ephemeral=True)

    async def test_permission_fetch_error_keeps_reply_private(self):
        bot = await self.make_bot()
        bot._connection.user = SimpleNamespace(id=BOT_ID)
        command = bot.tree.get_command('printer-login', guild=discord.Object(id=1))
        interaction = self.interaction()
        with patch.object(bot, 'fetch_channel', side_effect=TimeoutError), patch('bot.time.time', return_value=40.0):
            await command.callback(interaction)
        interaction.response.send_message.assert_awaited_once_with(
            'Bambu Studio code: `287082` · Expires <t:60:R>', ephemeral=True)

    async def test_wrong_guild_channel_or_role_cannot_generate_a_code(self):
        command = await self.command()
        contexts = (
            {'guild_id': None},
            {'guild_id': 2},
            {'channel_id': 2},
            {'roles': ()},
            {'roles': (2,)},
            {'roles': (APPROVED_MENTOR_ROLE_ID,)},
            {'roles': (), 'user_id': APPROVED_DIRECT_MEMBER_ID},
        )
        with patch('bot.code_at') as generate_code:
            for context in contexts:
                with self.subTest(context=context):
                    interaction = self.interaction(**context)
                    await command.callback(interaction)
                    interaction.response.send_message.assert_awaited_once_with(
                        'Use /printer-login in the configured command channel with an approved role.', ephemeral=True)
        generate_code.assert_not_called()

    async def test_almost_expired_code_is_replaced_by_refresh_message(self):
        command = await self.command()
        interaction = self.interaction()
        with patch('bot.time.time', return_value=55.001):
            await command.callback(interaction)
        interaction.response.send_message.assert_awaited_once_with(
            'The code refreshes <t:60:R>. Run /printer-login after it refreshes.', ephemeral=True)

    async def test_disabled_or_misconfigured_command_never_generates_a_code(self):
        disabled = await self.command(bambu_login_enabled=False)
        invalid_test_key = 'fictional-invalid-key'
        with self.assertLogs('occupancy_bot', level='WARNING') as captured:
            invalid = await self.command(bambu_totp_setup_key=invalid_test_key)
        self.assertNotIn(invalid_test_key, '\n'.join(captured.output))

        with patch('bot.code_at') as generate_code:
            for command in (disabled, invalid):
                interaction = self.interaction()
                await command.callback(interaction)
                interaction.response.send_message.assert_awaited_once_with(
                    'Bambu printer sign-in codes are not set up yet.', ephemeral=True)
        generate_code.assert_not_called()

    async def test_discord_send_error_does_not_log_the_code(self):
        command = await self.command()
        interaction = self.interaction()
        interaction.response.send_message.side_effect = discord.HTTPException(
            SimpleNamespace(status=400, reason='Bad Request'), 'example content 287082')
        with patch('bot.time.time', return_value=40.0), self.assertLogs('occupancy_bot', level='WARNING') as captured:
            await command.callback(interaction)
        self.assertNotIn('287082', '\n'.join(captured.output))
