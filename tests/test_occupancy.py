import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
from occupancy import render
import discord
from discord import app_commands
from bot import OccupancyBot, StateReader, authorized


NOW = datetime(2026, 10, 23, 18, 0, tzinfo=timezone.utc)


def snapshot(*, active=False, complete=True, age=20):
    room = {'name': 'Classroom', 'active': active, 'complete': complete,
            'configured_sources': 2, 'last_detected_at': (NOW - timedelta(seconds=age)).isoformat(),
            'available_sources': 2 if complete else 1,
            'active_detected_at': (NOW - timedelta(seconds=age)).isoformat() if active else None}
    return {'state': 'detected' if active else 'no_detection', 'attributes': {
        'schema_version': 1, 'updated_at': NOW.isoformat(), 'rooms': {'classroom': room},
        'last_detected_at': room['last_detected_at'], 'lighting_keep_on': True,
        'lighting_dry_run': True, 'vacancy_minutes': 30}}


class WordingTests(unittest.TestCase):
    def speech_snapshot(self, age=10, available=1):
        data = snapshot(active=False, age=600)
        room = data['attributes']['rooms']['classroom']
        speech_at = (NOW - timedelta(seconds=age)).isoformat()
        room.update(speech_configured_sources=1, speech_available_sources=available,
                    last_speech_at=speech_at, available_speech_at=speech_at if available else None)
        return data

    def test_recent_speech_is_qualified_and_scoped(self):
        data = self.speech_snapshot()
        self.assertEqual(render(data, now=NOW), 'Speaking was detected recently; someone may be there.')
        self.assertEqual(render(data, 'classroom', now=NOW), 'Speaking was detected recently in the Classroom; someone may be there.')
        other = copy.deepcopy(data['attributes']['rooms']['classroom'])
        other.update(name='Storage', speech_configured_sources=0, speech_available_sources=0, last_speech_at=None, available_speech_at=None)
        data['attributes']['rooms']['storage'] = other
        self.assertNotIn('Speaking was detected recently', render(data, 'storage', now=NOW))

    def test_old_speech_is_not_current_and_shows_its_own_timestamp(self):
        answer = render(self.speech_snapshot(age=121), now=NOW)
        self.assertNotIn('someone may', answer)
        self.assertIn('Last speaking detection', answer)

    def test_disabled_speech_is_not_current_evidence(self):
        answer = render(self.speech_snapshot(available=0), now=NOW)
        self.assertIn('incomplete', answer)
        self.assertNotIn('someone may', answer)

    def test_fresh_person_evidence_takes_precedence_over_speech(self):
        data = self.speech_snapshot()
        data['attributes']['rooms']['classroom'].update(active=True, active_detected_at=NOW.isoformat())
        self.assertEqual(render(data, now=NOW), 'Yes, someone is there.')

    def test_future_and_malformed_speech_does_not_create_presence(self):
        for value in ((NOW + timedelta(hours=1)).isoformat(), 'bad', None):
            data = self.speech_snapshot()
            data['attributes']['rooms']['classroom']['available_speech_at'] = value
            self.assertNotIn('someone may', render(data, now=NOW))
        data = self.speech_snapshot()
        data['attributes']['rooms']['classroom']['speech_available_sources'] = 2
        self.assertIn('unavailable', render(data, now=NOW))

    def test_fresh_active_is_yes(self):
        self.assertEqual(render(snapshot(active=True), now=NOW), 'Yes, someone is there.')

    def test_home_assistant_constant_attribute_is_a_string(self):
        data = snapshot(active=True)
        data['attributes']['schema_version'] = '1'
        self.assertEqual(render(data, now=NOW), 'Yes, someone is there.')

    def test_recent_ended_detection_is_not_current_presence(self):
        answer = render(snapshot(active=False, age=1), now=NOW)
        self.assertNotIn('Yes', answer)
        self.assertIn('No people are currently being detected', answer)
        self.assertIn('Last person detection', answer)

    def test_lighting_hold_never_creates_presence(self):
        answer = render(snapshot(age=600), now=NOW)
        self.assertNotIn('Yes', answer)
        self.assertIn('Last person detection', answer)

    def test_old_active_flag_cannot_claim_yes(self):
        answer = render(snapshot(active=True, age=121), now=NOW)
        self.assertNotIn('Yes', answer)
        self.assertIn('can’t confirm', answer)

    def test_recent_ended_detection_cannot_refresh_another_stale_camera(self):
        data = snapshot(active=True, age=600)
        data['attributes']['rooms']['classroom']['last_detected_at'] = NOW.isoformat()
        self.assertNotIn('Yes', render(data, now=NOW))

    def test_partial_positive_is_a_simple_yes(self):
        self.assertEqual(render(snapshot(active=True, complete=False), now=NOW), 'Yes, someone is there.')

    def test_partial_negative_does_not_claim_empty(self):
        answer = render(snapshot(complete=False), now=NOW)
        self.assertIn('No people are currently being detected', answer)
        self.assertNotIn('camera', answer.lower())
        self.assertNotIn('incomplete', answer.lower())
        self.assertNotIn('empty', answer.lower())

    def test_offline_and_unmonitored_room(self):
        data = snapshot(complete=False)
        room = data['attributes']['rooms']['classroom']
        room.update(configured_sources=0, available_sources=0, last_detected_at=None)
        self.assertEqual(render(data, 'classroom', now=NOW), 'Occupancy check unavailable in the Classroom.')

    def test_no_camera_details_in_ordinary_responses(self):
        for active in (False, True):
            for age in (20, 600):
                answer = render(snapshot(active=active, complete=False, age=age), now=NOW)
                for detail in ('camera', 'coverage', 'incomplete'):
                    self.assertNotIn(detail, answer.lower())

    def test_all_configured_cameras_offline_is_unavailable(self):
        data = snapshot(complete=False)
        data['attributes']['rooms']['classroom']['available_sources'] = 0
        answer = render(data, now=NOW)
        self.assertIn('unavailable', answer)
        self.assertNotIn('No people', answer)

    def test_stale_summary_never_returns_yes(self):
        data = snapshot(active=True)
        data['attributes']['updated_at'] = (NOW - timedelta(seconds=91)).isoformat()
        self.assertIn('out of date', render(data, now=NOW))
        self.assertNotIn('Yes', render(data, now=NOW))

    def test_future_naive_and_missing_detection_times(self):
        for value in ((NOW + timedelta(hours=1)).isoformat(), NOW.replace(tzinfo=None).isoformat(), None, 'bad'):
            with self.subTest(value=value):
                data = snapshot(active=True)
                data['attributes']['rooms']['classroom']['last_detected_at'] = value
                data['attributes']['rooms']['classroom']['active_detected_at'] = value
                self.assertNotIn('Yes', render(data, now=NOW))

    def test_missing_or_malformed_data_is_unavailable(self):
        for data in (None, {}, {'state': 'unavailable'}, {'state': 'detected', 'attributes': None}, {'state': 'on', 'attributes': {'schema_version': 2}}):
            self.assertIn('unavailable', render(data, now=NOW))
        data = snapshot(active=True)
        data['attributes']['rooms']['classroom']['active'] = 'false'
        self.assertIn('unavailable', render(data, now=NOW))

    def test_room_scoping_does_not_reuse_other_room_detection(self):
        data = snapshot(active=True)
        other = copy.deepcopy(data['attributes']['rooms']['classroom'])
        other.update(name='Storage Room', active=False, last_detected_at=None)
        data['attributes']['rooms']['storage_room'] = other
        self.assertNotIn('Yes', render(data, 'storage_room', now=NOW))
        self.assertIn('No people', render(data, 'storage_room', now=NOW))
        self.assertIn('not configured', render(data, 'unknown_room', now=NOW))

    def test_server_dm_and_optional_role_restrictions(self):
        self.assertTrue(authorized(123, [], 123, set()))
        self.assertFalse(authorized(None, [], 123, set()))
        self.assertFalse(authorized(456, [], 123, set()))
        self.assertFalse(authorized(123, [1], 123, {2}))
        self.assertTrue(authorized(123, [1, 2], 123, {2}))


class SharedApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_with_only_discord_settings_skips_home_assistant(self):
        with TemporaryDirectory() as folder:
            async with OccupancyBot({'guild_id': '123', 'command_channel_id': '20'},
                                    points_path=Path(folder) / 'points.sqlite3',
                                    wishlist_path=Path(folder) / 'wishlist.sqlite3') as client:
                with (patch.object(client, 'register_guild_command', new_callable=AsyncMock) as register,
                      patch('bot.aiohttp.ClientSession') as session,
                      patch('bot.web.TCPSite') as site):
                    site.return_value.start = AsyncMock()
                    await client.setup_hook()
                session.assert_not_called()
                self.assertIsNone(client.reader)
                self.assertIsNone(client.laser_monitor)
                self.assertEqual({call.args[0] for call in register.await_args_list},
                                 {'points', 'leaderboard', 'points-history', 'award-points',
                                  'remove-points', 'help', 'wishlist'})

    async def test_registration_preserves_other_commands_and_servers(self):
        commands = {123: {'class_schedule': {'name': 'class_schedule', 'type': 1}},
                    999: {'other_server_command': {'name': 'other_server_command', 'type': 1}}}
        requests = []

        async def dispatch(route, **kwargs):
            requests.append((route.method, route.path, route.major_parameters))
            self.assertEqual(route.method, 'POST')
            self.assertEqual(route.path, '/applications/{application_id}/guilds/{guild_id}/commands')
            payload = kwargs['json']
            commands[123][payload['name']] = payload
            return payload

        async with OccupancyBot({'guild_id': '123', 'command_channel_id': '20'}) as client:
            client._connection.application_id = 456
            client.http.request = AsyncMock(side_effect=dispatch)
            await client.register_occupancy_command()
            await client.register_welcome_command()
            await client.register_guild_command('help')
            await client.register_guild_command('wishlist')
        self.assertEqual(set(commands[123]), {'class_schedule', 'anyone', 'welcome', 'help', 'wishlist'})
        self.assertEqual(set(commands[999]), {'other_server_command'})
        self.assertEqual(len(requests), 4)
        self.assertEqual(commands[123]['anyone']['options'][0]['name'], 'room')
        self.assertEqual(commands[123]['welcome']['options'][0]['name'], 'member')
        self.assertEqual(int(commands[123]['welcome']['default_member_permissions']), 32)
        self.assertIsNone(commands[123]['help']['default_member_permissions'])
        self.assertEqual(commands[123]['help']['options'], [])
        self.assertEqual({option['name'] for option in commands[123]['wishlist']['options']},
                         {'list', 'add', 'remove', 'price', 'priority'})

    async def test_help_lists_slash_command_usage_and_access_requirements_publicly(self):
        async with OccupancyBot({'guild_id': '123', 'command_channel_id': '20', 'welcome_channel_id': '21',
                                 'occupancy_entity_id': 'sensor.example_occupancy',
                                 'printer_login_role_ids': ['40']}) as client:
            client.bambu_setup_key = b'fictional test key'
            command = client.tree.get_command('help', guild=discord.Object(id=123))
            interaction = SimpleNamespace(guild_id=123, response=SimpleNamespace(send_message=AsyncMock()))
            await command.callback(interaction)
        args, kwargs = interaction.response.send_message.await_args
        message = args[0]
        commands = {line.split('`')[1].split()[0] for line in message.splitlines() if line.startswith('`/')}
        self.assertEqual(commands, {'/anyone', '/welcome', '/printer-login', '/points', '/leaderboard',
                                    '/points-history', '/award-points', '/remove-points', '/help', '/wishlist'})
        for line in ('`/anyone [room]`', 'Use these in the configured command channel', 'Requires a configured printer login role.',
                     '`/welcome member [additional members]`', '`/award-points member amount [reason]`', 'Admins only'):
            self.assertIn(line, message)
        self.assertLessEqual(len(message), 2000)
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertFalse(kwargs.get('ephemeral', False))

    async def test_help_only_lists_the_printer_command_when_configured(self):
        async with OccupancyBot({'guild_id': '123', 'command_channel_id': '20'}) as client:
            command = client.tree.get_command('help', guild=discord.Object(id=123))
            interaction = SimpleNamespace(guild_id=123, response=SimpleNamespace(send_message=AsyncMock()))
            await command.callback(interaction)
            self.assertNotIn('/printer-login', interaction.response.send_message.await_args.args[0])
            interaction.guild_id = 999
            interaction.response.send_message.reset_mock()
            await command.callback(interaction)
            interaction.response.send_message.assert_awaited_once_with('Use /help in the configured server.', ephemeral=True)

    async def test_unrelated_command_is_left_for_its_own_handler(self):
        interaction = type('Interaction', (), {})()
        interaction.response = type('Response', (), {
            'is_done': lambda self: False, 'send_message': AsyncMock(),
        })()
        async with OccupancyBot({'guild_id': '123', 'command_channel_id': '20'}) as client:
            error = app_commands.CommandNotFound('class_schedule', [], discord.AppCommandType.chat_input)
            await client.tree.on_error(interaction, error)
        interaction.response.send_message.assert_not_awaited()


class ReaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.count = 0
        self.status = 200
        self.large = False
        self.delay = 0.02
        self.disconnect = False
        self.paths = []

        async def state(request):
            self.count += 1
            self.paths.append(request.path)
            await asyncio.sleep(self.delay)
            if self.disconnect:
                request.transport.close()
                return web.Response(status=503)
            if request.transport is None or request.transport.is_closing():
                return web.Response(status=503)
            if self.status != 200:
                return web.Response(status=self.status)
            body = json.dumps(snapshot()).encode()
            if self.large:
                body = b'x' * (128 * 1024 + 1)
            response = web.StreamResponse(headers={'Content-Type': 'application/json'})
            await response.prepare(request)
            # Exercise fragmented/chunked HTTP bodies.
            try:
                await response.write(body[:10])
                await asyncio.sleep(0.01)
                await response.write(body[10:])
                await response.write_eof()
            except ConnectionResetError:
                # Expected when the client rejects an oversized response.
                pass
            return response

        app = web.Application()
        app.router.add_get('/api/states/sensor.example_occupancy', state)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.session = aiohttp.ClientSession()
        self.reader = StateReader(self.session, 'http://127.0.0.1:' + str(port) + '/api', 'sensor.example_occupancy')

    async def asyncTearDown(self):
        if self.reader._task and not self.reader._task.done():
            self.reader._task.cancel()
            await asyncio.gather(self.reader._task, return_exceptions=True)
        await self.session.close()
        await self.runner.cleanup()

    async def test_overlapping_requests_share_one_read(self):
        values = await asyncio.gather(*(self.reader.get() for _ in range(20)))
        self.assertEqual(self.count, 1)
        self.assertEqual(len(values), 20)
        self.assertEqual(self.paths, ['/api/states/sensor.example_occupancy'])

    async def test_failure_does_not_return_cached_positive(self):
        await self.reader.get()
        self.reader._expires = 0
        self.status = 503
        with self.assertRaises(RuntimeError):
            await self.reader.get()

    async def test_large_response_is_rejected(self):
        self.large = True
        with self.assertRaises(RuntimeError):
            await self.reader.get()

    async def test_recovery_after_failed_read(self):
        self.status = 503
        with self.assertRaises(RuntimeError):
            await self.reader.get()
        self.status = 200
        self.reader._expires = 0
        self.assertEqual((await self.reader.get())['attributes']['schema_version'], 1)

    async def test_slow_home_assistant_times_out_within_six_seconds(self):
        # aiohttp rounds total timeouts of five seconds up to a whole second.
        self.delay = 7
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            await self.reader.get()
        self.assertGreater(time.monotonic() - started, 4.5)
        self.assertLess(time.monotonic() - started, 6.5)

    async def test_connection_drop_does_not_return_old_data(self):
        await self.reader.get()
        self.reader._expires = 0
        self.disconnect = True
        with self.assertRaises(aiohttp.ClientError):
            await self.reader.get()


if __name__ == '__main__':
    unittest.main()
