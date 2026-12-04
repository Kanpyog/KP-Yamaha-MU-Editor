"""Regression checks for the SMF measure timeline and A/B playback."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import mido

from kp_mu_editor.engine import Engine
from kp_mu_editor.playback import MidiSong


class MeasurePlayback(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'measures.mid'

    def song(self, *tracks, ppqn=480):
        file = mido.MidiFile(type=int(len(tracks) > 1), ticks_per_beat=ppqn)
        file.tracks.extend(mido.MidiTrack(track) for track in tracks)
        file.save(self.path)
        return MidiSong(self.path)

    def test_200_measures_and_end_of_track_rest(self):
        note = mido.Message('note_on', note=60, time=0)
        song = self.song([note, mido.MetaMessage('end_of_track', time=200 * 1920)])
        self.assertEqual(song.measures, 200)
        self.assertEqual(song.measure_time(200), 398)
        self.assertEqual(song.measure_at(song.duration), 200)
        plan = song.plan(song.schedule(), 200, 1)
        self.assertEqual((plan.first.start, plan.first.end, plan.first.events), (398, 400, ()))

    def test_format_1_tempo_change_and_alternating_time_signatures(self):
        song = self.song([
            mido.MetaMessage('set_tempo', tempo=750_000, time=960),
            mido.MetaMessage('time_signature', numerator=3, denominator=4, time=960),
            mido.MetaMessage('time_signature', numerator=7, denominator=8, time=2880),
        ], [
            mido.Message('note_on', note=60, time=0),
            mido.Message('note_off', note=60, time=8160),
        ])
        self.assertEqual(song.measures, 5)
        times = [0, 2.5, 4.75, 7, 9.625]
        self.assertEqual([song.measure_time(bar) for bar in range(1, 6)], times)
        self.assertEqual([song.measure_at(seconds) for seconds in times], [1, 2, 3, 4, 5])
        self.assertEqual(song.measure_at(6.999), 3)
        self.assertEqual(song.duration, 12.25)

    def test_meter_change_during_a_measure_starts_the_next_measure(self):
        song = self.song([
            mido.MetaMessage('time_signature', numerator=3, denominator=8, time=0),
            mido.MetaMessage('time_signature', numerator=4, denominator=4, time=100),
            mido.MetaMessage('end_of_track', time=404),
        ], ppqn=101)
        self.assertEqual(song.measures, 2)
        self.assertAlmostEqual(song.measure_time(2), 100 * .5 / 101)

    def test_seek_restores_filtered_state_then_starts_at_the_bar(self):
        bank = mido.Message('control_change', control=32, value=8)
        voice = mido.Message('program_change', program=17)
        reset = mido.Message.from_bytes(bytes.fromhex('F0 43 10 4C 00 00 7E 00 F7'))
        note = mido.Message('note_on', note=64, time=3839)
        song = self.song([
            reset, bank, voice,
            mido.Message('note_on', note=60),
            mido.Message('control_change', control=7, value=80, time=1),
            mido.Message('control_change', control=7, value=90),
            note,
            mido.Message('note_off', note=64, time=480),
        ])
        section = song.plan(song.schedule(), 3, 1).first
        self.assertEqual(section.start, 4)
        self.assertAlmostEqual(section.lead_in, .1)
        self.assertEqual([list(raw) for _, _, _, raw in section.events], [
            reset.bytes(), bank.bytes(), voice.bytes(), [0xb0, 7, 90], note.bytes(), [0x80, 64, 64],
        ])
        self.assertTrue(all(row[0] <= section.start for row in section.events[:-1]))
        without_setup = song.plan(song.schedule(False), 3, 2).first
        self.assertEqual([list(row[3]) for row in without_setup.events], [note.bytes(), [0x80, 64, 64]])

    def test_loop_includes_b_and_repeats_after_its_trailing_rest(self):
        song = self.song([
            mido.Message('note_on', note=60),
            mido.Message('note_on', note=61, time=1920),
            mido.Message('note_on', note=62, time=1920),
            mido.Message('note_on', note=63, time=1920),
            mido.Message('note_off', note=63, time=1920),
        ])
        plan = song.plan(song.schedule(), 2, 17, (2, 3))
        engine = Engine(self.folder.name, start_worker=False)
        self.addCleanup(engine.close)
        engine.transport = SimpleNamespace(outputs={0: 1})
        sent = []
        done = []
        engine.finished.connect(lambda text, details: done.append(text))
        engine._requested_playback = plan.token
        engine._playback = plan
        clock = SimpleNamespace(now=100.0)
        with (patch('kp_mu_editor.engine.time.monotonic', lambda: clock.now),
              patch.object(engine, '_send', side_effect=lambda raw, port: sent.append(bytes(raw)))):
            engine._start_section(plan.first)
            engine._advance_playback()
            clock.now += 2
            engine._advance_playback()
            clock.now += 1.9
            engine._advance_playback()
            self.assertEqual(engine.playhead[0], 17)
            self.assertAlmostEqual(engine.playhead[1], 5.9)
            self.assertEqual([raw[1] for raw in sent if raw[0] == 0x90], [61, 62])
            clock.now = 104.0
            engine._advance_playback()
            self.assertEqual(engine.playhead, (17, 2))
            self.assertIn(bytes((0xb0, 120, 0)), sent)
            engine._advance_playback()
            self.assertEqual([raw[1] for raw in sent if raw[0] == 0x90], [61, 62, 61])
            self.assertEqual(done, [])
            engine.stop()
            clock.now += 5
            engine._advance_playback()
            self.assertEqual([raw[1] for raw in sent if raw[0] == 0x90], [61, 62, 61])

    def test_notes_only_repeat_does_not_replay_initialization(self):
        reset = mido.Message.from_bytes(bytes.fromhex('F0 43 10 4C 00 00 7E 00 F7'))
        song = self.song([
            reset,
            mido.Message('control_change', control=64, value=127),
            mido.Message('note_on', note=60, time=1920),
            mido.Message('note_on', note=62, time=1920),
            mido.MetaMessage('end_of_track', time=1920),
        ])
        plan = song.plan(song.schedule(), 2, 3, (2, 3))
        self.assertIn(bytes(reset.bytes()), [row[3] for row in plan.first.events])
        self.assertEqual(plan.repeat.lead_in, 0)
        self.assertEqual(plan.repeat.events[0][3], bytes((0xb0, 64, 127)))
        self.assertTrue(all(row[3][0] != 0xf0 for row in plan.repeat.events))
