"""Possible channeling: a sudden pressure fall or flow rise during extraction (#149)."""

import io
import json
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import jsonschema
from jsonschema import Draft202012Validator

from baristaos import channeling_guard
from baristaos.channeling_guard import (
    DEFAULT_THRESHOLDS,
    ENV_NAMES,
    TIP,
    ChannelingThresholds,
    channeling_at,
    channeling_fields,
    thresholds_from_env,
)
from baristaos.machine_state import MachineStateClassifier
from baristaos.shot_history import ShotHistory
from baristaos.test.test_appartamento_warmup import MilliClock
from baristaos.test.test_contracts import SHOT_SCHEMA, _response_schema
from baristaos.volume_guard import shot_volume_suspect

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
REPLAY_JSON = ROOT / "contracts" / "replay" / "appartamento_2026_12_08.json"
SESSION_CSV = ROOT / "baristaos" / "test" / "replay" / "session.csv"

# The Pi stores a curve point about three times a second.
STEP = 1.0 / 3.0


def curve(
    seconds=30.0,
    preinfusion=6.0,
    head=9.0,
    flow=1.8,
    change=None,
):
    """A 3 Hz shot: preinfusion near 3 bar, extraction at ``head``, ramp-down.

    ``change(t, head, flow)`` returns the readings to store at ``t``, so
    one test can add a dip, a spike or noise to an otherwise clean shot.
    The last 1.2 s is a normal ramp-down: pressure falls to 3 bar and
    flow rises as the shot is stopped.
    """
    samples = []
    count = int(round(seconds / STEP))
    for index in range(count + 1):
        t = min(index * STEP, seconds)
        if t < 2.0:
            bar, mls = 3.0 * t / 2.0, 0.5
        elif t < preinfusion:
            bar, mls = 3.0, 0.6
        elif t < preinfusion + 1.5:
            along = (t - preinfusion) / 1.5
            bar, mls = 3.0 + (head - 3.0) * along, 0.6 + (flow - 0.6) * along
        else:
            bar, mls = head, flow
        stop = seconds - 1.2
        if t > stop:
            along = (t - stop) / 1.2
            bar = head - (head - 3.0) * along
            mls = flow + 0.8 * along
        if change is not None:
            bar, mls = change(t, bar, mls)
        samples.append(
            {
                "t": round(t, 2),
                "head_bar": round(bar, 2),
                "boiler_bar": 1.2,
                "flow_mls": round(mls, 2),
            }
        )
    return samples


def shot(samples, seconds=30.0, ml=36.0, shot_id=1):
    return {
        "id": shot_id,
        "started_at": "2026-12-15T08:00:00+02:00",
        "seconds": seconds,
        "ml": ml,
        "peak_head_bar": max(point["head_bar"] for point in samples),
        "peak_boiler_bar": 1.2,
        "peak_flow_mls": max(point["flow_mls"] for point in samples),
        "samples": samples,
        "clock_synced": True,
    }


def drop_at(moment, bar=1.8, until=28.8):
    """Pressure falls by ``bar`` at ``moment`` and stays down until ``until``."""

    def change(t, head, flow):
        if moment <= t < until:
            return head - bar, flow
        return head, flow

    return change


def flow_spike_at(moment, mls=1.2):
    """Flow rises by ``mls`` at ``moment`` and stays up. Pressure holds."""

    def change(t, head, flow):
        if moment <= t < 28.8:
            return head, flow + mls
        return head, flow

    return change


def _fixture(number):
    return json.loads((FIXTURES / f"shot-{number}.json").read_text(encoding="utf-8"))


class TestSyntheticCurves(unittest.TestCase):
    def test_a_clean_shot_is_not_flagged(self):
        self.assertIsNone(channeling_at(curve(), 30.0))

    def test_a_pressure_dip_in_preinfusion_is_not_flagged(self):
        def dip(t, head, flow):
            # Below the brew level: the puck is still wetting.
            if 3.0 <= t < 4.4:
                return 0.8, 2.6
            return head, flow

        self.assertIsNone(channeling_at(curve(change=dip), 30.0))

    def test_a_normal_ramp_down_is_not_flagged(self):
        # Steeper than the default curve: 9 to 2 bar and flow up by 1.7
        # ml/s over the last 1.5 s, as when the pump is stopped.
        def stop(t, head, flow):
            if t > 28.5:
                along = (t - 28.5) / 1.5
                return 9.0 - 7.0 * along, 1.8 + 1.7 * along
            return head, flow

        self.assertIsNone(channeling_at(curve(change=stop), 30.0))

    def test_a_mid_extraction_pressure_drop_is_flagged(self):
        moment = channeling_at(curve(change=drop_at(18.0)), 30.0)
        self.assertIsNotNone(moment)
        self.assertGreaterEqual(moment, 18.0)
        self.assertLess(moment, 18.0 + 2 * STEP)

    def test_a_drop_of_two_readings_still_counts(self):
        def dip(t, head, flow):
            if 18.0 <= t < 18.6:
                return head - 2.0, flow
            return head, flow

        self.assertIsNotNone(channeling_at(curve(change=dip), 30.0))

    def test_a_mid_extraction_flow_spike_is_flagged(self):
        moment = channeling_at(curve(change=flow_spike_at(18.0)), 30.0)
        self.assertIsNotNone(moment)
        self.assertGreaterEqual(moment, 18.0)
        self.assertLess(moment, 18.0 + 2 * STEP)

    def test_a_flow_rise_with_rising_pressure_is_not_a_channel(self):
        # More pressure pushes more flow through a sound puck.
        def push(t, head, flow):
            if 18.0 <= t < 28.8:
                return head + 1.5, flow + 1.2
            return head, flow

        self.assertIsNone(channeling_at(curve(change=push), 30.0))

    def test_a_flow_rise_while_pressure_falls_a_little_is_flagged(self):
        def give(t, head, flow):
            if 18.0 <= t < 28.8:
                return head - 0.6, flow + 1.1
            return head, flow

        self.assertIsNotNone(channeling_at(curve(change=give), 30.0))

    def test_a_stall_with_filled_points_is_not_flagged(self):
        # The render loop stalled from 15 s to 18 s. The filled points
        # repeat the last reading, and the next real reading is lower.
        # The fall happened somewhere in those 3 s, not suddenly.
        samples = [
            point
            for point in curve(change=drop_at(18.0))
            if not 15.0 < point["t"] < 18.0
        ]
        at = next(i for i, point in enumerate(samples) if point["t"] >= 18.0)
        held = dict(samples[at - 1])
        filled = []
        moment = held["t"] + 0.25
        while moment < 18.0 - 0.125:
            filled.append(dict(held, t=round(moment, 2), filled=True))
            moment += 0.25
        samples[at:at] = filled
        self.assertTrue(any(point.get("filled") for point in samples))
        self.assertIsNone(channeling_at(samples, 30.0))
        # Without the mark, the last held point to the next reading is a
        # 1.8 bar fall in a quarter second.
        unmarked = [{k: v for k, v in p.items() if k != "filled"} for p in samples]
        self.assertIsNotNone(channeling_at(unmarked, 30.0))

    def test_filled_points_never_count_as_readings(self):
        samples = curve()
        for point in samples:
            if 18.0 <= point["t"] < 20.0:
                point.update(head_bar=6.0, flow_mls=3.5, filled=True)
        self.assertIsNone(channeling_at(samples, 30.0))

    def test_noisy_samples_are_not_flagged(self):
        noise = random.Random(149)

        def jitter(t, head, flow):
            head += noise.uniform(-0.35, 0.35)
            # The meter steps 0.17 ml/s, and wobbles one step either way.
            flow = round(flow / 0.17) * 0.17 + 0.17 * noise.choice((-1, 0, 0, 1))
            # Every seventh reading is way off, alone. One reading is a
            # glitch. Two in a row would be a real dip, and would count.
            if round(t / STEP) % 7 == 3:
                if noise.random() < 0.5:
                    head -= 2.5
                else:
                    flow += 1.5
            return head, max(flow, 0.0)

        for _ in range(20):
            samples = curve(change=jitter)
            self.assertIsNone(channeling_at(samples, 30.0))

    def test_noise_does_not_hide_a_real_drop(self):
        noise = random.Random(149)
        dropped = drop_at(18.0, bar=2.0)

        def jitter(t, head, flow):
            head, flow = dropped(t, head, flow)
            return head + noise.uniform(-0.3, 0.3), flow

        moment = channeling_at(curve(change=jitter), 30.0)
        self.assertIsNotNone(moment)
        self.assertAlmostEqual(moment, 18.0, delta=1.0)

    def test_a_lone_last_flow_reading_is_not_evidence(self):
        # Flow stops reporting after 18 s, so the spike at 18 s is the last
        # flow reading and has no later neighbour to confirm it.
        def spike_then_silence(after):
            samples = curve()
            for point in samples:
                if point["t"] == 18.0:
                    point["flow_mls"] = 3.0
                elif point["t"] > after:
                    point["flow_mls"] = None
            return samples

        self.assertIsNone(channeling_at(spike_then_silence(18.0), 30.0))
        # One more normal reading at 18.33 s: the median removes the spike.
        normal = spike_then_silence(18.33)
        self.assertIsNone(channeling_at(normal, 30.0))
        # A rise that lasts two readings still counts, ending the series or not.
        lasting = spike_then_silence(18.33)
        lasting[[point["t"] for point in lasting].index(18.33)]["flow_mls"] = 3.0
        self.assertEqual(channeling_at(lasting, 30.0), 18.0)

    def test_a_lone_last_pressure_dip_is_not_evidence_with_no_tail(self):
        def held(t, head, flow):
            return (9.0, 1.8) if t >= 7.5 else (head, flow)

        no_tail = ChannelingThresholds(tail_seconds=0.0)
        samples = curve(change=held)
        samples[-1]["head_bar"] = 7.0
        self.assertIsNone(channeling_at(samples, 30.0, thresholds=no_tail))
        samples[-2]["head_bar"] = 7.0
        self.assertEqual(
            channeling_at(samples, 30.0, thresholds=no_tail), samples[-2]["t"]
        )

    def test_a_suspect_volume_checks_pressure_only(self):
        spike = curve(change=flow_spike_at(18.0))
        self.assertIsNotNone(channeling_at(spike, 30.0, volume_suspect=False))
        self.assertIsNone(channeling_at(spike, 30.0, volume_suspect=True))
        drop = curve(change=drop_at(18.0))
        self.assertIsNotNone(channeling_at(drop, 30.0, volume_suspect=True))

    def test_the_first_sign_is_the_time_reported(self):
        def both(t, head, flow):
            head, flow = flow_spike_at(12.0)(t, head, flow)
            return drop_at(20.0)(t, head, flow)

        moment = channeling_at(curve(change=both), 30.0)
        self.assertGreaterEqual(moment, 12.0)
        self.assertLess(moment, 13.0)

    def test_fields_carry_the_time_only_when_flagged(self):
        self.assertEqual(
            channeling_fields(curve(), 30.0), {"possible_channeling": False}
        )
        flagged = channeling_fields(curve(change=drop_at(18.0)), 30.0)
        self.assertTrue(flagged["possible_channeling"])
        self.assertEqual(
            flagged["channeling_at"], channeling_at(curve(change=drop_at(18.0)), 30.0)
        )

    def test_the_tip_is_the_one_in_the_issue(self):
        self.assertEqual(TIP, "Check puck prep: distribution, tamp and dose.")


class TestExtractionWindow(unittest.TestCase):
    def test_extraction_starts_after_the_brew_level_and_the_settle(self):
        # Brew level is reached at about 7.0 s. A drop at 8.5 s is inside
        # the 2 s settle; at 10.0 s it is extraction.
        self.assertIsNone(channeling_at(curve(change=drop_at(8.5)), 30.0))
        self.assertIsNotNone(channeling_at(curve(change=drop_at(10.0)), 30.0))
        quick = ChannelingThresholds(settle_seconds=0.0)
        self.assertIsNotNone(
            channeling_at(curve(change=drop_at(8.5)), 30.0, thresholds=quick)
        )

    def test_a_higher_brew_level_starts_extraction_later(self):
        # Head peaks at 9 bar: a 9.5 bar level is never reached.
        late = ChannelingThresholds(brew_bar=9.5)
        self.assertIsNone(
            channeling_at(curve(change=drop_at(18.0)), 30.0, thresholds=late)
        )

    def test_extraction_ends_the_tail_before_the_end(self):
        def brief(moment):
            def change(t, head, flow):
                if moment <= t < moment + 1.0:
                    return head - 2.0, flow
                return head, flow

            return change

        self.assertIsNone(channeling_at(curve(change=brief(27.5)), 30.0))
        self.assertIsNotNone(channeling_at(curve(change=brief(25.5)), 30.0))
        short_tail = ChannelingThresholds(tail_seconds=1.0)
        self.assertIsNotNone(
            channeling_at(curve(change=brief(27.5)), 30.0, thresholds=short_tail)
        )

    def test_the_end_is_the_saved_duration_when_the_curve_runs_on(self):
        # Shot 76 kept recording long after the pour. The pressure falls
        # after ``seconds`` are not extraction.
        samples = curve(seconds=45.0, change=drop_at(29.0, until=43.0))
        self.assertIsNone(channeling_at(samples, 30.0))
        self.assertIsNotNone(channeling_at(samples, None))

    def test_a_pause_moves_the_end_on_the_samples_clock(self):
        # 30 flowing seconds with a 6 s pause after 12 s: nothing is stored
        # while paused, and ``t`` runs on through it, so the curve ends at
        # 36 s. A drop at 29 s on that clock is 7 s before the end.
        def paused(samples):
            return [
                dict(point, t=round(point["t"] + 6.0, 2))
                if point["t"] > 12.0
                else point
                for point in samples
            ]

        samples = paused(curve(change=drop_at(23.0)))
        self.assertEqual(samples[-1]["t"], 36.0)
        moment = channeling_at(samples, 30.0)
        self.assertIsNotNone(moment)
        self.assertAlmostEqual(moment, 29.0, delta=0.7)
        # The ramp-down at the true end is still in the tail.
        self.assertIsNone(channeling_at(paused(curve()), 30.0))

    def test_only_a_gap_before_the_end_is_a_pause(self):
        pour_end = channeling_guard._pour_end
        steady = [{"t": round(index * STEP, 2)} for index in range(91)]
        self.assertEqual(pour_end(steady, 30.0), 30.0)
        self.assertIsNone(pour_end(steady, None))
        # A 4 s gap at 10 s moves the end by its length.
        gapped = [
            dict(point, t=round(point["t"] + 4.0, 2)) if point["t"] > 10.0 else point
            for point in steady
        ]
        self.assertAlmostEqual(pour_end(gapped, 30.0), 34.33, places=2)
        # The same gap after the end, as in a curve that ran on: no change.
        late = [
            dict(point, t=round(point["t"] + 4.0, 2)) if point["t"] > 31.0 else point
            for point in steady + [{"t": 31.0 + index * STEP} for index in range(1, 9)]
        ]
        self.assertEqual(pour_end(late, 30.0), 30.0)
        # A stall bridged with filled points is flowing time, not a pause.
        bridged = steady[:31] + [
            {"t": round(10.0 + index * 0.25, 2), "filled": True}
            for index in range(1, 8)
        ]
        bridged += [point for point in steady if point["t"] > 12.0]
        self.assertEqual(pour_end(bridged, 30.0), 30.0)
        # Unreadable or repeated times are passed over.
        self.assertEqual(pour_end([None, {"t": "x"}, {"t": 1}, {"t": 1}], 30.0), 30.0)

    def test_the_end_is_the_last_reading_when_the_curve_is_shorter(self):
        samples = [point for point in curve(change=drop_at(18.0)) if point["t"] <= 20.0]
        self.assertIsNone(channeling_at(samples, 30.0))
        samples = [point for point in curve(change=drop_at(18.0)) if point["t"] <= 22.0]
        self.assertIsNotNone(channeling_at(samples, 30.0))

    def test_a_shot_that_never_reaches_the_brew_level_is_not_flagged(self):
        self.assertIsNone(channeling_at(curve(head=5.0, change=drop_at(18.0)), 30.0))
        self.assertIsNone(channeling_at(_fixture(78)["samples"], 3.8))

    def test_a_drop_exactly_at_the_threshold_counts(self):
        self.assertIsNotNone(channeling_at(curve(change=drop_at(18.0, bar=1.5)), 30.0))
        self.assertIsNone(channeling_at(curve(change=drop_at(18.0, bar=1.4)), 30.0))

    def test_the_window_bounds_how_fast_the_fall_is(self):
        def slide(t, head, flow):
            # 2 bar over 4 s: a declining profile, not a channel.
            if 16.0 <= t < 20.0:
                return head - 0.5 * (t - 16.0), flow
            if 20.0 <= t < 28.8:
                return head - 2.0, flow
            return head, flow

        self.assertIsNone(channeling_at(curve(change=slide), 30.0))
        wide = ChannelingThresholds(window_seconds=5.0)
        self.assertIsNotNone(channeling_at(curve(change=slide), 30.0, thresholds=wide))

    def test_thresholds_change_the_result(self):
        firm = ChannelingThresholds(drop_bar=2.0, flow_rise_mls=1.5)
        self.assertIsNone(
            channeling_at(curve(change=drop_at(18.0)), 30.0, thresholds=firm)
        )
        self.assertIsNone(
            channeling_at(curve(change=flow_spike_at(18.0)), 30.0, thresholds=firm)
        )

    def test_unreadable_input_is_not_flagged(self):
        for samples in (None, [], curve()[:2], ["x", 3, None]):
            self.assertIsNone(channeling_at(samples, 30.0))
        broken = curve(change=drop_at(18.0))
        for point in broken:
            if point["t"] >= 17.0:
                point["head_bar"] = True
        self.assertIsNone(channeling_at(broken, 30.0))
        missing_time = [dict(point, t=None) for point in curve(change=drop_at(18.0))]
        self.assertIsNone(channeling_at(missing_time, 30.0))
        nan = [dict(point, head_bar=float("nan")) for point in curve()]
        self.assertIsNone(channeling_at(nan, 30.0))

    def test_whole_number_readings_count(self):
        samples = [
            {k: int(round(v)) if k != "t" else v for k, v in point.items()}
            for point in curve(change=drop_at(18.0, bar=2.0))
        ]
        self.assertIsInstance(samples[40]["head_bar"], int)
        self.assertIsNotNone(channeling_at(samples, 30))

    def test_a_shot_too_short_for_extraction_is_not_flagged(self):
        # Brew level at about 7 s, plus the settle, is past 12 s minus the tail.
        short = curve(seconds=12.0, change=drop_at(9.5, until=11.0))
        self.assertIsNone(channeling_at(short, 12.0))

    def test_the_median_keeps_short_series_as_read(self):
        self.assertEqual(channeling_guard._median3([]), [])
        self.assertEqual(channeling_guard._median3([4.0, 1.0]), [4.0, 1.0])
        self.assertEqual(
            channeling_guard._median3([9.0, 1.0, 9.0, 9.0]), [9.0, 9.0, 9.0, 9.0]
        )

    def test_missing_flow_readings_still_check_pressure(self):
        samples = [dict(point, flow_mls=None) for point in curve(change=drop_at(18.0))]
        self.assertIsNotNone(channeling_at(samples, 30.0))
        quiet = [dict(point, flow_mls=None) for point in curve()]
        self.assertIsNone(channeling_at(quiet, 30.0))

    def test_out_of_order_readings_are_skipped(self):
        samples = curve(change=drop_at(18.0))
        samples.insert(60, dict(samples[10]))
        self.assertIsNotNone(channeling_at(samples, 30.0))
        self.assertIsNone(channeling_at(curve() + [dict(curve()[50])], 30.0))


def _play_replay_json():
    """Play the shared replay JSON, not the Python fixture, through the Pi."""
    payload = json.loads(REPLAY_JSON.read_text(encoding="utf-8"))
    clock = MilliClock()
    history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
    with mock.patch("baristaos.machine_state.monotonic", clock):
        classifier = MachineStateClassifier(shot_history=history)
        total = 0.0
        for sequence in payload["sequences"]:
            previous = None
            for t, head, boiler, flow in sequence["samples"]:
                if previous is None:
                    clock.advance(1.0)
                else:
                    clock.advance(t - previous)
                    total += flow * (t - previous)
                previous = t
                classifier.update(head, boiler, flow_mls=flow, total_ml=total)
    return history


class TestReplayShots(unittest.TestCase):
    """Normal shots from the device and the recordings are never flagged."""

    def test_the_appartamento_replay_shot_is_not_flagged(self):
        history = _play_replay_json()
        shots = history.list_payload()["shots"]
        self.assertEqual(len(shots), 1)
        self.assertFalse(shots[0]["possible_channeling"])
        served = history.get(shots[0]["id"])
        self.assertFalse(served["possible_channeling"])
        self.assertNotIn("channeling_at", served)
        # The replay curve has a one-reading spike to 12.45 bar and back.
        # Smoothing is what keeps that from reading as a 1.7 bar fall.
        heads = [point["head_bar"] for point in served["samples"]]
        self.assertIn(12.45, heads)

    def test_the_recorded_session_shots_are_not_flagged(self):
        from baristaos.sim.session import replay_recording

        app, _ = replay_recording(str(SESSION_CSV))
        history = app.web_server.shot_history
        shots = history.list_payload()["shots"]
        self.assertEqual(len(shots), 3)
        for summary in shots:
            self.assertFalse(summary["possible_channeling"], summary["id"])
            self.assertFalse(history.get(summary["id"])["possible_channeling"])

    def test_the_session_shots_would_flag_without_the_settle(self):
        # The flow meter's 1 s window fills as the pour starts, with
        # pressure already flat at 9 bar. That is what the settle is for.
        from baristaos.sim.session import replay_recording

        app, _ = replay_recording(str(SESSION_CSV))
        history = app.web_server.shot_history
        eager = ChannelingThresholds(settle_seconds=0.0)
        flagged = [
            channeling_at(
                history.get(item["id"])["samples"], item["seconds"], False, eager
            )
            for item in history.list_payload()["shots"]
        ]
        self.assertTrue(all(moment is not None for moment in flagged), flagged)

    def test_the_device_fixtures_are_not_flagged(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "shot_history.json"
        records = [_fixture(number) for number in (76, 78, 79, 80)]
        path.write_text(
            json.dumps({"version": 1, "next_id": 81, "shots": records}),
            encoding="utf-8",
        )
        history = ShotHistory(state_path=str(path), now=lambda: 1_700_000_000.0)
        self.addCleanup(history.close)
        for number in (76, 78, 79, 80):
            served = history.get(number)
            self.assertFalse(served["possible_channeling"], number)
            self.assertNotIn("channeling_at", served)
        self.assertTrue(history.get(79)["volume_suspect"])
        self.assertTrue(history.get(80)["volume_suspect"])

    def test_shot_80_is_pressure_only_because_its_flow_is_broken(self):
        # Shot 80's flow jumps from 10 to 13 ml/s at 12 bar. That is the
        # volume bug (#143), not a channel. Trusting it would flag the shot.
        record = _fixture(80)
        self.assertTrue(shot_volume_suspect(record["ml"], record["samples"]))
        self.assertIsNone(channeling_at(record["samples"], record["seconds"], True))
        self.assertIsNotNone(channeling_at(record["samples"], record["seconds"], False))

    def test_the_end_of_each_device_shot_is_outside_extraction(self):
        # 76, 79 and 80 each fall 1.6 to 2.1 bar as the shot is stopped.
        # With no tail, those falls would flag.
        bare = ChannelingThresholds(tail_seconds=0.0)
        for number in (76, 79, 80):
            record = _fixture(number)
            moment = channeling_at(record["samples"], record["seconds"], True, bare)
            self.assertIsNotNone(moment, number)
            self.assertGreater(moment, record["seconds"] - 2.0, number)


class TestServedNotStored(unittest.TestCase):
    def _log(self, records):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "shot_history.json"
        path.write_text(
            json.dumps({"version": 1, "next_id": len(records) + 1, "shots": records}),
            encoding="utf-8",
        )
        return path

    def test_an_old_saved_shot_is_flagged_when_served_and_its_file_is_untouched(self):
        old = shot(curve(change=drop_at(18.0)))
        path = self._log([old])
        before = path.read_text(encoding="utf-8")
        history = ShotHistory(state_path=str(path), now=lambda: 1_700_000_000.0)
        self.addCleanup(history.close)
        served = history.get(1)
        self.assertTrue(served["possible_channeling"])
        self.assertAlmostEqual(served["channeling_at"], 18.0, delta=0.7)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        # A later commit rewrites the file. The old entry still has no flag.
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.2)
        saved = history.commit(28.0, 36.0)
        self.assertFalse(saved["possible_channeling"])
        stored = json.loads(path.read_text(encoding="utf-8"))["shots"]
        for record in stored:
            self.assertNotIn("possible_channeling", record)
            self.assertNotIn("channeling_at", record)

    def test_summaries_and_the_status_block_carry_the_flag(self):
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        for change in (None, drop_at(18.0)):
            history.open()
            for point in curve(change=change):
                history.sample(
                    point["t"],
                    point["head_bar"],
                    point["boiler_bar"],
                    point["flow_mls"],
                )
            history.commit(30.0, 36.0)
        newest, oldest = history.list_payload()["shots"]
        self.assertTrue(newest["possible_channeling"])
        self.assertIn("channeling_at", newest)
        self.assertNotIn("samples", newest)
        self.assertFalse(oldest["possible_channeling"])
        self.assertNotIn("channeling_at", oldest)
        recent = history.status_summary()["recent"]
        self.assertEqual(
            [item["possible_channeling"] for item in recent], [True, False]
        )

    def test_the_log_uses_its_own_thresholds(self):
        path = self._log([shot(curve(change=drop_at(18.0)))])
        firm = ChannelingThresholds(drop_bar=2.5)
        history = ShotHistory(
            state_path=str(path), now=lambda: 1_700_000_000.0, channeling=firm
        )
        self.addCleanup(history.close)
        self.assertIs(history.channeling, firm)
        self.assertFalse(history.get(1)["possible_channeling"])
        default = ShotHistory(state_path=None)
        self.assertIs(default.channeling, DEFAULT_THRESHOLDS)

    def test_each_shot_is_worked_out_once(self):
        path = self._log(
            [shot(curve(), shot_id=1), shot(curve(change=drop_at(18.0)), shot_id=2)]
        )
        history = ShotHistory(state_path=str(path), now=lambda: 1_700_000_000.0)
        self.addCleanup(history.close)
        real = channeling_guard.channeling_fields
        with mock.patch(
            "baristaos.shot_history.channeling_fields", side_effect=real
        ) as counted:
            for _ in range(3):
                history.get(1)
                history.list_payload()
                history.status_summary()
        self.assertEqual(counted.call_count, 2)
        self.assertTrue(history.get(2)["possible_channeling"])

    def test_shots_that_leave_the_log_leave_the_cache(self):
        history = ShotHistory(state_path=None, max_shots=2)
        for _ in range(4):
            history.open()
            history.sample(0.0, 9.0, 1.2, 1.2)
            history.commit(28.0, 36.0)
            history.list_payload()
        kept = {item["id"] for item in history.list_payload()["shots"]}
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.2)
        history.commit(28.0, 36.0)
        self.assertLessEqual(set(history._channeling_by_id), kept | {5})
        self.assertLessEqual(len(history._channeling_by_id), 3)

    def test_a_flagged_shot_matches_the_contracts(self):
        path = self._log([shot(curve(change=drop_at(18.0)))])
        history = ShotHistory(state_path=str(path), now=lambda: 1_700_000_000.0)
        self.addCleanup(history.close)
        Draft202012Validator(SHOT_SCHEMA).validate(history.get(1))
        jsonschema.validate(history.list_payload(), _response_schema("/api/shots"))
        bad = dict(history.get(1), channeling_at=-1.0)
        with self.assertRaises(jsonschema.ValidationError):
            Draft202012Validator(SHOT_SCHEMA).validate(bad)
        bad = dict(history.get(1), possible_channeling="yes")
        with self.assertRaises(jsonschema.ValidationError):
            Draft202012Validator(SHOT_SCHEMA).validate(bad)


class TestConfiguration(unittest.TestCase):
    def _parse(self, env):
        out = io.StringIO()
        with redirect_stdout(out):
            chosen = thresholds_from_env(env)
        return chosen, out.getvalue()

    def test_nothing_set_keeps_the_defaults(self):
        chosen, printed = self._parse({})
        self.assertEqual(chosen, DEFAULT_THRESHOLDS)
        self.assertEqual(printed, "")
        self.assertEqual(
            DEFAULT_THRESHOLDS,
            ChannelingThresholds(
                brew_bar=6.0,
                settle_seconds=2.0,
                tail_seconds=3.0,
                window_seconds=1.5,
                drop_bar=1.5,
                flow_rise_mls=1.0,
            ),
        )

    def test_blank_values_keep_the_defaults_quietly(self):
        chosen, printed = self._parse({name: "  " for name in ENV_NAMES})
        self.assertEqual(chosen, DEFAULT_THRESHOLDS)
        self.assertEqual(printed, "")

    def test_valid_values_are_used(self):
        chosen, printed = self._parse(
            {
                "CHANNELING_BREW_BAR": "7",
                "CHANNELING_SETTLE_SECONDS": "0",
                "CHANNELING_TAIL_SECONDS": " 4.5 ",
                "CHANNELING_WINDOW_SECONDS": "0.5",
                "CHANNELING_DROP_BAR": "2",
                "CHANNELING_FLOW_RISE_MLS": "1.25",
            }
        )
        self.assertEqual(printed, "")
        self.assertEqual(
            chosen,
            ChannelingThresholds(
                brew_bar=7.0,
                settle_seconds=0.0,
                tail_seconds=4.5,
                window_seconds=0.5,
                drop_bar=2.0,
                flow_rise_mls=1.25,
            ),
        )

    def test_invalid_values_are_refused_with_a_warning(self):
        cases = {
            "CHANNELING_BREW_BAR": ("0", "-3", "20.5", "nine"),
            "CHANNELING_SETTLE_SECONDS": ("-0.1", "31"),
            "CHANNELING_TAIL_SECONDS": ("-1", "inf"),
            "CHANNELING_WINDOW_SECONDS": ("0.49", "0", "11"),
            "CHANNELING_DROP_BAR": ("0", "nan", "1,5"),
            "CHANNELING_FLOW_RISE_MLS": ("-1", "", "21"),
        }
        field_of = dict(zip(ENV_NAMES, ChannelingThresholds.__dataclass_fields__))
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    chosen, printed = self._parse({name: value})
                    self.assertEqual(chosen, DEFAULT_THRESHOLDS)
                    if value == "":
                        self.assertEqual(printed, "")
                        continue
                    self.assertIn("WARNING", printed)
                    self.assertIn(name, printed)
                    default = getattr(DEFAULT_THRESHOLDS, field_of[name])
                    self.assertIn(f"default {default:g}", printed)

    def test_one_bad_value_keeps_the_good_ones(self):
        chosen, printed = self._parse(
            {"CHANNELING_DROP_BAR": "abc", "CHANNELING_TAIL_SECONDS": "5"}
        )
        self.assertEqual(chosen.drop_bar, DEFAULT_THRESHOLDS.drop_bar)
        self.assertEqual(chosen.tail_seconds, 5.0)
        self.assertEqual(printed.count("WARNING"), 1)

    def test_the_process_environment_is_read_by_default(self):
        with mock.patch.dict("os.environ", {"CHANNELING_DROP_BAR": "2.25"}):
            self.assertEqual(thresholds_from_env().drop_bar, 2.25)

    def test_every_variable_and_default_is_in_the_readme(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name, field in zip(ENV_NAMES, ChannelingThresholds.__dataclass_fields__):
            default = getattr(DEFAULT_THRESHOLDS, field)
            line = f'export {name}="{default:g}"'
            self.assertTrue(line in readme, f"README is missing {line}")
        for text in ("Possible channeling", TIP):
            self.assertTrue(text in readme, f"README is missing {text}")

    def test_the_readme_says_channeling_before_the_brew_level_is_not_flagged(self):
        # The detector looks at extraction only, which starts at brew_bar,
        # so a channel in preinfusion is not flagged. The README says so.
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("#### Possible channeling") :]
        section = " ".join(section[: section.index("\n### ")].split())
        brew = f"{DEFAULT_THRESHOLDS.brew_bar:g}"
        self.assertEqual(brew, "6")
        self.assertIn(
            "A shot that channels before head pressure reaches "
            f"`CHANNELING_BREW_BAR` ({brew} bar by default) is not flagged, "
            "because extraction has not started.",
            section,
        )

    def test_main_reads_the_thresholds_into_the_shot_log(self):
        from baristaos.test.test_main_import import _NO_SENSORS, TestMainImport

        script = (
            _NO_SENSORS
            + """
_, _, _, serve, _ = main.build_from_env(sim=False)
print("DROP", serve.shot_history.channeling.drop_bar)
print("WINDOW", serve.shot_history.channeling.window_seconds)
"""
        )
        runner = TestMainImport("test_import_with_web_enabled_creates_no_state")
        runner.setUp()
        try:
            result = runner._run(
                script,
                CHANNELING_DROP_BAR="2.5",
                CHANNELING_WINDOW_SECONDS="fast",
            )
        finally:
            runner.doCleanups()
        self.assertIn("DROP 2.5", result.stdout)
        self.assertIn("WINDOW 1.5", result.stdout)
        self.assertIn("WARNING: CHANNELING_WINDOW_SECONDS='fast'", result.stdout)


if __name__ == "__main__":
    unittest.main()
