"""The Pi's shot records and status payload match contracts/."""

import importlib.util
import inspect
import json
import re
import unittest
from pathlib import Path

import jsonschema
import yaml
from jsonschema import Draft202012Validator

from baristaos.machine_state import MachineStateClassifier
from baristaos.shot_history import ShotHistory
from baristaos.test.test_status_server import FakeADC, FakeClock
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
SHOT_SCHEMA = json.loads((CONTRACTS / "shot.v1.schema.json").read_text())
OPENAPI = yaml.safe_load((CONTRACTS / "openapi.yaml").read_text())
REPLAY = CONTRACTS / "replay" / "appartamento_2026_12_08.json"
HEADER = (
    ROOT / "firmware" / "components" / "core" / "include" / "barista" / "thresholds.hpp"
)

# Names shared with the C++ header. The dwell is a constructor default.
CONSTANTS = (
    "OFF_BAR",
    "BREW_HEAD_BAR",
    "BREW_FLOW_MLS",
    "FLOW_BREW_DEBOUNCE_SECONDS",
    "MACHINE_ON_HEAD_BAR",
    "READY_MIN_BAR",
    "READY_MAX_BAR",
    "STEAM_DROP_BAR_PER_S",
    "MIN_SHOT_ML",
    "SHOT_VENT_BAR",
    "SHOT_MERGE_SECONDS",
    "BREW_PULSE_COUNT",
    "BREW_PULSE_WINDOW",
    "FLOW_GAP_SECONDS",
)


# The flush rule (#137). The C++ core already has it; the Python classifier
# gets it when #137 lands, and from then on the two are compared here.
FLUSH_CONSTANTS = ("FLUSH_MAX_SECONDS", "FLUSH_MAX_HEAD_BAR")


def _fixture():
    path = ROOT / "tests" / "fixtures" / "appartamento_2026_12_08.py"
    spec = importlib.util.spec_from_file_location("appartamento", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(samples):
    return [[t, head, boiler, flow] for t, head, boiler, flow in samples]


def _openapi_to_json_schema(node):
    """Point refs at ``$defs`` and turn OpenAPI 3.0 ``nullable`` into null."""
    if isinstance(node, list):
        return [_openapi_to_json_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: _openapi_to_json_schema(value) for key, value in node.items()}
    ref = out.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        out["$ref"] = "#/$defs/" + ref.rsplit("/", 1)[1]
    if out.pop("nullable", False):
        if "type" in out:
            kinds = out["type"] if isinstance(out["type"], list) else [out["type"]]
            out["type"] = kinds + ["null"]
        if "enum" in out:
            out["enum"] = out["enum"] + [None]
    return out


def _response_schema(path):
    """The 200 response schema of ``GET path``, ready for jsonschema."""
    schema = OPENAPI["paths"][path]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    resolved = _openapi_to_json_schema(schema)
    resolved["$defs"] = _openapi_to_json_schema(OPENAPI["components"]["schemas"])
    return resolved


class TestContracts(unittest.TestCase):
    def test_cpp_thresholds_match_the_python_classifier(self):
        header = HEADER.read_text()
        for name in CONSTANTS:
            match = re.search(rf"{name} = ([0-9.]+);", header)
            self.assertIsNotNone(match, name)
            self.assertEqual(
                float(match.group(1)), float(getattr(MachineStateClassifier, name))
            )
        for name in FLUSH_CONSTANTS:
            match = re.search(rf"{name} = ([0-9.]+);", header)
            self.assertIsNotNone(match, name)
            if hasattr(MachineStateClassifier, name):
                self.assertEqual(
                    float(match.group(1)), float(getattr(MachineStateClassifier, name))
                )
        dwell = re.search(r"DWELL_SECONDS = ([0-9.]+);", header)
        self.assertIsNotNone(dwell)
        default = (
            inspect.signature(MachineStateClassifier)
            .parameters["dwell_seconds"]
            .default
        )
        self.assertEqual(float(dwell.group(1)), float(default))
        kept = re.search(r"MAX_SAVED_SHOTS = ([0-9]+);", header)
        self.assertIsNotNone(kept)
        self.assertEqual(int(kept.group(1)), MachineStateClassifier.SHOT_HISTORY_MAX)
        self.assertIn("MIN_SHOT_SECONDS = 2.0;", header)
        source = (ROOT / "baristaos" / "machine_state.py").read_text()
        self.assertIn("self._shot_seconds >= 2.0", source)

    def test_saved_shot_matches_the_schema(self):
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.4)
        history.sample(1.0, 12.45, 1.29, 1.36)
        shot = history.commit(36.7, 17.5)
        Draft202012Validator(SHOT_SCHEMA).validate(shot)

    def test_a_filled_sample_matches_the_schema(self):
        # A filled point repeats the last reading across a stall. The Pi
        # saves it with "filled": true, so the schema must allow the key.
        shot = {
            "id": 1,
            "started_at": "2026-12-10T08:00:00+00:00",
            "seconds": 3.0,
            "ml": 10.0,
            "peak_head_bar": 9.1,
            "peak_boiler_bar": 1.2,
            "peak_flow_mls": 1.5,
            "samples": [
                {"t": 0.0, "head_bar": 9.0, "boiler_bar": 1.2, "flow_mls": 1.4},
                {"t": 1.0, "head_bar": 9.1, "boiler_bar": 1.2, "flow_mls": 1.5},
                {
                    "t": 3.0,
                    "head_bar": 9.1,
                    "boiler_bar": 1.2,
                    "flow_mls": 1.5,
                    "filled": True,
                },
            ],
        }
        Draft202012Validator(SHOT_SCHEMA).validate(shot)

    def test_status_and_shot_list_match_the_openapi_spec(self):
        from unittest import mock

        clock = FakeClock()
        patches = [
            mock.patch("baristaos.web.status_server.monotonic", clock),
            mock.patch("baristaos.machine_state.monotonic", clock),
            mock.patch("baristaos.analog_sensor.water_flow_sensor.monotonic", clock),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        history.open()
        history.sample(0.0, 9.1, 1.2, 1.4)
        history.commit(27.0, 36.0)
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
        )
        from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor

        head = PressureAnalogSensor(adc=FakeADC(2.5), name="Head", max_pressure_mpa=2.0)
        boiler = PressureAnalogSensor(
            adc=FakeADC(1.46), name="Boiler", max_pressure_mpa=0.5
        )
        server.update([head, boiler])
        status = server.status_payload()
        jsonschema.validate(status, _response_schema("/api/status"))

        listing = history.list_payload()
        list_schema = _response_schema("/api/shots")
        jsonschema.validate(listing, list_schema)
        self.assertGreaterEqual(listing["count"], 1)
        detail = history.get(1)
        Draft202012Validator(SHOT_SCHEMA).validate(detail)

    def test_the_shot_list_schema_is_the_declared_one(self):
        schema = _response_schema("/api/shots")
        summary = {"id": 1, "started_at": "2026-12-08T08:00:00", "seconds": 27.0}
        summary["ml"] = 36.0
        # OpenAPI 3.0 nullable: a shot saved with no boiler reading.
        summary["peak_boiler_bar"] = None
        jsonschema.validate({"count": 1, "shots": [summary]}, schema)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate({"count": 1, "shots": [{}]}, schema)

    def test_replay_json_matches_the_python_fixture(self):
        fixture = _fixture()
        payload = json.loads(REPLAY.read_text())
        by_name = {item["name"]: item["samples"] for item in payload["sequences"]}
        self.assertEqual(by_name["off"], _rows(fixture.off_samples()))
        self.assertEqual(by_name["fill"], _rows(list(fixture.FILL_SAMPLES)))
        self.assertEqual(by_name["warmup"], _rows(fixture.warmup_samples()))
        self.assertEqual(by_name["shot76"], _rows(fixture.synthetic_shot_76()))
        self.assertEqual(payload["shot76"]["seconds"], fixture.SHOT_76_SECONDS)
        self.assertEqual(payload["shot76"]["ml"], fixture.SHOT_76_ML)
        self.assertTrue(payload["shot76"]["synthetic"])
