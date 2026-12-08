from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
import discord
from bot import COMMAND_CHANNEL_NOTICE, WISHLIST_PAGE_SIZE, OccupancyBot
from wishlist import EquipmentWishlist, WishlistInputError, price_in_cents


TEST_GUILD_ID = 1
COMMAND_CHANNEL_ID = 20


class WishlistStoreTests(unittest.TestCase):
    def test_items_survive_reopening_and_mutations_are_scoped_to_the_guild(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'wishlist.sqlite3'
            store = EquipmentWishlist(path)
            store.initialize()
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda name: store.add(1, name, 12_995), ('Bandsaw', 'BANDSAW')))
            item_id = next(item_id for item_id in results if item_id is not None)
            self.assertEqual(results.count(None), 1)

            reopened = EquipmentWishlist(path)
            reopened.initialize()
            rows = reopened.list_items(1, 10, 0)
            self.assertEqual([(row[0], row[2]) for row in rows], [(item_id, 12_995)])
            self.assertIsNone(reopened.set_price(2, item_id, 0))
            self.assertIsNone(reopened.set_priority(2, item_id, 'high'))
            self.assertIsNone(reopened.remove(2, item_id))
            self.assertEqual(reopened.remove(1, item_id), rows[0][1])
            self.assertGreater(reopened.add(1, 'Bandsaw', None), item_id)

    def test_migration_keeps_items_and_existing_prices(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'wishlist.sqlite3'
            with closing(sqlite3.connect(path)) as database, database:
                database.executescript('''
                    CREATE TABLE equipment_wishlist (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        guild_id INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        name_key TEXT NOT NULL,
                        price_cents INTEGER CHECK (price_cents >= 0),
                        UNIQUE (guild_id, name_key)
                    );
                    INSERT INTO equipment_wishlist VALUES (7, 1, 'Bandsaw', 'bandsaw', 12995);
                ''')
            store = EquipmentWishlist(path)
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda _: store.initialize(), range(2)))
            self.assertEqual(store.list_items(1, 10, 0), [(7, 'Bandsaw', 12_995, None)])
            self.assertEqual(store.set_priority(1, 7, 'high'), 'Bandsaw')
            reopened = EquipmentWishlist(path)
            reopened.initialize()
            self.assertEqual(reopened.list_items(1, 10, 0), [(7, 'Bandsaw', 12_995, 'high')])

    def test_usd_can_be_zero_or_omitted_and_is_stored_exactly(self):
        for text, cents in [(None, None), ('0', 0), ('129.95', 12_995), ('$1,299.9', 129_990)]:
            with self.subTest(text=text):
                self.assertEqual(price_in_cents(text), cents)
        for text in ('', '-1', '1.234', '1,29.95', 'nan', '1e2', '1000000000'):
            with self.subTest(text=text), self.assertRaises(WishlistInputError):
                price_in_cents(text)


class WishlistInteraction(SimpleNamespace):
    @property
    def command(self):
        return self._cs_command


class WishlistCommandsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.client = OccupancyBot({'guild_id': str(TEST_GUILD_ID), 'command_channel_id': str(COMMAND_CHANNEL_ID)},
                                  wishlist_path=Path(folder) / 'wishlist.sqlite3')
        await self.enterAsyncContext(self.client)
        self.client.wishlist.initialize()
        self.client.can_share_member_status = Mock(return_value=True)

    async def invoke(self, subcommand, channel_id=COMMAND_CHANNEL_ID, **options):
        interaction = WishlistInteraction(
            data={'name': 'wishlist', 'type': 1, 'guild_id': str(TEST_GUILD_ID), 'options': [
                {'name': subcommand, 'type': 1, 'options': [
                    {'name': name, 'type': 3 if isinstance(value, str) else 4, 'value': value}
                    for name, value in options.items()
                ]},
            ]},
            type=discord.InteractionType.application_command, guild_id=TEST_GUILD_ID, channel_id=channel_id,
            _state=self.client._connection, guild=None, command_failed=False,
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False),
            edit_original_response=AsyncMock(),
        )
        await self.client.tree._call(interaction)
        return interaction

    async def reply(self, subcommand, **options):
        interaction = await self.invoke(subcommand, **options)
        self.assertFalse(interaction.command_failed)
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        self.assertEqual(interaction.edit_original_response.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        return interaction.edit_original_response.await_args.kwargs['content']

    async def test_add_list_update_clear_and_remove_through_discord_dispatch(self):
        self.assertIn('wishlist is empty', await self.reply('list'))
        self.assertIn('`#1` Bandsaw · $1,299.95', await self.reply('add', item=' Bandsaw ', price='$1,299.95'))
        self.assertIn('already on the wishlist', await self.reply('add', item='BANDSAW', price='1'))
        added = await self.reply('add', item='Calipers')
        self.assertRegex(added, r'Added `#\d+` Calipers')
        calipers_id = int(added.split('`')[1][1:])
        self.assertIn('Bandsaw · $1,299.95', await self.reply('list'))
        self.assertIn('Calipers · $0.00', await self.reply('price', item_id=calipers_id, price='0'))
        self.assertIn('Cleared the price', await self.reply('price', item_id=1))
        self.assertNotIn('$1,299.95', await self.reply('list'))
        self.assertIn('Removed `#1` Bandsaw', await self.reply('remove', item_id=1))
        self.assertIn('was not found', await self.reply('remove', item_id=1))
        self.assertNotIn('Bandsaw', await self.reply('list'))

    async def test_invalid_add_arguments_do_not_write(self):
        for options, notice in [
            ({'item': '  '}, 'Enter an equipment name.'),
            ({'item': 'Calipers', 'price': '-1'}, 'Enter a USD price'),
            ({'item': 'Calipers', 'priority': 'urgent'}, 'Check the equipment name'),
        ]:
            with self.subTest(options=options):
                interaction = await self.invoke('add', **options)
                self.assertTrue(interaction.command_failed)
                interaction.response.defer.assert_not_awaited()
                reply = interaction.response.send_message.await_args
                self.assertIn(notice, reply.args[0])
                self.assertTrue(reply.kwargs['ephemeral'])
        self.assertEqual(self.client.wishlist.list_items(TEST_GUILD_ID, 10, 0), [])

    async def test_setting_and_clearing_priorities_reorders_items_without_changing_prices(self):
        await self.reply('add', item='Calipers')
        await self.reply('add', item='Bandsaw', price='129.95', priority='low')
        await self.reply('add', item='Planer', priority='high')
        await self.reply('add', item='Dust collector', priority='medium')
        self.assertEqual((await self.reply('list')).splitlines()[1:], [
            '`#3` Planer · High priority',
            '`#4` Dust collector · Medium priority',
            '`#2` Bandsaw · $129.95 · Low priority',
            '`#1` Calipers',
        ])
        self.assertIn('Bandsaw · High priority', await self.reply('priority', item_id=2, priority='high'))
        self.assertIn('Cleared the priority', await self.reply('priority', item_id=3))
        self.assertEqual((await self.reply('list')).splitlines()[1:], [
            '`#2` Bandsaw · $129.95 · High priority',
            '`#4` Dust collector · Medium priority',
            '`#1` Calipers',
            '`#3` Planer',
        ])

    async def test_slash_call_outside_automation_channel_never_modifies_storage(self):
        interaction = await self.invoke('add', channel_id=123, item='Calipers')
        self.assertTrue(interaction.command_failed)
        interaction.response.send_message.assert_awaited_once_with(COMMAND_CHANNEL_NOTICE, ephemeral=True)
        interaction.response.defer.assert_not_awaited()
        self.assertEqual(self.client.wishlist.list_items(TEST_GUILD_ID, 10, 0), [])

    async def test_priority_changes_require_the_automation_channel(self):
        item_id = self.client.wishlist.add(TEST_GUILD_ID, 'Calipers', None)
        interaction = await self.invoke('priority', channel_id=123, item_id=item_id, priority='high')
        self.assertTrue(interaction.command_failed)
        interaction.response.send_message.assert_awaited_once_with(COMMAND_CHANNEL_NOTICE, ephemeral=True)
        self.assertEqual(self.client.wishlist.list_items(TEST_GUILD_ID, 10, 0), [(item_id, 'Calipers', None, None)])

    async def test_list_paginates_long_escaped_names(self):
        for index in range(WISHLIST_PAGE_SIZE + 1):
            self.client.wishlist.add(TEST_GUILD_ID, f'{index:02d}' + '*' * 98, 99_999_999_999, 'medium')
        page = await self.reply('list')
        self.assertLessEqual(len(page), 2000)
        self.assertIn('/wishlist list page:2', page)
        self.assertNotIn(f'`#{WISHLIST_PAGE_SIZE + 1}`', page)
        page = await self.reply('list', page=2)
        self.assertIn(f'`#{WISHLIST_PAGE_SIZE + 1}`', page)
        self.assertNotIn('`#1`', page)
        self.assertIn('no items on that page', await self.reply('list', page=3))
