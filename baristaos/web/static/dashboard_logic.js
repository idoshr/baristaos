// Connection copy for the dashboard. The page paints these strings, and
// the tests call the same functions, so a "live" claim cannot sneak back
// in without a failing test. No dependencies: the file is a classic
// script in the browser and a CommonJS module under node.
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.DashboardLogic = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  // The pill may say "live" only after a status payload has been applied.
  // Before that, "offline" would pretend a reading once existed.
  function pillText(connected, lastSeenAt) {
    if (connected) return "Live";
    if (lastSeenAt == null) return "Connecting…";
    return "offline";
  }

  function todayVolume(ml) {
    const n = Number(ml);
    if (!Number.isFinite(n)) return "0 ml";
    if (n >= 10000) return (n / 1000).toFixed(1) + " L";
    return Math.round(n).toLocaleString("en-US") + " ml";
  }

  // Saved shots only. The shot still running is not in the tally, so the
  // first one of the day leaves the line empty instead of "No shots yet".
  function todayLine(today, shotActive) {
    if (!today) return null;
    const shots = Number(today.shots) || 0;
    if (shots <= 0) return shotActive ? "" : "No shots yet today";
    const noun = shots === 1 ? "shot" : "shots";
    const reliable = Number(today.ml) || 0;
    if (today.volume_unreliable && reliable <= 0) return shots + " " + noun;
    return shots + " " + noun + " · " + todayVolume(today.ml) + " today";
  }

  function unreliableHint(today) {
    return today && today.volume_unreliable ? "volume unreliable" : "";
  }

  // Null while the page has never applied a payload. The banner must not
  // invent a "last seen" age from the moment the document loaded.
  function footerText(connected, lastSeenAt, now) {
    if (connected) return null;
    if (lastSeenAt == null) return "never connected";
    return staleTagText(lastSeenAt, now);
  }

  // Flow and tank cards carry numbers. They stay hidden until a payload
  // says that sensor exists, so the shell's placeholder zeros never read
  // as a measurement.
  function sensorCardVisible(hasPayload, present) {
    return !!hasPayload && !!present;
  }

  // A failed sensor publishes null, not the previous number. The page
  // must show a gap rather than throwing on toFixed.
  function formatReading(value, digits) {
    if (typeof value !== "number" || !Number.isFinite(value)) return "—";
    return value.toFixed(digits);
  }

  function readingFaulted(sensor, field) {
    if (!sensor) return true;
    if (sensor.health && sensor.health.ok === false) return true;
    return sensor[field] == null;
  }

  const POLL_FAST = 1000;
  const POLL_SLOW = 10000;
  const OFFLINE_AFTER_MISSES = 3;

  // The banner is a consequence of giving up, not of the backoff counter.
  // Retry zeroes the backoff without clearing this, so the banner stays up
  // while the immediate poll is in flight.
  function agePhrase(seconds) {
    const whole = Math.max(0, Math.round(seconds));
    if (whole < 60) return whole + " s ago";
    const minutes = Math.round(whole / 60);
    if (minutes < 60) return minutes + " min ago";
    const hours = Math.round(minutes / 60);
    return hours + " h ago";
  }

  function agePhraseFrom(lastSeenAt, now) {
    if (lastSeenAt == null || typeof now !== "number") return null;
    return agePhrase((now - lastSeenAt) / 1000);
  }

  function offlineMessage(lastSeenAt, now) {
    if (lastSeenAt == null) {
      return "Can't reach the machine yet. Is the Pi on? Same Wi-Fi?";
    }
    return (
      "Can't reach the machine. Last seen " +
      agePhraseFrom(lastSeenAt, now) +
      ". Is the Pi on? Same Wi-Fi?"
    );
  }

  function offlineBanner(connected, missed, lastSeenAt, now) {
    if (connected || missed < OFFLINE_AFTER_MISSES) {
      return { visible: false, title: "", hint: "" };
    }
    return { visible: true, title: offlineMessage(lastSeenAt, now), hint: "" };
  }

  function nextPollDelay(backoff) {
    if (backoff <= 0) return POLL_FAST;
    return Math.min(POLL_FAST * 2 ** (backoff - 1), POLL_SLOW);
  }

  function backoffAfterRetry() {
    return 0;
  }

  function tankPostAllowed(connected) {
    return !!connected;
  }

  // status is an HTTP code or null; error is the server's message or null.
  function resetFailureToast(status, error) {
    if (status || error) return "Couldn't save the refill. Try again in a moment.";
    return "Couldn't save the refill. Check the Wi-Fi and try again.";
  }

  // While offline the timer shows the last reading, even if a stale
  // payload arrives with a higher number. Online, the incoming text wins.
  function displayedShotText(online, held, incoming) {
    if (!online && held != null) return held;
    return incoming;
  }

  function showSkeletons(hasPayload) {
    return !hasPayload;
  }

  const READY_MIN_BAR = 0.8;
  const BOILER_FLOOR_BAR = 0.15;

  function boilerReading(pressure) {
    if (!Array.isArray(pressure)) return null;
    const sensor = pressure.find((item) => /boiler|steam/i.test(String(item.name || "")));
    if (!sensor || typeof sensor.bar !== "number") return null;
    return sensor.bar;
  }

  function warmingProgress(bar, readyMin) {
    const goal = readyMin || READY_MIN_BAR;
    if (typeof bar !== "number" || !(goal > 0)) return null;
    return Math.max(0, Math.min(1, bar / goal));
  }

  // Estimate only after the boiler has actually climbed. A cold start with
  // no slope yet returns null so the page shows the bar without a fake ETA.
  function warmingEtaSeconds(bar, sinceSeconds, readyMin, floor) {
    const goal = readyMin || READY_MIN_BAR;
    const base = floor == null ? BOILER_FLOOR_BAR : floor;
    if (typeof bar !== "number" || bar >= goal) return 0;
    if (typeof sinceSeconds !== "number" || sinceSeconds < 8) return null;
    const climbed = bar - base;
    if (climbed <= 0.02) return null;
    const rate = climbed / sinceSeconds;
    if (rate <= 0) return null;
    return (goal - bar) / rate;
  }

  function formatEta(seconds) {
    if (seconds == null) return null;
    if (seconds < 45) return "almost ready";
    const minutes = Math.round(seconds / 60);
    if (minutes <= 1) return "about 1 min";
    return "about " + minutes + " min";
  }

  // The heat-soak line under the state. A timer since the machine came on,
  // not the boiler bar and not a temperature. "" hides it.
  function heatSoakLine(soak) {
    if (!soak) return "";
    if (soak.ready === true) return "Heat-soaked";
    const left = soak.remaining_seconds;
    if (typeof left !== "number" || !isFinite(left)) return "";
    return "Warming up (" + Math.max(1, Math.ceil(left / 60)) + " min left)";
  }

  // One maintenance reminder, or null while that care is not due. The Pi
  // decides when it is due. Only measures with a limit are named.
  function careReminder(kind, care, now) {
    if (!care || care.due !== true) return null;
    const names = { backflush: "backflush", descale: "descale" };
    const name = names[kind];
    if (!name) return null;
    const used = [];
    if (care.limit_shots) {
      used.push(care.shots === 1 ? "1 shot" : care.shots + " shots");
    }
    if (care.limit_ml) used.push((care.ml / 1000).toFixed(1) + " L");
    const day = bagDateText(String(care.last_reset || "").slice(0, 10), now);
    return {
      title: "Time to " + name,
      detail: used.join(" and ") +
        (day ? " since the last " + name + ", " + day : " since the count started"),
    };
  }

  // The Done button. Its name says which care, also while it is armed.
  function careButton(kind, armed) {
    const text = armed ? "Tap to confirm" : "Done";
    return { text: text, name: text + ", " + kind };
  }

  function careFailureToast(status) {
    if (status) return "Couldn't save that. Try again in a moment.";
    return "Couldn't save that. Check the Wi-Fi and try again.";
  }

  // The alert banners above the state card.
  const MAX_ALERTS = 2;
  const SNOOZE_MS = 8 * 60 * 60 * 1000;

  // Shots left under one count as empty, as on the tank card.
  function tankAlert(tank) {
    if (!tank) return null;
    if (tank.empty === true || (tank.low === true && tank.shots_left === 0)) {
      return "tank-empty";
    }
    return tank.low === true ? "tank-low" : null;
  }

  // What changes with a refill or a Done, so a snooze is for one of them only.
  function tankCycle(tank) {
    return typeof tank.refills === "number" ? tank.refills : null;
  }

  function careCycle(care) {
    return care.last_reset || null;
  }

  // At most two, the most severe first. A snoozed one leaves its place to
  // the next. Overpressure and an empty tank cannot be snoozed.
  // view: { machine, tank, maintenance, live, snoozed, now }
  function alertBanners(view) {
    const found = [];
    if (view.machine && view.machine.state === "overpressure") {
      found.push({
        id: "overpressure",
        critical: true,
        icon: "warning",
        title: view.live ? "Pressure high" : "Pressure was high",
        detail: view.live
          ? "Check the pressurestat"
          : "In the last reading before it went offline. Check the pressurestat",
        action: null,
        snooze: false,
      });
    }
    const tank = tankAlert(view.tank);
    if (tank) {
      const empty = tank === "tank-empty";
      const shots = view.tank.shots_left;
      found.push({
        id: tank,
        critical: false,
        icon: "drop",
        title: empty ? "Water tank probably empty" : "Water tank low",
        detail: empty
          ? "Refill before the next shot"
          : typeof shots === "number" ? tankLead(shots) : "Time to refill",
        action: "refill",
        snooze: !empty,
        cycle: tankCycle(view.tank),
      });
    }
    ["backflush", "descale"].forEach(function (kind) {
      const care = careReminder(
        kind, view.maintenance && view.maintenance[kind], view.now
      );
      if (!care) return;
      found.push({
        id: "care-" + kind,
        critical: false,
        icon: "care",
        title: care.title,
        detail: care.detail,
        action: kind,
        snooze: true,
        cycle: careCycle(view.maintenance[kind]),
      });
    });
    const snoozed = view.snoozed || {};
    return found.filter(function (item) {
      const kept = item.snooze && snoozed[item.id];
      return !(kept && kept.until > view.now);
    }).slice(0, MAX_ALERTS);
  }

  // A banner's action button. It asks for a second tap, like the cards do.
  function alertAction(action, armed) {
    if (action !== "refill") return careButton(action, armed);
    if (armed) return { text: "Tap to confirm", name: "Tap to confirm, refill" };
    return { text: "I refilled it", name: refillControl(false).name };
  }

  // The stored snoozes, { id: { until, cycle } }. Anything unreadable, over, or further
  // off than a snooze lasts (the clock was changed) is left out.
  function readSnoozes(text, now) {
    let stored = null;
    try {
      stored = JSON.parse(text);
    } catch (err) {
      return {};
    }
    const kept = {};
    ["tank-low", "care-backflush", "care-descale"].forEach(function (id) {
      const entry = stored && stored[id];
      const until = entry && entry.until;
      if (typeof until === "number" && until > now && until <= now + SNOOZE_MS) {
        kept[id] = { until: until, cycle: entry.cycle == null ? null : entry.cycle };
      }
    });
    return kept;
  }

  // A snooze ends early once a reading says its cause is gone, or that the
  // refill or the Done came while this page was closed. A missing reading
  // says nothing, and neither does one sent before the snooze: another tab may
  // have saved it since. seen: when each was read, { tank, backflush, descale }
  function liftSnoozes(snoozed, tank, maintenance, seen) {
    const newer = function (entry, readAt) {
      return readAt > entry.until - SNOOZE_MS;
    };
    const kept = Object.assign({}, snoozed);
    const low = kept["tank-low"];
    if (low && tank && newer(low, seen.tank) && (tank.low === false || tankCycle(tank) !== low.cycle)) {
      delete kept["tank-low"];
    }
    ["backflush", "descale"].forEach(function (kind) {
      const care = maintenance && maintenance[kind];
      const entry = kept["care-" + kind];
      if (entry && care && newer(entry, seen[kind]) &&
          (care.due === false || careCycle(care) !== entry.cycle)) {
        delete kept["care-" + kind];
      }
    });
    return kept;
  }

  function formatSpokenDuration(seconds) {
    const whole = Math.max(0, Math.floor(Number(seconds) || 0));
    const hours = Math.floor(whole / 3600);
    const minutes = Math.floor(whole / 60) % 60;
    if (hours && minutes) return hours + " h " + minutes + " min";
    if (hours) return hours + " h";
    if (minutes) return minutes + " min";
    return whole + " s";
  }

  // The pill already names the state. This line only says how long.
  function durationLine(state, sinceSeconds) {
    return "for " + formatSpokenDuration(sinceSeconds);
  }

  function pillLabel(label) {
    if (!label) return "";
    if (label.indexOf("Pressure high") === 0) return "Pressure high";
    return label;
  }

  function pillKind(label) {
    const text = pillLabel(label);
    if (text === "Shot running" || text === "Steaming milk" || text === "Water running") {
      return "live";
    }
    if (text === "Pressure high") return "alert";
    if (text === "Ready for a shot") return "ready";
    if (text === "No sensor reading") return "unknown";
    if (text === "Heating") return "heating";
    if (text === "Off") return "off";
    return "quiet";
  }

  // The chip already names the state, so this line does not repeat it.
  // During a shot the aim stays put; the live verdict is a separate line.
  // Shown with the numbers, so a bad scale is not a quiet reading.
  // "shot" is the product word. Two sentences, one for the open shot
  // and one for the latest saved shot on the Now view.
  function calibrationNotice(shot) {
    if (!shot || shot.volume_suspect !== true) return null;
    return {
      text: "Flow calibration looks off. This shot volume is not reliable.",
      href: "/calibration",
      link: "How to fix",
    };
  }

  function shotCalibrationHint(shot) {
    return calibrationNotice(shot);
  }

  // A sudden pressure fall, or flow rise, during extraction (#149). The Pi
  // works the flag out when it serves the shot. The chip names it in
  // words, so it does not rest on colour; the tip is the one next step.
  const CHANNELING_LABEL = "Possible channeling";
  const CHANNELING_TIP = "Check puck prep: distribution, tamp and dose.";

  function channelingNote(shot) {
    if (!shot || shot.possible_channeling !== true) return null;
    const raw = shot.channeling_at;
    const at = typeof raw === "number" && isFinite(raw) && raw >= 0 ? raw : null;
    return {
      label: CHANNELING_LABEL,
      tip: CHANNELING_TIP,
      at: at,
      when: at === null ? "" : "at " + at.toFixed(1) + " s",
    };
  }

  // One notice on Now, and only for the newest saved shot.
  function nowCalibrationHint(machine, recent) {
    const latest = recent && recent.length ? recent[0] : null;
    return calibrationNotice(latest);
  }

  function heroDetail(machine, boilerBar) {
    if (machine.shot) return "Aiming for 25 to 30 s";
    if (machine.state === "heating" && typeof boilerBar === "number") {
      const eta = formatEta(warmingEtaSeconds(
        boilerBar, machine.since_seconds, machine.ready_min_bar, machine.off_bar
      ));
      // A goal such as 0.75 needs its second decimal on both numbers.
      const goal = machine.ready_min_bar || READY_MIN_BAR;
      const digits = Math.abs(goal * 10 - Math.round(goal * 10)) < 1e-6 ? 1 : 2;
      const base = boilerBar.toFixed(digits) + " of " + goal.toFixed(digits) + " bar";
      return eta ? base + " · " + eta + " to go" : base;
    }
    if (machine.state === "overpressure") {
      const check = "Check the pressurestat";
      if (!(Number(machine.since_seconds) >= 60)) return check;
      return "for " + formatSpokenDuration(machine.since_seconds) + " · " + check;
    }
    // since_seconds is how long the published state has been held, counted
    // from the transition into it. A duration before a minute is just
    // "for 0 s", so every state keeps that line hidden until it is real.
    if (!(Number(machine.since_seconds) >= 60)) return "";
    return durationLine(machine.state, machine.since_seconds);
  }

  // Sentence case. short / on target / long from the same window.
  function liveVerdict(seconds, windowLow, windowHigh) {
    const verdict = shotVerdict(seconds, windowLow, windowHigh);
    if (verdict.key === "fast") return "Short";
    if (verdict.key === "long") return "Long";
    return "On target";
  }

  function glanceOn(wakeHeld, pinned) {
    return !!(wakeHeld || pinned);
  }

  // Mirrors the buzz: a window the page loaded already inside is consumed
  // (no cue), and the cue fires once on the later crossing. Flash is the
  // same edge with reduced motion taken off.
  function noteShotWindow(state, inWindow, reducedMotion) {
    let shotSeen = !!state.shotSeen;
    let buzzedInWindow = !!state.buzzedInWindow;
    let buzz = false;
    let flash = false;
    if (!shotSeen && inWindow) buzzedInWindow = true;
    if (shotSeen && inWindow && !buzzedInWindow) {
      buzzedInWindow = true;
      buzz = true;
      flash = !reducedMotion;
    }
    return {
      shotSeen: true,
      buzzedInWindow: buzzedInWindow,
      buzz: buzz,
      flash: flash,
    };
  }

  function clearShotWindow() {
    return { shotSeen: false, buzzedInWindow: false };
  }

  // The bands the meters mark, as the service sends them: the head's target
  // and the boiler's ready band. Null for one it does not send.
  function meterGuides(globals, machine) {
    const band = function (low, high) {
      return typeof low === "number" && typeof high === "number" && low < high
        ? [low, high]
        : null;
    };
    const sent = globals || {};
    const state = machine || {};
    return {
      head: band(sent.head_target_low_bar, sent.head_target_high_bar),
      boiler: band(state.ready_min_bar, state.ready_max_bar),
    };
  }

  // The usual end of the scale, or further when the band needs the room.
  function meterMax(usual, band) {
    return band ? Math.max(usual, Math.ceil(Number((band[1] * 1.2).toFixed(6)))) : usual;
  }

  // Without guides, from a service that sends none: 8–10 bar on the head and
  // no band on the boiler, as before.
  function meterSpec(name, guides) {
    const key = String(name || "").toLowerCase();
    const sent = guides || {};
    if (key.indexOf("boiler") >= 0 || key.indexOf("steam") >= 0) {
      const ready = sent.boiler || null;
      return { label: "Boiler pressure", max: meterMax(2, ready), band: ready };
    }
    if (key.indexOf("head") >= 0) {
      const target = sent.head || [8, 10];
      return { label: "Head pressure", max: meterMax(12, target), band: target };
    }
    return { label: name || "Pressure", max: 12, band: null };
  }

  function meterFraction(bar, max) {
    if (typeof bar !== "number" || !isFinite(bar) || !(max > 0)) return 0;
    return Math.max(0, Math.min(1, bar / max));
  }

  // Unused here. Just after an update the previous index.html can still come
  // from the cache with this script, and it fails without meterHot.
  function meterHot(bar, band) {
    if (!band || typeof bar !== "number" || !isFinite(bar)) return false;
    return bar >= band[0] && bar <= band[1];
  }

  // The over-band part is a warning mark, so it shows only above the top of
  // the target band. Compared as the page prints it: a dial that says 10.0
  // is not over 10. Nor is one that only prints higher: 9.97 under a top of
  // 9.98.
  function showOverBand(bar, bandTop) {
    if (typeof bar !== "number" || !isFinite(bar)) return false;
    if (typeof bandTop !== "number") return false;
    return bar > bandTop && Number(bar.toFixed(1)) > bandTop;
  }

  // Where the target band sits, and the part of the reading above it, as
  // left and width percentages of the track.
  function meterMarks(bar, spec) {
    const band = spec && spec.band;
    if (!band) return { band: null, over: null, note: "" };
    const span = function (from, to) {
      const left = meterFraction(from, spec.max) * 100;
      return { left: left, width: meterFraction(to, spec.max) * 100 - left };
    };
    const over = showOverBand(bar, band[1]);
    return {
      band: span(band[0], band[1]),
      over: over ? span(band[1], bar) : null,
      note: (over ? "above the target of " : "target ") + band[0] + " to " + band[1] + " bar",
    };
  }

  function meterRank(name) {
    const key = String(name || "").toLowerCase();
    if (key.indexOf("head") >= 0) return 0;
    if (key.indexOf("boiler") >= 0 || key.indexOf("steam") >= 0) return 1;
    return 2;
  }

  // One entry per meter: the pressure sensors, then any sensor with a
  // temperature and no humidity. One with humidity is the room's, and that
  // has its own card.
  function meterList(pressure, other, guides) {
    const list = (pressure || [])
      .map(function (sensor) {
        const spec = meterSpec(sensor.name, guides);
        return {
          name: sensor.name,
          label: spec.label,
          spec: spec,
          unit: "bar",
          value: sensor.bar,
          fault: readingFaulted(sensor, "bar"),
          range: sensor.max_bar,
          health: sensor.health,
        };
      })
      .sort(function (a, b) { return meterRank(a.name) - meterRank(b.name); });
    (other || []).forEach(function (sensor) {
      if (!sensor || sensor.temperature_c === undefined) return;
      if (sensor.humidity_pct !== undefined) return;
      const label = sensor.name || "Temperature";
      list.push({
        name: sensor.name,
        label: label,
        spec: { label: label, max: 150, band: null },
        unit: "\u00b0C",
        value: sensor.temperature_c,
        fault: readingFaulted(sensor, "temperature_c"),
        range: null,
        health: sensor.health,
      });
    });
    return list;
  }

  // One wide meter beside its numbers, a pair, a compact row of three, or
  // two columns for more. No count leaves one alone across the full width.
  function meterLayout(count) {
    return ["one", "pair", "row"][count - 1] || "grid";
  }

  // "No signal", and how old the last good reading is when there was one.
  function noSignalText(health) {
    const age = health && health.last_ok_age_s;
    if (typeof age !== "number" || !isFinite(age)) return "No signal";
    return "No signal. Last reading " + agePhrase(age);
  }

  // A sensor can need a moment for its first reading.
  const FIRST_READING_S = 30;

  function gapLabel(sensor) {
    if (sensor.kind === "flow") return "Water flow sensor";
    if (sensor.kind === "climate") return "Room sensor";
    return sensor.name + " pressure sensor";
  }

  // The expected sensors that give nothing: not started at all, or no
  // reading since BaristaOS started. One that did work and lost its signal is
  // marked on its own card instead. ``none`` is true when no sensor works,
  // those included once they have been lost for a while.
  function sensorGaps(status) {
    const body = status || {};
    const uptime = typeof body.uptime === "number" ? body.uptime : 0;
    // Before the first tick the lists are empty whatever is fitted.
    if (!(uptime > 0)) return { none: false, items: [] };
    const found = [].concat(body.pressure || [], body.flow || [], body.other || []);
    const silent = function (sensor) {
      const health = sensor.health;
      return uptime >= FIRST_READING_S && !!health && health.ok === false &&
        health.last_ok_age_s == null;
    };
    const down = function (sensor) {
      const health = sensor.health;
      return silent(sensor) ||
        (!!health && health.ok === false && health.last_ok_age_s >= FIRST_READING_S);
    };
    const items = [];
    (body.expected_sensors || []).forEach(function (sensor) {
      const reading = found.find(function (entry) { return entry.name === sensor.name; });
      if (reading && !silent(reading)) return;
      const label = gapLabel(sensor);
      items.push({
        title: reading ? label + ": no data" : label + " missing",
        text: reading
          ? "No reading from " + sensor.input + " since BaristaOS started."
          : "BaristaOS could not start it on " + sensor.input + ".",
        setting: sensor.setting,
        // The only one that can be turned off.
        off: sensor.setting === "DHT_ENABLE",
      });
    });
    return { none: found.every(down), items: items };
  }

  // The end of the shot timer's track, and of the live curve under it: 40 s,
  // or further in steps of 20 when the target window needs the room.
  function shotScale(high) {
    if (typeof high !== "number" || !isFinite(high)) return HERO_CURVE_T_MAX;
    return Math.max(HERO_CURVE_T_MAX, Math.ceil((high + 5) / 20) * 20);
  }

  // fast / on target / long. The shape is what remains when colour is
  // removed: an open left chevron, a filled dot, a filled right chevron.
  function humidityLabel(percent) {
    if (typeof percent !== "number" || !isFinite(percent)) return null;
    return Math.round(percent) + "% humidity";
  }

  // Normal: a short text button on the used row. Empty: the full-width pill,
  // which still shortens its own label when the card is narrow.
  function refillControl(empty) {
    const name = "I refilled the tank";
    if (empty) {
      return {
        pill: true,
        text: "",
        long: "I refilled the tank",
        short: "I refilled it",
        name: name,
      };
    }
    return { pill: false, text: "I refilled it", long: "", short: "", name: name };
  }

  function tankMeterHidden(shotsLeft) {
    return !(Number(shotsLeft) > 0);
  }

  function tankLead(shotsLeft) {
    const count = Number(shotsLeft) || 0;
    if (count <= 0) {
      return "Tank's probably empty. Refill before the next shot.";
    }
    if (count === 1) return "About 1 shot left";
    return "About " + count + " shots left";
  }

  // Four recent tiles. The bar is the yield against a 45 ml double.
  // Short carries a minus so the word is not the only signal.
  // Desktop recent rows keep the day and the time on one line. Today is
  // the locale time only. Yesterday is spelled out. Older shots are the
  // short locale date, a comma, then the time. No fixed 12h or 24h.
  function shotWhenLine(iso, now) {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return String(iso || "");
    const time = date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    const today = now ? new Date(now) : new Date();
    if (date.toDateString() === today.toDateString()) return time;
    const yesterday = new Date(today);
    yesterday.setDate(today.getDate() - 1);
    if (date.toDateString() === yesterday.toDateString()) return "Yesterday " + time;
    const day = date.toLocaleDateString([], { month: "short", day: "numeric" });
    return day + ", " + time;
  }

  function recentAmount(value) {
    const n = Math.round(Number(value) * 10) / 10;
    if (!Number.isFinite(n)) return "0";
    return Math.abs(n - Math.round(n)) < 0.05 ? String(Math.round(n)) : n.toFixed(1);
  }

  function recentFigure(seconds, ml) {
    return recentAmount(seconds) + " s · " + recentAmount(ml) + " ml";
  }

  function recentSuspectFigure(seconds) {
    return recentAmount(seconds) + " s · ?";
  }

  function lastShotLine(shot, suspect) {
    if (!shot || typeof shot.seconds !== "number" || typeof shot.ml !== "number") {
      return "";
    }
    const figure = suspect
      ? recentSuspectFigure(shot.seconds)
      : recentFigure(shot.seconds, shot.ml);
    return "Last shot " + figure;
  }

  // How far from the volume target still counts as on it.
  const VOLUME_TOLERANCE = 0.1;

  // One plain suggestion for the next shot, from the saved shot's time and,
  // with a target set, its volume. The time decides first. Inside the
  // window, too little water means the flow was slow and too much means it
  // was fast. A suspect shot gets no hint, as it gets no verdict.
  function dialInHint(shot, windowLow, windowHigh, targetMl) {
    if (!shot || shot.volume_suspect === true) return "";
    if (typeof shot.seconds !== "number" || !isFinite(shot.seconds)) return "";
    const key = shotVerdict(shot.seconds, windowLow, windowHigh).key;
    const hasTarget = typeof targetMl === "number" && targetMl > 0
      && typeof shot.ml === "number" && isFinite(shot.ml);
    // The small slack keeps 32.4 of 36 ml, exactly 10% off, inside.
    const off = hasTarget
      && Math.abs(shot.ml - targetMl) > targetMl * VOLUME_TOLERANCE + 1e-6;
    const volume = off
      ? " \u00b7 " + recentAmount(shot.ml) + " ml, target " + recentAmount(targetMl) + " ml"
      : "";
    if (key === "fast") return "Ran fast, try a finer grind" + volume;
    if (key === "long") return "Ran long, try a coarser grind" + volume;
    if (!off) return "On target";
    return (shot.ml < targetMl
      ? "Good time, low volume, try a coarser grind"
      : "Good time, high volume, try a finer grind") + volume;
  }

  function recentTile(seconds, ml, windowLow, windowHigh, suspect) {
    if (suspect) {
      return { key: "suspect", label: "", bar: 0, mark: "", unreliable: true };
    }
    const verdict = shotVerdict(seconds, windowLow, windowHigh);
    let label = "On target";
    if (verdict.key === "fast") label = "Short";
    else if (verdict.key === "long") label = "Long";
    const volume = typeof ml === "number" && isFinite(ml) ? ml : 0;
    return {
      key: verdict.key,
      label: label,
      bar: Math.max(0, Math.min(1, volume / 45)),
      mark: verdict.key === "fast" ? "\u2212" : "",
    };
  }

  // The link is only for the shots that do not fit in the four tiles.
  // How many leading rows stay. A row stays only when every content edge
  // (figure, time, bar, verdict) is at or above the card's content limit.
  // Later rows are dropped whole so a clipped timestamp is not left showing.
  function recentRowsThatFit(rows, limit) {
    const list = Array.isArray(rows) ? rows : [];
    const edge = Number(limit);
    if (!isFinite(edge)) return 0;
    let count = list.length;
    while (count > 0) {
      const bottoms = list[count - 1] && list[count - 1].bottoms;
      const parts = Array.isArray(bottoms) ? bottoms : [];
      const past = parts.some(bottom => !(Number(bottom) <= edge));
      if (!past) break;
      count -= 1;
    }
    return count;
  }

  function allShotsLink(count, shown) {
    const total = Number(count) || 0;
    const tiles = typeof shown === "number" ? shown : 4;
    const noun = total === 1 ? "shot" : "shots";
    return {
      hidden: total <= tiles,
      text: "All " + total + " " + noun + " \u203A",
    };
  }

  // The empty history right after the move to SQLite. The server sends
  // before_upgrade only while no shot is saved yet and the previous
  // release's JSON files are still on the Pi: the folders they are in,
  // and the setting that switches back to them. Nothing is imported or
  // restored.
  function historyUpgradeNote(info) {
    const folders =
      info && Array.isArray(info.folders)
        ? info.folders.filter((item) => typeof item === "string" && item)
        : [];
    if (!folders.length) return null;
    const where =
      folders.length === 1
        ? folders[0]
        : folders.slice(0, -1).join(", ") + " and " + folders[folders.length - 1];
    const setting =
      typeof info.setting === "string" && info.setting
        ? info.setting
        : "STORAGE_BACKEND=json";
    return [
      "After the upgrade, history starts empty.",
      "Your shots, reference shots and bean bags from before the upgrade are " +
        "still in the old JSON files in " + where + ", untouched.",
      "To see them again, set " + setting + " to switch back to the JSON " +
        "files: BaristaOS returns to the old data, and shots saved since the " +
        "upgrade won't show there. Or reinstall the previous release.",
    ];
  }

  // Unused here, for a cached index.html like meterHot: the millilitres in
  // each bar.
  function flowBars(values, width) {
    const n = (values || []).length;
    return flowSeries(values, null, width, n).bars.map(function (bar, i, bars) {
      const start = Math.floor((i * n) / bars.length);
      return bar.rate * (Math.floor(((i + 1) * n) / bars.length) - start);
    });
  }

  // About 9 px bars with 4 px gaps. Extra samples are grouped so the
  // row stays that wide instead of turning into hairlines. Each bar is the
  // average ml/s over the time it covers, because groups differ in size.
  // height is against max, the 3 s peak. A bar is a shot when shots used at
  // least half of its water; anything else is a flush or other water.
  function flowSeries(values, shotMl, width, windowSeconds) {
    const series = values || [];
    const n = series.length;
    if (!n || !(windowSeconds > 0)) return { bars: [], max: 0 };
    const seconds = windowSeconds / n;
    const gap = 4;
    const bar = 9;
    const room = typeof width === "number" && width > 0 ? width : bar;
    const fit = Math.max(1, Math.floor((room + gap) / (bar + gap)));
    const count = Math.min(n, fit);
    const max = series.reduce(function (high, ml) {
      return Math.max(high, Number(ml) || 0);
    }, 0) / seconds;
    const bars = [];
    for (let i = 0; i < count; i++) {
      const start = Math.floor((i * n) / count);
      const end = Math.floor(((i + 1) * n) / count);
      let sum = 0;
      let shot = 0;
      for (let j = start; j < end; j++) {
        sum += Number(series[j]) || 0;
        shot += Number(shotMl && shotMl[j]) || 0;
      }
      const rate = sum / ((end - start) * seconds);
      bars.push({
        rate: rate,
        height: max > 0 ? rate / max : 0,
        kind: !(sum > 0) ? "" : shot >= sum / 2 ? "shot" : "other",
      });
    }
    return { bars: bars, max: max };
  }

  function shotVerdict(seconds, windowLow, windowHigh) {
    const low = typeof windowLow === "number" ? windowLow : 25;
    const high = typeof windowHigh === "number" ? windowHigh : 30;
    if (typeof seconds !== "number" || Number.isNaN(seconds)) {
      return { key: "good", label: "on target", shape: "dot" };
    }
    if (seconds < low) return { key: "fast", label: "short", shape: "chevron-left" };
    if (seconds <= high) return { key: "good", label: "on target", shape: "dot" };
    return { key: "long", label: "long", shape: "chevron-right" };
  }

  // Centers and the tap are in the same coordinate space. Equal distances
  // keep the earlier tick, so a point dead-centre never jumps to the right.
  // The stale tag names the real age of the last applied reading.
  function staleTagText(lastSeenAt, now) {
    const phrase = agePhraseFrom(lastSeenAt, now);
    if (!phrase) return "Last seen";
    return "Last seen " + phrase;
  }

  // While the machine can't be reached, the last live label and timer
  // stay off the card. Connecting… is only for a page that has no reading.
  function shownState(machine, headBar, connected, hasPayload, lastSeenAt, now) {
    if (!connected && hasPayload) {
      return {
        replace: true,
        label: "Offline",
        detail: "Readings below are from before it went offline.",
        showShot: false,
        showTarget: false,
      };
    }
    const live = livePresentation(machine, headBar);
    return {
      replace: false,
      label: live.label,
      detail: "",
      showShot: live.showShot,
      showTarget: live.showTarget,
    };
  }

  // A flush is water moving without brew-band head pressure. It must not
  // wear the shot label, the 25–30 s target, or the ratio. The Pi sends its
  // own brew threshold; this is the default, for a status without one.
  const BREW_HEAD_BAR = 2;

  function isFlush(machine, headBar) {
    if (!machine || machine.state !== "brewing") return false;
    if (typeof headBar !== "number" || !isFinite(headBar)) return false;
    const served = machine.brew_head_bar;
    return headBar < (typeof served === "number" ? served : BREW_HEAD_BAR);
  }

  function livePresentation(machine, headBar) {
    if (isFlush(machine, headBar)) {
      return { label: "Water running", showShot: false, showTarget: false };
    }
    const shot = !!(machine && machine.shot);
    return {
      label: machine && machine.label ? machine.label : "",
      showShot: shot,
      showTarget: shot,
    };
  }

  // Same scale as the shot bar, so the curve lines up under it. This is its
  // usual end: see shotScale.
  const HERO_CURVE_WIDTH = 300;
  const HERO_CURVE_HEIGHT = 100;
  const HERO_CURVE_Y_MAX = 12;
  const HERO_CURVE_T_MAX = 40;

  function curveAfter(samples) {
    if (!samples || !samples.length) return null;
    const t = Number(samples[samples.length - 1].t);
    return Number.isFinite(t) ? t : null;
  }

  // The next /api/shots/current poll. `after` is omitted until this shot
  // has a point, then it is that point's t so the server sends the tail.
  function curveRequest(state) {
    const samples = state && Array.isArray(state.samples) ? state.samples : [];
    const startedAt = state && state.startedAt ? state.startedAt : null;
    if (!startedAt || !samples.length) return { after: null };
    return { after: curveAfter(samples) };
  }

  // A cursor from the previous shot would drop the start of the new one.
  function curveNeedsFull(state, payload) {
    if (!payload || payload.active !== true) return false;
    const startedAt = state && state.startedAt;
    if (!startedAt) return false;
    return payload.started_at !== startedAt;
  }

  function applyCurrentSamples(state, payload) {
    const current = {
      startedAt: state && state.startedAt ? state.startedAt : null,
      samples: state && Array.isArray(state.samples) ? state.samples.slice() : [],
    };
    if (!payload || payload.active !== true) return current;
    const incoming = Array.isArray(payload.samples) ? payload.samples : [];
    if (current.startedAt !== payload.started_at) {
      return { startedAt: payload.started_at || null, samples: incoming.slice() };
    }
    const cursor = curveAfter(current.samples);
    const extra =
      cursor == null
        ? incoming.slice()
        : incoming.filter((point) => Number(point.t) > cursor);
    return {
      startedAt: current.startedAt,
      samples: current.samples.concat(extra),
    };
  }

  // The pour ends at the last sample that still has flow and pressure.
  // The head often falls to 0 while the meter is still ticking; that tail
  // is the pump stopping, not part of the frozen curve.
  function pourCurveSamples(samples) {
    const points = Array.isArray(samples) ? samples : [];
    let end = -1;
    for (let i = 0; i < points.length; i++) {
      const flow = Number(points[i] && points[i].flow_mls);
      const head = Number(points[i] && points[i].head_bar);
      if (flow > 0 && head > 0) end = i;
    }
    if (end < 0) return points.slice();
    return points.slice(0, end + 1);
  }

  // Live samples while a shot runs. Every other state shows the last
  // saved curve, the same way Ready does. An empty slot stays hidden.
  function heroCurveSlot(view) {
    const live = view && Array.isArray(view.liveSamples) ? view.liveSamples : [];
    const last = view && Array.isArray(view.lastSamples) ? view.lastSamples : [];
    const shotActive = !!(view && view.shotActive);
    if (shotActive) {
      if (!live.length) return { hidden: true, source: null, samples: [], label: "" };
      return {
        hidden: false,
        source: "live",
        samples: live,
        label: "This shot's pressure",
      };
    }
    const saved = pourCurveSamples(last.length ? last : live);
    if (saved.length) {
      return {
        hidden: false,
        source: last.length ? "last" : "live",
        samples: saved,
        label: "Last shot's pressure",
      };
    }
    return { hidden: true, source: null, samples: [], label: "" };
  }

  function heroY(bar) {
    return (
      (1 - Math.max(0, Math.min(HERO_CURVE_Y_MAX, bar)) / HERO_CURVE_Y_MAX) *
      HERO_CURVE_HEIGHT
    );
  }

  // Head pressure on a 0–12 bar scale, over ``scale`` seconds or the usual
  // 40. The live curve and the reference behind it both go through here, so
  // they share the axes.
  function heroPoints(samples, scale) {
    const tMax = scale || HERO_CURVE_T_MAX;
    return (samples || [])
      .filter(
        (sample) =>
          sample &&
          typeof sample.head_bar === "number" &&
          Number.isFinite(sample.head_bar) &&
          typeof sample.t === "number" &&
          Number.isFinite(sample.t)
      )
      .map((sample) => ({
        x: (Math.max(0, Math.min(tMax, sample.t)) / tMax) * HERO_CURVE_WIDTH,
        y: heroY(sample.head_bar),
      }));
  }

  function heroPath(mapped) {
    return mapped
      .map(
        (point, index) =>
          (index ? "L" : "M") + point.x.toFixed(2) + " " + point.y.toFixed(2)
      )
      .join(" ");
  }

  function heroCurveFigure(samples, scale) {
    const mapped = heroPoints(samples, scale);
    if (!mapped.length) return null;
    const tMax = scale || HERO_CURVE_T_MAX;
    const line = heroPath(mapped);
    const first = mapped[0];
    const last = mapped[mapped.length - 1];
    const area =
      line +
      " L" +
      last.x.toFixed(2) +
      " " +
      HERO_CURVE_HEIGHT.toFixed(2) +
      " L" +
      first.x.toFixed(2) +
      " " +
      HERO_CURVE_HEIGHT.toFixed(2) +
      " Z";
    const marks = [0, 1, 2, 3, 4].map((quarter) => (tMax * quarter) / 4);
    const axis = marks.map((value, index) => {
      const text =
        Math.abs(value - Math.round(value)) < 0.05
          ? String(Math.round(value))
          : value.toFixed(0);
      return index === 0 || index === marks.length - 1 ? text + " s" : text;
    });
    return {
      width: HERO_CURVE_WIDTH,
      height: HERO_CURVE_HEIGHT,
      yMax: HERO_CURVE_Y_MAX,
      tMax: tMax,
      line: line,
      area: area,
      dot: { x: Number(last.x.toFixed(2)), y: Number(last.y.toFixed(2)) },
      // Dashed 9 bar guide, the same mark as the shot view. It is not
      // the peak: a curve that reaches 12 must not be labelled 9.0.
      guideY: Number(heroY(9).toFixed(2)),
      axis: axis,
    };
  }

  function nearestTickIndex(centers, x) {
    if (!centers || !centers.length || typeof x !== "number") return -1;
    let best = 0;
    let bestDist = Infinity;
    for (let i = 0; i < centers.length; i++) {
      const dist = Math.abs(centers[i] - x);
      if (dist < bestDist) {
        bestDist = dist;
        best = i;
      }
    }
    return best;
  }

  const ACCENTS = {
    gaggia: { light: "#8C4550", dark: "#D88C99", tone: "open" },
    rancilio: { light: "#2C667F", dark: "#77A8C6", tone: "tight" },
    crema: { light: "#A04620", dark: "#E58A5C", tone: "default" },
  };

  function accentTheme(id) {
    return ACCENTS[id] || ACCENTS.crema;
  }

  // Litres when the size lands on a tenth of a litre. Anything else stays ml.
  function capacityText(ml) {
    if (typeof ml !== "number" || !isFinite(ml)) return null;
    const tenth = Math.round((ml / 1000) * 10) / 10;
    if (Math.abs(ml - tenth * 1000) < 0.51) {
      const label = tenth % 1 === 0 ? String(tenth.toFixed(0)) : tenth.toFixed(1);
      return label + " L";
    }
    return Math.round(ml).toLocaleString("en-US") + " ml";
  }

  function pressureText(bar) {
    if (typeof bar !== "number" || !isFinite(bar)) return null;
    const rounded = Math.round(bar * 10) / 10;
    const label = rounded % 1 === 0 ? String(rounded.toFixed(0)) : rounded.toFixed(1);
    return label + " bar";
  }

  function isOwnMachine(profile) {
    if (!profile || !profile.id) return false;
    if (profile.id === "generic" || profile.id === "custom" || profile.custom) return true;
    return profile.vendor === "Custom" && profile.model === "Custom";
  }

  function makerModel(profile) {
    if (!profile || isOwnMachine(profile)) return "";
    return [profile.vendor, profile.model].filter(Boolean).join(" ");
  }

  function headerForLine(profile) {
    if (!profile || !profile.id || profile.status === "machine_not_set") {
      return "Machine not set";
    }
    if (isOwnMachine(profile)) return "for your machine";
    const name = makerModel(profile);
    return name ? "for " + name : "Machine not set";
  }

  function settingsSummary(profile) {
    if (!profile || !profile.id || profile.status === "machine_not_set") {
      return { title: "Machine not set", detail: "Set your machine" };
    }
    const size = capacityText(profile.tank_capacity_ml);
    const bar = pressureText(
      typeof profile.pressure_target_bar === "number" ? profile.pressure_target_bar : 9
    );
    if (isOwnMachine(profile)) {
      return {
        title: "Custom machine",
        detail: [size ? size + " tank" : null, bar].filter(Boolean).join(" \u00b7 "),
      };
    }
    return {
      title: makerModel(profile),
      detail: [size ? size + " tank" : null, bar].filter(Boolean).join(" \u00b7 "),
    };
  }

  function modelRow(profile) {
    if (!profile || !profile.id || profile.status === "machine_not_set") {
      return { title: "Set your machine", detail: "Tank size not set" };
    }
    if (isOwnMachine(profile)) {
      const size = capacityText(profile.tank_capacity_ml);
      return {
        title: "Custom machine",
        detail: size ? size + " tank" : "Enter the tank size yourself",
      };
    }
    const size = capacityText(profile.tank_capacity_ml);
    if (profile.capacity_confirmed && profile.source_url && size) {
      return {
        title: makerModel(profile),
        detail: size + " tank \u00b7 From the maker\u2019s spec",
        sizeLabel: size + " tank",
        specLabel: "From the maker\u2019s spec",
        sourceUrl: profile.source_url,
      };
    }
    return {
      title: makerModel(profile),
      detail: "Tank size not confirmed \u00b7 Enter yours",
    };
  }

  // The settings row is a button beside the visible text, so its name is set
  // explicitly and refreshed whenever the profile changes.
  function modelButtonName(profile) {
    if (!profile || !profile.id || profile.status === "machine_not_set") {
      return "Machine model, not set. Choose";
    }
    const size = capacityText(profile.tank_capacity_ml);
    const tank = size ? ", " + size + " tank" : "";
    if (isOwnMachine(profile)) return "Machine model, custom machine" + tank + ". Change";
    return "Machine model, " + makerModel(profile) + tank + ". Change";
  }

  // The element to focus when Tab would leave the open sheet or dialog.
  // Null means the key stays with the browser, which moves inside the group.
  function focusTrapTarget(items, active, shiftKey) {
    if (!items || !items.length) return null;
    const index = items.indexOf(active);
    if (shiftKey) return index <= 0 ? items[items.length - 1] : null;
    if (index < 0 || index === items.length - 1) return items[0];
    return null;
  }

  function pickerRow(profile) {
    if (!profile) return null;
    if (profile.id === "generic" || profile.id === "custom" || profile.custom) {
      return {
        id: profile.id === "custom" ? "custom" : "generic",
        title: "My model isn\u2019t listed",
        detail: "Enter the tank size yourself",
        unlisted: true,
        sourceUrl: null,
      };
    }
    const size = capacityText(profile.tank_capacity_ml);
    const confirmed = !!(profile.capacity_confirmed && profile.source_url && size);
    return {
      id: profile.id,
      title: makerModel(profile),
      detail: confirmed
        ? size + " tank \u00b7 From the maker\u2019s spec"
        : "Tank size not confirmed \u00b7 Enter yours",
      unlisted: false,
      sourceUrl: confirmed ? profile.source_url : null,
      needsSize: !confirmed,
    };
  }

  function pickerModels(profiles, query) {
    const q = String(query || "").trim().toLowerCase();
    const listed = [];
    let unlisted = null;
    (profiles || []).forEach(function (profile) {
      if (!profile || profile.id === "custom") return;
      const row = pickerRow(profile);
      if (!row) return;
      if (row.unlisted) {
        unlisted = row;
        return;
      }
      if (!q) {
        listed.push(row);
        return;
      }
      const hay = (
        row.title + " " + (profile.vendor || "") + " " + (profile.model || "")
      ).toLowerCase();
      if (hay.indexOf(q) >= 0) listed.push(row);
    });
    if (!unlisted) {
      unlisted = pickerRow({ id: "generic", vendor: "Generic", model: "Current setup" });
    }
    const rows = listed.slice();
    rows.push(unlisted);
    return {
      rows: rows,
      emptyNote: q && !listed.length ? "No listed machine matches. You can add yours." : "",
    };
  }

  function switchConfirm(current, next, shotOpen) {
    const size = capacityText(next && next.tank_capacity_ml);
    const lines = [];
    if (size) {
      lines.push(
        "The tank size changes to " + size +
          ". Fill the tank, then tap I refilled it. Your shot history stays as it is."
      );
    }
    const cur = current && typeof current.pressure_target_bar === "number"
      ? current.pressure_target_bar : 9;
    const nxt = next && typeof next.pressure_target_bar === "number"
      ? next.pressure_target_bar : 9;
    if (cur !== nxt) lines.push("Pressure target changes to " + pressureText(nxt) + ".");
    if (shotOpen) lines.push("Switches after this shot is saved.");
    const who = isOwnMachine(next) ? "your machine" : makerModel(next);
    return {
      title: "Switch to " + who + "?",
      lines: lines,
      toast: isOwnMachine(next)
        ? "Now set up for your machine."
        : "Now set up for a " + who + ".",
    };
  }

  function shotGlobals(globals) {
    const low = globals && globals.shot_time_low_s != null ? globals.shot_time_low_s : 25;
    const high = globals && globals.shot_time_high_s != null ? globals.shot_time_high_s : 30;
    const cup = globals && globals.ml_per_cup != null ? globals.ml_per_cup : 36;
    return {
      shotTime: low + " to " + high + " s",
      cupSize: cup + " ml",
      aim: "Aiming for " + low + " to " + high + " s",
      window: low + "\u2013" + high + " s",
      low: low,
      high: high,
      targetMl: globals && globals.shot_target_ml > 0 ? globals.shot_target_ml : null,
      doseG: globals && globals.default_dose_g > 0 ? globals.default_dose_g : null,
      scale: shotScale(high),
    };
  }

  function upgradeBanner(profile) {
    if (!profile || !profile.prompt_pick_model) return null;
    return {
      text: "Which machine is this? Pick your model so the tank size and pressure target match it.",
      pick: "Pick my machine",
      later: "Not now",
    };
  }

  function shotIsOpen(machine) {
    return !!(machine && (machine.shot || machine.state === "brewing"));
  }

  function tankView(tank, profile) {
    const used = tank && typeof tank.used_ml === "number" ? Math.round(tank.used_ml) : null;
    const usedLine = used == null ? "" : used.toLocaleString("en-US") + " ml used";
    const refill = !!(tank && tank.refill_required) || !!(profile && profile.refill_required);
    const capacity = profile && typeof profile.tank_capacity_ml === "number"
      ? profile.tank_capacity_ml
      : tank && typeof tank.capacity_ml === "number" ? tank.capacity_ml : null;
    const unset = !profile || !profile.id || profile.status === "machine_not_set";
    if (refill && typeof capacity === "number") {
      return {
        mode: "refill",
        lead: "Refill needed",
        used: usedLine,
        showMeter: false,
        showRefill: true,
        note: tank && tank.volume_unreliable ? "volume unreliable" : "",
      };
    }
    if (unset || typeof capacity !== "number") {
      return {
        mode: "unset",
        lead: "Tank size not set",
        action: "Set your machine",
        used: usedLine,
        showMeter: false,
        showRefill: false,
        note: tank && tank.volume_unreliable ? "volume unreliable" : "",
      };
    }
    const shots = tank ? tank.shots_left : null;
    const over = typeof tank.used_ml === "number" && tank.used_ml > capacity;
    let note = over
      ? "That's more than this tank holds. If it's full now, tap I refilled it."
      : "";
    if (tank && tank.volume_unreliable) {
      note = note ? note + " Volume unreliable." : "volume unreliable";
    }
    return {
      mode: shots === 0 ? "empty" : "ready",
      lead: shots === 0 ? tankLead(0) : null,
      shots: shots,
      used: usedLine,
      showMeter: typeof shots === "number" && shots > 0,
      percent: tank ? tank.percent : 0,
      low: !!(tank && tank.low),
      showRefill: false,
      note: note,
    };
  }

  const CARD_THEMES = {
    light: {
      bg: "#F2EBE1", card: "#FBF8F3", ink: "#3A2A20", mute: "#735E4D", acc: "#A04620",
      notice: "#8A6230", noticeBg: "#F4E4C4",
    },
    dark: {
      bg: "#1B1511", card: "#271F19", ink: "#F2E8DC", mute: "#B5A08C", acc: "#E58A5C",
      notice: "#E6C27A", noticeBg: "#3A2C1A",
    },
  };

  function shotShareLabel(canShareFiles) {
    return canShareFiles ? "Share shot" : "Download image";
  }

  function shotCardWhen(startedAt) {
    const when = new Date(startedAt);
    if (Number.isNaN(when.getTime())) return "";
    return new Intl.DateTimeFormat(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    }).format(when);
  }

  function shotCardFilename(startedAt) {
    const when = new Date(startedAt);
    if (Number.isNaN(when.getTime())) return "baristaos-shot.png";
    const pad = function (value) { return String(value).padStart(2, "0"); };
    return "baristaos-shot-" + when.getFullYear() + "-" +
      pad(when.getMonth() + 1) + "-" + pad(when.getDate()) + "-" +
      pad(when.getHours()) + pad(when.getMinutes()) + ".png";
  }

  function shotFigure(value, unit) {
    if (typeof value !== "number" || !isFinite(value)) return null;
    const tenth = Math.round(value * 10) / 10;
    const text = Math.abs(tenth - Math.round(tenth)) < 0.05
      ? String(Math.round(tenth))
      : tenth.toFixed(1);
    return text + " " + unit;
  }

  function finiteSamples(samples, key) {
    return (samples || []).filter(function (sample) {
      return typeof sample[key] === "number" && isFinite(sample[key]);
    });
  }

  // The log keeps a beat after the pour: head is already 0 while flow is
  // still moving. The charts stop at the shot's duration. With no duration,
  // only a trailing head of 0 is left off, so a real zero in the middle stays.
  function clipShotSamples(samples, seconds) {
    const list = Array.isArray(samples) ? samples.slice() : [];
    const hasSeconds = typeof seconds === "number" && isFinite(seconds);
    if (hasSeconds) {
      return list.filter(function (sample) {
        const t = Number(sample.t);
        return isFinite(t) && t <= seconds + 1e-9;
      });
    }
    const clipped = list.slice();
    while (clipped.length) {
      const head = clipped[clipped.length - 1].head_bar;
      if (typeof head === "number" && isFinite(head) && head === 0) clipped.pop();
      else break;
    }
    return clipped;
  }

  function shotAmount(value) {
    if (typeof value !== "number" || !isFinite(value) || value <= 0) return "";
    const text = (Math.round(value * 10) / 10).toFixed(1);
    return text.slice(-2) === ".0" ? text.slice(0, -2) : text;
  }

  // Volume is measured in ml. The line says so, and it is not a weight ratio.
  function shotRatio(dose, ml) {
    const doseText = shotAmount(dose);
    const volumeText = shotAmount(ml);
    if (!doseText || !volumeText) return "";
    return doseText + " g in : " + volumeText + " ml out";
  }

  function wholeOrTenth(value) {
    return typeof value === "number" && isFinite(value) ? value.toFixed(1) : "";
  }

  // The live shot's line from the Bluetooth scale. Empty without one: the
  // status has a scale block only while a shot runs with a scale set up.
  function scaleLine(scale) {
    if (!scale) return "";
    if (!scale.connected) return "Scale not connected";
    const weight = wholeOrTenth(scale.weight_g);
    if (!weight) return "Scale: no reading";
    const flow = wholeOrTenth(scale.flow_gs);
    return "Cup " + weight + " g" + (flow ? " · " + flow + " g/s" : "");
  }

  // The Scale section of Settings, from GET /api/scale.
  function scaleSettingsText(body) {
    const scale = body || {};
    if (!scale.configured) {
      return {
        title: "Not set up",
        detail: "Add a Bluetooth scale to see the cup's weight during a shot.",
      };
    }
    const match = (scale.protocols || []).filter(function (item) {
      return item.id === scale.protocol;
    })[0];
    let detail = "Connecting…";
    if (scale.connected) detail = "Connected. Tare it with the empty cup on it before a shot.";
    else if (scale.problem) detail = scale.problem;
    return { title: match ? match.label : "Scale", detail: detail };
  }

  // The cup's weight from the scale, with the ratio when the dose is known.
  function shotYield(shot) {
    const grams = shotAmount(shot.yield_g);
    if (!grams) return "";
    const ratio = wholeOrTenth(shot.brew_ratio);
    return grams + " g" + (ratio ? " (1:" + ratio + ")" : "");
  }

  function shotDetailLines(shot) {
    const body = shot || {};
    const lines = [];
    const ratio = shotRatio(body.dose, body.ml);
    if (ratio) lines.push({ text: ratio });
    else {
      const doseText = shotAmount(body.dose);
      if (doseText) lines.push({ label: "Dose (g)", text: doseText });
    }
    const yieldText = shotYield(body);
    if (yieldText) lines.push({ label: "Yield", text: yieldText });
    [
      ["bean", "Bean"],
      ["grind", "Grind"],
      ["note", "Note"],
    ].forEach(function (pair) {
      const value = body[pair[0]];
      if (typeof value === "string" && value.trim()) {
        lines.push({ label: pair[1], text: value.trim() });
      }
    });
    if (typeof body.rating === "number" && body.rating >= 1 && body.rating <= 5) {
      lines.push({ label: "Rating", text: String(body.rating) });
    }
    return lines;
  }

  // ``bags`` is optional: ``{active, names}``, the active bag from the status
  // poll and the names of the bags GET /api/beans listed, by id. A shot with
  // no bean of its own takes its bag's name, then the active bag's, then the
  // last bean saved. A shot linked to another bag whose name is not known
  // yet never takes the active bag's name: saving it would file the shot
  // under the wrong bean. The dose prefill is the last dose saved, or before
  // there is one ``usualDose``, the DEFAULT_DOSE_G setting.
  // ``references`` is optional: the reference shots from the status poll.
  // The default reference is a shot with no bean, and it keeps its bean
  // empty here. A bean filled in would be saved with a note or a rating,
  // and the server would then clear the default.
  function shotFormDefaults(shot, memory, bags, references, usualDose) {
    const body = shot || {};
    const remembered = memory || {};
    const hasDose = typeof body.dose === "number" && isFinite(body.dose);
    const rememberedDose =
      typeof remembered.last_dose === "number" && isFinite(remembered.last_dose);
    let dose = "";
    if (hasDose) dose = body.dose;
    else if (rememberedDose) dose = remembered.last_dose;
    else if (typeof usualDose === "number" && usualDose > 0) dose = usualDose;
    const beans = bags || {};
    const names = beans.names || {};
    const linkedId = body.bean_bag_id != null ? body.bean_bag_id : null;
    // A bag number the browser cannot hold exactly may name another bag:
    // its name is not known (see bagNames).
    const exact = linkedId == null || Number.isSafeInteger(linkedId);
    const linked = linkedId != null && exact ? names[linkedId] : null;
    const activeBag = beans.active && typeof beans.active.name === "string"
      ? beans.active
      : null;
    const active = activeBag && (linkedId == null || (exact && activeBag.id === linkedId))
      ? activeBag.name
      : "";
    let bean = "";
    if (typeof body.bean === "string" && body.bean.trim()) bean = body.bean;
    else if (isDefaultReference(body, references)) bean = "";
    else if (typeof linked === "string" && linked) bean = linked;
    else if (active) bean = active;
    // A shot linked to a bag whose name is not known yet gets no guess:
    // last_bean may be another bag's, and saving a dose would store it.
    else if (linkedId == null && typeof remembered.last_bean === "string") {
      bean = remembered.last_bean;
    }
    return {
      dose: dose,
      bean: bean,
      grind: typeof body.grind === "string" ? body.grind : "",
      note: typeof body.note === "string" ? body.note : "",
      rating: typeof body.rating === "number" ? body.rating : null,
    };
  }

  // Without a canvas to measure on, a rough and generous width per letter.
  function roughTextWidth(text, font) {
    const px = Number((/(\d+)px/.exec(font) || [])[1]) || 32;
    return Array.from(text).length * px * 0.62;
  }

  // The text, or as much of its start as fits ``room`` and an ellipsis.
  function fitCardText(text, font, room, measure) {
    if (measure(text, font) <= room) return text;
    const letters = Array.from(text);
    while (letters.length) {
      letters.pop();
      const cut = letters.join("").trimEnd() + "…";
      if (measure(cut, font) <= room) return cut;
    }
    return "";
  }

  // Dose, grind and rating, two to a row from ``top`` down. A missing one
  // is left off and the next takes its place. The rating is stars, filled
  // or outlined, and the number in words, so it does not rest on colour.
  function shotCardDetails(shot, colors, pad, columnWidth, top, measure) {
    const font = "600 36px Manrope, sans-serif";
    const doseText = shotAmount(shot.dose);
    const grindText = typeof shot.grind === "string" ? beanWords(shot.grind) : "";
    const rating = shot.rating;
    const items = [];
    if (doseText) items.push({ text: "Dose " + doseText + " g" });
    if (grindText) items.push({ text: "Grind " + grindText });
    if (Number.isInteger(rating) && rating >= 1 && rating <= 5) {
      items.push({ text: rating + " of 5", rating: rating });
    }
    items.forEach(function (item, index) {
      item.x = pad + (index % 2) * columnWidth;
      item.y = top + Math.floor(index / 2) * 56;
      item.font = font;
      item.color = colors.ink;
      if (item.rating) {
        const radius = 17;
        const step = 42;
        const left = item.x;
        item.stars = [1, 2, 3, 4, 5].map(function (score) {
          return {
            x: left + radius + (score - 1) * step,
            y: item.y - 12,
            r: radius,
            filled: score <= item.rating,
          };
        });
        item.x = left + 5 * step + 10;
      } else {
        item.text = fitCardText(item.text, font, columnWidth - 24, measure);
      }
    });
    return items;
  }

  // The Possible channeling chip of the shot detail, with its time when
  // there is room for it.
  function shotCardBadge(shot, colors, x, y, room, measure) {
    const note = channelingNote(shot);
    if (!note) return null;
    const font = "700 32px Manrope, sans-serif";
    const textLeft = 68;
    const right = 28;
    let text = note.when ? note.label + " · " + note.when : note.label;
    if (textLeft + measure(text, font) + right > room) text = note.label;
    const height = 56;
    return {
      text: text,
      x: x,
      y: y,
      w: Math.ceil(textLeft + measure(text, font) + right),
      h: height,
      textX: x + textLeft,
      textY: y + 39,
      iconX: x + 24,
      iconY: y + 11,
      iconSize: 32,
      font: font,
      color: colors.ink,
      fill: colors.noticeBg,
      stroke: colors.notice,
    };
  }

  // ``size.measure`` is optional: ``(text, font)`` to a width in pixels,
  // from the canvas the card is drawn on.
  function shotCardLayout(shot, theme, size) {
    const colors = CARD_THEMES[theme] || CARD_THEMES.light;
    const width = size && size.width ? size.width : 1080;
    const height = size && size.height ? size.height : 1440;
    const measure = size && size.measure ? size.measure : roughTextWidth;
    const shotBody = shot || {};
    const seconds = shotBody.seconds;
    const samples = clipShotSamples(shotBody.samples, seconds);
    const flowSamples = finiteSamples(samples, "flow_mls");
    const headSamples = finiteSamples(samples, "head_bar");
    const lastT = samples.reduce(function (high, sample) {
      const t = Number(sample.t);
      return isFinite(t) ? Math.max(high, t) : high;
    }, 0);
    const tMax = Math.max(lastT, 0.001);
    const headPeak = headSamples.reduce(function (high, sample) {
      return Math.max(high, sample.head_bar);
    }, 0);
    const flowPeak = flowSamples.reduce(function (high, sample) {
      return Math.max(high, sample.flow_mls);
    }, 0);
    const headMax = Math.max(10, Math.ceil(headPeak));
    const flowMax = Math.max(2, Math.ceil(flowPeak || 0));
    const pad = Math.round(width * 0.07);
    const plot = {
      x: pad,
      y: Math.round(height * 0.28),
      w: width - pad * 2,
      h: Math.round(height * 0.42),
    };
    function scale(series, key, yMax) {
      return series.map(function (sample) {
        const t = Number(sample.t) || 0;
        const value = Math.max(0, sample[key]);
        return {
          x: Math.round((plot.x + (t / tMax) * plot.w) * 10) / 10,
          y: Math.round((plot.y + plot.h - (Math.min(value, yMax) / yMax) * plot.h) * 10) / 10,
        };
      });
    }
    const legend = [{ text: "Head pressure", color: colors.ink }];
    if (flowSamples.length) legend.push({ text: "Flow", color: colors.acc });
    legend.forEach(function (item, index) {
      item.x = pad + index * Math.round(width * 0.42);
      item.y = plot.y - 28;
      item.font = "600 32px Manrope, sans-serif";
    });
    const figures = [];
    const timeText = shotFigure(seconds, "s");
    const volumeText = shotFigure(shotBody.ml, "ml");
    if (timeText) figures.push({ text: timeText });
    if (volumeText) figures.push({ text: volumeText });
    const columnWidth = Math.round(plot.w / 2);
    figures.forEach(function (item, index) {
      item.x = pad + index * columnWidth;
      item.y = plot.y + plot.h + 110;
      item.font = "700 72px Manrope, sans-serif";
      item.color = colors.ink;
    });
    const beanFont = "700 44px Manrope, sans-serif";
    const beanText = typeof shotBody.bean === "string"
      ? fitCardText(beanWords(shotBody.bean), beanFont, plot.w, measure)
      : "";
    const figuresEnd = plot.y + plot.h + (figures.length ? 110 : 10);
    const details = shotCardDetails(
      shotBody, colors, pad, columnWidth, figuresEnd + 66, measure
    );
    const detailsEnd = details.length ? details[details.length - 1].y : figuresEnd;
    const footerText = shotBody.simulated === true
      ? "Demo data, not a real machine."
      : "";
    return {
      width: width,
      height: height,
      colors: colors,
      wordmark: {
        text: "BaristaOS",
        x: pad,
        y: Math.round(height * 0.1),
        font: "700 64px Manrope, sans-serif",
        color: colors.ink,
      },
      when: {
        text: shotCardWhen(shotBody.started_at),
        x: pad,
        y: Math.round(height * 0.16),
        font: "600 36px Manrope, sans-serif",
        color: colors.mute,
      },
      bean: beanText ? {
        text: beanText,
        x: pad,
        y: Math.round(height * 0.21),
        font: beanFont,
        color: colors.ink,
      } : null,
      legend: legend,
      plot: plot,
      axis: { tMax: tMax, headMax: headMax, flowMax: flowMax },
      head: scale(headSamples, "head_bar", headMax),
      flow: flowSamples.length ? scale(flowSamples, "flow_mls", flowMax) : [],
      figures: figures,
      details: details,
      badge: shotCardBadge(shotBody, colors, pad, detailsEnd + 26, plot.w, measure),
      footer: footerText ? {
        text: footerText,
        x: pad,
        y: height - pad,
        font: "600 28px Manrope, sans-serif",
        color: colors.mute,
      } : null,
      filename: shotCardFilename(shotBody.started_at),
      shareText: "A shot on BaristaOS",
    };
  }

  // ---- reference shot ----------------------------------------------------
  // A saved shot can be the reference for its bean, or the default for
  // shots without one. The server files a bean under this key, so both
  // sides must apply the same rule: trimmed, single-spaced, lower case.
  // The spaces are spelled out because \s and Python's str.split() differ
  // (U+FEFF, U+0085, U+001C to U+001F): the same set is in reference_shots.py.
  const BEAN_SPACES =
    /[\t\n\v\f\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+/;

  function beanWords(bean) {
    return bean.split(BEAN_SPACES).filter(Boolean).join(" ");
  }

  function referenceKey(bean) {
    if (typeof bean !== "string") return null;
    const text = beanWords(bean).toLowerCase();
    return text || null;
  }

  function referenceShotId(value) {
    return typeof value === "number" && Number.isInteger(value) && value >= 1
      ? value
      : null;
  }

  function beanReferenceId(references, key) {
    const beans = references && references.beans;
    if (key == null || !beans || typeof beans !== "object") return null;
    if (!Object.prototype.hasOwnProperty.call(beans, key)) return null;
    return referenceShotId(beans[key]);
  }

  // A shot with no bean that the default reference names.
  function isDefaultReference(shot, references) {
    const body = shot || {};
    const id = referenceShotId(body.id);
    if (id == null || referenceKey(body.bean) != null) return false;
    return referenceShotId(references && references.default) === id;
  }

  // The bean's own reference, then the default. One rule for the shot
  // detail and for the live curve, so the two never disagree.
  function referenceFor(bean, references) {
    if (!references || typeof references !== "object") return null;
    const own = beanReferenceId(references, referenceKey(bean));
    if (own != null) return { id: own, kind: "bean" };
    const fallback = referenceShotId(references.default);
    return fallback == null ? null : { id: fallback, kind: "default" };
  }

  // What the shot detail shows: whether this shot is the reference for its
  // bean, which other shot to lay behind it, and the action's wording.
  function shotReference(shot, references) {
    const body = shot || {};
    const id = referenceShotId(body.id);
    const key = referenceKey(body.bean);
    const own =
      key == null
        ? referenceShotId(references && references.default)
        : beanReferenceId(references, key);
    const isReference = id != null && own === id;
    const chosen = referenceFor(body.bean, references);
    const compareId = chosen && chosen.id !== id ? chosen.id : null;
    return {
      isReference: isReference,
      compareId: compareId,
      action: isReference ? "Clear reference" : "Set as reference",
    };
  }

  // Behind the live curve: the reference for the active bag's name, so a
  // bag switch moves it on the next status poll. With no bag active, the
  // reference for the last bean saved. Either way the default when that
  // bean has none. Null when the setting is off or there is nothing to show.
  // activeBean comes last: a new page that meets an older cached copy of
  // this file, which reads only lastBean, still gets the last bean's one.
  function liveReferenceId(references, lastBean, activeBean) {
    if (!references || references.live_overlay === false) return null;
    const bean =
      typeof activeBean === "string" && activeBean.trim() ? activeBean : lastBean;
    const chosen = referenceFor(bean, references);
    return chosen ? chosen.id : null;
  }

  // Says which shots the new reference is for, since the button does not.
  function referenceToast(shot, set) {
    if (!set) return "Reference cleared.";
    const bean = shot && typeof shot.bean === "string" ? beanWords(shot.bean) : "";
    return bean ? "Reference for " + bean + "." : "Reference for shots with no bean.";
  }

  // What a set or clear did, read from the references the server answered
  // with rather than from the shot on screen: another screen may have
  // changed this shot's bean meanwhile, so it was filed under another one.
  // done is false then, and the shot should be read again.
  function referenceOutcome(shot, set, references) {
    const body = shot || {};
    const id = referenceShotId(body.id);
    const key = referenceKey(body.bean);
    const held =
      key == null
        ? referenceShotId(references && references.default)
        : beanReferenceId(references, key);
    const done = id != null && (held === id) === !!set;
    return {
      done: done,
      text: done ? referenceToast(body, set) : "This shot changed on another screen.",
    };
  }

  function liveOverlaySetting(references) {
    const on = !(references && references.live_overlay === false);
    return { on: on, text: on ? "On" : "Off" };
  }

  // A difference with its sign. A true minus, like the Short verdict.
  function signedFigure(delta, unit) {
    if (typeof delta !== "number" || !isFinite(delta)) return "—";
    const tenth = Math.round(delta * 10) / 10;
    if (Math.abs(tenth) < 0.05) return "±0 " + unit;
    const size = Math.abs(tenth);
    const text =
      Math.abs(size - Math.round(size)) < 0.05
        ? String(Math.round(size))
        : size.toFixed(1);
    return (tenth > 0 ? "+" : "−") + text + " " + unit;
  }

  // This shot minus the reference. A suspect volume on either side makes
  // the yield difference unknown, shown as "?" like the rest of the page.
  function referenceDifferences(shot, reference) {
    const a = shot || {};
    const b = reference || {};
    const suspect = a.volume_suspect === true || b.volume_suspect === true;
    function diff(key) {
      const left = a[key];
      const right = b[key];
      if (typeof left !== "number" || !isFinite(left)) return null;
      if (typeof right !== "number" || !isFinite(right)) return null;
      return left - right;
    }
    return [
      {
        key: "yield",
        label: "Yield",
        text: suspect ? "?" : signedFigure(diff("ml"), "ml"),
        unreliable: suspect,
      },
      { key: "time", label: "Time", text: signedFigure(diff("seconds"), "s"), unreliable: false },
      {
        key: "peak",
        label: "Peak",
        text: signedFigure(diff("peak_head_bar"), "bar"),
        unreliable: false,
      },
    ];
  }

  // The legend is not colour alone: the reference is the dashed line.
  const REFERENCE_LEGEND = [
    { key: "shot", text: "This shot", stroke: "solid" },
    { key: "reference", text: "Reference", stroke: "dashed" },
  ];

  function referenceLegend() {
    return REFERENCE_LEGEND.map(function (item) {
      return { key: item.key, text: item.text, stroke: item.stroke };
    });
  }

  // ---- shot detail charts --------------------------------------------------
  // The page before the shot sheet draws with shotChart. It stays, because
  // that page can still be open, or cached, when this script replaces the old.
  // One SVG per series. Fixed floors keep one shot comparable with the
  // next; a peak past the floor scales that chart up.
  const SHOT_CHART = { width: 320, height: 96, pad: 6 };
  const SHOT_CHART_FLOOR = { head_bar: 12, boiler_bar: 2, flow_mls: 3 };

  function chartYMax(samples, key, floor, peak) {
    let high = typeof peak === "number" ? peak : 0;
    (samples || []).forEach(function (sample) {
      if (typeof sample[key] === "number") high = Math.max(high, sample[key]);
    });
    return high <= floor ? floor : Math.ceil(high);
  }

  function chartTMax(samples) {
    return Math.max.apply(
      null,
      (samples || []).map(function (sample) { return Number(sample.t) || 0; }).concat([0.001])
    );
  }

  // The time axis of the whole detail. With a reference it runs to the
  // later of the two shots, so both curves sit on the same seconds.
  function shotChartsTMax(samples, refSamples) {
    const own = chartTMax(samples);
    if (!Array.isArray(refSamples) || !refSamples.length) return own;
    return Math.max(own, chartTMax(refSamples));
  }

  function chartPoints(samples, key, tMax, yMax) {
    const innerW = SHOT_CHART.width - SHOT_CHART.pad * 2;
    const innerH = SHOT_CHART.height - SHOT_CHART.pad * 2;
    const points = [];
    (samples || []).forEach(function (sample) {
      const value = sample[key];
      if (typeof value !== "number" || Number.isNaN(value)) return;
      const x = SHOT_CHART.pad + (sample.t / tMax) * innerW;
      const y =
        SHOT_CHART.pad + (1 - Math.max(0, Math.min(yMax, value)) / yMax) * innerH;
      points.push([x, y]);
    });
    return points;
  }

  function chartLine(points) {
    return points
      .map(function (point, index) {
        return (index ? "L" : "M") + point[0].toFixed(1) + " " + point[1].toFixed(1);
      })
      .join(" ");
  }

  // One chart: this shot's line and fill, and the reference's line on the
  // same time axis and y-scale. Without a reference the scale and paths
  // are the ones the detail has always drawn.
  function shotChart(samples, key, options) {
    const opts = options || {};
    const floor = SHOT_CHART_FLOOR[key];
    const refSamples = Array.isArray(opts.refSamples) ? opts.refSamples : null;
    let yMax = chartYMax(samples, key, floor, opts.peak);
    if (refSamples) yMax = Math.max(yMax, chartYMax(refSamples, key, floor, opts.refPeak));
    const shared = typeof opts.tMax === "number" && isFinite(opts.tMax);
    const tMax = shared ? opts.tMax : chartTMax(samples);
    const points = chartPoints(samples, key, tMax, yMax);
    const line = chartLine(points);
    const base = (SHOT_CHART.height - SHOT_CHART.pad).toFixed(1);
    const fill = points.length
      ? line + " L" + points[points.length - 1][0].toFixed(1) + " " + base +
        " L" + points[0][0].toFixed(1) + " " + base + " Z"
      : "";
    const last = samples && samples.length ? samples[samples.length - 1].t : 0;
    // One moment marked on the time axis, such as where channeling showed.
    const markAt = opts.markAt;
    const marked = typeof markAt === "number" && isFinite(markAt) &&
      markAt >= 0 && markAt <= tMax;
    const innerW = SHOT_CHART.width - SHOT_CHART.pad * 2;
    return {
      width: SHOT_CHART.width,
      height: SHOT_CHART.height,
      pad: SHOT_CHART.pad,
      base: base,
      tMax: tMax,
      yMax: yMax,
      line: line,
      fill: fill,
      dot: points.length === 1
        ? { x: points[0][0].toFixed(1), y: points[0][1].toFixed(1) }
        : null,
      refLine: refSamples ? chartLine(chartPoints(refSamples, key, tMax, yMax)) : "",
      end: shared ? tMax : last,
      mark: marked
        ? { x: (SHOT_CHART.pad + (markAt / tMax) * innerW).toFixed(1), t: markAt }
        : null,
    };
  }

  // ---- shot sheet (issue 36) -----------------------------------------------
  // The full-screen detail of one shot: its headline figures, and one chart
  // with pressure on the left axis and flow on the right.
  const NO_FIGURE = "\u2014";

  // The cup's weight and its ratio when a scale was connected. Otherwise the
  // measured volume: ml is not a weight, so dose and ml stay side by side
  // rather than as 1:2. A suspect volume is "?", as on the rest of the page.
  function shotSheetFigures(shot, windowLow, windowHigh) {
    const body = shot || {};
    const suspect = body.volume_suspect === true;
    const doseText = shotAmount(body.dose);
    const gramsText = shotAmount(body.yield_g);
    const volumeText = shotAmount(body.ml);
    const brewRatio = wholeOrTenth(body.brew_ratio);
    let yieldText = NO_FIGURE;
    if (gramsText) yieldText = gramsText + " g";
    else if (suspect) yieldText = "?";
    else if (volumeText) yieldText = volumeText + " ml";
    let ratio = NO_FIGURE;
    if (gramsText) ratio = brewRatio ? "1:" + brewRatio : NO_FIGURE;
    else if (doseText && suspect) ratio = "?";
    else if (doseText && volumeText) ratio = doseText + " g : " + volumeText + " ml";
    const timed = typeof body.seconds === "number" && isFinite(body.seconds);
    const peak = wholeOrTenth(body.peak_head_bar);
    const verdict = timed && !suspect
      ? recentTile(body.seconds, body.ml, windowLow, windowHigh) : null;
    return {
      time: timed ? body.seconds.toFixed(1) + " s" : NO_FIGURE,
      yield: yieldText,
      ratio: ratio,
      verdict: verdict ? { key: verdict.key, label: verdict.label } : null,
      tiles: [
        { label: "Dose", text: doseText ? doseText + " g" : NO_FIGURE },
        { label: "Yield", text: yieldText },
        { label: "Ratio", text: ratio },
        { label: "Peak", text: peak ? peak + " bar" : NO_FIGURE },
      ],
    };
  }

  // Every row is there from the start, so nothing moves once it is filled in.
  function shotSheetRows(shot) {
    const body = shot || {};
    const text = function (value) {
      return typeof value === "string" && value.trim() ? value.trim() : NO_FIGURE;
    };
    const rated = typeof body.rating === "number" && body.rating >= 1 && body.rating <= 5;
    return [
      { label: "Bean", text: text(body.bean) },
      { label: "Grind", text: text(body.grind) },
      { label: "Rating", text: rated ? String(body.rating) : NO_FIGURE },
      { label: "Note", text: text(body.note) },
    ];
  }

  // The shots either side of this one. The list is newest first, so the
  // previous shot is the one after it.
  function shotNeighbours(shots, id) {
    const list = Array.isArray(shots) ? shots : [];
    const index = list.findIndex(function (shot) { return shot.id === id; });
    const idAt = function (at) { return list[at] ? list[at].id : null; };
    if (index < 0) return { previous: null, next: null };
    return { previous: idAt(index + 1), next: idAt(index - 1) };
  }

  // Both axes have four steps, so one set of grid lines serves the two.
  function sheetAxisMax(floor, values) {
    const high = values.reduce(function (most, value) {
      return typeof value === "number" && isFinite(value) ? Math.max(most, value) : most;
    }, floor);
    return Math.ceil(high / 4 - 1e-9) * 4;
  }

  function timedSamples(samples) {
    return (Array.isArray(samples) ? samples : []).filter(function (sample) {
      return sample && typeof sample.t === "number" && isFinite(sample.t);
    });
  }

  // Paths are on a 1000 by 1000 grid that the page stretches over the plot.
  // Labels and marks are fractions of it, laid over the plot as text.
  // options: refSamples, windowLow, windowHigh, markAt, and the saved peaks
  // (peakHead, peakFlow, refPeakHead, refPeakFlow): a peak can fall between
  // two samples.
  function shotSheetChart(samples, options) {
    const opts = options || {};
    const own = timedSamples(samples);
    const ref = timedSamples(opts.refSamples);
    const all = own.concat(ref);
    const values = function (key) {
      return all.map(function (sample) { return sample[key]; });
    };
    const low = typeof opts.windowLow === "number" ? opts.windowLow : 25;
    const high = typeof opts.windowHigh === "number" ? opts.windowHigh : 30;
    // Always past the target window, so a short shot shows how short it was.
    const tMax = Math.max(shotChartsTMax(own, ref), high + 2);
    const barMax = sheetAxisMax(12, values("head_bar").concat(
      values("boiler_bar"), [opts.peakHead, opts.refPeakHead]));
    const flowMax = sheetAxisMax(4, values("flow_mls").concat(
      [opts.peakFlow, opts.refPeakFlow]));
    const points = function (list, key, max) {
      return finiteSamples(list, key).map(function (sample) {
        const share = Math.max(0, Math.min(1, sample[key] / max));
        return [Math.max(0, sample.t) / tMax * 1000, (1 - share) * 1000];
      });
    };
    // One reading alone is a dot: a line to itself, with round ends.
    const line = function (list) {
      return chartLine(list.length === 1 ? list.concat(list) : list);
    };
    const flow = points(own, "flow_mls", flowMax);
    const steps = [0, 1, 2, 3, 4];
    const step = tMax <= 40 ? 10 : tMax <= 90 ? 20 : 60;
    const timeTicks = [];
    for (let t = 0; t <= tMax; t += step) timeTicks.push({ value: t, at: t / tMax });
    const marked = typeof opts.markAt === "number" && opts.markAt >= 0 && opts.markAt <= tMax;
    return {
      tMax: tMax,
      barMax: barMax,
      flowMax: flowMax,
      barTicks: steps.map(function (n) { return { value: barMax / 4 * n, at: 1 - n / 4 }; }),
      flowTicks: steps.map(function (n) { return { value: flowMax / 4 * n, at: 1 - n / 4 }; }),
      timeTicks: timeTicks,
      window: { from: low / tMax, to: high / tMax },
      guide: 1 - 9 / barMax,
      head: line(points(own, "head_bar", barMax)),
      boiler: line(points(own, "boiler_bar", barMax)),
      flow: line(flow),
      flowFill: flow.length > 1
        ? chartLine(flow) + " L" + flow[flow.length - 1][0].toFixed(1) + " 1000 L" +
          flow[0][0].toFixed(1) + " 1000 Z"
        : "",
      refHead: line(points(ref, "head_bar", barMax)),
      refFlow: line(points(ref, "flow_mls", flowMax)),
      mark: marked ? opts.markAt / tMax : null,
    };
  }

  // The reading nearest a moment, for the crosshair.
  function shotReadingAt(samples, t) {
    const list = timedSamples(samples);
    if (!list.length || typeof t !== "number" || !isFinite(t)) return null;
    return list.reduce(function (best, sample) {
      return Math.abs(sample.t - t) < Math.abs(best.t - t) ? sample : best;
    });
  }

  const SCRUB_STEP_S = 0.5;
  const SCRUB_PAGE_S = 5;

  // Where a key moves the crosshair, or null for a key that does not. It
  // moves to another reading, also across a gap longer than a step, and stays
  // on the first or last one when there is none beyond it.
  // With no crosshair yet, any of the keys starts it from the first reading.
  function shotScrubKey(samples, t, key) {
    const list = timedSamples(samples);
    if (!list.length) return null;
    const first = list[0].t;
    const last = list[list.length - 1].t;
    const move = {
      ArrowRight: SCRUB_STEP_S, ArrowUp: SCRUB_STEP_S, PageUp: SCRUB_PAGE_S,
      ArrowLeft: -SCRUB_STEP_S, ArrowDown: -SCRUB_STEP_S, PageDown: -SCRUB_PAGE_S,
    }[key];
    if (key === "Home") return first;
    if (key === "End") return last;
    if (!move) return null;
    if (typeof t !== "number") return first;
    const wanted = t + move;
    const passed = list.filter(function (sample) {
      return move > 0 ? sample.t >= wanted - 1e-6 : sample.t <= wanted + 1e-6;
    });
    if (!passed.length) return move > 0 ? last : first;
    return move > 0 ? passed[0].t : passed[passed.length - 1].t;
  }

  // The crosshair's words. A suspect volume makes the flow "?" too: it comes
  // from the same pulses.
  function shotReadingText(reading, suspect) {
    if (!reading) return "";
    const figure = function (value, unit) {
      const text = wholeOrTenth(value);
      return (text || NO_FIGURE) + " " + unit;
    };
    const parts = [
      reading.t.toFixed(1) + " s",
      figure(reading.head_bar, "bar"),
      suspect ? "? ml/s" : figure(reading.flow_mls, "ml/s"),
    ];
    if (wholeOrTenth(reading.boiler_bar)) {
      parts.push("boiler " + figure(reading.boiler_bar, "bar"));
    }
    return parts.join(" \u00b7 ");
  }

  // The chart in words, for a screen reader.
  function shotChartSummary(shot, samples, options) {
    const body = shot || {};
    const opts = options || {};
    const list = timedSamples(samples);
    if (!list.length) return "";
    const peakOf = function (key, unit, name) {
      const top = finiteSamples(list, key).reduce(function (best, sample) {
        return !best || sample[key] > best[key] ? sample : best;
      }, null);
      return top
        ? name + " peaks at " + top[key].toFixed(1) + " " + unit + ", " +
          top.t.toFixed(1) + " s in."
        : "No " + name.toLowerCase() + " readings.";
    };
    const out = [
      "Pressure and flow over " + list[list.length - 1].t.toFixed(1) + " seconds.",
      peakOf("head_bar", "bar", "Pressure"),
      body.volume_suspect === true
        ? "The flow is not reliable." : peakOf("flow_mls", "ml/s", "Flow"),
    ];
    if (typeof body.seconds === "number" && isFinite(body.seconds)) {
      const verdict = shotVerdict(body.seconds, opts.windowLow, opts.windowHigh).key;
      const where = { fast: "before", good: "inside", long: "after" }[verdict];
      const low = typeof opts.windowLow === "number" ? opts.windowLow : 25;
      const high = typeof opts.windowHigh === "number" ? opts.windowHigh : 30;
      out.push("The shot ended " + where + " the target window, " + low + " to " + high +
        " seconds.");
    }
    if (typeof opts.markAt === "number") {
      out.push("Possible channeling marked at " + opts.markAt.toFixed(1) + " s.");
    }
    if (opts.reference) out.push("The reference shot is shown as dashed lines.");
    return out.join(" ");
  }

  // The reference behind the live curve, on the hero's own scale.
  function heroReferenceLine(samples, scale) {
    const mapped = heroPoints(samples, scale);
    return mapped.length ? heroPath(mapped) : "";
  }

  // ---- Bean bags (issue 148) -------------------------------------------
  // The server works out every figure from the shots: remaining_g never
  // goes below 0, over_g says how far the doses went past the weight, and
  // low is shots_left below the threshold. These only put them in words.

  function plural(count, one, many) {
    return count + " " + (count === 1 ? one : many);
  }

  function grams(value) {
    const n = Math.round(Number(value) * 10) / 10;
    if (!Number.isFinite(n)) return "0 g";
    const whole = Math.abs(n - Math.round(n)) < 0.05;
    return (whole ? String(Math.round(n)) : n.toFixed(1)) + " g";
  }

  function roastAgeText(days) {
    if (typeof days !== "number" || !isFinite(days) || days < 0) return "";
    if (days === 0) return "roasted today";
    return plural(days, "day", "days") + " off roast";
  }

  // "about 5 shots left", or grams when there is no usual dose yet.
  function bagAmountText(bag) {
    if (!bag) return "";
    const remaining = Number(bag.remaining_g) || 0;
    if (remaining <= 0) return "0 g left";
    const shots = bag.shots_left;
    if (typeof shots !== "number" || !isFinite(shots)) return grams(remaining) + " left";
    if (shots < 1) return "less than 1 shot left";
    return "about " + plural(shots, "shot", "shots") + " left";
  }

  // The Now view's line: "Kiambu · 12 days off roast · about 5 shots left".
  function beanLine(bag) {
    if (!bag || typeof bag.name !== "string" || !bag.name) return "";
    const parts = [bag.name];
    const age = roastAgeText(bag.days_since_roast);
    if (age) parts.push(age);
    parts.push(bagAmountText(bag));
    return parts.join(" · ");
  }

  // Shots with no dose do not move the amount left. Say so, once there are any.
  function beanUndosedText(bag) {
    const count = bag && Number(bag.undosed_shots);
    if (!count || count < 1) return "";
    return count === 1
      ? "1 shot had no dose, so it isn't counted."
      : count + " shots had no dose, so they aren't counted.";
  }

  // The dashboard notice, separate from the tank's. Doses past the bag's
  // weight come first: that is why the amount shows 0 rather than less.
  function beanNotice(bag) {
    if (!bag || typeof bag.name !== "string") return null;
    const over = Number(bag.over_g) || 0;
    if (over > 0) {
      return {
        kind: "over",
        text: "Shots from " + bag.name + " add up to " + grams(over) +
          " more than the bag's " + grams(bag.weight_g) +
          ". Check its weight or the doses.",
      };
    }
    if (bag.low !== true) return null;
    if (!(Number(bag.shots_left) >= 1)) {
      return { kind: "low", text: bag.name + " is almost out: less than 1 shot left." };
    }
    return {
      kind: "low",
      text: bag.name + " is running low: about " +
        plural(bag.shots_left, "shot", "shots") + " left.",
    };
  }

  // A calendar day (YYYY-MM-DD) as the short local date. Built as a local
  // date: new Date("2026-12-03") would be midnight UTC, the day before
  // west of Greenwich. The year shows when it is not this year.
  function bagDateText(day, now) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day || "");
    if (!match) return "";
    const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    const today = now ? new Date(now) : new Date();
    const options = { month: "short", day: "numeric" };
    if (date.getFullYear() !== today.getFullYear()) options.year = "numeric";
    return date.toLocaleDateString([], options);
  }

  // Bars as a share of the tallest. Every bar carries its count in words.
  function statBars(rows, label) {
    const list = Array.isArray(rows) ? rows : [];
    const top = Math.max(1, ...list.map(row => Number(row.shots) || 0));
    return list.map(row => {
      const shots = Number(row.shots) || 0;
      return { label: label(row), shots: shots, height: Math.round((shots / top) * 100) };
    });
  }

  // The Shot stats section, from GET /api/shots/stats. With no saved shots
  // the figures read zero and there are no charts, only a line saying so.
  // When every saved volume is suspect there is no average, not a zero one.
  function shotStatsView(stats, now) {
    if (!stats || typeof stats.count !== "number") return null;
    const suspect = Number(stats.suspect_shots) || 0;
    const weekday = row => {
      const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(row.date || "");
      if (!match) return "";
      return new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
        .toLocaleDateString([], { weekday: "short" });
    };
    const noAverageMl = stats.count > 0 && stats.average_ml == null;
    let note = "";
    if (!stats.count) note = "No saved shots yet.";
    else if (suspect) {
      note = plural(suspect, "shot", "shots") +
        " with an unreliable volume left out of the water and the average volume.";
    }
    return {
      figures: [
        { label: "Saved shots", value: stats.count.toLocaleString("en-US") },
        { label: "Water used", value: todayVolume(stats.water_ml) },
        { label: "Average time", value: (Number(stats.average_seconds) || 0).toFixed(1) + " s" },
        {
          label: "Average volume",
          value: noAverageMl ? "—" : (Number(stats.average_ml) || 0).toFixed(1) + " ml",
        },
      ],
      note: note,
      days: stats.count ? statBars(stats.days, weekday) : [],
      weeks: stats.count ? statBars(stats.weeks, row => bagDateText(row.start, now)) : [],
    };
  }

  // The Beans section row: name, then who roasted it and when, then grams.
  // An archived bag is done with: its roast date, not its age, and no
  // estimate of shots left.
  function bagRowLines(bag, now) {
    if (!bag) return null;
    const meta = [];
    if (bag.roaster) meta.push(bag.roaster);
    const age = bag.archived ? "" : roastAgeText(bag.days_since_roast);
    if (age) meta.push(age);
    else if (bag.roast_date) meta.push("roasted " + bagDateText(bag.roast_date, now));
    if (bag.open_date) meta.push("opened " + bagDateText(bag.open_date, now));
    let amount = grams(bag.remaining_g) + " of " + grams(bag.weight_g) + " left";
    const estimate = !bag.archived && typeof bag.shots_left === "number";
    if (estimate && Number(bag.remaining_g) > 0) {
      amount += bag.shots_left < 1
        ? " · less than 1 shot"
        : " · about " + plural(bag.shots_left, "shot", "shots");
    }
    const notice = beanNotice(bag);
    return {
      title: bag.name,
      meta: meta.join(" · "),
      amount: amount,
      undosed: beanUndosedText(bag),
      notice: notice && notice.kind === "over" ? notice.text : "",
    };
  }

  // The active bag first, then the other open bags and the archived ones,
  // each newest first (the API's order).
  function bagGroups(bags, activeId) {
    const list = Array.isArray(bags) ? bags : [];
    const active = list.find(function (bag) { return bag.id === activeId && !bag.archived; });
    return {
      active: active || null,
      open: list.filter(function (bag) { return !bag.archived && bag !== active; }),
      archived: list.filter(function (bag) { return bag.archived; }),
    };
  }

  // Bag names by id, for the shot form's bean prefill. A bag number too
  // large for the browser to hold exactly is left out: two such numbers
  // can read as one, and the name would be the other bag's.
  function bagNames(bags) {
    const names = {};
    (Array.isArray(bags) ? bags : []).forEach(function (bag) {
      if (isBag(bag) && Number.isSafeInteger(bag.id)) {
        names[bag.id] = bag.name;
      }
    });
    return names;
  }

  function isBag(bag) {
    return Boolean(bag) && typeof bag.id === "number" && typeof bag.name === "string";
  }

  // A bag as the shot form names it. Two bags often share a name (the
  // same coffee bought again), so a repeated name adds the roast date. The
  // bag's number is added too when there is no roast date, or another bag
  // of that name has the same one. An archived bag says so.
  function shotBagLabel(bag, list) {
    let label = bag.name;
    const twins = list.filter(function (other) {
      return other !== bag && other.name === bag.name;
    });
    if (twins.length) {
      const roasted = bagDateText(bag.roast_date);
      const sameDay = twins.some(function (other) {
        return bagDateText(other.roast_date) === roasted;
      });
      if (roasted) label += " · roasted " + roasted;
      if (!roasted || sameDay) label += " · bag " + bag.id;
    }
    return bag.archived ? label + " (archived)" : label;
  }

  // A bag a shot names that the list cannot show: it lacks it, or the
  // number is too large to look up (see shotBagChoices).
  function unlistedBagLabel(id) {
    return Number.isSafeInteger(id)
      ? "Bag " + id + " (not in the list)"
      : "Bag number too large to show";
  }

  // The shot form's bag choices: no bag, the open bags, then the archived
  // ones, each newest first (the API's order). An archived bag stays a
  // choice, so a shot can go back to the bag it was made with. The bag the
  // shot names stays one even when the list lacks it, so the form shows
  // the shot as it is. Values are strings, as a select's are. A bag number
  // too large for the browser to hold exactly is no choice: two such
  // numbers can read as one, so picking it, or naming it, could mean
  // another bag. A shot on one shows that, disabled, so Save sends nothing.
  function shotBagChoices(bags, currentId) {
    const list = (Array.isArray(bags) ? bags : []).filter(isBag);
    const exact = list.filter(function (bag) { return Number.isSafeInteger(bag.id); });
    const groups = bagGroups(exact, null);
    const choices = [{ value: "", label: "No bag" }];
    groups.open.concat(groups.archived).forEach(function (bag) {
      choices.push({ value: String(bag.id), label: shotBagLabel(bag, list) });
    });
    const known = exact.some(function (bag) { return bag.id === currentId; });
    if (typeof currentId === "number" && !known) {
      const own = { value: String(currentId), label: unlistedBagLabel(currentId) };
      if (!Number.isSafeInteger(currentId)) own.disabled = true;
      choices.push(own);
    }
    return choices;
  }

  // What to send as bean_bag_id for the bag picked in the shot form:
  // undefined when it is the bag the shot already names (send nothing),
  // null for no bag, else the bag's id. A bag picked by hand (byHand) is
  // sent even when it is the one the form opened on: another phone may
  // have moved the shot since, and picking that bag moves it back. A bag
  // number the browser cannot hold exactly is never sent (see
  // shotBagChoices).
  function shotBagChange(currentId, value, byHand) {
    const current = typeof currentId === "number" ? currentId : null;
    const picked = value === "" || value == null ? null : Number(value);
    if (picked !== null && !(Number.isSafeInteger(picked) && picked >= 1)) return undefined;
    return picked === current && byHand !== true ? undefined : picked;
  }

  // The bag a saved shot counts against, for its details, as the form's
  // picker names it. Empty with no bag, or before the bags have been read.
  function shotBagText(shot, bags) {
    const id = shot && typeof shot.bean_bag_id === "number" ? shot.bean_bag_id : null;
    if (id === null || !Array.isArray(bags)) return "";
    const list = bags.filter(isBag);
    const bag = Number.isSafeInteger(id)
      ? list.find(function (item) { return item.id === id; })
      : null;
    return bag ? shotBagLabel(bag, list) : unlistedBagLabel(id);
  }

  // True when a shot in both lists of saved shots counts against another
  // bag in the second: another phone moved it, so two bags' amounts moved.
  function shotBagMoved(before, after) {
    if (!Array.isArray(before) || !Array.isArray(after)) return false;
    return after.some(function (shot) {
      if (!shot) return false;
      const was = before.find(function (item) { return !!item && item.id === shot.id; });
      return !!was && was.bean_bag_id !== shot.bean_bag_id;
    });
  }

  // The low-bag notice choices: off, or 1 to 10 shots, plus a value set
  // another way (the API takes up to 20) so the select can show it.
  function lowShotsChoices(current) {
    const values = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10];
    if (typeof current === "number" && values.indexOf(current) < 0) values.push(current);
    values.sort(function (a, b) { return a - b; });
    return values.map(function (value) {
      return { value: value, label: value === 0 ? "Off" : "Below " + plural(value, "shot", "shots") };
    });
  }

  // The bag form's fields as the API wants them. Blank optional text is
  // null, which clears it. A weight that is not a number is sent as null,
  // so the server answers "Weight is required." against that field.
  function bagFormBody(values) {
    const raw = values || {};
    const text = function (value) {
      const trimmed = typeof value === "string" ? value.trim() : "";
      return trimmed ? trimmed : null;
    };
    const weightText = typeof raw.weight_g === "string" ? raw.weight_g.trim() : "";
    const weight = weightText === "" ? null : Number(weightText);
    return {
      name: typeof raw.name === "string" ? raw.name : "",
      roaster: text(raw.roaster),
      roast_date: text(raw.roast_date),
      weight_g: Number.isFinite(weight) ? weight : null,
      open_date: text(raw.open_date),
    };
  }

  // ---- Visualizer ---------------------------------------------------------
  // The Pi uploads, so the browser only ever sees what happened. Every
  // answer of POST /api/shots/{id}/visualizer becomes one of:
  //   done      uploaded; url is the shot on visualizer.coffee
  //   confirm   the volume is suspect: ask, then send confirm_suspect
  //   setup     no account saved: offer Settings and the file
  //   error     anything else: the server's sentence, and the file
  const VISUALIZER_SHOT_URL =
    /^https:\/\/visualizer\.coffee\/shots\/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;
  const VISUALIZER_FALLBACK =
    "Couldn't upload this shot. Try again, or download the file.";

  function visualizerShotUrl(url) {
    return typeof url === "string" && VISUALIZER_SHOT_URL.test(url) ? url : null;
  }

  // ``status`` 0 means the Pi itself did not answer.
  function visualizerOutcome(status, body) {
    const answer = body && typeof body === "object" ? body : {};
    const said = typeof answer.error === "string" && answer.error.trim()
      ? answer.error.trim()
      : "";
    if (status === 200) {
      const url = visualizerShotUrl(answer.url);
      if (url) {
        return {
          kind: "done", message: "Uploaded to Visualizer.", url: url,
          offerFile: false, offerSettings: false, retry: false,
        };
      }
      return {
        kind: "error", message: VISUALIZER_FALLBACK, url: null,
        offerFile: true, offerSettings: false, retry: true,
      };
    }
    if (status === 0) {
      return {
        kind: "error",
        // The Pi may have taken the request before the answer was lost.
        message: "Lost touch with the machine, so this shot may already be on " +
          "Visualizer. Check you're on the same Wi-Fi and look on Visualizer " +
          "before you try again.",
        url: null, offerFile: false, offerSettings: false, retry: true,
      };
    }
    const reason = typeof answer.reason === "string" ? answer.reason : "";
    if (status === 409 && reason === "volume_suspect") {
      return {
        kind: "confirm", message: said, url: null,
        offerFile: false, offerSettings: false, retry: false,
      };
    }
    if (status === 409 && reason === "not_configured") {
      return {
        kind: "setup",
        message: said || "Visualizer isn't set up. Add your account in Settings, or download the file.",
        url: null, offerFile: true, offerSettings: true, retry: false,
      };
    }
    // not_saved: the shot is still being written on the Pi, so a moment
    // later it can go. save_failed waits for the next change to the history.
    const again = ["timeout", "network", "rate_limited", "upstream", "not_saved"]
      .indexOf(reason) >= 0;
    // shot_changed: the id is another shot's now, so its file is too.
    return {
      kind: "error",
      message: said || VISUALIZER_FALLBACK,
      url: null,
      offerFile: reason !== "no_curve" && reason !== "shot_changed",
      offerSettings: reason === "auth" || reason === "forbidden",
      retry: again,
    };
  }

  // The body of POST /api/shots/{id}/visualizer for the shot on screen. Its
  // started_at lets the Pi refuse a newer shot that took the same id.
  function visualizerUploadBody(shot, confirmed) {
    const body = {};
    if (shot && typeof shot.started_at === "string" && shot.started_at) {
      body.started_at = shot.started_at;
    }
    if (confirmed) body.confirm_suspect = true;
    return body;
  }

  // The file of the shot on screen. Its started_at lets the Pi refuse a
  // newer shot that took the same id, as the upload does.
  function visualizerFileUrl(shot) {
    const id = shot && shot.id != null ? String(shot.id) : "";
    const url = "/api/shots/" + encodeURIComponent(id) + "/visualizer";
    if (shot && typeof shot.started_at === "string" && shot.started_at) {
      return url + "?started_at=" + encodeURIComponent(shot.started_at);
    }
    return url;
  }

  function visualizerSuspectConfirm() {
    return {
      title: "Upload this shot?",
      lines: [
        "Its volume isn't plausible for an espresso, so the flow line may be wrong too.",
        "Visualizer will show it as measured. The notes on Visualizer will say so.",
      ],
      go: "Upload anyway",
    };
  }

  // What the Settings row says. The account itself is never shown.
  function visualizerSettingsText(configured) {
    if (configured) {
      return {
        title: "Account saved",
        detail: "On this Pi only. Share to Visualizer uploads with it.",
      };
    }
    return {
      title: "Not set up",
      detail: "Add your visualizer.coffee account to upload shots from the history.",
    };
  }

  // The Pi takes an account only over HTTPS or from the Pi itself, so the
  // password never crosses the Wi-Fi in clear. A page that came over plain
  // HTTP from another device, a phone included, says how to get a private
  // link instead: an SSH tunnel from a computer, where the account is saved.
  // Sharing sends no secret, so the phone shares once it is saved.
  // hostname and port are the page's own. A port below 1024 needs root on
  // the computer, so the tunnel uses 8080 there.
  function visualizerPrivateLinkText(hostname, port) {
    const given = /^[0-9]{1,5}$/.test(String(port || "")) ? Number(port) : 0;
    const remote = given >= 1 && given <= 65535 ? given : 80;
    const local = remote < 1024 ? 8080 : remote;
    let host = typeof hostname === "string" ? hostname : "";
    if (host.charAt(0) === "[" && host.charAt(host.length - 1) === "]") {
      host = host.slice(1, -1);
    }
    if (!/^[A-Za-z0-9.:-]{1,253}$/.test(host)) host = "<pi>";
    // The page may come from a proxy on the Pi, on any port, 8080 included
    // when the dashboard was moved. A tunnel to a plain-HTTP proxy is marked
    // as plain HTTP by it, and the save is refused, so the tunnel has to
    // reach the dashboard itself. The page can't tell, so it always says so.
    const proxied =
      " If a proxy on the Pi serves this page, change localhost:" + remote +
      " in the line to the dashboard's own port (WEB_PORT, 8080 by default).";
    return {
      detail:
        "To keep your password off the Wi-Fi, add or change the account over " +
        "HTTPS or from the Pi itself. From a computer, open a tunnel with the " +
        "line below, then go to http://localhost:" + local + " and save the " +
        "account in Settings there." + proxied + " Once it is saved, any " +
        "device on the Wi-Fi, a phone too, can share shots with it.",
      command: "ssh -L " + local + ":localhost:" + remote + " <user>@" + host,
    };
  }

  // The body of POST /api/visualizer, or the first field to fix.
  function visualizerAccountBody(method, values) {
    const raw = values || {};
    if (method === "token") {
      const token = typeof raw.token === "string" ? raw.token.trim() : "";
      if (!token) return { error: "Paste a Visualizer token.", field: "token" };
      return { body: { token: token } };
    }
    const email = typeof raw.email === "string" ? raw.email.trim() : "";
    const password = typeof raw.password === "string" ? raw.password : "";
    if (!email || email.indexOf("@") < 1) {
      return { error: "Enter the email you sign in to Visualizer with.", field: "email" };
    }
    if (!password) return { error: "Enter your Visualizer password.", field: "password" };
    return { body: { email: email, password: password } };
  }

  return {
    referenceKey: referenceKey,
    referenceFor: referenceFor,
    shotReference: shotReference,
    liveReferenceId: liveReferenceId,
    liveOverlaySetting: liveOverlaySetting,
    referenceToast: referenceToast,
    referenceOutcome: referenceOutcome,
    signedFigure: signedFigure,
    referenceDifferences: referenceDifferences,
    referenceLegend: referenceLegend,
    shotChartsTMax: shotChartsTMax,
    shotChart: shotChart,
    channelingNote: channelingNote,
    heroReferenceLine: heroReferenceLine,
    pillText: pillText,
    footerText: footerText,
    todayLine: todayLine,
    unreliableHint: unreliableHint,
    sensorCardVisible: sensorCardVisible,
    formatReading: formatReading,
    readingFaulted: readingFaulted,
    offlineBanner: offlineBanner,
    nextPollDelay: nextPollDelay,
    backoffAfterRetry: backoffAfterRetry,
    tankPostAllowed: tankPostAllowed,
    resetFailureToast: resetFailureToast,
    displayedShotText: displayedShotText,
    showSkeletons: showSkeletons,
    OFFLINE_AFTER_MISSES: OFFLINE_AFTER_MISSES,
    boilerReading: boilerReading,
    warmingProgress: warmingProgress,
    warmingEtaSeconds: warmingEtaSeconds,
    heatSoakLine: heatSoakLine,
    careReminder: careReminder,
    careButton: careButton,
    careFailureToast: careFailureToast,
    alertBanners: alertBanners,
    alertAction: alertAction,
    readSnoozes: readSnoozes,
    liftSnoozes: liftSnoozes,
    SNOOZE_MS: SNOOZE_MS,
    formatEta: formatEta,
    heroDetail: heroDetail,
    liveVerdict: liveVerdict,
    pillLabel: pillLabel,
    pillKind: pillKind,
    glanceOn: glanceOn,
    noteShotWindow: noteShotWindow,
    clearShotWindow: clearShotWindow,
    meterHot: meterHot,
    showOverBand: showOverBand,
    meterMarks: meterMarks,
    meterSpec: meterSpec,
    meterGuides: meterGuides,
    meterList: meterList,
    meterLayout: meterLayout,
    noSignalText: noSignalText,
    sensorGaps: sensorGaps,
    shotScale: shotScale,
    meterFraction: meterFraction,
    shotVerdict: shotVerdict,
    tankLead: tankLead,
    humidityLabel: humidityLabel,
    tankMeterHidden: tankMeterHidden,
    refillControl: refillControl,
    shotWhenLine: shotWhenLine,
    recentTile: recentTile,
    recentFigure: recentFigure,
    recentSuspectFigure: recentSuspectFigure,
    lastShotLine: lastShotLine,
    dialInHint: dialInHint,
    recentRowsThatFit: recentRowsThatFit,
    allShotsLink: allShotsLink,
    historyUpgradeNote: historyUpgradeNote,
    flowBars: flowBars,
    flowSeries: flowSeries,
    staleTagText: staleTagText,
    offlineMessage: offlineMessage,
    isFlush: isFlush,
    livePresentation: livePresentation,
    shownState: shownState,
    nearestTickIndex: nearestTickIndex,
    curveAfter: curveAfter,
    curveRequest: curveRequest,
    curveNeedsFull: curveNeedsFull,
    applyCurrentSamples: applyCurrentSamples,
    pourCurveSamples: pourCurveSamples,
    heroCurveSlot: heroCurveSlot,
    heroCurveFigure: heroCurveFigure,
    READY_MIN_BAR: READY_MIN_BAR,
    accentTheme: accentTheme,
    capacityText: capacityText,
    pressureText: pressureText,
    headerForLine: headerForLine,
    settingsSummary: settingsSummary,
    pickerModels: pickerModels,
    switchConfirm: switchConfirm,
    shotGlobals: shotGlobals,
    upgradeBanner: upgradeBanner,
    shotIsOpen: shotIsOpen,
    tankView: tankView,
    isOwnMachine: isOwnMachine,
    modelRow: modelRow,
    modelButtonName: modelButtonName,
    focusTrapTarget: focusTrapTarget,
    shotShareLabel: shotShareLabel,
    shotCardWhen: shotCardWhen,
    shotCardFilename: shotCardFilename,
    shotCardLayout: shotCardLayout,
    clipShotSamples: clipShotSamples,
    shotRatio: shotRatio,
    shotDetailLines: shotDetailLines,
    shotSheetFigures: shotSheetFigures,
    shotSheetRows: shotSheetRows,
    shotNeighbours: shotNeighbours,
    shotSheetChart: shotSheetChart,
    shotReadingAt: shotReadingAt,
    shotScrubKey: shotScrubKey,
    shotReadingText: shotReadingText,
    shotChartSummary: shotChartSummary,
    scaleLine: scaleLine,
    scaleSettingsText: scaleSettingsText,
    shotFormDefaults: shotFormDefaults,
    roastAgeText: roastAgeText,
    bagAmountText: bagAmountText,
    beanLine: beanLine,
    beanUndosedText: beanUndosedText,
    beanNotice: beanNotice,
    bagDateText: bagDateText,
    bagRowLines: bagRowLines,
    shotStatsView: shotStatsView,
    bagGroups: bagGroups,
    bagNames: bagNames,
    shotBagChoices: shotBagChoices,
    shotBagChange: shotBagChange,
    shotBagText: shotBagText,
    shotBagMoved: shotBagMoved,
    lowShotsChoices: lowShotsChoices,
    visualizerShotUrl: visualizerShotUrl,
    visualizerOutcome: visualizerOutcome,
    visualizerSuspectConfirm: visualizerSuspectConfirm,
    visualizerUploadBody: visualizerUploadBody,
    visualizerFileUrl: visualizerFileUrl,
    visualizerSettingsText: visualizerSettingsText,
    visualizerAccountBody: visualizerAccountBody,
    visualizerPrivateLinkText: visualizerPrivateLinkText,
    bagFormBody: bagFormBody,
    shotCalibrationHint: shotCalibrationHint,
    nowCalibrationHint: nowCalibrationHint,
  };
});
