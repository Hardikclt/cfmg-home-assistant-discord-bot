from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
from bot import LASER_MEMBERS_ONLY, OccupancyBot
from laser_monitor import LaserMonitor, LaserObservation, laser_room_presence
from laser_status import PanelCalibration


NOW = datetime(2026, 11, 26, 18, tzinfo=timezone.utc)
ROOM_KEY = 'work_area'
CAMERA_ENTITY_ID = 'camera.example_work_area'
CALIBRATION_JSON = json.dumps({
    'width': 640,
    'height': 360,
    'lcd': [45, 60, 60, 66],
    'bezels': [[35, 60, 42, 67]],
    'lid': [28, 45, 60, 52],
    'stop_button': [65, 60, 73, 68],
})
CALIBRATION = PanelCalibration.from_json(CALIBRATION_JSON)


def occupancy(*, person=False, complete=True, age=15):
    return {'state': 'incomplete', 'attributes': {
        'schema_version': 1, 'updated_at': (NOW - timedelta(seconds=age)).isoformat(),
        'rooms': {ROOM_KEY: {'name': 'Work Area', 'active': person, 'complete': complete,
                             'configured_sources': 1, 'available_sources': 1 if complete else 0}},
    }}


class LaserStatusTests(unittest.TestCase):
    def test_presence_is_independent_of_other_rooms_speech_and_last_seen(self):
        payload = occupancy()
        payload['attributes']['rooms'][ROOM_KEY]['last_detected_at'] = NOW.isoformat()
        payload['attributes']['rooms'][ROOM_KEY]['available_speech_at'] = NOW.isoformat()
        self.assertEqual(laser_room_presence(payload, now=NOW, room_key=ROOM_KEY), 'none')
        self.assertEqual(laser_room_presence(occupancy(person=True), now=NOW, room_key=ROOM_KEY), 'detected')
        self.assertEqual(laser_room_presence(occupancy(complete=False), now=NOW, room_key=ROOM_KEY), 'unknown')
        self.assertEqual(laser_room_presence(occupancy(age=91), now=NOW, room_key=ROOM_KEY), 'unknown')
        self.assertEqual(laser_room_presence(payload, now=NOW, room_key='other_room'), 'unknown')


class LaserAlertTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.monitor = LaserMonitor(None, 'http://supervisor/core/api', None, camera_entity_id=CAMERA_ENTITY_ID,
                                    room_key=ROOM_KEY, calibration=CALIBRATION)
        self.monitor._read_panel = AsyncMock()
        self.monitor._read_presence = AsyncMock()
        self.monitor._notify = AsyncMock()

    async def observe(self, at, panel, presence):
        self.monitor._read_panel.return_value = (panel, True)
        self.monitor._read_presence.return_value = presence
        with patch('laser_monitor.monotonic', return_value=at):
            await self.monitor.refresh()
            return self.monitor.current()

    async def test_alert_requires_sustained_no_person_and_rearms_after_someone_returns(self):
        first = await self.observe(0, 'on', 'none')
        self.assertEqual(first.panel, 'unknown')
        for at in (10, 20, 30, 40, 50):
            self.assertEqual((await self.observe(at, 'on', 'none')).panel, 'on')
        self.monitor._notify.assert_not_awaited()
        await self.observe(55, 'on', 'none')
        await self.observe(65, 'on', 'none')
        self.monitor._notify.assert_awaited_once()
        await self.observe(75, 'on', 'detected')
        for at in (85, 95, 105, 115, 125, 130):
            await self.observe(at, 'on', 'none')
        self.assertEqual(self.monitor._notify.await_count, 2)

    async def test_unknown_or_stale_data_cannot_trigger_a_laser_alert(self):
        await self.observe(0, 'on', 'none')
        await self.observe(10, 'on', 'none')
        await self.observe(20, 'on', 'unknown')
        await self.observe(30, 'unknown', 'none')
        await self.observe(40, 'on', 'none')
        await self.observe(50, 'on', 'none')
        with patch('laser_monitor.monotonic', return_value=81):
            self.assertEqual(self.monitor.current(), LaserObservation())
        self.assertEqual((await self.observe(81, 'on', 'none')).panel, 'unknown')
        await self.observe(91, 'on', 'none')
        self.monitor._notify.assert_not_awaited()


class LaserCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_laser_reports_in_private_member_channels_and_appears_in_help(self):
        configuration = {
            'guild_id': '101',
            'command_channel_id': '102',
            'occupancy_entity_id': 'sensor.example_occupancy',
            'laser_camera_entity_id': CAMERA_ENTITY_ID,
            'laser_room_key': ROOM_KEY,
            'laser_panel_calibration': CALIBRATION_JSON,
        }
        async with OccupancyBot(configuration) as bot:
            guild = discord.Object(id=int(configuration['guild_id']))
            command = bot.tree.get_command('laser', guild=guild)
            bot.interaction_authorized = Mock(return_value=False)
            bot.can_share_member_status = Mock(return_value=True)
            current = Mock(return_value=LaserObservation('on', 'detected', True))
            bot.laser_monitor = SimpleNamespace(current=current)
            interaction = SimpleNamespace(guild_id=guild.id, channel_id=bot.command_channel_id,
                                          response=SimpleNamespace(send_message=AsyncMock()))
            await command.callback(interaction)
            interaction.response.send_message.assert_awaited_once_with(LASER_MEMBERS_ONLY, ephemeral=False)
            current.assert_not_called()

            interaction.channel_id += 1
            await command.callback(interaction)
            interaction.response.send_message.assert_awaited_with(LASER_MEMBERS_ONLY, ephemeral=True)
            interaction.channel_id = bot.command_channel_id

            bot.interaction_authorized.return_value = True
            await command.callback(interaction)
            args, kwargs = interaction.response.send_message.await_args
            self.assertIn('Likely in use', args[0])
            self.assertFalse(kwargs.get('ephemeral', False))
            self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})

            bot.can_share_member_status.return_value = False
            await command.callback(interaction)
            self.assertTrue(interaction.response.send_message.await_args.kwargs['ephemeral'])

            await bot.tree.get_command('help', guild=guild).callback(interaction)
            self.assertIn('`/laser`', interaction.response.send_message.await_args.args[0])
