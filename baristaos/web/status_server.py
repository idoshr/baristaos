"""Small Flask web dashboard exposing live machine status over the local network."""

import ipaddress
import math
import mimetypes
import os
import re
import threading
from bisect import bisect_right
from datetime import date
from time import localtime, monotonic
from typing import Optional, Sequence

from flask import Flask, Response, jsonify, request, send_from_directory

from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.bean_bags import BagError, BagNotFound, BagSaveError, BeanBags
from baristaos.heat_soak import DEFAULT_MINUTES as DEFAULT_HEAT_SOAK_MINUTES
from baristaos.heat_soak import heat_soak_block
from baristaos.machine_profile import MachineProfileStore, ProfileError, global_settings
from baristaos.machine_state import MachineStateClassifier
from baristaos.maintenance import KINDS as MAINTENANCE_KINDS
from baristaos.maintenance import Maintenance, MaintenanceSaveError
from baristaos.mqtt import (
    MqttInputError,
    MqttSaveError,
    MqttSettings,
    MqttUnreadableError,
    config_from_body,
)
from baristaos.reference_shots import ReferenceSaveError, ReferenceShots
from baristaos.scale import (
    ScaleInputError,
    ScaleSaveError,
    ScaleService,
    ScaleUnavailable,
)
from baristaos.scale import config_from_body as scale_from_body
from baristaos.shot_history import (
    ShotHistory,
    ShotPendingError,
    ShotReadError,
    ShotSaveError,
)
from baristaos.shot_stats import shots_csv, usage_stats
from baristaos.shot_targets import DEFAULT_TARGETS, ShotTargets, target_settings
from baristaos.storage import Stores
from baristaos.visualizer import (
    MIN_POINTS,
    NoCurve,
    UploadError,
    VisualizerClient,
    VisualizerInputError,
    VisualizerSaveError,
    VisualizerSettings,
    credentials_from_body,
    shot_file_bytes,
    shot_filename,
)
from baristaos.water_tank import TankSaveError, WaterTank


def flow_total_ml(sensors) -> Optional[float]:
    """The flow meters' lifetime total now, in ml. None without a meter.

    Read at the moment it is called, so a discount and the tank figure it
    comes off are taken from the same pulse count.
    """
    total = None
    for sensor in sensors or ():
        if isinstance(sensor, WaterFlowAnalogSensor):
            total = (total or 0.0) + sensor.liter * 1000
    return total


def mark_unreliable_volume(tank: dict, today: Optional[dict]) -> dict:
    """Flag the tank figure while it carries a suspect-shot discount.

    The suspect water itself is already out of ``used_ml``: the tank
    takes it back when the shot is saved (``WaterTank.discount``) and
    reports ``suspect_adjusted`` until the next refill. ``today`` is not
    used: the daily tally has its own ``volume_unreliable`` flag.
    """
    # The daily tally has its own flag. The tank note follows the
    # adjustment written into the tank, and a refill clears that.
    _ = today
    if not tank.get("suspect_adjusted"):
        return tank
    flagged = dict(tank)
    flagged["volume_unreliable"] = True
    return flagged


PATH = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = f"{PATH}/static"
mimetypes.add_type("font/woff2", ".woff2")


class StatusServer:
    """
    Serves a mobile-oriented status page and a JSON API for the espresso machine.

    The render loop calls :meth:`update` on every tick with the live sensors;
    the values are copied into a lock-protected snapshot so HTTP requests never
    touch the sensors (and therefore never trigger I2C/SPI traffic) from the
    Flask worker threads.

    Flow sensors additionally get a rolling history of cumulative volume,
    which is what makes "water delivered in the last N seconds" answerable
    without the sensor itself having to keep a window.
    """

    # Rolling window used for the "recent water" figure and the bar chart.
    WINDOW_SECONDS = 120.0
    # Number of bars in the chart; 40 bars over 120s = one bar per 3 seconds.
    CHART_BUCKETS = 40
    # A little slack beyond the window so a bucket edge always has a sample
    # older than it to interpolate from.
    HISTORY_SLACK_SECONDS = 10.0
    # How many saved shots the status payload carries. Curves stay on
    # GET /api/shots/<id> so the one-second poll stays small.
    RECENT_SHOTS = 12
    # How long an upload waits for a new shot to reach the file on disk
    # before it answers not_saved. Visualizer then waits its own 20 s at most.
    VISUALIZER_SAVE_WAIT = 10.0

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8080,
        window_seconds: float = WINDOW_SECONDS,
        tank: Optional[WaterTank] = None,
        classifier: Optional[MachineStateClassifier] = None,
        shot_history: Optional[ShotHistory] = None,
        profiles: Optional[MachineProfileStore] = None,
        references: Optional[ReferenceShots] = None,
        beans: Optional[BeanBags] = None,
        visualizer: Optional[VisualizerSettings] = None,
        visualizer_client: Optional[VisualizerClient] = None,
        stores: Optional[Stores] = None,
        mqtt: Optional[MqttSettings] = None,
        scale: Optional[ScaleService] = None,
        heat_soak_minutes: float = DEFAULT_HEAT_SOAK_MINUTES,
        shot_targets: ShotTargets = DEFAULT_TARGETS,
        maintenance: Optional[Maintenance] = None,
        expected_sensors: Sequence[dict] = (),
    ):
        """
        Initialize the status server.

        Args:
            host: Interface to bind to (0.0.0.0 exposes it on the LAN).
            port: TCP port to listen on.
            window_seconds: Length of the recent-water window, in seconds.
            tank: Water tank counter; a default 2 L tank is created if omitted.
            classifier: Machine state classifier; a default one is created if
                omitted, wired to ``shot_history`` so completed pulls are
                recorded.
            shot_history: Persisted shot log. A default log (under
                ``~/.baristaos/``) is created if omitted. Pass the same
                instance the classifier records into when supplying both.
            profiles: Active machine profile. When supplied, the tank size
                follows it, including a later switch. Omitted, a tank the
                caller passed in is left as it is.
            references: Reference shot per bean. Omitted, they are kept in
                memory only, like the profile store above.
            beans: Bean bags. Omitted, they are kept in memory only. Each
                shot the log opens is linked to the active bag.
            visualizer: The Visualizer account. Omitted, it is kept in
                memory only.
            visualizer_client: Sends shots to Visualizer. Omitted, the real
                site is used; the tests pass one aimed at a mock server.
            stores: The shot log, references and bean bags as one
                interface, as ``storage.open_stores`` opens them. Give it
                or the three stores above, not both.
            mqtt: The MQTT broker's settings. Omitted, they are kept in
                memory only.
            scale: The Bluetooth scale. Omitted, its settings are kept in
                memory only. Each saved shot takes its yield from it.
            heat_soak_minutes: Target of the heat-soak timer. 0 turns it off.
            shot_targets: The time window and volume the dashboard compares a
                saved shot with, the head pressure band and the usual dose.
            maintenance: Shots and water since the last backflush and
                descale. Omitted, they are kept in memory with no limits.
            expected_sensors: The sensors this setup should have, each a
                ``name``, ``kind``, ``input`` and ``setting``. The dashboard
                says which are missing. Empty, the status leaves them out.
        """
        self.host = host
        self.port = port
        self.window_seconds = window_seconds
        self.heat_soak_minutes = heat_soak_minutes
        self.shot_targets = shot_targets
        self.expected_sensors = list(expected_sensors)
        self.maintenance = maintenance if maintenance is not None else Maintenance()
        self.profiles = (
            profiles if profiles is not None else MachineProfileStore(state_path=None)
        )
        if tank is not None:
            self.tank = tank
        else:
            active = self.profiles.active()
            capacity = None if active is None else active.tank_capacity_ml
            self.tank = WaterTank(capacity_ml=capacity)
        if stores is None:
            stores = Stores(
                shot_history if shot_history is not None else ShotHistory(),
                (
                    references
                    if references is not None
                    else ReferenceShots(state_path=None)
                ),
                beans if beans is not None else BeanBags(state_path=None),
            )
        elif any(store is not None for store in (shot_history, references, beans)):
            raise ValueError("pass stores or the stores it holds, not both")
        # Every stored shot, reference and bag is reached through this.
        self.stores = stores
        # New shots go to the active bag, and after a failed load they take
        # no id a kept reference names. See ``Stores.link``.
        self.stores.link()
        self.scale = scale if scale is not None else ScaleService()
        self.shot_history.link_scale(self.scale.yield_between)
        self.visualizer = (
            visualizer
            if visualizer is not None
            else VisualizerSettings(state_path=None)
        )
        self.mqtt = mqtt if mqtt is not None else MqttSettings(state_path=None)
        self.visualizer_client = (
            visualizer_client if visualizer_client is not None else VisualizerClient()
        )
        self.classifier = (
            classifier
            if classifier is not None
            else MachineStateClassifier(shot_history=self.shot_history)
        )
        self.classifier.shot_span_seconds = (
            self.window_seconds + self.HISTORY_SLACK_SECONDS
        )
        self.classifier.on_shot_closed = self._on_shot_closed
        self.classifier.on_suspect_shot = self._discount_suspect
        # The render loop's tank and classifier feed, and a refill closing
        # the open pull, run one at a time.
        self._feed_lock = threading.Lock()
        self._flow_sensors: list = []
        _count, _reliable, omitted = self.shot_history.totals_on_local_day(
            localtime()[:3]
        )
        self.tank.settle_legacy_suspect(omitted)
        if profiles is not None:
            self.profiles.apply(self.tank)

        self._lock = threading.Lock()
        self._snapshot: dict = {
            "pressure": [],
            "flow": [],
            "other": [],
            "uptime": 0.0,
        }
        # name -> list[(monotonic_time, cumulative_liters)], oldest first
        self._flow_history: dict[str, list[tuple[float, float]]] = {}
        self._started_at = monotonic()
        self._thread: Optional[threading.Thread] = None

        self.app = Flask(__name__, static_folder=None)
        self._register_routes()

    def _register_routes(self) -> None:
        self.app.register_error_handler(ShotReadError, _shot_not_read)

        @self.app.route("/")
        def index():
            return send_from_directory(STATIC_DIR, "index.html")

        @self.app.route("/calibration")
        def calibration():
            return send_from_directory(STATIC_DIR, "calibration.html")

        @self.app.route("/manifest.webmanifest")
        def manifest():
            return send_from_directory(STATIC_DIR, "manifest.webmanifest")

        # The service worker must be served from the site root to control
        # the whole origin; the icons ride along. Explicit per-file rules
        # keep HTTP semantics for everything else: a GET on the POST-only
        # reset endpoint still answers 405 with Allow: POST instead of
        # falling into a catch-all and 404ing as a missing file.
        def static_rule(filename):
            def view():
                return send_from_directory(STATIC_DIR, filename)

            return view

        for filename in (
            "sw.js",
            "dashboard_logic.js",
            "icon.svg",
            "icon-192.png",
            "icon-512.png",
            "apple-touch-icon.png",
        ):
            self.app.add_url_rule(
                f"/{filename}",
                f"static_{filename.replace('.', '_')}",
                static_rule(filename),
            )

        # The face is self-hosted. A catch-all would hide the 405 on POST
        # routes, so the font gets its own rule like the rest of the shell.
        def manrope():
            return send_from_directory(STATIC_DIR, "fonts/manrope.woff2")

        self.app.add_url_rule("/fonts/manrope.woff2", "static_manrope", manrope)

        @self.app.route("/api/status")
        def status():
            return jsonify(self.status_payload())

        @self.app.route("/api/shots")
        def shots():
            """
            Saved shots, newest first, without curve samples.

            Optional ``offset`` skips the newest N, and optional ``limit``
            keeps N summaries after that. With neither, every summary is
            returned. ``count`` is always the number of shots on hand. Read
            from memory: the summaries are loaded at startup and appended
            when a shot is saved.
            """
            limit = _parse_limit(request.args.get("limit"))
            if limit is False:
                return jsonify({"error": "invalid limit"}), 400
            offset = _parse_limit(request.args.get("offset"))
            if offset is False:
                return jsonify({"error": "invalid offset"}), 400
            return jsonify(
                self.shot_history.list_payload(limit=limit, offset=offset or 0)
            )

        @self.app.route("/api/shots/current")
        def shot_current():
            """
            Samples of the shot that is still running.

            Optional ``after`` is an elapsed time in seconds. The list
            keeps only points newer than that, so the page can append
            the tail. A quiet machine answers ``active: false`` and an
            empty list. Saved shots stay on ``/api/shots/<id>``.
            ``/api/status`` does not carry these samples.
            """
            try:
                after = _parse_after(request.args.get("after"))
            except ValueError:
                return jsonify({"error": "invalid after"}), 400
            return jsonify(self.shot_history.current_payload(after=after))

        @self.app.route("/api/shots/<int:shot_id>")
        def shot_detail(shot_id):
            """One saved shot, including its pressure and flow curves."""
            shot = self.shot_history.get(shot_id)
            if shot is None:
                return jsonify({"error": "shot not found"}), 404
            return jsonify(shot)

        self.app.add_url_rule("/api/shots/stats", "shot_stats", self._shot_stats)
        self.app.add_url_rule("/api/shots.csv", "shots_csv", self._shots_csv)

        self.app.add_url_rule(
            "/api/shots/<int:shot_id>",
            "update_shot",
            self._update_shot,
            methods=["POST"],
        )

        self.app.add_url_rule(
            "/api/shots/<int:shot_id>/reference",
            "set_reference_shot",
            self._set_reference_shot,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/shots/<int:shot_id>/reference",
            "clear_reference_shot",
            self._clear_reference_shot,
            methods=["DELETE"],
        )
        self.app.add_url_rule(
            "/api/reference-shots", "reference_shots", self._reference_shots
        )
        self.app.add_url_rule(
            "/api/reference-shots",
            "update_reference_shots",
            self._update_reference_shots,
            methods=["POST"],
        )

        self.app.add_url_rule("/api/beans", "bean_bags", self._bean_bags)
        self.app.add_url_rule(
            "/api/beans", "add_bean_bag", self._add_bean_bag, methods=["POST"]
        )
        self.app.add_url_rule(
            "/api/beans/<int:bag_id>",
            "edit_bean_bag",
            self._edit_bean_bag,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/beans/active",
            "select_bean_bag",
            self._select_bean_bag,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/beans/settings",
            "bean_settings",
            self._bean_settings,
            methods=["POST"],
        )

        self.app.add_url_rule(
            "/api/shots/<int:shot_id>/visualizer",
            "visualizer_file",
            self._visualizer_file,
        )
        self.app.add_url_rule(
            "/api/shots/<int:shot_id>/visualizer",
            "upload_to_visualizer",
            self._upload_to_visualizer,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/visualizer", "visualizer_settings", self._visualizer_settings
        )
        self.app.add_url_rule(
            "/api/visualizer",
            "save_visualizer_settings",
            self._save_visualizer_settings,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/visualizer",
            "clear_visualizer_settings",
            self._clear_visualizer_settings,
            methods=["DELETE"],
        )

        self.app.add_url_rule("/api/mqtt", "mqtt_settings", self._mqtt_settings)
        self.app.add_url_rule(
            "/api/mqtt",
            "save_mqtt_settings",
            self._save_mqtt_settings,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/mqtt",
            "clear_mqtt_settings",
            self._clear_mqtt_settings,
            methods=["DELETE"],
        )

        self.app.add_url_rule("/api/scale", "scale_settings", self._scale_settings)
        self.app.add_url_rule(
            "/api/scale", "save_scale", self._save_scale, methods=["POST"]
        )
        self.app.add_url_rule(
            "/api/scale", "clear_scale", self._clear_scale, methods=["DELETE"]
        )
        self.app.add_url_rule(
            "/api/scale/tare", "tare_scale", self._tare_scale, methods=["POST"]
        )

        self.app.add_url_rule(
            "/api/tank/reset", "reset_tank", self._reset_tank, methods=["POST"]
        )
        self.app.add_url_rule(
            "/api/maintenance/<kind>/reset",
            "reset_maintenance",
            self._reset_maintenance,
            methods=["POST"],
        )

        self.app.add_url_rule(
            "/api/machine-profiles", "machine_profiles", self._machine_profiles
        )
        self.app.add_url_rule(
            "/api/machine-profile", "machine_profile", self._machine_profile
        )
        self.app.add_url_rule(
            "/api/machine-profile",
            "set_machine_profile",
            self._set_machine_profile,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/machine-profile/prompt/dismiss",
            "dismiss_machine_prompt",
            self._dismiss_machine_prompt,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/api/machine-profile/refilled",
            "confirm_machine_refill",
            self._confirm_machine_refill,
            methods=["POST"],
        )

    def _shot_stats(self):
        """Shots per day and week, water used and averages. Read only."""
        shots = self.shot_history.list_payload()["shots"]
        return jsonify(usage_stats(shots, date(*localtime()[:3])))

    def _shots_csv(self):
        """Every saved shot's summary as a CSV download, oldest first."""
        shots = self.shot_history.list_payload()["shots"]
        filename = f"baristaos-shots-{date(*localtime()[:3]).isoformat()}.csv"
        return Response(
            shots_csv(reversed(shots)),
            mimetype="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    def _update_shot(self, shot_id):
        """Save dose, bean, grind, note and rating, or move the shot to
        another bag with ``bean_bag_id``. All of them are optional.

        A bag id must name a stored bag, archived or not; ``null`` unlinks
        the shot. A bad value answers 400 and changes nothing.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "expected an object"}), 400
        try:
            shot = self.stores.update_shot(shot_id, body)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        except ShotSaveError as error:
            # The previous details stay in use, on disk and in memory.
            print(error)
            return jsonify({"error": "shot not saved"}), 503
        except ShotReadError as error:
            # Read before anything changed: nothing was saved.
            print(error)
            return jsonify({"error": "shot not read"}), 503
        if shot is None:
            return jsonify({"error": "shot not found"}), 404
        return jsonify(shot)

    @property
    def shot_history(self) -> ShotHistory:
        """The shot log of ``stores``."""
        return self.stores.shot_history

    @property
    def references(self) -> ReferenceShots:
        """The reference shots of ``stores``."""
        return self.stores.references

    @property
    def beans(self) -> BeanBags:
        """The bean bags of ``stores``."""
        return self.stores.beans

    def references_payload(self) -> dict:
        """Reference shot ids by bean, the default, and the live setting.

        Pruned only when the shot log loaded. See
        ``Stores.references_payload``.
        """
        return self.stores.references_payload()

    def _reference_shots(self):
        return jsonify(self.references_payload())

    def _set_reference_shot(self, shot_id):
        """Make a saved shot the reference for its bean, or the default without one.

        A shot still being saved answers 503, as a reference not saved: the
        previous references stay, and a later try can take it.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            kept = self.shot_history.beans_of([shot_id], saved_only=True)
        except ShotPendingError as error:
            print(error)
            return jsonify({"error": "reference not saved"}), 503
        except ShotReadError as error:
            print(error)
            return jsonify({"error": "shot not read"}), 503
        if shot_id not in kept:
            return jsonify({"error": "shot not found"}), 404
        try:
            self.references.set(shot_id, kept[shot_id])
        except ReferenceSaveError as error:
            print(error)
            return jsonify({"error": "reference not saved"}), 503
        return jsonify(self.references_payload())

    def _clear_reference_shot(self, shot_id):
        """Stop comparing against this shot. Not a reference already is fine."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            kept = self.shot_history.beans_of([shot_id])
        except ShotReadError as error:
            print(error)
            return jsonify({"error": "shot not read"}), 503
        if shot_id not in kept:
            return jsonify({"error": "shot not found"}), 404
        try:
            self.references.clear(shot_id)
        except ReferenceSaveError as error:
            print(error)
            return jsonify({"error": "reference not saved"}), 503
        return jsonify(self.references_payload())

    def _update_reference_shots(self):
        """Turn the reference behind the live curve on or off."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "expected an object"}), 400
        extra = set(body) - {"live_overlay"}
        if extra:
            names = ", ".join(sorted(str(name) for name in extra))
            return jsonify({"error": f"unknown fields: {names}"}), 400
        enabled = body.get("live_overlay")
        if not isinstance(enabled, bool):
            return jsonify({"error": "live_overlay must be true or false"}), 400
        try:
            self.references.set_live_overlay(enabled)
        except ReferenceSaveError as error:
            print(error)
            return jsonify({"error": "reference not saved"}), 503
        return jsonify(self.references_payload())

    def beans_payload(self) -> dict:
        """Every bean bag, newest first, with what its shots say about it."""
        return self.stores.beans_payload()

    def active_bean_payload(self) -> dict:
        """The active bag only, and the low-bag threshold, for /api/status."""
        return self.stores.active_bean_payload()

    def _bean_bags(self):
        return jsonify(self.beans_payload())

    def _bean_write(self, change, status: int = 200):
        """Run one write on the bags and answer with all of them.

        Needs the dashboard header. A bad field answers 400 with the
        message and the field's name, an unknown bag 404, and a failed
        save 503 with the previous bags still in use.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "expected an object"}), 400
        try:
            change(body)
        except BagNotFound:
            return jsonify({"error": "bag not found"}), 404
        except BagError as error:
            answer = {"error": str(error)}
            if error.field:
                answer["field"] = error.field
            return jsonify(answer), 400
        except BagSaveError as error:
            print(error)
            return jsonify({"error": "beans not saved"}), 503
        return jsonify(self.beans_payload()), status

    def _add_bean_bag(self):
        """Add a bag. The first one while none is active becomes active."""
        return self._bean_write(self.beans.add, status=201)

    def _edit_bean_bag(self, bag_id):
        """Change a bag's fields, or archive or restore it."""
        return self._bean_write(lambda body: self.beans.edit(bag_id, body))

    def _select_bean_bag(self):
        """``{"id": 3}`` makes bag 3 the active one; ``{"id": null}``, none."""

        def select(body):
            extra = set(body) - {"id"}
            if extra or "id" not in body:
                raise BagError("Send only id: a bag id or null.", "id")
            self.beans.select(body["id"])

        return self._bean_write(select)

    def _bean_settings(self):
        """``{"low_shots": 3}``: warn below 3 shots left. 0 turns it off."""

        def settings(body):
            extra = set(body) - {"low_shots"}
            if extra or "low_shots" not in body:
                raise BagError("Send only low_shots.", "low_shots")
            self.beans.set_low_shots(body["low_shots"])

        return self._bean_write(settings)

    def _visualizer_settings(self):
        """Whether a Visualizer account is saved. Never the account itself."""
        return jsonify(self.visualizer.public())

    def _save_visualizer_settings(self):
        """Save an email and password, or a token, replacing any saved one.

        Only over a link nobody else on the network can read: HTTPS, or a
        client on the Pi itself, which is where an SSH tunnel or a proxy
        running on the Pi arrives from. Plain HTTP from another device is
        refused, so the account is never set up in clear over the Wi-Fi.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        if not _private_connection():
            return jsonify({"error": _PRIVATE_CONNECTION_NEEDED}), 403
        body = request.get_json(silent=True)
        try:
            credentials = credentials_from_body(body)
        except VisualizerInputError as error:
            answer = {"error": str(error)}
            if error.field:
                answer["field"] = error.field
            return jsonify(answer), 400
        try:
            self.visualizer.save(credentials)
        except VisualizerSaveError as error:
            print(error)
            return jsonify({"error": "Couldn't save the account on the Pi."}), 503
        return jsonify(self.visualizer.public())

    def _clear_visualizer_settings(self):
        """Forget the Visualizer account. Nothing saved is fine."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            self.visualizer.clear()
        except VisualizerSaveError as error:
            print(error)
            return jsonify({"error": "Couldn't remove the account from the Pi."}), 503
        return jsonify(self.visualizer.public())

    def _mqtt_settings(self):
        """The MQTT broker's settings, without the password."""
        return jsonify(self.mqtt.public())

    def _save_mqtt_settings(self):
        """Save the MQTT settings, replacing all of any saved ones.

        A password is taken only over a private link, as the Visualizer
        account is. A saved password is never carried over to new settings:
        any device may post without one, and could name its own broker.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        body = request.get_json(silent=True)
        sends_password = isinstance(body, dict) and body.get("password")
        if sends_password and not _private_connection():
            return jsonify({"error": _MQTT_PRIVATE_CONNECTION_NEEDED}), 403
        try:
            config = config_from_body(body)
        except MqttInputError as error:
            answer = {"error": str(error)}
            if error.field:
                answer["field"] = error.field
            return jsonify(answer), 400
        try:
            self.mqtt.save(config)
        except MqttSaveError as error:
            return _mqtt_not_changed(error, "Couldn't save the settings on the Pi.")
        return jsonify(self.mqtt.public())

    def _clear_mqtt_settings(self):
        """Forget the MQTT settings. Nothing saved is fine."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            self.mqtt.clear()
        except MqttSaveError as error:
            return _mqtt_not_changed(error, "Couldn't remove the settings from the Pi.")
        return jsonify(self.mqtt.public())

    def _scale_settings(self):
        """The saved scale, whether it is connected, and the kinds there are."""
        return jsonify(self.scale.public())

    def _save_scale(self):
        """Save ``{"protocol", "address"}`` and connect to that scale."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            self.scale.save(scale_from_body(request.get_json(silent=True)))
        except ScaleInputError as error:
            answer = {"error": str(error)}
            if error.field:
                answer["field"] = error.field
            return jsonify(answer), 400
        except ScaleSaveError as error:
            print(error)
            return jsonify({"error": "Couldn't save the scale on the Pi."}), 503
        return jsonify(self.scale.public())

    def _clear_scale(self):
        """Disconnect and forget the scale. Nothing saved is fine."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            self.scale.clear()
        except ScaleSaveError as error:
            print(error)
            return jsonify({"error": "Couldn't remove the scale from the Pi."}), 503
        return jsonify(self.scale.public())

    def _tare_scale(self):
        """Zero the scale, with the empty cup on it."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            self.scale.tare()
        except ScaleUnavailable as error:
            return jsonify({"error": str(error)}), 409
        return jsonify(self.scale.public())

    def _visualizer_file(self, shot_id):
        """The shot as the file Visualizer reads, to upload by hand.

        Works with or without an account, and for a simulated shot too:
        the file says in its notes that it is one. The dashboard's link
        names the shot's start time too, as the upload does, so it never
        gives a newer shot that took the id.
        """
        shot = self.shot_history.get(shot_id)
        if shot is None:
            return jsonify({"error": "shot not found"}), 404
        seen = request.args.get("started_at")
        if seen is not None and seen != shot.get("started_at"):
            return _visualizer_refusal("shot_changed")
        try:
            body = shot_file_bytes(shot)
        except NoCurve:
            return _visualizer_refusal("no_curve")
        return Response(
            body,
            mimetype="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{shot_filename(shot)}"',
                "Cache-Control": "no-store",
            },
        )

    def _upload_to_visualizer(self, shot_id):
        """Send one saved shot to the Visualizer account.

        Runs on the Flask worker that took the request. The shot is copied
        out of the log first, so no lock the render loop or the machine
        state takes is held while Visualizer answers.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        asked = _upload_request()
        if isinstance(asked, str):
            return jsonify({"error": asked}), 400
        confirmed, seen = asked
        shot = self.shot_history.get(shot_id)
        if shot is None:
            return jsonify({"error": "shot not found"}), 404
        # A shot the page showed may never have reached the disk before a
        # restart, and then a newer shot takes its id. The page sends the
        # start time it showed, so that newer shot is never sent instead.
        if seen is not None and seen != shot.get("started_at"):
            return _visualizer_refusal("shot_changed")
        if shot.get("simulated") is True:
            return _visualizer_refusal("simulated")
        credentials = self.visualizer.credentials()
        if credentials is None:
            return _visualizer_refusal("not_configured")
        try:
            payload = shot_file_bytes(shot)
        except NoCurve:
            return _visualizer_refusal("no_curve")
        # Asked only once the shot could be sent at all.
        if shot.get("volume_suspect") is True and not confirmed:
            return _visualizer_refusal("volume_suspect")
        unsaved = self._unsaved_refusal(shot)
        if unsaved is not None:
            return unsaved
        try:
            result = self.visualizer_client.upload(payload, credentials)
        except UploadError as error:
            # The reason and status only: the message is for the dashboard.
            print(f"Visualizer upload of shot {shot_id} failed: {error.reason}")
            status = 504 if error.reason == "timeout" else 502
            return jsonify({"error": error.message, "reason": error.reason}), status
        print(f"Uploaded shot {shot_id} to Visualizer")
        return jsonify(result.public())

    def _unsaved_refusal(self, shot: dict):
        """The refusal for a shot not yet in the file on the Pi, or None.

        Visualizer keeps what it is sent, so a shot goes only once it is in
        the file: one the Pi then loses in a restart is never left on
        Visualizer alone. A new shot's write is usually done well within a
        second. This waits on the history's writer, never on a lock the
        render loop takes.
        """
        saved = self.shot_history.wait_until_saved(
            shot["id"], self.VISUALIZER_SAVE_WAIT
        )
        if saved == "failed":
            return _visualizer_refusal("save_failed")
        if saved != "saved":
            return _visualizer_refusal("not_saved")
        # A clock step can move the start time while this waited. The file
        # was made from the record before it, so the page reads it afresh.
        again = self.shot_history.get(shot["id"])
        if again is None or again.get("started_at") != shot.get("started_at"):
            return _visualizer_refusal("shot_changed")
        return None

    def _machine_profiles(self):
        """Built-in models plus the saved custom values."""
        return jsonify(
            {"profiles": self.profiles.list_profiles(), "globals": self._globals()}
        )

    def _machine_profile(self):
        """The live profile, any pending switch, and the model prompt."""
        return jsonify(self.profiles.public())

    def _reject_profile(self, detail: str):
        return (
            jsonify({"ok": False, "error": "invalid_profile", "detail": detail}),
            400,
        )

    def _set_machine_profile(self):
        """Switch model. An open shot defers the change until it is saved."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return self._reject_profile("expected an object")
        if "id" not in body:
            return self._reject_profile("id is required")
        extra = set(body) - {"id", "tank_capacity_ml", "pressure_target_bar", "accent"}
        if extra:
            names = ", ".join(sorted(str(name) for name in extra))
            return self._reject_profile(f"unknown fields: {names}")
        updates = {
            key: body[key]
            for key in ("tank_capacity_ml", "pressure_target_bar", "accent")
            if key in body
        }
        try:
            state = self.profiles.select(
                body["id"], updates, defer=self._shot_is_open()
            )
        except ProfileError as error:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": error.code,
                        "detail": error.detail,
                        "active": self.profiles.public(),
                    }
                ),
                400,
            )
        if state.get("status") != "pending":
            self.profiles.apply(self.tank)
        return jsonify(state)

    def _discount_suspect(self, ml: float) -> float:
        """Take a suspect shot's volume off the tank.

        The shot measured its volume from the live pulse count, which can
        be ahead of this tick's tank reading. The tank gets that count
        first, so the discount is not clamped to an older figure.
        """
        total_ml = flow_total_ml(self._flow_sensors)
        if total_ml is None:
            # The flow read failed on this tick, but the classifier measured
            # the closing pull from the meter it kept.
            total_ml = self.classifier.meter_total_ml
        self.maintenance.discount_at_total(ml, total_ml)
        return self.tank.discount_at_total(ml, total_ml)

    def _close_open_pull(self) -> None:
        """Settle an open pull before a refill zeros its tank period.

        Under the feed lock: a render tick cannot open the next pull while
        this one is still being committed to the shot log.
        """
        close = getattr(self.classifier, "close_open_pull", None)
        if close is None:
            return
        with self._feed_lock:
            close()

    def _reset_tank(self):
        """
        Called by the dashboard's Tank filled button after a refill.

        The dashboard sends X-Espresso-Dashboard; a form or image posted by
        some other site a phone happens to be visiting cannot set a custom
        header without a CORS preflight, which this server never grants.
        That keeps a stray page on the network from zeroing the count.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403

        try:
            # Settle an open pull against the water it was drawn from
            # before the refill zeros that period.
            self._close_open_pull()
            self.tank.reset()
        except TankSaveError as error:
            # The dashboard shows "Couldn't save the refill. Try again" for
            # this. reset() undid the refill, so the retry counts it once.
            print(error)
            return jsonify({"error": "refill not saved"}), 503
        return jsonify(self.tank.snapshot())

    def _reset_maintenance(self, kind):
        """The reminder's Done button: count from zero since this care.

        The header check is the one in ``_reset_tank``. A shot that is still
        running is counted after the reset, when it is saved.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        if kind not in MAINTENANCE_KINDS:
            return jsonify({"error": "unknown maintenance"}), 404
        try:
            self.maintenance.reset(kind)
        except MaintenanceSaveError as error:
            print(error)
            return jsonify({"error": "reset not saved"}), 503
        return jsonify({"maintenance": self.maintenance.snapshot() or {}})

    def _confirm_machine_refill(self):
        """The user filled the tank. Zero used water and clear the flag.

        Shot history is not touched. A shot taken before this call is
        already saved and already counted in used water.
        """
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        try:
            self._close_open_pull()
            self.tank.reset()
        except TankSaveError as error:
            # Keep the refill flag set so the user can confirm again;
            # reset() undid the refill, so that counts it once.
            print(error)
            return jsonify({"error": "refill not saved"}), 503
        state = self.profiles.clear_refill()
        self.profiles.apply(self.tank)
        return jsonify(state)

    def _dismiss_machine_prompt(self):
        """Clear the one-time pick-your-model prompt. It stays cleared."""
        if request.headers.get("X-Espresso-Dashboard") != "1":
            return jsonify({"error": "missing dashboard header"}), 403
        return jsonify(self.profiles.dismiss_prompt())

    def _shot_is_open(self) -> bool:
        if self.shot_history is not None:
            if self.shot_history.current_payload().get("active"):
                return True
        return bool(getattr(self.classifier, "shot_is_open", False))

    def _on_shot_closed(self, saved: bool) -> None:
        """Count a saved shot, and apply a deferred switch once the pull closes.

        ``saved`` is true when the pull was committed to the shot log. A
        discarded pull is not saved; the switch still applies then, because
        there is no save left to wait for.
        """
        if saved:
            self.maintenance.add_shot()
        if not self.profiles.has_pending():
            return
        # Both outcomes close the pull.
        self.profiles.activate_pending()
        self.profiles.apply(self.tank)

    def update(self, sensors: list, health: Optional[dict] = None) -> None:
        """
        Copy the current sensor readings into the snapshot served over HTTP.

        Called once per render-loop tick, right after the sensors were read.
        Also feeds the state classifier and the tank counter, so both advance
        at the sampling rate rather than only when someone opens the page.

        ``health`` maps a sensor name to ``ok``, ``last_error`` and
        ``last_ok_age_s``. A failed read is passed to the classifier as None
        instead of the previous sample.
        """
        now = monotonic()
        with self._feed_lock:
            # Read under the lock: a refill closing a suspect pull feeds the
            # live meter total, and an older one after it would look like a
            # meter that started over.
            readings = collect_sensor_readings(sensors, health)
            # The tank first: a shot the classifier closes as suspect is
            # discounted from usage that already includes its water.
            if readings["tank_ml"] is not None:
                self.tank.update(readings["tank_ml"])
                self.maintenance.update(readings["tank_ml"])
                self._flow_sensors = [
                    sensor
                    for sensor in sensors
                    if isinstance(sensor, WaterFlowAnalogSensor)
                ]
            else:
                self._flow_sensors = []
            self.classifier.update(
                readings["head_bar"],
                readings["boiler_bar"],
                readings["flow_mls"],
                readings["total_ml"],
                flow_sensor=readings["flow_sensor"],
            )
        for name, liters in readings["flow_points"]:
            self._record_flow(name, now, liters)

        with self._lock:
            self._snapshot = {
                "pressure": readings["pressure"],
                "flow": readings["flow"],
                "other": readings["other"],
                "uptime": round(now - self._started_at, 1),
            }

    def _record_flow(self, name: str, now: float, liters: float) -> None:
        """Append a cumulative-volume sample and drop samples older than the window."""
        with self._lock:
            history = self._flow_history.setdefault(name, [])
            history.append((now, liters))
            cutoff = now - (self.window_seconds + self.HISTORY_SLACK_SECONDS)
            # Samples are appended in time order, so trimming from the front
            # is enough; find the first index still inside the window.
            keep_from = 0
            for index, (sample_time, _) in enumerate(history):
                if sample_time >= cutoff:
                    keep_from = index
                    break
            if keep_from > 0:
                del history[:keep_from]

    def _globals(self) -> dict:
        """The shot settings every machine shares, with this server's targets."""
        return {**global_settings(), **target_settings(self.shot_targets)}

    def status_payload(self) -> dict:
        """Build the JSON payload for /api/status, including the flow chart buckets."""
        now = monotonic()
        with self._lock:
            snapshot = {
                "pressure": list(self._snapshot["pressure"]),
                "other": list(self._snapshot["other"]),
                "uptime": self._snapshot["uptime"],
            }
            flow_entries = [dict(entry) for entry in self._snapshot["flow"]]
            histories = {
                name: list(samples) for name, samples in self._flow_history.items()
            }

        for entry in flow_entries:
            samples = histories.get(entry["name"], [])
            recent_ml, buckets = self._window_stats(samples, now)
            entry["window_seconds"] = self.window_seconds
            entry["recent_ml"] = recent_ml
            entry["chart"] = buckets

        snapshot["flow"] = flow_entries
        snapshot["window_seconds"] = self.window_seconds
        # Read these live rather than from the cached snapshot: the state's
        # elapsed time keeps counting between render ticks, and a tank reset
        # must show up in the very next response.
        snapshot["machine"], on_seconds = self.classifier.snapshot_with_on_seconds()
        shot_spans = self.classifier.shot_spans()
        for entry in flow_entries:
            entry["chart_shot_ml"] = self._shot_buckets(
                histories.get(entry["name"], []), shot_spans, now
            )
        heat_soak = heat_soak_block(self.heat_soak_minutes, on_seconds)
        if heat_soak is not None:
            snapshot["heat_soak"] = heat_soak
        snapshot["tank"] = mark_unreliable_volume(
            self.tank.snapshot(), snapshot["machine"].get("today")
        )
        maintenance = self.maintenance.snapshot()
        if maintenance is not None:
            snapshot["maintenance"] = maintenance
        snapshot["machine_profile"] = self.profiles.public()
        snapshot["globals"] = self._globals()
        if self.expected_sensors:
            snapshot["expected_sensors"] = list(self.expected_sensors)
        # In memory, same as the machine and tank blocks. The curves are
        # not included; a tap on the dashboard fetches those by id.
        snapshot["shots"] = self.shot_history.status_summary(limit=self.RECENT_SHOTS)
        # Small: a shot id per bean. Carried on every poll so a reference
        # set on one phone shows on the kitchen tablet without a reload.
        snapshot["shots"]["references"] = self.references_payload()
        # The active bag only: the whole list stays on GET /api/beans so a
        # long run of archived bags does not grow the one-second poll.
        snapshot["beans"] = self.active_bean_payload()
        # Only while a shot runs, and only with a scale saved.
        if snapshot["machine"].get("shot") is not None:
            scale = self.scale.live()
            if scale is not None:
                snapshot["scale"] = scale
        return snapshot

    def _window_stats(
        self, samples: list[tuple[float, float]], now: float
    ) -> tuple[float, list[float]]:
        """
        Compute millilitres delivered in the window and per-bucket millilitres.

        Returns (recent_ml, buckets) where buckets is oldest-first and has
        CHART_BUCKETS entries, so the client can render a fixed-width chart.
        """
        buckets = [0.0] * self.CHART_BUCKETS
        if not samples:
            return 0.0, buckets

        bucket_seconds = self.window_seconds / self.CHART_BUCKETS
        window_start = now - self.window_seconds

        # Cumulative volume at each bucket edge (CHART_BUCKETS + 1 edges).
        edges = [
            window_start + i * bucket_seconds for i in range(self.CHART_BUCKETS + 1)
        ]
        cumulative_at_edge = []
        index = 0
        last_value = samples[0][1]
        for edge in edges:
            while index < len(samples) and samples[index][0] <= edge:
                last_value = samples[index][1]
                index += 1
            cumulative_at_edge.append(last_value)

        for i in range(self.CHART_BUCKETS):
            delta = cumulative_at_edge[i + 1] - cumulative_at_edge[i]
            buckets[i] = round(max(delta, 0.0) * 1000, 2)

        recent_ml = round(
            max(cumulative_at_edge[-1] - cumulative_at_edge[0], 0.0) * 1000, 1
        )
        return recent_ml, buckets

    def _shot_buckets(
        self,
        samples: list[tuple[float, float]],
        spans: list[tuple[float, float]],
        now: float,
    ) -> list[float]:
        """
        Of each chart bucket's millilitres, how many a shot used.

        The rest is a flush, a rinse or other water. ``spans`` are the shots'
        monotonic (start, end), which never overlap.
        """
        shot_ml = [0.0] * self.CHART_BUCKETS
        if not samples or not spans:
            return shot_ml

        times = [sample[0] for sample in samples]

        def volume_at(moment: float) -> float:
            # The last sample up to then, as at the bucket edges.
            return samples[max(bisect_right(times, moment) - 1, 0)][1]

        bucket_seconds = self.window_seconds / self.CHART_BUCKETS
        window_start = now - self.window_seconds
        for i in range(self.CHART_BUCKETS):
            opened = window_start + i * bucket_seconds
            closed = window_start + (i + 1) * bucket_seconds
            liters = sum(
                max(volume_at(min(end, closed)) - volume_at(max(start, opened)), 0.0)
                for start, end in spans
                if start < closed and end > opened
            )
            shot_ml[i] = round(liters * 1000, 2)
        return shot_ml

    @property
    def listener_ended(self) -> bool:
        """True once a started HTTP server is gone, as when its port is taken."""
        return self._thread is not None and not self._thread.is_alive()

    def start(self) -> None:
        """Start the HTTP server on a background daemon thread."""
        if self._thread is not None:
            return

        def _serve():
            # use_reloader=False: the reloader forks and would re-run main.py.
            self.app.run(
                host=self.host,
                port=self.port,
                threaded=True,
                use_reloader=False,
                debug=False,
            )

        self._thread = threading.Thread(target=_serve, daemon=True)
        self._thread.start()
        print(f"Status web server listening on http://{self.host}:{self.port}")


def _climate_number(value):
    """One decimal, or None when the sensor has no reading."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return round(number, 1)


def _climate_fields(sensor, ok: bool) -> dict:
    """Temperature and humidity for a DHT-style sensor, in °C and percent.

    A sensor with a temperature and no humidity, such as one on the boiler,
    has only that key. One that measures neither has no keys. A failed read
    keeps the keys and publishes null, so the page does not invent a number
    from the last good sample.
    """
    has_temp = hasattr(sensor, "temperature") or hasattr(sensor, "_temperature")
    has_humidity = hasattr(sensor, "humidity") or hasattr(sensor, "_humidity")
    if not has_temp:
        return {}
    if not ok:
        keys = ("temperature_c", "humidity_pct") if has_humidity else ("temperature_c",)
        return dict.fromkeys(keys)

    temperature = getattr(sensor, "temperature", None)
    humidity = getattr(sensor, "humidity", None)
    if callable(temperature):
        temperature = temperature()
    if callable(humidity):
        humidity = humidity()
    if getattr(sensor, "temperature_unit", "°C") == "°F" and temperature is not None:
        temperature = (float(temperature) - 32.0) * 5.0 / 9.0
    fields = {"temperature_c": _climate_number(temperature)}
    if has_humidity:
        fields["humidity_pct"] = _climate_number(humidity)
    return fields


def sensor_text(sensor, ok: bool) -> str:
    """Line for the display and the dashboard.

    A failed ADC read becomes ``name: fault`` so the previous number is not
    shown. A DHT sample that the sensor itself has expired already says
    stale or no data, and that text is the one to show.
    """
    if ok:
        return str(sensor.message)
    sample_problem = getattr(sensor, "sample_problem", None)
    if sample_problem is not None and sample_problem() is not None:
        return str(sensor.message)
    name = getattr(sensor, "name", "sensor")
    if name == "Environment":
        name = "Room"
    return f"{name}: fault"


def _reading_ok(health: Optional[dict], name: str) -> bool:
    if not health or name not in health:
        return True
    return bool(health[name].get("ok", True))


def _health_fields(health: Optional[dict], name: str) -> dict:
    """Health block for /api/status. Missing info means no fault yet."""
    if not health or name not in health:
        return {"ok": True, "last_error": None, "last_ok_age_s": None}
    record = health[name]
    return {
        "ok": bool(record.get("ok", True)),
        "last_error": record.get("last_error"),
        "last_ok_age_s": record.get("last_ok_age_s"),
    }


def _rounded_hz(sample_hz: Optional[float]):
    """One decimal, or None before the sensor has measured a rate."""
    if sample_hz is None:
        return None
    return round(sample_hz, 1)


def is_boiler(name: str) -> bool:
    """True for the pressure sensor that reads the boiler, by its name."""
    return "boiler" in name.lower() or "steam" in name.lower()


def collect_sensor_readings(sensors, health) -> dict:
    """Turn one render tick into classifier and tank inputs.

    Shared by the status server and a headless ``BaristaOS`` so
    ``WEB_ENABLE=false`` still tracks state, the tank and shot history.
    """
    pressure = []
    flow = []
    other = []
    head_bar = None
    boiler_bar = None
    total_ml = 0.0
    flow_rate_mls = 0.0
    saw_flow = False
    saw_flow_ok = False
    flow_sensor = None
    flow_points = []

    for sensor in sensors:
        name = getattr(sensor, "name", "sensor")
        ok = _reading_ok(health, name)
        health_fields = _health_fields(health, name)
        if isinstance(sensor, PressureAnalogSensor):
            bar = sensor.bar if ok else None
            pressure.append(
                {
                    "name": name,
                    "bar": None if bar is None else round(bar, 2),
                    "max_bar": round(sensor.max_pressure_mpa * 10, 1),
                    "health": health_fields,
                }
            )
            if not ok:
                if is_boiler(name):
                    boiler_bar = None
                continue
            if is_boiler(name):
                boiler_bar = bar
            elif head_bar is None:
                head_bar = bar
        elif isinstance(sensor, WaterFlowAnalogSensor):
            saw_flow = True
            if not ok:
                flow.append(
                    {
                        "name": name,
                        "total_ml": None,
                        "flow_rate_lpm": None,
                        "flow_rate_mls": None,
                        "sample_hz": _rounded_hz(sensor.sample_hz),
                        "health": health_fields,
                    }
                )
                continue
            saw_flow_ok = True
            if flow_sensor is None:
                flow_sensor = sensor
            liters = sensor.liter
            flow_points.append((name, liters))
            sensor_ml = liters * 1000
            sensor_mls = sensor.flow_rate * 1000 / 60
            total_ml += sensor_ml
            flow_rate_mls += sensor_mls
            flow.append(
                {
                    "name": name,
                    "total_ml": round(sensor_ml, 1),
                    "flow_rate_lpm": round(sensor.flow_rate, 3),
                    "flow_rate_mls": round(sensor_mls, 1),
                    "sample_hz": _rounded_hz(sensor.sample_hz),
                    "health": health_fields,
                }
            )
        else:
            entry = {
                "name": name,
                "message": sensor_text(sensor, ok),
                "health": health_fields,
            }
            entry.update(_climate_fields(sensor, ok))
            other.append(entry)

    # A failed flow sensor must not report a lifetime total of 0: the
    # tank would treat that as a reset and the next good sample as a
    # full tank of new water.
    flow_failed = saw_flow and not saw_flow_ok
    if flow_failed:
        classifier_flow = None
        classifier_total = None
        flow_sensor = None
        tank_ml = None
    else:
        classifier_flow = flow_rate_mls
        classifier_total = total_ml
        tank_ml = total_ml

    return {
        "pressure": pressure,
        "flow": flow,
        "other": other,
        "head_bar": head_bar,
        "boiler_bar": boiler_bar,
        "flow_mls": classifier_flow,
        "total_ml": classifier_total,
        "tank_ml": tank_ml,
        "flow_sensor": flow_sensor,
        "flow_failed": flow_failed,
        "flow_points": flow_points,
    }


# Refusals before anything is sent to Visualizer: (status, message).
_VISUALIZER_REFUSALS = {
    "not_configured": (
        409,
        "Visualizer isn't set up. Add your account in Settings, or download "
        "the file and upload it on visualizer.coffee.",
    ),
    "simulated": (
        409,
        "This is a simulated shot, so it stays off Visualizer. The file is "
        "still there to download.",
    ),
    "volume_suspect": (
        409,
        "This shot's volume isn't plausible for an espresso, so its flow line "
        "may be wrong. Confirm to upload it anyway.",
    ),
    "no_curve": (
        409,
        f"This shot has fewer than {MIN_POINTS} points with both head pressure "
        "and flow, so Visualizer has nothing to show.",
    ),
    "shot_changed": (
        409,
        "This shot changed on the machine since the page showed it. Open it "
        "again from the list, then share it.",
    ),
    "not_saved": (
        409,
        "This shot is still being saved on the machine, so it isn't on "
        "Visualizer yet. Try again in a moment.",
    ),
    "save_failed": (
        409,
        "The machine couldn't save this shot to its storage, so it stays off "
        "Visualizer for now. Saving the next shot or a note tries again. The "
        "file is still there to download.",
    ),
}


def _shot_not_read(error: ShotReadError) -> tuple[Response, int]:
    """Any route: a stored shot that could not be read is answered 503.

    Not "not found", and nothing was changed or sent on its account.
    """
    print(error)
    return jsonify({"error": "shot not read"}), 503


def _upload_request():
    """(confirm_suspect, started_at) from an upload's body, or what is wrong."""
    body = request.get_json(silent=True) if request.get_data() else {}
    if not isinstance(body, dict):
        return "expected an object"
    extra = set(body) - {"confirm_suspect", "started_at"}
    if extra:
        return "unknown fields: " + ", ".join(sorted(str(name) for name in extra))
    confirmed = body.get("confirm_suspect", False)
    if not isinstance(confirmed, bool):
        return "confirm_suspect must be true or false"
    seen = body.get("started_at")
    if seen is not None and not isinstance(seen, str):
        return "started_at must be a string"
    return confirmed, seen


def _visualizer_refusal(reason: str):
    status, message = _VISUALIZER_REFUSALS[reason]
    return jsonify({"error": message, "reason": reason}), status


_PRIVATE_CONNECTION_NEEDED = (
    "To keep your password off the Wi-Fi, the Pi takes a Visualizer account "
    "only over HTTPS or from the Pi itself, such as through an SSH tunnel. "
    "Nothing was saved."
)

_MQTT_PRIVATE_CONNECTION_NEEDED = (
    "To keep the password off the Wi-Fi, the Pi takes an MQTT password only "
    "over HTTPS or from the Pi itself, such as through an SSH tunnel. "
    "Nothing was saved."
)


def _mqtt_not_changed(error: MqttSaveError, message: str):
    """409 for a file left alone because it can't be read, 503 otherwise."""
    print(error)
    if isinstance(error, MqttUnreadableError):
        return jsonify({"error": f"{error} Fix or remove the file on the Pi."}), 409
    return jsonify({"error": message}), 503


_FORWARDED_PROTO = re.compile(r"proto\s*=\s*\"?([^;,\"\s]*)", re.IGNORECASE)


def _private_connection() -> bool:
    """Whether nobody on the network can read this request on its way here.

    True over HTTPS, or for a client on the Pi itself: loopback never
    leaves the Pi, and an SSH tunnel or a proxy on the Pi arrives from it.
    A proxy can still have taken the request in clear, so a forwarding
    header saying so refuses it. A header is trusted only to refuse: one a
    client sets for itself can't open the way.
    """
    schemes = [
        part.strip().lower()
        for value in request.headers.getlist("X-Forwarded-Proto")
        for part in value.split(",")
    ]
    for value in request.headers.getlist("Forwarded"):
        schemes.extend(scheme.lower() for scheme in _FORWARDED_PROTO.findall(value))
    if any(scheme != "https" for scheme in schemes):
        return False
    if request.is_secure:
        return True
    try:
        address = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def _parse_limit(raw: Optional[str]):
    """A non-negative int, None when the query omits it, or False when invalid.

    Used for ``limit`` and ``offset`` alike.
    """
    if raw is None:
        return None
    try:
        limit = int(raw)
    except ValueError:
        return False
    if limit < 0:
        return False
    return limit


def _parse_after(raw: Optional[str]) -> Optional[float]:
    """A finite float, or None when the query omits it.

    Raises ValueError when the query is present but not a finite number.
    """
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError("invalid after") from error
    if not math.isfinite(value):
        raise ValueError("invalid after")
    return value
