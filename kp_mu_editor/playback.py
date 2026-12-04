"""Measure positions and scheduled playback ranges for validated SMF files."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from fractions import Fraction
from math import ceil

from .lcd import is_lcd_packet
from .protocol import TG300B_SYSTEM_ON, is_setup_packet, parse
from .smf import _at_ticks, _is_synth_reset, load_smf_file


_SETUP_CONTROLS = frozenset({
    0, 32, 5, 6, 38, 7, 10, 65, 71, 72, 73, 74, 75, 76, 77, 78, 84, 91, 93, 94, 96, 97, 98, 99, 100, 101,
})
# These continuous controls can be compacted between preset and reset messages.
_CONTINUOUS_CONTROLS = frozenset({1, 2, 4, 7, 8, 10, 11, 64, 66, 67, 71, 72, 73, 74, 75, 76, 77, 78, 91, 92, 93, 94, 95})
_GM_ON = (bytes.fromhex('F0 7E 7F 09 01 F7'), bytes.fromhex('F0 7E 7F 09 03 F7'))


@dataclass(frozen=True)
class PlaybackSection:
    start: float
    end: float
    lead_in: float
    events: tuple
    note_channels: frozenset


@dataclass(frozen=True)
class PlaybackPlan:
    token: int
    first: PlaybackSection
    repeat: PlaybackSection | None = None

    def ports(self):
        needed = {port for _, _, port, _ in self.first.events}
        if self.repeat:
            needed.update(port for _, _, port, _ in self.repeat.events)
        return needed


class MidiSong:
    """A song and its measure/tempo changes, stored without expanding empty measures."""

    def __init__(self, path):
        midi = load_smf_file(path)
        self.ppqn = midi.ticks_per_beat
        tempos = {0: 500_000}
        signatures = {0: (4, 4)}
        self.end_tick = 0
        events = []
        order = 0
        for track in midi.tracks:
            port = 0
            for tick, message in _at_ticks(track):
                if message.type == 'midi_port':
                    port = message.port
                    if not 0 <= port < 4:
                        raise ValueError(f'ポート{port+1}が含まれています。A～DのSMFに対応します。')
                elif message.type == 'set_tempo':
                    if not message.tempo:
                        raise ValueError('MIDIのテンポが不正です。')
                    tempos[tick] = message.tempo
                elif message.type == 'time_signature':
                    if message.numerator < 1:
                        raise ValueError('MIDIの拍子が不正です。')
                    signatures[tick] = (message.numerator, message.denominator)
                elif not message.is_meta:
                    events.append((tick, order, port, bytes(message.bytes())))
                self.end_tick = max(self.end_tick, tick)
                order += 1

        self._tempos = []
        seconds = 0.0
        previous_tick, previous_tempo = 0, tempos[0]
        for tick, tempo in sorted(tempos.items()):
            seconds += (tick - previous_tick) * previous_tempo / (self.ppqn * 1_000_000)
            self._tempos.append((tick, seconds, tempo))
            previous_tick, previous_tempo = tick, tempo
        self.duration = self._seconds_at(self.end_tick)

        self._meters = []
        first_measure = 1
        for tick, (numerator, denominator) in sorted(signatures.items()):
            if self._meters and tick >= self.end_tick:
                break
            if self._meters:
                last_tick, last_measure, length = self._meters[-1]
                first_measure = last_measure + ceil((tick - last_tick) / length)
            length = Fraction(self.ppqn * 4 * numerator, denominator)
            self._meters.append((tick, first_measure, length))
        last_tick, last_measure, length = self._meters[-1]
        self.measures = max(1, last_measure - 1 + ceil((self.end_tick - last_tick) / length))
        self._events = [(self._seconds_at(tick), order, port, raw) for tick, order, port, raw in sorted(events)]

    def _seconds_at(self, tick):
        index = bisect_right(self._tempos, tick, key=lambda item: item[0]) - 1
        start_tick, seconds, tempo = self._tempos[index]
        return seconds + float(tick - start_tick) * tempo / (self.ppqn * 1_000_000)

    def measure_time(self, measure):
        index = bisect_right(self._meters, measure, key=lambda item: item[1]) - 1
        tick, first_measure, length = self._meters[index]
        return self._seconds_at(tick + (measure - first_measure) * length)

    def measure_at(self, seconds):
        if seconds >= self.duration:
            return self.measures
        seconds = max(0.0, seconds)
        index = bisect_right(self._tempos, seconds, key=lambda item: item[1]) - 1
        tick, start_time, tempo = self._tempos[index]
        position = tick + (seconds - start_time) * (self.ppqn * 1_000_000) / tempo
        # Compensate for the round trip from ticks to seconds at an exact bar line.
        position += 1e-7
        index = bisect_right(self._meters, position, key=lambda item: item[0]) - 1
        tick, first_measure, length = self._meters[index]
        return min(self.measures, first_measure + int((position - tick) // float(length)))

    def schedule(self, keep_setup=True, *, allow_tg300b=False, allow_lcd=False):
        return [entry for entry in self._events if _include_message(entry[3], keep_setup, allow_tg300b, allow_lcd)]

    def plan(self, events, measure, token, loop=None):
        last = loop[1] if loop else self.measures
        end = self.duration if last == self.measures else self.measure_time(last + 1)
        end_index = len(events) if last == self.measures else bisect_left(events, end, key=lambda item: item[0])

        def section(at, repeating=False):
            start = self.measure_time(at)
            index = bisect_left(events, start, key=lambda item: item[0])
            body = events[index:end_index]
            note_channels = frozenset((port, raw[0] & 15) for _, _, port, raw in body if raw[0] >> 4 in (8, 9))
            prior = _prior_state(events, index)
            if repeating and not any(raw[0] == 0xf0 for _, _, _, raw in body):
                # During a repeat, restore the channels whose settings changed and
                # the pedal state released at the loop boundary.
                changed = {(port, raw[0] & 15) for _, _, port, raw in body if _state_message(raw)}
                prior = [row for row in prior if row[3][0] < 0xf0 and
                         ((row[2], row[3][0] & 15) in changed or
                          (row[2], row[3][0] & 15) in note_channels and row[3][0] >> 4 == 11 and row[3][1] in (64, 66))]
            lead_in, setup = _lead_in(prior, start)
            return PlaybackSection(start, end, lead_in, (*setup, *body), note_channels)

        first = section(measure)
        repeat = section(loop[0], repeating=True) if loop else None
        return PlaybackPlan(token, first, repeat)


def _include_message(raw, keep_setup, allow_tg300b, allow_lcd):
    if raw[0] != 0xf0:
        kind = raw[0] >> 4
        return keep_setup or not (kind == 12 or (kind == 11 and raw[1] in _SETUP_CONTROLS))
    if not keep_setup and not allow_lcd:
        return False
    yamaha = len(raw) > 7 and raw[1] == 0x43 and raw[3] in (0x4c, 0x49, 0x44)
    display = (yamaha and raw[2] & 0xf0 == 0x10 and raw[3] == 0x4c and raw[4] in (0x06, 0x07))
    if display:
        return allow_lcd and is_lcd_packet(parse(raw))
    if not keep_setup:
        return False
    if raw in _GM_ON or (allow_tg300b and raw == TG300B_SYSTEM_ON):
        return True
    packet = parse(raw) if yamaha else None
    xg_reset = (packet is not None and packet.model == 0x4c and not packet.bulk
                and packet.address == (0, 0, 0x7e) and packet.data == b'\x00')
    return xg_reset or is_setup_packet(packet)


def _state_message(raw):
    kind = raw[0] >> 4
    return raw[0] == 0xf0 or kind in (12, 13, 14) or (kind == 11 and raw[1] not in (120, 123))


def _prior_state(events, limit):
    retained = {}
    continuous = {}
    for index in range(limit):
        row = events[index]
        _, _, port, raw = row
        if not _state_message(raw):
            continue
        kind = raw[0] >> 4
        if raw[0] == 0xf0 or kind == 12 or (kind == 11 and raw[1] >= 121):
            continuous.clear()
        if kind in (13, 14) or (kind == 11 and raw[1] in _CONTINUOUS_CONTROLS):
            key = port, raw[0], raw[1] if kind == 11 else None
            previous = continuous.get(key)
            if previous is not None:
                retained.pop(previous)
            continuous[key] = index
        retained[index] = row
    return list(retained.values())


def _lead_in(prior, start):
    elapsed = 0.0
    setup = []
    for index, (_, _, port, raw) in enumerate(prior):
        setup.append((elapsed, index - len(prior), port, raw))
        if raw[0] == 0xf0:
            elapsed += .1 if _is_synth_reset(raw) else .15 if raw[2] & 0xf0 == 0 else .025
    return elapsed, [(start + (time - elapsed), order, port, raw) for time, order, port, raw in setup]


def load_midi(path, keep_setup=True, *, allow_tg300b=False, allow_lcd=False):
    return MidiSong(path).schedule(keep_setup, allow_tg300b=allow_tg300b, allow_lcd=allow_lcd)
