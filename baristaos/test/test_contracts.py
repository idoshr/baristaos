"""The Pi's shot records and status payload match contracts/."""

import contextlib
import importlib.util
import inspect
import io
import json
import re
import unittest
import unittest.mock
from datetime import date
from pathlib import Path

import jsonschema
import yaml
from jsonschema import Draft202012Validator

from baristaos import bean_bags
from baristaos.bean_bags import BeanBags
from baristaos.machine_state import MachineStateClassifier
from baristaos.reference_shots import ReferenceShots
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
        if "enum" in out and None not in out["enum"]:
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


def _component(name):
    """A schema from components, ready for jsonschema."""
    schema = _openapi_to_json_schema({"$ref": f"#/components/schemas/{name}"})
    schema["$defs"] = _openapi_to_json_schema(OPENAPI["components"]["schemas"])
    return schema


def _request_schema(path):
    """The JSON body schema of ``POST path``, ready for jsonschema."""
    schema = OPENAPI["paths"][path]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    resolved = _openapi_to_json_schema(schema)
    resolved["$defs"] = _openapi_to_json_schema(OPENAPI["components"]["schemas"])
    return resolved


def _bean_spec_path(path):
    return re.sub(r"/\d+$", "/{id}", path)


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

    def _reference_server(self):
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        for bean in ("Ethiopia Guji", None):
            history.open()
            history.sample(0.0, 9.1, 1.2, 1.4)
            shot = history.commit(27.0, 36.0)
            if bean:
                history.update(shot["id"], {"bean": bean})
        return StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            references=ReferenceShots(state_path=None),
        )

    def test_reference_routes_match_the_openapi_spec(self):
        server = self._reference_server()
        client = server.app.test_client()
        header = {"X-Espresso-Dashboard": "1"}
        schema = _openapi_to_json_schema(
            {"$ref": "#/components/schemas/ReferenceShots"}
        )
        schema["$defs"] = _openapi_to_json_schema(OPENAPI["components"]["schemas"])
        empty = client.get("/api/reference-shots").get_json()
        jsonschema.validate(empty, _response_schema("/api/reference-shots"))
        self.assertIsNone(empty["default"])
        for method, path, body in (
            ("post", "/api/shots/1/reference", None),
            ("post", "/api/shots/2/reference", None),
            ("post", "/api/reference-shots", {"live_overlay": False}),
            ("delete", "/api/shots/1/reference", None),
        ):
            response = getattr(client, method)(path, json=body, headers=header)
            self.assertEqual(response.status_code, 200, path)
            jsonschema.validate(response.get_json(), schema)
            spec_path = path.replace("/1/", "/{id}/").replace("/2/", "/{id}/")
            self.assertIn(method, OPENAPI["paths"][spec_path])
        client.post("/api/shots/1/reference", headers=header)
        status = server.status_payload()
        jsonschema.validate(status, _response_schema("/api/status"))
        self.assertEqual(status["shots"]["references"]["beans"], {"ethiopia guji": 1})
        # Complete apart from the id, so only the id's minimum can reject it.
        valid = {"beans": {"x": 1}, "default": None, "live_overlay": True}
        jsonschema.validate(valid, schema)
        for bad in ({"beans": {"x": 0}}, {"default": 0}):
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(dict(valid, **bad), schema)

    def test_every_reference_write_declares_the_dashboard_header(self):
        header = OPENAPI["components"]["parameters"]["DashboardHeader"]
        self.assertEqual(header["name"], "X-Espresso-Dashboard")
        self.assertEqual(header["in"], "header")
        self.assertTrue(header["required"])
        self.assertEqual(header["schema"]["enum"], ["1"])
        ref = {"$ref": "#/components/parameters/DashboardHeader"}
        for path in ("/api/shots/{id}/reference", "/api/reference-shots"):
            item = OPENAPI["paths"][path]
            for method in ("post", "delete"):
                if method not in item:
                    continue
                params = item.get("parameters", []) + item[method].get("parameters", [])
                self.assertIn(ref, params, f"{method} {path}")
                self.assertIn("403", item[method]["responses"], f"{method} {path}")

    def test_the_reference_routes_in_the_spec_are_the_served_ones(self):
        server = self._reference_server()
        served = set()
        for rule in server.app.url_map.iter_rules():
            if "reference" not in rule.rule:
                continue
            path = rule.rule.replace("<int:shot_id>", "{id}")
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                served.add((path, method.lower()))
        declared = {
            (path, method)
            for path, item in OPENAPI["paths"].items()
            if "reference" in path
            for method in item
            if method in ("get", "post", "delete")
        }
        self.assertEqual(served, declared)

    def _bean_server(self):
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        beans = BeanBags(state_path=None, today=lambda: date(2026, 12, 15))
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            beans=beans,
        )
        return server, history

    def test_bean_routes_match_the_openapi_spec(self):
        server, history = self._bean_server()
        client = server.app.test_client()
        header = {"X-Espresso-Dashboard": "1"}
        bags_schema = _component("BeanBags")
        empty = client.get("/api/beans").get_json()
        jsonschema.validate(empty, _response_schema("/api/beans"))
        writes = (
            ("/api/beans", {"name": "Kiambu", "weight_g": 60}, 201),
            ("/api/beans", {"name": "Gicha", "weight_g": 200, "roaster": None}, 201),
            ("/api/beans/1", {"roast_date": "2026-12-03", "roaster": "Kawa"}, 200),
            ("/api/beans/2", {"open_date": "2026-12-10"}, 200),
            ("/api/beans/active", {"id": 2}, 200),
            ("/api/beans/active", {"id": None}, 200),
            ("/api/beans/active", {"id": 1}, 200),
            ("/api/beans/settings", {"low_shots": 0}, 200),
            ("/api/beans/settings", {"low_shots": 3}, 200),
            ("/api/beans/2", {"archived": True}, 200),
        )
        for path, body, status in writes:
            spec_path = _bean_spec_path(path)
            jsonschema.validate(body, _request_schema(spec_path))
            response = client.post(path, json=body, headers=header)
            self.assertEqual(response.status_code, status, path)
            jsonschema.validate(response.get_json(), bags_schema)
            responses = OPENAPI["paths"][spec_path]["post"]["responses"]
            self.assertIn(str(status), responses, path)
        # Linked shots, one without a dose, and a bag used past its weight.
        for dose in (18.0, None, 30.0, 30.0):
            history.open()
            history.sample(0.0, 9.1, 1.2, 1.4)
            shot = history.commit(27.0, 36.0)
            if dose is not None:
                history.update(shot["id"], {"dose": dose})
        Draft202012Validator(SHOT_SCHEMA).validate(history.get(1))
        self.assertEqual(history.get(1)["bean_bag_id"], 1)
        jsonschema.validate(history.list_payload(), _response_schema("/api/shots"))
        listing = client.get("/api/beans").get_json()
        jsonschema.validate(listing, _response_schema("/api/beans"))
        status = server.status_payload()
        jsonschema.validate(status, _response_schema("/api/status"))
        active = status["beans"]["active"]
        self.assertEqual((active["remaining_g"], active["over_g"]), (0.0, 18.0))
        self.assertEqual(active["undosed_shots"], 1)
        client.post("/api/beans/active", json={"id": None}, headers=header)
        status = server.status_payload()
        jsonschema.validate(status, _response_schema("/api/status"))
        self.assertIsNone(status["beans"]["active"])

    def test_bean_errors_match_the_openapi_spec(self):
        server, _ = self._bean_server()
        client = server.app.test_client()
        header = {"X-Espresso-Dashboard": "1"}
        client.post(
            "/api/beans", json={"name": "Kiambu", "weight_g": 250}, headers=header
        )
        error_schema = _component("BeanError")
        refused = (
            ("/api/beans", {"name": "Kiambu", "weight_g": 9000}, 400),
            ("/api/beans", {"name": "Kiambu"}, 400),
            ("/api/beans", {"name": "Kiambu", "weight_g": 250, "colour": "x"}, 400),
            ("/api/beans/1", {"name": "x" * 41}, 400),
            ("/api/beans/9", {"name": "Nope"}, 404),
            ("/api/beans/active", {"id": 0}, 400),
            ("/api/beans/active", {"id": 9}, 404),
            ("/api/beans/settings", {"low_shots": 21}, 400),
            ("/api/beans", {"name": "Kiambu", "weight_g": 250, "archived": True}, 400),
        )
        for path, body, status in refused:
            spec_path = _bean_spec_path(path)
            if status == 400:
                # What the server refuses, the spec refuses too.
                with self.assertRaises(jsonschema.ValidationError, msg=path):
                    jsonschema.validate(body, _request_schema(spec_path))
            response = client.post(path, json=body, headers=header)
            self.assertEqual(response.status_code, status, path)
            jsonschema.validate(response.get_json(), error_schema)
            responses = OPENAPI["paths"][spec_path]["post"]["responses"]
            self.assertIn(str(status), responses, path)

    def test_the_active_bag_may_be_null_without_help_from_the_converter(self):
        # OpenAPI 3.0 ignores nullable without a type beside it, so the null
        # is its own anyOf branch, read here exactly as the spec writes it.
        active = OPENAPI["components"]["schemas"]["StatusBeans"]["properties"]["active"]
        self.assertNotIn("nullable", active)
        null_branch = active["anyOf"][1]
        self.assertEqual(null_branch["type"], "object")
        self.assertEqual(null_branch["enum"], [None])
        self.assertTrue(null_branch["nullable"])
        schema = _component("StatusBeans")
        jsonschema.validate({"active": None, "low_shots": 3}, schema)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate({"active": {}, "low_shots": 3}, schema)
        edit = _request_schema("/api/beans/{id}")
        jsonschema.validate({"archived": True}, edit)

    def test_the_bean_limits_in_the_spec_are_the_stores(self):
        schemas = OPENAPI["components"]["schemas"]
        inputs = schemas["BeanBagInput"]["properties"]
        self.assertEqual(inputs["name"]["maxLength"], bean_bags.NAME_LIMIT)
        self.assertEqual(inputs["roaster"]["maxLength"], bean_bags.ROASTER_LIMIT)
        self.assertEqual(inputs["weight_g"]["minimum"], bean_bags.WEIGHT_MIN_G)
        self.assertEqual(inputs["weight_g"]["maximum"], bean_bags.WEIGHT_MAX_G)
        self.assertEqual(set(inputs), set(bean_bags.BAG_FIELDS))
        settings = OPENAPI["paths"]["/api/beans/settings"]["post"]["requestBody"]
        low = settings["content"]["application/json"]["schema"]["properties"]
        self.assertEqual(low["low_shots"]["maximum"], bean_bags.LOW_SHOTS_MAX)
        self.assertEqual(
            schemas["BeanBags"]["properties"]["low_shots"]["maximum"],
            bean_bags.LOW_SHOTS_MAX,
        )
        view = bean_bags.bag_view(
            {"id": 1, "name": "x", "weight_g": 1.0}, {}, None, date(2026, 12, 15), 3
        )
        self.assertEqual(
            set(schemas["BeanBag"]["required"]), set(view) | set(bean_bags.BAG_FIELDS)
        )
        self.assertEqual(
            set(schemas["BeanBag"]["properties"]), set(schemas["BeanBag"]["required"])
        )
        shot = SHOT_SCHEMA["properties"]["bean_bag_id"]
        self.assertEqual(shot["type"], ["integer", "null"])
        self.assertNotIn("bean_bag_id", SHOT_SCHEMA.get("required", []))

    def test_every_bean_write_declares_the_dashboard_header(self):
        ref = {"$ref": "#/components/parameters/DashboardHeader"}
        paths = [path for path in OPENAPI["paths"] if path.startswith("/api/beans")]
        self.assertEqual(len(paths), 4)
        for path in paths:
            item = OPENAPI["paths"][path]
            self.assertNotIn("parameters", item.get("get", {}))
            params = item.get("parameters", []) + item["post"].get("parameters", [])
            self.assertIn(ref, params, path)
            self.assertIn("403", item["post"]["responses"], path)

    def test_the_bean_routes_in_the_spec_are_the_served_ones(self):
        server, _ = self._bean_server()
        served = set()
        for rule in server.app.url_map.iter_rules():
            if not rule.rule.startswith("/api/beans"):
                continue
            path = rule.rule.replace("<int:bag_id>", "{id}")
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                served.add((path, method.lower()))
        declared = {
            (path, method)
            for path, item in OPENAPI["paths"].items()
            if path.startswith("/api/beans")
            for method in item
            if method in ("get", "post", "delete")
        }
        self.assertEqual(served, declared)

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


class TestScaleContracts(unittest.TestCase):
    """yield_g, brew_ratio, the live scale block and the scale routes."""

    def test_shots_with_and_without_a_yield_match_the_schema(self):
        from baristaos.test.test_sqlite_store import record

        validate = Draft202012Validator(SHOT_SCHEMA).validate
        history = ShotHistory(state_path=None)
        plain = record(history)
        self.assertNotIn("yield_g", plain)
        validate(plain)
        history.link_scale(lambda start, end: 36.4)
        weighed = record(history)
        self.assertNotIn("brew_ratio", weighed)
        validate(weighed)
        dosed = history.update(weighed["id"], {"dose": 18.2})
        self.assertEqual((dosed["yield_g"], dosed["brew_ratio"]), (36.4, 2.0))
        validate(dosed)
        jsonschema.validate(history.list_payload(), _response_schema("/api/shots"))
        with self.assertRaises(jsonschema.ValidationError):
            validate(dict(dosed, yield_g=-1))

    def test_scale_routes_match_the_openapi_spec(self):
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
        )
        client = server.app.test_client()
        header = {"X-Espresso-Dashboard": "1"}
        schema = _response_schema("/api/scale")
        body = {"protocol": "bookoo", "address": "AA:BB:CC:DD:EE:FF"}
        jsonschema.validate(body, _component("ScaleSettings"))
        jsonschema.validate(client.get("/api/scale").get_json(), schema)
        saved = client.post("/api/scale", json=body, headers=header).get_json()
        jsonschema.validate(saved, schema)
        self.assertEqual(
            sorted(item["id"] for item in saved["protocols"]),
            OPENAPI["components"]["schemas"]["ScaleSettings"]["properties"]["protocol"][
                "enum"
            ],
        )
        with unittest.mock.patch.object(
            server.classifier,
            "snapshot_with_on_seconds",
            return_value=({"shot": {}, "today": {}}, None),
        ):
            block = server.status_payload()["scale"]
        jsonschema.validate(block, _component("StatusScale"))
        refused = client.post("/api/scale", json={}, headers=header)
        jsonschema.validate(refused.get_json(), _component("BeanError"))

    def test_the_scale_routes_in_the_spec_are_the_served_ones(self):
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
        )
        served = {
            (rule.rule, method.lower())
            for rule in server.app.url_map.iter_rules()
            if rule.rule.startswith("/api/scale")
            for method in rule.methods - {"HEAD", "OPTIONS"}
        }
        declared = {
            (path, method)
            for path, item in OPENAPI["paths"].items()
            if path.startswith("/api/scale")
            for method in item
        }
        self.assertEqual(served, declared)
        ref = {"$ref": "#/components/parameters/DashboardHeader"}
        for path, method in declared - {("/api/scale", "get")}:
            spec = OPENAPI["paths"][path][method]
            self.assertIn(ref, spec["parameters"], f"{method} {path}")
            self.assertIn("403", spec["responses"], f"{method} {path}")


class TestVisualizerContracts(unittest.TestCase):
    """The Visualizer routes, their header, and the file the Pi sends."""

    def _server(self):
        from baristaos.test.test_visualizer import FIXTURES, SHOT_ID
        from baristaos.visualizer import UploadResult, VisualizerSettings

        history = ShotHistory(state_path=None)
        for number in (76, 79):
            history._shots.append(
                json.loads((FIXTURES / f"shot-{number}.json").read_text())
            )

        class Client:
            def upload(self, body, credentials):
                return UploadResult(
                    SHOT_ID, f"https://visualizer.coffee/shots/{SHOT_ID}"
                )

        return StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            visualizer=VisualizerSettings(state_path=None),
            visualizer_client=Client(),
        )

    def test_visualizer_routes_match_the_openapi_spec(self):
        server = self._server()
        client = server.app.test_client()
        header = {"X-Espresso-Dashboard": "1"}
        status_schema = _component("VisualizerStatus")
        error_schema = _component("VisualizerError")
        status = client.get("/api/visualizer").get_json()
        jsonschema.validate(status, _response_schema("/api/visualizer"))
        self.assertEqual(status, {"configured": False})

        refused = client.post("/api/shots/76/visualizer", json={}, headers=header)
        self.assertEqual(refused.status_code, 409)
        jsonschema.validate(refused.get_json(), error_schema)
        responses = OPENAPI["paths"]["/api/shots/{id}/visualizer"]["post"]["responses"]
        self.assertIn("409", responses)

        account_schema = _request_schema("/api/visualizer")
        for body in (
            {"email": "barista@example.com", "password": "pw"},
            {"token": "abc123"},
        ):
            jsonschema.validate(body, account_schema)
            saved = client.post("/api/visualizer", json=body, headers=header)
            self.assertEqual(saved.status_code, 200)
            jsonschema.validate(saved.get_json(), status_schema)
        for body in ({"email": "a@b.c"}, {"token": "x", "email": "a@b.c"}, {}):
            with self.assertRaises(jsonschema.ValidationError, msg=body):
                jsonschema.validate(body, account_schema)
            self.assertEqual(
                client.post("/api/visualizer", json=body, headers=header).status_code,
                400,
            )

        file_query = {
            item["name"]: item
            for item in OPENAPI["paths"]["/api/shots/{id}/visualizer"]["get"][
                "parameters"
            ]
        }
        self.assertEqual(file_query["started_at"]["in"], "query")
        self.assertFalse(file_query["started_at"]["required"])
        changed = client.get("/api/shots/76/visualizer?started_at=2000-01-01T00:00:00Z")
        self.assertEqual(changed.status_code, 409)
        jsonschema.validate(changed.get_json(), error_schema)

        upload_schema = OPENAPI["paths"]["/api/shots/{id}/visualizer"]["post"]
        body_schema = _openapi_to_json_schema(
            upload_schema["requestBody"]["content"]["application/json"]["schema"]
        )
        jsonschema.validate({"confirm_suspect": True}, body_schema)
        jsonschema.validate(
            {"confirm_suspect": True, "started_at": "2026-12-15T08:00:00+00:00"},
            body_schema,
        )
        uploaded = client.post("/api/shots/76/visualizer", json={}, headers=header)
        self.assertEqual(uploaded.status_code, 200)
        jsonschema.validate(uploaded.get_json(), _component("VisualizerUpload"))
        suspect = client.post("/api/shots/79/visualizer", json={}, headers=header)
        jsonschema.validate(suspect.get_json(), error_schema)
        self.assertEqual(suspect.get_json()["reason"], "volume_suspect")

        cleared = client.delete("/api/visualizer", headers=header)
        jsonschema.validate(cleared.get_json(), status_schema)
        self.assertEqual(cleared.get_json(), {"configured": False})

    def test_account_errors_match_their_documented_responses(self):
        from baristaos.visualizer import VisualizerSaveError

        def declared(method, status):
            response = OPENAPI["paths"]["/api/visualizer"][method]["responses"][status]
            ref = response.get("$ref")
            if ref:
                response = OPENAPI["components"]["responses"][ref.rsplit("/", 1)[1]]
            schema = _openapi_to_json_schema(
                response["content"]["application/json"]["schema"]
            )
            schema["$defs"] = _openapi_to_json_schema(OPENAPI["components"]["schemas"])
            return schema

        class Failing:
            def save(self, credentials):
                raise VisualizerSaveError("Could not save (PermissionError)")

            def clear(self):
                raise VisualizerSaveError("Could not remove (PermissionError)")

        server = self._server()
        server.visualizer = Failing()
        client = server.app.test_client()
        header = {"X-Espresso-Dashboard": "1"}
        with contextlib.redirect_stdout(io.StringIO()):
            saved = client.post(
                "/api/visualizer", json={"token": "abc123"}, headers=header
            )
            removed = client.delete("/api/visualizer", headers=header)
        self.assertEqual(saved.status_code, 503)
        jsonschema.validate(saved.get_json(), declared("post", "503"))
        self.assertEqual(removed.status_code, 503)
        jsonschema.validate(removed.get_json(), declared("delete", "503"))
        refused = client.post("/api/visualizer", json={"token": ""}, headers=header)
        self.assertEqual(refused.status_code, 400)
        jsonschema.validate(refused.get_json(), declared("post", "400"))
        for headers, where in (
            (header, {"REMOTE_ADDR": "192.168.1.20"}),
            (dict(header, **{"X-Forwarded-Proto": "http"}), {}),
        ):
            in_clear = client.post(
                "/api/visualizer",
                json={"token": "abc123"},
                headers=headers,
                environ_base=where,
            )
            self.assertEqual(in_clear.status_code, 403)
            jsonschema.validate(in_clear.get_json(), declared("post", "403"))

    def test_the_file_matches_its_schema_and_never_has_samples(self):
        server = self._server()
        client = server.app.test_client()
        file_schema = _response_schema("/api/shots/{id}/visualizer")
        for shot_id in (76, 79):
            body = client.get(f"/api/shots/{shot_id}/visualizer").get_json()
            jsonschema.validate(body, file_schema)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(dict(body, samples=[]), file_schema)

    def test_every_visualizer_write_declares_the_dashboard_header(self):
        ref = {"$ref": "#/components/parameters/DashboardHeader"}
        paths = ("/api/visualizer", "/api/shots/{id}/visualizer")
        for path in paths:
            item = OPENAPI["paths"][path]
            self.assertNotIn(ref, item.get("parameters", []), path)
            # Reads need no header.
            self.assertNotIn(ref, item["get"].get("parameters", []), path)
            for method in ("post", "delete"):
                if method not in item:
                    continue
                self.assertIn(
                    ref, item[method].get("parameters", []), f"{method} {path}"
                )
                self.assertIn("403", item[method]["responses"], f"{method} {path}")

    def test_the_visualizer_routes_in_the_spec_are_the_served_ones(self):
        server = self._server()
        served = set()
        for rule in server.app.url_map.iter_rules():
            if "visualizer" not in rule.rule:
                continue
            path = rule.rule.replace("<int:shot_id>", "{id}")
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                served.add((path, method.lower()))
        declared = {
            (path, method)
            for path, item in OPENAPI["paths"].items()
            if "visualizer" in path
            for method in item
            if method in ("get", "post", "delete")
        }
        self.assertEqual(served, declared)

    def test_every_reason_the_server_gives_is_in_the_spec(self):
        from baristaos.visualizer import upload_error
        from baristaos.web import status_server

        reasons = set(status_server._VISUALIZER_REFUSALS)
        reasons |= {upload_error(code, "").reason for code in (401, 403, 429, 500)}
        reasons |= {
            upload_error(422, "daily limit").reason,
            upload_error(422, "").reason,
        }
        reasons |= {"timeout", "network"}
        enum = OPENAPI["components"]["schemas"]["VisualizerError"]["properties"]
        self.assertEqual(reasons, set(enum["reason"]["enum"]))
