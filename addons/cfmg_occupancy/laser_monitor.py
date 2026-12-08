"""Read-only laser observation and a Home Assistant advisory notification."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from time import monotonic

import aiohttp

from laser_status import detect_panel
from occupancy import FUTURE_TOLERANCE, MAX_SNAPSHOT_AGE, timestamp, valid_rooms


LOG = logging.getLogger('occupancy_bot')
MAX_FRAME_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=8, connect=2)
POLL_INTERVAL = 10
OBSERVATION_MAX_AGE = 30
ABSENCE_ALERT_DELAY = 45
ALERT_RETRY_DELAY = 60
ALERT_MESSAGE = ('The laser control panel appears on and no person has been detected in the laser room '
                 'for at least 45 seconds. Please check the laser room now.')


@dataclass(frozen=True)
class LaserObservation:
    panel: str = 'unknown'
    presence: str = 'unknown'
    camera_reachable: bool = False

    def discord_message(self):
        if self.panel == 'off':
            return '**No sign of laser use.** The control panel appears dark.'
        if self.panel == 'unknown':
            return '**Laser status unavailable.** The camera could not confirm the control panel state.'
        if self.presence == 'detected':
            return '**Likely in use.** The laser control panel is lit and a person is detected in the room.'
        if self.presence == 'none':
            return '**Laser panel appears on.** No person is detected in the laser room.'
        return '**Laser panel appears on.** Person detection is unavailable.'


def laser_room_presence(payload, *, now, room_key):
    rooms = valid_rooms(payload)
    if rooms is None:
        return 'unknown'
    room = rooms.get(room_key)
    updated = timestamp(payload['attributes'].get('updated_at'))
    if (not room or not room['complete'] or room['available_sources'] == 0 or updated is None
            or not -FUTURE_TOLERANCE <= (now - updated).total_seconds() <= MAX_SNAPSHOT_AGE):
        return 'unknown'
    return 'detected' if room['active'] else 'none'


class LaserMonitor:
    def __init__(self, session, api_base, occupancy_reader, *, camera_entity_id, room_key, calibration):
        self.session = session
        self.api_base = api_base.rstrip('/')
        self.occupancy_reader = occupancy_reader
        self.camera_url = f'{self.api_base}/camera_proxy/{camera_entity_id}'
        self.room_key = room_key
        self.calibration = calibration
        self.observation = LaserObservation()
        self.observed_at = None
        self.panel_candidate = 'unknown'
        self.absent_since = None
        self.last_alert_attempt = None
        self.alert_sent = False

    def current(self):
        if self.observed_at is None or monotonic() - self.observed_at > OBSERVATION_MAX_AGE:
            return LaserObservation()
        return self.observation

    async def _read_panel(self):
        try:
            async with self.session.get(self.camera_url, allow_redirects=False,
                                        timeout=REQUEST_TIMEOUT) as response:
                if response.status != 200 or response.content_type != 'image/jpeg':
                    return 'unknown', False
                frame = bytearray()
                async for chunk in response.content.iter_chunked(32 * 1024):
                    frame.extend(chunk)
                    if len(frame) > MAX_FRAME_BYTES:
                        return 'unknown', False
            if not frame.startswith(b'\xff\xd8'):
                return 'unknown', False
            return await asyncio.to_thread(detect_panel, frame, self.calibration), True
        except (aiohttp.ClientError, TimeoutError):
            return 'unknown', False

    async def _read_presence(self):
        try:
            payload = await self.occupancy_reader.get()
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError):
            return 'unknown'
        return laser_room_presence(payload, now=datetime.now(timezone.utc), room_key=self.room_key)

    async def _notify(self):
        async with self.session.post(
            self.api_base + '/services/persistent_notification/create',
            json={'title': 'Check the laser room', 'message': ALERT_MESSAGE,
                  'notification_id': 'occupancy_bot_laser_panel_on_empty_room'},
            timeout=REQUEST_TIMEOUT, allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise RuntimeError('Home Assistant did not accept the laser notification')

    async def refresh(self):
        (candidate, reachable), presence = await asyncio.gather(self._read_panel(), self._read_presence())
        now = monotonic()
        continuous = self.observed_at is not None and now - self.observed_at <= OBSERVATION_MAX_AGE
        panel = candidate if continuous and self.panel_candidate == candidate else 'unknown'
        self.panel_candidate = candidate
        self.observation = LaserObservation(panel, presence, reachable)
        self.observed_at = now

        if panel == 'off' or presence == 'detected':
            self.alert_sent = False
        if panel != 'on' or presence != 'none':
            self.absent_since = None
            self.last_alert_attempt = None
            return
        if self.absent_since is None:
            self.absent_since = now
        if self.alert_sent or now - self.absent_since < ABSENCE_ALERT_DELAY:
            return
        if self.last_alert_attempt is not None and now - self.last_alert_attempt < ALERT_RETRY_DELAY:
            return
        self.last_alert_attempt = now
        try:
            await self._notify()
        except (aiohttp.ClientError, TimeoutError, RuntimeError) as error:
            LOG.warning('Could not send the laser room notification (%s)', type(error).__name__)
        else:
            self.alert_sent = True

    async def run(self):
        while True:
            await self.refresh()
            await asyncio.sleep(POLL_INTERVAL)
