"""Share to Visualizer: the file, the account on the Pi, and the upload.

The upload tests run against a local HTTP server standing in for
visualizer.coffee. Nothing here talks to the real site.
"""

import base64
import contextlib
import io
import json
import logging
import os
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import requests

from baristaos import visualizer
from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor
from baristaos.json_store import atomic_write_text as visualizer_atomic_write
from baristaos.shot_history import ShotHistory
from baristaos.test.test_status_server import FakeADC
from baristaos.visualizer import (
    NoCurve,
    UploadError,
    VisualizerClient,
    VisualizerCredentials,
    VisualizerInputError,
    VisualizerSaveError,
    VisualizerSettings,
    credentials_from_body,
    shot_file,
    shot_file_bytes,
    shot_filename,
)
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"

EMAIL = "barista@example.com"
PASSWORD = "s3cret-Pässwörd-9081"
TOKEN = "tok_9f8e7d6c5b4aSECRET"
BASIC = base64.b64encode(f"{EMAIL}:{PASSWORD}".encode()).decode()
SECRETS = (PASSWORD, TOKEN, BASIC)
SHOT_ID = "15d4ec9f-7f86-4f63-b2ac-cfce8277f33f"
HEADER = {"X-Espresso-Dashboard": "1"}


def fixture(number):
    return json.loads((FIXTURES / f"shot-{number}.json").read_text())


def served(number, **changes):
    """A fixture as GET /api/shots/<id> serves it, flags included."""
    history = ShotHistory(state_path=None)
    history._shots.append(dict(fixture(number), **changes))
    return history.get(number)


# What Visualizer makes of an upload. A mirror of Parsers::Base.parser_for and
# Parsers::DecentJson#parse in github.com/miharekar/visualizer (main, read
# 2026-12-15): JSON with a samples key goes to GaggiMate, any other object to
# DecentJson, which reads elapsed, pressure.pressure, flow.flow, timestamp and
# app.data.settings. A shot needs a sha, and the sha needs a timeframe and a
# series with data in it.
EXTRA_DATA_CAPTURE = (
    "drink_weight grinder_model grinder_setting bean_brand bean_type roast_level "
    "roast_date drink_tds drink_ey espresso_enjoyment espresso_notes bean_notes "
    "bean_weight DSx_bean_weight grinder_dose_weight enable_fahrenheit my_name "
    "skin sn"
).split()


def _dig(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def visualizer_reads(text):
    if not text.startswith("{"):
        return {"parser": "not JSON"}
    payload = json.loads(text)
    if "mill" in payload or "brewFlow" in payload:
        return {"parser": "Beanconqueror"}
    if "datapoints" in payload:
        return {"parser": "Gaggiuino"}
    if "samples" in payload:
        return {"parser": "Gaggimate"}
    if "profile_name" in payload and "data" in payload:
        return {"parser": "Meticulous"}
    if "phases" in payload or "stages" in payload:
        return {"parser": "profile"}
    timeframe = payload.get("elapsed")
    data = {
        "espresso_pressure": _dig(payload, "pressure", "pressure"),
        "espresso_flow": _dig(payload, "flow", "flow"),
    }
    settings = _dig(payload, "app", "data", "settings") or {}
    return {
        "parser": "DecentJson",
        "start_time": int(payload.get("timestamp") or 0),
        "timeframe": timeframe,
        "data": data,
        "extra": {key: settings[key] for key in EXTRA_DATA_CAPTURE if key in settings},
        "has_sha": bool(timeframe) and any(bool(series) for series in data.values()),
    }


# ---- the file --------------------------------------------------------------


class TestShotFile(unittest.TestCase):
    def test_the_fixtures_become_a_decent_json_file(self):
        for number in (76, 79):
            with self.subTest(shot=number):
                shot = served(number)
                body = shot_file(shot)
                self.assertNotIn("samples", body)
                self.assertTrue(
                    set(body) <= {"timestamp", "elapsed", "pressure", "flow", "app"}
                )
                self.assertEqual(set(body["pressure"]), {"pressure"})
                self.assertEqual(set(body["flow"]), {"flow"})
                length = len(body["elapsed"])
                self.assertGreater(length, 0)
                self.assertEqual(len(body["pressure"]["pressure"]), length)
                self.assertEqual(len(body["flow"]["flow"]), length)

    def test_visualizer_reads_it_as_decent_with_a_curve_not_as_gaggimate(self):
        for number in (76, 78, 79, 80):
            with self.subTest(shot=number):
                text = shot_file_bytes(served(number)).decode("utf-8")
                # The raw shot would be read as GaggiMate.
                raw = json.dumps(fixture(number))
                self.assertEqual(visualizer_reads(raw)["parser"], "Gaggimate")
                read = visualizer_reads(text)
                self.assertEqual(read["parser"], "DecentJson")
                self.assertTrue(read["has_sha"])
                timeframe = read["timeframe"]
                for name, series in read["data"].items():
                    self.assertEqual(len(series), len(timeframe), name)

    def test_visualizers_own_shot_shape_would_upload_without_a_curve(self):
        # Why the file is not {"timeframe", "data"}: that is how Visualizer
        # serves a shot, and its parser does not read it back.
        shot = served(76)
        own = {
            "timeframe": [point["t"] for point in shot["samples"]],
            "data": {"espresso_pressure": [p["head_bar"] for p in shot["samples"]]},
        }
        read = visualizer_reads(json.dumps(own))
        self.assertEqual(read["parser"], "DecentJson")
        self.assertIsNone(read["timeframe"])
        self.assertFalse(read["has_sha"])

    def test_t_head_and_flow_map_point_for_point(self):
        shot = served(79)
        body = shot_file(shot)
        kept = [p for p in shot["samples"] if p["t"] <= shot["seconds"]]
        self.assertEqual(body["elapsed"], [p["t"] for p in kept])
        self.assertEqual(body["pressure"]["pressure"], [p["head_bar"] for p in kept])
        self.assertEqual(body["flow"]["flow"], [p["flow_mls"] for p in kept])

    def test_the_curve_stops_at_the_shots_seconds_like_the_charts(self):
        # Shot 76 kept logging to 133 s; it was a 36.7 s shot.
        shot = served(76)
        self.assertGreater(shot["samples"][-1]["t"], 100)
        body = shot_file(shot)
        self.assertLessEqual(body["elapsed"][-1], shot["seconds"])
        self.assertEqual(body["elapsed"][-1], 36.67)
        self.assertEqual(len(body["elapsed"]), 123)

    def test_without_seconds_only_a_trailing_zero_head_is_dropped(self):
        samples = [
            {"t": 0.0, "head_bar": 0.0, "boiler_bar": 1.0, "flow_mls": 0.0},
            {"t": 1.0, "head_bar": 9.0, "boiler_bar": 1.0, "flow_mls": 1.0},
            {"t": 2.0, "head_bar": 0.0, "boiler_bar": 1.0, "flow_mls": 0.5},
        ]
        self.assertEqual(
            [p["t"] for p in visualizer.clip_samples(samples, None)], [0.0, 1.0]
        )
        self.assertEqual(len(visualizer.clip_samples(samples, 5.0)), 3)

    def test_filled_points_are_left_out(self):
        shot = {
            "id": 1,
            "started_at": "2026-12-10T08:00:00+00:00",
            "seconds": 4.0,
            "ml": 30.0,
            "samples": [
                {"t": 0.0, "head_bar": 2.0, "boiler_bar": 1.2, "flow_mls": 0.5},
                {"t": 1.0, "head_bar": 9.0, "boiler_bar": 1.2, "flow_mls": 1.5},
                # A stall: the last reading held, then the closing point.
                {
                    "t": 1.25,
                    "head_bar": 9.0,
                    "boiler_bar": 1.2,
                    "flow_mls": 1.5,
                    "filled": True,
                },
                {
                    "t": 1.5,
                    "head_bar": 9.0,
                    "boiler_bar": 1.2,
                    "flow_mls": 1.5,
                    "filled": True,
                },
                {"t": 3.0, "head_bar": 8.5, "boiler_bar": 1.2, "flow_mls": 1.8},
                {
                    "t": 4.0,
                    "head_bar": 8.5,
                    "boiler_bar": 1.2,
                    "flow_mls": 1.8,
                    "filled": True,
                },
            ],
        }
        body = shot_file(shot)
        self.assertEqual(body["elapsed"], [0.0, 1.0, 3.0])
        self.assertEqual(body["pressure"]["pressure"], [2.0, 9.0, 8.5])
        self.assertEqual(body["flow"]["flow"], [0.5, 1.5, 1.8])

    def assertAlignedWithoutNull(self, body):
        self.assertNotIn("samples", body)
        series = (body["elapsed"], body["pressure"]["pressure"], body["flow"]["flow"])
        for values in series:
            self.assertEqual(len(values), len(body["elapsed"]))
            self.assertNotIn(None, values)

    def test_a_point_missing_a_reading_is_left_out(self):
        # Visualizer draws a null as a drop to 0. The point goes, time and
        # all, when either reading is missing, so the arrays stay aligned.
        shot = served(76)
        samples = shot["samples"]
        samples[3]["flow_mls"] = None
        samples[4]["head_bar"] = None
        samples[5]["head_bar"] = None
        samples[5]["flow_mls"] = None
        samples[6]["flow_mls"] = float("nan")
        gone = {samples[i]["t"] for i in (3, 4, 5, 6)}
        body = shot_file(shot)
        self.assertAlignedWithoutNull(body)
        kept = [p for p in samples if p["t"] <= shot["seconds"] and p["t"] not in gone]
        self.assertEqual(len(kept), 123 - 4)
        self.assertEqual(body["elapsed"], [p["t"] for p in kept])
        self.assertEqual(body["pressure"]["pressure"], [p["head_bar"] for p in kept])
        self.assertEqual(body["flow"]["flow"], [p["flow_mls"] for p in kept])
        text = shot_file_bytes(shot).decode("utf-8")
        self.assertNotIn("null", text)
        self.assertNotIn("NaN", text)

    def test_two_real_points_are_sent(self):
        shot = {
            "id": 1,
            "seconds": 3.0,
            "samples": [
                {"t": 0.0, "head_bar": 2.0, "boiler_bar": 1.2, "flow_mls": None},
                {"t": 1.0, "head_bar": 9.0, "boiler_bar": 1.2, "flow_mls": 1.5},
                {"t": 2.0, "head_bar": None, "boiler_bar": 1.2, "flow_mls": 1.6},
                {"t": 3.0, "head_bar": 8.5, "boiler_bar": None, "flow_mls": 1.8},
            ],
        }
        body = shot_file(shot)
        self.assertAlignedWithoutNull(body)
        # A missing boiler reading is not sent, so it does not drop a point.
        self.assertEqual(body["elapsed"], [1.0, 3.0])
        self.assertEqual(body["pressure"]["pressure"], [9.0, 8.5])
        self.assertEqual(body["flow"]["flow"], [1.5, 1.8])
        self.assertTrue(visualizer_reads(shot_file_bytes(shot).decode())["has_sha"])

    def test_a_lone_surrogate_in_saved_text_still_makes_a_file(self):
        shot = served(76, note="Syrupy \ud83d end", bean="Kiambu\udc00", grind="2.5")
        text = shot_file_bytes(shot).decode("utf-8")
        settings = json.loads(text)["app"]["data"]["settings"]
        self.assertEqual(settings["espresso_notes"], "Syrupy \ufffd end")
        self.assertEqual(settings["bean_type"], "Kiambu\ufffd")
        # A real character outside the BMP is kept as it is.
        emoji = served(76, note="Syrupy \U0001f600")
        self.assertIn("\U0001f600", shot_file_bytes(emoji).decode("utf-8"))

    def test_bean_dose_grind_note_and_start_time(self):
        shot = served(
            76, bean=" Kiambu ", dose=18.04, grind="2.5", note="Syrupy, red fruit"
        )
        body = shot_file(shot)
        self.assertEqual(
            body["app"]["data"]["settings"],
            {
                "bean_type": "Kiambu",
                "bean_weight": "18.0",
                "grinder_setting": "2.5",
                "espresso_notes": "Syrupy, red fruit",
            },
        )
        started = datetime.fromisoformat("2026-11-08T09:28:02+02:00")
        self.assertEqual(body["timestamp"], int(started.timestamp()))
        read = visualizer_reads(shot_file_bytes(shot).decode())
        self.assertEqual(read["start_time"], 1_794_122_882)
        self.assertEqual(read["extra"]["bean_type"], "Kiambu")
        self.assertEqual(read["extra"]["bean_weight"], "18.0")
        self.assertEqual(read["extra"]["grinder_setting"], "2.5")

    def test_a_shot_without_details_sends_no_settings(self):
        body = shot_file(served(76))
        self.assertNotIn("app", body)

    def test_volume_and_boiler_are_not_sent(self):
        text = shot_file_bytes(served(76, dose=18.0)).decode()
        self.assertNotIn("drink_weight", text)
        self.assertNotIn("boiler", text)
        self.assertNotIn("17.5", text)

    def test_simulated_and_suspect_shots_say_so_in_the_notes(self):
        simulated = shot_file(served(76, simulated=True, note="Test"))
        notes = simulated["app"]["data"]["settings"]["espresso_notes"]
        self.assertTrue(notes.startswith(visualizer.SIMULATED_NOTE))
        self.assertIn("\n\nTest", notes)
        suspect = served(79)
        self.assertTrue(suspect["volume_suspect"])
        notes = shot_file(suspect)["app"]["data"]["settings"]["espresso_notes"]
        self.assertEqual(notes, visualizer.SUSPECT_NOTE)

    def test_a_shot_without_a_measured_point_has_no_file(self):
        empty = served(76)
        empty["samples"] = []
        with self.assertRaises(NoCurve):
            shot_file(empty)
        held = served(76)
        held["samples"] = [dict(held["samples"][0], filled=True)]
        with self.assertRaises(NoCurve):
            shot_file(held)

    def test_fewer_than_two_points_left_has_no_file(self):
        first, second = served(76)["samples"][10:12]
        cases = {
            "one point": [first],
            "one real point and a filled one": [first, dict(second, filled=True)],
            "one real point and one without flow": [
                first,
                dict(second, flow_mls=None),
            ],
            "one real point and one without head": [
                first,
                dict(second, head_bar=None),
            ],
            "no flow reading at all": [
                dict(first, flow_mls=None),
                dict(second, flow_mls=None),
            ],
        }
        for name, samples in cases.items():
            with self.subTest(name):
                shot = served(76)
                shot["samples"] = samples
                with self.assertRaises(NoCurve):
                    shot_file(shot)
                with self.assertRaises(NoCurve):
                    shot_file_bytes(shot)
        # The same two points, both whole, make a file.
        shot = served(76)
        shot["samples"] = [first, second]
        self.assertEqual(shot_file(shot)["elapsed"], [first["t"], second["t"]])

    def test_the_bytes_are_json_that_starts_with_a_brace(self):
        data = shot_file_bytes(served(80, note="Café ☕"))
        # Visualizer only tries JSON on a file that starts with "{".
        self.assertTrue(data.startswith(b"{"))
        self.assertEqual(
            json.loads(data)["app"]["data"]["settings"]["espresso_notes"].split("\n\n")[
                0
            ],
            "Café ☕",
        )

    def test_filename(self):
        self.assertEqual(
            shot_filename(fixture(76)), "baristaos-shot-76-2026-11-08-0928.json"
        )
        self.assertEqual(shot_filename({"started_at": "bad"}), "baristaos-shot.json")


# ---- the account -----------------------------------------------------------


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@contextlib.contextmanager
def captured():
    """Everything printed or logged inside the block, at every level."""
    out, err, logged = io.StringIO(), io.StringIO(), io.StringIO()
    handler = logging.StreamHandler(logged)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    text = {"all": ""}
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            yield text
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        text["all"] = out.getvalue() + err.getvalue() + logged.getvalue()


class TestCredentials(unittest.TestCase):
    def test_email_and_password_or_a_token(self):
        both = credentials_from_body({"email": f" {EMAIL} ", "password": PASSWORD})
        self.assertEqual(
            (both.email, both.password, both.token), (EMAIL, PASSWORD, None)
        )
        self.assertEqual(both.method, "password")
        self.assertEqual(both.authorization(), f"Basic {BASIC}")
        token = credentials_from_body({"token": f"  Bearer {TOKEN} "})
        self.assertEqual(token.token, TOKEN)
        self.assertEqual(token.authorization(), f"Bearer {TOKEN}")

    def test_a_refusal_never_quotes_what_was_sent(self):
        refused = (
            ({"email": "no-at-sign-QQQ", "password": PASSWORD}, "email"),
            ({"email": "a:b@example.com", "password": PASSWORD}, "email"),
            ({"email": EMAIL, "password": ""}, "password"),
            ({"email": EMAIL, "password": "bad\nSECRETQQQ"}, "password"),
            # A lone surrogate: JSON can carry one, UTF-8 can't encode it.
            ({"email": EMAIL, "password": "SECRETQQQ\ud800"}, "password"),
            ({"email": "bar\udfffQQQ@example.com", "password": PASSWORD}, "email"),
            ({"email": EMAIL}, "password"),
            ({"token": "two words SECRETQQQ"}, "token"),
            ({"token": "Bearer "}, "token"),
            ({"token": "bearer"}, "token"),
            ({"token": TOKEN, "password": PASSWORD}, "token"),
            ({"token": 12345}, "token"),
            ({}, None),
            ({"email": EMAIL, "password": PASSWORD, "colour": "x"}, None),
        )
        for body, field in refused:
            with self.subTest(body=list(body)):
                with self.assertRaises(VisualizerInputError) as caught:
                    credentials_from_body(body)
                self.assertEqual(caught.exception.field, field)
                message = str(caught.exception)
                for value in body.values():
                    if isinstance(value, str) and len(value) > 3:
                        self.assertNotIn(value.strip(), message)
                self.assertNotIn("QQQ", message)
        with self.assertRaises(VisualizerInputError):
            credentials_from_body(["not", "an", "object"])

    def test_repr_and_str_hide_the_account(self):
        for credentials in (
            VisualizerCredentials(email=EMAIL, password=PASSWORD),
            VisualizerCredentials(token=TOKEN),
        ):
            for text in (repr(credentials), str(credentials), f"{credentials}"):
                for secret in SECRETS + (EMAIL,):
                    self.assertNotIn(secret, text)


class TestSettingsFile(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name) / "state"
        self.path = self.dir / "visualizer.json"
        self.settings = VisualizerSettings(state_path=str(self.path))

    def test_saved_owner_only_whatever_the_umask(self):
        old = os.umask(0)
        try:
            self.settings.save(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        finally:
            os.umask(old)
        self.assertEqual(_mode(self.path), 0o600)
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored, {"version": 1, "email": EMAIL, "password": PASSWORD})
        # No temp file and no second copy left beside it.
        self.assertEqual(os.listdir(self.dir), ["visualizer.json"])
        # Replacing it keeps it private too.
        os.chmod(self.path, 0o644)
        self.settings.save(VisualizerCredentials(token=TOKEN))
        self.assertEqual(_mode(self.path), 0o600)
        self.assertEqual(
            json.loads(self.path.read_text()), {"version": 1, "token": TOKEN}
        )
        self.assertEqual(os.listdir(self.dir), ["visualizer.json"])

    def test_configured_reports_no_secret(self):
        self.assertEqual(self.settings.public(), {"configured": False})
        self.settings.save(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertEqual(self.settings.public(), {"configured": True})
        text = json.dumps(self.settings.public())
        for secret in SECRETS + (EMAIL,):
            self.assertNotIn(secret, text)

    def test_clear_removes_the_file_and_is_fine_twice(self):
        self.settings.save(VisualizerCredentials(token=TOKEN))
        self.settings.clear()
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.settings.credentials())
        self.assertEqual(self.settings.public(), {"configured": False})
        self.settings.clear()
        memory = VisualizerSettings(state_path=None)
        memory.save(VisualizerCredentials(token=TOKEN))
        self.assertTrue(memory.configured())
        memory.clear()
        self.assertFalse(memory.configured())

    def test_a_file_others_can_read_is_made_private(self):
        self.dir.mkdir()
        self.path.write_text(json.dumps({"token": TOKEN}))
        os.chmod(self.path, 0o644)
        with captured() as output:
            credentials = self.settings.credentials()
        self.assertEqual(credentials.token, TOKEN)
        self.assertEqual(_mode(self.path), 0o600)
        self.assertNotIn(TOKEN, output["all"])

    def test_an_unreadable_file_is_not_configured_and_is_not_quoted(self):
        self.dir.mkdir()
        for text in (
            '{"email": "%s", "password": ' % EMAIL + PASSWORD,
            json.dumps({"email": EMAIL, "password": PASSWORD, "version": 9}),
            json.dumps({"token": f"has spaces {TOKEN}"}),
            json.dumps([PASSWORD]),
        ):
            with self.subTest(text=text[:12]):
                self.path.write_text(text)
                with captured() as output:
                    self.assertIsNone(self.settings.credentials())
                self.assertIn("Ignoring unreadable Visualizer settings", output["all"])
                for secret in SECRETS + (EMAIL,):
                    self.assertNotIn(secret, output["all"])

    def test_a_failed_save_names_no_secret_and_leaves_no_temp_file(self):
        self.dir.mkdir()
        self.path.mkdir()  # os.replace onto a directory fails
        with self.assertRaises(VisualizerSaveError) as caught:
            self.settings.save(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        for secret in SECRETS + (EMAIL,):
            self.assertNotIn(secret, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(os.listdir(self.dir), ["visualizer.json"])
        with self.assertRaises(VisualizerSaveError):
            self.settings.clear()

    def test_a_directory_that_cannot_be_synced_stops_the_save_first(self):
        self.settings.save(VisualizerCredentials(token=TOKEN))
        with mock.patch.object(
            visualizer, "_open_directory", side_effect=PermissionError("denied")
        ):
            with self.assertRaises(VisualizerSaveError):
                self.settings.save(
                    VisualizerCredentials(email=EMAIL, password=PASSWORD)
                )
        # Nothing changed: the previous account is the one in use.
        self.assertEqual(self.settings.credentials().token, TOKEN)
        self.assertEqual(os.listdir(self.dir), ["visualizer.json"])

    def test_a_failed_sync_after_the_replace_keeps_the_new_account(self):
        self.settings.save(VisualizerCredentials(token=TOKEN))
        real_fsync = os.fsync

        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("I/O error")
            real_fsync(fd)

        with mock.patch.object(visualizer.os, "fsync", side_effect=fsync):
            with captured() as output:
                self.settings.save(
                    VisualizerCredentials(email=EMAIL, password=PASSWORD)
                )
        # The save is reported as done, because the new account is in use.
        self.assertEqual(self.settings.credentials().password, PASSWORD)
        self.assertEqual(_mode(self.path), 0o600)
        self.assertIn("could not sync", output["all"])
        for secret in SECRETS + (EMAIL,):
            self.assertNotIn(secret, output["all"])

    def test_clear_syncs_the_directory(self):
        self.settings.save(VisualizerCredentials(token=TOKEN))
        with mock.patch.object(
            visualizer, "_sync_directory", wraps=visualizer._sync_directory
        ) as synced:
            self.settings.clear()
        self.assertFalse(self.path.exists())
        synced.assert_called_once()
        self.assertEqual(synced.call_args.args[1], os.path.realpath(self.dir))

    def test_through_a_link_the_linked_file_is_saved_and_removed(self):
        # Startup compares links resolved, so a dashboard on the link and one
        # on the file share one account: neither may replace the link itself.
        self.settings.save(VisualizerCredentials(token=TOKEN))
        link = self.dir / "alias.json"
        link.symlink_to(self.path)
        alias = VisualizerSettings(state_path=str(link))
        alias.save(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.settings.credentials().password, PASSWORD)
        alias.clear()
        self.assertTrue(link.is_symlink())
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.settings.credentials())

    def test_a_new_settings_object_creates_no_file(self):
        self.assertFalse(self.settings.configured())
        self.assertFalse(self.dir.exists())


# ---- the mock Visualizer ---------------------------------------------------


class MockVisualizer:
    """A local stand-in for POST /api/shots/upload.

    ``answer`` queues the next response. ``hold`` makes the next request
    wait until ``release`` is called, to look at the Pi mid-upload.
    """

    def __init__(self):
        self.requests = []
        self.answers = []
        self.hold = None
        self.held = threading.Event()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                mock.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": self.rfile.read(length),
                    }
                )
                status, body, delay = (
                    mock.answers.pop(0) if mock.answers else (200, {"id": SHOT_ID}, 0)
                )
                if mock.hold is not None:
                    mock.held.set()
                    mock.hold.wait(5)
                if delay:
                    time.sleep(delay)
                data = b"" if body is None else json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the client gave up first

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/shots/upload"

    def answer(self, status, body=None, delay=0.0):
        self.answers.append((status, body, delay))

    def close(self):
        if self.hold is not None:
            self.hold.set()
        self.server.shutdown()
        self.server.server_close()


def direct_session(test):
    """A requests session that ignores proxy settings: the mock is local."""
    session = requests.Session()
    session.trust_env = False
    test.addCleanup(session.close)
    return session


class MockTestCase(unittest.TestCase):
    def setUp(self):
        self.mock = MockVisualizer()
        self.addCleanup(self.mock.close)
        self.client = VisualizerClient(
            upload_url=self.mock.url,
            timeout=(2.0, 0.5),
            session=direct_session(self),
        )

    def assertNoSecret(self, *texts):
        for text in texts:
            for secret in SECRETS:
                self.assertNotIn(secret, text)


class TestUploadClient(MockTestCase):
    def upload(self, credentials, body=b'{"elapsed": [0.0]}'):
        with captured() as output:
            try:
                result = self.client.upload(body, credentials)
            except UploadError as error:
                result = error
        self.assertNoSecret(output["all"], repr(result), str(result))
        if isinstance(result, UploadError):
            self.assertNoSecret(result.message)
            # No chained exception carries the request's own error text.
            self.assertIsNone(result.__cause__)
            self.assertTrue(result.__context__ is None or result.__suppress_context__)
        return result

    def test_success_with_basic_auth(self):
        body = shot_file_bytes(served(76))
        result = self.upload(
            VisualizerCredentials(email=EMAIL, password=PASSWORD), body
        )
        self.assertEqual(result.id, SHOT_ID)
        self.assertEqual(result.url, f"https://visualizer.coffee/shots/{SHOT_ID}")
        self.assertEqual(result.public(), {"id": SHOT_ID, "url": result.url})
        sent = self.mock.requests[-1]
        self.assertEqual(sent["path"], "/api/shots/upload")
        self.assertEqual(sent["headers"]["Content-Type"], "application/json")
        self.assertEqual(sent["headers"]["Accept"], "application/json")
        self.assertEqual(sent["headers"]["Authorization"], f"Basic {BASIC}")
        pair = base64.b64decode(sent["headers"]["Authorization"][6:]).decode("utf-8")
        self.assertEqual(pair, f"{EMAIL}:{PASSWORD}")
        self.assertEqual(sent["body"], body)
        self.assertNotIn(b'"samples"', sent["body"])

    def test_success_with_a_token(self):
        result = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual(result.id, SHOT_ID)
        self.assertEqual(
            self.mock.requests[-1]["headers"]["Authorization"], f"Bearer {TOKEN}"
        )

    def test_401(self):
        self.mock.answer(401)
        error = self.upload(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertEqual((error.reason, error.status), ("auth", 401))
        self.assertIn("didn't accept the sign-in", error.message)

    def test_403_with_and_without_a_reason(self):
        self.mock.answer(
            403,
            {
                "error": "Confirm your email address first. Sign in at "
                "visualizer.coffee to resend the confirmation email."
            },
        )
        error = self.upload(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertEqual(error.reason, "forbidden")
        self.assertIn("Confirm your email address first", error.message)
        # A token without the upload scope: no body.
        self.mock.answer(403)
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual(error.reason, "forbidden")
        self.assertIn("upload or write scope", error.message)

    def test_422_daily_limit_and_unreadable_file(self):
        self.mock.answer(
            422,
            {
                "error": "Could not save the provided file. You've reached your "
                "daily limit of 30 shots. Please consider upgrading to a premium "
                "account."
            },
        )
        error = self.upload(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertEqual((error.reason, error.status), ("daily_limit", 422))
        self.assertIn("daily limit", error.message)
        self.assertIn("30 new shots", error.message)
        self.mock.answer(422, {"error": "Could not save the provided file."})
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual(error.reason, "rejected")
        self.assertEqual(
            error.message,
            "Visualizer couldn't read this shot. It said: Could not save the "
            "provided file.",
        )

    def test_429(self):
        self.mock.answer(429, {"error": "Too many requests. Please try again later."})
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual((error.reason, error.status), ("rate_limited", 429))
        self.assertIn("Wait a minute", error.message)

    def test_timeout(self):
        self.mock.answer(200, {"id": SHOT_ID}, delay=1.5)
        started = time.monotonic()
        error = self.upload(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertLess(time.monotonic() - started, 1.4)
        self.assertEqual(error.reason, "timeout")
        self.assertIn("didn't answer in time", error.message)
        # Visualizer's match by curves is not unique while the first upload
        # is still being saved, so the message never promises one copy.
        self.assertIn("before you try again", error.message)
        self.assertIn("can add it twice", error.message)

    def test_network_error(self):
        closed = MockVisualizer()
        url = closed.url
        closed.close()
        self.client.upload_url = url
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual(error.reason, "network")
        self.assertIn("Couldn't reach Visualizer", error.message)

    def test_other_errors_and_a_success_without_an_id(self):
        self.mock.answer(500, {"error": "boom"})
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual(error.reason, "upstream")
        self.assertIn("HTTP 500", error.message)
        self.mock.answer(200, {"id": "../../somewhere-else"})
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertEqual(error.reason, "upstream")
        self.assertIn("before you try again", error.message)
        self.assertIn("can add it twice", error.message)
        self.mock.answer(200, None)
        self.assertEqual(
            self.upload(VisualizerCredentials(token=TOKEN)).reason, "upstream"
        )

    def test_a_netrc_entry_never_replaces_the_saved_account(self):
        # Requests reads ~/.netrc when no auth is given, and its entry would
        # replace the Authorization header. The saved account always wins.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        netrc = Path(scratch.name) / "netrc"
        netrc.write_text("machine 127.0.0.1 login other@example.com password other\n")
        os.chmod(netrc, 0o600)
        session = requests.Session()  # trust_env on: netrc is read
        self.addCleanup(session.close)
        client = VisualizerClient(upload_url=self.mock.url, session=session)
        local = "127.0.0.1,localhost"
        environ = {"NETRC": str(netrc), "NO_PROXY": local, "no_proxy": local}
        with mock.patch.dict(os.environ, environ):
            client.upload(b'{"elapsed": [0.0]}', VisualizerCredentials(token=TOKEN))
            client.upload(
                b'{"elapsed": [0.0]}',
                VisualizerCredentials(email=EMAIL, password=PASSWORD),
            )
        sent = [request["headers"]["Authorization"] for request in self.mock.requests]
        self.assertEqual(sent, [f"Bearer {TOKEN}", f"Basic {BASIC}"])

    def test_server_text_that_echoes_the_secret_is_redacted(self):
        self.mock.answer(422, {"error": f"Bad file for {PASSWORD} and {BASIC}"})
        error = self.upload(VisualizerCredentials(email=EMAIL, password=PASSWORD))
        self.assertIn("[hidden]", error.message)
        self.mock.answer(403, {"error": f"Token {TOKEN} lacks a scope\n" + "x" * 400})
        error = self.upload(VisualizerCredentials(token=TOKEN))
        self.assertIn("[hidden]", error.message)
        self.assertNotIn("\n", error.message)
        self.assertLess(len(error.message), 300)


# ---- the routes ------------------------------------------------------------


class ServerTestCase(MockTestCase):
    def setUp(self):
        super().setUp()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        shots = [
            fixture(76),
            fixture(79),
            dict(fixture(80), id=81, simulated=True),
            dict(fixture(78), id=82, samples=[]),
            # One point, and a curve without a flow reading: no file either.
            dict(fixture(78), id=83, samples=fixture(78)["samples"][:1]),
            dict(
                fixture(78),
                id=84,
                samples=[dict(p, flow_mls=None) for p in fixture(78)["samples"]],
            ),
        ]
        shots[0].update({"dose": 18.0, "bean": "Kiambu", "grind": "2.5"})
        path = self.tmp / "shots.json"
        path.write_text(json.dumps({"version": 1, "next_id": 90, "shots": shots}))
        self.history = ShotHistory(state_path=str(path))
        self.addCleanup(self.history.close)
        self.settings_path = self.tmp / "state" / "visualizer.json"
        self.server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
            visualizer=VisualizerSettings(state_path=str(self.settings_path)),
            visualizer_client=self.client,
        )
        self.http = self.server.app.test_client()

    def save_account(self, body=None):
        response = self.http.post(
            "/api/visualizer",
            json=body or {"email": EMAIL, "password": PASSWORD},
            headers=HEADER,
        )
        self.assertEqual(response.status_code, 200)
        return response

    def assertAnswerHasNoSecret(self, response):
        self.assertNoSecret(response.get_data(as_text=True), str(response.headers))
        self.assertNotIn(EMAIL, response.get_data(as_text=True))


class TestSettingsRoutes(ServerTestCase):
    def test_save_status_and_clear(self):
        with captured() as output:
            first = self.http.get("/api/visualizer")
            saved = self.save_account()
            status = self.http.get("/api/visualizer")
            token = self.save_account({"token": TOKEN})
            cleared = self.http.delete("/api/visualizer", headers=HEADER)
            again = self.http.delete("/api/visualizer", headers=HEADER)
        self.assertEqual(first.get_json(), {"configured": False})
        self.assertEqual(saved.get_json(), {"configured": True})
        self.assertEqual(status.get_json(), {"configured": True})
        self.assertEqual(token.get_json(), {"configured": True})
        self.assertEqual(cleared.get_json(), {"configured": False})
        self.assertEqual(again.get_json(), {"configured": False})
        self.assertFalse(self.settings_path.exists())
        for response in (first, saved, status, token, cleared, again):
            self.assertAnswerHasNoSecret(response)
        self.assertNoSecret(output["all"])

    def test_the_file_is_owner_only(self):
        self.save_account()
        self.assertEqual(_mode(self.settings_path), 0o600)

    def test_writes_need_the_dashboard_header(self):
        self.assertEqual(
            self.http.post("/api/visualizer", json={"token": TOKEN}).status_code, 403
        )
        self.save_account()
        self.assertEqual(self.http.delete("/api/visualizer").status_code, 403)
        self.assertEqual(
            self.http.get("/api/visualizer").get_json(), {"configured": True}
        )
        self.assertEqual(
            self.http.post("/api/shots/76/visualizer", json={}).status_code, 403
        )
        self.assertEqual(self.mock.requests, [])

    def test_an_account_from_another_device_over_plain_http_is_refused(self):
        lan = {"REMOTE_ADDR": "192.168.1.20"}
        with captured() as output:
            refused = [
                self.http.post(
                    "/api/visualizer", json=body, headers=HEADER, environ_base=where
                )
                for body in ({"email": EMAIL, "password": PASSWORD}, {"token": TOKEN})
                for where in (
                    lan,
                    {"REMOTE_ADDR": "::ffff:192.168.1.20"},
                    {"REMOTE_ADDR": "fe80::1%wlan0"},
                    {"REMOTE_ADDR": "192.168.1.20:5000"},
                    {"REMOTE_ADDR": ""},
                )
            ]
        for response in refused:
            self.assertEqual(response.status_code, 403)
            self.assertIn("SSH tunnel", response.get_json()["error"])
            self.assertIn("Nothing was saved", response.get_json()["error"])
            self.assertAnswerHasNoSecret(response)
        self.assertNoSecret(output["all"])
        self.assertNotIn(EMAIL, output["all"])
        self.assertFalse(self.settings_path.exists())
        self.assertFalse(self.settings_path.parent.exists())
        self.assertEqual(
            self.http.get("/api/visualizer").get_json(), {"configured": False}
        )

    def test_an_account_saved_on_the_pi_or_over_https_is_taken(self):
        for where in ("127.0.0.1", "127.0.1.1", "::1", "::ffff:127.0.0.1"):
            with self.subTest(where=where):
                self.save_account_from({"REMOTE_ADDR": where})
        secure = self.server.app.test_client()
        response = secure.post(
            "/api/visualizer",
            json={"token": TOKEN},
            headers=HEADER,
            base_url="https://raspberrypi.local",
            environ_base={"REMOTE_ADDR": "192.168.1.20"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"configured": True})
        self.assertEqual(_mode(self.settings_path), 0o600)

    def save_account_from(self, where):
        self.http.delete("/api/visualizer", headers=HEADER)
        response = self.http.post(
            "/api/visualizer", json={"token": TOKEN}, headers=HEADER, environ_base=where
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.settings_path.exists())

    def test_a_proxy_that_took_it_in_clear_is_refused(self):
        for headers in (
            {"X-Forwarded-Proto": "http"},
            {"X-Forwarded-Proto": "http, https"},
            {"X-Forwarded-Proto": "HTTP"},
            {"X-Forwarded-Proto": ""},
            {"Forwarded": "for=192.168.1.20;proto=http"},
            {"Forwarded": 'for=10.0.0.2;proto="https", for=192.168.1.20;proto=http'},
            {"X-Forwarded-Proto": "https", "Forwarded": "proto=http"},
        ):
            with self.subTest(headers=headers):
                for client_kwargs in ({}, {"base_url": "https://raspberrypi.local"}):
                    response = self.http.post(
                        "/api/visualizer",
                        json={"token": TOKEN},
                        headers=dict(HEADER, **headers),
                        **client_kwargs,
                    )
                    self.assertEqual(response.status_code, 403)
                    self.assertIn("SSH tunnel", response.get_json()["error"])
        self.assertFalse(self.settings_path.exists())
        for headers in (
            {"X-Forwarded-Proto": "https"},
            {"X-Forwarded-Proto": "https, HTTPS"},
            {"Forwarded": "for=192.168.1.20;proto=https;by=127.0.0.1"},
            {"Forwarded": "for=192.168.1.20"},
        ):
            with self.subTest(headers=headers):
                response = self.http.post(
                    "/api/visualizer",
                    json={"token": TOKEN},
                    headers=dict(HEADER, **headers),
                )
                self.assertEqual(response.status_code, 200)

    def test_a_header_never_opens_the_way_from_another_device(self):
        for headers in (
            {"X-Forwarded-Proto": "https"},
            {"Forwarded": "for=127.0.0.1;proto=https"},
            {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"},
            {"Host": "localhost:8080"},
        ):
            with self.subTest(headers=headers):
                response = self.http.post(
                    "/api/visualizer",
                    json={"token": TOKEN},
                    headers=dict(HEADER, **headers),
                    environ_base={"REMOTE_ADDR": "192.168.1.20"},
                )
                self.assertEqual(response.status_code, 403)
        self.assertFalse(self.settings_path.exists())

    def test_the_readme_says_a_proxy_must_terminate_tls_or_set_the_header(self):
        # A proxy on the Pi connects from loopback. One that forwards plain
        # HTTP without a forwarding proto still looks private, so the README
        # says the proxy must terminate TLS or set the header.
        self.save_account_from(
            {"REMOTE_ADDR": "127.0.0.1", "HTTP_X_FORWARDED_FOR": "192.168.1.20"}
        )
        # A tunnel that ends on a plain-HTTP proxy setting the header is
        # marked as plain HTTP too, so the README says to tunnel past it.
        self.http.delete("/api/visualizer", headers=HEADER)
        refused = self.http.post(
            "/api/visualizer",
            json={"token": TOKEN},
            headers=dict(HEADER, **{"X-Forwarded-Proto": "http"}),
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(refused.status_code, 403)
        # Bound to one LAN address, a tunnel or proxy on the Pi connects from
        # the Pi's LAN address, not loopback, so the README asks for the
        # default WEB_HOST or 127.0.0.1.
        from_lan_address = self.http.post(
            "/api/visualizer",
            json={"token": TOKEN},
            headers=HEADER,
            environ_base={"REMOTE_ADDR": "192.168.1.50"},
        )
        self.assertEqual(from_lan_address.status_code, 403)
        self.assertFalse(self.settings_path.exists())
        readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(
            encoding="utf-8"
        )
        section = readme[readme.index("### Share to Visualizer") :]
        section = " ".join(section[: section.index("\n### ")].split())
        for text in (
            "A reverse proxy on the Pi must terminate TLS, or set "
            "`X-Forwarded-Proto` (or `Forwarded` with `proto=`) to the scheme "
            "the browser used.",
            "A request whose header says it came over plain HTTP is refused.",
            "a proxy that forwards plain HTTP without that header is taken for "
            "a private link by mistake",
            # The header only refuses: saving through a proxy needs HTTPS, and
            # a tunnel has to reach the dashboard, not a plain-HTTP proxy.
            "The header does not make plain HTTP safe",
            "To save the account through a proxy, the proxy must serve HTTPS.",
            "tunnel to the dashboard's own port (`WEB_PORT`, 8080 by default), "
            "not the proxy's",
            "so `WEB_HOST` must be the default `0.0.0.0` or `127.0.0.1`, and the "
            "proxy's upstream `127.0.0.1`.",
            "Settings on a phone shows the same tunnel line",
            "ssh -L 8080:localhost:8080 <user>@raspberrypi.local",
        ):
            self.assertIn(text, section)
        # The web server section must not say the header keeps it private.
        whole = " ".join(readme.split())
        self.assertIn("Through a proxy, save it only over HTTPS.", whole)
        self.assertNotIn("set `X-Forwarded-Proto` for that to hold", whole)

    def test_the_rest_still_works_from_another_device(self):
        """Only saving sends a secret, so only saving needs a private link."""
        self.save_account()
        lan = self.server.app.test_client()
        lan.environ_base["REMOTE_ADDR"] = "192.168.1.20"
        self.assertEqual(lan.get("/api/visualizer").get_json(), {"configured": True})
        self.assertEqual(lan.get("/api/shots/76/visualizer").status_code, 200)
        missing = lan.post("/api/visualizer", json={"token": TOKEN})
        self.assertEqual(missing.get_json(), {"error": "missing dashboard header"})
        with captured():
            uploaded = lan.post("/api/shots/76/visualizer", json={}, headers=HEADER)
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(len(self.mock.requests), 1)
        removed = lan.delete("/api/visualizer", headers=HEADER)
        self.assertEqual(removed.get_json(), {"configured": False})
        self.assertFalse(self.settings_path.exists())

    def test_a_bad_account_is_refused_without_echoing_it(self):
        for body in (
            {"email": "not-an-email", "password": PASSWORD},
            {"token": f"two words {TOKEN}"},
            {"token": TOKEN, "email": EMAIL, "password": PASSWORD},
            None,
        ):
            response = self.http.post("/api/visualizer", json=body, headers=HEADER)
            self.assertEqual(response.status_code, 400)
            self.assertAnswerHasNoSecret(response)
            self.assertIn("error", response.get_json())
        self.assertFalse(self.settings_path.exists())

    def test_a_failed_save_is_503_without_the_account(self):
        self.settings_path.parent.mkdir()
        self.settings_path.mkdir()
        with captured() as output:
            response = self.http.post(
                "/api/visualizer",
                json={"email": EMAIL, "password": PASSWORD},
                headers=HEADER,
            )
            cleared = self.http.delete("/api/visualizer", headers=HEADER)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(cleared.status_code, 503)
        self.assertAnswerHasNoSecret(response)
        self.assertNoSecret(output["all"])
        self.assertNotIn(EMAIL, output["all"])


class TestFileRoute(ServerTestCase):
    def test_download_without_an_account(self):
        response = self.http.get("/api/shots/76/visualizer")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/json")
        self.assertEqual(
            response.headers["Content-Disposition"],
            'attachment; filename="baristaos-shot-76-2026-11-08-0928.json"',
        )
        self.assertEqual(response.get_data(), shot_file_bytes(self.history.get(76)))
        self.assertNotIn("samples", response.get_json())

    def test_the_download_is_the_uploaded_file(self):
        self.save_account()
        downloaded = self.http.get("/api/shots/76/visualizer").get_data()
        self.http.post("/api/shots/76/visualizer", json={}, headers=HEADER)
        self.assertEqual(self.mock.requests[-1]["body"], downloaded)

    def test_the_link_names_the_shot_it_was_offered_for(self):
        # The page's link carries the start time it showed: after a restart a
        # newer shot can hold the id, and its file is never given instead.
        shown = self.history.get(79)["started_at"]
        response = self.http.get(
            "/api/shots/76/visualizer", query_string={"started_at": shown}
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "shot_changed")
        same = self.history.get(76)["started_at"]
        response = self.http.get(
            "/api/shots/76/visualizer", query_string={"started_at": same}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(), shot_file_bytes(self.history.get(76)))

    def test_a_simulated_shot_downloads_marked(self):
        response = self.http.get("/api/shots/81/visualizer")
        self.assertEqual(response.status_code, 200)
        notes = response.get_json()["app"]["data"]["settings"]["espresso_notes"]
        self.assertIn("Simulated", notes)

    def test_a_note_saved_with_a_lone_surrogate_downloads_and_uploads(self):
        # The shot editor takes a JSON "\\ud800" escape, which UTF-8 can't hold.
        saved = self.http.post(
            "/api/shots/76",
            data='{"note": "Syrupy \\ud800"}',
            content_type="application/json",
            headers=HEADER,
        )
        self.assertEqual(saved.status_code, 200)
        response = self.http.get("/api/shots/76/visualizer")
        self.assertEqual(response.status_code, 200)
        notes = response.get_json()["app"]["data"]["settings"]["espresso_notes"]
        self.assertEqual(notes, "Syrupy \ufffd")
        self.save_account()
        uploaded = self.http.post("/api/shots/76/visualizer", json={}, headers=HEADER)
        self.assertEqual(uploaded.status_code, 200)

    def test_unknown_shot_and_no_curve(self):
        self.assertEqual(self.http.get("/api/shots/999/visualizer").status_code, 404)
        for shot_id in (82, 83, 84):
            with self.subTest(shot=shot_id):
                response = self.http.get(f"/api/shots/{shot_id}/visualizer")
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json()["reason"], "no_curve")
                self.assertIn("fewer than 2 points", response.get_json()["error"])


class TestUploadRoute(ServerTestCase):
    def post(self, shot_id, body=None, **kwargs):
        with captured() as output:
            response = self.http.post(
                f"/api/shots/{shot_id}/visualizer",
                json={} if body is None else body,
                headers=HEADER,
                **kwargs,
            )
        self.assertAnswerHasNoSecret(response)
        self.assertNoSecret(output["all"])
        self.assertNotIn(EMAIL, output["all"])
        return response

    def test_without_an_account_nothing_is_sent(self):
        response = self.post(76)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "not_configured")
        self.assertIn("download the file", response.get_json()["error"])
        self.assertEqual(self.mock.requests, [])

    def test_success_links_the_shot(self):
        self.save_account()
        response = self.post(76)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"id": SHOT_ID, "url": f"https://visualizer.coffee/shots/{SHOT_ID}"},
        )
        sent = json.loads(self.mock.requests[-1]["body"])
        self.assertNotIn("samples", sent)
        self.assertEqual(sent["app"]["data"]["settings"]["bean_type"], "Kiambu")

    def test_a_second_try_uses_the_account_saved_now(self):
        # A confirmation or Try again is a new request, and each one reads
        # the account saved when it arrives.
        self.save_account()
        self.mock.answer(401)
        self.assertEqual(self.post(76).status_code, 502)
        self.assertEqual(
            self.mock.requests[-1]["headers"]["Authorization"], f"Basic {BASIC}"
        )
        self.save_account({"token": TOKEN})
        self.assertEqual(self.post(76).status_code, 200)
        self.assertEqual(
            self.mock.requests[-1]["headers"]["Authorization"], f"Bearer {TOKEN}"
        )

    def test_an_empty_body_is_fine(self):
        self.save_account({"token": TOKEN})
        response = self.http.post("/api/shots/76/visualizer", headers=HEADER)
        self.assertEqual(response.status_code, 200)

    def test_simulated_shots_are_refused(self):
        self.save_account()
        response = self.post(81)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "simulated")
        response = self.post(81, {"confirm_suspect": True})
        self.assertEqual(response.get_json()["reason"], "simulated")
        self.assertEqual(self.mock.requests, [])

    def test_a_suspect_shot_needs_confirming(self):
        self.save_account()
        self.assertTrue(self.history.get(79)["volume_suspect"])
        response = self.post(79)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "volume_suspect")
        self.assertEqual(self.mock.requests, [])
        response = self.post(79, {"confirm_suspect": True})
        self.assertEqual(response.status_code, 200)
        sent = json.loads(self.mock.requests[-1]["body"])
        self.assertIn(
            "flow line may be wrong", sent["app"]["data"]["settings"]["espresso_notes"]
        )

    def test_only_the_shot_the_page_showed_is_sent(self):
        # After a restart a newer shot can take the id of one the page still
        # shows. The page sends the start time it showed; another is refused.
        self.save_account()
        shown = self.history.get(79)["started_at"]
        response = self.post(76, {"started_at": shown, "confirm_suspect": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "shot_changed")
        self.assertIn("Open it again", response.get_json()["error"])
        # Refused before anything about the other shot is said or sent.
        response = self.post(81, {"started_at": shown})
        self.assertEqual(response.get_json()["reason"], "shot_changed")
        self.assertEqual(self.mock.requests, [])
        self.assertEqual(self.post(76, {"started_at": 5}).status_code, 400)
        self.assertEqual(self.mock.requests, [])
        same = self.history.get(76)["started_at"]
        self.assertEqual(self.post(76, {"started_at": same}).status_code, 200)
        self.assertEqual(len(self.mock.requests), 1)

    def test_no_curve_unknown_shot_and_bad_bodies(self):
        self.save_account()
        for shot_id in (82, 83, 84):
            with self.subTest(shot=shot_id):
                response = self.post(shot_id)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json()["reason"], "no_curve")
        self.assertEqual(self.post(999).status_code, 404)
        self.assertEqual(self.post(76, {"confirm_suspect": "yes"}).status_code, 400)
        self.assertEqual(self.post(76, {"colour": 1}).status_code, 400)
        self.assertEqual(self.post(76, [1]).status_code, 400)
        self.assertEqual(self.mock.requests, [])

    def test_visualizer_errors_are_readable(self):
        self.save_account()
        cases = (
            (401, None, 502, "auth"),
            (403, {"error": "This account has been disabled."}, 502, "forbidden"),
            (
                422,
                {"error": "You've reached your daily limit of 30 shots."},
                502,
                "daily_limit",
            ),
            (429, {"error": "Too many requests."}, 502, "rate_limited"),
            (503, None, 502, "upstream"),
        )
        for upstream, body, status, reason in cases:
            with self.subTest(upstream=upstream):
                self.mock.answer(upstream, body)
                response = self.post(76)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.get_json()["reason"], reason)
                self.assertTrue(response.get_json()["error"])

    def test_a_timeout_is_504_and_the_server_keeps_going(self):
        self.save_account({"token": TOKEN})
        self.mock.answer(200, {"id": SHOT_ID}, delay=1.5)
        response = self.post(76)
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.get_json()["reason"], "timeout")
        self.assertEqual(self.http.get("/api/status").status_code, 200)
        self.assertEqual(self.post(76).status_code, 200)

    def test_an_upload_never_holds_up_the_render_loop(self):
        """While Visualizer takes its time, ticks and status polls go on."""
        self.save_account()
        # Long enough that the upload is still waiting when the checks end,
        # however slow the runner is. The timeout tests keep the short one.
        self.client.timeout = (2.0, 30.0)
        self.mock.hold = threading.Event()
        answers = []
        worker = threading.Thread(
            target=lambda: answers.append(
                self.http.post("/api/shots/76/visualizer", json={}, headers=HEADER)
            )
        )
        worker.start()
        try:
            self.assertTrue(self.mock.held.wait(5), "the upload never reached the mock")
            head = PressureAnalogSensor(
                adc=FakeADC(0.5), name="Head", max_pressure_mpa=2.0
            )
            started = time.monotonic()
            for _ in range(20):
                head.read()
                self.server.update([head])
            status = self.server.status_payload()
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertIn("machine", status)
            # The shot log and the feed are free while the request waits.
            self.assertTrue(self.history._lock.acquire(timeout=0.5))
            self.history._lock.release()
            self.assertTrue(self.server._feed_lock.acquire(timeout=0.5))
            self.server._feed_lock.release()
            # All of that ran while the upload was still waiting.
            self.assertTrue(worker.is_alive())
            self.assertEqual(answers, [])
        finally:
            self.mock.hold.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(answers[0].status_code, 200)


class TestUploadWaitsForTheSave(ServerTestCase):
    """A new shot goes to Visualizer only once it is in the file on the Pi."""

    post = TestUploadRoute.post

    def setUp(self):
        super().setUp()
        self.save_account()
        self.server.VISUALIZER_SAVE_WAIT = 0.2
        self.real_write = visualizer_atomic_write
        self.gate = threading.Event()
        self.gate.set()
        self.failing = False
        patcher = mock.patch(
            "baristaos.shot_history.atomic_write_text", side_effect=self.write
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.gate.set)

    def write(self, path, text):
        self.assertTrue(self.gate.wait(10), "the writer was never let go")
        if self.failing:
            raise OSError("No space left on device")
        self.real_write(path, text)

    def new_shot(self, wait=False):
        self.history.open()
        for step in range(40):
            self.history.sample(step * 0.25, 9.0, 1.1, 1.8)
        return self.history.commit(10.0, 36.0, wait=wait)

    def test_a_shot_still_being_written_is_not_sent_yet(self):
        self.gate.clear()
        shot = self.new_shot()
        response = self.post(shot["id"], {"started_at": shot["started_at"]})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "not_saved")
        self.assertIn("Try again in a moment", response.get_json()["error"])
        self.assertEqual(self.mock.requests, [])
        # Once the write lands, the same request goes through. Wait for it
        # here: the route's 0.2 s is less than two fsyncs on a slow disk.
        self.gate.set()
        self.assertEqual(self.history.wait_until_saved(shot["id"], 10), "saved")
        response = self.post(shot["id"], {"started_at": shot["started_at"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.mock.requests), 1)

    def test_the_upload_waits_for_a_write_that_lands_in_time(self):
        self.server.VISUALIZER_SAVE_WAIT = 10.0
        self.gate.clear()
        shot = self.new_shot()
        answers = []
        worker = threading.Thread(
            target=lambda: answers.append(
                self.http.post(
                    f"/api/shots/{shot['id']}/visualizer", json={}, headers=HEADER
                )
            )
        )
        worker.start()
        try:
            time.sleep(0.3)
            # Still waiting, with nothing sent, and the log free meanwhile.
            self.assertTrue(worker.is_alive())
            self.assertEqual(self.mock.requests, [])
            self.assertTrue(self.history._lock.acquire(timeout=0.5))
            self.history._lock.release()
        finally:
            self.gate.set()
            worker.join(10)
        self.assertEqual(answers[0].status_code, 200)
        on_disk = json.loads((self.tmp / "shots.json").read_text())
        self.assertIn(shot["id"], [item["id"] for item in on_disk["shots"]])

    def test_a_shot_whose_write_failed_stays_off_visualizer(self):
        self.failing = True
        with captured():
            shot = self.new_shot(wait=True)
        response = self.post(shot["id"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["reason"], "save_failed")
        self.assertIn("still there to download", response.get_json()["error"])
        self.assertEqual(self.mock.requests, [])
        self.assertEqual(
            self.http.get(f"/api/shots/{shot['id']}/visualizer").status_code, 200
        )
        # The next write holds the whole log, so the shot can go after it.
        self.failing = False
        self.new_shot(wait=True)
        self.assertEqual(self.post(shot["id"]).status_code, 200)

    def test_a_start_time_that_moves_while_waiting_is_refused(self):
        shot = self.new_shot(wait=True)
        waited = self.history.wait_until_saved

        def clock_step(shot_id, timeout):
            with self.history._lock:
                for item in self.history._shots:
                    if item["id"] == shot_id:
                        item["started_at"] = "2026-12-16T08:00:00+00:00"
                        self.history._encoded.pop(shot_id, None)
            return waited(shot_id, timeout)

        self.history.wait_until_saved = clock_step
        response = self.post(shot["id"], {"started_at": shot["started_at"]})
        self.assertEqual(response.get_json()["reason"], "shot_changed")
        self.assertEqual(self.mock.requests, [])

    def test_refusals_that_need_no_wait_come_first(self):
        self.gate.clear()
        shot = self.new_shot()
        self.http.delete("/api/visualizer", headers=HEADER)
        started = time.monotonic()
        response = self.post(shot["id"])
        self.assertEqual(response.get_json()["reason"], "not_configured")
        self.assertLess(time.monotonic() - started, 0.15)


if __name__ == "__main__":
    unittest.main()
