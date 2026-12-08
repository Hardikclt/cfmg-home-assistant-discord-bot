"""Occupancy wording. Lighting holds are deliberately absent from this contract."""

from __future__ import annotations

from datetime import datetime, timezone
import re


MAX_SNAPSHOT_AGE = 90
MAX_EVIDENCE_AGE = 120
FUTURE_TOLERANCE = 10


def timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None or parsed.year < 2000:
        return None
    return parsed.astimezone(timezone.utc)


def label(value):
    # Labels come from HA configuration, and must never create mentions/formatting.
    return re.sub(r'[@*_`~<>\\\r\n]', '', str(value))[:70]


def last_seen(when, *, recorded=False):
    if when is None:
        return ''
    epoch = int(when.timestamp())
    return f" Last {'recorded ' if recorded else ''}person detection: <t:{epoch}:R> (<t:{epoch}:f>)."


def valid_rooms(payload):
    if not isinstance(payload, dict) or payload.get('state') in ('unknown', 'unavailable'):
        return None
    attributes = payload.get('attributes', {})
    if not isinstance(attributes, dict):
        return None
    if str(attributes.get('schema_version')) != '1' or not isinstance(attributes.get('rooms'), dict):
        return None
    rooms = attributes['rooms']
    if not rooms or len(rooms) > 30:
        return None
    for key, room in rooms.items():
        if not isinstance(key, str) or not isinstance(room, dict):
            return None
        if type(room.get('active')) is not bool or type(room.get('complete')) is not bool:
            return None
        if not isinstance(room.get('name'), str) or type(room.get('configured_sources')) is not int:
            return None
        if not 0 <= room['configured_sources'] <= 30 or (room['active'] and room['configured_sources'] == 0):
            return None
        if type(room.get('available_sources')) is not int or not 0 <= room['available_sources'] <= room['configured_sources']:
            return None
        if room['active'] and room['available_sources'] == 0:
            return None
        if 'speech_configured_sources' in room or 'speech_available_sources' in room:
            configured = room.get('speech_configured_sources')
            available = room.get('speech_available_sources')
            if type(configured) is not int or type(available) is not int or not 0 <= available <= configured <= 30:
                return None
    return rooms


def render(payload, room_key=None, *, now=None):
    now = now or datetime.now(timezone.utc)
    rooms = valid_rooms(payload)
    if rooms is None:
        return 'Occupancy check unavailable; Home Assistant occupancy data could not be verified.'
    attributes = payload['attributes']
    updated = timestamp(attributes.get('updated_at'))
    if updated is None or not -FUTURE_TOLERANCE <= (now - updated).total_seconds() <= MAX_SNAPSHOT_AGE:
        last = timestamp(attributes.get('last_detected_at'))
        if last and (last - now).total_seconds() > FUTURE_TOLERANCE:
            last = None
        return 'Occupancy check unavailable; the occupancy data is out of date.' + last_seen(last, recorded=True)
    if room_key is not None and room_key not in rooms:
        return 'That room is not configured for occupancy checks. Choose a room from the command suggestions.'
    selected = [rooms[room_key]] if room_key else list(rooms.values())
    place = ' in the ' + label(selected[0]['name']) if room_key else ''
    times = [timestamp(r.get('last_detected_at')) for r in selected]
    times = [t for t in times if t is not None and (t - now).total_seconds() <= FUTURE_TOLERANCE]
    latest = max(times) if times else None
    fresh_active = any(
        r['active'] and (t := timestamp(r.get('active_detected_at'))) is not None
        and -FUTURE_TOLERANCE <= (now - t).total_seconds() <= MAX_EVIDENCE_AGE
        for r in selected
    )
    if fresh_active:
        return 'Yes, someone is' + (place + '.' if room_key else ' there.')
    speech_times = [timestamp(r.get('available_speech_at')) for r in selected if r.get('speech_available_sources', 0) > 0]
    speech_times = [t for t in speech_times if t is not None and -FUTURE_TOLERANCE <= (now - t).total_seconds() <= MAX_EVIDENCE_AGE]
    if speech_times:
        return 'Speaking was detected recently' + place + '; someone may be there.'
    old_speech = [timestamp(r.get('last_speech_at')) for r in selected]
    old_speech = [t for t in old_speech if t is not None and (t - now).total_seconds() <= FUTURE_TOLERANCE]
    speech_latest = max(old_speech) if old_speech else None
    last = last_seen(latest)
    if speech_latest is not None and (latest is None or speech_latest > latest):
        last = f' Last speaking detection: <t:{int(speech_latest.timestamp())}:R> (<t:{int(speech_latest.timestamp())}:f>).'
    if not any(r['available_sources'] > 0 for r in selected):
        return 'Occupancy check unavailable' + place + '.' + last
    if any(r['active'] for r in selected):
        return 'I can’t confirm current occupancy' + place + '.' + last
    if any(r.get('speech_available_sources', 0) < r.get('speech_configured_sources', 0) for r in selected):
        return 'Occupancy check incomplete' + place + '.' + last
    return 'No people are currently being detected' + place + '.' + last

