"""Keep the test run out of the real state directory."""

import pytest


@pytest.fixture(autouse=True)
def _isolated_flow_calibration(tmp_path, monkeypatch):
    # ``build_analog_devices`` loads the flow calibration, which writes
    # ``~/.baristaos/flow.json`` when it is missing. On the Pi that is the
    # live file, so every test gets its own path instead.
    monkeypatch.setenv("FLOW_CALIBRATION_PATH", str(tmp_path / "flow.json"))
    monkeypatch.delenv("FLOW_PULSES_PER_LITER", raising=False)
