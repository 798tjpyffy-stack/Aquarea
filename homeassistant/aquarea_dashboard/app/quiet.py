"""Automatic quiet mode level from the outdoor temperature.

Basic: outdoor at or below the cold threshold (shared outdoor settings, see
tuning.DEFAULT_OUTDOOR) -> quiet 0, which stays until the outdoor temperature is
back at or above cold_release (cold lock); otherwise quiet 3.
Advanced (not cold): quiet 3 after each compressor stop, back to 0
once the compressor runs and the water reaches target - release_k.
Defrost: after a defrost quiet stays 0 until the outdoor temperature reaches
cold_release.
Gentle start (soft_start): during the cold or defrost lock quiet is 3 while the
compressor is off and for the first SOFT_START_RUN of a run (quiet 0 draws about
twice the power at a start), then 0. Decided while the compressor is off: from
SOFT_START_MIN_OUTDOOR on, dropped again below SOFT_START_DROP_OUTDOOR. Not with an
icing risk (quiet 3 may ice up faster): forecast humidity from ICING_HUMIDITY on and
outdoor below ICING_OUTDOOR (until below ICING_HUMIDITY_CLEAR or from
ICING_OUTDOOR_CLEAR on), or a defrost less than DEFROST_PAUSE ago
(DEFROST_PAUSE_NO_FORECAST without a current forecast). A defrost ends it.
A level changed elsewhere (Panasonic app, unit, manual control) pauses the
automatic mode.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Callable

DEFAULT_QUIET: dict[str, Any] = {
    "enabled": False,
    "advanced": False,
    "release_k": 2,
    "defrost": True,
    "soft_start": True,
}
QUIET_LEVELS = (0, 1, 2, 3)
SOFT_START_MIN_OUTDOOR = -3.0  # °C
SOFT_START_DROP_OUTDOOR = -4.0  # °C
SOFT_START_RUN = dt.timedelta(minutes=60)
# icing risk; limits from 76 defrosts, Oct-Dec 2026 (92 % of the hours before a defrost at -3..4 °C)
ICING_HUMIDITY, ICING_HUMIDITY_CLEAR = 88, 85  # %
ICING_OUTDOOR, ICING_OUTDOOR_CLEAR = 1.5, 2.5  # °C
DEFROST_PAUSE = dt.timedelta(hours=3)
DEFROST_PAUSE_NO_FORECAST = dt.timedelta(hours=12)
CONFIRM_TIMEOUT = dt.timedelta(minutes=20)
MAX_COMMANDS_PER_HOUR = 10
MAX_COMMANDS_PER_DAY = 24  # the unit likely stores settings in EEPROM


@dataclass
class QuietCommand:
    level: int
    previous: int
    reason: str


def _float(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ValueError(f"{name} must be a number between {lo} and {hi}.")
    return round(float(value), 1)


def validate_quiet(body: Any) -> dict[str, Any]:
    """Complete, type-checked quiet auto settings; raises ValueError with a user message."""
    if not isinstance(body, dict):
        raise ValueError("settings must be an object.")
    unknown, missing = set(body) - set(DEFAULT_QUIET), set(DEFAULT_QUIET) - set(body)
    if unknown or missing:
        raise ValueError(f"settings: unknown {sorted(unknown)}, missing {sorted(missing)}.")
    for key in ("enabled", "advanced", "defrost", "soft_start"):
        if not isinstance(body[key], bool):
            raise ValueError(f"{key} must be true or false.")
    return {
        "enabled": body["enabled"],
        "advanced": body["advanced"],
        "release_k": _float(body["release_k"], "release_k", 0, 10),
        "defrost": body["defrost"],
        "soft_start": body["soft_start"],
    }


def _iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(value: Any) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def sent_within(st: dict[str, Any], now: dt.datetime, span: dt.timedelta) -> list[str]:
    """Send times in st["commands"] within span before now (oldest first)."""
    return [t for t in st.get("commands") or [] if (p := _parse(t)) and now - p < span]


def _n(v: float | None) -> str:
    return "–" if v is None else (str(int(v)) if float(v).is_integer() else str(v))


Log = Callable[[str, str], None]  # (event, text)


def _pause(s: dict[str, Any], st: dict[str, Any], reason: str, log: Log) -> None:
    s["enabled"] = False
    st.update(paused=reason, commanded=None, confirmed=False)
    log("quiet", f"Quiet auto paused: {reason}")


def _gentle_start(st: dict[str, Any], obs: Any) -> str | None:
    """Update st["soft_start"]: decided while the compressor is off, kept for the first
    SOFT_START_RUN of the run. Returns why there is none (compressor off), else None."""
    now, out, rh = obs.now, obs.outdoor, obs.humidity
    if obs.defrost:
        st.pop("soft_start", None)
        return None
    if obs.compressor == "ON" and (obs.compressor_since is None or now - obs.compressor_since >= SOFT_START_RUN):
        st.pop("soft_start", None)
    if obs.compressor != "OFF" or out is None:
        return None
    if rh is None or rh < ICING_HUMIDITY_CLEAR or out >= ICING_OUTDOOR_CLEAR:
        st.pop("icing", None)
    elif rh >= ICING_HUMIDITY and out < ICING_OUTDOOR:
        st["icing"] = True
    last, pause = _parse(st.get("last_defrost")), DEFROST_PAUSE if rh is not None else DEFROST_PAUSE_NO_FORECAST
    why = None
    if out < SOFT_START_DROP_OUTDOOR or (out < SOFT_START_MIN_OUTDOOR and not st.get("soft_start")):
        why = f"outdoor below {_n(SOFT_START_MIN_OUTDOOR)} °C"
    elif st.get("icing"):
        why = f"icing risk (humidity {rh} %)"
    elif last is not None and now - last < pause:
        why = f"defrost less than {int(pause.total_seconds() // 3600)} h ago"
    if why:
        st.pop("soft_start", None)
    else:
        st["soft_start"] = True
    return why


def decide(
    q: dict[str, Any], outdoor: dict[str, Any], live: dict[str, Any], obs: Any, log: Log
) -> QuietCommand | None:
    """Next quiet level command for the observation (tuning.Observation), or None.
    outdoor: shared settings cold_threshold / cold_release."""
    s, st, now = q["settings"], q["state"], obs.now
    prev_comp = st.get("compressor")
    if obs.compressor is not None:
        st["compressor"] = obs.compressor
    if obs.defrost or (st.get("defrost_lock") and not st.get("last_defrost")):
        st["last_defrost"] = _iso(now)
    if not s["enabled"]:
        live["note"] = "off"
        return None
    if not obs.status_ok or obs.quiet is None:
        live["note"] = "unit status unavailable"
        return None
    if not obs.unit_on:
        live["note"] = "unit off"
        if st.get("commanded") is not None and not st.get("confirmed"):
            st["commanded_at"] = _iso(now)
        return None

    # Has the unit taken over the last command? Anything else means a manual change.
    commanded = st.get("commanded")
    if commanded is None:
        st.update(commanded=obs.quiet, confirmed=True)
    elif obs.quiet == commanded:
        if not st.get("confirmed"):
            st["confirmed"] = True
            log("quiet", f"Unit reports quiet mode {obs.quiet}")
    elif st.get("confirmed") or obs.quiet != st.get("previous"):
        _pause(s, st, f"quiet mode changed elsewhere ({commanded} → {obs.quiet})", log)
        live["note"] = "paused"
        return None
    else:
        sent = _parse(st.get("commanded_at"))
        if sent is None or now - sent > CONFIRM_TIMEOUT:
            _pause(s, st, f"unit still reports quiet mode {obs.quiet}, not {commanded}", log)
            live["note"] = "paused"
            return None

    # Defrost lock
    rel = outdoor["cold_release"]
    if st.get("defrost_lock") and (
        not s["defrost"] or (not obs.defrost and obs.outdoor is not None and obs.outdoor >= rel)
    ):
        st["defrost_lock"] = False
        log("quiet", "Defrost lock released" + (f": outdoor {_n(obs.outdoor)} °C" if s["defrost"] else ""))
    if s["defrost"] and obs.defrost and not st.get("defrost_lock"):
        st["defrost_lock"] = True
        log("quiet", f"Defrost detected: quiet mode 0 until outdoor ≥ {_n(rel)} °C")

    # Advanced: 3 after each compressor stop, 0 when the water is close to the target
    adv = st.get("adv_level", 0)
    if prev_comp == "ON" and obs.compressor == "OFF":
        adv, adv_why = 3, "compressor stopped"
    elif (
        adv == 3
        and obs.compressor == "ON"
        and obs.water is not None
        and obs.target is not None
        and obs.water >= obs.target - s["release_k"]
    ):
        adv, adv_why = 0, f"water {_n(obs.water)} °C ≥ target {_n(obs.target)} − {_n(s['release_k'])} K"
    else:
        adv_why = "after compressor stop until the water nears the target" if adv == 3 else "compressor running"
    st["adv_level"] = adv

    # Cold lock: quiet 0 from the cold threshold until the outdoor temperature reaches cold_release
    out, thr = obs.outdoor, outdoor["cold_threshold"]
    if st.get("cold_lock") and out is not None and out >= rel:
        st.pop("cold_lock")
        log("quiet", f"Cold lock released: outdoor {_n(out)} °C ≥ {_n(rel)} °C")
    elif not st.get("cold_lock") and out is not None and out <= thr:
        st["cold_lock"] = _iso(now)
        log("quiet", f"Cold: outdoor {_n(out)} °C ≤ {_n(thr)} °C, quiet mode 0 until outdoor ≥ {_n(rel)} °C")
    no_soft = _gentle_start(st, obs)
    soft = bool(s["soft_start"] and st.get("soft_start") and (st.get("defrost_lock") or st.get("cold_lock")))
    if soft:
        run = int(SOFT_START_RUN.total_seconds() // 60)
        humidity = f", humidity {obs.humidity} %" if obs.humidity is not None else ""
        want, why = 3, f"gentle start in the cold (outdoor {_n(out)} °C{humidity}), 0 after {run} min of running"
    elif st.get("defrost_lock"):
        want, why = 0, f"after defrost, until outdoor ≥ {_n(rel)} °C"
    elif st.get("cold_lock"):
        want, why = 0, f"cold (outdoor {_n(out)} °C), until outdoor ≥ {_n(rel)} °C"
    elif out is None:
        want, why = None, "outdoor temperature unavailable"
    elif s["advanced"]:
        want, why = adv, f"outdoor {_n(out)} °C > {_n(thr)} °C, {adv_why}"
    else:
        want, why = 3, f"outdoor {_n(out)} °C > {_n(thr)} °C"
    if want == 0 and s["soft_start"] and no_soft and (st.get("defrost_lock") or st.get("cold_lock")):
        why += f" · no gentle start: {no_soft}"
    live["note"] = why if want is None else f"level {want}: {why}"
    live["want"] = want
    if want is None or want == obs.quiet:
        return None
    if not st.get("confirmed"):
        live["note"] += f" · waiting for the unit to report {commanded}"
        return None
    if not obs.control:
        live["note"] += " · control disabled (--allow-control)"
        return None
    recent = sent_within(st, now, dt.timedelta(hours=1))
    daily = sent_within(st, now, dt.timedelta(days=1))
    keep = 1 if soft else 0  # a gentle start needs a second command to go back to 0
    if len(recent) >= MAX_COMMANDS_PER_HOUR - keep:
        live["note"] += f" · command limit reached ({MAX_COMMANDS_PER_HOUR}/h)"
        return None
    if len(daily) >= MAX_COMMANDS_PER_DAY - keep:
        nxt = _parse(daily[0]) + dt.timedelta(days=1)
        live["note"] += f" · command limit reached ({MAX_COMMANDS_PER_DAY}/24 h, next at {nxt:%H:%M})"
        return None
    return QuietCommand(want, obs.quiet, why)


def record(q: dict[str, Any], cmd: QuietCommand, now: dt.datetime, error: str | None, log: Log) -> None:
    st = q["state"]
    st["commands"] = sent_within(st, now, dt.timedelta(days=1)) + [_iso(now)]
    if error:
        log("error", f"Setting quiet mode {cmd.level} failed: {error}")
        return
    log("quiet", f"Quiet mode {cmd.previous} → {cmd.level}: {cmd.reason}")
    st.update(commanded=cmd.level, previous=cmd.previous, commanded_at=_iso(now), confirmed=False)
