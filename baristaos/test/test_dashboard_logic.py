"""Pure dashboard rules shared with the page (baristaos/web/static)."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

LOGIC = Path(__file__).resolve().parents[1] / "web" / "static" / "dashboard_logic.js"


def run_node(script):
    """Run `script` in node; return the JSON it prints."""
    result = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def call(expression):
    """Evaluate `expression` against the real dashboard logic module."""
    script = (
        "const logic = require(%s);\n" % json.dumps(str(LOGIC))
        + "const value = (%s);\n" % expression
        + "process.stdout.write(JSON.stringify(value));\n"
    )
    return run_node(script)


class TestConnectionCopy:
    def test_pill_stays_connecting_until_a_reading_exists(self):
        assert call("logic.pillText(false, null)") == "Connecting…"
        assert call("logic.pillText(false, null)") != "Live"

    def test_pill_is_live_only_while_connected(self):
        assert call("logic.pillText(true, 1000)") == "Live"

    def test_pill_is_offline_after_a_reading_was_lost(self):
        assert call("logic.pillText(false, 1000)") == "offline"

    def test_footer_never_invents_a_last_seen_time(self):
        assert call("logic.footerText(false, null, 5000)") == "never connected"

    def test_footer_counts_from_the_reading_not_from_page_load(self):
        # 12.4 s after the reading, rounded.
        assert call("logic.footerText(false, 1000, 13400)") == "Last seen 12 s ago"

    def test_footer_does_not_claim_last_seen_while_connected(self):
        assert call("logic.footerText(true, 1000, 9000)") is None

    def test_a_missing_reading_is_a_gap_not_a_number(self):
        assert call("logic.formatReading(null, 1)") == "—"
        assert call("logic.formatReading(9.14, 1)") == "9.1"
        assert call('logic.readingFaulted({bar: null, health: {ok: false}}, "bar")')
        assert (
            call('logic.readingFaulted({bar: 9.1, health: {ok: true}}, "bar")') is False
        )

    def test_sensor_cards_hide_until_a_payload_names_them(self):
        assert call("logic.sensorCardVisible(false, true)") is False
        assert call("logic.sensorCardVisible(true, false)") is False
        assert call("logic.sensorCardVisible(true, true)") is True


class TestHeatSoakLine:
    def test_minutes_left_round_up_and_count_down(self):
        for left, minutes in ((1500, 25), (1440.1, 25), (1440, 24), (61, 2), (0.1, 1)):
            soak = json.dumps({"remaining_seconds": left, "ready": False})
            assert (
                call(f"logic.heatSoakLine({soak})")
                == f"Warming up ({minutes} min left)"
            )

    def test_the_target_reads_heat_soaked(self):
        assert (
            call("logic.heatSoakLine({remaining_seconds: 0, ready: true})")
            == "Heat-soaked"
        )

    def test_no_block_hides_the_line(self):
        assert call("logic.heatSoakLine(undefined)") == ""
        assert call("logic.heatSoakLine({ready: false})") == ""

    def test_the_page_paints_it_and_glance_mode_keeps_it(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        assert "paintHeatSoak(data.heat_soak);" in page
        assert 'id="soak-line" hidden' in page
        # Only the hidden attribute may show or hide it, in any mode.
        rules = re.findall(
            r"([^{}]*soak-line[^{}]*)\{([^}]*)\}", page.split("</style>")[0]
        )
        assert rules
        for selector, body in rules:
            assert "glance" not in selector
            assert not re.search(r"\bdisplay\s*:", body)

    def test_going_offline_hides_it(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        offline = page.split("function paintOfflineChrome()")[1].split("\nfunction ")[0]
        assert "getElementById('soak-line').hidden = true;" in offline


class TestDialInHint:
    def hint(self, seconds, ml, target="null", window="25, 30", extra=""):
        shot = "{seconds: %s, ml: %s%s}" % (seconds, ml, extra)
        return call(f"logic.dialInHint({shot}, {window}, {target})")

    def test_time_alone_decides_without_a_volume_target(self):
        assert self.hint(18, 36) == "Ran fast, try a finer grind"
        assert self.hint(24.9, 5) == "Ran fast, try a finer grind"
        assert self.hint(25, 5) == "On target"
        assert self.hint(30, 90) == "On target"
        assert self.hint(30.1, 36) == "Ran long, try a coarser grind"

    def test_the_configured_window_is_used(self):
        assert self.hint(32, 36, window="31, 36") == "On target"
        assert self.hint(27, 36, window="31, 36") == "Ran fast, try a finer grind"

    def test_a_volume_target_joins_in(self):
        assert self.hint(27, 32.4, 36) == "On target"
        assert self.hint(27, 39.6, 36) == "On target"
        assert self.hint(27, 25, 36) == (
            "Good time, low volume, try a coarser grind · 25 ml, target 36 ml"
        )
        assert self.hint(27, 50.5, 36) == (
            "Good time, high volume, try a finer grind · 50.5 ml, target 36 ml"
        )
        assert self.hint(18, 50, 36) == (
            "Ran fast, try a finer grind · 50 ml, target 36 ml"
        )
        assert self.hint(40, 36, 36) == "Ran long, try a coarser grind"

    def test_no_hint_without_a_shot_to_judge(self):
        assert call("logic.dialInHint(undefined, 25, 30, null)") == ""
        assert call("logic.dialInHint({ml: 36}, 25, 30, null)") == ""
        assert self.hint(18, 700, extra=", volume_suspect: true") == ""
        # No volume to compare: the time still counts.
        assert self.hint(27, "null", 36) == "On target"

    def test_the_globals_carry_the_targets(self):
        got = call(
            "logic.shotGlobals({shot_time_low_s: 28, shot_time_high_s: 35,"
            " shot_target_ml: 40, ml_per_cup: 36})"
        )
        assert (got["low"], got["high"], got["targetMl"]) == (28, 35, 40)
        assert got["aim"] == "Aiming for 28 to 35 s"
        default = call("logic.shotGlobals(null)")
        assert (default["low"], default["high"]) == (25, 30)
        assert default["targetMl"] is None

    def test_the_page_uses_the_targets_everywhere(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        assert 'id="dial-in-hint" hidden' in page
        assert "SHOT_WINDOW" not in page
        assert "getElementById('shot-aim').textContent = shotGlobals.aim;" in page

    def test_a_new_window_repaints_the_tiles_and_the_history(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        setter = page[page.index("function setShotGlobals(globals)") :]
        setter = setter[: setter.index("\n}\n") + 3]
        script = (
            "let shotGlobals, pullsSig, historySig;"
            "const readShotGlobals = sent => sent;\n"
            + setter
            + "const after = next => {"
            " shotGlobals = {low: 25, high: 30};"
            " pullsSig = 'tiles'; historySig = 'rows';"
            " setShotGlobals(next);"
            " return [pullsSig, historySig, shotGlobals.low, shotGlobals.high]; };"
            "process.stdout.write(JSON.stringify(["
            "after({low: 24, high: 30}), after({low: 25, high: 31}),"
            " after({low: 25, high: 30}), after(null)]));"
        )
        low, high, same, missing = run_node(script)
        assert low == ["", "", 24, 30]
        assert high == ["", "", 25, 31]
        assert same == missing == ["tiles", "rows", 25, 30]

    def test_a_poll_cannot_step_over_a_narrow_window_without_the_cue(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        source = page[page.index("function inCueWindow(seconds)") :]
        source = source[: source.index("\n}\n") + 3]
        script = (
            "let shotGlobals = {low: 27, high: 28};\n"
            + source
            + "const narrow = [26.9, 28.1, 29.1].map(inCueWindow);"
            "shotGlobals = {low: 25, high: 30};"
            "process.stdout.write(JSON.stringify("
            "[narrow, [24.9, 25, 30, 30.1].map(inCueWindow)]));"
        )
        assert run_node(script) == [
            [False, True, False],
            [False, True, True, False],
        ]
        assert "inCueWindow(machine.shot.seconds)," in page

    def test_an_older_cached_script_still_gets_the_configured_window(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        reader = page[page.index("function readShotGlobals(globals)") :]
        reader = reader[: reader.index("\n}\n") + 3]
        script = (
            "const DashboardLogic = {shotGlobals: () => ({aim: 'old text'})};\n"
            + reader
            + "process.stdout.write(JSON.stringify([readShotGlobals("
            "{shot_time_low_s: 28, shot_time_high_s: 35}), readShotGlobals(null)]));"
        )
        sent, unset = run_node(script)
        assert (sent["low"], sent["high"], sent["targetMl"]) == (28, 35, None)
        assert (unset["low"], unset["high"]) == (25, 30)


class TestMaintenanceReminder:
    NOW = "new Date(2026, 11, 25).getTime()"

    def _view(self, kind, **care):
        care = {
            "shots": 101,
            "ml": 5120.4,
            "limit_shots": 100,
            "limit_ml": None,
            "last_reset": "2026-10-02T09:14:00-04:00",
            "due": True,
            **care,
        }
        return call(f'logic.careReminder("{kind}", {json.dumps(care)}, {self.NOW})')

    def test_names_the_care_and_what_was_used(self):
        # Written the way the machine running the test writes dates.
        day = call(
            "new Date(2026, 9, 2)"
            ".toLocaleDateString([], {month: 'short', day: 'numeric'})"
        )
        assert self._view("backflush") == {
            "title": "Time to backflush",
            "detail": f"101 shots since the last backflush, {day}",
        }
        assert self._view("descale", limit_shots=None, limit_ml=5000)["detail"] == (
            f"5.1 L since the last descale, {day}"
        )
        both = self._view("descale", shots=1, limit_ml=5000, last_reset=None)
        assert both["title"] == "Time to descale"
        assert both["detail"] == "1 shot and 5.1 L since the count started"

    def test_nothing_until_it_is_due(self):
        assert self._view("backflush", due=False) is None
        assert call('logic.careReminder("backflush", undefined, 0)') is None

    def test_done_asks_for_a_second_tap(self):
        assert call('logic.careButton("descale", false)') == {
            "text": "Done",
            "name": "Done, descale",
        }
        assert call('logic.careButton("descale", true)') == {
            "text": "Tap to confirm",
            "name": "Tap to confirm, descale",
        }

    # What renderCare uses of the page. A kind with a block is due.
    PAGE = (
        "let memoryClock = 0; const nextRead = () => ++memoryClock;"
        "const CARE_KINDS = ['backflush', 'descale'];"
        "const careAt = { backflush: 0, descale: 0 }, rows = {}, shownCare = {};"
        "const document = { getElementById: id => rows[id] ||= { hidden: true } };"
        "const DashboardLogic = { careReminder: (kind, care) => care || null };"
        "const armCare = () => {}, setText = () => {};"
        "const BOTH = { backflush: {}, descale: {} };"
        "const shown = () => ['backflush', 'descale', 'card'].filter("
        " id => !rows['care-' + id].hidden);"
        "function renderCare"
    )

    def test_a_poll_sent_before_done_answered_is_ignored(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        source = page.split("\nfunction renderCare")[1].split("\n}\n")[0] + "\n}"
        script = (
            self.PAGE + source + "\n"
            "const poll = ++memoryClock; renderCare({});"
            "renderCare(BOTH, poll); const old = shown();"
            "renderCare(BOTH, ++memoryClock);"
            "process.stdout.write(JSON.stringify([old, shown()]));"
        )
        assert run_node(script) == [[], ["backflush", "descale", "card"]]

    def test_an_older_reset_answer_leaves_the_other_reminder_alone(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        source = page.split("\nfunction renderCare")[1].split("\n}\n")[0] + "\n}"
        script = (
            self.PAGE + source + "\n"
            "renderCare(BOTH);"
            # Backflush was reset first, and its answer comes in last.
            "renderCare({}, undefined, ['descale']); const one = shown();"
            "renderCare({ descale: {} }, undefined, ['backflush']);"
            "process.stdout.write(JSON.stringify([one, shown()]));"
        )
        assert run_node(script) == [["backflush", "card"], []]
        assert "maintenance, undefined, [kind])" in page

    def test_a_second_done_waits_for_the_first_answer(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        source = page.split("async function finishCare")[1].split("\nCARE_KINDS")[0]
        script = (
            "const carePending = new Set(), connected = true, sent = [];"
            "let armed = false, answer;"
            "const navigator = {}, showToast = () => {}, renderCare = () => {};"
            "const DashboardLogic = { tankPostAllowed: () => true,"
            " careFailureToast() {} };"
            "const careDone = () => ({ classList: { contains: () => armed } });"
            "const armCare = (kind, on) => { armed = on; };"
            "const fetch = url => { sent.push(url);"
            " return new Promise(done => { answer = done; }); };"
            "async function finishCare" + source + "\n"
            "const tap = () => finishCare('descale');"
            "(async () => {"
            " tap(); const first = tap(); tap(); tap(); const during = sent.length;"
            " answer({ ok: false, status: 503 }); await first;"
            " tap(); tap();"
            " process.stdout.write(JSON.stringify([during, sent.length]));"
            "})();"
        )
        assert run_node(script) == [1, 2]

    def test_the_failure_toast_blames_the_right_thing(self):
        assert "Wi-Fi" in call("logic.careFailureToast(null)")
        assert "Wi-Fi" not in call("logic.careFailureToast(503)")


class TestAlertBanners:
    NOW = 1_800_000_000_000
    HOT = {"state": "overpressure"}
    LOW = {"low": True, "empty": False, "shots_left": 6}
    EMPTY = {"low": True, "empty": True, "shots_left": 0}
    DUE = {
        kind: {"shots": 101, "ml": 0, "limit_shots": 100, "due": True}
        for kind in ("backflush", "descale")
    }

    def _banners(self, **view):
        view = {"live": True, "now": self.NOW, **view}
        return call("logic.alertBanners(%s)" % json.dumps(view))

    def _ids(self, **view):
        return [banner["id"] for banner in self._banners(**view)]

    def _page(self):
        return (LOGIC.parent / "index.html").read_text(encoding="utf-8")

    def test_the_most_severe_two_are_shown(self):
        everything = {"machine": self.HOT, "tank": self.EMPTY, "maintenance": self.DUE}
        assert self._ids(**everything) == ["overpressure", "tank-empty"]
        assert self._ids(tank=self.LOW, maintenance=self.DUE) == [
            "tank-low",
            "care-backflush",
        ]
        assert self._ids(maintenance=self.DUE) == ["care-backflush", "care-descale"]

    def test_nothing_to_say_is_no_banner(self):
        assert self._ids() == []
        fine = {"low": False, "empty": False, "shots_left": 40}
        unset = {"low": None, "empty": None, "shots_left": None}
        idle = {"backflush": {"due": False}}
        assert self._ids(machine={"state": "ready"}, tank=fine, maintenance=idle) == []
        assert self._ids(tank=unset) == []

    def test_tank_low_follows_the_flag_not_the_percentage(self):
        assert self._ids(tank={"low": False, "percent": 1, "shots_left": 1}) == []
        banner = self._banners(tank={"low": True, "percent": 90, "shots_left": 6})[0]
        assert (banner["id"], banner["detail"]) == ("tank-low", "About 6 shots left")

    def test_under_one_shot_reads_empty_like_the_tank_card(self):
        tank = {"low": True, "empty": False, "shots_left": 0}
        assert self._ids(tank=tank) == ["tank-empty"]
        # After a machine switch the shots are not known.
        tank["shots_left"] = None
        assert self._banners(tank=tank)[0]["detail"] == "Time to refill"

    def test_overpressure_has_words_and_cannot_be_snoozed(self):
        ids = ("overpressure", "tank-empty")
        snoozed = {name: {"until": self.NOW + 1000} for name in ids}
        high, empty = self._banners(machine=self.HOT, tank=self.EMPTY, snoozed=snoozed)
        assert high["critical"] is True
        assert high["title"] == "Pressure high"
        assert high["icon"] == "warning"
        assert (high["action"], high["snooze"]) == (None, False)
        assert (empty["critical"], empty["snooze"]) == (False, False)
        stale = self._banners(machine=self.HOT, live=False)[0]
        assert stale["title"] == "Pressure was high"

    def test_a_snoozed_banner_gives_its_place_to_the_next(self):
        view = {"tank": self.LOW, "maintenance": self.DUE}
        snoozed = {"tank-low": {"until": self.NOW + 1000}}
        assert self._ids(snoozed=snoozed, **view) == ["care-backflush", "care-descale"]
        over = {"tank-low": {"until": self.NOW}}
        assert self._ids(snoozed=over, **view)[0] == "tank-low"

    def test_stored_snoozes_are_read_with_care(self):
        end = self.NOW + 1000

        def read(text):
            return call("logic.readSnoozes(%s, %d)" % (json.dumps(text), self.NOW))

        entry = {"until": end, "cycle": 3}
        assert read(json.dumps({"tank-low": entry})) == {"tank-low": entry}
        # Over, not a time, or further off than a snooze lasts.
        far = self.NOW + 9 * 60 * 60 * 1000
        for value in (self.NOW, "soon", None, far):
            assert read(json.dumps({"tank-low": {"until": value}})) == {}
        assert read(json.dumps({"overpressure": entry})) == {}
        for text in ("", "null", "[]", "7", "{"):
            assert read(text) == {}

    def test_a_snooze_ends_once_its_cause_is_gone(self):
        end = self.NOW + 8 * 60 * 60 * 1000

        def lift(tank, care, tank_at=self.NOW + 1, care_at=self.NOW + 1):
            snoozed = {
                "tank-low": {"until": end, "cycle": 2},
                "care-descale": {"until": end, "cycle": "2026-10-02"},
            }
            seen = {"tank": tank_at, "backflush": 0, "descale": care_at}
            args = ", ".join(json.dumps(arg) for arg in (snoozed, tank, care, seen))
            return list(call(f"logic.liftSnoozes({args})"))

        assert lift(None, None) == ["tank-low", "care-descale"]
        same = {"due": True, "last_reset": "2026-10-02"}
        low = {**self.LOW, "refills": 2}
        assert lift(low, {"descale": same}) == ["tank-low", "care-descale"]
        assert lift({"low": False, "refills": 2}, {}) == ["care-descale"]
        assert lift(low, {"descale": {**same, "due": False}}) == ["tank-low"]
        # Refilled, or done, and due again while the page was closed.
        assert lift({**low, "refills": 3}, {}) == ["care-descale"]
        again = {"due": True, "last_reset": "2026-12-27"}
        assert lift(low, {"descale": again}) == ["tank-low"]
        # Read before the snooze, as in another tab that has gone offline.
        gone = ({"low": False, "refills": 3}, {"descale": {**again, "due": False}})
        assert lift(*gone) == []
        assert lift(*gone, tank_at=self.NOW) == ["tank-low"]
        assert lift(*gone, care_at=self.NOW) == ["care-descale"]

    def test_an_older_tank_read_does_not_replace_a_newer_one(self):
        page = self._page()
        clock = _page_function(page, "nextRead")
        guard = page.split("sent before a refill was saved", 1)[1].split("\n", 1)[1]
        guard = guard.split("renderCare(", 1)[0]
        script = (
            "let memoryClock = 0, tankAt = 0; const shown = [];"
            + clock
            + "const renderTank = tank => shown.push(tank);"
            "const read = (data, readAt) => {" + guard + "};"
            "const before = Date.now(), slow = nextRead(), quick = nextRead();"
            "read({ tank: 'new' }, quick); read({ tank: 'old' }, slow);"
            "read({ tank: 'next' }, nextRead());"
            "process.stdout.write(JSON.stringify([shown, slow >= before]));"
        )
        assert run_node(script) == [["new", "next"], True]

    def test_an_older_status_does_not_take_a_pressure_warning_down(self):
        names = (
            "applyMachineChrome renderScale paintHeatSoak renderBeans renderMeters "
            "renderRecent renderToday renderTank renderCare paintAlerts renderRoom "
            "renderSensorGaps"
        ).split()
        script = (
            "let machineState, renderedAt = 0, tankAt = 0, alertsLive, hasPayload;"
            "const shown = [], document = { getElementById: () => ({}) };"
            "const DashboardLogic = { sensorCardVisible: () => false };"
            "const renderState = machine => shown.push(machine.state);"
            + "".join(f"const {name} = () => {{}};" for name in names)
            + _page_function(self._page(), "render")
            + "const read = (state, at) => render({ machine: { state }, flow: [] }, at);"
            "read('ready', 1); read('overpressure', 3); read('ready', 2);"
            "read('ready', 4);"
            "process.stdout.write(JSON.stringify(shown));"
        )
        assert run_node(script) == ["ready", "overpressure", "ready"]

    def test_the_hero_curve_follows_the_status_on_screen(self):
        names = (
            "applyMachineChrome renderState renderScale paintHeatSoak renderBeans "
            "renderMeters renderRecent renderToday renderTank renderCare paintAlerts "
            "renderRoom renderSensorGaps setConnected"
        ).split()
        page = self._page()
        poll = "async function poll(" + page.split("async function poll(", 1)[1]
        script = (
            "let machineState, renderedAt = 0, tankAt = 0, alertsLive, hasPayload;"
            "let renderedStatus = null, memoryClock = 0, pollInFlight = false;"
            "let pollTimer, missed = 0, backoff = 0, lastSeenAt, answer;"
            "const painted = [], document = { getElementById: () => ({}) };"
            "const setTimeout = () => {}, clearTimeout = () => {};"
            "const DashboardLogic = { sensorCardVisible: () => false,"
            " nextPollDelay: () => 0, OFFLINE_AFTER_MISSES: 3 };"
            "const refreshHeroCurve = async data => painted.push(data.machine.state);"
            "const fetch = () => new Promise(done => { answer = done; });"
            + "".join(f"const {name} = () => {{}};" for name in names)
            + _page_function(page, "nextRead")
            + _page_function(page, "render")
            + poll.split("\n}\n", 1)[0]
            + "\n}\n"
            "const status = state => ({ machine: { state }, flow: [] });"
            "const reply = state => answer({ ok: true, json: async () => status(state) });"
            "(async () => {"
            " const slow = poll(); render(status('overpressure'), nextRead());"
            " reply('ready'); await slow;"
            " const next = poll(); reply('heating'); await next;"
            " process.stdout.write(JSON.stringify(painted));"
            "})();"
        )
        assert run_node(script) == ["overpressure", "heating"]

    def test_the_actions_ask_for_a_second_tap(self):
        assert call('logic.alertAction("refill", false)') == {
            "text": "I refilled it",
            "name": "I refilled the tank",
        }
        for action in ("refill", "descale"):
            armed = call(f'logic.alertAction("{action}", true)')
            assert armed["text"] == "Tap to confirm"
        run = self._page().split("async function runAlert", 1)[1].split("\n}\n")[0]
        assert run.index("tankPostAllowed") < run.index("item.armed")
        assert run.index("return;\n  }\n  armAlert") < run.index("saveCare(")

    def test_the_banners_sit_between_the_header_and_the_state_card(self):
        page = self._page()
        critical = page.index('id="alerts-critical" role="alert"')
        status = page.index('id="alerts-status" role="status"')
        assert page.index("</header>") < critical < status
        assert status < page.index('<div class="card state" id="state"')
        # Read out by the banner only, not by the card or the state as well.
        # With an older cached script there is no banner, and the card does it.
        assert 'id="care-card" role="status" hidden' in page
        quiet = page.split("if (DashboardLogic.alertBanners) {", 1)[1][:90]
        assert "getElementById('care-card').removeAttribute('role')" in quiet
        pill = page.split("function applyPill(", 1)[1].split("\n}\n")[0]
        assert "'aria-live', kind === 'alert'" in pill

    def test_a_pressure_warning_is_read_out_once_through_an_outage(self):
        page = self._page()
        script = (
            "const DashboardLogic = require(%s);" % json.dumps(str(LOGIC))
            + "const element = () => ({ textContent: '', children: [], live: null,"
            " setAttribute(name, value) { this.live = value; },"
            " removeAttribute() { this.live = null; }, contains: () => false,"
            " insertBefore(el) { this.children.push(el); region.heard(); } });"
            "const heard = [], region = element();"
            "region.heard = () => { if (region.live !== 'off') heard.push(state); };"
            "const document = { getElementById: () => region };"
            "const text = () => { let now = ''; return {"
            " get textContent() { return now; },"
            " set textContent(value) { now = value; region.heard(); } }; };"
            "const buildAlert = banner => { const item = { title: text(),"
            " detail: text(), root: { contains: () => false, remove() {} } };"
            " region.live = 'off'; item.title.textContent = banner.title;"
            " item.detail.textContent = banner.detail; region.live = live;"
            " return item; };"
            "const alertItems = new Map(), loadSnoozes = () => ({});"
            "const shownTank = null, shownCare = {}, tankAt = 0, careAt = {};"
            "const connected = true; let lastMachine, alertsLive, state, live;"
            + _page_function(page, "muteCritical")
            + _page_function(page, "paintAlerts")
            + "const show = (machine, on, name) => { live = region.live; state = name;"
            " lastMachine = { state: machine }; alertsLive = on; paintAlerts(); };"
            "show('overpressure', true, 'first'); show('overpressure', false, 'offline');"
            "show('overpressure', true, 'back'); show('ready', true, 'fine');"
            "show('overpressure', true, 'again');"
            "process.stdout.write(JSON.stringify(heard));"
        )
        assert run_node(script) == ["first", "again"]

    def test_a_refill_is_sent_once_at_a_time(self):
        page = self._page()
        for name in ("saveRefill", "confirmRefill"):
            source = page.split(f"async function {name}()", 1)[1].split("\n}\n")[0]
            script = (
                "let refillPending = false, connected = true, tankAt = 0;"
                "let memoryClock = 0, shownTank = { low: true }, answer;"
                "const sent = [], DashboardLogic = {"
                " tankPostAllowed: () => true, resetFailureToast() {} };"
                "const showToast = () => {}, disarmReset = () => {};"
                "const fetch = url => { sent.push(url);"
                " return new Promise(done => { answer = done; }); };"
                "async function send()" + source + "\n}\n"
                "(async () => {"
                " const first = send(); send(); const during = sent.length;"
                " answer({ ok: false, status: 503, json: async () => ({}) });"
                " await first; send();"
                " process.stdout.write(JSON.stringify([during, sent.length]));"
                "})();"
            )
            assert run_node(script) == [1, 2]

    def test_a_snooze_survives_a_reload_and_a_blocked_storage(self):
        source = self._page().split("let snoozeText = '{}';", 1)[1]
        source = source.split("function paintAlerts", 1)[0]
        script = (
            "const DashboardLogic = require(%s);" % json.dumps(str(LOGIC))
            + "const SNOOZE_KEY = 'k', store = {}; let blocked = false;"
            "const check = () => { if (blocked) throw new Error('blocked'); };"
            "let full = false; const localStorage = {"
            " getItem: key => { check(); return store[key] || null; },"
            " setItem: (key, text) => { check();"
            " if (full) throw new Error('full'); store[key] = text; } };"
            "let snoozeText = '{}';" + source + "\n"
            "const end = { until: Date.now() + 60000, cycle: 1 };"
            "const kept = () => Object.keys(loadSnoozes());"
            "saveSnoozes({ 'tank-low': end });"
            "snoozeText = '{}'; const seen = [kept()];"
            # Readable but full: the stored text is the older one.
            "full = true; saveSnoozes({ 'care-backflush': end }); seen.push(kept());"
            "blocked = true; saveSnoozes({ 'care-descale': end }); seen.push(kept());"
            "process.stdout.write(JSON.stringify(seen));"
        )
        assert run_node(script) == [["tank-low"], ["care-backflush"], ["care-descale"]]


class TestOfflineRules:
    def test_banner_appears_only_after_three_misses(self):
        hidden = call("logic.offlineBanner(false, 2, null, 0)")
        assert hidden["visible"] is False
        shown = call("logic.offlineBanner(false, 3, null, 9000)")
        assert shown["visible"] is True
        assert (
            shown["title"] == "Can't reach the machine yet. Is the Pi on? Same Wi-Fi?"
        )
        assert shown["hint"] == ""

    def test_banner_names_the_age_of_the_last_reading(self):
        shown = call("logic.offlineBanner(false, 3, 1000, 13000)")
        assert (
            shown["title"]
            == "Can't reach the machine. Last seen 12 s ago. Is the Pi on? Same Wi-Fi?"
        )

    def test_banner_hides_as_soon_as_a_poll_succeeds(self):
        shown = call("logic.offlineBanner(true, 5, 1000, 9000)")
        assert shown["visible"] is False

    def test_retry_resets_backoff_without_clearing_the_outage(self):
        assert call("logic.backoffAfterRetry()") == 0
        assert call("logic.nextPollDelay(0)") == 1000
        assert call("logic.nextPollDelay(1)") == 1000
        assert call("logic.nextPollDelay(2)") == 2000
        assert call("logic.nextPollDelay(6)") == 10000
        # The banner watches the miss count, which retry does not zero.
        still = call("logic.offlineBanner(false, 4, 1000, 5000)")
        assert still["visible"] is True

    def test_tank_reset_is_refused_while_offline(self):
        assert call("logic.tankPostAllowed(false)") is False
        assert call("logic.tankPostAllowed(true)") is True

    def test_reset_failure_toast_includes_the_reason(self):
        assert (
            call("logic.resetFailureToast(403, 'missing dashboard header')")
            == "Couldn't save the refill. Try again in a moment."
        )
        assert (
            call("logic.resetFailureToast(500, null)")
            == "Couldn't save the refill. Try again in a moment."
        )
        assert (
            call("logic.resetFailureToast(null, null)")
            == "Couldn't save the refill. Check the Wi-Fi and try again."
        )

    def test_shot_timer_does_not_advance_while_offline(self):
        assert call("logic.displayedShotText(false, '12 s', '13 s')") == "12 s"
        assert call("logic.displayedShotText(true, '12 s', '13 s')") == "13 s"
        assert call("logic.displayedShotText(false, null, '4 s')") == "4 s"

    def test_skeletons_only_before_the_first_payload(self):
        assert call("logic.showSkeletons(false)") is True
        assert call("logic.showSkeletons(true)") is False


class TestGlance:
    def test_ready_and_heating_secondary_lines(self):
        ready = call(
            "logic.heroDetail({state:'ready', since_seconds:600, shot:null}, 1.1)"
        )
        assert ready == "for 10 min"
        heating = call(
            "logic.heroDetail({state:'heating', since_seconds:30, shot:null}, 0.3)"
        )
        assert heating == "0.3 of 0.8 bar · about 2 min to go"
        # The Pi's own thresholds: 0.2 bar climbed in 30 s, 0.9 to go.
        heating = call(
            "logic.heroDetail({state:'heating', since_seconds:30, shot:null,"
            " ready_min_bar:1.2, off_bar:0.1}, 0.3)"
        )
        assert heating == "0.3 of 1.2 bar · about 2 min to go"
        heating = call(
            "logic.heroDetail({state:'heating', since_seconds:3, shot:null,"
            " ready_min_bar:0.75, off_bar:0.1}, 0.72)"
        )
        assert heating == "0.72 of 0.75 bar"

    def test_each_state_has_its_own_pill_class(self):
        assert call("logic.pillKind('Off')") == "off"
        assert call("logic.pillKind('Heating')") == "heating"
        assert call("logic.pillKind('Ready for a shot')") == "ready"
        assert call("logic.pillKind('Shot running')") == "live"
        assert call("logic.pillKind('Steaming milk')") == "live"
        assert call("logic.pillKind('Water running')") == "live"
        assert call("logic.pillKind('No sensor reading')") == "unknown"
        assert (
            call("logic.pillKind('Pressure high. Check the pressurestat.')") == "alert"
        )
        assert call("logic.pillLabel('Pressure high. Check the pressurestat.')") == (
            "Pressure high"
        )
        assert call("logic.pillKind('connecting…')") == "quiet"

    def test_pressure_high_puts_the_check_on_its_own_line(self):
        detail = call(
            "logic.heroDetail({state:'overpressure', since_seconds:4, shot:null}, 1.9)"
        )
        assert call(
            "logic.heroDetail({state:'overpressure', since_seconds:4, shot:null}, 1.9)"
        ) == ("Check the pressurestat")
        assert call(
            "logic.heroDetail({state:'overpressure', since_seconds:59.9, shot:null}, 1.9)"
        ) == ("Check the pressurestat")
        assert (
            call(
                "logic.heroDetail({state:'overpressure', since_seconds:60, shot:null}, 1.9)"
            )
            == "for 1 min · Check the pressurestat"
        )
        assert (
            call(
                "logic.heroDetail({state:'overpressure', since_seconds:120, shot:null}, 1.9)"
            )
            == "for 2 min · Check the pressurestat"
        )
        assert "Pressure high" not in detail
        assert "pressurestat. for" not in detail

    def test_detail_never_repeats_the_pill(self):
        assert (
            call(
                "logic.heroDetail({state:'flushing', since_seconds:26, shot:null}, null)"
            )
            == ""
        )
        assert (
            call("logic.heroDetail({state:'off', since_seconds:4, shot:null}, null)")
            == ""
        )
        assert (
            call("logic.heroDetail({state:'steaming', since_seconds:26, shot:null}, 1)")
            == ""
        )
        assert (
            call(
                "logic.heroDetail({state:'unknown', since_seconds:8, shot:null}, null)"
            )
            == ""
        )
        aiming = call(
            "logic.heroDetail({state:'brewing', since_seconds:12, shot:{seconds:12}}, null)"
        )
        assert aiming == "Aiming for 25 to 30 s"
        for phrase in (
            "Water running",
            "Heating",
            "Off for",
            "Ready for",
            "Steaming milk",
            "No sensor reading",
            "Pressure high for",
        ):
            assert phrase not in aiming

    def test_warming_bar_and_eta_need_a_real_slope(self):
        assert call("logic.warmingProgress(0.4)") == 0.5
        assert call("logic.warmingProgress(2)") == 1
        assert call("logic.warmingProgress(0.6, 1.2)") == 0.5
        assert call("logic.warmingEtaSeconds(0.2, 3)") is None
        assert call("logic.warmingEtaSeconds(0.16, 200)") is None
        eta = call("logic.warmingEtaSeconds(0.6, 150)")
        assert eta is not None and eta > 0

    def test_stale_tag_names_the_real_age(self):
        assert call("logic.staleTagText(1000, 13000)") == "Last seen 12 s ago"
        assert call("logic.staleTagText(0, 120000)") == "Last seen 2 min ago"
        assert call("logic.staleTagText(null, 13000)") == "Last seen"

    def test_a_flush_is_not_presented_as_a_shot(self):
        flushing = call(
            "logic.livePresentation("
            "{state:'brewing', label:'Shot running', shot:{seconds:4, ml:24}}, 0.4)"
        )
        assert flushing == {
            "label": "Water running",
            "showShot": False,
            "showTarget": False,
        }
        shot = call(
            "logic.livePresentation("
            "{state:'brewing', label:'Shot running', shot:{seconds:12, ml:18}}, 9)"
        )
        assert shot["label"] == "Shot running"
        assert shot["showShot"] is True
        assert shot["showTarget"] is True
        # The Pi's own brew threshold decides, when it is not 2 bar.
        for threshold, label in ((1.5, "Shot running"), (3, "Water running")):
            live = call(
                "logic.livePresentation({state:'brewing', label:'Shot running',"
                " shot:{seconds:12, ml:18}, brew_head_bar:%s}, 1.7)" % threshold
            )
            assert live["label"] == label
            assert live["showShot"] is (label == "Shot running")

    def test_offline_hides_the_last_live_state(self):
        ready = call(
            "logic.shownState({state:'ready', label:'Ready for a shot', shot:null},"
            " 0, false, true, 1000, 41000)"
        )
        assert ready["replace"] is True
        assert ready["showShot"] is False
        assert ready["label"] == "Offline"
        assert ready["detail"] == "Readings below are from before it went offline."
        assert "Ready for a shot" not in ready["label"]
        assert "Can't reach" not in ready["detail"]
        assert "Same Wi-Fi" not in ready["detail"]
        banner = call("logic.offlineBanner(false, 3, 1000, 41000)")
        assert "Can't reach the machine. Last seen 40 s ago" in banner["title"]
        assert "Same Wi-Fi" in banner["title"]
        brewing = call(
            "logic.shownState({state:'brewing', label:'Shot running',"
            " shot:{seconds:20, ml:30}}, 9, false, true, 1000, 41000)"
        )
        assert brewing["showShot"] is False
        assert brewing["label"] == "Offline"
        assert "Shot running" not in brewing["label"]
        live = call(
            "logic.shownState({state:'ready', label:'Ready for a shot', shot:null},"
            " 0, true, true, 1000, 41000)"
        )
        assert live["replace"] is False
        assert live["label"] == "Ready for a shot"

    def test_over_band_shows_only_above_the_top_of_the_band(self):
        assert call("logic.showOverBand(0, 10)") is False
        assert call("logic.showOverBand(9, 10)") is False
        assert call("logic.showOverBand(10, 10)") is False
        # Printed as 10.0, so not over it.
        assert call("logic.showOverBand(10.04, 10)") is False
        assert call("logic.showOverBand(10.1, 10)") is True
        # Printed as 10.0, but still below a top of 9.98.
        assert call("logic.showOverBand(9.97, 9.98)") is False
        spec = "{max: 12, band: [8, 9.98]}"
        assert call(f"logic.meterMarks(9.97, {spec})")["over"] is None
        assert call("logic.showOverBand(null, 10)") is False
        assert call("logic.showOverBand(NaN, 10)") is False
        assert call("logic.showOverBand(1, null)") is False

    def test_glance_follows_the_wake_lock_or_a_pin(self):
        assert call("logic.glanceOn(true, false)") is True
        assert call("logic.glanceOn(false, true)") is True
        assert call("logic.glanceOn(false, false)") is False

    def test_window_cue_matches_the_buzz_and_fires_once(self):
        first = call(
            "logic.noteShotWindow({shotSeen:false, buzzedInWindow:false}, true, false)"
        )
        assert first == {
            "shotSeen": True,
            "buzzedInWindow": True,
            "buzz": False,
            "flash": False,
        }
        crossed = call(
            "logic.noteShotWindow({shotSeen:true, buzzedInWindow:false}, true, false)"
        )
        assert crossed["buzz"] is True and crossed["flash"] is True
        again = call(
            "logic.noteShotWindow(" "{shotSeen:true, buzzedInWindow:true}, true, false)"
        )
        assert again["buzz"] is False and again["flash"] is False
        quiet = call(
            "logic.noteShotWindow({shotSeen:true, buzzedInWindow:false}, true, true)"
        )
        assert quiet["buzz"] is True and quiet["flash"] is False
        assert call("logic.clearShotWindow()") == {
            "shotSeen": False,
            "buzzedInWindow": False,
        }

    def test_state_is_a_pill_and_glyphs_stay_distinct(self):
        page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")
        # Colour means live, not a band per state. The five glyphs still differ.
        assert "--state-off:" not in page
        assert "applyPill(card, presentation.label)" in page
        assert call("logic.pillKind('Shot running')") == "live"
        assert call("logic.pillKind('Water running')") == "live"
        glyphs = re.findall(
            r"(off|heating|ready|brewing|steaming):\s+'([^']+)'",
            page,
        )
        shapes = {name: shape for name, shape in glyphs}
        assert len(shapes) == 5
        assert len(set(shapes.values())) == 5


class TestVerdicts:
    def test_three_verdicts_have_different_shapes_and_words(self):
        fast = call("logic.shotVerdict(22, 25, 30)")
        good = call("logic.shotVerdict(27, 25, 30)")
        edge = call("logic.shotVerdict(30, 25, 30)")
        long = call("logic.shotVerdict(33, 25, 30)")
        assert fast == {"key": "fast", "label": "short", "shape": "chevron-left"}
        assert good["label"] == "on target" and good["shape"] == "dot"
        assert edge["label"] == "on target"
        assert long == {"key": "long", "label": "long", "shape": "chevron-right"}
        assert len({fast["shape"], good["shape"], long["shape"]}) == 3
        assert len({fast["label"], good["label"], long["label"]}) == 3

    def test_nearest_tick_wins_even_when_marks_overlap(self):
        # 26 s, 27 s and 28 s on a 350 px track (scale 40 s) sit ~9 px apart.
        centers = [350 * seconds / 40 for seconds in (26, 27, 28)]
        assert call("logic.nearestTickIndex(%s, %s)" % (centers, centers[1] + 2)) == 1
        assert call("logic.nearestTickIndex(%s, %s)" % (centers, centers[0] - 3)) == 0
        # A point exactly between two ticks stays with the earlier one.
        midway = (centers[0] + centers[1]) / 2
        assert call("logic.nearestTickIndex(%s, %s)" % (centers, midway)) == 0
        assert call("logic.nearestTickIndex([], 10)") == -1


class TestShippedShell:
    """The cached HTML is what a phone paints before the script runs."""

    def setup_method(self):
        page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")
        self.page = page

    def test_markup_does_not_ship_the_live_pill(self):
        assert 'id="conn">Connecting…' in self.page
        assert 'id="conn">live' not in self.page
        assert 'class="dot off"' in self.page

    def test_markup_does_not_ship_a_last_seen_footer(self):
        # The offline banner already says Last seen. A footer would repeat it.
        assert 'id="footer"' not in self.page
        assert "dashboard up" not in self.page
        assert "let lastSeenAt = null" in self.page
        assert "let lastSeenAt = Date.now()" not in self.page

    def test_flow_and_tank_cards_start_hidden(self):
        assert 'id="flow-card" hidden' in self.page
        assert 'id="tank-card" hidden' in self.page

    def test_connecting_screen_has_skeletons_and_no_live_lamp(self):
        assert 'id="state-label" aria-live="polite"' in self.page
        assert 'id="state-label-text">Connecting…' in self.page
        start = self.page.index('id="skeletons"')
        end = self.page.index("<!-- end skeletons -->")
        block = self.page[start:end]
        assert not re.search(r"\d", block)
        assert "body.stale" not in self.page

    def test_offline_banner_is_a_status_with_retry(self):
        assert 'id="offline-banner" role="status"' in self.page
        assert "Retry now" in self.page
        assert "Is the Pi on? Same Wi-Fi?" in call("logic.offlineMessage(null, 0)")
        retry = self.page.split("getElementById('retry')", 1)[1]
        retry = retry.split("poll();", 1)[0]
        assert "backoffAfterRetry" in retry

    def test_tank_button_cannot_post_while_offline(self):
        assert 'id="tank-reset"' in self.page
        assert 'aria-disabled="true"' in self.page
        handler = self.page.split("resetButton.addEventListener", 1)[1]
        handler = handler.split("function disarmReset", 1)[0]
        assert handler.index("tankPostAllowed") < handler.index("fetch(")
        assert "resetFailureToast" in handler

    def test_recent_tiles_open_a_shot_and_the_log(self):
        assert 'class="pulls-legend"' not in self.page
        assert 'id="pulls-track"' not in self.page
        assert 'id="recent-tiles"' in self.page
        assert 'id="all-shots"' in self.page
        assert 'id="history-card" hidden' in self.page
        assert "Yesterday" in self.page
        assert "toLocaleTimeString" in self.page
        assert "createElement('button')" in self.page
        assert "setAttribute('role', 'button')" not in self.page
        tile = _css_rule(self.page, ".recent-tile .ml")
        assert "font-size: 17px" in tile
        assert "font-weight: 700" in tile
        assert "font-variant-numeric: tabular-nums" in tile
        assert "font-variant-numeric: tabular-nums" in _css_rule(
            self.page, ".recent-tile .t"
        )
        tiles = _css_rule(self.page, ".recent-tiles")
        assert "repeat(4, minmax(0, 1fr))" in tiles
        when = _css_rule(self.page, ".recent-tile .t")
        assert "white-space: nowrap" not in when
        assert "min-width: 0" in when
        assert "white-space: nowrap" in _css_rule(self.page, ".recent-tile .t-time")
        assert "t-day" in self.page
        assert "shotWhenParts" in self.page
        # Oct 31 8:42 AM and Yesterday 12:17 PM, seen on 2 Nov 2026.
        # The meridiem stays on the time, so a narrow tile cannot leave AM/PM alone.
        stamped = subprocess.run(
            [
                "node",
                "-e",
                "const fs=require('fs');"
                "const html=fs.readFileSync(process.argv[1],'utf8');"
                "const start=html.indexOf('function shotWhenParts');"
                "const end=html.indexOf('function shotWhen(');"
                "const shotWhenParts=new Function(html.slice(start,end)+';return shotWhenParts;')();"
                "const Orig=Date;"
                "function at(iso, nowMs){"
                "function Fake(...args){"
                "if(!(this instanceof Fake)) return new Orig(...(args.length?args:[nowMs])).toString();"
                "return new Orig(...(args.length?args:[nowMs]));"
                "}"
                "Fake.prototype=Orig.prototype; Fake.now=()=>nowMs; Fake.parse=Orig.parse; Fake.UTC=Orig.UTC;"
                "global.Date=Fake;"
                "try{return shotWhenParts(iso);}finally{global.Date=Orig;}"
                "}"
                "const now=new Date(2026,10,2,15,0,0).getTime();"
                "process.stdout.write(JSON.stringify({"
                "oct:at('2026-10-31T08:42:00',now),"
                "yest:at('2026-11-01T12:17:00',now)"
                "}));",
                str(
                    Path(__file__).resolve().parents[1]
                    / "web"
                    / "static"
                    / "index.html"
                ),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        parts = json.loads(stamped.stdout)
        assert parts["oct"] == {"day": "Oct 31", "time": "8:42 AM"}
        assert parts["yest"] == {"day": "Yesterday", "time": "12:17 PM"}

    def test_desktop_shot_line_is_one_locale_line(self):
        now = "2026-11-02T15:00:00"
        today = call("logic.shotWhenLine('2026-11-02T18:05:00', '%s')" % now)
        yesterday = call("logic.shotWhenLine('2026-11-01T18:05:00', '%s')" % now)
        older = call("logic.shotWhenLine('2026-10-31T08:42:00', '%s')" % now)
        morning = call("logic.shotWhenLine('2026-11-02T08:42:00', '%s')" % now)
        # Device locale, same clock as the phone parts test: 12-hour en-US.
        assert today == "6:05 PM"
        assert yesterday == "Yesterday 6:05 PM"
        assert older == "Oct 31, 8:42 AM"
        assert morning == "8:42 AM"
        assert "Today" not in today
        assert "Yest." not in yesterday

    def test_a_row_is_dropped_when_its_content_crosses_the_card(self):
        # Figure, time, bar and verdict are checked. One clipped edge drops
        # that row and every row after it. The All N link still names the
        # full log, not the number of tiles left on screen.
        inside = {"bottoms": [10, 20, 18, 19]}
        clipped_time = {"bottoms": [10, 21, 18, 19]}
        clipped_bar = {"bottoms": [10, 12, 21, 19]}
        assert (
            call(
                "logic.recentRowsThatFit([%s,%s,%s,%s], 20)"
                % (
                    json.dumps(inside),
                    json.dumps(inside),
                    json.dumps(inside),
                    json.dumps(inside),
                )
            )
            == 4
        )
        assert (
            call(
                "logic.recentRowsThatFit([%s,%s,%s,%s], 20)"
                % (
                    json.dumps(inside),
                    json.dumps(inside),
                    json.dumps(inside),
                    json.dumps(clipped_time),
                )
            )
            == 3
        )
        assert (
            call(
                "logic.recentRowsThatFit([%s,%s,%s,%s], 20)"
                % (
                    json.dumps(inside),
                    json.dumps(inside),
                    json.dumps(clipped_bar),
                    json.dumps(clipped_time),
                )
            )
            == 2
        )
        assert call("logic.recentRowsThatFit([], 20)") == 0
        link = call("logic.allShotsLink(5, 4)")
        assert link["hidden"] is False
        assert link["text"] == "All 5 shots \u203A"
        assert "recentRowsThatFit" in self.page
        assert "'.ml', '.t-line', '.recent-bar', '.v'" in self.page
        assert "font-size: 11px" in self.page

    def test_recent_tiles_keep_a_fixed_bar(self):
        assert "min-width: 0" in _css_rule(self.page, ".recent-tile")
        bar = _css_rule(self.page, ".recent-bar")
        assert "height: 4px" in bar
        assert call("logic.recentFigure(26, 38)") == "26 s · 38 ml"
        assert call("logic.lastShotLine({seconds: 36.7, ml: 17.5})") == (
            "Last shot 36.7 s · 17.5 ml"
        )
        assert call("logic.recentSuspectFigure(29.4)") == "29.4 s · ?"
        assert call("logic.lastShotLine({seconds: 29.4, ml: 328.1}, true)") == (
            "Last shot 29.4 s · ?"
        )
        assert "recentSuspectFigure(shot.seconds)" in self.page
        assert call("logic.recentTile(26, 34, 25, 30)")["label"] == "On target"
        assert call("logic.recentTile(26, 34, 25, 30)")["bar"] == 34 / 45
        short = call("logic.recentTile(12, 22, 25, 30)")
        assert short["label"] == "Short"
        assert short["mark"] == "\u2212"
        assert call("logic.recentTile(40, 50, 25, 30)")["label"] == "Long"
        assert call("logic.recentTile(40, 90, 25, 30)")["bar"] == 1
        assert call("logic.allShotsLink(1, 4)")["hidden"] is True
        assert call("logic.allShotsLink(4, 4)")["hidden"] is True
        five = call("logic.allShotsLink(5, 4)")
        assert five["hidden"] is False
        assert five["text"] == "All 5 shots \u203A"
        tank = self.page.find('id="tank-card"')
        room = self.page.find('id="other-card"')
        recent = self.page.find('id="pulls-card"')
        assert tank < room < recent
        head = self.page[recent : self.page.find('id="recent-tiles"', recent)]
        assert 'id="all-shots"' in head
        assert "card-head .all-shots" in self.page


def _css_rule(page, selector):
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", page)
    assert match, selector
    return match.group(1)


class TestTankLead:
    def test_zero_shots_says_the_tank_is_probably_empty(self):
        assert (
            call("logic.tankLead(0)")
            == "Tank's probably empty. Refill before the next shot."
        )
        assert call("logic.tankLead(1)") == "About 1 shot left"
        assert call("logic.tankLead(16)") == "About 16 shots left"
        assert call("logic.tankLead(43)") == "About 43 shots left"
        assert call("logic.humidityLabel(45.2)") == "45% humidity"
        assert call("logic.humidityLabel(45.6)") == "46% humidity"
        assert call("logic.tankMeterHidden(0)") is True
        assert call("logic.tankMeterHidden(12)") is False


class TestRefillButton:
    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_short_label_keeps_the_full_accessible_name(self):
        assert 'aria-label="I refilled the tank"' in self.page
        assert 'class="refill-long">I refilled the tank<' in self.page
        assert 'class="refill-short">I refilled it<' in self.page
        assert "@container refill" in self.page
        assert "tankMeterHidden" in self.page
        assert "Reconnect to save the refill" in self.page
        assert "Reconnect to mark the tank filled" not in self.page

    def test_normal_refill_is_short_text_and_empty_stays_a_pill(self):
        normal = call("logic.refillControl(false)")
        assert normal["pill"] is False
        assert normal["text"] == "I refilled it"
        assert normal["name"] == "I refilled the tank"
        empty = call("logic.refillControl(true)")
        assert empty["pill"] is True
        assert empty["long"] == "I refilled the tank"
        assert empty["short"] == "I refilled it"
        assert empty["name"] == "I refilled the tank"
        assert 'id="tank-used-row"' in self.page
        assert "refill-inline" in self.page
        assert "refill-pill" in self.page
        assert "min-width: 0" in _css_rule(self.page, ".pair-lead")
        assert "white-space: nowrap" not in _css_rule(self.page, ".pair-lead")
        narrow_lead = re.search(r"@media \(max-width: 339px\)\s*\{([^}]*)\}", self.page)
        assert narrow_lead is not None
        assert "font-size: 16px" in narrow_lead.group(1)
        assert "font-variant-numeric: tabular-nums" in _css_rule(self.page, ".pair-sub")
        assert "repeat(2, minmax(0, 1fr))" in _css_rule(self.page, ".pair")
        assert "white-space: normal" in _css_rule(self.page, ".pair-lead.empty")
        assert "white-space: nowrap" in _css_rule(
            self.page, "#tank-card .reset.refill-inline"
        )
        narrow = re.search(
            r"@media \(max-width: 399px\)\s*\{(?:[^{}]|\{[^{}]*\})*"
            r"#tank-card \.reset\.refill-inline(?:[^{}]|\{[^{}]*\})*\}",
            self.page,
        )
        assert narrow is not None
        assert "flex-wrap: wrap" in narrow.group(0)
        assert "text-align: left" in narrow.group(0)
        assert "pointer-events: none" in _css_rule(
            self.page, '#tank-card .reset.refill-inline[aria-disabled="true"]'
        )


class TestWaterCard:
    """The water card puts the peak in the header and shortens the chart."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_peak_header_sentence_case_and_short_chart(self):
        assert ">Now <" not in self.page
        assert ">All time <" not in self.page
        assert 'id="flow-rate"' not in self.page
        assert ">Peak (3 s)<" in self.page
        assert "3 s peak" not in self.page
        assert "−1:00" in self.page
        chart = _css_rule(self.page, "#flow-card .chart")
        assert "height: 26px" in chart
        assert "gap: 4px" in chart
        bar = _css_rule(self.page, "#flow-card .bar")
        assert "border-radius: 0" in bar
        assert "min-width: 8px" in bar
        assert "max-width: 10px" in bar
        bars = call("logic.flowSeries(Array(40).fill(1), [], 326, 120).bars")
        assert len(bars) == 25
        wide = self.page[self.page.find("@media (min-width: 1000px)") :]
        assert "#flow-card .chart { height: auto; min-height: 72px; }" in wide
        number = _css_rule(self.page, "#flow-card .figure b")
        assert "font-size: 28px" in number
        assert "font-weight: 700" in number
        peak = _css_rule(self.page, "#flow-card .peak b")
        assert "font-variant-numeric: tabular-nums" in peak

    def test_bars_are_rates_on_one_scale_however_they_are_grouped(self):
        # 40 samples in 25 bars: some bars hold two samples, some one. A
        # steady 2 ml/s is still level, and its top is the 3 s peak.
        steady = call("logic.flowSeries(Array(40).fill(6), [], 326, 120)")
        assert steady["max"] == 2
        assert {bar["rate"] for bar in steady["bars"]} == {2}
        assert {bar["height"] for bar in steady["bars"]} == {1}
        dry = call("logic.flowSeries(Array(40).fill(0), [], 326, 120)")
        assert dry["max"] == 0
        assert {bar["kind"] for bar in dry["bars"]} == {""}
        assert call("logic.flowSeries([], [], 326, 120)") == {"bars": [], "max": 0}
        assert call("logic.flowSeries(null, null, 0, 0)") == {"bars": [], "max": 0}

    def test_a_flush_bar_is_not_a_shot_bar(self):
        # A flush, a dry gap, a shot, then a bar that is mostly the shot's.
        series = call("logic.flowSeries([18, 0, 6, 6], [0, 0, 6, 4], 400, 12)")
        assert [bar["kind"] for bar in series["bars"]] == ["other", "", "shot", "shot"]
        assert series["max"] == 6
        assert [bar["height"] for bar in series["bars"]][0] == 1
        shot = _css_rule(self.page, "#flow-card .bar.of-shot")
        flush = _css_rule(self.page, "#flow-card .bar.of-other")
        assert "background: var(--ink)" in shot
        assert "background: transparent" in flush
        assert "border: 1.5px solid" in flush

    def test_the_scale_numbers_are_at_least_12px(self):
        scale = _css_rule(self.page, ".flow-scale")
        assert float(re.search(r"font-size: ([0-9.]+)px", scale).group(1)) >= 12

    def _render(
        self,
        chart,
        shot_ml,
        logic="require(%s)" % json.dumps(str(LOGIC)),
        width=600,
    ):
        """Run the page's own renderFlow and return what it drew."""
        start = self.page.index("let chartBars = [];")
        code = self.page[start : self.page.index("// ---- frame ----", start)]
        sensor = {
            "window_seconds": 120,
            "recent_ml": sum(chart),
            "chart": chart,
            "chart_shot_ml": shot_ml,
        }
        return run_node(
            """
            const DashboardLogic = %s;
            const nodes = {};
            const node = () => ({style: {}, children: [], clientWidth: %d,
              classList: {toggle() {}}, appendChild(c) { this.children.push(c); }});
            const document = {
              getElementById: id => nodes[id] = nodes[id] || node(),
              createElement: node,
            };
            %s
            renderFlow(%s);
            process.stdout.write(JSON.stringify({
              bars: nodes['flow-chart'].children.map(b => b.className),
              heights: nodes['flow-chart'].children.map(b => b.style.height),
              label: nodes['flow-peak-label'].textContent,
              top: nodes['flow-scale-max'].textContent,
              scaleHidden: nodes['flow-scale'].hidden,
              keyHidden: nodes['flow-key'].hidden,
            }));
            """
            % (logic, width, code, json.dumps(sensor))
        )

    def test_the_page_draws_the_scale_and_no_special_last_bar(self):
        drawn = self._render([0] * 36 + [18, 0, 6, 6], [0] * 38 + [6, 6])
        assert drawn["bars"][-4:] == [
            "bar of-other",
            "bar",
            "bar of-shot",
            "bar of-shot",
        ]
        assert drawn["heights"][-4:] == ["100.0%", "2px", "33.3%", "33.3%"]
        assert drawn["label"] == "Peak (3 s)"
        trickle = self._render([0] * 38 + [50, 1], [0] * 40)
        assert trickle["heights"][-1] == "2.0%"
        assert drawn["top"] == "6.0 ml/s"
        assert drawn["scaleHidden"] is False and drawn["keyHidden"] is False
        assert "<span>0</span>" in self.page
        assert ".bar.now" not in self.page
        dry = self._render([0] * 40, [0] * 40)
        assert set(dry["bars"]) == {"bar"}
        assert dry["scaleHidden"] is True and dry["keyHidden"] is True

    def test_the_previous_cached_page_still_gets_its_helpers(self):
        assert call("logic.meterHot(9, [8, 10])") is True
        assert call("logic.meterHot(10.1, [8, 10])") is False
        assert call("logic.meterHot(1.2, null)") is False
        assert call("logic.flowBars([1, 2, 3, 4], 400)") == [1, 2, 3, 4]
        assert call("logic.flowBars([1, 2, 3, 4], 22)") == [3, 7]
        assert call("logic.flowBars([1, 2, 3], 22)") == [1, 5]
        assert call("logic.flowBars(null, 300)") == []

    def test_an_older_cached_script_still_draws_the_water(self):
        chart = [0] * 37 + [6, 3, 0]
        drawn = self._render(chart, chart, "{formatReading: String}")
        assert drawn["bars"][-3:] == ["bar of-shot", "bar of-shot", "bar"]
        assert drawn["heights"][-3:] == ["100.0%", "50.0%", "2px"]
        assert drawn["top"] == "2.0 ml/s"
        # It cannot tell a shot from a flush, so there is no key to say so.
        assert drawn["scaleHidden"] is False and drawn["keyHidden"] is True
        # On a phone the samples are grouped, so the row still fits the card.
        phone = self._render(chart, chart, "{formatReading: String}", width=277)
        # They are the bars the current script draws.
        current = self._render(chart, chart, width=277)
        assert len(phone["bars"]) == 21
        assert phone["bars"] == current["bars"]
        assert phone["heights"] == current["heights"]

    def test_a_service_not_yet_restarted_gets_plain_bars_and_no_key(self):
        chart = [0] * 37 + [6, 3, 0]
        for shot_ml in (None, [6, 3]):
            drawn = self._render(chart, shot_ml)
            assert drawn["bars"][-3:] == ["bar of-shot", "bar of-shot", "bar"]
            assert drawn["heights"][-3:] == ["100.0%", "50.0%", "2px"]
            assert drawn["scaleHidden"] is False and drawn["keyHidden"] is True


class TestMeters:
    """Head and boiler share one card of linear meters. The dials are gone."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_scales_and_the_head_band(self):
        head = call("logic.meterSpec('Head')")
        assert head["label"] == "Head pressure"
        assert head["max"] == 12
        assert head["band"] == [8, 10]
        boiler = call("logic.meterSpec('Boiler')")
        assert boiler == {"label": "Boiler pressure", "max": 2, "band": None}
        assert call("logic.meterFraction(9, 12)") == 0.75
        assert call("logic.meterFraction(1.2, 2)") == 0.6
        assert call("logic.meterFraction(15, 12)") == 1
        assert call("logic.meterFraction(-1, 12)") == 0

    def _meters(self, head, boiler, logic="require(%s)" % json.dumps(str(LOGIC))):
        """The markup the page's own renderMeters writes for two readings."""
        start = self.page.index("function renderMeters(pressure, other, guides) {")
        code = self.page[start : self.page.index("// ---- recent shots", start)]
        pressure = [{"name": "Head", "bar": head}, {"name": "Boiler", "bar": boiler}]
        return run_node(
            """
            const DashboardLogic = %s;
            const host = {};
            const document = {getElementById: () => host};
            const escapeHtml = String;
            %s
            renderMeters(%s);
            process.stdout.write(JSON.stringify(host.innerHTML));
            """
            % (logic, code, json.dumps(pressure))
        )

    def test_a_normal_reading_never_shows_the_warning_colour(self):
        for head, boiler in ((0, 0), (9.0, 1.2), (10.0, 1.6), (None, None)):
            html = self._meters(head, boiler)
            assert 'class="over"' not in html, (head, boiler)
            # The target is marked whatever the reading, on the head only.
            assert html.count('class="target"') == 1
        assert "Head pressure 9.0 bar, target 8 to 10 bar" in self._meters(9, 1.2)
        high = self._meters(11.5, 1.2)
        assert high.count('class="over"') == 1
        assert "left:83.3%;width:12.5%" in high
        assert "Head pressure 11.5 bar, above the target of 8 to 10 bar" in high
        # Past the end of the scale it stops at the end.
        assert "left:83.3%;width:16.7%" in self._meters(14, 1.2)

    def test_a_reading_just_over_the_target_still_shows_the_warning_colour(self):
        assert 'class="over"' in self._meters(10.1, 1.2)
        # That is about 1px on a phone, so nothing may cover it.
        over = _css_rule(self.page, ".meter i.over")
        assert "min-width: 3px" in over
        assert "border-left" not in over

    def test_the_target_sits_outside_the_track(self):
        target = _css_rule(self.page, ".meter .target")
        top = float(re.search(r"top: -(\d+)px", target).group(1))
        height = float(re.search(r"height: (\d+)px", target).group(1))
        # Measured from inside the 1px outline.
        assert top >= height + 1

    def test_an_older_cached_script_draws_no_marks_not_an_error(self):
        old = "Object.assign({}, require(%s), {meterMarks: undefined})"
        html = self._meters(11.5, 1.2, old % json.dumps(str(LOGIC)))
        assert "11.5" in html
        assert 'class="target"' not in html and 'class="over"' not in html

    def test_markup_is_one_card_of_linear_meters(self):
        meter = _css_rule(self.page, ".meter")
        assert "height: 8px" in meter
        number = _css_rule(self.page, ".meter-num")
        assert "font-size: 28px" in number
        assert "font-weight: 700" in number
        assert 'class="band"' not in self.page
        assert ".meter u.band" not in self.page
        assert ".meter i.hot" not in self.page
        assert "function renderRings" not in self.page
        assert 'class="ring"' not in self.page
        assert "renderMeters" in self.page
        assert "${spec.max} ${meter.unit}" in self.page
        wide = self.page[self.page.find("@media (min-width: 1000px)") :]
        assert "font-size: 38px" in wide
        assert "font-weight: 700" in _css_rule(self.page, ".meter-num b")


class TestSensorLayout:
    """The Now view follows the sensors fitted and the config served (#37)."""

    OK = {"ok": True, "last_error": None, "last_ok_age_s": 0}
    LOST = {"ok": False, "last_error": "x", "last_ok_age_s": 180}
    NEVER = {"ok": False, "last_error": "x", "last_ok_age_s": None}
    EXPECTED = [
        {"name": "Head", "kind": "pressure", "input": "ADC channel 0"},
        {"name": "Boiler", "kind": "pressure", "input": "ADC channel 1"},
        {"name": "Brew", "kind": "flow", "input": "ADC channel 2"},
        {"name": "Environment", "kind": "climate", "input": "GPIO 4"},
    ]

    def setup_method(self):
        self.page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")

    def _render(self, name, args, setup=""):
        start = self.page.index(
            "// ---- meters ---" if name == "renderMeters" else "const SENSOR_HELP"
        )
        code = self.page[start : self.page.index("// ---- recent shots", start)]
        return run_node(
            "const DashboardLogic = require(%s); let writes = 0, html = '';"
            "const host = { set innerHTML(v) { html = v; writes += 1; },"
            " get innerHTML() { return html; } };"
            "const document = { getElementById: () => host };"
            "const escapeHtml = String; %s %s %s(...%s);"
            "process.stdout.write(JSON.stringify([html, host.hidden, writes]));"
            % (json.dumps(str(LOGIC)), code, setup, name, json.dumps(args))
        )

    def _gaps(self, uptime=300, **readings):
        expected = [
            dict(s, setting="DHT_ENABLE" if s["kind"] == "climate" else "ADC_TYPE")
            for s in self.EXPECTED
        ]
        status = {"uptime": uptime, "expected_sensors": expected, **readings}
        return status, call("logic.sensorGaps(%s)" % json.dumps(status))

    def test_the_layout_follows_the_number_of_meters(self):
        layouts = [call(f"logic.meterLayout({n})") for n in range(1, 6)]
        assert layouts == ["one", "pair", "row", "grid", "grid"]
        head = {"name": "Head", "bar": 9.1, "max_bar": 20, "health": self.OK}
        boiler = {"name": "Boiler", "bar": 1.2, "max_bar": 5, "health": self.OK}
        probe = {"name": "Probe", "temperature_c": 93.4, "health": self.OK}
        room = {"name": "Environment", "temperature_c": 22, "humidity_pct": 45}
        one = self._render("renderMeters", [[head], [room], None])[0]
        assert "meters of-one" in one
        assert "Target, from config</dt><dd>8–10 bar" in one
        assert "Sensor range</dt><dd>0–20 bar" in one
        two = self._render("renderMeters", [[boiler, head], [room], None])[0]
        assert "meters of-pair" in two and "meter-facts" not in two
        assert two.index("Head pressure") < two.index("Boiler pressure")
        three = self._render("renderMeters", [[head, boiler], [room, probe], None])[0]
        assert "meters of-row" in three and three.count('class="meter-cell"') == 3
        assert 'aria-label="Probe 93.4 \u00b0C"' in three
        assert self._render("renderMeters", [[], [room], None])[:2] == ["", True]
        row = _css_rule(self.page, ".meters.of-row")
        assert "repeat(3, minmax(0, 1fr))" in row

    def test_a_lost_sensor_is_marked_and_keeps_its_unit(self):
        head = {"name": "Head", "bar": None, "max_bar": 20, "health": self.LOST}
        probe = {"name": "Probe", "temperature_c": None, "health": self.NEVER}
        html = self._render("renderMeters", [[head], [probe], None])[0]
        assert html.count("meter-cell no-signal") == 2
        assert "Head pressure No signal. Last reading 3 min ago" in html
        assert 'aria-label="Probe No signal"' in html
        assert "<b>—</b><small>\u00b0C</small>" in html
        assert "dashed" in _css_rule(self.page, ".no-signal")
        room = _page_function(self.page, "renderRoom")
        assert "classList.toggle('no-signal', lost)" in room

    def test_the_sensor_cards_do_not_squeeze_the_water_card(self):
        # On a wide screen the column scrolls instead. A squeezed card had its
        # outline drawn through the chart's key.
        wide = self.page[self.page.find("@media (min-width: 1000px)") :]
        assert "#desk-meters { overflow-y: auto; }" in wide
        assert "#sensor-gaps { flex: 0 0 auto; }" in wide
        water = _css_rule(wide, "#flow-card")
        assert "flex: 1 0 auto" in water
        assert "min-height: 0" not in water

    def test_a_lost_flow_sensor_shows_dashes_until_it_is_back(self):
        names = (
            "applyMachineChrome renderState renderScale paintHeatSoak renderBeans "
            "renderMeters renderSensorGaps renderRecent renderToday renderCare "
            "paintAlerts renderRoom"
        ).split()
        script = (
            "let machineState, renderedAt = 0, tankAt = 0, alertsLive, hasPayload;"
            "let renderedStatus, chartBars; const els = {}, shown = [];"
            "const document = { getElementById: id => els[id] || (els[id] ="
            " { classList: { toggle: (c, on) => { els[id].lost = on; } } }) };"
            "const DashboardLogic = require(%s);" % json.dumps(str(LOGIC))
            + "const renderFlow = () => { for (const id of"
            " ['flow-title', 'flow-recent', 'flow-peak'])"
            " document.getElementById(id).textContent = 'live';"
            " chartBars = ['bar']; document.getElementById('flow-chart').innerHTML = 'bar';"
            " for (const id of ['flow-scale', 'flow-key'])"
            " document.getElementById(id).hidden = false; };"
            + "".join(f"const {name} = () => {{}};" for name in names)
            + _page_function(self.page, "render")
            + "[1, null, 2].forEach((rate, i) => {"
            " render({ machine: {}, flow: [{ flow_rate_mls: rate }] }, i + 1);"
            " shown.push([els['flow-card'].lost, els['flow-recent'].textContent,"
            " els['flow-peak'].textContent, els['flow-chart'].innerHTML,"
            " chartBars.length, els['flow-scale'].hidden, els['flow-key'].hidden]); });"
            "process.stdout.write(JSON.stringify(shown));"
        )
        live = [False, "live", "live", "bar", 1, False, False]
        lost = [True, "—", "— ml/s", "", 0, True, True]
        assert run_node(script) == [live, lost, live]

    def test_the_bands_come_from_the_service(self):
        guides = call(
            "logic.meterGuides({head_target_low_bar: 5, head_target_high_bar: 12},"
            " {ready_min_bar: 1.1, ready_max_bar: 2.1})"
        )
        assert guides == {"head": [5, 12], "boiler": [1.1, 2.1]}
        head = call("logic.meterSpec('Head', %s)" % json.dumps(guides))
        boiler = call("logic.meterSpec('Boiler', %s)" % json.dumps(guides))
        # The scale grows so that the band and a reading above it fit.
        assert (head["band"], head["max"]) == ([5, 12], 15)
        assert (boiler["band"], boiler["max"]) == ([1.1, 2.1], 3)
        default = {"head": [8, 10], "boiler": [0.8, 1.6]}
        assert call("logic.meterSpec('Head', %s).max" % json.dumps(default)) == 12
        assert call("logic.meterSpec('Boiler', %s).max" % json.dumps(default)) == 2
        assert call("logic.meterGuides(null, null)") == {"head": None, "boiler": None}

    def test_no_sensors_shows_the_steps_and_a_card_each(self):
        status, gaps = self._gaps(pressure=[], flow=[], other=[])
        assert gaps["none"] is True
        assert [item["title"] for item in gaps["items"]] == [
            "Head pressure sensor missing",
            "Boiler pressure sensor missing",
            "Water flow sensor missing",
            "Room sensor missing",
        ]
        html, hidden, writes = self._render(
            "renderSensorGaps", [status], f"renderSensorGaps({json.dumps(status)});"
        )
        assert hidden is False
        # The second, equal status writes nothing: a focused link stays.
        assert writes == 1
        assert html.count("sensor-gap") == 5 and "<ol>" in html
        assert html.count('baristaos#troubleshooting"') == 5
        assert "<code>ADC_TYPE</code>" in html
        assert html.count("DHT_ENABLE=False") == 1
        # An older service sends no list: the steps still show.
        old = call("logic.sensorGaps({uptime: 5, pressure: [], flow: [], other: []})")
        assert old == {"none": True, "items": []}

    def test_the_steps_show_once_every_sensor_is_lost_for_a_while(self):
        def gaps(*healths):
            other = [{"name": f"S{i}", "health": h} for i, h in enumerate(healths)]
            return self._gaps(other=other)[1]["none"]

        blip = dict(self.LOST, last_ok_age_s=2)
        assert gaps(self.LOST, self.LOST) is True
        assert gaps(self.LOST, self.NEVER) is True
        assert gaps(self.LOST, blip) is False
        assert gaps(self.LOST, self.OK) is False

    def test_only_a_sensor_that_never_answered_gets_a_no_data_card(self):
        readings = {
            "pressure": [
                {"name": "Head", "health": self.LOST},
                {"name": "Boiler", "health": self.NEVER},
            ],
            "flow": [{"name": "Brew", "health": self.OK}],
            "other": [{"name": "Environment", "health": self.OK}],
        }
        gaps = self._gaps(**readings)[1]
        assert gaps["none"] is False
        assert [i["title"] for i in gaps["items"]] == [
            "Boiler pressure sensor: no data"
        ]
        # Its first reading can take a moment, and nothing is read at 0.
        assert self._gaps(uptime=5, **readings)[1]["items"] == []
        assert self._gaps(uptime=0)[1] == {"none": False, "items": []}

    def test_the_timer_track_and_the_curve_grow_with_the_window(self):
        scales = [call(f"logic.shotScale({high})") for high in (30, 35, 36, 60, "null")]
        assert scales == [40, 40, 60, 80, 40]
        assert call("logic.shotGlobals({shot_time_high_s: 45}).scale") == 60
        samples = "[{t: 0, head_bar: 6}, {t: 30, head_bar: 9}]"
        figure = call(f"logic.heroCurveFigure({samples}, 60)")
        assert figure["axis"] == ["0 s", "15", "30", "45", "60 s"]
        assert figure["dot"]["x"] == figure["width"] / 2
        assert call(f"logic.heroReferenceLine({samples}, 60)") == figure["line"]
        assert "SHOT_SCALE" not in self.page

    def test_the_usual_dose_fills_the_form_until_one_is_saved(self):
        dose = "logic.shotFormDefaults(%s, %s, null, null, 17).dose"
        assert call(dose % ("{}", "{}")) == 17
        assert call(dose % ("{}", "{last_dose: 18.5}")) == 18.5
        assert call(dose % ("{dose: 16}", "{last_dose: 18.5}")) == 16
        assert call("logic.shotGlobals({}).doseG") is None


class TestHero:
    """The state card is the look C hero: chip, timer, verdict, window."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_chip_timer_and_window_match_the_hero(self):
        chip = _css_rule(self.page, ".state-chip")
        assert "border: none" in chip
        assert "background: transparent" in chip
        label = _css_rule(self.page, ".state-label")
        assert "font-size: 12.5px" in label
        assert "font-weight: 700" in label
        assert "border-radius: 99px" in label
        assert "letter-spacing: 0" in label
        assert "padding: 5px 12px" in label
        assert "gap: 7px" in label
        assert "var(--acc" in _css_rule(self.page, ".state.live .state-label")
        dot = _css_rule(self.page, ".state.live .state-label::before")
        assert 'content: ""' in dot
        assert "width: 6px" in dot
        assert "display: none" in _css_rule(self.page, ".state-chip .lamp")
        assert "chip.classList.toggle('offline', offline.replace)" in self.page
        assert "stateCard.classList.toggle('offline', offline.replace)" in self.page
        offline = _css_rule(self.page, ".state-chip.offline .state-label")
        assert "background: transparent" in offline
        assert "border: 1px dashed var(--mute" in offline
        assert "var(--mute" in offline
        timer = _css_rule(self.page, ".timer b")
        assert "font-size: 62px" in timer
        assert "font-weight: 700" in timer
        assert "letter-spacing: -.05em" in timer
        unit = _css_rule(self.page, ".timer small")
        assert "font-size: 22px" in unit
        assert "font-weight: 600" in unit
        verdict = _css_rule(self.page, ".hint b")
        assert "font-size: 14px" in verdict
        assert "font-weight: 700" in verdict
        assert "var(--acc" in verdict
        track = _css_rule(self.page, ".shot-track")
        assert "height: 6px" in track
        window = _css_rule(self.page, ".shot-track u")
        assert "border: 1.5px solid var(--acc" in window
        assert "border-radius: 5px" in window
        assert 'id="shot-ml"' not in self.page
        assert 'id="shot-curve"' not in self.page
        assert "Pressure, this shot" not in self.page
        assert "This shot's pressure" in self.page
        assert 'id="shot-verdict"' in self.page
        assert ">0 s<" in self.page
        assert ">25–30 s<" in self.page
        assert ">40 s<" in self.page
        wide = self.page[self.page.find("@media (min-width: 1000px)") :]
        assert "font-size: 140px" in wide
        assert "font-size: 40px" in wide
        assert "height: 8px" in wide

    def test_aim_stays_and_the_verdict_is_its_own_line(self):
        for seconds in (12, 26, 34):
            detail = call(
                "logic.heroDetail({state:'brewing', since_seconds:1,"
                " shot:{seconds:%s, ml:30}}, null)" % seconds
            )
            assert detail == "Aiming for 25 to 30 s"
        assert call("logic.liveVerdict(12, 25, 30)") == "Short"
        assert call("logic.liveVerdict(26, 25, 30)") == "On target"
        assert call("logic.liveVerdict(34, 25, 30)") == "Long"
        pressure = call(
            "logic.heroDetail({state:'overpressure', since_seconds:4, shot:null}, 1.9)"
        )
        assert pressure == "Check the pressurestat"
        assert "Pressure high" not in pressure

    def test_ready_detail_waits_until_a_minute(self):
        # since_seconds is the age of this Ready visit, not the last poll.
        young = "{state:'ready', since_seconds:%s, shot:null}"
        for seconds in (0, 0.4, 59, 59.9):
            assert call("logic.heroDetail(%s, 1.2)" % (young % seconds)) == ""
        assert call("logic.heroDetail(%s, 1.2)" % (young % 60)) == "for 1 min"
        assert call("logic.heroDetail(%s, 1.2)" % (young % 120)) == "for 2 min"

    def test_off_detail_waits_until_a_minute(self):
        young = "{state:'off', since_seconds:%s, shot:null}"
        for seconds in (0, 2, 59, 59.9):
            assert call("logic.heroDetail(%s, null)" % (young % seconds)) == ""
        assert call("logic.heroDetail(%s, null)" % (young % 60)) == "for 1 min"
        assert call("logic.heroDetail(%s, null)" % (young % 120)) == "for 2 min"

    def test_a_short_duration_stays_hidden_in_every_state(self):
        for state in ("ready", "off", "steaming", "flushing", "unknown"):
            young = "{state:'%s', since_seconds:4, shot:null}" % state
            assert call("logic.heroDetail(%s, null)" % young) == ""
            minute = "{state:'%s', since_seconds:60, shot:null}" % state
            assert call("logic.heroDetail(%s, null)" % minute) == "for 1 min"
        heating = call(
            "logic.heroDetail({state:'heating', since_seconds:4, shot:null}, 0.4)"
        )
        assert heating.startswith("0.4 of 0.8 bar")
        assert "for 4 s" not in heating


class TestHeroCurve:
    """The hero curve: live tail, a reset on the next shot, last curve in Ready."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_markup_sits_under_the_axis_and_starts_hidden(self):
        axis = self.page.find('id="shot-window"')
        curve = self.page.find('id="hero-curve"')
        assert axis != -1 and curve > axis
        assert 'id="hero-curve" hidden' in self.page
        assert "This shot's pressure" in self.page
        assert ">bar<" in self.page
        label = _css_rule(self.page, "#hero-curve .lbl")
        assert "font-size: 12.5px" in label
        assert "font-weight: 600" in label
        chart = _css_rule(self.page, "#hero-curve .chart")
        assert "height: 62px" in chart
        line = _css_rule(self.page, "#hero-curve .curve-line")
        assert "stroke: var(--acc" in line
        assert 'id="hero-band"' not in self.page
        assert "#hero-curve .band" not in self.page
        wide = self.page[self.page.find("@media (min-width: 1000px)") :]
        assert (
            "#hero-curve .chart { flex: 1 1 auto; height: auto; min-height: 180px;"
            in wide
        )

    def test_append_uses_the_after_cursor_and_skips_points_already_held(self):
        first = call(
            "logic.applyCurrentSamples({startedAt:null, samples:[]},"
            " {active:true, started_at:'shot-a',"
            " samples:[{t:0.25, head_bar:2},{t:0.5, head_bar:4}]})"
        )
        assert first["startedAt"] == "shot-a"
        assert [point["t"] for point in first["samples"]] == [0.25, 0.5]
        assert call("logic.curveRequest(%s)" % json.dumps(first)) == {"after": 0.5}
        # The server returns only t > after. The point at the cursor stays put.
        second = call(
            "logic.applyCurrentSamples(%s,"
            " {active:true, started_at:'shot-a',"
            " samples:[{t:0.5, head_bar:4},{t:0.75, head_bar:9}]})" % json.dumps(first)
        )
        assert [point["t"] for point in second["samples"]] == [0.25, 0.5, 0.75]
        assert [point["head_bar"] for point in second["samples"]] == [2, 4, 9]

    def test_a_new_started_at_replaces_the_curve(self):
        held = {
            "startedAt": "shot-a",
            "samples": [{"t": 26, "head_bar": 9}],
        }
        assert call(
            "logic.curveNeedsFull(%s, {active:true, started_at:'shot-b', samples:[]})"
            % json.dumps(held)
        )
        reset = call(
            "logic.applyCurrentSamples(%s,"
            " {active:true, started_at:'shot-b', samples:[{t:0.25, head_bar:1}]})"
            % json.dumps(held)
        )
        assert reset["startedAt"] == "shot-b"
        assert [point["t"] for point in reset["samples"]] == [0.25]
        assert (
            call(
                "logic.curveNeedsFull({startedAt:null, samples:[]},"
                " {active:true, started_at:'shot-b', samples:[]})"
            )
            is False
        )

    def test_ready_keeps_the_last_curve_and_an_empty_slot_stays_hidden(self):
        last = [{"t": 26, "head_bar": 9.0}]
        ready = call(
            "logic.heroCurveSlot({state:'ready', shotActive:false,"
            " liveSamples:[], lastSamples:%s})" % json.dumps(last)
        )
        assert ready["hidden"] is False
        assert ready["source"] == "last"
        assert ready["label"] == "Last shot's pressure"
        assert ready["samples"] == last
        live = [{"t": 10, "head_bar": 8}]
        brewing = call(
            "logic.heroCurveSlot({state:'brewing', shotActive:true,"
            " liveSamples:%s, lastSamples:%s})" % (json.dumps(live), json.dumps(last))
        )
        assert brewing["hidden"] is False
        assert brewing["source"] == "live"
        assert brewing["label"] == "This shot's pressure"
        assert brewing["samples"] == live
        for state in ("ready", "heating", "off", "steaming"):
            empty = call(
                "logic.heroCurveSlot({state:'%s', shotActive:false,"
                " liveSamples:[], lastSamples:[]})" % state
            )
            assert empty["hidden"] is True
            assert empty["samples"] == []
        for state in ("heating", "off", "steaming", "flushing"):
            quiet = call(
                "logic.heroCurveSlot({state:'%s', shotActive:false,"
                " liveSamples:[], lastSamples:%s})" % (state, json.dumps(last))
            )
            assert quiet["hidden"] is False
            assert quiet["label"] == "Last shot's pressure"
            assert quiet["samples"] == last
        waiting = call(
            "logic.heroCurveSlot({state:'brewing', shotActive:true,"
            " liveSamples:[], lastSamples:[]})"
        )
        assert waiting["hidden"] is True

    def test_the_line_is_head_pressure_on_a_40_second_scale(self):
        figure = call(
            "logic.heroCurveFigure(["
            " {t:0, head_bar:0, boiler_bar:1.2},"
            " {t:15, head_bar:9, boiler_bar:1.2},"
            " {t:26, head_bar:9, boiler_bar:1.2}])"
        )
        assert figure["guideY"] == 25
        assert "yLabel" not in figure
        assert figure["tMax"] == 40
        assert figure["axis"] == ["0 s", "10", "20", "30", "40 s"]
        assert figure["dot"]["x"] == 195
        assert figure["dot"]["y"] == 25
        assert "band" not in figure
        assert "M0.00 100.00" in figure["line"]
        assert "L195.00 25.00" in figure["line"]
        # Boiler is not the drawn series: 1.2 bar would sit much lower.
        assert "L150.00 90.00" not in figure["line"]
        assert call("logic.heroCurveFigure([])") is None

    def test_the_label_switches_with_the_shot(self):
        saved = [{"t": 26, "head_bar": 9}]
        running = call(
            "logic.heroCurveSlot({state:'brewing', shotActive:true,"
            " liveSamples:[{t:4, head_bar:6}], lastSamples:%s})" % json.dumps(saved)
        )
        assert running["label"] == "This shot's pressure"
        ready = call(
            "logic.heroCurveSlot({state:'ready', shotActive:false,"
            " liveSamples:[], lastSamples:%s})" % json.dumps(saved)
        )
        assert ready["label"] == "Last shot's pressure"
        nxt = call(
            "logic.heroCurveSlot({state:'brewing', shotActive:true,"
            " liveSamples:[{t:0.5, head_bar:1}], lastSamples:%s})" % json.dumps(saved)
        )
        assert nxt["label"] == "This shot's pressure"
        assert nxt["source"] == "live"

    def test_ready_curve_ends_while_water_was_still_flowing(self):
        # The head falls to 0 while the meter is still ticking. That tail
        # is not the pour. The frozen line stops at the last flow > 0
        # sample that still has pressure, and the dot sits on it.
        saved = [
            {"t": 0, "head_bar": 0.4, "flow_mls": 0.5},
            {"t": 6, "head_bar": 9, "flow_mls": 1.5},
            {"t": 26, "head_bar": 9, "flow_mls": 1.2},
            {"t": 26.13, "head_bar": 0, "flow_mls": 1.19},
            {"t": 26.43, "head_bar": 0, "flow_mls": 1.19},
            {"t": 26.63, "head_bar": 0, "flow_mls": 0},
        ]
        kept = call("logic.pourCurveSamples(%s)" % json.dumps(saved))
        assert kept[-1]["t"] == 26
        assert kept[-1]["head_bar"] == 9
        assert kept[-1]["flow_mls"] > 0
        assert all(point["head_bar"] > 0 or point["t"] == 0 for point in kept)
        assert all(
            point["head_bar"] != 0 or point["flow_mls"] <= 0 for point in kept[1:]
        )
        ready = call(
            "logic.heroCurveSlot({state:'ready', shotActive:false,"
            " liveSamples:[], lastSamples:%s})" % json.dumps(saved)
        )
        assert ready["label"] == "Last shot's pressure"
        assert ready["samples"][-1] == kept[-1]
        figure = call("logic.heroCurveFigure(%s)" % json.dumps(ready["samples"]))
        assert figure["guideY"] == 25
        assert figure["dot"]["x"] == 195
        assert figure["dot"]["y"] == 25
        assert "L195.00 100.00" not in figure["line"]


class TestLastShotChip:
    """Look C drops the last-shot chip. Recent shots covers that glance."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_last_shot_chip_is_absent(self):
        assert 'id="last-pull"' not in self.page
        assert "last-pull" not in self.page
        assert "Last shot " not in self.page


class TestTodayLine:
    """Today's tally, including the first shot while it is still running."""

    def test_idle_with_no_shots_names_the_empty_day(self):
        assert call("logic.todayLine({shots:0, ml:0}, false)") == "No shots yet today"

    def test_the_first_shot_of_the_day_leaves_the_line_empty(self):
        assert call("logic.todayLine({shots:0, ml:0}, true)") == ""

    def test_one_shot_and_two_shots(self):
        assert (
            call("logic.todayLine({shots:1, ml:39}, false)") == "1 shot · 39 ml today"
        )
        assert (
            call("logic.todayLine({shots:2, ml:68}, true)") == "2 shots · 68 ml today"
        )
        assert (
            call("logic.todayLine({shots:12, ml:1234}, false)")
            == "12 shots · 1,234 ml today"
        )

    def test_the_empty_line_is_removed_from_the_header(self):
        page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")
        assert "header .tagline:empty { display: none" in page


class TestWording:
    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_units_are_spaced_and_pressure_says_bar(self):
        assert 'id="shot-seconds">0</b><small>s</small>' in self.page
        assert 'id="bb-time">0 s<' in self.page
        assert "machine.shot.seconds.toFixed(0)" in self.page
        assert ">BAR<" not in self.page
        meters = call("logic.meterList([{name: 'Head', bar: 9}], [])")
        assert meters[0]["unit"] == "bar"
        assert "<small>${meter.unit}</small>" in self.page

    def test_live_pill_and_last_shot_chip_are_sentence_case(self):
        assert "last shot ${" not in self.page
        assert call("logic.pillText(true, 1000)") == "Live"

    def test_only_the_timer_stays_centred_during_a_shot(self):
        state = _css_rule(self.page, ".state")
        assert "align-items: stretch" in state
        assert "text-align: left" in state
        assert "text-align: left" in _css_rule(self.page, ".state-detail")
        assert "justify-content: flex-start" in _css_rule(self.page, ".state-band")
        assert "text-align: left" in _css_rule(self.page, ".shot")
        assert "font-variant-numeric: tabular-nums" in _css_rule(self.page, ".timer b")
        assert "font-variant-numeric: tabular-nums" in _css_rule(
            self.page, ".meter-num"
        )
        assert "font-variant-numeric: tabular-nums" in _css_rule(self.page, ".figure b")
        # The connection pill shares the class live. Unscoped, it centers the card.
        assert re.search(r"(^|\n)\s*\.live\s*\{", self.page) is None
        assert "header .live {" in self.page

    def test_only_shot_history_shows_a_count(self):
        assert "history.length} shot" not in self.page
        assert "`${count} saved`" not in self.page
        assert ">All 0 shots ›<" in self.page
        assert call("logic.allShotsLink(6, 4)")["text"] == "All 6 shots ›"

    def test_live_pill_paints_its_dot(self):
        dot = _css_rule(self.page, ".state.live .state-label::before")
        assert 'content: ""' in dot
        assert "display: inline-flex" in dot
        assert "width: 6px" in dot
        assert "height: 6px" in dot
        assert "border-radius: 50%" in dot

    def test_warming_pill_has_an_espresso_ring(self):
        assert call("logic.pillKind('Heating')") == "heating"
        heating = _css_rule(self.page, ".state.heating .state-label")
        assert "border-color: var(--ink)" in heating
        ring = _css_rule(self.page, ".state.heating .state-label::before")
        assert "border-radius: 50%" in ring
        assert "background: transparent" in ring

    def test_alert_mark_is_hidden_from_the_name_and_titles_are_sentence_case(self):
        assert 'class="alert-mark"' in self.page
        assert 'aria-hidden="true"' in self.page
        assert ">!</span>" in self.page
        assert "#FFB09A" in self.page
        assert "#F08A6B" not in self.page
        assert "text-transform: uppercase" not in _css_rule(self.page, ".title")
        assert 'content: "−"' in _css_rule(self.page, ".mark.fast::before")


class TestPhoneHeader:
    """On a phone the today line wraps the header to four lines."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_today_line_stays_on_the_header_row(self):
        assert 'id="tagline-card"' not in self.page
        assert "header .tagline:empty { display: none" in self.page
        title = _css_rule(self.page, "header h1")
        assert "flex: 0 0 auto" in title
        assert "text-overflow: ellipsis" not in title
        today = _css_rule(self.page, "header .tagline")
        assert "font-size: 12.5px" in today
        assert "font-weight: 500" in today
        assert "font-variant-numeric: tabular-nums" in today
        assert "min-width: 0" in today
        assert "text-overflow: ellipsis" in today
        assert "var(--mute" in today
        gap = _css_rule(self.page, "header .conn + .tagline")
        assert "margin-left: 6px" in gap
        narrow = re.search(r"@media \(max-width: 374px\)\s*\{([^}]*)\}", self.page)
        assert narrow is not None
        assert "header .tagline" in narrow.group(1)
        assert "header .conn" in narrow.group(1)
        assert "display: none" in narrow.group(1)
        assert "todayLine(" in self.page

    def test_title_stays_whole_at_768_and_1280_with_connecting(self):
        # A labelled wake control plus "Connecting…" is about 438 px. The
        # header column is about 424, so at 768 the title was cut to
        # "Smart Espre…" and at 1280 the title row wrapped. The icon-only
        # rules live in the base sheet, so they apply at those widths and
        # not only under 480 px. The words stay for the accessible name.
        assert 'aria-label="Keep screen on"' in self.page
        assert ">Keep screen on<" in self.page
        assert 'id="conn">Connecting…' in self.page
        # Top-level rules (two-space indent), not a max-width media query.
        # A 480 px query would leave 768 and 1280 on the labelled control.
        assert re.search(r"^  #wake-text \{", self.page, re.M)
        assert re.search(r"^  #wake \{", self.page, re.M)
        hidden = _css_rule(self.page, "#wake-text")
        assert "position: absolute" in hidden
        assert "width: 1px" in hidden
        wake = _css_rule(self.page, "#wake")
        assert "width: 44px" in wake
        face = _css_rule(self.page, "#wake .pill-face")
        assert "width: 36px" in face
        assert "border-radius: 50%" in face
        assert "@media (max-width: 480px)" not in self.page

    def test_narrow_phones_do_not_scroll_sideways(self):
        # The title stays whole. A long today line ellipsizes instead.
        title = _css_rule(self.page, "header h1")
        assert "flex: 0 0 auto" in title
        assert "white-space: nowrap" in title
        today = _css_rule(self.page, "header .tagline")
        assert "min-width: 0" in today
        assert "overflow: hidden" in today
        assert "text-overflow: ellipsis" in today
        assert 'class="header-tools"' in self.page
        face = _css_rule(self.page, ".header-tools .pill-face")
        assert "height: 36px" in face
        tools = _css_rule(self.page, ".header-tools > .live")
        assert "min-height: 44px" in tools
        assert "height: 44px" in tools

    def test_wake_icon_toggles_with_aria_pressed(self):
        assert 'aria-label="Keep screen on"' in self.page
        assert 'title="Keep screen on"' in self.page
        assert 'aria-pressed="false"' in self.page
        assert 'class="wake-icon"' in self.page
        assert 'stroke="currentColor"' in self.page
        assert 'stroke-width="2"' in self.page
        icon = self.page.split('class="wake-icon"', 1)[1].split("</svg>", 1)[0]
        assert (
            'aria-hidden="true"'
            in self.page[self.page.index("<svg") : self.page.index("</svg>")]
        )
        assert "http" not in icon
        icon_box = _css_rule(self.page, ".wake-icon")
        assert "width: 20px" in icon_box
        assert "height: 20px" in icon_box
        assert "setAttribute('aria-pressed', String(on))" in self.page
        assert "classList.toggle('on', on)" in self.page
        # Tooltip follows the toggle. The accessible name does not.
        assert (
            "setAttribute('title', on ? 'Screen stays on' : 'Keep screen on')"
            in self.page
        )
        ui = self.page.split("const setUI = (on) => {", 1)[1].split("};", 1)[0]
        assert "aria-label" not in ui
        off_face = _css_rule(self.page, "#wake .pill-face")
        assert "border-color: var(--ink-faint)" in off_face
        pressed = _css_rule(self.page, "button#wake.on .pill-face")
        assert "background: var(--ink)" in pressed
        assert "color: var(--card)" in pressed
        assert "border-color: var(--ink)" in pressed


class TestDesktopGrid:
    """From 1000 px the cards form three columns that can grow to 1440."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_three_columns_from_1000(self):
        at = self.page.find(
            "grid-template-columns: minmax(240px, 0.9fr) "
            "minmax(240px, 0.9fr) minmax(380px, 1.5fr)"
        )
        assert at > 0
        block = self.page[at - 1200 : at + 4000]
        assert "@media (min-width: 1000px)" in block
        assert "max-width: 1440px" in block
        assert "gap: 8px" in block
        assert "max-width: 1100px" not in self.page
        assert "min-width: 1024px" not in self.page
        assert "#desk-meters { grid-column: 2; }" in block
        assert "#desk-side { grid-column: 3; }" in block
        assert "#state {\n      grid-column: 1;" in block
        assert (
            "#tank-room { display: flex; flex-direction: column; gap: 8px; flex: 0 0 auto; }"
            in block
        )
        assert "align-items: stretch" in block
        assert "min-height: 100dvh" in block
        assert "justify-content: space-between" in block
        assert "#recent-tiles { display: none; }" not in block
        assert "#pulls-card {" in block
        assert "flex: 1 1 auto" in block
        assert "grid-template-columns: 148px minmax(0, 1fr) 84px" in self.page
        narrow = self.page.find("@media (min-width: 1000px) and (max-width: 1199px)")
        assert narrow > 0
        narrow_block = self.page[narrow : narrow + 700]
        assert "grid-template-columns: 116px minmax(0, 1fr) 64px" in narrow_block
        assert "font-size: 11px" in narrow_block
        assert "width: 64px" in narrow_block
        assert 'grid-template-areas: "ml bar verdict" "when bar verdict"' in self.page
        assert ".recent-tile .t-line" in self.page
        assert "shotWhenLine" in self.page
        assert "grid-area: verdict" in self.page
        assert "white-space: nowrap" in _css_rule(self.page, ".recent-tile .t-line")
        assert "syncDeskRecent" in self.page
        assert "#history-card { grid-column" not in block

    def test_a_failed_refill_confirm_says_the_refill_was_not_saved(self):
        handler = self.page.split("refillNow.addEventListener", 1)[1]
        handler = handler.split("\n});", 1)[0]
        assert "/api/machine-profile/refilled" in handler
        assert "switch machines" not in handler
        assert "DashboardLogic.resetFailureToast(res.status, error)" in handler
        assert "DashboardLogic.resetFailureToast(null, null)" in handler

    def test_shot_sheet_keeps_details_and_edit_form_under_the_charts(self):
        # Edit swaps .shot-details for .shot-form in place, so both sit
        # under the chart, and no rule moves them.
        paint = _page_function(self.page, "paintShot")
        added = paint[paint.index("  detail.append(\n") :]
        assert added.index("shotChartPanel(") < added.index("details,")
        assert "existing.replaceWith(form);" in _page_function(
            self.page, "openShotForm"
        )
        assert not re.search(r"\.shot-(charts|details|form) \{ order:", self.page)


class TestTokens:
    """Look C spacing: tighter cards, heavier labels, a closer unit."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_cards_labels_and_units(self):
        assert "gap: 8px" in _css_rule(self.page, ".stack")
        title = _css_rule(self.page, ".title")
        assert "font-size: 12.5px" in title
        assert "font-weight: 600" in title
        assert "gap: 3px" in _css_rule(self.page, ".figure")


class TestMachineProfileUi:
    def test_header_uses_maker_and_model_and_never_doubles_custom(self):
        gaggia = {
            "id": "gaggia-classic-e24",
            "vendor": "Gaggia",
            "model": "Classic E24",
            "status": "ready",
            "tank_capacity_ml": 2100,
            "pressure_target_bar": 9,
            "theme": {"accent": "gaggia"},
        }
        custom = {
            "id": "custom",
            "vendor": "Custom",
            "model": "Custom",
            "custom": True,
            "status": "ready",
            "tank_capacity_ml": 2000,
            "pressure_target_bar": 9,
            "theme": {"accent": "crema"},
        }
        generic = {
            "id": "generic",
            "vendor": "Generic",
            "model": "Current setup",
            "status": "ready",
            "tank_capacity_ml": 1800,
            "theme": {"accent": "crema"},
        }
        assert (
            call("logic.headerForLine(%s)" % json.dumps(gaggia))
            == "for Gaggia Classic E24"
        )
        assert (
            call("logic.headerForLine(%s)" % json.dumps(custom)) == "for your machine"
        )
        assert (
            call("logic.headerForLine(%s)" % json.dumps(generic)) == "for your machine"
        )
        assert "Custom Custom" not in call(
            "logic.headerForLine(%s)" % json.dumps(custom)
        )
        unset = call(
            "logic.headerForLine(%s)" % json.dumps({"status": "machine_not_set"})
        )
        assert unset == "Machine not set"
        summary = call("logic.settingsSummary(%s)" % json.dumps(custom))
        assert summary["title"] == "Custom machine"
        assert summary["detail"] == "2 L tank \u00b7 9 bar"
        listed = call("logic.settingsSummary(%s)" % json.dumps(gaggia))
        assert listed["title"] == "Gaggia Classic E24"
        assert listed["detail"] == "2.1 L tank \u00b7 9 bar"
        row = call(
            "logic.modelRow(%s)"
            % json.dumps(
                {
                    **gaggia,
                    "capacity_confirmed": True,
                    "source_url": "https://www.gaggia.com/manual-machines/new-classic-e24/",
                }
            )
        )
        assert row["title"] == "Gaggia Classic E24"
        assert row["detail"] == "2.1 L tank \u00b7 From the maker\u2019s spec"
        assert (
            row["sourceUrl"]
            == "https://www.gaggia.com/manual-machines/new-classic-e24/"
        )
        page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")
        assert 'placeholder="Search by maker or model"' in page
        icon = page[
            page.find('class="search-icon"') : page.find('class="search-icon"') + 80
        ]
        assert 'aria-hidden="true"' in icon
        assert ".spec-link" in page
        assert "color: var(--acc)" in page

    def test_picker_hides_the_word_generic_and_keeps_globals(self):
        profiles = [
            {
                "id": "gaggia-classic-e24",
                "vendor": "Gaggia",
                "model": "Classic E24",
                "tank_capacity_ml": 2100,
                "capacity_confirmed": True,
                "source_url": "https://www.gaggia.com/manual-machines/new-classic-e24/",
            },
            {
                "id": "rancilio-silvia",
                "vendor": "Rancilio",
                "model": "Silvia",
                "tank_capacity_ml": 2000,
                "capacity_confirmed": True,
                "source_url": "https://www.ranciliogroup.com/rancilio/silvia/silvia/",
            },
            {
                "id": "generic",
                "vendor": "Generic",
                "model": "Current setup",
            },
            {"id": "custom", "vendor": "Custom", "model": "Custom", "custom": True},
        ]
        rows = call("logic.pickerModels(%s, '')" % json.dumps(profiles))["rows"]
        titles = [row["title"] for row in rows]
        assert titles == [
            "Gaggia Classic E24",
            "Rancilio Silvia",
            "My model isn\u2019t listed",
        ]
        assert "Generic" not in titles
        assert rows[0]["detail"] == "2.1 L tank \u00b7 From the maker\u2019s spec"
        assert rows[2]["detail"] == "Enter the tank size yourself"
        missed = call("logic.pickerModels(%s, 'zzzz')" % json.dumps(profiles))
        assert missed["emptyNote"] == "No listed machine matches. You can add yours."
        assert missed["rows"][-1]["title"] == "My model isn\u2019t listed"
        globals_ = call(
            "logic.shotGlobals(%s)"
            % json.dumps(
                {
                    "shot_time_low_s": 25,
                    "shot_time_high_s": 30,
                    "ml_per_cup": 36,
                }
            )
        )
        assert globals_["shotTime"] == "25 to 30 s"
        assert globals_["cupSize"] == "36 ml"

    def test_switch_copy_refill_and_accents(self):
        current = {
            "id": "gaggia-classic-e24",
            "vendor": "Gaggia",
            "model": "Classic E24",
            "tank_capacity_ml": 2100,
            "pressure_target_bar": 9,
        }
        nxt = {
            "id": "rancilio-silvia",
            "vendor": "Rancilio",
            "model": "Silvia",
            "tank_capacity_ml": 2000,
            "pressure_target_bar": 9,
        }
        quiet = call(
            "logic.switchConfirm(%s, %s, false)"
            % (json.dumps(current), json.dumps(nxt))
        )
        assert quiet["title"] == "Switch to Rancilio Silvia?"
        assert quiet["lines"] == [
            "The tank size changes to 2 L. Fill the tank, then tap I refilled it. "
            "Your shot history stays as it is."
        ]
        mid = call(
            "logic.switchConfirm(%s, %s, true)" % (json.dumps(current), json.dumps(nxt))
        )
        assert mid["lines"][-1] == "Switches after this shot is saved."
        changed = dict(nxt, pressure_target_bar=10)
        pressure = call(
            "logic.switchConfirm(%s, %s, false)"
            % (json.dumps(current), json.dumps(changed))
        )
        assert "Pressure target changes to 10 bar." in pressure["lines"]
        theme = call("logic.accentTheme('rancilio')")
        assert theme["light"] == "#2C667F"
        assert theme["dark"] == "#77A8C6"
        assert theme["tone"] == "tight"
        refill = call(
            "logic.tankView(%s, %s)"
            % (
                json.dumps(
                    {
                        "used_ml": 420,
                        "refill_required": True,
                        "capacity_ml": 2000,
                        "shots_left": None,
                    }
                ),
                json.dumps(nxt),
            )
        )
        assert refill["lead"] == "Refill needed"
        assert refill["showMeter"] is False
        assert refill["showRefill"] is True
        assert refill["used"] == "420 ml used"
        over = call(
            "logic.tankView(%s, %s)"
            % (
                json.dumps(
                    {
                        "used_ml": 2500,
                        "capacity_ml": 2000,
                        "shots_left": 0,
                        "refill_required": False,
                        "percent": 0,
                        "low": True,
                    }
                ),
                json.dumps(nxt),
            )
        )
        assert over["note"] == (
            "That's more than this tank holds. If it's full now, tap I refilled it."
        )
        banner = call(
            "logic.upgradeBanner(%s)" % json.dumps({"prompt_pick_model": True})
        )
        assert banner["pick"] == "Pick my machine"
        assert banner["later"] == "Not now"
        assert "tank size and pressure target" in banner["text"]

    def test_model_button_names_and_the_sheet_traps_focus(self):
        listed = call(
            "logic.modelButtonName(%s)"
            % json.dumps(
                {
                    "id": "gaggia-classic-e24",
                    "vendor": "Gaggia",
                    "model": "Classic E24",
                    "status": "ready",
                    "tank_capacity_ml": 2100,
                }
            )
        )
        custom = call(
            "logic.modelButtonName(%s)"
            % json.dumps(
                {
                    "id": "custom",
                    "vendor": "Custom",
                    "model": "Custom",
                    "custom": True,
                    "status": "ready",
                    "tank_capacity_ml": 2000,
                }
            )
        )
        unset = call(
            "logic.modelButtonName(%s)" % json.dumps({"status": "machine_not_set"})
        )
        assert listed == "Machine model, Gaggia Classic E24, 2.1 L tank. Change"
        assert custom == "Machine model, custom machine, 2 L tank. Change"
        assert unset == "Machine model, not set. Choose"
        assert call('logic.focusTrapTarget(["a", "b", "c"], "c", false)') == "a"
        assert call('logic.focusTrapTarget(["a", "b", "c"], "a", true)') == "c"
        assert call('logic.focusTrapTarget(["a", "b", "c"], "b", false)') is None
        assert call('logic.focusTrapTarget(["a", "b", "c"], "outside", false)') == "a"
        page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")
        assert 'aria-modal="true"' in page
        assert "holdSettingsBackground" in page
        assert "setAttribute('inert'" in page
        assert "event.key === 'Escape'" in page
        assert "settingsOpener" in page
        assert "line.append(button, grow)" in page
        assert "button.append(grow)" not in page
        assert "modelButtonName" in page
        mark = page.split(".picker-line .mark", 1)[1].split("}", 1)[0]
        assert "top: 50%" in mark
        assert "translateY(-50%)" in mark
        assert "right: 16px" in mark
        assert "bottom:" not in mark
        assert "closeSwitchDialog" in page
        assert "switchOpener" in page


class TestShotCard:
    def _shot(self, **extra):
        shot = {
            "started_at": "2026-11-16T08:42:00",
            "seconds": 28,
            "ml": 36,
            "samples": [
                {"t": 0, "head_bar": 0.4, "flow_mls": 0},
                {"t": 28, "head_bar": 9.0, "flow_mls": 1.4},
            ],
        }
        shot.update(extra)
        return shot

    def _layout(self, shot, theme="light"):
        return call(
            "logic.shotCardLayout(%s, %s, {width:1080, height:1440})"
            % (json.dumps(shot), json.dumps(theme))
        )

    def test_share_label_and_filename(self):
        assert call("logic.shotShareLabel(true)") == "Share shot"
        assert call("logic.shotShareLabel(false)") == "Download image"
        iso = call(
            "(function () {"
            " const when = new Date(2026, 10, 16, 8, 42);"
            " return when.toISOString();"
            "})()"
        )
        assert (
            call("logic.shotCardFilename(%s)" % json.dumps(iso))
            == "baristaos-shot-2026-11-16-0842.png"
        )

    def test_footer_is_only_on_a_simulated_shot(self):
        sim = self._layout(self._shot(simulated=True))
        real = self._layout(self._shot())
        assert sim["footer"]["text"] == "Demo data, not a real machine."
        assert real["footer"] is None
        assert sim["shareText"] == "A shot on BaristaOS"
        assert sim["wordmark"]["text"] == "BaristaOS"
        assert "pull" not in json.dumps(sim).lower()

    def test_missing_flow_volume_and_extreme_lengths(self):
        no_flow = self._layout(
            self._shot(
                samples=[
                    {"t": 0, "head_bar": 1.0, "flow_mls": None},
                    {"t": 20, "head_bar": 8.0, "flow_mls": None},
                ]
            )
        )
        assert [item["text"] for item in no_flow["legend"]] == ["Head pressure"]
        assert no_flow["flow"] == []
        no_volume = self._layout(self._shot(ml=None))
        assert [item["text"] for item in no_volume["figures"]] == ["28 s"]
        no_time = self._layout(self._shot(seconds=None))
        assert [item["text"] for item in no_time["figures"]] == ["36 ml"]
        short = self._layout(
            self._shot(
                seconds=0.4,
                samples=[{"t": 0.4, "head_bar": 2.0, "flow_mls": 0.2}],
            )
        )
        long = self._layout(
            self._shot(
                seconds=120,
                samples=[
                    {"t": 0, "head_bar": 1, "flow_mls": 0},
                    {"t": 120, "head_bar": 15, "flow_mls": 2},
                ],
            )
        )
        assert short["figures"][0]["text"] == "0.4 s"
        assert (
            abs(short["head"][-1]["x"] - (short["plot"]["x"] + short["plot"]["w"])) < 1
        )
        assert abs(long["head"][-1]["x"] - (long["plot"]["x"] + long["plot"]["w"])) < 1
        assert long["axis"]["headMax"] >= 15
        assert short["axis"]["headMax"] >= 10
        dark = self._layout(self._shot(), "dark")
        assert dark["colors"]["bg"] == "#1B1511"
        assert self._layout(self._shot())["colors"]["bg"] == "#F2EBE1"

    def test_samples_past_seconds_are_excluded(self):
        samples = [
            {"t": 0, "head_bar": 2.0, "flow_mls": 0.4},
            {"t": 26, "head_bar": 9.0, "flow_mls": 1.5},
            {"t": 26.5, "head_bar": 0, "flow_mls": 1.53},
        ]
        kept = call("logic.clipShotSamples(%s, 26)" % json.dumps(samples))
        assert [sample["t"] for sample in kept] == [0, 26]
        layout = self._layout(self._shot(seconds=26, samples=samples))
        assert layout["axis"]["tMax"] == 26
        assert len(layout["head"]) == 2
        assert len(layout["flow"]) == 2
        assert (
            abs(layout["head"][-1]["x"] - (layout["plot"]["x"] + layout["plot"]["w"]))
            < 1
        )
        baseline = layout["plot"]["y"] + layout["plot"]["h"]
        assert layout["head"][-1]["y"] < baseline - 20

    def test_trailing_zero_head_is_dropped_when_seconds_is_missing(self):
        samples = [
            {"t": 0, "head_bar": 0, "flow_mls": 0},
            {"t": 10, "head_bar": 8.0, "flow_mls": 1.2},
            {"t": 10.5, "head_bar": 0, "flow_mls": 1.53},
        ]
        kept = call("logic.clipShotSamples(%s, null)" % json.dumps(samples))
        assert [sample["t"] for sample in kept] == [0, 10]
        layout = self._layout(self._shot(seconds=None, samples=samples))
        assert layout["axis"]["tMax"] == 10
        assert len(layout["head"]) == 2
        assert len(layout["flow"]) == 2

    def test_a_shot_with_no_trailing_tail_is_unchanged(self):
        samples = [
            {"t": 0, "head_bar": 0.4, "flow_mls": 0},
            {"t": 28, "head_bar": 9.0, "flow_mls": 1.4},
        ]
        kept = call("logic.clipShotSamples(%s, 28)" % json.dumps(samples))
        assert kept == samples
        layout = self._layout(self._shot(seconds=28, samples=samples))
        assert layout["axis"]["tMax"] == 28
        assert len(layout["head"]) == 2
        assert len(layout["flow"]) == 2
        assert (
            abs(layout["head"][-1]["x"] - (layout["plot"]["x"] + layout["plot"]["w"]))
            < 1
        )

    def test_ratio_is_dose_in_and_volume_out(self):
        assert call("logic.shotRatio(18, 36)") == "18 g in : 36 ml out"
        assert call("logic.shotRatio(18.5, 39.1)") == "18.5 g in : 39.1 ml out"
        assert call("logic.shotRatio(18, null)") == ""
        assert call("logic.shotRatio(null, 36)") == ""
        assert call("logic.shotRatio(0, 36)") == ""

    def test_empty_note_fields_are_left_off(self):
        empty = call(
            "logic.shotDetailLines(%s)" % json.dumps({"ml": 36, "seconds": 28})
        )
        assert empty == []
        lines = call(
            "logic.shotDetailLines(%s)"
            % json.dumps(
                {
                    "dose": 18,
                    "ml": 36,
                    "bean": "Kenya",
                    "grind": "",
                    "rating": 4,
                }
            )
        )
        assert lines[0] == {"text": "18 g in : 36 ml out"}
        assert [line.get("label") for line in lines] == [None, "Bean", "Rating"]
        dumped = json.dumps(lines)
        assert "Grind" not in dumped
        assert "Note" not in dumped
        assert "—" not in dumped
        only_dose = call("logic.shotDetailLines(%s)" % json.dumps({"dose": 18}))
        assert only_dose == [{"label": "Dose (g)", "text": "18"}]

    def test_the_next_form_remembers_the_last_dose_and_bean(self):
        remembered = call(
            "logic.shotFormDefaults(%s, %s)"
            % (
                json.dumps({"ml": 36}),
                json.dumps({"last_dose": 18, "last_bean": "Kenya"}),
            )
        )
        assert remembered["dose"] == 18
        assert remembered["bean"] == "Kenya"
        assert remembered["grind"] == ""
        assert remembered["rating"] is None
        kept = call(
            "logic.shotFormDefaults(%s, %s)"
            % (
                json.dumps({"dose": 15, "bean": "Blend"}),
                json.dumps({"last_dose": 18, "last_bean": "Kenya"}),
            )
        )
        assert kept["dose"] == 15
        assert kept["bean"] == "Blend"

    def test_the_share_card_shows_bean_dose_grind_and_rating(self):
        layout = self._layout(
            self._shot(dose=18, bean="Kenya", grind="2.4", note="sweet", rating=4)
        )
        assert layout["bean"]["text"] == "Kenya"
        dose, grind, rating = layout["details"]
        assert dose["text"] == "Dose 18 g"
        assert grind["text"] == "Grind 2.4"
        assert rating["text"] == "4 of 5"
        # Filled or outlined, and the number: not colour alone.
        filled = [star["filled"] for star in rating["stars"]]
        assert filled == [True, True, True, True, False]
        assert dose["y"] > layout["figures"][0]["y"]
        assert grind["x"] > dose["x"]
        assert rating["y"] > dose["y"]
        # The note is private to the dashboard, not part of the card.
        assert "sweet" not in json.dumps(layout)
        assert [item["text"] for item in layout["figures"]] == ["28 s", "36 ml"]

    def test_missing_card_details_are_left_off(self):
        blank = dict(dose=None, bean=None, grind=None, rating=None)
        for shot in (
            self._shot(),
            self._shot(**blank),
            self._shot(bean="  ", grind="", dose=0, rating=0),
        ):
            layout = self._layout(shot)
            assert layout["bean"] is None
            assert layout["details"] == []
            assert layout["badge"] is None
        # The next detail takes the place of a missing one.
        first = self._layout(self._shot(dose=18.5))["details"]
        only = self._layout(self._shot(grind="fine"))["details"]
        assert [item["text"] for item in first] == ["Dose 18.5 g"]
        assert [item["text"] for item in only] == ["Grind fine"]
        assert (only[0]["x"], only[0]["y"]) == (first[0]["x"], first[0]["y"])

    def test_a_long_bean_name_is_cut_and_stays_above_the_curve(self):
        name = "Ethiopia Yirgacheffe Kochere natural 2026"
        layout = self._layout(self._shot(bean=name, grind=name))
        bean = layout["bean"]
        assert bean["text"].endswith("…")
        assert name.startswith(bean["text"][:-1])
        assert layout["when"]["y"] < bean["y"] < layout["legend"][0]["y"] - 32
        assert layout["details"][0]["text"].startswith("Grind Ethiopia")
        assert layout["details"][0]["text"].endswith("…")
        # The page passes the canvas's own measure, and the cut follows it.
        fits, cut = call(
            "[10, 100].map(px => logic.shotCardLayout({bean: %s}, 'light',"
            " {width: 1080, height: 1440, measure: text => text.length * px})"
            ".bean.text)" % json.dumps(name)
        )
        assert fits == name
        assert cut == "Ethiopia…"

    def test_the_channeling_badge_is_only_on_a_flagged_shot(self):
        full = dict(dose=18, bean="Kenya", grind="2.4", rating=4, simulated=True)
        flagged = dict(possible_channeling=True, channeling_at=12.34)
        layout = self._layout(self._shot(**full, **flagged))
        badge = layout["badge"]
        assert badge["text"] == "Possible channeling · at 12.3 s"
        assert badge["x"] >= layout["plot"]["x"]
        assert badge["x"] + badge["w"] <= layout["plot"]["x"] + layout["plot"]["w"]
        assert badge["x"] < badge["textX"]
        assert badge["y"] < badge["textY"] < badge["y"] + badge["h"]
        assert badge["y"] > layout["details"][-1]["y"]
        # Clear of the footer's letters, on the fullest card there is.
        assert badge["y"] + badge["h"] < layout["footer"]["y"] - 28

        no_time = self._layout(self._shot(possible_channeling=True))
        assert no_time["badge"]["text"] == "Possible channeling"
        no_room = call(
            "logic.shotCardLayout(%s, 'light', {width: 1080, height: 1440,"
            " measure: text => text.length * 35}).badge.text"
            % json.dumps(self._shot(**flagged))
        )
        assert no_room == "Possible channeling"
        for shot in (
            self._shot(**full),
            self._shot(possible_channeling=False),
            self._shot(channeling_at=12.3),
        ):
            assert self._layout(shot)["badge"] is None

    def test_the_card_uses_the_page_notice_colours(self):
        page = (LOGIC.parent / "index.html").read_text(encoding="utf-8")
        # The page has dark twice: from the system, and picked in Settings.
        for theme, selector in (
            ("light", ":root"),
            ("dark", ':root:not([data-theme="light"])'),
            ("dark", ':root[data-theme="dark"]'),
        ):
            rule = _css_rule(page, selector)
            colors = self._layout(self._shot(), theme)["colors"]
            assert "--notice: %s;" % colors["notice"] in rule, selector
            assert "--notice-bg: %s;" % colors["noticeBg"] in rule, selector


class TestCalibrationHint:
    def test_now_and_shot_views_name_the_bad_scale(self):
        shot = call(
            "logic.shotCalibrationHint(%s)"
            % json.dumps({"volume_suspect": True, "ml": 710.9})
        )
        assert shot["text"] == (
            "Flow calibration looks off. This shot volume is not reliable."
        )
        assert shot["link"] == "How to fix"
        assert shot["href"] == "/calibration"
        assert "pull" not in shot["text"].lower()
        idle = call(
            "logic.nowCalibrationHint(%s, %s)"
            % (
                json.dumps({"volume_suspect": True, "shot": {"ml": 12}}),
                json.dumps([{"id": 76, "volume_suspect": False, "ml": 17.5}]),
            )
        )
        assert idle is None
        latest = call(
            "logic.nowCalibrationHint(%s, %s)"
            % (
                json.dumps({"volume_suspect": False}),
                json.dumps([{"volume_suspect": True, "ml": 328.1}]),
            )
        )
        assert latest["link"] == "How to fix"
        quiet = call(
            "logic.nowCalibrationHint(%s, %s)"
            % (
                json.dumps({"volume_suspect": False}),
                json.dumps([{"volume_suspect": False, "ml": 17.5}]),
            )
        )
        assert quiet is None

    def test_a_suspect_shot_has_no_verdict_and_today_keeps_the_count(self):
        tile = call("logic.recentTile(29.4, 328.1, 25, 30, true)")
        assert tile["label"] == ""
        assert tile["bar"] == 0
        assert tile["unreliable"] is True
        assert (
            call(
                "logic.todayLine(%s, false)"
                % json.dumps({"shots": 2, "ml": 0, "volume_unreliable": True})
            )
            == "2 shots"
        )
        assert (
            call("logic.unreliableHint(%s)" % json.dumps({"volume_unreliable": True}))
            == "volume unreliable"
        )
        assert (
            call(
                "logic.todayLine(%s, false)"
                % json.dumps({"shots": 2, "ml": 18, "volume_unreliable": True})
            )
            == "2 shots · 18 ml today"
        )


FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
REFERENCES = {
    "beans": {"ethiopia guji": 76},
    "default": 79,
    "live_overlay": True,
}


def _fixture_shot(number, **extra):
    shot = json.loads((FIXTURES / ("shot-%d.json" % number)).read_text())
    shot.update(extra)
    return shot


def _path_points(path):
    pairs = re.findall(r"[ML](-?[0-9.]+) (-?[0-9.]+)", path)
    return [(float(x), float(y)) for x, y in pairs]


class TestReferenceShot:
    """Reference per bean (#146). Replays the fixture shots 76, 78 and 80."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_the_bean_key_matches_the_server(self):
        from baristaos.reference_shots import bean_key

        for bean in (
            "Ethiopia Guji",
            "  ethiopia   GUJI ",
            "Kenya\tAA",
            "",
            "   ",
            None,
            "Café Ñandú",
            "\ufeffKenya",
            "Kenya\x85",
            "\x1cKenya\x1f",
            "\u00a0Kenya\u3000AA",
            "Ke\u200bnya",
        ):
            assert call("logic.referenceKey(%s)" % json.dumps(bean)) == bean_key(bean)

    def test_the_server_and_the_dashboard_split_on_the_same_spaces(self):
        from baristaos.reference_shots import bean_key

        # Every character in the Basic Multilingual Plane, one at a time.
        python = [
            code
            for code in range(0x10000)
            if not 0xD800 <= code <= 0xDFFF and bean_key("a" + chr(code) + "b") == "a b"
        ]
        browser = call(
            "[...Array(0x10000).keys()].filter(c => (c < 0xD800 || c > 0xDFFF)"
            " && logic.referenceKey('a' + String.fromCharCode(c) + 'b') === 'a b')"
        )
        assert browser == python
        assert 0xFEFF in python and 0x85 in python and 0x1C in python

    def test_a_shot_uses_its_bean_reference_then_the_default(self):
        refs = json.dumps(REFERENCES)
        assert call("logic.referenceFor(' Ethiopia  GUJI ', %s)" % refs) == {
            "id": 76,
            "kind": "bean",
        }
        assert call("logic.referenceFor('Kenya', %s)" % refs) == {
            "id": 79,
            "kind": "default",
        }
        assert call("logic.referenceFor(null, %s)" % refs) == {
            "id": 79,
            "kind": "default",
        }
        empty = json.dumps({"beans": {}, "default": None, "live_overlay": True})
        assert call("logic.referenceFor('Kenya', %s)" % empty) is None
        assert call("logic.referenceFor('constructor', %s)" % empty) is None
        assert call("logic.referenceFor('Kenya', null)") is None

    def test_the_detail_overlays_the_reference_for_the_same_bean(self):
        refs = json.dumps(REFERENCES)
        same_bean = call(
            "logic.shotReference({id: 80, bean: 'ethiopia guji '}, %s)" % refs
        )
        assert same_bean == {
            "isReference": False,
            "compareId": 76,
            "action": "Set as reference",
        }
        itself = call("logic.shotReference({id: 76, bean: 'Ethiopia Guji'}, %s)" % refs)
        assert itself == {
            "isReference": True,
            "compareId": None,
            "action": "Clear reference",
        }
        default = call("logic.shotReference({id: 79}, %s)" % refs)
        assert default["isReference"] is True
        assert default["compareId"] is None
        no_bean = call("logic.shotReference({id: 78, bean: '  '}, %s)" % refs)
        assert no_bean["compareId"] == 79
        assert no_bean["action"] == "Set as reference"
        nothing = call(
            "logic.shotReference({id: 80, bean: 'Kenya'},"
            " {beans: {}, default: null, live_overlay: true})"
        )
        assert nothing["compareId"] is None
        assert nothing["isReference"] is False

    def test_the_live_curve_follows_the_active_bag_unless_turned_off(self):
        refs = dict(REFERENCES)

        def live(active, last, references=None):
            return call(
                "logic.liveReferenceId(%s, %s, %s)"
                % (
                    json.dumps(refs if references is None else references),
                    json.dumps(last),
                    json.dumps(active),
                )
            )

        # The active bag's name wins over the last bean saved.
        assert live("ETHIOPIA GUJI", "Kenya") == 76
        # After a switch to a bag with no reference of its own: the default,
        # not the previous bean's reference.
        assert live("Kenya", "Ethiopia Guji") == 79
        # With no bag active: the last bean saved, else the default.
        assert live(None, "ETHIOPIA GUJI") == 76
        assert live(None, "") == 79
        assert live(None, "Kenya") == 79
        assert live("", "ethiopia guji") == 76
        assert live("  ", "ethiopia guji") == 76
        # Nothing to show when there is no default and no bean reference.
        assert live("Kenya", "", {"beans": {}, "default": None}) is None
        refs["live_overlay"] = False
        assert live("Ethiopia Guji", "Ethiopia Guji") is None
        assert live(None, "ethiopia guji") is None
        assert call("logic.liveOverlaySetting(%s)" % json.dumps(refs)) == {
            "on": False,
            "text": "Off",
        }
        assert call("logic.liveOverlaySetting(null)") == {"on": True, "text": "On"}
        assert call("logic.liveReferenceId(null, '', 'ethiopia guji')") is None

    def test_differences_have_a_sign_and_a_unit(self):
        # 76 and 78 are both reliable volumes.
        diffs = call(
            "logic.referenceDifferences(%s, %s)"
            % (json.dumps(_fixture_shot(76)), json.dumps(_fixture_shot(78)))
        )
        assert [(item["label"], item["text"]) for item in diffs] == [
            ("Yield", "−4.1 ml"),
            ("Time", "+32.9 s"),
            ("Peak", "+9.7 bar"),
        ]
        assert not any(item["unreliable"] for item in diffs)
        same = {"ml": 36, "seconds": 28, "peak_head_bar": 9.0}
        flat = call(
            "logic.referenceDifferences(%s, %s)" % (json.dumps(same), json.dumps(same))
        )
        assert [item["text"] for item in flat] == ["±0 ml", "±0 s", "±0 bar"]
        whole = call(
            "logic.referenceDifferences({ml: 38, seconds: 30, peak_head_bar: null},"
            " {ml: 36, seconds: 28, peak_head_bar: 9})"
        )
        assert [item["text"] for item in whole] == ["+2 ml", "+2 s", "—"]

    def test_yield_is_unknown_when_either_shot_is_suspect(self):
        shot = _fixture_shot(80, volume_suspect=True)
        reference = _fixture_shot(76, volume_suspect=False)
        diffs = call(
            "logic.referenceDifferences(%s, %s)"
            % (json.dumps(shot), json.dumps(reference))
        )
        assert diffs[0] == {
            "key": "yield",
            "label": "Yield",
            "text": "?",
            "unreliable": True,
        }
        assert diffs[1]["text"] == "−7.3 s"
        assert diffs[2]["text"] == "−0.3 bar"
        flipped = call(
            "logic.referenceDifferences(%s, %s)"
            % (json.dumps(reference), json.dumps(shot))
        )
        assert flipped[0]["text"] == "?"
        assert flipped[1]["text"] == "+7.3 s"
        assert "pull" not in json.dumps(diffs).lower()

    def _charts(self, number, ref_number):
        return call(
            """(() => {
              const shot = %s, ref = %s;
              const s = logic.clipShotSamples(shot.samples, shot.seconds);
              const r = logic.clipShotSamples(ref.samples, ref.seconds);
              const tMax = logic.shotChartsTMax(s, r);
              const opts = (key, a, b) => ({peak: a, refPeak: b, refSamples: r, tMax: tMax});
              return {
                tMax: tMax,
                lastShot: s[s.length - 1].t,
                lastRef: r[r.length - 1].t,
                head: logic.shotChart(s, 'head_bar', opts('head_bar', shot.peak_head_bar, ref.peak_head_bar)),
                flow: logic.shotChart(s, 'flow_mls', opts('flow_mls', shot.peak_flow_mls, ref.peak_flow_mls)),
                alone: logic.shotChart(s, 'head_bar', {peak: shot.peak_head_bar}),
                self: logic.shotChart(s, 'head_bar', {peak: shot.peak_head_bar, refPeak: shot.peak_head_bar, refSamples: s}),
              };
            })()"""
            % (json.dumps(_fixture_shot(number)), json.dumps(_fixture_shot(ref_number)))
        )

    def test_overlay_paths_share_the_time_axis_and_the_y_scale(self):
        charts = self._charts(80, 76)
        # The reference runs longer, so the shared axis ends where it does.
        assert charts["tMax"] == max(charts["lastShot"], charts["lastRef"])
        assert charts["tMax"] == charts["lastRef"]
        head = charts["head"]
        assert head["tMax"] == charts["tMax"]
        assert head["end"] == charts["tMax"]
        # 12.45 bar on the reference lifts both lines to a 13 bar scale.
        assert head["yMax"] == 13
        # Flow: 13.25 ml/s on the shot sets the scale for the reference too.
        assert charts["flow"]["yMax"] == 14
        line = _path_points(head["line"])
        ref = _path_points(head["refLine"])
        assert line and ref
        inner_right = head["width"] - head["pad"]
        for x, y in line + ref:
            assert head["pad"] - 0.05 <= x <= inner_right + 0.05
            assert head["pad"] - 0.05 <= y <= head["height"] - head["pad"] + 0.05
        assert max(x for x, _ in ref) == inner_right
        assert max(x for x, _ in line) < inner_right - 20
        # The same samples as the reference land on exactly the same path.
        assert charts["self"]["refLine"] == charts["self"]["line"]

    def test_without_a_reference_the_chart_is_the_one_shown_today(self):
        charts = self._charts(80, 76)
        alone = charts["alone"]
        assert alone["refLine"] == ""
        assert alone["tMax"] == charts["lastShot"]
        assert alone["end"] == charts["lastShot"]
        assert alone["yMax"] == 13
        assert max(x for x, _ in _path_points(alone["line"])) == pytest.approx(
            314.0, abs=0.05
        )
        assert alone["fill"].startswith(alone["line"] + " L")
        assert alone["fill"].endswith(" Z")
        floor = call("logic.shotChart([{t: 0, head_bar: 9}], 'head_bar', {peak: 9})")
        assert floor["yMax"] == 12
        assert floor["dot"] == {"x": "6.0", "y": "27.0"}

    def test_the_live_reference_uses_the_hero_scale(self):
        samples = json.dumps(_fixture_shot(76)["samples"][:120])
        same = call(
            "[logic.heroReferenceLine(%s), logic.heroCurveFigure(%s).line]"
            % (samples, samples)
        )
        assert same[0] == same[1]
        assert call("logic.heroReferenceLine([])") == ""

    def test_the_legend_is_not_colour_alone(self):
        legend = call("logic.referenceLegend()")
        assert [(item["text"], item["stroke"]) for item in legend] == [
            ("This shot", "solid"),
            ("Reference", "dashed"),
        ]
        dashed = _css_rule(self.page, ".curve .ref,\n  .ref-swatch .ref")
        assert "stroke-dasharray: 6 4" in dashed
        hero = _css_rule(self.page, "#hero-curve .ref-line")
        assert "stroke-dasharray: 6 4" in hero
        assert "vector-effect: non-scaling-stroke" in hero
        assert 'id="hero-legend" hidden' in self.page
        assert ">This shot</span>" in self.page
        assert ">Reference</span>" in self.page

    def test_the_reference_sits_behind_the_shot(self):
        assert self.page.find('id="hero-ref"') < self.page.find('id="hero-area"')
        assert self.page.find('id="hero-area"') < self.page.find('id="hero-line"')
        chart = _page_function(self.page, "chartMarkup")
        assert 0 < chart.index("figure.refHead") < chart.index("figure.flowFill")
        paint = self.page[self.page.find("function paintHeroCurve(") :]
        paint = paint[: paint.find("\nfunction ")]
        assert "slot.source === 'live'" in paint
        assert "const wanted = wantedLiveReference();" in paint

    def test_the_live_reference_follows_the_active_bag_on_the_page(self):
        def block(name):
            start = self.page.index("function %s(" % name)
            return self.page[start : self.page.index("\n}\n", start)]

        wanted = block("wantedLiveReference")
        assert "DashboardLogic.liveReferenceId(" in wanted
        # The last bean comes second, the only argument an older cached
        # dashboard_logic.js reads, so a mixed page and script keep it.
        assert "shotMemory.last_bean, activeBag ? activeBag.name : null" in wanted
        # The loader and the painter ask the same question.
        assert "const wanted = wantedLiveReference();" in block("syncLiveReference")
        assert "const wanted = wantedLiveReference();" in block("paintHeroCurve")
        assert self.page.count("DashboardLogic.liveReferenceId(") == 1
        # render() reads the active bag before the hero curve picks a
        # reference, so a bag switch shows on the next status poll.
        assert "renderBeans(data.beans," in block("render")
        poll = block("poll")
        assert poll.index("render(data, readAt);") < poll.index(
            "await refreshHeroCurve(renderedStatus);"
        )

    def test_actions_toast_and_setting_copy(self):
        assert (
            call("logic.referenceToast({bean: ' Ethiopia  Guji '}, true)")
            == "Reference for Ethiopia Guji."
        )
        assert (
            call("logic.referenceToast({}, true)")
            == "Reference for shots with no bean."
        )
        assert (
            call("logic.referenceToast({bean: 'Kenya'}, false)") == "Reference cleared."
        )

    def test_the_toast_says_what_the_server_did(self):
        refs = {"beans": {"kenya": 5}, "default": 9, "live_overlay": True}

        def outcome(shot, set_, references):
            return call(
                "logic.referenceOutcome(%s, %s, %s)"
                % (json.dumps(shot), json.dumps(set_), json.dumps(references))
            )

        assert outcome({"id": 5, "bean": " Kenya "}, True, refs) == {
            "done": True,
            "text": "Reference for Kenya.",
        }
        assert outcome({"id": 9}, True, refs) == {
            "done": True,
            "text": "Reference for shots with no bean.",
        }
        cleared = {"beans": {}, "default": None, "live_overlay": True}
        assert outcome({"id": 5, "bean": "Kenya"}, False, cleared) == {
            "done": True,
            "text": "Reference cleared.",
        }
        # Another screen changed the bean first: the server filed shot 5
        # under that one, so Kenya still has shot 6.
        moved = {"beans": {"kenya": 6, "guji": 5}, "default": None}
        changed = {"done": False, "text": "This shot changed on another screen."}
        assert outcome({"id": 5, "bean": "Kenya"}, True, moved) == changed
        assert outcome({"id": 5, "bean": "Kenya"}, False, refs) == changed
        page = self.page
        assert "DashboardLogic.referenceOutcome(shot, !isReference, next)" in page
        assert "if (!outcome.done) shotCache.delete(shot.id);" in page

    def test_the_reference_never_holds_up_the_live_curve(self):
        page = self.page
        hero = page[page.index("async function refreshHeroCurve") :]
        hero = hero[: hero.index("\n}\n")]
        assert "await syncLiveReference" not in page
        assert "syncLiveReference();" in hero
        assert hero.index("syncLiveReference();") < hero.index("/api/shots/current")
        # A failed read is tried again after a pause; a missing shot is not.
        loader = page[page.index("async function loadLiveReference") :]
        loader = loader[: loader.index("\n}\n")]
        assert "err.status === 404" in loader
        assert "entry.retryAt = Date.now() + Math.min(30000," in loader
        assert "error.status = res.status;" in page
        # It never paints mid-refresh, when liveCurve may still be the last shot.
        assert (
            "if (liveRef === entry && entry.samples.length) repaintHeroCurve();"
            in loader
        )
        assert (
            "if (!heroRefreshing) paintHeroCurve(machineState, heroShotActive);" in page
        )
        assert hero.index("heroRefreshing = true;") < hero.index("syncLiveReference();")
        assert "heroRefreshing = false;" in hero[hero.index("finally") :]

    def test_the_shot_detail_waits_only_briefly_for_its_reference(self):
        page = self.page
        show = page[page.index("async function showShot") :]
        show = show[: show.index("\n}\n")]
        assert "const REFERENCE_WAIT_MS = 300;" in page
        assert "await Promise.race([pending, waited])" in show
        assert "paintShot(detail, shot, reference || null);" in show
        # The late reference is drawn in, unless the shot is being edited.
        late = show[show.index("const late = await pending;") :]
        assert "!editing" in late and "paintShot(detail, shot, late);" in late

    def test_an_open_edit_is_not_repainted_for_a_reference(self):
        page = self.page
        recent = page[page.index("function renderRecent") :]
        recent = recent[: recent.index("\n}\n")]
        assert (
            "const editing = document.querySelector('#shot-sheet .shot-form');"
            in recent
        )
        assert (
            "if ((referencesMoved || flagsMoved) && selectedShotId != null && !editing)"
            in recent
        )
        assert "showShot(selectedShotId, { keepEdits: true });" in recent
        # Details opened while that repaint waits on the shot or its reference
        # are not replaced either. Cancel still repaints: it is not keepEdits.
        show = page[page.index("async function showShot") :]
        show = show[: show.index("\n}\n")]
        first = show.index("paintShot(detail, shot, reference || null);")
        assert (
            "if (keepEdits && draftFor(detail, shot)) return;"
            in show[show.index("await Promise.race") : first]
        )
        # A failed repaint of the shot on screen leaves the open details
        # alone too, and reads the shot again (#163).
        failed = show[show.index("} catch (err) {") :]
        error = failed.index("paintListedShot(detail, id, 'failed');")
        assert failed.index("if (shown) {") < error
        assert failed.index("retryShot(id, failures + 1);") < error
        assert (
            "cancel.addEventListener('click', () => cancelShotForm(form, existing, shot));"
            in page
        )
        cancel = page[page.index("function cancelShotForm(") :]
        cancel = cancel[: cancel.index("\n}\n")]
        assert "showShot(shot.id);" in cancel
        # The live setting alone does not move the detail's comparison.
        apply = page[page.index("function applyReferences") :]
        apply = apply[: apply.index("\n}\n")]
        assert (
            "return JSON.stringify([chosen.beans, chosen.default]) !== detailBefore;"
            in apply
        )
        assert 'id="live-ref-switch" role="switch"' in self.page
        assert ">Reference during a shot<" in self.page
        assert "X-Espresso-Dashboard': '1'" in self.page
        assert "/reference`" in self.page
        assert "method: isReference ? 'DELETE' : 'POST'" in self.page


class TestChannelingChip:
    """Possible channeling (#149): the chip, its tip and the curve mark."""

    page = (
        Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
    ).read_text(encoding="utf-8")

    def test_a_flagged_shot_gets_the_chip_and_the_tip(self):
        note = call(
            "logic.channelingNote(%s)"
            % json.dumps({"possible_channeling": True, "channeling_at": 18.33})
        )
        assert note == {
            "label": "Possible channeling",
            "tip": "Check puck prep: distribution, tamp and dose.",
            "at": 18.33,
            "when": "at 18.3 s",
        }

    def test_an_unflagged_or_old_payload_has_no_chip(self):
        for shot in (
            None,
            {},
            {"possible_channeling": False},
            {"possible_channeling": "true", "channeling_at": 4},
        ):
            assert call("logic.channelingNote(%s)" % json.dumps(shot)) is None

    def test_a_missing_or_bad_time_keeps_the_chip_without_it(self):
        for at in (None, -1, "18"):
            body = {"possible_channeling": True, "channeling_at": at}
            note = call("logic.channelingNote(%s)" % json.dumps(body))
            assert note["label"] == "Possible channeling"
            assert note["at"] is None
            assert note["when"] == ""

    def test_the_head_chart_marks_the_moment(self):
        samples = [
            {"t": 0, "head_bar": 9},
            {"t": 15, "head_bar": 9},
            {"t": 30, "head_bar": 9},
        ]
        figure = call(
            "logic.shotChart(%s, 'head_bar', {markAt: 15})" % json.dumps(samples)
        )
        # Half way across a 320 wide chart with 6 px of padding each side.
        assert figure["mark"] == {"x": "160.0", "t": 15}
        for at in ("null", "undefined", "-1", "31", "NaN"):
            plain = call(
                "logic.shotChart(%s, 'head_bar', {markAt: %s})"
                % (json.dumps(samples), at)
            )
            assert plain["mark"] is None

    def test_the_detail_and_the_history_row_show_the_chip(self):
        page = self.page
        notes = _page_function(page, "shotNotesPanel")
        assert "shotChanneling(shot)" in notes
        assert "channelingChip(channeling, true)" in notes
        assert "tip.textContent = channeling.tip;" in notes
        panel = _page_function(page, "shotChartPanel")
        assert "channeling ? channeling.at : null" in panel
        row = page[page.index("function paintHistoryList(") :]
        row = row[: row.index("\n}\n")]
        assert "shotChanneling(shot)" in row
        assert "channelingChip(channeling, false)" in row
        assert 'class="channeling-mark"' in _page_function(page, "chartMarkup")

    def test_an_older_cached_logic_module_gives_no_chip_not_an_error(self):
        # Just after an update the page can run with the previous
        # dashboard_logic.js from the service worker cache.
        page = self.page
        assert page.count("DashboardLogic.channelingNote(") == 1
        helper = page[page.index("function shotChanneling(") :]
        helper = helper[: helper.index("\n}\n") + 2]
        script = (
            "const helper = process.argv[1];\n"
            "const build = logic => new Function('DashboardLogic',"
            " helper + '; return shotChanneling;')(logic);\n"
            "const flagged = {possible_channeling: true, channeling_at: 18.33};\n"
            "const current = build(require(process.argv[2]))(flagged);\n"
            "const older = build({})(flagged);\n"
            "process.stdout.write(JSON.stringify([current, older]));\n"
        )
        result = subprocess.run(
            ["node", "-e", script, helper, str(LOGIC)],
            check=True,
            capture_output=True,
            text=True,
        )
        current, older = json.loads(result.stdout)
        assert current["label"] == "Possible channeling"
        assert older is None

    def test_a_changed_flag_repaints_the_row_and_drops_the_cached_detail(self):
        # Other thresholds after a restart change the flag on a saved shot.
        page = self.page
        recent = page[page.index("function renderRecent(") :]
        recent = recent[: recent.index("\n}\n")]
        meta = recent[recent.index("const historySigNext") :]
        meta = meta[: meta.index(";")]
        assert "possible_channeling" not in meta
        flags = recent[recent.index("const flagsSigNext") :]
        flags = flags[: flags.index(";")]
        assert "shot.possible_channeling, shot.channeling_at" in flags
        # Only the flag changed: the rows repaint, the stale detail goes,
        # and the open shot repaints only as a background repaint, never
        # over details being edited.
        same = recent[recent.index("if (historySigNext === historySig) {") :]
        same = same[: same.index("\n    return;\n  }")]
        assert same.index("dropStaleFlags(recent);") < same.index("paintHistoryList();")
        assert (
            "(referencesMoved || flagsMoved) && selectedShotId != null && !editing"
            in same
        )
        assert "showShot(selectedShotId, { keepEdits: true });" in same
        # Other changes too: the cache is checked before the open shot repaints.
        moved = recent[recent.index("historySig = historySigNext;") :]
        assert moved.index("dropStaleFlags(recent);") < moved.index("showShot(")
        drop = page[page.index("function dropStaleFlags(") :]
        drop = drop[: drop.index("\n}\n")]
        assert "cached.possible_channeling !== shot.possible_channeling" in drop
        assert "cached.channeling_at !== shot.channeling_at" in drop
        assert "shotCache.delete(shot.id);" in drop

    def test_the_chip_is_not_colour_alone_and_uses_the_notice_tokens(self):
        page = self.page
        chip = page[page.index("function channelingChip(") :]
        chip = chip[: chip.index("\n}\n")]
        # A warning mark and words, and the tip in the title.
        assert 'class="channeling-icon"' in chip
        assert "note.label" in chip
        assert "chip.title = `${note.label}. ${note.tip}`;" in chip
        rule = page[page.index("  .channeling-chip {") :]
        rule = rule[: rule.index("}")]
        assert "background: var(--notice-bg);" in rule
        assert "border: 1px solid var(--notice);" in rule
        assert "color: var(--ink);" in rule
        mark = page[page.index("  .curve .channeling-mark {") :]
        mark = mark[: mark.index("}")]
        assert "stroke-dasharray" in mark


PAGE = Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"

# The page's own history and shot detail code, run in node against a
# stand-in sheet, fetch and timers. Only the painting of a detail and the
# opening of the screen around it are stubbed: a painted sheet reads
# "painted <id> <grind>", or "loading <id>" and "failed <id>" without a curve.
SHEET_FUNCTIONS = (
    "renderRecent",
    "shotFormSig",
    "draftFor",
    "dropStaleFlags",
    "applyReferences",
    "loadShot",
    "referenceShotFor",
    "openShotScreen",
    "closeShotScreen",
    "leaveMissingShot",
    "stepShot",
    "paintListedShot",
    "showShot",
    "retryShot",
    "cancelShotForm",
    "toggleReference",
)

SHEET_HARNESS = r"""
const DashboardLogic = require(/*LOGIC*/);
const out = {};
(async () => {
  // Every change to the sheet's HTML, in order.
  const writes = [];
  function element(id) {
    let html = '';
    let open = false;
    return {
      id: id, hidden: false, className: '', dataset: {}, textContent: '',
      painted: null, openedOn: null,
      // Opened on the shot painted then, as openShotForm stamps the form.
      get formOpen() { return open; },
      set formOpen(value) {
        open = value;
        if (value) this.openedOn = this.painted;
      },
      get innerHTML() { return html; },
      set innerHTML(value) {
        html = value;
        this.formOpen = false;
        if (id === 'shot-sheet') writes.push(value);
      },
      querySelector(selector) {
        if (selector !== '.shot-form' || !this.formOpen) return null;
        return { dataset: { shot: shotFormSig(this.openedOn) } };
      },
    };
  }
  const elements = {};
  const document = {
    getElementById: id => elements[id] || (elements[id] = element(id)),
    querySelector: selector => (selector === '#shot-sheet .shot-form'
      ? document.getElementById('shot-sheet').querySelector('.shot-form')
      : null),
  };
  const sheet = document.getElementById('shot-sheet');
  // The open form, as openShotForm leaves it in the sheet.
  const form = {
    get isConnected() { return sheet.formOpen; },
    replaceWith() { sheet.formOpen = false; },
  };
  function paintShot(detail, shot, reference, state) {
    if (state) delete detail.dataset.shotId;
    else detail.dataset.shotId = String(shot.id);
    detail.innerHTML = state ? `${state} ${shot.id}` : `painted ${shot.id} ${shot.grind}`;
    detail.painted = state ? null : shot;
  }
  // The screen around the sheet: open or not, and the last toast.
  let screenOpen = false;
  function showShotSheet() { screenOpen = true; }
  function hideShotSheet() { screenOpen = false; }
  const toasts = [];
  function showToast(text) { toasts.push(text); }
  function syncShotActions() {}
  function focusShotEdit() {}
  function paintHistoryNote() {}
  function paintRecentTiles() {}
  function paintHistoryList() {}
  function paintLiveRefSwitch() {}
  function bindShotShare() {}

  // Each read of /api/shots/<id> asks `serve` for its answer.
  const reads = [];
  let serve = () => offline();
  async function fetch(url) {
    reads.push(url);
    const answer = await serve(url);
    if (answer instanceof Error) throw answer;
    return { ok: answer.ok, status: answer.status, json: async () => answer.body };
  }
  const answer = body => ({ ok: true, status: 200, body: body });
  const offline = () => new TypeError('Failed to fetch');
  const broken = () => ({ ok: false, status: 500, body: null });

  // Timers run only when a scenario runs them.
  let timers = [];
  let timerSeq = 0;
  function setTimeout(fn, ms) {
    timerSeq += 1;
    timers.push({ id: timerSeq, fn: fn, ms: ms });
    return timerSeq;
  }
  function clearTimeout(id) { timers = timers.filter(timer => timer.id !== id); }
  const settle = async () => {
    for (let i = 0; i < 20; i += 1) await new Promise(resolve => setImmediate(resolve));
  };
  // Retries waiting, by delay. The short wait for a reference is not one.
  const retries = () => timers
    .filter(timer => timer.ms !== REFERENCE_WAIT_MS).map(timer => timer.ms);
  async function runRetries() {
    const due = timers.filter(timer => timer.ms !== REFERENCE_WAIT_MS);
    timers = timers.filter(timer => timer.ms === REFERENCE_WAIT_MS);
    due.forEach(timer => timer.fn());
    await settle();
  }

  let pullsSig = '';
  let shotMemory = {};
  let memoryClock = 0;
  let memoryAt = 0;
  let historySig = '';
  let flagsSig = '';
  let historyShots = [];
  let historyChanges = 0;
  let selectedShotId = null;
  const shotCache = new Map();
  let shotLoadToken = 0;
  let shotRetryTimer = null;
  let shotScrub = null;
  // A move another phone made reads the bag list again: not followed here.
  let beanWriteEpoch = 0;
  function loadBeans() {}
  const NO_REFERENCES = { beans: {}, default: null, live_overlay: true };
  let references = NO_REFERENCES;
  let referencesSig = JSON.stringify(NO_REFERENCES);
  const REFERENCE_WAIT_MS = 300;

  /*PAGE*/

  const summary = fields => Object.assign({
    id: 5, started_at: '2026-12-18T08:00:00', seconds: 27, ml: 36, dose: 18,
    bean: 'Kenya', grind: '12', note: '', rating: null,
    possible_channeling: false, channeling_at: null,
  }, fields);
  const full = fields => Object.assign(summary(fields), { samples: [] });
  const poll = (recent, refs) => renderRecent({
    recent: recent, count: recent.length, references: refs,
  });
  // Shot 5 open and painted from a good read.
  async function openShot() {
    poll([summary({})]);
    serve = () => answer(full({}));
    openShotScreen(5);
    await settle();
    writes.length = 0;
    reads.length = 0;
  }

  /*SCENARIO*/
})().then(
  () => process.stdout.write(JSON.stringify(out)),
  error => { console.error(error); process.exit(1); },
);
"""

READING = "loading 5"
LOAD_ERROR = "failed 5"


def _page_function(page, name):
    for head in ("\nasync function %s(" % name, "\nfunction %s(" % name):
        start = page.find(head)
        if start >= 0:
            return page[start + 1 : page.index("\n}\n", start) + 2]
    raise AssertionError("index.html has no function %s" % name)


def run_sheet(scenario):
    """Run `scenario` against the page's history code; return its `out`."""
    page = PAGE.read_text(encoding="utf-8")
    code = "\n".join(_page_function(page, name) for name in SHEET_FUNCTIONS)
    script = (
        SHEET_HARNESS.replace("/*SCENARIO*/", scenario)
        .replace("/*LOGIC*/", json.dumps(str(LOGIC)))
        .replace("/*PAGE*/", code)
    )
    return run_node(script)


class TestShotSheet:
    """Issue 36: one shot, full screen, with one combined chart."""

    page = PAGE.read_text(encoding="utf-8")
    SHOT = {
        "id": 5,
        "seconds": 27.4,
        "ml": 36.2,
        "dose": 18,
        "peak_head_bar": 9.21,
        "peak_flow_mls": 2.4,
    }
    SAMPLES = [
        {"t": 0, "head_bar": 0, "boiler_bar": 1.2, "flow_mls": 0},
        {"t": 10, "head_bar": 9, "boiler_bar": 1.2, "flow_mls": 2},
        {"t": 10.3, "head_bar": 9.2, "boiler_bar": 1.2, "flow_mls": 1.8},
        {"t": 20, "head_bar": 6, "boiler_bar": None, "flow_mls": None},
    ]

    def _figures(self, **fields):
        shot = dict(self.SHOT, **fields)
        return call("logic.shotSheetFigures(%s, 25, 30)" % json.dumps(shot))

    def _chart(self, samples, **options):
        return call(
            "logic.shotSheetChart(%s, %s)" % (json.dumps(samples), json.dumps(options))
        )

    def test_the_figures_with_and_without_a_scale(self):
        plain = self._figures()
        assert plain["time"] == "27.4 s"
        assert plain["verdict"] == {"key": "good", "label": "On target"}
        assert plain["tiles"] == [
            {"label": "Dose", "text": "18 g"},
            {"label": "Yield", "text": "36.2 ml"},
            # ml is not a weight, so this is not written as 1:2.
            {"label": "Ratio", "text": "18 g : 36.2 ml"},
            {"label": "Peak", "text": "9.2 bar"},
        ]
        scale = self._figures(yield_g=37.0, brew_ratio=2.06)
        assert (scale["yield"], scale["ratio"]) == ("37 g", "1:2.1")
        no_dose = self._figures(yield_g=37.0, dose=None)
        assert (no_dose["yield"], no_dose["ratio"]) == ("37 g", "—")

    def test_missing_and_suspect_figures_keep_their_places(self):
        bare = call("logic.shotSheetFigures({}, 25, 30)")
        assert [tile["text"] for tile in bare["tiles"]] == ["—"] * 4
        assert bare["verdict"] is None
        suspect = self._figures(volume_suspect=True)
        assert (suspect["yield"], suspect["ratio"]) == ("?", "?")
        assert suspect["verdict"] is None
        rows = call("logic.shotSheetRows({bean: ' Kenya ', rating: 9})")
        assert rows == [
            {"label": "Bean", "text": "Kenya"},
            {"label": "Grind", "text": "—"},
            {"label": "Rating", "text": "—"},
            {"label": "Note", "text": "—"},
        ]

    def test_previous_is_the_older_shot(self):
        shots = "[{id: 9}, {id: 7}, {id: 4}]"
        assert call("logic.shotNeighbours(%s, 7)" % shots) == {"previous": 4, "next": 9}
        assert call("logic.shotNeighbours(%s, 9)" % shots)["next"] is None
        assert call("logic.shotNeighbours(%s, 4)" % shots)["previous"] is None
        gone = {"previous": None, "next": None}
        assert call("logic.shotNeighbours(%s, 5)" % shots) == gone

    def test_pressure_and_flow_share_the_time_axis_on_their_own_scales(self):
        chart = self._chart(self.SAMPLES, windowLow=25, windowHigh=30)
        # A 20 s shot still shows the whole target window.
        assert chart["tMax"] == 32
        assert chart["window"] == {"from": 25 / 32, "to": 30 / 32}
        assert [tick["value"] for tick in chart["barTicks"]] == [0, 3, 6, 9, 12]
        assert [tick["value"] for tick in chart["flowTicks"]] == [0, 1, 2, 3, 4]
        assert [tick["value"] for tick in chart["timeTicks"]] == [0, 10, 20, 30]
        head = _path_points(chart["head"])
        flow = _path_points(chart["flow"])
        # 9 of 12 bar and 2 of 4 ml/s, both 10 s in.
        assert head[1] == (312.5, 250.0)
        assert flow[1] == (312.5, 500.0)
        assert head[-1] == (625.0, 500.0)
        assert chart["guide"] == 0.25

    def test_a_saved_peak_and_the_reference_lift_the_scale(self):
        ref = [{"t": 0, "head_bar": 8, "flow_mls": 1}, {"t": 38, "head_bar": 8}]
        chart = self._chart(self.SAMPLES, peakHead=12.4, peakFlow=6, refSamples=ref)
        assert (chart["barMax"], chart["flowMax"], chart["tMax"]) == (16, 8, 38)
        assert _path_points(chart["refHead"])[-1] == (1000.0, 500.0)
        # One flow reading is a dot, not nothing.
        assert len(_path_points(chart["refFlow"])) == 2
        assert self._chart(self.SAMPLES)["refHead"] == ""

    def test_the_channeling_mark_sits_on_the_time_axis(self):
        assert self._chart(self.SAMPLES, markAt=16)["mark"] == 0.5
        for at in (None, -1, 99):
            assert self._chart(self.SAMPLES, markAt=at)["mark"] is None

    def test_scrubbing_reads_the_nearest_sample(self):
        samples = json.dumps(self.SAMPLES)

        def read(t, suspect="false"):
            return call(
                "logic.shotReadingText(logic.shotReadingAt(%s, %s), %s)"
                % (samples, t, suspect)
            )

        assert read(9) == "10.0 s · 9.0 bar · 2.0 ml/s · boiler 1.2 bar"
        assert read(-4).startswith("0.0 s")
        assert read(99) == "20.0 s · 6.0 bar · — ml/s"
        assert "? ml/s" in read(9, "true")
        assert call("logic.shotReadingAt([], 3)") is None

    def test_the_keys_step_through_the_readings(self):
        samples = json.dumps(self.SAMPLES)

        def step(t, key):
            return call(
                "logic.shotScrubKey(%s, %s, '%s')" % (samples, json.dumps(t), key)
            )

        assert step(None, "ArrowRight") == 0
        # Across a gap, to the next reading rather than nowhere.
        assert step(0, "ArrowRight") == 10
        assert step(10, "ArrowRight") == 20
        assert step(20, "ArrowRight") == 20
        assert step(20, "ArrowLeft") == 10.3
        assert step(10, "PageDown") == 0
        assert (step(10, "Home"), step(10, "End")) == (0, 20)
        assert step(10, "Tab") is None

    def test_the_chart_in_words(self):
        text = call(
            "logic.shotChartSummary(%s, %s, {windowLow: 25, windowHigh: 30,"
            " markAt: 15.1, reference: true})"
            % (json.dumps(self.SHOT), json.dumps(self.SAMPLES))
        )
        assert text == (
            "Pressure and flow over 20.0 seconds. "
            "Pressure peaks at 9.2 bar, 10.3 s in. Flow peaks at 2.0 ml/s, 10.0 s in. "
            "The shot ended inside the target window, 25 to 30 seconds. "
            "Possible channeling marked at 15.1 s. "
            "The reference shot is shown as dashed lines."
        )
        assert call("logic.shotChartSummary({}, [], {})") == ""

    def test_stepping_between_shots(self):
        out = run_sheet(
            """
          poll([summary({ id: 6 }), summary({}), summary({ id: 4 })]);
          serve = url => answer(full({ id: Number(url.split('/').pop()) }));
          openShotScreen(5);
          await settle();
          shotScrub = { id: 5, t: 3 };
          stepShot('previous');
          await settle();
          out.previous = [sheet.innerHTML, selectedShotId, shotScrub];
          stepShot('previous');
          out.oldest = selectedShotId;
          stepShot('next');
          stepShot('next');
          await settle();
          out.next = sheet.innerHTML;
          // Not away from a form being edited.
          sheet.formOpen = true;
          stepShot('previous');
          out.editing = selectedShotId;
        """
        )
        assert out["previous"] == ["painted 4 12", 4, None]
        assert out["oldest"] == 4
        assert out["next"] == "painted 6 12"
        assert out["editing"] == 6

    def test_closing_leaves_nothing_behind(self):
        out = run_sheet(
            """
          poll([summary({})]);
          let release;
          serve = () => new Promise(resolve => { release = () => resolve(answer(full({}))); });
          openShotScreen(5);
          out.open = screenOpen;
          closeShotScreen();
          release();
          await settle();
          out.closed = [screenOpen, sheet.innerHTML, selectedShotId];
        """
        )
        assert out == {"open": True, "closed": [False, "", None]}

    def test_a_shot_that_left_the_list_closes_the_sheet(self):
        out = run_sheet(
            """
          await openShot();
          poll([summary({ id: 6 })]);
          out.gone = [screenOpen, selectedShotId, toasts.slice()];
          poll([]);
          out.toasts = toasts.length;
        """
        )
        said = ["This shot is no longer in the list."]
        assert out == {"gone": [False, None, said], "toasts": 1}

    def test_every_control_has_a_fixed_place(self):
        screen = self.page[self.page.index('id="shot-screen"') :]
        screen = screen[: screen.index('id="settings-screen"')]
        assert 'role="dialog" aria-modal="true" aria-labelledby="shot-title"' in screen
        bar = screen[screen.index('class="shot-bar"') :]
        for name in ("shot-edit", "shot-reference", "shot-share", "shot-visualizer"):
            assert re.search(r'id="%s" disabled>' % name, bar)
        # Outside the part that scrolls.
        assert screen.index('id="shot-sheet"') < screen.index('class="shot-bar"')
        assert "Reading the curve" not in self.page
        assert "scrollIntoView" not in _page_function(self.page, "openShotScreen")
        opened = _page_function(self.page, "showShotSheet")
        assert "focus({ preventScroll: true })" in opened
        plot = _page_function(self.page, "shotChartPanel")
        assert "role: 'slider'" in plot
        assert "'aria-describedby': 'shot-chart-summary'" in plot

    def test_a_suspect_shot_does_not_dim_its_reference(self):
        assert ".flow-unreliable .flow:not(.ref) { opacity" in self.page
        assert ".flow-unreliable .flow {" not in self.page
        assert ".curve .ref.unreliable { opacity" in self.page

    def test_the_focus_is_never_lost_or_hidden(self):
        assert ".shot-form:focus-visible," in self.page
        assert ".shot-form:focus { outline: none" not in self.page
        # The page's own close, with only the elements in `shown` on screen.
        script = (
            _page_function(self.page, "shotOpenerElement")
            + _page_function(self.page, "hideShotSheet")
            + """
let shotOpener = null;
let focused = null;
const window = { scrollBy() {} };
function releaseSettingsBackground() {}
function close(shown) {
  shotOpener = { list: 'recent-tiles', id: '5', top: 0 };
  focused = null;
  const at = selector => ({
    getClientRects: () => [1], getBoundingClientRect: () => ({ top: 0 }),
    focus() { focused = selector; },
  });
  globalThis.document = {
    getElementById: () => ({ hidden: false, scrollBy() {} }),
    documentElement: { classList: { remove() {} } },
    querySelector: selector => (shown.includes(selector) ? at(selector) : null),
  };
  hideShotSheet();
  return focused;
}
const tile = '#recent-tiles [data-shot-id="5"]';
const row = '#history-list [data-shot-id="5"]';
process.stdout.write(JSON.stringify([
  close([tile, row, '#all-shots']), close([row, '#all-shots']),
  close(['#all-shots', '#recent-tiles .recent-tile']), close(['#recent-tiles .recent-tile']),
]));
"""
        )
        assert run_node(script) == [
            '#recent-tiles [data-shot-id="5"]',
            '#history-list [data-shot-id="5"]',
            "#all-shots",
            "#recent-tiles .recent-tile",
        ]

    def test_closing_puts_the_row_back_where_it_was(self):
        # The row was at 100 and a new shot pushed it to 160. `room` is how
        # far the card can scroll: all the way on a wide screen, not at all
        # on a phone.
        script = (
            _page_function(self.page, "shotOpenerElement")
            + _page_function(self.page, "hideShotSheet")
            + """
let shotOpener = null;
let top = 0;
let pageBy = 0;
const window = { scrollBy(x, y) { pageBy += y; top -= y; } };
function releaseSettingsBackground() {}
function close(room) {
  shotOpener = { list: 'history-list', id: '5', top: 100 };
  top = 160;
  pageBy = 0;
  let cardBy = 0;
  const card = { scrollBy(x, y) { cardBy = Math.min(room, y); top -= cardBy; } };
  globalThis.document = {
    getElementById: id => (id === 'pulls-body' ? card : { hidden: false }),
    documentElement: { classList: { remove() {} } },
    querySelector: () => ({
      getClientRects: () => [1], getBoundingClientRect: () => ({ top: top }), focus() {},
    }),
  };
  hideShotSheet();
  return [top, cardBy, pageBy];
}
process.stdout.write(JSON.stringify([close(500), close(0)]));
"""
        )
        assert run_node(script) == [[100, 60, 0], [100, 0, 60]]

    def test_a_shot_off_the_list_closes_over_the_new_rows(self):
        # The focus goes to a row on closing, so the old ones must be gone.
        out = run_sheet(
            """
  const rows = document.getElementById('history-list');
  paintHistoryList = () => { rows.innerHTML = historyShots.map(shot => shot.id).join(); };
  hideShotSheet = () => { out.closedOver.push(rows.innerHTML); };
  out.closedOver = [];
  await openShot();
  poll([summary({ id: 6 })]);
  await openShot();
  poll([]);
            """
        )
        assert out["closedOver"] == ["6", ""]

    def test_one_reading_alone_is_drawn_as_a_visible_dot(self):
        ref = [{"t": 0, "head_bar": 8, "flow_mls": 1}]
        script = (
            _page_function(self.page, "chartMarkup")
            + "const logic = require(%s);" % json.dumps(str(LOGIC))
            + "const figure = logic.shotSheetChart(%s, {refSamples: %s});"
            % (json.dumps(self.SAMPLES), json.dumps(ref))
            + "process.stdout.write(JSON.stringify(chartMarkup(figure)"
            '.match(/<path class="[^"]+/g).map(tag => tag.slice(13))));'
        )
        # Only the lines with a single reading: a dash has nothing to follow.
        assert run_node(script) == [
            "ref flow dot",
            "ref dot",
            "flow fill",
            "flow line",
            "boiler line",
            "head line",
        ]
        rule = _css_rule(self.page, ".curve .line.dot")
        assert "stroke-dasharray: none" in rule
        assert "stroke-linecap: round" in rule
        # As specific as the dotted boiler rule, so it has to come later.
        dot = self.page.index("  .curve .ref.dot,\n  .curve .line.dot {")
        assert dot > self.page.index("  .curve .boiler.line { stroke-width")

    def test_a_late_reference_change_repaints_the_shot_stepped_to(self):
        scenario = """
  const five = summary({});
  const six = summary({ id: 6 });
  poll([six, five]);
  serve = url => answer(full({ id: Number(url.split('/').pop()) }));
  openShotScreen(5);
  await settle();
  let reply;
  serve = () => new Promise(resolve => { reply = resolve; });
  const change = toggleReference(five, false, {});
  await settle();
  serve = url => answer(full({ id: Number(url.split('/').pop()) }));
  stepShot('next');
  await settle();
  writes.length = 0;
  sheet.formOpen = /*FORM*/;
  reply(answer({ beans: { kenya: 5 }, default: null, live_overlay: true }));
  await change;
  await settle();
  out.selected = selectedShotId;
  out.writes = writes;
        """
        out = run_sheet(scenario.replace("/*FORM*/", "false"))
        assert out == {"selected": 6, "writes": ["painted 6 12"]}
        # Details being edited there are left alone.
        out = run_sheet(scenario.replace("/*FORM*/", "true"))
        assert out == {"selected": 6, "writes": []}

    def test_a_reference_change_leaves_details_being_edited_alone(self):
        scenario = """
  const five = summary({});
  poll([five]);
  serve = () => answer(full({}));
  openShotScreen(5);
  await settle();
  let reply;
  serve = () => new Promise(resolve => { reply = resolve; });
  const change = toggleReference(five, false, {});
  await settle();
  serve = () => answer(full({}));
  writes.length = 0;
  sheet.formOpen = /*FORM*/;
  reply(/*REPLY*/);
  await change;
  await settle();
  out.writes = writes;
  out.editing = sheet.formOpen;
        """
        saved = "answer({ beans: { kenya: 5 }, default: null, live_overlay: true })"
        for reply in (saved, "{ ok: false, status: 500 }"):
            asked = scenario.replace("/*REPLY*/", reply)
            out = run_sheet(asked.replace("/*FORM*/", "true"))
            assert out == {"writes": [], "editing": True}
            out = run_sheet(asked.replace("/*FORM*/", "false"))
            assert out == {"writes": ["painted 5 12"], "editing": False}

    def test_the_reload_button_keeps_the_focus_over_a_repaint(self):
        script = (
            _page_function(self.page, "paintShot")
            + """
let focused = null;
const button = { focus() { focused = 'reload'; } };
const title = {};
const document = { activeElement: null, getElementById: () => title };
const shotWhen = () => '';
const sheetLogicReady = () => false;
const shotPanel = () => ({ append() {}, querySelector: () => button });
const emptyChart = () => ({});
function bindShotShare() {}
function syncShotActions() {}
function paint(had) {
  focused = null;
  document.activeElement = { classList: { contains: () => false } };
  paintShot({ contains: () => had, dataset: {}, replaceChildren() {}, append() {} }, {});
  return focused;
}
process.stdout.write(JSON.stringify([paint(true), paint(false)]));
"""
        )
        assert run_node(script) == ["reload", None]

    def test_an_older_cached_script_asks_for_a_reload(self):
        ready = _page_function(self.page, "sheetLogicReady")
        names = re.findall(r"'(shot\w+)'", ready)
        assert names
        assert all(call("typeof logic.%s" % name) == "function" for name in names)
        paint = _page_function(self.page, "paintShot")
        assert paint.index("if (!usable) {") < paint.index("shotSheetRows(")
        used = set(
            re.findall(
                r"DashboardLogic\.(shot(?:Sheet|Scrub|Reading|Chart|Neigh)\w*)",
                self.page,
            )
        )
        assert used <= set(names)


class TestShotDetailRefresh:
    """Issue 163: a failed background refresh keeps the readable detail."""

    page = PAGE.read_text(encoding="utf-8")

    def test_the_harness_matches_the_page(self):
        page = self.page
        assert "const REFERENCE_WAIT_MS = 300;" in page
        assert "let shotLoadToken = 0;\nlet shotRetryTimer = null;\n" in page
        assert "showShot(selectedShotId, { keepEdits: !drafting });" in page
        assert "showShot(selectedShotId, { keepEdits: true });" in page

    def test_opening_a_shot_from_the_list_paints_it(self):
        out = run_sheet(
            """
          poll([summary({})]);
          serve = () => answer(full({}));
          openShotScreen(5);
          out.reading = sheet.innerHTML;
          await settle();
          out.sheet = sheet.innerHTML;
          out.writes = writes;
          out.reads = reads;
          out.retries = retries();
        """
        )
        assert out["reading"] == READING
        assert out["sheet"] == "painted 5 12"
        assert out["writes"] == [READING, "painted 5 12"]
        assert out["reads"] == ["/api/shots/5"]
        assert out["retries"] == []

    def test_a_status_read_older_than_the_remembered_values_leaves_them(self):
        # Each status read takes a tick when it starts; a save's answer
        # takes one when it is put in. renderRecent puts the status's
        # remembered dose and bean in only from a read newer than those.
        out = run_sheet(
            """
          const status = (bean, dose) => ({
            recent: [summary({})], count: 1, last_bean: bean, last_dose: dose,
          });
          const memory = () => Object.assign({}, shotMemory);
          renderRecent(status('Kenya', 18), ++memoryClock);
          out.first = memory();
          // A read starts, then a save's answer is put in, as
          // saveShotDetails does, then the read answers.
          const before = ++memoryClock;
          Object.assign(shotMemory, { last_bean: 'Guji', last_dose: 19 });
          memoryAt = ++memoryClock;
          renderRecent(status('Kenya', 18), before);
          out.afterSave = memory();
          // Two reads out: the later one answers first.
          const earlier = ++memoryClock;
          const later = ++memoryClock;
          renderRecent(status('Sidamo', 18.5), later);
          renderRecent(status('Kenya', 18), earlier);
          out.laterFirst = memory();
          // In order: each is put in.
          const one = ++memoryClock;
          const two = ++memoryClock;
          renderRecent(status('Kenya', 18), one);
          out.inOrderOne = memory();
          renderRecent(status('Yirga', 20), two);
          out.inOrderTwo = memory();
          // A call with no tick counts as a read that started now.
          renderRecent(status('Huila', 17));
          out.noTick = memory();
        """
        )
        assert out["first"] == {"last_dose": 18, "last_bean": "Kenya"}
        assert out["afterSave"] == {"last_dose": 19, "last_bean": "Guji"}
        assert out["laterFirst"] == {"last_dose": 18.5, "last_bean": "Sidamo"}
        assert out["inOrderOne"] == {"last_dose": 18, "last_bean": "Kenya"}
        assert out["inOrderTwo"] == {"last_dose": 20, "last_bean": "Yirga"}
        assert out["noTick"] == {"last_dose": 17, "last_bean": "Huila"}
        # Every status read takes its tick before it asks, and hands it on.
        page = self.page
        for head in ("async function poll(", "async function refreshStatus("):
            body = _page_function(page, head[head.index("function ") + 9 : -1])
            assert (
                body.index("const readAt = nextRead();")
                < body.index("fetch('/api/status'")
                < body.index(", readAt);")
            )
        assert "  renderRecent(data.shots, readAt);\n" in _page_function(page, "render")

    def test_a_failed_refresh_from_the_history_change_keeps_the_detail(self):
        # A clock step re-stamps the shot: the history moved and the cached
        # read is dropped, so the open shot is read again, and that fails.
        out = run_sheet(
            """
          await openShot();
          serve = () => offline();
          poll([summary({ started_at: '2026-12-18T08:00:05' })]);
          await settle();
          out.reads = reads;
          out.sheet = sheet.innerHTML;
          out.shotId = sheet.dataset.shotId ?? null;
          out.hidden = sheet.hidden;
          out.writes = writes;
          out.retries = retries();
        """
        )
        assert out["reads"] == ["/api/shots/5"]
        assert out["sheet"] == "painted 5 12"
        assert out["shotId"] == "5"
        assert out["hidden"] is False
        assert out["writes"] == []
        assert out["retries"] == [2000]

    @pytest.mark.parametrize("change", ["flag", "reference"])
    def test_a_failed_refresh_from_the_references_change_keeps_the_detail(self, change):
        # The background repaint with keepEdits: a channeling flag that
        # changed drops the cached read; a reference saved under another
        # bean does the same before the poll brings the new references.
        trigger = {
            "flag": "poll([summary({ possible_channeling: true, channeling_at: 18.3 })]);",
            "reference": (
                "shotCache.delete(5);"
                "poll([summary({})], { beans: { kenya: 9 }, default: null });"
            ),
        }[change]
        out = run_sheet(
            """
          await openShot();
          serve = () => broken();
          %s
          await settle();
          out.reads = reads;
          out.sheet = sheet.innerHTML;
          out.writes = writes;
          out.retries = retries();
        """
            % trigger
        )
        assert out["reads"] == ["/api/shots/5"]
        assert out["sheet"] == "painted 5 12"
        assert out["writes"] == []
        assert out["retries"] == [2000]

    def test_the_retry_reads_the_shot_again_without_clearing_it(self):
        out = run_sheet(
            """
          await openShot();
          serve = () => offline();
          poll([summary({ started_at: '2026-12-18T08:00:05' })]);
          await settle();
          // Still failing: the detail stays and the pause doubles, to 30 s.
          out.waits = [retries()];
          for (let i = 0; i < 5; i += 1) {
            await runRetries();
            out.waits.push(retries());
          }
          out.failing = { sheet: sheet.innerHTML, writes: writes.slice() };
          out.readsWhileFailing = reads.length;
          // It reads: the new detail replaces the old in one paint.
          serve = () => answer(full({ started_at: '2026-12-18T08:00:05', grind: '11' }));
          await runRetries();
          out.sheet = sheet.innerHTML;
          out.writes = writes;
          out.reads = reads.length;
          out.retries = retries();
        """
        )
        assert out["waits"] == [[2000], [4000], [8000], [16000], [30000], [30000]]
        assert out["failing"] == {"sheet": "painted 5 12", "writes": []}
        assert out["readsWhileFailing"] == 6
        assert out["sheet"] == "painted 5 11"
        assert out["writes"] == ["painted 5 11"]
        assert READING not in out["writes"]
        assert LOAD_ERROR not in out["writes"]
        assert out["reads"] == 7
        assert out["retries"] == []

    def test_leaving_the_shot_ends_the_retries(self):
        closed = run_sheet(
            """
          await openShot();
          serve = () => offline();
          poll([summary({ started_at: '2026-12-18T08:00:05' })]);
          await settle();
          out.waiting = retries();
          closeShotScreen();
          await runRetries();
          out.reads = reads;
          out.retries = retries();
        """
        )
        # Closed while a retry waits: the retry reads nothing.
        assert closed == {
            "waiting": [2000],
            "reads": ["/api/shots/5"],
            "retries": [],
        }
        other = run_sheet(
            """
          await openShot();
          serve = () => offline();
          poll([summary({ started_at: '2026-12-18T08:00:05' }), summary({ id: 6 })]);
          await settle();
          out.waiting = retries();
          serve = () => answer(full({ id: 6 }));
          openShotScreen(6);
          out.afterOpen = retries();
          await settle();
          await runRetries();
          out.sheet = sheet.innerHTML;
          out.reads = reads;
        """
        )
        # Another shot opened while a retry waits replaces it.
        assert other == {
            "waiting": [2000],
            "afterOpen": [],
            "sheet": "painted 6 12",
            "reads": ["/api/shots/5", "/api/shots/6"],
        }

    def test_an_open_form_is_not_replaced_by_the_error(self):
        out = run_sheet(
            """
          await openShot();
          // Details opened while the background repaint reads the shot.
          let fail;
          serve = () => new Promise(resolve => { fail = () => resolve(offline()); });
          poll([summary({ possible_channeling: true, channeling_at: 18.3 })]);
          await settle();
          sheet.formOpen = true;
          fail();
          await settle();
          out.keepEdits = {
            form: sheet.formOpen, writes: writes.slice(), retries: retries(),
          };
          // The retry reads the shot but leaves the form for Save or Cancel.
          serve = () => answer(full({ possible_channeling: true, channeling_at: 18.3 }));
          await runRetries();
          out.retried = {
            form: sheet.formOpen, writes: writes.slice(), retries: retries(),
            cached: shotCache.has(5),
          };

          // The history-change repaint is not keepEdits; a failed one still
          // leaves a form that was open before it started.
          serve = () => offline();
          poll([summary({
            possible_channeling: true, channeling_at: 18.3,
            started_at: '2026-12-18T08:00:05',
          })]);
          await settle();
          out.history = {
            form: sheet.formOpen, writes: writes.slice(), retries: retries(),
          };
        """
        )
        assert out["keepEdits"] == {"form": True, "writes": [], "retries": [2000]}
        assert out["retried"] == {
            "form": True,
            "writes": [],
            "retries": [],
            "cached": True,
        }
        assert out["history"] == {"form": True, "writes": [], "retries": [2000]}

    def test_a_retry_that_finds_the_shot_read_leaves_the_form(self):
        # While the retry waits, the live reference reads the same shot, so
        # the retry finds it cached; the form opened meanwhile stays.
        out = run_sheet(
            """
          await openShot();
          serve = () => offline();
          poll([summary({ possible_channeling: true, channeling_at: 18.3 })]);
          await settle();
          sheet.formOpen = true;
          serve = () => answer(full({ possible_channeling: true, channeling_at: 18.3 }));
          await loadShot(5);
          reads.length = 0;
          await runRetries();
          out.form = sheet.formOpen;
          out.writes = writes;
          out.reads = reads;
          out.retries = retries();
        """
        )
        assert out == {"form": True, "writes": [], "reads": [], "retries": []}

    def test_cancel_closes_the_form_when_the_shot_cannot_be_read(self):
        # A failed refresh dropped the cached read; Cancel's own read fails
        # too. The form still closes, back to the details it replaced.
        out = run_sheet(
            """
          await openShot();
          serve = () => offline();
          poll([summary({ possible_channeling: true, channeling_at: 18.3 })]);
          await settle();
          sheet.formOpen = true;
          cancelShotForm(form, {}, { id: 5 });
          out.reading = { form: sheet.formOpen, sheet: sheet.innerHTML };
          await settle();
          out.failed = {
            form: sheet.formOpen, sheet: sheet.innerHTML, writes: writes.slice(),
            retries: retries(),
          };
          serve = () => answer(full({
            possible_channeling: true, channeling_at: 18.3, grind: '11',
          }));
          await runRetries();
          out.sheet = sheet.innerHTML;
          out.reads = reads.length;
        """
        )
        assert out["reading"] == {"form": False, "sheet": "painted 5 12"}
        assert out["failed"] == {
            "form": False,
            "sheet": "painted 5 12",
            "writes": [],
            "retries": [2000],
        }
        assert out["sheet"] == "painted 5 11"
        assert out["reads"] == 3

    def test_a_retry_keeps_a_draft_only_for_the_shot_as_it_is(self):
        # Issue 164: details opened while a retry waits stay only while the
        # shot is as the form opened on it, but for its bag. Another phone's
        # dose edit would be undone by Save: once the shot reads, the draft
        # is replaced, whether the retry reads it or finds it read.
        def run(change, found):
            return run_sheet(
                """
          await openShot();
          serve = () => offline();
          poll([summary({ possible_channeling: true, channeling_at: 18.3 })]);
          await settle();
          sheet.formOpen = true;
          const now = { possible_channeling: true, channeling_at: 18.3 };
          Object.assign(now, %s);
          poll([summary(now)]);
          await settle();
          out.failing = { form: sheet.formOpen, retries: retries() };
          serve = () => answer(full(now));
          if (%s) {
            await loadShot(5);
            reads.length = 0;
          }
          const before = reads.length;
          await runRetries();
          out.form = sheet.formOpen;
          out.dose = sheet.painted.dose;
          out.reads = reads.length - before;
          out.retries = retries();
        """
                % (json.dumps(change), "true" if found else "false")
            )

        for found in (False, True):
            edited = run({"dose": 19}, found)
            # The failed read keeps the draft on screen until the shot reads.
            assert edited["failing"] == {"form": True, "retries": [2000]}
            assert edited["form"] is False
            assert edited["dose"] == 19
            assert edited["reads"] == (0 if found else 1)
            assert edited["retries"] == []
            moved = run({"bean_bag_id": 4}, found)
            assert moved["failing"] == {"form": True, "retries": [2000]}
            assert moved["form"] is True
            assert moved["dose"] == 18
            assert moved["retries"] == []

    def test_a_shot_never_shown_still_gets_the_load_error(self):
        out = run_sheet(
            """
          poll([summary({}), summary({ id: 6 })]);
          serve = () => offline();
          openShotScreen(5);
          await settle();
          out.first = {
            writes: writes.slice(), shotId: sheet.dataset.shotId ?? null, retries: retries(),
          };

          // Shot 5 painted, then shot 6 is opened and its read fails: there
          // is nothing of shot 6 to keep, so the error shows.
          closeShotScreen();
          serve = () => answer(full({}));
          openShotScreen(5);
          await settle();
          writes.length = 0;
          serve = () => broken();
          openShotScreen(6);
          await settle();
          out.other = {
            writes: writes.slice(), shotId: sheet.dataset.shotId ?? null, retries: retries(),
          };
        """
        )
        assert out["first"] == {
            "writes": [READING, LOAD_ERROR],
            "shotId": None,
            "retries": [],
        }
        assert out["other"] == {
            "writes": ["loading 6", "failed 6"],
            "shotId": None,
            "retries": [],
        }


def call_in_zone(expression, zone):
    """Like ``call``, with the process in another local timezone."""
    script = (
        "const logic = require(%s);\n" % json.dumps(str(LOGIC))
        + "const value = (%s);\n" % expression
        + "process.stdout.write(JSON.stringify(value));\n"
    )
    result = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), "TZ": zone, "LANG": "en_US.UTF-8"},
    )
    return json.loads(result.stdout)


def _bag(**fields):
    bag = {
        "id": 1,
        "name": "Kiambu",
        "roaster": "Square Mile",
        "roast_date": "2026-12-03",
        "weight_g": 250.0,
        "open_date": None,
        "archived": False,
        "used_g": 155.0,
        "remaining_g": 95.0,
        "over_g": 0.0,
        "dosed_shots": 8,
        "undosed_shots": 0,
        "usual_dose_g": 18.0,
        "shots_left": 5,
        "days_since_roast": 12,
        "low": False,
    }
    bag.update(fields)
    return bag


class TestBeanBags:
    """Issue 148: the active-bag line, the low-bag notice and Beans rows."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def line(self, **fields):
        return call("logic.beanLine(%s)" % json.dumps(_bag(**fields)))

    def notice(self, **fields):
        return call("logic.beanNotice(%s)" % json.dumps(_bag(**fields)))

    def test_the_active_bag_line(self):
        assert self.line() == "Kiambu · 12 days off roast · about 5 shots left"
        assert self.line(days_since_roast=1, shots_left=1) == (
            "Kiambu · 1 day off roast · about 1 shot left"
        )
        assert self.line(days_since_roast=0) == (
            "Kiambu · roasted today · about 5 shots left"
        )

    def test_a_missing_roast_date_leaves_the_age_out(self):
        assert self.line(roast_date=None, days_since_roast=None) == (
            "Kiambu · about 5 shots left"
        )

    def test_without_a_usual_dose_the_line_says_grams(self):
        assert self.line(shots_left=None, usual_dose_g=None, remaining_g=120.5) == (
            "Kiambu · 12 days off roast · 120.5 g left"
        )
        assert self.line(shots_left=None, remaining_g=250.0).endswith("· 250 g left")

    def test_an_empty_bag_and_less_than_one_shot(self):
        assert self.line(shots_left=0, remaining_g=10.0).endswith(
            "· less than 1 shot left"
        )
        assert self.line(shots_left=0, remaining_g=0.0).endswith("· 0 g left")

    def test_no_bag_no_line(self):
        assert call("logic.beanLine(null)") == ""
        assert call("logic.beanLine({})") == ""
        assert call("logic.beanNotice(null)") is None

    def test_shots_without_a_dose_are_named(self):
        text = "logic.beanUndosedText(%s)"
        assert call(text % json.dumps(_bag())) == ""
        assert call(text % json.dumps(_bag(undosed_shots=1))) == (
            "1 shot had no dose, so it isn't counted."
        )
        assert call(text % json.dumps(_bag(undosed_shots=3))) == (
            "3 shots had no dose, so they aren't counted."
        )

    def test_the_low_bag_notice(self):
        assert self.notice() is None
        assert self.notice(shots_left=2, low=True) == {
            "kind": "low",
            "text": "Kiambu is running low: about 2 shots left.",
        }
        assert self.notice(shots_left=1, low=True)["text"] == (
            "Kiambu is running low: about 1 shot left."
        )
        assert self.notice(shots_left=0, remaining_g=8.0, low=True)["text"] == (
            "Kiambu is almost out: less than 1 shot left."
        )
        # The server decides what is low; a threshold of 0 sends low false.
        assert self.notice(shots_left=0, remaining_g=8.0, low=False) is None

    def test_doses_past_the_weight_show_0_g_and_say_why(self):
        over = _bag(weight_g=30.0, used_g=36.0, remaining_g=0.0, over_g=6.0)
        over.update(shots_left=0, low=True)
        line = call("logic.beanLine(%s)" % json.dumps(over))
        assert line == "Kiambu · 12 days off roast · 0 g left"
        assert "-" not in line
        notice = call("logic.beanNotice(%s)" % json.dumps(over))
        assert notice == {
            "kind": "over",
            "text": "Shots from Kiambu add up to 6 g more than the bag's 30 g. "
            "Check its weight or the doses.",
        }
        row = call("logic.bagRowLines(%s, Date.UTC(2026, 11, 15))" % json.dumps(over))
        assert row["amount"] == "0 g of 30 g left"
        assert row["notice"] == notice["text"]

    def test_a_beans_row(self):
        row = call(
            "logic.bagRowLines(%s, new Date(2026, 11, 15).getTime())"
            % json.dumps(_bag(undosed_shots=2, low=True, shots_left=2))
        )
        assert row["title"] == "Kiambu"
        assert row["meta"] == "Square Mile · 12 days off roast"
        assert row["amount"] == "95 g of 250 g left · about 2 shots"
        assert row["undosed"] == "2 shots had no dose, so they aren't counted."
        # Low shows on the dashboard; the row carries only the over notice.
        assert row["notice"] == ""
        bare = call(
            "logic.bagRowLines(%s, 0)"
            % json.dumps(_bag(roaster=None, roast_date=None, days_since_roast=None))
        )
        assert bare["meta"] == ""

    def test_an_archived_row_shows_its_dates_not_an_estimate(self):
        archived = _bag(archived=True, open_date="2026-12-05")
        row = call(
            "logic.bagRowLines(%s, new Date(2026, 11, 15).getTime())"
            % json.dumps(archived)
        )
        expected = call(
            "['roasted ' + new Date(2026, 11, 3).toLocaleDateString([], "
            "{month: 'short', day: 'numeric'}), 'opened ' + new Date(2026, 11, 5)"
            ".toLocaleDateString([], {month: 'short', day: 'numeric'})]"
        )
        assert row["meta"] == "Square Mile · " + " · ".join(expected)
        assert row["amount"] == "95 g of 250 g left"
        assert "shot" not in row["amount"]

    def test_bag_dates_are_local_calendar_days(self):
        # new Date("2026-12-03") is midnight UTC: Dec 2 in Los Angeles.
        for zone in ("America/Los_Angeles", "Pacific/Kiritimati", "UTC"):
            text = call_in_zone(
                "logic.bagDateText('2026-12-03', new Date(2026, 11, 15).getTime())",
                zone,
            )
            assert "3" in text and "2" not in text.replace("2026", ""), (zone, text)
            assert "2026" not in text
        across = call_in_zone(
            "logic.bagDateText('2025-12-30', new Date(2026, 0, 2).getTime())",
            "America/Los_Angeles",
        )
        assert "30" in across and "2025" in across
        assert call("logic.bagDateText('03/12/2026', 0)") == ""
        assert call("logic.bagDateText(null, 0)") == ""

    def test_bags_are_grouped_active_open_and_archived(self):
        bags = [
            _bag(id=4, name="New"),
            _bag(id=3, name="Old", archived=True),
            _bag(id=2, name="Active"),
            _bag(id=1, name="Older"),
        ]
        groups = call("logic.bagGroups(%s, 2)" % json.dumps(bags))
        assert groups["active"]["name"] == "Active"
        assert [bag["name"] for bag in groups["open"]] == ["New", "Older"]
        assert [bag["name"] for bag in groups["archived"]] == ["Old"]
        none = call("logic.bagGroups(%s, null)" % json.dumps(bags))
        assert none["active"] is None
        assert [bag["id"] for bag in none["open"]] == [4, 2, 1]
        # An archived id is never shown as the one in use.
        assert call("logic.bagGroups(%s, 3)" % json.dumps(bags))["active"] is None
        assert call("logic.bagGroups(null, 1)") == {
            "active": None,
            "open": [],
            "archived": [],
        }

    def test_bag_names_by_id(self):
        bags = [
            _bag(id=2, name="Gicha"),
            _bag(id=1),
            {"id": "3", "name": "x"},
            {"id": 2**53 + 1, "name": "Far"},
        ]
        assert call("logic.bagNames(%s)" % json.dumps(bags)) == {
            "1": "Kiambu",
            "2": "Gicha",
        }

    def test_low_bag_choices(self):
        choices = call("logic.lowShotsChoices(3)")
        assert [choice["value"] for choice in choices] == list(range(11))
        assert choices[0]["label"] == "Off"
        assert choices[1]["label"] == "Below 1 shot"
        assert choices[3]["label"] == "Below 3 shots"
        wide = call("logic.lowShotsChoices(15)")
        assert wide[-1] == {"value": 15, "label": "Below 15 shots"}

    def test_the_bag_form_body(self):
        body = call(
            "logic.bagFormBody(%s)"
            % json.dumps(
                {
                    "name": " Kiambu ",
                    "roaster": "  ",
                    "roast_date": "2026-12-03",
                    "weight_g": " 250 ",
                    "open_date": "",
                }
            )
        )
        assert body == {
            "name": " Kiambu ",
            "roaster": None,
            "roast_date": "2026-12-03",
            "weight_g": 250,
            "open_date": None,
        }
        for weight in ("", "abc", None):
            sent = call("logic.bagFormBody(%s)" % json.dumps({"weight_g": weight}))
            assert sent["weight_g"] is None
            assert sent["name"] == ""

    def test_the_shot_form_prefills_the_bean_from_the_bag(self):
        memory = json.dumps({"last_dose": 18, "last_bean": "Last bean"})
        bags = json.dumps({"active": _bag(name="Active bag"), "names": {"2": "Gicha"}})

        def defaults(shot, with_bags=True):
            args = [json.dumps(shot), memory] + ([bags] if with_bags else [])
            return call("logic.shotFormDefaults(%s)" % ", ".join(args))

        # The shot's own bean, then its bag, then the active bag, then memory.
        assert defaults({"bean": "Own"})["bean"] == "Own"
        assert defaults({"bean_bag_id": 2})["bean"] == "Gicha"
        # Linked to the active bag, before the list has been read.
        assert defaults({"bean_bag_id": 1})["bean"] == "Active bag"
        # Linked to another bag whose name is not known yet: neither the
        # active bag's name nor the last bean, which may be a third bag's.
        # Saving a dose would store either on the shot, so it stays blank.
        assert defaults({"bean_bag_id": 9})["bean"] == ""
        assert defaults({"bean_bag_id": 9}, with_bags=False)["bean"] == ""
        assert defaults({"bean_bag_id": 9, "bean": "Own"})["bean"] == "Own"
        assert defaults({})["bean"] == "Active bag"
        assert defaults({}, with_bags=False)["bean"] == "Last bean"
        nobody = call(
            "logic.shotFormDefaults({}, %s, {active: null, names: {}})" % memory
        )
        assert nobody["bean"] == "Last bean"
        # The dose prefill is still the last dose saved.
        assert defaults({})["dose"] == 18
        assert defaults({"dose": 16.5})["dose"] == 16.5
        # The default reference keeps its empty bean: see the next test.

    def test_the_default_reference_keeps_its_empty_bean(self):
        memory = json.dumps({"last_dose": 18, "last_bean": "Last bean"})
        bags = json.dumps({"active": _bag(name="Active bag"), "names": {"2": "Gicha"}})
        refs = json.dumps({"beans": {"gicha": 78}, "default": 79, "live_overlay": True})

        def defaults(shot, with_bags=True):
            args = [json.dumps(shot), memory, bags if with_bags else "null", refs]
            return call("logic.shotFormDefaults(%s)" % ", ".join(args))

        # Saving a note or a rating sends the bean field as it is, so a bean
        # filled in here would be stored and the server would clear the default.
        default = defaults({"id": 79, "note": "Syrupy", "rating": 4})
        assert default["bean"] == ""
        assert default["note"] == "Syrupy"
        assert default["rating"] == 4
        assert default["dose"] == 18
        assert defaults({"id": 79}, with_bags=False)["bean"] == ""
        assert defaults({"id": 79, "bean": "  "})["bean"] == ""
        assert defaults({"id": 79, "bean_bag_id": 2})["bean"] == ""
        assert defaults({"id": 79, "bean_bag_id": 1})["bean"] == ""
        # A shot that is not the default reference is prefilled as before.
        assert defaults({"id": 80})["bean"] == "Active bag"
        assert defaults({"id": 80}, with_bags=False)["bean"] == "Last bean"
        assert defaults({"id": 80, "bean_bag_id": 2})["bean"] == "Gicha"
        # A bean's own reference keeps its bean.
        assert defaults({"id": 78, "bean": "Gicha"})["bean"] == "Gicha"
        # No references read yet, or no default: today's prefill.
        no_refs = call("logic.shotFormDefaults({id: 79}, %s, %s)" % (memory, bags))
        assert no_refs["bean"] == "Active bag"
        no_default = call(
            "logic.shotFormDefaults({id: 79}, %s, %s, {beans: {}, default: null})"
            % (memory, bags)
        )
        assert no_default["bean"] == "Active bag"

    def test_a_blank_bean_is_left_out_for_a_shot_that_had_none(self):
        # Another screen may have given the shot a bean while this form was
        # open: a blank must not take it away. A bean typed in, or a bean
        # the shot had and the form cleared, is still sent.
        start = self.page.index("async function saveShotDetails(")
        save = self.page[start : self.page.index("\n}\n", start)]
        literal = save[save.index("const body = {") :]
        literal = literal[: literal.index("};")]
        assert "bean" not in literal
        assert (
            "const hadBean = typeof shot.bean === 'string' && shot.bean.trim() !== '';"
            in save
        )
        assert "if (hadBean || bean.trim()) body.bean = bean;" in save
        assert save.index("body.bean = bean;") < save.index("JSON.stringify(body)")

    def test_the_page_wires_the_line_the_notice_and_the_section(self):
        for marker in (
            'id="bean-now" hidden',
            'id="bean-line"',
            'id="bean-note" hidden',
            'id="bean-notice" role="status" hidden',
            'id="bean-notice-text"',
            'id="beans-card" role="group" aria-labelledby="beans-label"',
            'id="bean-list"',
            ">Add a bag</button>",
            ">Low-bag notice</b>",
            'id="low-shots"',
            'id="bean-archived" hidden',
        ):
            assert marker in self.page, marker
        assert "renderBeans(data.beans," in self.page
        assert "typeof DashboardLogic.beanLine !== 'function'" in self.page
        assert "{ active: activeBag, names: beanNames }, references" in self.page
        # Writes send the dashboard header.
        bean_block = self.page[self.page.index("async function postBeans") :]
        assert "'X-Espresso-Dashboard': '1'" in bean_block[:800]

    def test_the_bag_list_read_is_retried_and_never_older_than_a_write(self):
        load = self.page[self.page.index("async function loadBeans") :]
        load = load[: load.index("\n}\n")]
        # A failed read is not taken as read: it is tried again, paced.
        assert "beansRead = true" not in load
        assert "beanReadFailedAt = Date.now();" in load
        assert "Date.now() - beanReadFailedAt >= BEAN_RETRY_MS" in self.page
        # Only an answer sets it.
        apply = self.page[self.page.index("function applyBeanState") :]
        assert "beansRead = true;" in apply[:200]
        # A read that overlapped a write is dropped; the write's answer stands.
        # So is one older than a read already applied.
        assert (
            "if (epoch === beanWriteEpoch && !beanWrites && seq > beanAppliedSeq &&"
            in load
        )
        assert "beanAppliedSeq = seq;" in load
        post = self.page[self.page.index("async function postBeans") :]
        assert post.count("beanWriteEpoch += 1;") == 2

    def test_a_save_closes_only_the_form_that_sent_it(self):
        submit = self.page[self.page.index("async function submitBagForm") :]
        submit = submit[: submit.index("\n}\n")]
        after = submit[submit.index("await postBeans") :]
        assert after.index("if (!form.isConnected) return;") < after.index(
            "closeBagForm(true)"
        )

    def test_the_bean_notice_is_not_the_tank_warning(self):
        tank = self.page.index('id="tank-card"')
        notice = self.page.index('id="bean-notice"')
        last_shot = self.page.index('id="last-shot-line"')
        assert last_shot < notice < tank
        rule = re.search(r"\n\s*\.bean-notice\s*\{([^}]*)\}", self.page).group(1)
        assert "background: var(--notice-bg)" in rule
        assert "border: 1px solid var(--notice)" in rule
        # Glance hides the dashboard notice, not the Beans rows' notices.
        assert "body.glance .bean-now," in self.page
        assert "body.glance .bean-status," in self.page
        assert 'class="bean-notice bean-status" id="bean-notice"' in self.page
        assert "notice.className = 'bean-notice';" in self.page


class TestShotBag:
    """Issue 164: the shot form can move a shot to another bag."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def choices(self, bags, current="null"):
        return call("logic.shotBagChoices(%s, %s)" % (json.dumps(bags), current))

    def test_no_bag_then_open_bags_then_archived_ones(self):
        bags = [
            _bag(id=4, name="Guji", roast_date=None),
            _bag(id=3, name="Old", archived=True, roast_date=None),
            _bag(id=2, name="Gicha", roast_date=None),
        ]
        assert self.choices(bags) == [
            {"value": "", "label": "No bag"},
            {"value": "4", "label": "Guji"},
            {"value": "2", "label": "Gicha"},
            {"value": "3", "label": "Old (archived)"},
        ]
        assert self.choices([]) == [{"value": "", "label": "No bag"}]
        assert self.choices(None) == [{"value": "", "label": "No bag"}]

    def test_a_repeated_name_says_which_bag(self):
        bags = [
            _bag(id=5, name="Kiambu", roast_date="2026-12-03"),
            _bag(id=2, name="Kiambu", roast_date=None, archived=True),
            _bag(id=1, name="Gicha", roast_date="2026-11-03"),
        ]
        labels = [choice["label"] for choice in self.choices(bags)]
        assert labels[1].startswith("Kiambu · roasted ")
        assert labels[2] == "Gicha"
        assert labels[3] == "Kiambu · bag 2 (archived)"
        # The same name and roast date: the bag's number tells them apart,
        # in the form and in the shot's details.
        bags = [
            _bag(id=7, name="Kiambu", roast_date="2026-12-03"),
            _bag(id=6, name="Kiambu", roast_date="2026-12-03"),
            _bag(id=5, name="Kiambu", roast_date="2026-11-20"),
        ]
        labels = [choice["label"] for choice in self.choices(bags)][1:]
        assert labels[0].startswith("Kiambu · roasted ")
        assert labels[0].endswith(" · bag 7")
        assert labels[1].endswith(" · bag 6")
        assert "bag 5" not in labels[2]
        assert len(set(labels)) == 3
        detail = call("logic.shotBagText({bean_bag_id: 6}, %s)" % json.dumps(bags))
        assert detail == labels[1]

    def test_a_bag_the_list_lacks_stays_a_choice(self):
        bags = [_bag(id=2, name="Gicha"), {"id": "x", "name": "Broken"}]
        assert self.choices(bags, "7") == [
            {"value": "", "label": "No bag"},
            {"value": "2", "label": "Gicha"},
            {"value": "7", "label": "Bag 7 (not in the list)"},
        ]
        assert len(self.choices(bags, "2")) == 2

    def test_a_bag_number_the_browser_cannot_hold_is_not_a_choice(self):
        # 2**53 and 2**53 + 1 both read as 2**53 in the browser: picking or
        # naming either could mean the other. Neither is offered.
        big = 2**53
        assert call("%d === %d" % (big, big + 1)) is True
        bags = [
            _bag(id=big, name="Far", roast_date=None),
            _bag(id=big + 1, name="Farther", roast_date=None),
            _bag(id=big - 1, name="Edge", roast_date=None),
        ]
        assert self.choices(bags) == [
            {"value": "", "label": "No bag"},
            {"value": str(big - 1), "label": "Edge"},
        ]
        # A shot on one shows that it is on such a bag, without naming one,
        # and it cannot be picked: Save leaves the shot where it is.
        for current in (big + 1, big + 3):
            last = self.choices(bags, str(current))[-1]
            assert last["label"] == "Bag number too large to show"
            assert last["disabled"] is True
            assert len(self.choices(bags, str(current))) == 3
        assert "option.disabled = choice.disabled === true;" in self.page

    def test_a_bag_number_the_browser_cannot_hold_names_no_bag(self):
        # Bags 2**53 (Far) and 2**53 + 1 (Farther) both read as 2**53. The
        # shot is on Farther, so Far is the wrong name for it, in its
        # details and as the bean its form fills in, whether looked up by
        # number or matched against the active bag.
        big = 2**53
        assert call("%d === %d" % (big, big + 1)) is True
        bags = [
            _bag(id=big, name="Far", roast_date=None),
            _bag(id=big + 1, name="Farther", roast_date=None),
            _bag(id=3, name="Gicha", roast_date=None),
        ]
        shot = {"bean_bag_id": big + 1}
        text = call("logic.shotBagText(%s, %s)" % (json.dumps(shot), json.dumps(bags)))
        assert text == "Bag number too large to show"
        names = call("logic.bagNames(%s)" % json.dumps(bags))
        assert names == {"3": "Gicha"}
        memory = json.dumps({"last_bean": "Last bean"})
        for active in (bags[0], bags[2]):
            known = json.dumps(
                {"active": active, "names": {str(big): "Far", "3": "Gicha"}}
            )
            filled = call(
                "logic.shotFormDefaults(%s, %s, %s)" % (json.dumps(shot), memory, known)
            )
            assert filled["bean"] == "", active["name"]
        # A bag the browser can hold is filled in as before.
        safe = json.dumps({"active": bags[2], "names": names})
        filled = call(
            "logic.shotFormDefaults(%s, %s, %s)"
            % (json.dumps({"bean_bag_id": 3}), memory, safe)
        )
        assert filled["bean"] == "Gicha"

    def test_only_a_changed_bag_is_sent(self):
        def change(current, value, by_hand="undefined"):
            script = "(function () { const v = logic.shotBagChange(%s, %s, %s);"
            script += " return v === undefined ? 'unchanged' : v; })()"
            return call(script % (current, json.dumps(value), by_hand))

        assert change("3", "3") == "unchanged"
        assert change("null", "") == "unchanged"
        assert change("undefined", "") == "unchanged"
        assert change("3", "4") == 4
        assert change("3", "") is None
        assert change("null", "4") == 4
        for bad in ("0", "-1", "1.5", "x"):
            assert change("3", bad) == "unchanged", bad
        # Picked by hand: sent even as the bag the form opened on, as
        # another phone may have moved the shot since. Never a bad value.
        assert change("3", "3", "true") == 3
        assert change("null", "", "true") is None
        assert change("3", "4", "true") == 4
        assert change("3", "3", "false") == "unchanged"
        for bad in ("0", "-1", "1.5", "x"):
            assert change("3", bad, "true") == "unchanged", bad
        # A bag number the browser cannot hold exactly is never sent.
        big = 2**53
        assert change("3", str(big - 1)) == big - 1
        for value in (str(big), str(big + 1)):
            assert change("3", value, "true") == "unchanged", value
        assert change(str(big), "", "true") is None

    def test_the_details_name_the_shot_bag(self):
        bags = json.dumps(
            [
                _bag(id=2, name="Gicha"),
                _bag(id=1, name="Kiambu", archived=True),
            ]
        )

        def text(shot, listed=bags):
            return call("logic.shotBagText(%s, %s)" % (json.dumps(shot), listed))

        assert text({"bean_bag_id": 2}) == "Gicha"
        assert text({"bean_bag_id": 1}) == "Kiambu (archived)"
        assert text({"bean_bag_id": 9}) == "Bag 9 (not in the list)"
        assert text({}) == ""
        # Before the bags have been read, nothing is guessed.
        assert text({"bean_bag_id": 2}, "null") == ""

    def test_the_form_sends_the_bag_only_when_it_changed(self):
        start = self.page.index("async function saveShotDetails(")
        save = self.page[start : self.page.index("\n}\n", start)]
        literal = save[save.index("const body = {") :]
        literal = literal[: literal.index("};")]
        assert "bean_bag_id" not in literal
        sent = "DashboardLogic.shotBagChange(shot.bean_bag_id, bagSelect.value, byHand)"
        assert sent in save
        assert "const byHand = form.dataset.bagPicked === '1';" in save
        assert "if (moved !== undefined) body.bean_bag_id = moved;" in save
        # Set by the picker's own change event only, so an untouched picker
        # on a draft kept across another phone's move sends nothing.
        opened = _page_function(self.page, "openShotForm")
        listener = opened[opened.index("select.addEventListener('change', () => {") :]
        assert listener.index("form.dataset.bagPicked = '1';") < listener.index(
            "if (ownBean || bean.value !== form.dataset.filled) return;"
        )
        assert opened.count("bagPicked") == 1
        assert save.index("body.bean_bag_id = moved;") < save.index(
            "JSON.stringify(body)"
        )
        # A move changes two bags' amounts: they are read again.
        assert "if (moving) {" in save
        assert "loadBeans();" in save

    def test_the_page_checks_for_the_new_logic(self):
        # A cached dashboard_logic.js from before the update has none of
        # these: the form and the details go on without the bag.
        assert "typeof DashboardLogic.shotBagChoices !== 'function'" in self.page
        assert "typeof DashboardLogic.shotBagChange === 'function'" in self.page
        assert "typeof DashboardLogic.shotBagText === 'function'" in self.page
        assert "select.name = 'bean_bag_id';" in self.page
        assert ".shot-field select {" in self.page

    def test_no_bag_clears_a_bean_the_form_filled_in(self):
        # The fallbacks for a shot without a bag (the active bag's name, the
        # last bean) would name a bag the shot is not on, and be saved.
        start = self.page.index("function openShotForm(")
        form = self.page[start : self.page.index("\n}\n", start)]
        assert (
            "filled = picked === null ? '' : DashboardLogic.shotFormDefaults(" in form
        )
        assert "if (ownBean || bean.value !== form.dataset.filled) return;" in form

    def test_a_move_holds_off_older_bag_list_reads(self):
        start = self.page.index("async function saveShotDetails(")
        save = self.page[start : self.page.index("\n}\n", start)]
        assert "const moving = 'bean_bag_id' in body;" in save
        bump = save.index("beanWriteEpoch += 1;")
        assert bump < save.index("await fetch(") < save.rindex("beanWrites -= 1;")
        assert save.index("beanWrites += 1;") < save.index("await fetch(")
        assert save.rindex("beanWriteEpoch += 1;") > save.index("await fetch(")
        # The list is read again only after the write has finished.
        assert save.index("beanWrites -= 1;") < save.index("loadBeans();")

    def test_a_move_on_another_phone_refreshes_this_one(self):
        start = self.page.index("const historySigNext = recent.map(")
        signature = self.page[start : self.page.index("].join(':')", start)]
        assert "shot.bean_bag_id" in signature
        start = self.page.index("function dropStaleFlags(")
        drop = self.page[start : self.page.index("\n}\n", start)]
        assert "cached.bean_bag_id !== shot.bean_bag_id" in drop
        assert "cached.started_at !== shot.started_at" in drop

    def test_a_move_is_seen_between_two_lists_of_shots(self):
        def moved(before, after):
            return call(
                "logic.shotBagMoved(%s, %s)" % (json.dumps(before), json.dumps(after))
            )

        on_one = [{"id": 2, "bean_bag_id": 1}, {"id": 1}]
        assert moved(on_one, on_one) is False
        assert moved(on_one, [{"id": 2, "bean_bag_id": 3}, {"id": 1}]) is True
        # Unlinked, or linked: the key comes or goes.
        assert moved(on_one, [{"id": 2}, {"id": 1}]) is True
        linked = [{"id": 2, "bean_bag_id": 1}, {"id": 1, "bean_bag_id": 1}]
        assert moved(on_one, linked) is True
        # A new shot, or one that left the list, moved nothing.
        assert moved(on_one, [{"id": 3, "bean_bag_id": 2}] + on_one) is False
        assert moved(on_one, on_one[:1]) is False
        assert moved([], on_one) is False
        assert moved(None, on_one) is False
        assert moved(on_one, None) is False

    def test_a_move_on_another_phone_reads_the_bag_list_again(self):
        start = self.page.index("function renderRecent(")
        recent = self.page[start : self.page.index("\n}\n", start)]
        moved = recent[recent.index("historySig = historySigNext;") - 400 :]
        # Worked out against the list as it was, before it is replaced.
        check = "DashboardLogic.shotBagMoved(historyShots, recent);"
        assert moved.index(check) < moved.index("historyShots = recent;")
        assert "typeof DashboardLogic.shotBagMoved === 'function'" in moved
        assert moved.index("historyShots = recent;") < moved.index("if (bagMoved) {")

    def test_the_scale_section_reads_again_after_a_failed_read(self):
        # The page's loadScale, run in node: an HTTP error, no connection,
        # a scale, then no scale. Closing Settings ends it too.
        script = (
            "let scaleRead = 0;\n"
            + _page_function(self.page, "loadScale")
            + """
const DashboardLogic = { scaleSettingsText: () => ({}) };
const screen = { hidden: false };
const document = { getElementById: () => screen };
const painted = [];
function paintScale(body) { painted.push(body.configured); }
let due = [];
function setTimeout(run) { due.push(run); }
let answers = [];
async function fetch() {
  const answer = answers.shift();
  if (answer === 'offline') throw new Error('offline');
  return { ok: answer !== 'error', json: async () => ({ configured: answer }) };
}
async function readUntilQuiet(list) {
  answers = list.slice();
  due = [];
  const waits = [];
  await loadScale();
  while (due.length) {
    waits.push(due.length);
    const before = scaleRead;
    due.shift()();
    if (scaleRead === before) break;
    for (let i = 0; i < 10; i++) await null;
  }
  return waits;
}
(async () => {
  const open = await readUntilQuiet(['error', 'offline', true, false]);
  screen.hidden = true;
  const closed = await readUntilQuiet(['error', true]);
  process.stdout.write(JSON.stringify([open, painted, closed, answers.length]));
})();
"""
        )
        assert run_node(script) == [[1, 1, 1], [True, False], [1], 1]

    def test_a_list_read_from_before_a_move_is_not_applied_after_it(self):
        # The page's loadBeans and its move refresh, run in node: a list
        # read is out (Settings opened), the shot list shows a move, and the
        # read from before the move answers last.
        start = self.page.index("function renderRecent(")
        recent = self.page[start : self.page.index("\n}\n", start)]
        block = recent[recent.index("  if (bagMoved) {") :]
        block = block[: block.index("\n  }\n") + 4]
        script = (
            _page_function(self.page, "loadBeans")
            + """
let beanWriteEpoch = 0;
let beanWrites = 0;
let beanReads = 0;
let beanReadSeq = 0;
let beanAppliedSeq = 0;
let beanReadFailedAt = 0;
let beansRead = true;
const applied = [];
function applyBeanState(state) { applied.push(state.amounts); return true; }
const answers = [];
function fetch() { return new Promise(resolve => answers.push(resolve)); }
const answer = amounts => ({ ok: true, json: async () => ({ amounts: amounts }) });
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
function moveSeen(bagMoved) {
"""
            + block
            + """
}
(async () => {
  loadBeans();
  moveSeen(true);
  answers[1](answer('after the move'));
  await settle();
  answers[0](answer('before the move'));
  await settle();
  process.stdout.write(JSON.stringify(applied));
})();
"""
        )
        assert run_node(script) == ["after the move"]

    def _bag_list_script(self, functions, body):
        # The page's loadBeans, applyBeanState, move refresh and renderBeans'
        # retry check, with the given page functions, run in node. fetch
        # answers only when the test resolves it.
        start = self.page.index("function renderRecent(")
        recent = self.page[start : self.page.index("\n}\n", start)]
        block = recent[recent.index("  if (bagMoved) {") :]
        block = block[: block.index("\n  }\n") + 4]
        start = self.page.index("function renderBeans(")
        render = self.page[start : self.page.index("\n}\n", start)]
        check = render[render.index("const retry = ") + len("const retry = ") :]
        check = check[: check.index(";")]
        return (
            _page_function(self.page, "loadBeans")
            + _page_function(self.page, "applyBeanState")
            + "".join(_page_function(self.page, name) for name in functions)
            + """
const BEAN_RETRY_MS = 10000;
let beanWriteEpoch = 0;
let beanWrites = 0;
let beanReads = 0;
let beanReadSeq = 0;
let beanAppliedSeq = 0;
let beanReadFailedAt = 0;
let beansRead = true;
let beanState = null;
let beanNames = {};
let lowShots = 3;
const DashboardLogic = { bagNames: () => ({}) };
const applied = [];
function paintBeanSettings() { applied.push(beanState.amounts); }
function paintShotBag() {}
const answers = [];
function fetch(url) {
  return new Promise(resolve => answers.push({ url: url, resolve: resolve }));
}
const answer = amounts => ({ ok: true, json: async () => ({ bags: [], amounts: amounts }) });
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
function reset() {
  beanWriteEpoch = 0;
  beanWrites = 0;
  beanReads = 0;
  beanReadSeq = 0;
  beanAppliedSeq = 0;
  beansRead = true;
  applied.length = 0;
  answers.length = 0;
}
function moveSeen(bagMoved) {
"""
            + block
            + """
}
function retry() { return """
            + check
            + """; }
"""
            + body
        )

    def test_a_move_refresh_wanted_during_a_write_here_waits_for_it(self):
        # A move saved here is still out when a bag list read is wanted. Its
        # answer would be dropped, so none is sent. The save then fails,
        # which reads nothing of its own.
        script = self._bag_list_script(
            [],
            """
async function held(refresh) {
  reset();
  beanWriteEpoch += 1;
  beanWrites += 1;
  refresh();
  const sent = answers.length;
  beanWriteEpoch += 1;
  beanWrites -= 1;
  const again = retry();
  if (again) {
    loadBeans();
    answers[0].resolve(answer('after the move'));
    await settle();
  }
  return { sent: sent, again: again, applied: applied.slice(), read: beansRead };
}
(async () => {
  const outcomes = [
    // Another phone's move, seen in the shot list.
    await held(() => moveSeen(true)),
    // The read after a move saved here, as saveShotDetails starts it once
    // the save succeeds, while a second move saved here is still out.
    await held(() => loadBeans()),
  ];
  process.stdout.write(JSON.stringify(outcomes));
})();
""",
        )
        tried_again = {
            "sent": 0,
            "again": True,
            "applied": ["after the move"],
            "read": True,
        }
        remote, local = run_node(script)
        assert remote == tried_again
        assert local == tried_again

    def test_a_bag_write_answer_from_before_a_move_is_read_again(self):
        # A bag edited here answers with every bag. While that answer's body
        # is still being read, another phone moves a shot, or a list read
        # starts for another reason, such as a new active bag, and that read
        # applies first.
        script = self._bag_list_script(
            ["postBeans"],
            """
async function refreshStatus() {}
function showToast() {}
let body = null;
async function write(meanwhile) {
  reset();
  const done = postBeans('/api/beans/1', { name: 'Guji' });
  answers[0].resolve({
    ok: true, status: 200, json: () => new Promise(resolve => { body = resolve; }),
  });
  await settle();
  if (meanwhile) {
    meanwhile();
    answers[1].resolve(answer('newer'));
    await settle();
  }
  body({ bags: [], amounts: 'written' });
  const result = await done;
  await settle();
  const later = answers.slice(meanwhile ? 2 : 1);
  for (const read of later) read.resolve(answer('newer'));
  await settle();
  return {
    ok: result.ok, applied: applied.slice(), reads: later.length, read: beansRead,
  };
}
(async () => {
  process.stdout.write(JSON.stringify([
    await write(null),
    await write(() => moveSeen(true)),
    await write(() => loadBeans()),
  ]));
})();
""",
        )
        alone, moved, overtaken = run_node(script)
        # An ordinary bag edit paints its own answer and reads nothing more.
        assert alone == {"ok": True, "applied": ["written"], "reads": 0, "read": True}
        # Otherwise its answer may be older than the list painted meanwhile:
        # it is not painted over it, and the list is read again.
        again = {"ok": True, "applied": ["newer", "newer"], "reads": 1, "read": True}
        assert moved == again
        assert overtaken == again

    def test_an_older_list_read_is_not_painted_over_a_newer_one(self):
        # Another phone's move starts a read, then Settings opens and starts
        # another, with no write here. The newer read answers first.
        script = self._bag_list_script(
            [],
            """
(async () => {
  const outcomes = [];
  for (const order of [[1, 0], [0, 1]]) {
    reset();
    moveSeen(true);
    loadBeans();
    const names = ['move refresh', 'settings'];
    for (const index of order) {
      answers[index].resolve(answer(names[index]));
      await settle();
    }
    outcomes.push({ applied: applied.slice(), read: beansRead });
  }
  process.stdout.write(JSON.stringify(outcomes));
})();
""",
        )
        newer_first, in_order = run_node(script)
        assert newer_first == {"applied": ["settings"], "read": True}
        assert in_order == {"applied": ["move refresh", "settings"], "read": True}

    def _save_script(self, body):
        # The page's saveShotDetails and what it reads of the shot list, run
        # in node with the real logic module. fetch answers when told to.
        return (
            "const DashboardLogic = require(%s);\n" % json.dumps(str(LOGIC))
            + "".join(
                _page_function(self.page, name)
                for name in (
                    "shotFormSig",
                    "shotBagValue",
                    "shotListKey",
                    "saveShotDetails",
                )
            )
            + """
let historyShots = [];
let historyChanges = 0;
const shotCache = new Map();
const shotMemory = {};
let memoryClock = 0;
let memoryAt = 0;
let selectedShotId = 2;
let beanWriteEpoch = 0;
let beanWrites = 0;
const sent = [];
const shown = [];
let refreshed = 0;
let answer = null;
const answers = [];
function fetch(url, options) {
  sent.push(JSON.parse(options.body));
  return new Promise(resolve => { answer = resolve; answers.push(resolve); });
}
function showToast() {}
function loadBeans() {}
async function refreshStatus() { refreshed += 1; }
function paintHistoryList() {}
function showShot(id) { shown.push(shotCache.has(id) ? 'cached' : 'read again'); }
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
function form(values) {
  const field = value => ({ value: value });
  return {
    dataset: values.dataset || {},
    elements: {
      dose: field(values.dose || ''),
      bean: field(values.bean || ''),
      grind: field(''),
      note: field(values.note || ''),
      bean_bag_id: field(values.bag),
    },
    querySelector: () => ({ dataset: {} }),
  };
}
const reply = shot => ({ ok: true, json: async () => shot });
"""
            + body
        )

    def test_a_save_answer_a_poll_overtook_is_read_again(self):
        # A save of shot 2 is out. Another phone changes the shot and polls
        # show it, then the save's answer comes.
        script = self._save_script(
            """
async function save(values, meanwhile) {
  const shot = { id: 2, started_at: 't', bean_bag_id: 3 };
  historyShots = [Object.assign({}, shot)];
  shotCache.clear();
  shown.length = 0;
  refreshed = 0;
  delete shotMemory.last_dose;
  delete shotMemory.last_bean;
  const done = saveShotDetails(null, shot, form(values));
  meanwhile(shot);
  answer(reply(Object.assign({}, shot, sent[sent.length - 1])));
  await done;
  return {
    listed: historyShots[0].bean_bag_id,
    note: historyShots[0].note || '',
    cached: shotCache.has(2),
    shown: shown.slice(),
    refreshed: refreshed,
    memory: Object.assign({}, shotMemory),
  };
}
// What renderRecent does with a list that changed.
function poll(shot, change) {
  memoryAt = ++memoryClock;
  historyShots = [Object.assign({}, shot, change)];
  historyChanges += 1;
}
// And with a list that did not, when an edit to a shot off the list set
// the remembered dose and bean since.
const newer = { last_dose: 19, last_bean: 'Guji' };
function memoryPoll() {
  Object.assign(shotMemory, newer);
  memoryAt = ++memoryClock;
}
const move = { bag: '4', dose: '18.5', dataset: { bagPicked: '1' } };
const note = { bag: '3', note: 'sweet', bean: 'Own' };
(async () => {
  process.stdout.write(JSON.stringify([
    await save(move, () => {}),
    // Moved to bag 5.
    await save(move, shot => poll(shot, { bean_bag_id: 5 })),
    // Moved to bag 5 and back to 3: the shot looks as it did.
    await save(move, shot => { poll(shot, { bean_bag_id: 5 }); poll(shot, {}); }),
    // The same for a save of the note alone.
    await save(note, shot => { poll(shot, { bean_bag_id: 5 }); poll(shot, {}); }),
    await save(note, () => {}),
    // The list stays as it was, and the remembered dose and bean change.
    await save(move, memoryPoll),
    await save(note, memoryPoll),
    await twoSaves(true),
    await twoSaves(false),
    await readOut(() => {}),
    await readOut(memoryPoll),
  ]));
})();
// A status read starts, as poll() does, before the save's answer comes.
async function readOut(meanwhile) {
  const readAt = ++memoryClock;
  await save(note, meanwhile);
  return { readOlder: readAt < memoryAt, tick: memoryAt === memoryClock };
}
// Shot 2 is moved here and, while that save is out, shot 5 is given bean
// Guji. The server takes the move first. Its answer comes after the edit's,
// or before it.
async function twoSaves(editAnswersFirst) {
  const moved = { id: 2, started_at: 't', bean_bag_id: 3 };
  const edited = { id: 5, started_at: 'u', bean_bag_id: 3 };
  historyShots = [Object.assign({}, moved), Object.assign({}, edited)];
  shotCache.clear();
  refreshed = 0;
  delete shotMemory.last_dose;
  delete shotMemory.last_bean;
  sent.length = 0;
  answers.length = 0;
  const first = saveShotDetails(null, moved, form(
    { bag: '4', dose: '18.5', bean: 'Own', dataset: { bagPicked: '1' } }));
  const second = saveShotDetails(null, edited, form({ bag: '3', dose: '19', bean: 'Guji' }));
  const [moveAnswer, editAnswer] = answers;
  const order = editAnswersFirst
    ? [[editAnswer, edited, 1, second], [moveAnswer, moved, 0, first]]
    : [[moveAnswer, moved, 0, first], [editAnswer, edited, 1, second]];
  for (const [give, shot, index, done] of order) {
    give(reply(Object.assign({}, shot, sent[index])));
    await done;
  }
  return {
    cached: [shotCache.has(2), shotCache.has(5)],
    refreshed: refreshed,
    memory: Object.assign({}, shotMemory),
  };
}
"""
        )
        (
            alone,
            overtaken,
            back,
            note_back,
            note_alone,
            move_memory,
            note_memory,
            edit_first,
            move_first,
            read_then_save,
            read_then_stale_save,
        ) = run_node(script)
        assert alone == {
            "listed": 4,
            "note": "",
            "cached": True,
            "shown": ["cached"],
            "refreshed": 1,
            "memory": {"last_dose": 18.5},
        }
        # Not painted: the shot is read again. A move reads the status again
        # anyway; a note alone does so here, for the list. The remembered
        # dose and bean, which other forms fill in, come with the status.
        read_again = {
            "cached": False,
            "shown": ["read again"],
            "refreshed": 1,
            "memory": {},
        }
        assert overtaken == dict(read_again, listed=5, note="")
        assert back == dict(read_again, listed=3, note="")
        assert note_back == dict(read_again, listed=3, note="")
        assert note_alone == {
            "listed": 3,
            "note": "sweet",
            "cached": True,
            "shown": ["cached"],
            "refreshed": 0,
            "memory": {"last_bean": "Own"},
        }
        # The shot is painted as saved, but the answer's dose and bean do not
        # replace the newer ones the poll brought: the status is read again.
        newer = {"last_dose": 19, "last_bean": "Guji"}
        assert move_memory == dict(alone, memory=newer)
        assert note_memory == dict(note_alone, refreshed=1, memory=newer)
        # Two saves out at once. Each answer paints its own shot. Only the
        # first answer puts its dose and bean in; the later one may be the
        # older of the two, so the status is read again. A move does that
        # anyway, once; the edit that answers second reads it once more.
        assert edit_first == {
            "cached": [True, True],
            "refreshed": 1,
            "memory": {"last_dose": 19, "last_bean": "Guji"},
        }
        assert move_first == {
            "cached": [True, True],
            "refreshed": 2,
            "memory": {"last_dose": 18.5, "last_bean": "Own"},
        }
        # An answer put in takes a tick newer than any status read already
        # out, so that read leaves it (see renderRecent). One left out takes
        # none: the poll's values stay, with the poll's tick.
        assert read_then_save == {"readOlder": True, "tick": True}
        assert read_then_stale_save == {"readOlder": True, "tick": True}
        # A poll puts the remembered values in with its tick, before any
        # return, as memoryPoll() and poll() do here.
        recent = _page_function(self.page, "renderRecent")
        assert (
            recent.index("if (readAt > memoryAt) {")
            < recent.index("shotMemory = {")
            < recent.index("memoryAt = readAt;")
            < recent.index("if (!recent.length) {")
            < recent.index("return;")
        )
        # And each list that changed, as poll() does here.
        moved = recent[recent.index("historySig = historySigNext;") :]
        assert (
            moved.index("historyShots = recent;")
            < moved.index("historyChanges += 1;")
            < moved.index("dropStaleFlags(recent);")
        )
        emptied = recent[recent.index("if (!recent.length) {") :]
        assert emptied.index("historyChanges += 1;") < emptied.index("return;")

    def test_a_bean_filled_in_for_the_old_bag_is_not_saved_after_a_move(self):
        # The form filled in Kenya for bag 3. Another phone moved the shot to
        # bag 4 while the form was open, and the poll showed it.
        script = self._save_script(
            """
async function save(values, listedBag, shotBean, openBag = 3) {
  const shot = { id: 2, started_at: 't' };
  if (openBag !== null) shot.bean_bag_id = openBag;
  if (shotBean) shot.bean = shotBean;
  historyShots = [Object.assign({}, shot, { bean_bag_id: listedBag })];
  sent.length = 0;
  const done = saveShotDetails(null, shot, form(Object.assign({ note: 'sweet' }, values)));
  answer(reply(shot));
  await done;
  const body = sent[0];
  return {
    bean: 'bean' in body ? body.bean : 'left out',
    bag: 'bean_bag_id' in body ? body.bean_bag_id : 'unsent',
  };
}
const filled = { bean: 'Kenya', bag: '3', dataset: { filled: 'Kenya', filledFor: '3' } };
(async () => {
  process.stdout.write(JSON.stringify([
    await save(filled, 3),
    await save(filled, 4),
    await save(Object.assign({}, filled, { bean: 'Guji' }), 4),
    await save(filled, 4, 'Kenya'),
    await save({ bean: 'Guji', bag: '4', dataset: {
      filled: 'Guji', filledFor: '4', bagPicked: '1' } }, 5),
    await save({ bean: 'Kenya', bag: '', dataset: { filled: 'Kenya', filledFor: '' } },
      4, null, null),
  ]));
})();
"""
        )
        same, moved, typed, own, picked, unlinked = run_node(script)
        # Still on the bag it was filled in for: saved, as before.
        assert same == {"bean": "Kenya", "bag": "unsent"}
        # Moved since: left out, so the shot keeps no bean rather than the
        # old bag's name. The untouched picker sends no bag either.
        assert moved == {"bean": "left out", "bag": "unsent"}
        # A bean typed here, or the shot's own, is sent as it is.
        assert typed == {"bean": "Guji", "bag": "unsent"}
        assert own == {"bean": "Kenya", "bag": "unsent"}
        # A bag picked here goes with the bean filled in for it.
        assert picked == {"bean": "Guji", "bag": 4}
        # A shot with no bag that is on one now: the active bag's name or the
        # last bean would name another bag.
        assert unlinked == {"bean": "left out", "bag": "unsent"}

    def test_the_bag_shows_up_when_the_list_comes_after_the_shot(self):
        # The page's paintShotBag against a stub sheet. The details only
        # change their Bag row, which is there from the start; an open form
        # only gains the picker.
        script = (
            _page_function(self.page, "paintShotBag")
            + """
const shotCache = new Map([[2, { id: 2, bean_bag_id: 3 }]]);
const shotFormBags = new WeakMap();
function shotBagRow() { return { row: 'Kenya' }; }
const events = [];
function node(name) {
  return {
    name: name,
    replaceWith(other) { events.push(name + ' replaced by ' + other.row); },
  };
}
let sheet;
const document = { getElementById: () => sheet };
function stubSheet(inside) {
  sheet = {
    dataset: { shotId: '2' },
    querySelector: selector => inside[selector] || null,
  };
}
const out = {};
stubSheet({ '.shot-bag': node('old row') });
paintShotBag();
out.relabelled = events.splice(0);
// Closed, or still loading: nothing to change.
stubSheet({});
paintShotBag();
stubSheet({ '.shot-bag': node('old row') });
delete sheet.dataset.shotId;
paintShotBag();
out.closed = events.splice(0);
const added = [];
const openForm = { elements: {} };
shotFormBags.set(openForm, () => {
  added.push('picker');
  openForm.elements.bean_bag_id = {};
});
stubSheet({ '.shot-form': openForm, '.shot-bag': node('old row') });
paintShotBag();
paintShotBag();
out.form = { added: added, other: events.splice(0) };
process.stdout.write(JSON.stringify(out));
"""
        )
        out = run_node(script)
        assert out["relabelled"] == ["old row replaced by Kenya"]
        assert out["closed"] == []
        # Added once, and nothing else in the form is touched.
        assert out["form"] == {"added": ["picker"], "other": []}
        # Run each time the list is painted, and the form registers its
        # picker for it.
        apply = _page_function(self.page, "applyBeanState")
        assert "paintShotBag();" in apply
        opened = _page_function(self.page, "openShotForm")
        assert "shotFormBags.set(form, addBag);" in opened
        assert opened.index("addBag();") < opened.index("shotFormBags.set(")

    def test_a_move_on_another_phone_keeps_an_open_draft(self):
        start = self.page.index("function renderRecent(")
        recent = self.page[start : self.page.index("\n}\n", start)]
        moved = recent[recent.index("historySig = historySigNext;") :]
        assert "if (selectedShotId != null && !draftFor(sheet, open)) {" in moved
        assert "if (selectedShotId != null) showShot(" not in moved
        # A background repaint: details opened while it waits on the read
        # stay. A draft already open then is one draftFor turned down.
        assert "const drafting = !!sheet.querySelector('.shot-form');" in moved
        assert "showShot(selectedShotId, { keepEdits: !drafting });" in moved
        # Kept only on the shot it was opened for, as it was then, but for
        # its bag: after a switch back to JSON another shot can have its id,
        # and Save sends every field, so it would undo another phone's edit.
        sig = _page_function(self.page, "shotFormSig")
        fields = (
            "shot.started_at, shot.dose, shot.bean, shot.grind, shot.note, shot.rating"
        )
        assert fields in sig
        assert "bean_bag_id" not in sig
        draft = _page_function(self.page, "draftFor")
        assert "form.dataset.shot === shotFormSig(shot)" in draft
        opened = _page_function(self.page, "openShotForm")
        assert "form.dataset.shot = shotFormSig(shot);" in opened
        # The repaint that waited keeps only such a draft.
        show = _page_function(self.page, "showShot")
        assert show.index("if (keepEdits && draftFor(detail, shot)) return;") < (
            show.index("paintShot(detail, shot, reference || null);")
        )

    def test_details_opened_while_the_repaint_waits_on_the_read(self):
        # The page's own showShot and draftFor, run in node against a stub
        # sheet: the detail read is held, Edit opens the form, then the read
        # comes back with the shot as the server has it.
        script = (
            _page_function(self.page, "shotFormSig")
            + _page_function(self.page, "draftFor")
            + _page_function(self.page, "showShot")
            + """
let shotLoadToken = 0;
let shotRetryTimer = null;
let selectedShotId = 2;
const shotCache = new Map();
const references = {};
const REFERENCE_WAIT_MS = 0;
const DashboardLogic = { shotReference: () => ({ compareId: null }) };
const sheet = {
  hidden: true, className: '', dataset: { shotId: '2' }, innerHTML: '', form: null,
  querySelector(selector) { return selector === '.shot-form' ? this.form : null; },
};
const document = { getElementById: () => sheet };
let painted = 0;
function paintShot(detail) { painted += 1; detail.form = null; }
async function referenceShotFor() { return null; }
let release = null;
function loadShot() { return new Promise(resolve => { release = resolve; }); }
const was = { id: 2, started_at: 'A', dose: 18, note: 'sweet', bean_bag_id: 1 };
// openedOn: the shot as the form opened on it, or null for no form.
// read: the shot as the held read comes back with it.
async function run(keepEdits, openedOn, read) {
  painted = 0;
  sheet.form = null;
  const done = showShot(2, { keepEdits: keepEdits });
  if (openedOn) sheet.form = { dataset: { shot: shotFormSig(openedOn) } };
  release(Object.assign({}, was, read));
  await done;
  return { kept: sheet.form !== null, painted: painted };
}
(async () => {
  const outcomes = [
    await run(true, was, { bean_bag_id: 4 }),
    await run(true, was, { started_at: 'B' }),
    await run(true, was, { dose: 19, bean_bag_id: 4 }),
    await run(false, was, {}),
    await run(true, null, {}),
  ];
  process.stdout.write(JSON.stringify(outcomes));
})();
"""
        )
        moved, other, edited, foreground, none = run_node(script)
        # A background repaint keeps details opened for the shot it read,
        # whose bag alone moved.
        assert moved == {"kept": True, "painted": 0}
        # Not a draft for the shot that had the id before: Save would write
        # it to this one.
        assert other == {"kept": False, "painted": 1}
        # Not one whose dose another phone changed: Save would undo it.
        assert edited == {"kept": False, "painted": 1}
        # Not a repaint asked for in the foreground, such as Cancel.
        assert foreground == {"kept": False, "painted": 1}
        # With no form open, the shot is painted as read.
        assert none == {"kept": False, "painted": 1}

    def test_a_cached_detail_another_phone_edited_is_read_again(self):
        # The page's dropStaleFlags, draftFor, loadShot and showShot, run in
        # node: the open shot is cached and its form is open when the shot
        # list shows another phone's change.
        script = (
            _page_function(self.page, "shotFormSig")
            + _page_function(self.page, "draftFor")
            + _page_function(self.page, "dropStaleFlags")
            + _page_function(self.page, "loadShot")
            + _page_function(self.page, "showShot")
            + """
let shotLoadToken = 0;
let shotRetryTimer = null;
let selectedShotId = 2;
const shotCache = new Map();
const references = {};
const REFERENCE_WAIT_MS = 0;
const DashboardLogic = { shotReference: () => ({ compareId: null }) };
const was = {
  id: 2, started_at: 'A', dose: 18, note: 'sweet', bean_bag_id: 1,
  possible_channeling: false, channeling_at: null,
};
let historyShots = [];
let now = null;
const sheet = {
  hidden: false, className: '', dataset: { shotId: '2' }, innerHTML: '', form: null,
  querySelector(selector) { return selector === '.shot-form' ? this.form : null; },
};
const document = { getElementById: () => sheet };
let painted = [];
function paintShot(detail, shot) { painted.push(shot.dose); detail.form = null; }
async function referenceShotFor() { return null; }
let reads = 0;
async function fetch() {
  reads += 1;
  return { ok: true, json: async () => Object.assign({}, now) };
}
// As renderRecent does once the list moved: check the cache, then
// repaint the open shot unless its draft is for the shot as it is now.
async function changed(change) {
  now = Object.assign({}, was, change);
  historyShots = [now];
  shotCache.clear();
  shotCache.set(2, Object.assign({}, was));
  sheet.form = { dataset: { shot: shotFormSig(was) } };
  painted = [];
  reads = 0;
  dropStaleFlags(historyShots);
  const kept = draftFor(sheet, now);
  if (!kept) await showShot(2, { keepEdits: false });
  return { kept: kept, reads: reads, painted: painted, cached: shotCache.has(2) };
}
(async () => {
  const outcomes = [await changed({ dose: 19 }), await changed({ bean_bag_id: 4 })];
  process.stdout.write(JSON.stringify(outcomes));
})();
"""
        )
        dose, bag = run_node(script)
        # The draft goes, and the shot is read again rather than painted
        # from the cache with the old dose, which Edit would offer again.
        assert dose == {"kept": False, "reads": 1, "painted": [19], "cached": True}
        # Its bag alone moved: the draft stays and the old detail goes.
        assert bag == {"kept": True, "reads": 0, "painted": [], "cached": False}

    def test_a_read_the_summary_moved_on_from_is_not_kept(self):
        # The page's loadShot and dropStaleFlags, run in node: the summary
        # changed while the detail read was out, so nothing was cached to
        # drop then.
        script = (
            _page_function(self.page, "shotFormSig")
            + _page_function(self.page, "dropStaleFlags")
            + _page_function(self.page, "loadShot")
            + """
const shotCache = new Map();
const listed = {
  id: 2, started_at: 'T2', bean_bag_id: 2, possible_channeling: false,
  channeling_at: null, dose: 18,
};
let historyShots = [listed];
let served = null;
async function fetch() { return { ok: true, json: async () => served }; }
async function read(id, shot) {
  shotCache.clear();
  served = Object.assign({}, listed, { id: id }, shot);
  const got = await loadShot(id);
  return { returned: got === served, cached: shotCache.has(id) };
}
(async () => {
  const outcomes = [
    await read(2, {}),
    await read(2, { bean_bag_id: 1 }),
    await read(2, { started_at: 'T1' }),
    await read(2, { possible_channeling: true, channeling_at: 9.5 }),
    await read(2, { dose: 17 }),
    await read(7, { bean_bag_id: 1 }),
  ];
  process.stdout.write(JSON.stringify(outcomes));
})();
"""
        )
        agrees, moved, restamped, flagged, edited, unlisted = run_node(script)
        assert agrees == {"returned": True, "cached": True}
        # Read before another phone moved it or edited it, a clock step
        # re-stamped it, or other thresholds flagged it: shown, not kept, so
        # read again.
        assert moved == {"returned": True, "cached": False}
        assert restamped == {"returned": True, "cached": False}
        assert flagged == {"returned": True, "cached": False}
        assert edited == {"returned": True, "cached": False}
        # A shot the list doesn't name, such as a reference, is kept.
        assert unlisted == {"returned": True, "cached": True}
        load = _page_function(self.page, "loadShot")
        assert load.index("shotCache.set(id, shot);") < load.index(
            "dropStaleFlags(historyShots);"
        )

    def test_a_failed_bag_list_read_is_tried_again(self):
        start = self.page.index("async function loadBeans(")
        load = self.page[start : self.page.index("\n}\n", start)]
        failed = load[load.index("} catch (err) {") :]
        assert failed.index("beansRead = false;") < failed.index("} finally {")
        start = self.page.index("function renderBeans(")
        render = self.page[start : self.page.index("\n}\n", start)]
        assert "const retry = !beansRead && !beanReads" in render


VISUALIZER_URL = "https://visualizer.coffee/shots/15d4ec9f-7f86-4f63-b2ac-cfce8277f33f"


class TestVisualizerOutcome:
    """What the page shows after Share to Visualizer, for each answer."""

    def outcome(self, status, body):
        return call("logic.visualizerOutcome(%d, %s)" % (status, json.dumps(body)))

    def test_success_links_the_shot(self):
        done = self.outcome(200, {"id": "x", "url": VISUALIZER_URL})
        assert done["kind"] == "done"
        assert done["url"] == VISUALIZER_URL
        assert done["message"] == "Uploaded to Visualizer."
        assert done["offerFile"] is False

    def test_only_a_visualizer_shot_link_is_ever_linked(self):
        for url in (
            "https://evil.example/shots/15d4ec9f-7f86-4f63-b2ac-cfce8277f33f",
            "javascript:alert(1)",
            VISUALIZER_URL + "/../../x",
            None,
        ):
            outcome = self.outcome(200, {"url": url})
            assert outcome["kind"] == "error"
            assert outcome["url"] is None
            assert outcome["offerFile"] is True

    def test_not_set_up_offers_settings_and_the_file(self):
        setup = self.outcome(409, {"reason": "not_configured", "error": "Set it up."})
        assert setup["kind"] == "setup"
        assert setup["message"] == "Set it up."
        assert setup["offerFile"] and setup["offerSettings"]

    def test_a_suspect_shot_asks_first(self):
        assert self.outcome(409, {"reason": "volume_suspect"})["kind"] == "confirm"
        copy = call("logic.visualizerSuspectConfirm()")
        assert copy["go"] == "Upload anyway"
        assert "volume" in " ".join(copy["lines"])

    def test_errors_show_the_servers_sentence_and_the_file(self):
        cases = {
            "auth": (502, True, True, False),
            "forbidden": (502, True, True, False),
            "daily_limit": (502, True, False, False),
            "rejected": (502, True, False, False),
            "rate_limited": (502, True, False, True),
            "timeout": (504, True, False, True),
            "network": (502, True, False, True),
            "upstream": (502, True, False, True),
            "simulated": (409, True, False, False),
            "no_curve": (409, False, False, False),
            "shot_changed": (409, False, False, False),
            # Still being written on the Pi: try again in a moment.
            "not_saved": (409, True, False, True),
            # The write failed: only the next change writes it again.
            "save_failed": (409, True, False, False),
        }
        for reason, (status, file, settings, retry) in cases.items():
            outcome = self.outcome(
                status, {"reason": reason, "error": f"Said {reason}."}
            )
            assert outcome["kind"] == "error", reason
            assert outcome["message"] == f"Said {reason}.", reason
            assert outcome["offerFile"] is file, reason
            assert outcome["offerSettings"] is settings, reason
            assert outcome["retry"] is retry, reason

    def test_no_answer_and_an_odd_answer_still_read_well(self):
        offline = self.outcome(0, None)
        assert offline["kind"] == "error"
        assert "same Wi-Fi" in offline["message"]
        # The answer can be lost after the Pi took the request.
        assert "may already be on Visualizer" in offline["message"]
        assert "before you try again" in offline["message"]
        odd = self.outcome(500, "<html>")
        assert (
            odd["message"]
            == "Couldn't upload this shot. Try again, or download the file."
        )
        assert odd["offerFile"] is True

    def test_an_upload_names_the_shot_it_showed(self):
        shot = json.dumps({"id": 7, "started_at": "2026-12-15T08:00:00+00:00"})
        assert call("logic.visualizerUploadBody(%s, false)" % shot) == {
            "started_at": "2026-12-15T08:00:00+00:00"
        }
        assert call("logic.visualizerUploadBody(%s, true)" % shot) == {
            "started_at": "2026-12-15T08:00:00+00:00",
            "confirm_suspect": True,
        }
        assert call("logic.visualizerUploadBody({id: 7}, false)") == {}
        assert call("logic.visualizerUploadBody(null, true)") == {
            "confirm_suspect": True
        }

    def test_the_file_link_names_the_shot_it_showed(self):
        shot = json.dumps({"id": 7, "started_at": "2026-12-15T08:00:00+02:00"})
        assert call("logic.visualizerFileUrl(%s)" % shot) == (
            "/api/shots/7/visualizer?started_at=2026-12-15T08%3A00%3A00%2B02%3A00"
        )
        assert call("logic.visualizerFileUrl({id: 7})") == "/api/shots/7/visualizer"

    def test_account_form_body(self):
        assert call(
            "logic.visualizerAccountBody('password', {email: ' a@b.co ', password: ' pw '})"
        ) == {"body": {"email": "a@b.co", "password": " pw "}}
        assert call("logic.visualizerAccountBody('token', {token: ' t0k '})") == {
            "body": {"token": "t0k"}
        }
        assert (
            call("logic.visualizerAccountBody('password', {email: 'nope'})")["field"]
            == "email"
        )
        assert (
            call(
                "logic.visualizerAccountBody('password', {email: 'a@b.co', password: ''})"
            )["field"]
            == "password"
        )
        assert call("logic.visualizerAccountBody('token', {token: '  '})")["field"] == (
            "token"
        )

    def test_settings_text_never_shows_the_account(self):
        assert call("logic.visualizerSettingsText(false)")["title"] == "Not set up"
        saved = call("logic.visualizerSettingsText(true)")
        assert saved["title"] == "Account saved"
        assert "@" not in saved["detail"]

    def test_over_plain_http_settings_says_how_to_get_a_private_link(self):
        text = call("logic.visualizerPrivateLinkText('192.168.1.50', '8080')")
        assert text["command"] == "ssh -L 8080:localhost:8080 <user>@192.168.1.50"
        # The steps: tunnel from a computer, open it there, save it there.
        assert "From a computer, open a tunnel with the line below" in text["detail"]
        assert (
            "go to http://localhost:8080 and save the account in Settings there."
            in text["detail"]
        )
        assert "off the Wi-Fi" in text["detail"]
        assert "HTTPS or from the Pi itself" in text["detail"]
        # A phone reading this learns it shares shots once a computer saved it.
        assert "a phone too, can share shots with it." in text["detail"]
        assert "pull" not in text["detail"].lower()
        # A proxy on the page's port would mark the tunnel as plain HTTP and
        # refuse the save, so the text says to tunnel to the dashboard. The
        # page can't tell a proxy from the dashboard, so 8080 says so too: a
        # proxy can sit there when WEB_PORT moved the dashboard.
        assert (
            "save the account in Settings there. If a proxy on the Pi serves this "
            "page, change localhost:8080 in the line to the dashboard's own port "
            "(WEB_PORT, 8080 by default). Once it is saved" in text["detail"]
        )
        # Port 80 needs root on the computer, so the tunnel ends on 8080.
        text = call("logic.visualizerPrivateLinkText('raspberrypi.local', '')")
        assert text["command"] == "ssh -L 8080:localhost:80 <user>@raspberrypi.local"
        assert "http://localhost:8080 and save" in text["detail"]
        assert "change localhost:80 in the line" in text["detail"]
        text = call("logic.visualizerPrivateLinkText('[fd00::5]', '5000')")
        assert text["command"] == "ssh -L 5000:localhost:5000 <user>@fd00::5"
        assert "change localhost:5000 in the line" in text["detail"]
        # Anything odd in the address is left out rather than repeated.
        for host in ("'a b'", "'x;rm -rf /'", "undefined", "''"):
            command = call(f"logic.visualizerPrivateLinkText({host}, '70000')")[
                "command"
            ]
            assert command == "ssh -L 8080:localhost:80 <user>@<pi>"


class TestVisualizerPage:
    """The button, the Settings section and the panel, as shipped."""

    def setup_method(self):
        self.page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")

    def test_the_button_sits_next_to_the_share_card_button(self):
        bar = self.page[self.page.index('<div class="shot-bar">') :]
        bar = bar[: bar.index("</div>")]
        assert bar.index('id="shot-share"') < bar.index('id="shot-visualizer"')
        assert ">Share to Visualizer</button>" in bar
        bind = self.page[self.page.index("function bindShotShare(") :]
        bind = bind[: bind.index("\n}\n")]
        assert "bindVisualizerShare(shot);" in bind

    def test_settings_has_a_visualizer_section_with_no_logo(self):
        sheet = self.page[self.page.index('id="settings-screen"') :]
        sheet = sheet[: sheet.index('id="settings-picker"')]
        section = sheet[sheet.index('id="visualizer-label"') :]
        assert ">Visualizer</div>" in sheet
        assert 'id="visualizer-form"' in section
        assert 'name="password" type="password"' in section
        assert 'name="token" type="password"' in section
        assert "<img" not in section and "<svg" not in section
        assert "logo" not in self.page.lower().split("visualizer-label")[1][:4000]

    def test_the_fallback_is_a_plain_download_link(self):
        link = self.page[self.page.index("function visualizerFileLink(") :]
        link = link[: link.index("\n}\n")]
        assert "link.href = DashboardLogic.visualizerFileUrl(shot);" in link
        assert "link.setAttribute('download', '')" in link
        assert "'Download Visualizer file'" in link

    def test_messages_are_text_and_the_link_opens_safely(self):
        panel = self.page[self.page.index("function visualizerPanel(") :]
        panel = panel[: panel.index("\n}\n")]
        assert "line.textContent = outcome.message;" in panel
        assert "innerHTML" not in panel
        assert "open.rel = 'noopener noreferrer';" in panel
        share = self.page[self.page.index("async function shareToVisualizer(") :]
        share = share[: share.index("\n}\n")]
        assert "'X-Espresso-Dashboard': '1'" in share

    def test_typed_secrets_do_not_stay_in_the_page(self):
        close = self.page[self.page.index("function closeSettings(") :]
        close = close[: close.index("\n}\n")]
        assert "resetVisualizerForm(false);" in close
        save = self.page[self.page.index("async function saveVisualizerAccount(") :]
        save = save[: save.index("\n}\n")]
        assert save.index("if (res.ok)") < save.index("resetVisualizerForm(false);")
        # The account is sent once, in a POST body, never in a URL.
        assert "fetch('/api/visualizer', {\n      method: 'POST'" in save

    def _function(self, name):
        start = self.page.index(name)
        body = self.page[start:]
        return body[: body.index("\n}\n")]

    def test_the_account_form_is_offered_only_over_a_private_link(self):
        # Over plain HTTP from another device the password would cross the
        # Wi-Fi in clear, so the form stays hidden and Settings says how to
        # get a private link. Remove sends no secret and stays.
        paint = self._function("function paintVisualizerSettings(")
        assert "const privateLink = window.isSecureContext === true;" in paint
        assert (
            "const showForm = privateLink && (!visualizerConfigured || "
            "visualizerFormOpen);" in paint
        )
        assert "getElementById('visualizer-change').hidden = !privateLink;" in paint
        assert "getElementById('visualizer-private').hidden = privateLink;" in paint
        assert (
            "DashboardLogic.visualizerPrivateLinkText(location.hostname, "
            "location.port)" in paint
        )
        assert "innerHTML" not in paint
        card = self.page[self.page.index('id="visualizer-card"') :]
        card = card[: card.index('id="visualizer-form"')]
        assert 'id="visualizer-private" hidden' in card
        assert 'id="visualizer-remove"' in card
        # A refusal from the Pi is shown, and the typed secret is dropped.
        save = self._function("async function saveVisualizerAccount(")
        refused = save[save.index("if (res.status === 403") :]
        refused = refused[: refused.index("return;")]
        assert "form.elements.password.value = '';" in refused
        assert "form.elements.token.value = '';" in refused
        assert "showVisualizerError(answer.error);" in refused

    def test_a_stale_cached_logic_module_hides_visualizer(self):
        # Just after an update, the cached dashboard_logic.js can be the old
        # one. The button stays disabled in its place and the section hidden,
        # rather than throwing.
        ready = self._function("function visualizerLogicReady(")
        for name in (
            "visualizerOutcome",
            "visualizerSuspectConfirm",
            "visualizerSettingsText",
            "visualizerAccountBody",
            "visualizerUploadBody",
            "visualizerFileUrl",
            "visualizerPrivateLinkText",
        ):
            assert f"'{name}'" in ready
        bind = self._function("function bindVisualizerShare(")
        guard = bind[bind.index("if (!shot || !visualizerLogicReady()) {") :]
        assert guard.index("button.disabled = true;") < guard.index("return;")
        paint = self._function("function paintVisualizerSettings(")
        assert paint.index("visualizerLogicReady()") < paint.index(
            "DashboardLogic.visualizerSettingsText"
        )
        assert "getElementById('visualizer-card').hidden = !ready;" in paint
        # Closing Settings gives the page back even if the reset throws.
        close = self._function("function closeSettings(")
        assert "} finally {\n    releaseSettingsBackground();" in close

    def test_the_upload_names_the_shot_on_screen(self):
        # The confirmation sends the shot it was opened for, with the start
        # time the page showed, so the Pi never sends a newer shot instead.
        share = self._function("async function shareToVisualizer(")
        assert "DashboardLogic.visualizerUploadBody(shot, confirmed)" in share
        assert "confirm_suspect" not in share
        start = self.page.index(
            "getElementById('visualizer-dialog-go').addEventListener('click'"
        )
        go = self.page[start : self.page.index("\n});\n", start)]
        assert "shareToVisualizer(pending.shot, true);" in go

    def test_what_happened_stays_with_the_shot_that_was_shared(self):
        # After a restart a newer shot can take the id. What happened, Try
        # again and the file link stay with the shot that was shared.
        panel = self._function("function visualizerPanel(")
        assert (
            "again.addEventListener('click', () => shareToVisualizer(shot, false));"
            in panel
        )
        assert "shotCache" not in panel
        assert "visualizerFileLink(shot)" in panel
        paint = self._function("function paintVisualizerStatus(")
        assert (
            "if (!kept || kept.shot.started_at !== shown.started_at) return;" in paint
        )
        share = self._function("async function shareToVisualizer(")
        assert (
            "visualizerOutcomes.set(shot.id, { shot: shot, outcome: outcome });"
            in share
        )
        assert "visualizerShot.started_at === shot.started_at" in share
        # A shot that changed is read afresh when it is opened again.
        assert share.index("shotCache.delete(shot.id)") < share.index(
            "visualizerOutcomes.set("
        )
        assert "body.reason === 'shot_changed'" in share

    def test_a_shot_whose_start_time_moved_is_read_afresh(self):
        # A clock step re-stamps an unsynced shot. The cached detail would
        # keep sending the old start time, so the summary drops it.
        stale = self._function("function dropStaleFlags(")
        assert "cached.started_at !== shot.started_at" in stale
        assert "shotCache.delete(shot.id);" in stale
        # The poll only reaches it when the list's signature moves.
        start = self.page.index("const historySigNext = recent.map(shot => [")
        sig = self.page[start : self.page.index("].join(':')", start)]
        assert "shot.started_at" in sig

    def test_a_waiting_confirmation_keeps_its_shot(self):
        confirm = self._function("function openVisualizerConfirm(")
        assert confirm.index("if (visualizerPending)") < confirm.index(
            "visualizerPending = {"
        )
        assert "visualizerConfirmQueue.push({ shot: shot });" in confirm
        assert "visualizerShotLabel(shot)" in confirm
        label = self._function("function visualizerShotLabel(")
        assert "The shot from ${day} at ${parts.time}." in label
        assert "if (queued >= 0) visualizerConfirmQueue.splice(queued, 1);" in confirm
        # Each way out of the dialog opens the next one: both buttons' own
        # click listeners, and Escape.
        for handler in ("visualizer-dialog-cancel", "visualizer-dialog-go"):
            listener = f"getElementById('{handler}').addEventListener('click'"
            assert self.page.count(listener) == 1, handler
            wired = self.page[self.page.index(listener) :]
            wired = wired[: wired.index("\n});\n")]
            assert "nextVisualizerConfirm();" in wired, handler
        keys = self.page[self.page.index("document.addEventListener('keydown'") :]
        escape = keys[: keys.index("return;")]
        assert "closeVisualizerConfirm();\n      nextVisualizerConfirm();" in escape

    def test_an_old_account_read_never_undoes_a_save(self):
        load = self._function("async function loadVisualizer(")
        assert "const read = ++visualizerRead;" in load
        assert load.count("read !== visualizerRead") == 2
        for name in (
            "async function saveVisualizerAccount(",
            "async function removeVisualizerAccount(",
        ):
            assert "visualizerRead += 1;" in self._function(name)


class TestHistoryUpgradeNote:
    """After the move to SQLite the empty history says where the old shots are."""

    NOTE = {"folders": ["~/.baristaos"], "setting": "STORAGE_BACKEND=json"}

    def test_the_three_statements(self):
        lines = call("logic.historyUpgradeNote(%s)" % json.dumps(self.NOTE))
        assert lines[0] == "After the upgrade, history starts empty."
        assert "shots, reference shots and bean bags" in lines[1]
        assert "~/.baristaos" in lines[1]
        assert "untouched" in lines[1]
        assert "STORAGE_BACKEND=json" in lines[2]
        assert "won't show there" in lines[2]
        assert "reinstall the previous release" in lines[2]
        assert len(lines) == 3
        assert not any(
            re.search(r"\bpull", line, re.IGNORECASE) for line in lines
        ), lines

    def test_each_folder_that_holds_an_old_file_is_named(self):
        note = dict(self.NOTE, folders=["~/.baristaos", "/srv/bags"])
        lines = call("logic.historyUpgradeNote(%s)" % json.dumps(note))
        assert "in ~/.baristaos and /srv/bags, untouched." in lines[1]
        note["folders"].append("/srv/refs")
        lines = call("logic.historyUpgradeNote(%s)" % json.dumps(note))
        assert "in ~/.baristaos, /srv/bags and /srv/refs, untouched." in lines[1]

    def test_nothing_without_old_files(self):
        for value in (
            "null",
            "undefined",
            "{}",
            '{"setting": "STORAGE_BACKEND=json"}',
            '{"folders": []}',
            '{"folder": "~/.baristaos"}',
        ):
            assert call("logic.historyUpgradeNote(%s)" % value) is None

    def test_the_page_shows_it_in_the_empty_history(self):
        page = (
            Path(__file__).resolve().parents[1] / "web" / "static" / "index.html"
        ).read_text(encoding="utf-8")
        assert 'id="history-note"' in page
        assert "DashboardLogic.historyUpgradeNote(" in page
        assert "before_upgrade" in page
        # A cached dashboard_logic.js from before the update has no note:
        # the page checks for it rather than stop painting the status.
        assert "typeof DashboardLogic.historyUpgradeNote !== 'function'" in page


class TestScale:
    def test_the_live_line_shows_the_cup_and_the_flow(self):
        block = {"connected": True, "weight_g": 18.44, "flow_gs": 2}
        assert call("logic.scaleLine(%s)" % json.dumps(block)) == (
            "Cup 18.4 g · 2.0 g/s"
        )
        block["flow_gs"] = None
        assert call("logic.scaleLine(%s)" % json.dumps(block)) == "Cup 18.4 g"

    def test_the_live_line_is_empty_without_a_scale(self):
        assert call("logic.scaleLine(undefined)") == ""

    def test_a_missing_reading_is_said_not_guessed(self):
        gone = {"connected": False, "weight_g": None, "flow_gs": None}
        assert call("logic.scaleLine(%s)" % json.dumps(gone)) == "Scale not connected"
        gone["connected"] = True
        assert call("logic.scaleLine(%s)" % json.dumps(gone)) == "Scale: no reading"

    def test_settings_name_the_scale_and_its_problem(self):
        body = {
            "configured": True,
            "protocol": "decent",
            "protocols": [{"id": "decent", "label": "Decent Scale"}],
            "connected": False,
            "problem": "Can't reach the scale: not found",
        }
        text = call("logic.scaleSettingsText(%s)" % json.dumps(body))
        assert text == {"title": "Decent Scale", "detail": body["problem"]}
        empty = call("logic.scaleSettingsText({configured: false, protocols: []})")
        assert empty["title"] == "Not set up"

    def test_a_saved_shot_lists_its_yield_and_ratio(self):
        shot = {"ml": 40, "dose": 18, "yield_g": 36.4, "brew_ratio": 2.02}
        lines = call("logic.shotDetailLines(%s)" % json.dumps(shot))
        assert {"label": "Yield", "text": "36.4 g (1:2.0)"} in lines
        del shot["yield_g"], shot["brew_ratio"]
        lines = call("logic.shotDetailLines(%s)" % json.dumps(shot))
        assert "Yield" not in [line.get("label") for line in lines]
