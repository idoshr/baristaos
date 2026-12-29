import math
import signal
import threading
from contextlib import nullcontext
from time import localtime, monotonic
from typing import Any, Optional

from baristaos.alerts import AlertSettings, AlertWatcher
from baristaos.analog_sensor.analog_sensor import AnalogSensor
from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.home_assistant import HomeAssistantPublisher, machine_states
from baristaos.machine_state import MachineState, MachineStateClassifier
from baristaos.maintenance import Maintenance
from baristaos.mqtt import MqttPublisher
from baristaos.scale import ScaleService
from baristaos.sd_notify import notify_systemd
from baristaos.shot_history import ShotHistory
from baristaos.utils import font
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import (
    StatusServer,
    collect_sensor_readings,
    flow_total_ml,
    is_boiler,
    sensor_text,
)


class SensorHealth:
    """Latest read outcome for one device, with throttled logging."""

    LOG_INTERVAL = 30.0

    def __init__(self, name):
        self.name = name
        self.ok = True
        self.last_error = None
        self.last_ok_at = None
        self.error_count = 0
        self._last_log = None

    def record_success(self, now):
        self.ok = True
        self.last_ok_at = now

    def record_failure(self, error, now, action="read"):
        self.ok = False
        self.last_error = f"{type(error).__name__}: {error}"
        self.error_count += 1
        if self._last_log is None or now - self._last_log >= self.LOG_INTERVAL:
            self._last_log = now
            print(f"{self.name} {action} failed ({self.error_count}): {error}")

    def snapshot(self, now):
        if self.last_ok_at is None:
            age = None
        else:
            age = round(max(0.0, now - self.last_ok_at), 3)
        return {
            "ok": self.ok,
            "last_error": self.last_error,
            "last_ok_age_s": age,
        }


class BaristaOS:
    def __init__(
        self,
        analog_devices: Optional[list[AnalogSensor]] = None,
        digital_sensors: Optional[list] = None,
        client_ha=None,
        display=None,
        web_server: Optional[StatusServer] = None,
        render_interval: float = 0.1,
        ha_update_interval: float = 1.0,
        tank: Optional[WaterTank] = None,
        shot_history: Optional[ShotHistory] = None,
        classifier: Optional[MachineStateClassifier] = None,
        maintenance: Optional[Maintenance] = None,
        mqtt: Optional[MqttPublisher] = None,
        scale: Optional[ScaleService] = None,
        alerts: Optional[AlertSettings] = None,
    ):
        """
        Initialize BaristaOS monitoring system.

        Args:
            analog_devices: List of analog sensors (pressure, flow, etc.)
            digital_sensors: List of digital sensors (DHT22, etc.)
            client_ha: Home Assistant API client
            display: OLED display device
            web_server: StatusServer serving the web dashboard (optional)
            render_interval: Update interval in seconds (default: 0.1)
            ha_update_interval: Minimum seconds between Home Assistant
                submissions (default: 1.0). The HTTP push runs on a worker
                thread, so this only limits how often a snapshot is queued.
            tank: Tank counter. With a web server, the server's tank is used.
                Headless runs keep their own, in memory unless a path is set.
            shot_history: Shot log. Same rule as ``tank``.
            classifier: Machine state. Same rule as ``tank``.
            maintenance: Shots and water since the last backflush and
                descale. Same rule as ``tank``.
            mqtt: MQTT publisher. It reads the machine, tank and newest shot
                on its own thread, and stays idle until a broker is set up.
            scale: Bluetooth scale. Same rule as ``tank``. It stays idle until
                one is set up.
            alerts: Which alerts the Home Assistant publishers send. None is
                none of them.
        """
        self.analog_devices: list[AnalogSensor] = analog_devices or []
        self.digital_sensors: list = digital_sensors or []
        self.all_sensors = self.analog_devices + self.digital_sensors
        self.client_ha = client_ha
        self.display = display
        self.web_server: Optional[StatusServer] = web_server
        if web_server is not None:
            self.tank = web_server.tank
            self.maintenance = web_server.maintenance
            self.shot_history = web_server.shot_history
            self.classifier = web_server.classifier
            self._scale: Optional[ScaleService] = web_server.scale
        else:
            self._scale = scale
            # In memory: importing or constructing the app must not start a
            # writer thread against the real shot log.
            self.shot_history = (
                shot_history
                if shot_history is not None
                else ShotHistory(state_path=None)
            )
            if scale is not None:
                self.shot_history.link_scale(scale.yield_between)
            self.tank = tank if tank is not None else WaterTank(state_path=None)
            self.maintenance = maintenance if maintenance is not None else Maintenance()
            self.classifier = (
                classifier
                if classifier is not None
                else MachineStateClassifier(shot_history=self.shot_history)
            )
            if getattr(self.classifier, "on_suspect_shot", False) is None:
                # Same as the web server: a suspect shot's water comes back
                # out of the tank, so Home Assistant sees the same figure.
                self.classifier.on_suspect_shot = self._discount_suspect
            if getattr(self.classifier, "on_shot_closed", False) is None:
                self.classifier.on_shot_closed = self._on_shot_closed
            _count, _reliable, omitted = self.shot_history.totals_on_local_day(
                localtime()[:3]
            )
            self.tank.settle_legacy_suspect(omitted)
        self.render_interval: float = render_interval
        self.ha_update_interval: float = ha_update_interval
        self._last_ha_update: float = 0.0
        self._publisher = (
            HomeAssistantPublisher(client_ha) if client_ha is not None else None
        )
        self._mqtt = mqtt
        if mqtt is not None:
            mqtt.source = self._mqtt_snapshot
        self._alerts: Optional[AlertWatcher] = None
        self._alert_input_failed = False
        self._alert_input_back_at: Optional[float] = None
        if alerts is not None and alerts.kinds:
            self._alerts = AlertWatcher(alerts)
            if mqtt is not None:
                mqtt.alert_kinds = alerts.kinds
        self._health = {
            sensor.name: SensorHealth(sensor.name) for sensor in self.all_sensors
        }
        self._display_health = SensorHealth("display")
        self.ticks = 0
        self._stop = threading.Event()
        self._shut_down = False
        self._scale_started = False
        self._previous_signals: dict[int, Any] = {}
        # systemd restarts us if this is quieter than WatchdogSec (30s).
        self._watchdog_interval = 10.0

    def run(self, max_ticks=None, max_seconds=None):
        # With a dashboard it runs on: that page says what is missing.
        if not self.all_sensors and self.web_server is None:
            raise ValueError(
                "No sensors to read (provide analog_devices or digital_sensors)"
            )

        installed = self._install_signals()
        self._stop.clear()
        try:
            if self.web_server:
                self.web_server.start()
            if self._publisher:
                self._publisher.start()
            if self._mqtt is not None:
                self._mqtt.start()
            if self._scale is not None:
                self._scale.start()
                self._scale_started = True

            notify_systemd("READY=1")
            notify_systemd("WATCHDOG=1")
            last_watchdog = monotonic()

            # max_ticks and max_seconds let a test run a finite loop. Production
            # calls run() with no limit and stays here until the process stops.
            # The count is per call, so a second run(max_ticks=n) does n more.
            started = monotonic()
            completed = 0
            while not self._stop.is_set():
                if max_ticks is not None and completed >= max_ticks:
                    break
                if max_seconds is not None and monotonic() - started >= max_seconds:
                    break
                if (
                    not self.all_sensors
                    and self.web_server is not None
                    and self.web_server.listener_ended
                ):
                    # Nothing to read and nobody to tell: let systemd retry.
                    raise RuntimeError(
                        "No sensors to read, and the dashboard could not listen on "
                        f"{self.web_server.host}:{self.web_server.port}"
                    )
                self._tick()
                completed += 1
                self.ticks += 1
                now = monotonic()
                if now - last_watchdog >= self._watchdog_interval:
                    notify_systemd("WATCHDOG=1")
                    last_watchdog = now
            return completed
        finally:
            self.shutdown()
            if installed:
                self._restore_signals()

    def _tick(self):
        loop_start = monotonic()

        for sensor in self.all_sensors:
            self._record_read(sensor, loop_start)

        # Snapshot readings for the web dashboard. Cheap in-memory copy,
        # so it runs every tick and HTTP handlers never touch the ADCs.
        health = {
            name: item.snapshot(loop_start) for name, item in self._health.items()
        }
        if self.web_server:
            self.web_server.update(self.all_sensors, health=health)
        else:
            self._feed_headless(health)
        self._observe_pressure_zeros()
        self._send_alerts(loop_start)

        # Queue the newest snapshot for the publisher thread. The HTTP push
        # runs there, so a slow Home Assistant cannot stall sampling, the
        # shot timer or the display. Submissions are throttled; the worker
        # keeps only the newest snapshot and backs off while HA is down.
        if (
            self._publisher
            and (loop_start - self._last_ha_update) >= self.ha_update_interval
        ):
            self._publisher.submit(self._ha_states())
            self._last_ha_update = loop_start

        if self.display:
            try:
                self._draw()
            except Exception as error:
                self._display_health.record_failure(error, loop_start, action="render")

        elapsed = monotonic() - loop_start
        # Event.wait returns as soon as SIGTERM sets the stop flag, so
        # shutdown is not stuck for the rest of the render interval.
        self._stop.wait(max(0.0, self.render_interval - elapsed))

    def _send_alerts(self, now: float) -> None:
        """Queue the alerts that are due. The publishers' threads send them."""
        watcher = self._alerts
        if watcher is None:
            return
        for alert in watcher.update(self._alert_state(now), self.tank.snapshot()):
            for publisher in (self._publisher, self._mqtt):
                if publisher is not None:
                    publisher.alert(alert)

    def _alert_state(self, now: float) -> Optional[str]:
        """The published machine state, or None for a ``ready`` that may be wrong.

        A boiler sensor that fails to read is classified like a machine
        without one, which is ready even when it is switched off. A head or
        flow sensor that fails during a shot ends it, which reads as ready
        too. That state outlives the failure by the classifier's dwell, so
        wait twice that from the first good reading.
        """
        state = getattr(self.classifier, "state", None)
        if self._ready_input_failed():
            self._alert_input_failed = True
            self._alert_input_back_at = None
        elif self._alert_input_failed:
            if self._alert_input_back_at is None:
                self._alert_input_back_at = now
            dwell = getattr(self.classifier, "dwell_seconds", 0.0)
            if now - self._alert_input_back_at > 2.0 * dwell:
                self._alert_input_failed = False
        if self._alert_input_failed and state == MachineState.READY:
            return None
        return state

    def _ready_input_failed(self) -> bool:
        """True while a sensor that tells ready from another state is failing."""
        # A shot can also start from steaming or a high boiler. If a sensor
        # fails before that shot is seen, the last state is still that one.
        maybe_shot = self._alerts is not None and self._alerts.state in (
            MachineState.BREWING,
            MachineState.STEAMING,
            MachineState.OVERPRESSURE,
        )
        head_seen = False
        for sensor in self.analog_devices:
            ok = self._health[sensor.name].ok
            if isinstance(sensor, PressureAnalogSensor):
                if is_boiler(sensor.name):
                    matters = True
                else:
                    # Only the first one is read as the head.
                    matters = maybe_shot and not head_seen
                    head_seen = True
            else:
                matters = maybe_shot and isinstance(sensor, WaterFlowAnalogSensor)
            if matters and not ok:
                return True
        return False

    def _feed_headless(self, health) -> None:
        """Advance state, tank and history when no web server is running."""
        readings = collect_sensor_readings(self.all_sensors, health)
        # The tank first: a shot the classifier closes as suspect is
        # discounted from usage that already includes its water.
        if readings["tank_ml"] is not None:
            self.tank.update(readings["tank_ml"])
            self.maintenance.update(readings["tank_ml"])
        self.classifier.update(
            readings["head_bar"],
            readings["boiler_bar"],
            readings["flow_mls"],
            readings["total_ml"],
            flow_sensor=readings["flow_sensor"],
        )

    def _install_signals(self) -> bool:
        if threading.current_thread() is not threading.main_thread():
            return False
        for sig in (signal.SIGINT, signal.SIGTERM):
            self._previous_signals[sig] = signal.getsignal(sig)
            signal.signal(sig, self._handle_signal)
        return True

    def _handle_signal(self, signum, frame) -> None:
        self._stop.set()

    def _restore_signals(self) -> None:
        for sig, previous in self._previous_signals.items():
            signal.signal(sig, previous)
        self._previous_signals = {}

    def shutdown(self) -> None:
        """Flush durable state and stop sampler threads.

        Safe to call more than once. Sensor threads are joined from their
        own ``stop`` methods; the flow sampler's join is 1 s and the DHT
        poll returns as soon as its stop flag is set.
        """
        if self._shut_down:
            # Another run() started these again.
            self._stop_mqtt()
            self._stop_scale()
            return
        self._shut_down = True
        self._stop.set()
        self._stop_sensors()
        close = getattr(self.classifier, "close_open_pull", None)
        if self.web_server is not None:
            # Under the feed lock: a refill that is closing the pull has
            # counted its shot before the counters close below.
            close = self.web_server._close_open_pull
        if close is not None:
            # Closing a suspect pull discounts the tank, so the tank needs
            # the flow total the pull was measured against.
            self._quiet("Could not update the water tank", self._feed_tank_final)
            self._quiet("Could not close the open pull", close)
        self._flush_history()
        # close() does the final save and stops the writer under one
        # deadline, so a stalled card costs one timeout, not two.
        close_tank = getattr(self.tank, "close", None)
        if close_tank is not None:
            self._quiet("Could not save and close the water tank", close_tank)
        else:
            save = getattr(self.tank, "save", None)
            if save is not None:
                self._quiet("Could not save the water tank", save)
        self._quiet("Could not save the maintenance counts", self.maintenance.close)
        if self._publisher is not None:
            self._publisher.stop()
        self._stop_mqtt()
        # After the open shot was saved with its yield.
        self._stop_scale()

    def _stop_mqtt(self) -> None:
        if self._mqtt is not None:
            self._quiet("Could not stop the MQTT publisher", self._mqtt.stop)

    def _stop_scale(self) -> None:
        """Let go of the scale if this app started it. Another may share it."""
        if self._scale is not None and self._scale_started:
            self._scale_started = False
            self._quiet("Could not disconnect the scale", self._scale.stop)

    def _discount_suspect(self, ml: float) -> float:
        """Same as the web server: feed the live meter total, then discount."""
        total_ml = flow_total_ml(self.all_sensors)
        self.maintenance.discount_at_total(ml, total_ml)
        return self.tank.discount_at_total(ml, total_ml)

    def _on_shot_closed(self, saved: bool) -> None:
        if saved:
            self.maintenance.add_shot()

    def _feed_tank_final(self) -> None:
        """Give the tank the last flow total, once the sensors have stopped."""
        now = monotonic()
        health = {name: item.snapshot(now) for name, item in self._health.items()}
        # The dashboard still answers. As on a tick, read under its lock: a
        # refill may feed a newer total, and an older one after it would look
        # like a meter that started over.
        server = self.web_server
        with server._feed_lock if server is not None else nullcontext():
            readings = collect_sensor_readings(self.all_sensors, health)
            if readings["tank_ml"] is not None:
                self.tank.update(readings["tank_ml"])
                self.maintenance.update(readings["tank_ml"])

    def _stop_sensors(self) -> None:
        for sensor in list(self.all_sensors):
            stop = getattr(sensor, "stop", None)
            if stop is None:
                continue
            name = getattr(sensor, "name", "sensor")
            self._quiet(f"{name} stop failed", stop)

    def _flush_history(self) -> None:
        history = self.shot_history
        if history is None:
            return
        self._quiet("Could not flush shot history", history.flush)
        closer = getattr(history, "close", None)
        if closer is not None:
            self._quiet("Could not close shot history", closer)

    @staticmethod
    def _quiet(label: str, func) -> None:
        try:
            func()
        except Exception as error:
            print(f"{label}: {error}")

    def _observe_pressure_zeros(self) -> None:
        """Train a pressure zero only while that sensor is known to read zero."""
        # The published state only. A full snapshot() copies the recent-shot
        # strip and checks the local date, which is waste ten times a second.
        machine_state = getattr(self.classifier, "state", None)
        flow_mls = 0.0
        for sensor in self.analog_devices:
            rate = getattr(sensor, "flow_rate", None)
            if rate is None:
                continue
            health = self._health.get(sensor.name)
            if health is not None and not health.ok:
                # A faulty meter's rate is frozen. Unknown flow could be a
                # pull, so the head must not train its zero on it. The
                # boiler's rule does not use flow and is unaffected.
                flow_mls = math.inf
                break
            flow_mls += float(rate) * 1000.0 / 60.0
        for sensor in self.analog_devices:
            observe = getattr(sensor, "observe_zero", None)
            tracks = getattr(sensor, "tracks_zero", None)
            if observe is None or tracks is None:
                continue
            observe(tracks(machine_state, flow_mls))

    def _draw(self):
        # NB the luma canvas only sends the frame when this block ends.
        # A simulator display draws with Pillow, so luma is not imported.
        canvas = _display_canvas(self.display)
        with canvas(self.display, dither=True) as draw:
            position_height = 15
            for sensor in self.all_sensors:
                health = self._health[sensor.name]
                text = sensor_text(sensor, health.ok)
                draw.text(
                    (5, position_height),
                    text,
                    fill="white",
                    font=font,
                )
                position_height += 15

    def _record_read(self, sensor, now):
        """Read one sensor. A stale DHT sample counts as a failed read."""
        health = self._health[sensor.name]
        try:
            sensor.read()
        except Exception as error:
            # A failed read is "unknown", not the previous sample.
            health.record_failure(error, now)
            return
        sample_problem = getattr(sensor, "sample_problem", None)
        problem = sample_problem() if sample_problem else None
        if problem is not None:
            health.record_failure(problem, now)
            return
        health.record_success(now)

    def _mqtt_snapshot(self) -> dict:
        """What the MQTT publisher sends. Runs on its thread, not this loop.

        Copies taken under each store's own lock, as ``/api/status`` does.
        """
        recent = self.shot_history.status_summary(limit=1)["recent"]
        return {
            "machine": self.classifier.snapshot(),
            "tank": self.tank.snapshot(),
            "last_shot": recent[0] if recent else None,
        }

    def _ha_states(self):
        """Sensor entities that read successfully, plus machine, shot and tank."""
        states = []
        for sensor in self.all_sensors:
            if not self._health[sensor.name].ok:
                continue
            if hasattr(sensor, "ha_states"):
                states.extend(sensor.ha_states())
        if self.classifier is not None and self.tank is not None:
            states.extend(
                machine_states(
                    self.classifier.snapshot(),
                    self.tank.snapshot(),
                )
            )
        return states


def _display_canvas(device):
    """The OLED canvas. Sim displays never import luma."""
    if getattr(device, "sim_display", False):
        from baristaos.sim.sensors import PillowCanvas

        return PillowCanvas
    from luma.core.render import canvas

    return canvas
