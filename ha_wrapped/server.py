#!/usr/bin/env python3
"""HA Wrapped add-on -- Ingress web UI.

A thin aiohttp server that runs inside Home Assistant as an add-on. It:

  * serves a config UI with entity pickers (fed by the Core API through the
    Supervisor proxy) so entities *and* the other options are set in the UI,
  * stores that config in /data/config.yaml (persistent),
  * runs wrapped.collect_and_render on demand (in a worker thread, since the
    engine spins up its own asyncio loop for the WebSocket query), and
  * serves the rendered page straight into the HA sidebar -- and copies it to
    /share/ha-wrapped/ for Samba/SSH access.

No long-lived token: Core is reached via http(ws)://supervisor/core using the
add-on's own SUPERVISOR_TOKEN.
"""
import asyncio
import datetime as _dt
import json
import os
import socket
import sys
import threading
from pathlib import Path

import requests
import yaml
from aiohttp import ClientSession, ClientTimeout, web

import wrapped

DATA = Path("/data")
CONFIG_PATH = DATA / "config.yaml"
OUTPUT_DIR = DATA / "output"
OUTPUT_HTML = OUTPUT_DIR / "ha_wrapped.html"
SHARE_DIR = Path("/share/ha-wrapped")
AUTO_STATE = DATA / "auto_state.json"
# The app's own log of installed versions of every update.* entity, written by
# the scheduler (see track_updates). Home Assistant keeps no update history,
# and the recorder usually only holds 10 days, so this is what lets the
# "Updates installed" stat cover a whole year.
UPDATE_LEDGER = DATA / "update_ledger.json"
PORT = int(os.environ.get("INGRESS_PORT", "8099"))

SUPERVISOR_CORE = "http://supervisor/core"
SUPERVISOR_WS = "ws://supervisor/core/websocket"

# One generate at a time: the Generate button, the scheduler and stdin
# commands all write the same output files, so they queue up behind this.
RUN_LOCK = threading.Lock()
# Guards read-modify-write of AUTO_STATE (a long auto run must not overwrite
# a "last run" record written by a manual generate in the meantime).
STATE_LOCK = threading.Lock()
# The scheduler and a stdin "auto" command must not both work off the same
# due period at once (each would see it as not done yet and render it twice).
AUTO_LOCK = threading.Lock()

# A tiny static wrapper dropped next to the generated file. HA serves /local
# with a long-lived cache, so an iframe pointed straight at ha_wrapped.html
# keeps showing the previously cached copy after a re-generate. This wrapper's
# own content never changes (so HA may cache it freely), but its inline script
# re-loads the real file with a fresh ?v= timestamp on every page load, so the
# browser can never serve a stale ha_wrapped.html. Point dashboards at
# latest.html instead of ha_wrapped.html and they always show the newest run.
WRAPPER_HTML = """<!doctype html>
<meta charset="utf-8">
<title>HA Wrapped</title>
<style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%}</style>
<iframe id="f" allowfullscreen></iframe>
<script>
  document.getElementById("f").src = "ha_wrapped.html?v=" + Date.now();
</script>
"""

DEFAULT_CONFIG = {
    "period": "yearly",
    "year": None,
    "month": None,
    "language": "en",
    "number_format": "comma_dot",
    "house_name": "My Home",
    "theme": "auto",
    "tone": "dry, witty, deadpan",
    "tz_offset": "+01:00",
    "ai_provider": "auto",
    "ai_task_entity": "",
    "anthropic_api_key": "",
    "auto_generate": "off",
    "notify_enabled": False,
    "notify_day": 1,
    "notify_month": 12,
    "notify_time": "18:00",
    "notify_targets": [],
    "notify_title": "",
    "notify_message": "",
    "statistics": [],
    "counts": [],
    "updates": {"enabled": False, "split": False},
}


def _opt_int(value):
    """Read an optional integer config value, treating blanks as unset.

    The UI sends year/month as plain strings, and an empty field can arrive
    as None, "", or even "None"/"auto"/"null". Returning None for all of
    those lets compute_period()'s `or default` pick the right fallback
    instead of crashing on int("None") or interpolating a stray string into
    an ISO timestamp.

    Defined locally (rather than reused from the engine) on purpose: the
    add-on COPYs this server.py but pip-installs wrapped.py from a separate
    git ref, so server.py must not depend on freshly-added engine helpers.
    """
    if value is None:
        return None
    s = str(value).strip()
    if s == "" or s.lower() in ("none", "auto", "null"):
        return None
    try:
        return int(s)
    except ValueError:
        return None


def token() -> str:
    return os.environ.get("SUPERVISOR_TOKEN", "")


def log_level() -> str:
    """The add-on's `log_level` option (set on the Configuration tab).

    Supervisor writes the add-on options to /data/options.json. At `debug`
    or `trace` the engine dumps the raw statistic rows it pulled, which lands
    in both the add-on Log tab (stdout) and the on-page log box -- handy when
    a stat comes back empty or with surprising numbers.
    """
    opts = Path("/data/options.json")
    if opts.exists():
        try:
            return (json.loads(opts.read_text()).get("log_level") or "info").lower()
        except Exception:  # noqa: BLE001
            pass
    return os.environ.get("LOG_LEVEL", "info").lower()


def load_config() -> dict:
    cfg = {}
    if CONFIG_PATH.exists():
        cfg = yaml.safe_load(CONFIG_PATH.read_text()) or {}
    return {**DEFAULT_CONFIG, **cfg}


def config_www_dir() -> Path | None:
    """Where to drop a copy reachable as /local/ha-wrapped/... in HA.

    The add-on maps the HA config dir read-write; depending on the Supervisor
    version it mounts at /homeassistant (current) or /config (legacy). Files
    under <config>/www are served by HA at /local, so a wrapped written there
    can be embedded in a dashboard with a Webpage card. Returns None when the
    mapping isn't present (older config, or the map line not granted yet).
    """
    for base in ("/homeassistant", "/config"):
        if Path(base).is_dir():
            return Path(base) / "www" / "ha-wrapped"
    return None


def publish(src: Path, names) -> list[str]:
    """Copy a generated HTML to /share and /local under each given name.

    Best-effort: a failure to reach one target (e.g. /local not mapped) is
    logged and skipped, never fatal. Returns the human-readable destinations
    that succeeded, so the UI can show where the file landed.
    """
    html = src.read_text()
    done: list[str] = []
    targets = [(SHARE_DIR, "/share/ha-wrapped")]
    www = config_www_dir()
    if www:
        targets.append((www, "/local/ha-wrapped"))
    for d, label in targets:
        try:
            d.mkdir(parents=True, exist_ok=True)
            for n in names:
                (d / n).write_text(html)
            # cache-busting wrapper for dashboard embedding (see WRAPPER_HTML)
            (d / "latest.html").write_text(WRAPPER_HTML)
            done.append(label)
        except Exception as e:  # noqa: BLE001
            print(f"  (could not copy to {label}: {e})", flush=True)
    return done


def push_last_run_sensor(ok: bool, period_label: str = "", mode: str = "",
                         *, error: str = "", record: bool = True,
                         when: str | None = None) -> None:
    """Set sensor.ha_wrapped_last_run via the Core API after a generate run.

    Best-effort: lets HA dashboards/automations see the last run time without
    opening the add-on panel. Uses the same Supervisor Core proxy as the rest
    of the add-on (no extra token). A failure here must never fail the
    generate itself, so it's logged and swallowed.

    The run is also recorded in AUTO_STATE (`record`), because a sensor set
    through the REST API is not restored by HA: after a Core restart it is
    gone until the next run, which for a monthly schedule can be weeks. The
    scheduler re-pushes the recorded run (`record=False`, original `when`).
    """
    when = when or _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    last = {"at": when, "ok": ok, "period": period_label, "mode": mode,
            "error": (error or "")[:300]}
    if record:
        _update_state(lambda s: s.__setitem__("_last", last))
    attrs = {"friendly_name": "HA Wrapped Last Run",
             "device_class": "timestamp",
             "icon": "mdi:chart-box",
             "ok": ok, "period": period_label, "mode": mode}
    if error:
        attrs["error"] = last["error"]
    try:
        cfg = load_config()
        attrs["auto_generate"] = cfg.get("auto_generate") or "off"
        nxt = next_auto_run(cfg)
        if nxt:
            attrs["next_run"] = nxt.isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        pass
    try:
        r = requests.post(
            f"{SUPERVISOR_CORE}/api/states/sensor.ha_wrapped_last_run",
            headers={"Authorization": f"Bearer {token()}",
                     "content-type": "application/json"},
            json={"state": when, "attributes": attrs},
            timeout=15)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        print(f"  (could not update sensor.ha_wrapped_last_run: {e})", flush=True)


def save_config(cfg: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    cfg = dict(cfg)
    # year/month are "auto" when unset -- normalise to a real int or drop them,
    # so a stray "None"/"auto"/"" string never lands in config.yaml and trips
    # up compute_period() (it would interpolate straight into an ISO timestamp).
    for k in ("year", "month"):
        cfg[k] = _opt_int(cfg.get(k))
    # don't persist empty values -- let compute_period() pick its defaults
    clean = {k: v for k, v in cfg.items() if v not in (None, "")}
    CONFIG_PATH.write_text(
        yaml.safe_dump(clean, sort_keys=False, allow_unicode=True))


# --------------------------------------------------------------- handlers


async def handle_index(request: web.Request) -> web.Response:
    return web.Response(text=INDEX_HTML, content_type="text/html")


async def handle_get_config(request: web.Request) -> web.Response:
    return web.json_response(load_config())


async def handle_save_config(request: web.Request) -> web.Response:
    body = await request.json()
    cfg = {**DEFAULT_CONFIG, **body}
    save_config(cfg)
    # let the scheduler re-check right away, so switching Auto-generate on
    # takes effect now instead of on the next tick
    request.app["wake"].set()
    return web.json_response({"ok": True})


async def handle_entities(request: web.Request) -> web.Response:
    """Entity list for the counts picker -- id, name, domain, unit, classes."""
    session: ClientSession = request.app["http"]
    try:
        async with session.get(
                f"{SUPERVISOR_CORE}/api/states",
                headers={"Authorization": f"Bearer {token()}"}) as r:
            r.raise_for_status()
            states = await r.json()
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": str(e)}, status=502)
    out = []
    for s in states:
        attrs = s.get("attributes", {})
        eid = s.get("entity_id", "")
        out.append({
            "entity_id": eid,
            "name": attrs.get("friendly_name", eid),
            "domain": eid.split(".", 1)[0] if "." in eid else "",
            "unit": attrs.get("unit_of_measurement", ""),
            "device_class": attrs.get("device_class", ""),
            "state_class": attrs.get("state_class", ""),
        })
    out.sort(key=lambda e: e["entity_id"])
    return web.json_response(out)


async def handle_statistics(request: web.Request) -> web.Response:
    """Entities that have long-term statistics -- for the statistics picker."""
    try:
        rows = await wrapped.list_statistic_ids(SUPERVISOR_WS, token())
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": str(e)}, status=502)
    out = [{
        "entity_id": r.get("statistic_id", ""),
        "name": r.get("name") or r.get("statistic_id", ""),
        "unit": r.get("unit_of_measurement") or r.get("display_unit_of_measurement", ""),
        "has_sum": bool(r.get("has_sum")),
        "has_mean": bool(r.get("has_mean")),
    } for r in rows]
    out.sort(key=lambda e: e["entity_id"])
    return web.json_response(out)


def generate_now(overrides: dict | None = None, log=print) -> dict:
    """Render with the saved config (plus `overrides`) into OUTPUT_HTML.

    The shared path behind the Generate button and the stdin `generate`
    command. Blocking -- call from a worker thread, never the event loop.
    Pushes the last-run sensor either way and re-raises on failure.
    """
    cfg = load_config()
    cfg.update(overrides or {})

    debug = log_level() in ("debug", "trace")
    if debug:
        log(f"  [debug] log_level={log_level()}: dumping raw statistic rows")

    # Ensure year/month are concrete integers before handing off to the engine.
    # The engine's compute_period() crashes on None values in older builds; we
    # default here so the add-on is resilient regardless of which engine
    # version is installed in the container. Uses the configured tz_offset so
    # "last month" flips at local midnight, like the engine and the scheduler.
    _now = _dt.datetime.now(_tz(cfg))
    _last_mo = (_now.replace(day=1) - _dt.timedelta(days=1))
    if not _opt_int(cfg.get("year")):
        cfg["year"] = _last_mo.year if cfg.get("period") == "monthly" else _now.year
    if cfg.get("period") == "monthly" and not _opt_int(cfg.get("month")):
        cfg["month"] = _last_mo.month

    cfg["_update_ledger"] = str(UPDATE_LEDGER)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with RUN_LOCK:
            result = wrapped.collect_and_render(
                cfg, ha_url=SUPERVISOR_CORE, token=token(), ws_url=SUPERVISOR_WS,
                output=str(OUTPUT_HTML), debug=debug, log=log)
            # mirror to /share (Samba/SSH) and /local (dashboard embedding),
            # best-effort -- still under the lock, so a queued auto run can't
            # swap OUTPUT_HTML between render and copy
            dests = publish(OUTPUT_HTML, ["ha_wrapped.html"])
    except (Exception, SystemExit) as e:  # noqa: BLE001
        # SystemExit too: find_template() exits if the template is missing,
        # and that surfaces here through the worker thread.
        push_last_run_sensor(False, "", cfg.get("period", "yearly"),
                             error=str(e) or repr(e))
        raise

    for d in dests:
        log(f"  copied to {d}/ha_wrapped.html")

    push_last_run_sensor(True, result.get("period_label", ""),
                         cfg.get("period", "yearly"))
    return result


async def handle_generate(request: web.Request) -> web.Response:
    logs: list[str] = []

    def log(msg):
        logs.append(str(msg))
        print(msg, flush=True)

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(None, lambda: generate_now(log=log))
    except (Exception, SystemExit) as e:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": str(e) or repr(e), "log": logs}, status=400)
    return web.json_response({"ok": True, "result": result, "log": logs})


def addon_slug() -> str:
    """This add-on's slug, for the hassio.addon_stdin hint in the UI.

    The Supervisor names the container host after the slug with "_" turned
    into "-" (e.g. `a1b2c3d4-ha-wrapped` for `a1b2c3d4_ha_wrapped`, or
    `local-ha-wrapped` for a local install). Empty when that can't be read.
    """
    host = os.environ.get("HOSTNAME") or socket.gethostname()
    suffix = "-ha-wrapped"
    if host.endswith(suffix) and len(host) > len(suffix):
        return host[:-len(suffix)] + "_ha_wrapped"
    return ""


async def handle_status(request: web.Request) -> web.Response:
    """Auto-generate status for the UI: next run, last run, pending retries."""
    cfg = load_config()
    state = _auto_state()
    nxt = next_auto_run(cfg, state=state)
    return web.json_response({
        "auto_generate": cfg.get("auto_generate") or "off",
        "next_run": nxt.isoformat(timespec="seconds") if nxt else None,
        "last": state.get("_last"),
        "failing": {k: v for k, v in state.get("_fail", {}).items()
                    if not k.startswith("n:")},
        "slug": addon_slug(),
        "next_push": (lambda n: n.isoformat(timespec="seconds") if n else None)(
            next_notify(cfg, state=state)),
        "push_error": next((v.get("error") for k, v in state.get("_fail", {}).items()
                            if k.startswith("n:")), None),
    })


async def handle_view(request: web.Request) -> web.Response:
    if not OUTPUT_HTML.exists():
        return web.Response(
            text="No wrapped generated yet. Go back and hit Generate.",
            status=404)
    # The UI probes this route with HEAD on every page load just to learn
    # whether a result exists -- answer that without reading the file off disk.
    if request.method == "HEAD":
        return web.Response(content_type="text/html",
                            headers={"Cache-Control": "no-store"})
    # no-store: a freshly regenerated wrapped must never be served stale from
    # a browser/proxy cache when the user re-opens the same /view URL.
    return web.Response(
        text=OUTPUT_HTML.read_text(), content_type="text/html",
        headers={"Cache-Control": "no-store"})


async def handle_download(request: web.Request) -> web.Response:
    if not OUTPUT_HTML.exists():
        return web.Response(text="Nothing to download yet.", status=404)
    return web.Response(
        body=OUTPUT_HTML.read_bytes(), content_type="text/html",
        headers={"Content-Disposition":
                 'attachment; filename="ha_wrapped.html"',
                 "Cache-Control": "no-store"})


# ------------------------------------------------------ auto-generation

# How often the scheduler looks at the clock. Cheap (it only reads the config
# and the state file); short enough that a new month is picked up promptly
# instead of up to an hour late, depending on when the add-on happened to start.
TICK_SECONDS = 600
# Wait this long past midnight on the 1st before rendering the month that just
# ended. HA compiles each hour's long-term statistics a few minutes after the
# hour, so rendering at 00:00 sharp would miss the last hour of the month.
GRACE = _dt.timedelta(minutes=30)


def _tz(cfg: dict) -> _dt.timezone:
    """Parse the configured tz_offset ("+01:00") into a tzinfo.

    Used so the month/year boundaries the scheduler reacts to match the user's
    local calendar rather than the container's clock (usually UTC).
    """
    off = (cfg.get("tz_offset") or "+00:00").strip()
    try:
        sign = -1 if off.startswith("-") else 1
        hh, mm = off.lstrip("+-").split(":")
        return _dt.timezone(sign * _dt.timedelta(hours=int(hh), minutes=int(mm)))
    except Exception:  # noqa: BLE001
        return _dt.timezone.utc


def _auto_state() -> dict:
    """What the scheduler has done so far (persisted in /data).

    `m:YYYY-MM` / `y:YYYY` -> when that period was auto-generated,
    `_fail` -> {key: {count, at, error}} for periods still being retried,
    `_last` -> the last run of any kind (manual, auto, stdin) for the sensor.
    """
    if AUTO_STATE.exists():
        try:
            return json.loads(AUTO_STATE.read_text())
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _save_auto_state(s: dict) -> None:
    try:
        AUTO_STATE.write_text(json.dumps(s))
    except Exception as e:  # noqa: BLE001
        print(f"[auto] could not save state: {e}", flush=True)


def _update_state(fn) -> None:
    """Re-read, modify (fn(state) in place) and save AUTO_STATE atomically."""
    with STATE_LOCK:
        s = _auto_state()
        fn(s)
        _save_auto_state(s)


def _auto_mode(cfg: dict) -> str:
    mode = str(cfg.get("auto_generate") or "off").lower()
    return mode if mode in ("monthly", "yearly", "both") else "off"


def _due_periods(cfg: dict, now: _dt.datetime) -> list[tuple]:
    """The completed periods the auto mode wants rendered as of `now`.

    Returns [(state_key, period, year, month)] -- the most recently completed
    month and/or year, counted from `now - GRACE`.
    """
    mode = _auto_mode(cfg)
    ref = now - GRACE
    out = []
    if mode in ("monthly", "both"):
        pe = ref.replace(day=1) - _dt.timedelta(days=1)
        out.append((f"m:{pe.year}-{pe.month:02d}", "monthly", pe.year, pe.month))
    if mode in ("yearly", "both"):
        out.append((f"y:{ref.year - 1}", "yearly", ref.year - 1, None))
    return out


def _retry_wait(fails: int) -> _dt.timedelta:
    """Back off after failed auto runs: hourly for a while, then 6-hourly.

    A failure is usually transient (Core restarting, network blip), but a
    config problem would otherwise retry -- and log, and ping the sensor --
    every tick for the rest of the month.
    """
    return _dt.timedelta(hours=1 if fails < 6 else 6)


def next_auto_run(cfg: dict, now: _dt.datetime | None = None,
                  state: dict | None = None) -> _dt.datetime | None:
    """When the scheduler will (try to) generate next, or None when off."""
    mode = _auto_mode(cfg)
    if mode == "off":
        return None
    tz = _tz(cfg)
    now = now or _dt.datetime.now(tz)
    state = _auto_state() if state is None else state
    fails = state.get("_fail", {})
    pending = []
    for key, *_ in _due_periods(cfg, now):
        if key in state:
            continue
        f = fails.get(key)
        if f:
            try:
                pending.append(_dt.datetime.fromisoformat(f["at"])
                               + _retry_wait(int(f.get("count", 1))))
                continue
            except Exception:  # noqa: BLE001
                pass
        pending.append(now)
    if pending:
        return max(now, min(pending))
    ref = now - GRACE
    candidates = []
    if mode in ("monthly", "both"):
        nm = (ref.replace(day=1) + _dt.timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)
        candidates.append(nm + GRACE)
    if mode in ("yearly", "both"):
        candidates.append(_dt.datetime(ref.year + 1, 1, 1, tzinfo=tz) + GRACE)
    return min(candidates)


def _run_one(base_cfg: dict, *, period: str, year: int, month: int | None) -> str:
    """Generate one period and publish it. Runs in a worker thread.

    Publishes under the latest, per-type and period-named names and pushes
    the last-run sensor. Raises on failure (the caller decides about retries).
    Returns the period tag ("2025-08" / "2025").
    """
    cfg = dict(base_cfg)
    cfg["period"] = period
    cfg["year"] = year
    cfg["month"] = month
    cfg["_update_ledger"] = str(UPDATE_LEDGER)
    if period == "monthly":
        fname = f"ha_wrapped_{year}-{month:02d}.html"
        names = ["ha_wrapped.html", "monthly.html", fname]
        tag = f"{year}-{month:02d}"
    else:
        fname = f"ha_wrapped_{year}.html"
        names = ["ha_wrapped.html", "yearly.html", fname]
        tag = str(year)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUT_DIR / fname

    def log(m):
        print(f"[auto] {m}", flush=True)

    log(f"generating {period} {tag}")
    with RUN_LOCK:
        result = wrapped.collect_and_render(
            cfg, ha_url=SUPERVISOR_CORE, token=token(), ws_url=SUPERVISOR_WS,
            output=str(out), debug=False, log=log)
        # make the freshly generated period the default the UI/sidebar opens,
        # and mirror to /share + /local (latest, per-type and period-named)
        OUTPUT_HTML.write_text(out.read_text())
        dests = publish(out, names)
    log(f"done {tag} -> " + ", ".join(d + "/" + n for d in dests for n in names)
        if dests else f"done {tag} (local copy only)")
    push_last_run_sensor(True, result.get("period_label", tag), period)
    return tag


def run_auto_due() -> None:
    """If a completed period hasn't been auto-generated yet, generate it.

    Keeps the most recently completed month/year (per the auto_generate mode)
    rendered. Records what it did in AUTO_STATE so it runs once per period, not
    once per check; failures are retried with a backoff. Blocking -- call from
    an executor, never the event loop.
    """
    if not AUTO_LOCK.acquire(blocking=False):
        return  # another check is already on it
    try:
        _run_auto_due()
    finally:
        AUTO_LOCK.release()


def _run_auto_due() -> None:
    cfg = load_config()
    now = _dt.datetime.now(_tz(cfg))
    stamp = now.isoformat(timespec="seconds")
    state = _auto_state()
    fails = state.get("_fail", {})

    for key, period, year, month in _due_periods(cfg, now):
        if key in state:
            continue
        f = fails.get(key)
        if f:
            try:
                retry_at = (_dt.datetime.fromisoformat(f["at"])
                            + _retry_wait(int(f.get("count", 1))))
                if now < retry_at:
                    continue
            except Exception:  # noqa: BLE001
                pass
        try:
            _run_one(cfg, period=period, year=year, month=month)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            # SystemExit too (template missing): uncaught it would not just
            # end this run but tear down the event loop -- and the add-on.
            err = str(e) or repr(e)
            print(f"[auto] {period} {key[2:]} failed: {err}", flush=True)

            def mark_fail(s, key=key, err=err):
                prev = s.setdefault("_fail", {}).get(key) or {}
                s["_fail"][key] = {"count": int(prev.get("count", 0)) + 1,
                                   "at": stamp, "error": err[:300]}
            _update_state(mark_fail)
            push_last_run_sensor(False, key[2:], period, error=err)
            continue

        def mark_done(s, key=key):
            s[key] = stamp
            s.get("_fail", {}).pop(key, None)
        _update_state(mark_done)


def repush_sensor() -> None:
    """Restore sensor.ha_wrapped_last_run from the recorded last run.

    HA drops REST-created states on restart; re-pushing on every tick keeps
    the sensor (and its next_run attribute) present. Setting an unchanged
    state is a no-op in HA, so this doesn't spam the logbook.
    """
    last = _auto_state().get("_last")
    if last and last.get("at"):
        push_last_run_sensor(bool(last.get("ok")), last.get("period", ""),
                             last.get("mode", ""), error=last.get("error", ""),
                             record=False, when=last["at"])


def track_updates() -> None:
    """Note any update.* entity whose installed version changed since the
    last tick (see UPDATE_LEDGER). Runs whether or not the stat is switched
    on, so the history is already there on the day someone turns it on.
    Skipped quietly with an engine that does not know about updates yet."""
    tick = getattr(wrapped, "update_ledger_tick", None)
    if tick is None:
        return
    DATA.mkdir(parents=True, exist_ok=True)
    n = tick(UPDATE_LEDGER, SUPERVISOR_CORE, token(), SUPERVISOR_WS)
    if n:
        print(f"[updates] {n} new update(s) noted", flush=True)


async def scheduler(app: web.Application) -> None:
    """Check every few minutes (or right after a config save) whether the
    latest completed period still needs to be auto-generated."""
    await asyncio.sleep(15)  # let the server settle before the first run
    loop = asyncio.get_running_loop()
    wake: asyncio.Event = app["wake"]
    while True:
        wake.clear()
        for job in (track_updates, run_auto_due, run_notify_due, repush_sensor):
            try:
                await loop.run_in_executor(None, job)
            except asyncio.CancelledError:
                raise
            except (Exception, SystemExit) as e:  # noqa: BLE001
                print(f"[auto] scheduler error: {e}", flush=True)
        try:
            await asyncio.wait_for(wake.wait(), TICK_SECONDS)
        except asyncio.TimeoutError:
            pass


# ------------------------------------------------------- push notification
#
# Once a year, on a day the user picks (default 1 December, 18:00), render the
# current year so far and send a "your wrapped is ready" push through any
# notify service (Companion app, persistent_notification, ...). A notification
# day in January announces the year that just ended instead. Tapping the push
# opens this app's panel at /app/<slug>/wrapped: the HA frontend hands the
# route tail ("/wrapped") to the Ingress page via postMessage, and the config
# UI then opens the wrapped full-screen (see the "home-assistant/properties"
# listener in INDEX_HTML). /app/<slug> works whether or not the app is shown
# in the sidebar. The Companion app only follows frontend routes, so a static
# file like /local/... does not open from a push.

NOTIFY_TEXT = {
    "en": ("Your {year} at home is ready",
           "{house} Wrapped {year}: tap to see what your home got up to."),
    "de": ("Dein {year} zu Hause ist da",
           "{house} Wrapped {year}: Tippen und sehen, was dein Zuhause so getrieben hat."),
    "fr": ("Ton année {year} à la maison est prête",
           "{house} Wrapped {year} : touche pour voir ce que ta maison a fabriqué."),
    "es": ("Tu {year} en casa ya está aquí",
           "{house} Wrapped {year}: toca para ver lo que ha hecho tu casa."),
    "it": ("Il tuo {year} a casa è pronto",
           "{house} Wrapped {year}: tocca per vedere cosa ha combinato la tua casa."),
    "nl": ("Jouw {year} thuis staat klaar",
           "{house} Wrapped {year}: tik om te zien wat je huis heeft uitgespookt."),
    "pt": ("Seu {year} em casa está pronto",
           "{house} Wrapped {year}: toque para ver o que sua casa aprontou."),
}
def notify_url() -> str:
    """Frontend route that opens the wrapped from a push."""
    slug = addon_slug()
    return f"/app/{slug}/wrapped" if slug else "/app"
# a push that is this late (Core or the app were down) is skipped, not sent
NOTIFY_WINDOW = _dt.timedelta(days=3)
NOTIFY_LOCK = threading.Lock()


def notify_targets(cfg: dict) -> list[str]:
    """Configured notify services as bare names (`mobile_app_pixel_8`)."""
    raw = cfg.get("notify_targets") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    out = []
    for t in raw:
        t = str(t).strip()
        if t.startswith("notify."):
            t = t[len("notify."):]
        if t and t not in out:
            out.append(t)
    return out


def notify_enabled(cfg: dict) -> bool:
    v = cfg.get("notify_enabled")
    on = v is True or str(v).strip().lower() in ("1", "true", "on", "yes")
    return on and bool(notify_targets(cfg))


def notify_at(cfg: dict, year: int) -> _dt.datetime:
    """The configured notification moment in `year` (local tz_offset)."""
    month = min(12, max(1, _opt_int(cfg.get("notify_month")) or 12))
    last_day = (_dt.date(year + month // 12, month % 12 + 1, 1)
                - _dt.timedelta(days=1)).day
    day = min(last_day, max(1, _opt_int(cfg.get("notify_day")) or 1))
    try:
        hh, mm = (int(x) for x in str(cfg.get("notify_time") or "18:00").split(":")[:2])
    except ValueError:
        hh, mm = 18, 0
    return _dt.datetime(year, month, day, min(23, max(0, hh)), min(59, max(0, mm)),
                        tzinfo=_tz(cfg))


def notify_year(cfg: dict, at: _dt.datetime) -> int:
    """Which wrapped a push on `at` announces: January -> the year before."""
    return at.year - 1 if at.month == 1 else at.year


def next_notify(cfg: dict, now: _dt.datetime | None = None,
                state: dict | None = None) -> _dt.datetime | None:
    """When the next push goes out, or None when it's off."""
    if not notify_enabled(cfg):
        return None
    now = now or _dt.datetime.now(_tz(cfg))
    state = _auto_state() if state is None else state
    at = notify_at(cfg, now.year)
    if f"n:{now.year}" in state or now > at + NOTIFY_WINDOW:
        return notify_at(cfg, now.year + 1)
    f = state.get("_fail", {}).get(f"n:{now.year}")
    if f and now >= at:
        try:
            return max(now, _dt.datetime.fromisoformat(f["at"])
                       + _retry_wait(int(f.get("count", 1))))
        except Exception:  # noqa: BLE001
            pass
    return max(at, now) if now >= at else at


def send_push(cfg: dict, *, year: int, targets: list[str] | None = None) -> list[dict]:
    """Send the "wrapped is ready" push to every target. Returns per-target
    results; never raises for a single failing target."""
    lang = cfg.get("language", "en")
    d_title, d_msg = NOTIFY_TEXT.get(lang, NOTIFY_TEXT["en"])
    fill = {"year": year, "house": cfg.get("house_name") or "Home"}

    def fmt(tpl, default):
        tpl = str(tpl or "").strip() or default
        try:
            return tpl.format(**fill)
        except (KeyError, IndexError, ValueError):
            return tpl
    title = fmt(cfg.get("notify_title"), d_title)
    message = fmt(cfg.get("notify_message"), d_msg)
    results = []
    for t in (targets if targets is not None else notify_targets(cfg)):
        body = {"title": title, "message": message}
        if t != "persistent_notification":
            # Companion app: open the wrapped on tap (iOS `url`, Android
            # `clickAction`); one `tag` so a re-send replaces, not stacks
            url = notify_url()
            body["data"] = {"url": url, "clickAction": url, "tag": "ha_wrapped"}
        try:
            r = requests.post(f"{SUPERVISOR_CORE}/api/services/notify/{t}",
                              headers={"Authorization": f"Bearer {token()}",
                                       "content-type": "application/json"},
                              json=body, timeout=30)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:160]}")
            results.append({"target": f"notify.{t}", "ok": True})
        except Exception as e:  # noqa: BLE001
            results.append({"target": f"notify.{t}", "ok": False,
                            "error": str(e)[:200]})
    return results


def run_notify_due() -> None:
    """On the notification day: render the year so far, then send the push.

    Once per year (`n:YYYY` in AUTO_STATE), retried with the usual backoff if
    rendering or every push fails, given up after NOTIFY_WINDOW."""
    if not NOTIFY_LOCK.acquire(blocking=False):
        return
    try:
        cfg = load_config()
        if not notify_enabled(cfg):
            return
        now = _dt.datetime.now(_tz(cfg))
        key = f"n:{now.year}"
        state = _auto_state()
        at = notify_at(cfg, now.year)
        if key in state or now < at or now > at + NOTIFY_WINDOW:
            return
        f = state.get("_fail", {}).get(key)
        if f:
            try:
                if now < (_dt.datetime.fromisoformat(f["at"])
                          + _retry_wait(int(f.get("count", 1)))):
                    return
            except Exception:  # noqa: BLE001
                pass
        stamp = now.isoformat(timespec="seconds")
        year = notify_year(cfg, at)
        try:
            _run_one(cfg, period="yearly", year=year, month=None)
            results = send_push(cfg, year=year)
            for r in results:
                print(f"[notify] {r['target']}: "
                      + ("sent" if r["ok"] else "failed, " + r.get("error", "")),
                      flush=True)
            if not any(r["ok"] for r in results):
                raise RuntimeError("no notification could be sent: "
                                   + "; ".join(r.get("error", "") for r in results))
        except (Exception, SystemExit) as e:  # noqa: BLE001
            err = str(e) or repr(e)
            print(f"[notify] {year} failed: {err}", flush=True)

            def mark_fail(s):
                prev = s.setdefault("_fail", {}).get(key) or {}
                s["_fail"][key] = {"count": int(prev.get("count", 0)) + 1,
                                   "at": stamp, "error": err[:300]}
            _update_state(mark_fail)
            return

        def mark_done(s):
            s[key] = stamp
            s.get("_fail", {}).pop(key, None)
        _update_state(mark_done)
    finally:
        NOTIFY_LOCK.release()


async def handle_notify_services(request: web.Request) -> web.Response:
    """notify.* services for the targets picker (shaped like api/entities)."""
    session: ClientSession = request.app["http"]
    try:
        async with session.get(
                f"{SUPERVISOR_CORE}/api/services",
                headers={"Authorization": f"Bearer {token()}"}) as r:
            r.raise_for_status()
            domains = await r.json()
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": str(e)}, status=502)
    out = []
    for d in domains:
        if d.get("domain") != "notify":
            continue
        for name in sorted(d.get("services") or {}):
            if name == "send_message":  # needs an entity target, not a service
                continue
            label = name.replace("_", " ")
            out.append({"entity_id": f"notify.{name}", "name": label})
    return web.json_response(out)


async def handle_notify_test(request: web.Request) -> web.Response:
    """Send the push right now with the (unsaved) form values. No rendering:
    it points at whatever wrapped is already there."""
    body = await request.json()
    cfg = {**load_config(), **(body or {})}
    targets = notify_targets(cfg)
    if not targets:
        return web.json_response({"ok": False, "results": [],
                                  "error": "no targets"}, status=400)
    now = _dt.datetime.now(_tz(cfg))
    year = notify_year(cfg, notify_at(cfg, now.year))
    loop = asyncio.get_running_loop()
    results = await loop.run_in_executor(
        None, lambda: send_push(cfg, year=year, targets=targets))
    return web.json_response({"ok": any(r["ok"] for r in results),
                              "results": results})


# ------------------------------------------------------------ stdin commands


def run_command(cmd) -> None:
    """Run one command sent via the `hassio.addon_stdin` action.

    Lets a Home Assistant automation drive generation on any schedule:

      "generate"      -- same as the Generate button (saved config)
      "monthly"       -- the month that just ended
      "yearly"        -- the year that just ended
      "this_month"    -- the current month so far
      "this_year"     -- the current year so far
      "auto"          -- whatever the Auto-generate schedule still owes
      {"period": "monthly", "year": 2025, "month": 8}
                      -- the saved config with these keys overridden
    """
    def log(m):
        print(f"[stdin] {m}", flush=True)

    if isinstance(cmd, str):
        cmd = cmd.strip().strip('"').strip().lower()
    log(f"received {cmd!r}")
    try:
        cfg = load_config()
        now = _dt.datetime.now(_tz(cfg))
        if cmd in ("", "generate", "run", "now"):
            generate_now(log=log)
        elif cmd == "auto":
            run_auto_due()
        elif cmd in ("monthly", "last_month"):
            pe = now.replace(day=1) - _dt.timedelta(days=1)
            _run_one(cfg, period="monthly", year=pe.year, month=pe.month)
        elif cmd in ("yearly", "last_year"):
            _run_one(cfg, period="yearly", year=now.year - 1, month=None)
        elif cmd == "this_month":
            _run_one(cfg, period="monthly", year=now.year, month=now.month)
        elif cmd == "this_year":
            _run_one(cfg, period="yearly", year=now.year, month=None)
        elif isinstance(cmd, dict):
            allowed = {k: cmd[k] for k in ("period", "year", "month") if k in cmd}
            if allowed.get("period") not in (None, "monthly", "yearly"):
                raise ValueError(f"period must be monthly or yearly, got {allowed['period']!r}")
            generate_now(allowed, log=log)
        else:
            log("unknown command; use generate, monthly, yearly, this_month, "
                "this_year, auto or {\"period\": ..., \"year\": ..., \"month\": ...}")
            return
    except (Exception, SystemExit) as e:  # noqa: BLE001
        err = str(e) or repr(e)
        log(f"failed: {err}")
        if not isinstance(cmd, dict) and cmd not in ("", "generate", "run", "now", "auto"):
            # generate_now/run_auto_due already reported their own failures
            push_last_run_sensor(False, str(cmd), "", error=err)


def stdin_reader() -> None:
    """Read commands from stdin (the add-on has `stdin: true`). Own thread.

    The Supervisor forwards the action's `input` JSON-encoded and not always
    newline-terminated, so parse a stream of JSON values rather than lines;
    a bare newline-terminated word (manual `docker attach`) works too.
    """
    try:
        fd = sys.stdin.fileno()
    except Exception:  # noqa: BLE001
        return
    dec = json.JSONDecoder()
    buf = ""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return
        if not chunk:
            return  # EOF: stdin isn't attached
        buf += chunk.decode("utf-8", "replace")
        while True:
            buf = buf.lstrip()
            if not buf:
                break
            try:
                obj, idx = dec.raw_decode(buf)
                buf = buf[idx:]
            except ValueError:
                if "\n" not in buf:
                    break  # wait for the rest of the value
                obj, buf = buf.split("\n", 1)
            run_command(obj)


# ----------------------------------------------------------------- app


async def on_startup(app: web.Application):
    app["http"] = ClientSession(timeout=ClientTimeout(total=60))
    app["wake"] = asyncio.Event()
    app["sched"] = asyncio.create_task(scheduler(app))
    threading.Thread(target=stdin_reader, name="stdin", daemon=True).start()


async def on_cleanup(app: web.Application):
    task = app.get("sched")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await app["http"].close()


def make_app() -> web.Application:
    app = web.Application()
    app.add_routes([
        web.get("/", handle_index),
        web.get("/api/config", handle_get_config),
        web.post("/api/config", handle_save_config),
        web.get("/api/entities", handle_entities),
        web.get("/api/statistics", handle_statistics),
        web.post("/api/generate", handle_generate),
        web.get("/api/status", handle_status),
        web.get("/api/notify_services", handle_notify_services),
        web.post("/api/notify_test", handle_notify_test),
        web.get("/view", handle_view),
        web.get("/download", handle_download),
    ])
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


# The whole UI is one self-contained page (vanilla JS, relative URLs so it
# works under the Ingress path prefix). Kept dependency-free on purpose.
INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HA Wrapped</title>
<style>
  /* Built to read like a Home Assistant settings page: HA's default theme
     colours and type, cards with a header, and settings rows (name and a
     short description on the left, the control on the right). Light is the
     default; dark follows the system (auto) or the Look setting, which
     writes data-theme on <html>. */
  :root {
    color-scheme: light;
    --primary: #03a9f4;
    --on-primary: #ffffff;
    --bg: #fafafa;
    --card: #ffffff;
    --text: #141414;
    --secondary: #727272;
    --divider: rgba(0, 0, 0, .12);
    --field: #f5f5f5;
    --field-hover: #ececec;
    --field-line: #949494;
    --hover: rgba(0, 0, 0, .04);
    --error: #db4437;
    --track: #bdbdbd;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --bg: #111111;
      --card: #1c1c1c;
      --text: #e1e1e1;
      --secondary: #9b9b9b;
      --divider: rgba(225, 225, 225, .12);
      --field: #2a2a2a;
      --field-hover: #323232;
      --field-line: #8c8c8c;
      --hover: rgba(255, 255, 255, .05);
      --track: #5c5c5c;
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #111111;
    --card: #1c1c1c;
    --text: #e1e1e1;
    --secondary: #9b9b9b;
    --divider: rgba(225, 225, 225, .12);
    --field: #2a2a2a;
    --field-hover: #323232;
    --field-line: #8c8c8c;
    --hover: rgba(255, 255, 255, .05);
    --track: #5c5c5c;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; background: var(--bg); color: var(--text);
    font: 14px/20px Roboto, Noto, "Noto Sans", system-ui, -apple-system, sans-serif;
    -webkit-font-smoothing: antialiased; }
  .page { max-width: 900px; margin: 0 auto; padding: 24px 16px 104px; }
  h1 { font-size: 24px; line-height: 32px; font-weight: 400; margin: 0 4px 16px; }

  /* ---- cards and rows */
  .card { background: var(--card); border: 1px solid var(--divider);
    border-radius: 12px; margin: 0 0 16px; }
  .card > h2 { font-size: 20px; line-height: 28px; font-weight: 400;
    margin: 0; padding: 16px 16px 0; }
  .card > .intro { margin: 4px 16px 8px; color: var(--secondary); }
  .row { display: flex; align-items: center; gap: 16px;
    padding: 10px 16px; min-height: 64px; }
  .row .info { flex: 1 1 auto; min-width: 0; }
  .row .name { font-size: 16px; line-height: 24px; }
  .row .desc { color: var(--secondary); }
  .row .ctl { flex: 0 0 280px; display: flex; gap: 8px; align-items: center; }
  .row .ctl > * { flex: 1 1 0; min-width: 0; }
  .row .ctl.when { flex-basis: 400px; }
  .row.block { display: block; }
  .row.block .ctl { margin-top: 8px; }
  .actions { display: flex; align-items: center; justify-content: flex-end;
    gap: 8px; flex-wrap: wrap; padding: 8px; border-top: 1px solid var(--divider); }
  .actions .status { flex: 1 1 auto; color: var(--secondary); padding: 0 8px; }
  @media (max-width: 600px) {
    .page { padding: 16px 8px 104px; }
    .row { flex-wrap: wrap; gap: 8px; }
    .row .ctl { flex: 1 1 100%; }
  }

  /* ---- fields: HA's filled text field */
  input, select { width: 100%; height: 48px; padding: 0 12px; font: inherit;
    font-size: 16px; color: var(--text); background: var(--field);
    border: none; border-bottom: 1px solid var(--field-line);
    border-radius: 4px 4px 0 0; appearance: none; -webkit-appearance: none; }
  select { padding-right: 32px; cursor: pointer;
    background-image: linear-gradient(45deg, transparent 50%, var(--secondary) 50%),
                      linear-gradient(-45deg, transparent 50%, var(--secondary) 50%);
    background-size: 5px 5px; background-repeat: no-repeat;
    background-position: calc(100% - 17px) 22px, calc(100% - 12px) 22px; }
  select option { background: var(--card); color: var(--text); }
  input:hover, select:hover { background-color: var(--field-hover); }
  input:focus, select:focus { outline: none; border-bottom: 2px solid var(--primary); }
  input::placeholder { color: var(--secondary); }
  .lbl { display: block; font-size: 12px; line-height: 16px; color: var(--secondary);
    margin: 0 0 4px 2px; }

  /* ---- switch */
  .switch { flex: 0 0 auto !important; appearance: none; -webkit-appearance: none;
    width: 36px; height: 14px; border-radius: 7px; background: var(--track);
    position: relative; cursor: pointer; border: 0; padding: 0; margin: 0 10px; }
  .switch::after { content: ""; position: absolute; top: -3px; left: -4px;
    width: 20px; height: 20px; border-radius: 50%; background: #fafafa;
    box-shadow: 0 1px 3px rgba(0,0,0,.4); transition: transform .15s; }
  .switch:checked { background: color-mix(in srgb, var(--primary) 50%, transparent); }
  .switch:checked::after { background: var(--primary); transform: translateX(20px); }
  .switch:focus-visible { outline: 2px solid var(--primary); outline-offset: 4px; }
  .row .ctl.end { justify-content: flex-end; }

  /* ---- buttons */
  button { font: inherit; cursor: pointer; }
  .btn { height: 36px; padding: 0 16px; border-radius: 18px; border: none;
    font-size: 14px; font-weight: 500; background: transparent; color: var(--primary); }
  .btn:hover { background: color-mix(in srgb, var(--primary) 10%, transparent); }
  .btn.filled { background: var(--primary); color: var(--on-primary); }
  .btn.filled:hover { filter: brightness(1.06); }
  .btn.danger { color: var(--error); }
  .btn.danger:hover { background: color-mix(in srgb, var(--error) 10%, transparent); }
  .btn[disabled] { opacity: .5; cursor: default; }
  .btn:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }

  /* save button appears once something changed, like HA's editors */
  .fab { position: fixed; right: 24px; bottom: 24px; z-index: 50; height: 48px;
    padding: 0 22px; border-radius: 24px; font-size: 15px;
    box-shadow: 0 3px 8px rgba(0,0,0,.25); transform: translateY(96px);
    visibility: hidden; transition: transform .2s, visibility 0s .2s; }
  .fab.show { transform: none; visibility: visible; transition: transform .2s; }

  /* ---- data entries (totals / events) */
  .item { border-top: 1px solid var(--divider); }
  .item-head { display: flex; align-items: center; gap: 12px; width: 100%;
    min-height: 56px; padding: 8px 16px; background: none; border: none;
    color: inherit; text-align: left; }
  .item-head:hover { background: var(--hover); }
  .item-title { font-size: 16px; line-height: 24px; }
  .item-sub { color: var(--secondary); overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; }
  .item-text { flex: 1 1 auto; min-width: 0; }
  .chev { flex: 0 0 auto; width: 24px; height: 24px; fill: var(--secondary);
    transition: transform .15s; }
  .item.open .chev { transform: rotate(180deg); }
  .item-body { display: none; padding: 4px 16px 8px; }
  .item.open .item-body { display: block; }
  .fields { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 16px; }
  .fields .wide { grid-column: 1 / -1; }
  @media (max-width: 600px) { .fields { grid-template-columns: 1fr; } }
  details.more { margin-top: 12px; }
  details.more > summary, details.adv > summary { cursor: pointer; color: var(--primary);
    font-weight: 500; list-style: none; padding: 6px 0; }
  details.more > summary::-webkit-details-marker,
  details.adv > summary::-webkit-details-marker { display: none; }
  details.more[open] > summary { margin-bottom: 8px; }
  .item-foot { display: flex; justify-content: flex-end; margin-top: 8px; }
  details.adv { padding: 0; }
  details.adv > summary { color: var(--text); font-weight: 400; font-size: 20px;
    line-height: 28px; padding: 16px; display: flex; align-items: center; }
  details.adv > summary .chev { margin-left: auto; }
  details.adv[open] > summary .chev { transform: rotate(180deg); }
  .note { margin: 0 16px 12px; color: var(--secondary); overflow-wrap: anywhere; }
  .note code { font-size: 13px; }

  /* entity picker (replaces the native datalist, unreliable in the HA app) */
  .combo { position: relative; }
  .combo-list { position: absolute; left: 0; right: 0; top: 100%; z-index: 600;
    background: var(--card); border: 1px solid var(--divider); border-radius: 0 0 8px 8px;
    max-height: 240px; overflow-y: auto; display: none;
    box-shadow: 0 6px 18px rgba(0,0,0,.2); }
  .combo.open .combo-list { display: block; }
  .combo-item { padding: 8px 12px; cursor: pointer; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  .combo-item:hover, .combo-item.hi { background: var(--hover); }
  .combo-sub { color: var(--secondary); font-size: 12px; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  .combo-empty { padding: 8px 12px; color: var(--secondary); }

  #log { white-space: pre-wrap; font: 12px/18px ui-monospace, "Roboto Mono", monospace;
    background: var(--field); border-radius: 8px; padding: 12px; margin: 0 16px 12px;
    max-height: 320px; overflow: auto; }

  /* full-screen viewer for the generated page (Ingress URLs can't be opened
     as a new top-level tab, Home Assistant answers those with 401) */
  .viewer { position: fixed; inset: 0; z-index: 1000; background: var(--bg);
    display: none; flex-direction: column; }
  .viewer.open { display: flex; }
  .viewer-bar { flex: 0 0 auto; display: flex; align-items: center; height: 56px;
    padding: 0 8px; border-bottom: 1px solid var(--divider); background: var(--card); }
  .viewer iframe { flex: 1 1 auto; width: 100%; border: 0; }
</style>
</head>
<body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <symbol id="chev" viewBox="0 0 24 24"><path d="M7.41 8.58 12 13.17l4.59-4.59L18 10l-6 6-6-6z"/></symbol>
</svg>
<div class="page">
  <h1 data-i18n="title">HA Wrapped</h1>

  <div class="card" id="latest">
    <h2 data-i18n="sec_latest">Your wrapped</h2>
    <p class="intro" id="latest_text"></p>
    <pre id="log" hidden></pre>
    <div class="actions">
      <span class="status" id="status"></span>
      <button class="btn" id="lnk_dl" onclick="downloadWrapped()" data-i18n="btn_download" hidden>Download HTML</button>
      <button class="btn" id="lnk_view" onclick="openWrapped()" data-i18n="btn_open" hidden>Open</button>
      <button class="btn filled" id="genbtn" onclick="generate()" data-i18n="btn_generate">Generate</button>
    </div>
  </div>

  <div class="card">
    <h2 data-i18n="sec_wrapped">Wrapped</h2>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_house">Home name</div>
        <div class="desc" data-i18n="d_house">Shown on the first and last page.</div></div>
      <div class="ctl"><input id="house_name"></div>
    </div>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_period">Period</div>
        <div class="desc" data-i18n="d_period">Leave year and month empty for the latest one.</div></div>
      <div class="ctl">
        <select id="period"><option value="yearly" data-i18n="opt_p_year">Year</option>
          <option value="monthly" data-i18n="opt_p_month">Month</option></select>
        <input id="year" type="number" inputmode="numeric" aria-label="year">
        <input id="month" type="number" inputmode="numeric" min="1" max="12" aria-label="month">
      </div>
    </div>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_language">Language</div>
        <div class="desc" data-i18n="d_language">For the wrapped and for this page.</div></div>
      <div class="ctl"><select id="language">
        <option value="en">English</option><option value="de">Deutsch</option>
        <option value="fr">Français</option><option value="es">Español</option>
        <option value="it">Italiano</option><option value="nl">Nederlands</option>
        <option value="pt">Português</option></select></div>
    </div>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_numfmt">Number format</div></div>
      <div class="ctl"><select id="number_format">
        <option value="comma_dot">1,234.5</option><option value="dot_comma">1.234,5</option>
        <option value="space_comma">1 234,5</option><option value="plain_dot">1234.5</option>
        <option value="plain_comma">1234,5</option></select></div>
    </div>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_theme">Look</div>
        <div class="desc" data-i18n="d_theme">People viewing it can still switch.</div></div>
      <div class="ctl"><select id="theme"><option value="auto" data-i18n="opt_auto">Automatic</option>
        <option value="dark" data-i18n="opt_dark">Dark</option>
        <option value="light" data-i18n="opt_light">Light</option></select></div>
    </div>
  </div>

  <div class="card">
    <h2 data-i18n="sec_stats">Totals</h2>
    <p class="intro" data-i18n="d_stats">Meters and sensors with long-term statistics, like energy, water or temperature.</p>
    <div id="statistics"></div>
    <div class="actions"><button class="btn" onclick="addStat(undefined, true)" data-i18n="btn_addstat">Add total</button></div>
  </div>

  <div class="card">
    <h2 data-i18n="sec_counts">Events</h2>
    <p class="intro" data-i18n="d_counts">How often something happened, like laundry loads or doorbell rings.</p>
    <div id="counts"></div>
    <div class="actions"><button class="btn" onclick="addCount(undefined, true)" data-i18n="btn_addcount">Add event</button></div>
  </div>

  <div class="card">
    <h2 data-i18n="sec_updates">Updates</h2>
    <p class="intro" data-i18n="d_updates">Counts the updates this home installed: Home Assistant, the system, apps, HACS and device firmware.</p>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_updates">Show updates</div>
        <div class="desc" data-i18n="d_updates_on">The app notes every update from now on. Before that it uses your history and backups.</div></div>
      <div class="ctl end"><input type="checkbox" class="switch" id="updates_enabled" role="switch"></div>
    </div>
    <div class="row" id="usplit_row">
      <div class="info"><div class="name" data-i18n="l_usplit">One page per kind</div>
        <div class="desc" data-i18n="d_usplit">Extra pages for Core, apps, HACS and so on, besides the total.</div></div>
      <div class="ctl end"><input type="checkbox" class="switch" id="updates_split" role="switch"></div>
    </div>
  </div>

  <div class="card">
    <h2 data-i18n="sec_ai">AI texts</h2>
    <p class="intro" data-i18n="d_ai">A short line for every number. Only the totals are sent, never your history.</p>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_ai">Written by</div></div>
      <div class="ctl"><select id="ai_provider">
        <option value="auto" data-i18n="opt_ai_auto">Automatic</option>
        <option value="ai_task" data-i18n="opt_ai_task">Home Assistant AI</option>
        <option value="anthropic" data-i18n="opt_ai_anthropic">Claude, own API key</option>
        <option value="off" data-i18n="opt_ai_off">Nobody, plain names</option></select></div>
    </div>
    <div class="row" id="ai_task_wrap">
      <div class="info"><div class="name" data-i18n="l_aientity">AI entity</div>
        <div class="desc" data-i18n="d_aientity">Set up in Home Assistant under Settings, System, General.</div></div>
      <div class="ctl"><select id="ai_task_entity"><option value="" data-i18n="opt_aientity_default">Default</option></select></div>
    </div>
    <div class="row" id="apikey_wrap">
      <div class="info"><div class="name" data-i18n="l_apikey">Anthropic API key</div>
        <div class="desc" data-i18n="d_apikey">Only needed for Claude.</div></div>
      <div class="ctl"><input id="anthropic_api_key" type="password" autocomplete="off" data-i18n-ph="ph_apikey" placeholder="sk-ant-"></div>
    </div>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_tone">Tone</div>
        <div class="desc" data-i18n="d_tone">In your own words.</div></div>
      <div class="ctl"><input id="tone"></div>
    </div>
  </div>

  <div class="card">
    <h2 data-i18n="sec_schedule">Schedule</h2>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_auto">Create automatically</div>
        <div class="desc" data-i18n="d_auto">Right after a month or year ends.</div></div>
      <div class="ctl"><select id="auto_generate">
        <option value="off" data-i18n="opt_off">Off</option>
        <option value="monthly" data-i18n="opt_a_month">Every month</option>
        <option value="yearly" data-i18n="opt_a_year">Every year</option>
        <option value="both" data-i18n="opt_both">Every month and year</option></select></div>
    </div>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_notify">Push notification</div>
        <div class="desc" data-i18n="d_notify">Once a year with the year so far. Tapping it opens the wrapped.</div></div>
      <div class="ctl end"><input type="checkbox" class="switch" id="notify_enabled" role="switch"></div>
    </div>
    <div id="notify_more">
      <div class="row">
        <div class="info"><div class="name" data-i18n="l_nwhen">Day and time</div></div>
        <div class="ctl when">
          <input id="notify_day" type="number" inputmode="numeric" min="1" max="31" placeholder="1" style="flex:0 0 64px">
          <select id="notify_month"></select>
          <input id="notify_time" type="time" style="flex:0 0 128px">
        </div>
      </div>
      <div class="row block">
        <div class="info"><div class="name" data-i18n="l_ntargets">Send to</div>
          <div class="desc" data-i18n="d_ntargets">One or more notify services, usually your phone.</div></div>
        <div class="ctl" id="ntargets_wrap"></div>
      </div>
      <div class="row block">
        <details class="more" style="margin:0">
          <summary data-i18n="l_ntext">Own text</summary>
          <div class="desc" data-i18n="d_ntext" style="margin-bottom:8px">{year} and {house} are filled in.</div>
          <div class="fields">
            <div class="wide"><input id="notify_title" aria-label="title"></div>
            <div class="wide"><input id="notify_message" aria-label="message"></div>
          </div>
        </details>
      </div>
    </div>
    <div class="actions" id="notify_actions">
      <span class="status" id="nstatus"></span>
      <button class="btn" onclick="testNotify()" id="ntestbtn" data-i18n="btn_ntest">Send test</button>
    </div>
  </div>

  <details class="card adv">
    <summary><span data-i18n="sec_advanced">Advanced</span><svg class="chev"><use href="#chev"/></svg></summary>
    <div class="row">
      <div class="info"><div class="name" data-i18n="l_tz">Time zone offset</div>
        <div class="desc" data-i18n="d_tz">Where days, months and years begin.</div></div>
      <div class="ctl"><input id="tz_offset" placeholder="+01:00"></div>
    </div>
    <p class="note" id="dash_hint"></p>
    <p class="note" id="auto_hint"></p>
  </details>
</div>

<button class="btn filled fab" id="savebtn" onclick="saveConfig()" data-i18n="btn_save">Save</button>

<div id="viewer" class="viewer">
  <div class="viewer-bar">
    <button class="btn" onclick="closeWrapped()" data-i18n="btn_close">Close</button>
  </div>
  <iframe id="viewer-frame" title="HA Wrapped"></iframe>
</div>

<script>
const $ = id => document.getElementById(id);

// UI strings per language (this page only; the wrapped itself is translated
// in the engine). Plain, short, sentence case.
const I18N = {
  en: {
    title:"HA Wrapped",
    sec_latest:"Your wrapped", latest_none:"Nothing generated yet. Pick your totals and events below, then tap Generate.",
    btn_open:"Open", btn_download:"Download HTML", btn_generate:"Generate", btn_save:"Save", btn_close:"Close",
    sec_wrapped:"Wrapped",
    l_house:"Home name", d_house:"Shown on the first and last page.",
    l_period:"Period", d_period:"Leave year and month empty for the latest one.",
    opt_p_year:"Year", opt_p_month:"Month",
    l_language:"Language", d_language:"For the wrapped and for this page.",
    l_numfmt:"Number format",
    l_theme:"Look", d_theme:"People viewing it can still switch.",
    opt_auto:"Automatic", opt_dark:"Dark", opt_light:"Light",
    sec_stats:"Totals", d_stats:"Meters and sensors with long-term statistics, like energy, water or temperature.",
    sec_counts:"Events", d_counts:"How often something happened, like laundry loads or doorbell rings.",
    btn_addstat:"Add total", btn_addcount:"Add event",
    sec_updates:"Updates", d_updates:"Counts the updates this home installed: Home Assistant, the system, apps, HACS and device firmware.",
    l_updates:"Show updates", d_updates_on:"The app notes every update from now on. Before that it uses your history and backups.",
    l_usplit:"One page per kind", d_usplit:"Extra pages for Core, apps, HACS and so on, besides the total.",
    f_entity:"Entity", f_entities:"Entities (several add up)", f_label:"Name",
    f_aggregate:"Calculation", agg_sum:"Total", agg_mean:"Average", agg_max:"Highest value",
    agg_delta:"Counter, difference",
    f_unit:"Unit", f_tostate:"Counts when it turns", f_scale:"Multiply by",
    f_decimals:"Decimal places", f_footnote:"Small print", f_more:"More options",
    btn_remove:"Remove", item_new:"New entry",
    sec_ai:"AI texts", d_ai:"A short line for every number. Only the totals are sent, never your history.",
    l_ai:"Written by", opt_ai_auto:"Automatic", opt_ai_task:"Home Assistant AI",
    opt_ai_anthropic:"Claude, own API key", opt_ai_off:"Nobody, plain names",
    l_aientity:"AI entity", d_aientity:"Set up in Home Assistant under Settings, System, General.",
    opt_aientity_default:"Default",
    l_apikey:"Anthropic API key", d_apikey:"Only needed for Claude.", ph_apikey:"sk-ant-",
    l_tone:"Tone", d_tone:"In your own words.",
    sec_schedule:"Schedule",
    l_auto:"Create automatically", d_auto:"Right after a month or year ends.",
    opt_off:"Off", opt_a_month:"Every month", opt_a_year:"Every year", opt_both:"Every month and year",
    l_notify:"Push notification", d_notify:"Once a year with the year so far. Tapping it opens the wrapped.",
    l_nwhen:"Day and time", l_ntargets:"Send to", d_ntargets:"One or more notify services, usually your phone.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Own text", d_ntext:"{year} and {house} are filled in.",
    btn_ntest:"Send test", st_nsent:"Test sent", st_nfail:"Test failed", st_nnotarget:"Pick where to send it first.",
    sec_advanced:"Advanced", l_tz:"Time zone offset", d_tz:"Where days, months and years begin.",
    dash_hint:"For a dashboard, show {url} in a webpage card. It always has the newest one.",
    auto_stdin:"Your own schedule: an automation can call {action} with addon: {slug} and input: generate (or monthly, yearly, this_month).",
    auto_next:"Next automatic run:", auto_nextpush:"Next push:", auto_last:"Last run:",
    auto_ok:"done", auto_failed:"failed", auto_retry:"Trying again. Last error:",
    st_saved:"Saved", st_savefail:"Could not save", st_working:"Working", st_generating:"Generating",
    st_done:"Done", st_failed:"Failed, see the log", st_error:"Error",
    pick_none:"No match. Type the full entity ID.", pick_loading:"Loading entities",
  },
  de: {
    title:"HA Wrapped",
    sec_latest:"Dein Wrapped", latest_none:"Noch nichts erstellt. Wähle unten deine Summen und Ereignisse und tippe dann auf Erstellen.",
    btn_open:"Öffnen", btn_download:"HTML herunterladen", btn_generate:"Erstellen", btn_save:"Speichern", btn_close:"Schließen",
    sec_wrapped:"Wrapped",
    l_house:"Name des Zuhauses", d_house:"Steht auf der ersten und letzten Seite.",
    l_period:"Zeitraum", d_period:"Jahr und Monat leer lassen für den jeweils letzten.",
    opt_p_year:"Jahr", opt_p_month:"Monat",
    l_language:"Sprache", d_language:"Für das Wrapped und diese Seite.",
    l_numfmt:"Zahlenformat",
    l_theme:"Aussehen", d_theme:"Wer es ansieht, kann trotzdem umschalten.",
    opt_auto:"Automatisch", opt_dark:"Dunkel", opt_light:"Hell",
    sec_stats:"Summen", d_stats:"Zähler und Sensoren mit Langzeitstatistik, etwa Strom, Wasser oder Temperatur.",
    sec_counts:"Ereignisse", d_counts:"Wie oft etwas passiert ist, etwa Waschgänge oder Klingeln an der Tür.",
    btn_addstat:"Summe hinzufügen", btn_addcount:"Ereignis hinzufügen",
    sec_updates:"Updates", d_updates:"Zählt die Updates, die dieses Zuhause installiert hat: Home Assistant, System, Apps, HACS und Geräte-Firmware.",
    l_updates:"Updates zeigen", d_updates_on:"Die App merkt sich ab jetzt jedes Update. Davor nutzt sie deinen Verlauf und deine Backups.",
    l_usplit:"Eine Seite pro Art", d_usplit:"Zusätzliche Seiten für Core, Apps, HACS und so weiter, neben der Summe.",
    f_entity:"Entität", f_entities:"Entitäten (mehrere werden addiert)", f_label:"Name",
    f_aggregate:"Berechnung", agg_sum:"Summe", agg_mean:"Durchschnitt", agg_max:"Höchstwert",
    agg_delta:"Zählerstand, Differenz",
    f_unit:"Einheit", f_tostate:"Zählt, wenn sie wechselt zu", f_scale:"Multiplizieren mit",
    f_decimals:"Nachkommastellen", f_footnote:"Kleingedrucktes", f_more:"Weitere Optionen",
    btn_remove:"Entfernen", item_new:"Neuer Eintrag",
    sec_ai:"KI-Texte", d_ai:"Ein kurzer Satz zu jeder Zahl. Gesendet werden nur die Summen, nie dein Verlauf.",
    l_ai:"Geschrieben von", opt_ai_auto:"Automatisch", opt_ai_task:"Home Assistant KI",
    opt_ai_anthropic:"Claude, eigener API-Key", opt_ai_off:"Niemand, nur Namen",
    l_aientity:"KI-Entität", d_aientity:"Eingerichtet in Home Assistant unter Einstellungen, System, Allgemein.",
    opt_aientity_default:"Standard",
    l_apikey:"Anthropic API-Key", d_apikey:"Nur für Claude nötig.", ph_apikey:"sk-ant-",
    l_tone:"Tonfall", d_tone:"In deinen eigenen Worten.",
    sec_schedule:"Zeitplan",
    l_auto:"Automatisch erstellen", d_auto:"Direkt nachdem ein Monat oder Jahr zu Ende ist.",
    opt_off:"Aus", opt_a_month:"Jeden Monat", opt_a_year:"Jedes Jahr", opt_both:"Jeden Monat und jedes Jahr",
    l_notify:"Push-Benachrichtigung", d_notify:"Einmal im Jahr mit dem bisherigen Jahr. Antippen öffnet das Wrapped.",
    l_nwhen:"Tag und Uhrzeit", l_ntargets:"Senden an", d_ntargets:"Ein oder mehrere Benachrichtigungsdienste, meist dein Handy.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Eigener Text", d_ntext:"{year} und {house} werden eingesetzt.",
    btn_ntest:"Test senden", st_nsent:"Test gesendet", st_nfail:"Test fehlgeschlagen", st_nnotarget:"Wähle zuerst, wohin es gehen soll.",
    sec_advanced:"Erweitert", l_tz:"Zeitzonen-Versatz", d_tz:"Wann Tage, Monate und Jahre beginnen.",
    dash_hint:"Für ein Dashboard {url} in einer Webseiten-Karte anzeigen. Dort liegt immer das neueste.",
    auto_stdin:"Eigener Zeitplan: Eine Automation kann {action} mit addon: {slug} und input: generate aufrufen (oder monthly, yearly, this_month).",
    auto_next:"Nächster automatischer Lauf:", auto_nextpush:"Nächste Push-Nachricht:", auto_last:"Letzter Lauf:",
    auto_ok:"fertig", auto_failed:"fehlgeschlagen", auto_retry:"Wird wiederholt. Letzter Fehler:",
    st_saved:"Gespeichert", st_savefail:"Speichern fehlgeschlagen", st_working:"Läuft", st_generating:"Wird erstellt",
    st_done:"Fertig", st_failed:"Fehlgeschlagen, siehe Log", st_error:"Fehler",
    pick_none:"Kein Treffer. Gib die vollständige Entitäts-ID ein.", pick_loading:"Entitäten werden geladen",
  },
  fr: {
    title:"HA Wrapped",
    sec_latest:"Ton wrapped", latest_none:"Rien n'a encore été créé. Choisis tes totaux et événements ci-dessous, puis touche Créer.",
    btn_open:"Ouvrir", btn_download:"Télécharger le HTML", btn_generate:"Créer", btn_save:"Enregistrer", btn_close:"Fermer",
    sec_wrapped:"Wrapped",
    l_house:"Nom de la maison", d_house:"Affiché sur la première et la dernière page.",
    l_period:"Période", d_period:"Laisse l'année et le mois vides pour la plus récente.",
    opt_p_year:"Année", opt_p_month:"Mois",
    l_language:"Langue", d_language:"Pour le wrapped et pour cette page.",
    l_numfmt:"Format des nombres",
    l_theme:"Apparence", d_theme:"Les personnes qui le regardent peuvent quand même changer.",
    opt_auto:"Automatique", opt_dark:"Sombre", opt_light:"Clair",
    sec_stats:"Totaux", d_stats:"Compteurs et capteurs avec statistiques à long terme, comme l'énergie, l'eau ou la température.",
    sec_counts:"Événements", d_counts:"Combien de fois quelque chose s'est produit, comme les lessives ou les coups de sonnette.",
    btn_addstat:"Ajouter un total", btn_addcount:"Ajouter un événement",
    sec_updates:"Mises à jour", d_updates:"Compte les mises à jour installées : Home Assistant, le système, les applis, HACS et le firmware des appareils.",
    l_updates:"Afficher les mises à jour", d_updates_on:"L'appli note chaque mise à jour à partir de maintenant. Avant, elle utilise l'historique et les sauvegardes.",
    l_usplit:"Une page par type", d_usplit:"Des pages en plus pour Core, les applis, HACS et le reste, en plus du total.",
    f_entity:"Entité", f_entities:"Entités (plusieurs s'additionnent)", f_label:"Nom",
    f_aggregate:"Calcul", agg_sum:"Total", agg_mean:"Moyenne", agg_max:"Valeur maximale",
    agg_delta:"Compteur, différence",
    f_unit:"Unité", f_tostate:"Compte quand il passe à", f_scale:"Multiplier par",
    f_decimals:"Décimales", f_footnote:"Petits caractères", f_more:"Plus d'options",
    btn_remove:"Supprimer", item_new:"Nouvelle entrée",
    sec_ai:"Textes IA", d_ai:"Une courte phrase pour chaque nombre. Seuls les totaux sont envoyés, jamais ton historique.",
    l_ai:"Écrit par", opt_ai_auto:"Automatique", opt_ai_task:"IA de Home Assistant",
    opt_ai_anthropic:"Claude, ta clé API", opt_ai_off:"Personne, noms simples",
    l_aientity:"Entité IA", d_aientity:"À configurer dans Home Assistant sous Paramètres, Système, Général.",
    opt_aientity_default:"Par défaut",
    l_apikey:"Clé API Anthropic", d_apikey:"Seulement pour Claude.", ph_apikey:"sk-ant-",
    l_tone:"Ton", d_tone:"Avec tes propres mots.",
    sec_schedule:"Planification",
    l_auto:"Créer automatiquement", d_auto:"Juste après la fin d'un mois ou d'une année.",
    opt_off:"Désactivé", opt_a_month:"Chaque mois", opt_a_year:"Chaque année", opt_both:"Chaque mois et chaque année",
    l_notify:"Notification push", d_notify:"Une fois par an avec l'année jusqu'ici. Un appui ouvre le wrapped.",
    l_nwhen:"Jour et heure", l_ntargets:"Envoyer à", d_ntargets:"Un ou plusieurs services de notification, souvent ton téléphone.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Texte personnalisé", d_ntext:"{year} et {house} sont remplis.",
    btn_ntest:"Envoyer un test", st_nsent:"Test envoyé", st_nfail:"Échec du test", st_nnotarget:"Choisis d'abord où l'envoyer.",
    sec_advanced:"Avancé", l_tz:"Décalage horaire", d_tz:"Quand commencent les jours, mois et années.",
    dash_hint:"Pour un tableau de bord, affiche {url} dans une carte page web. Il contient toujours le plus récent.",
    auto_stdin:"Ton propre planning : une automatisation peut appeler {action} avec addon: {slug} et input: generate (ou monthly, yearly, this_month).",
    auto_next:"Prochaine création automatique :", auto_nextpush:"Prochaine notification :", auto_last:"Dernière création :",
    auto_ok:"terminée", auto_failed:"échouée", auto_retry:"Nouvel essai. Dernière erreur :",
    st_saved:"Enregistré", st_savefail:"Échec de l'enregistrement", st_working:"En cours", st_generating:"Création",
    st_done:"Terminé", st_failed:"Échec, voir le journal", st_error:"Erreur",
    pick_none:"Aucun résultat. Saisis l'ID complet de l'entité.", pick_loading:"Chargement des entités",
  },
  es: {
    title:"HA Wrapped",
    sec_latest:"Tu wrapped", latest_none:"Aún no se ha creado nada. Elige abajo tus totales y eventos y toca Crear.",
    btn_open:"Abrir", btn_download:"Descargar HTML", btn_generate:"Crear", btn_save:"Guardar", btn_close:"Cerrar",
    sec_wrapped:"Wrapped",
    l_house:"Nombre de la casa", d_house:"Aparece en la primera y la última página.",
    l_period:"Periodo", d_period:"Deja año y mes vacíos para el más reciente.",
    opt_p_year:"Año", opt_p_month:"Mes",
    l_language:"Idioma", d_language:"Para el wrapped y para esta página.",
    l_numfmt:"Formato de números",
    l_theme:"Apariencia", d_theme:"Quien lo vea puede cambiarla igualmente.",
    opt_auto:"Automática", opt_dark:"Oscura", opt_light:"Clara",
    sec_stats:"Totales", d_stats:"Contadores y sensores con estadísticas a largo plazo, como energía, agua o temperatura.",
    sec_counts:"Eventos", d_counts:"Cuántas veces pasó algo, como lavadoras o timbrazos.",
    btn_addstat:"Añadir total", btn_addcount:"Añadir evento",
    sec_updates:"Actualizaciones", d_updates:"Cuenta las actualizaciones instaladas: Home Assistant, el sistema, las apps, HACS y el firmware de los dispositivos.",
    l_updates:"Mostrar actualizaciones", d_updates_on:"La app anota cada actualización desde ahora. Antes usa tu historial y tus copias de seguridad.",
    l_usplit:"Una página por tipo", d_usplit:"Páginas extra para Core, apps, HACS y demás, además del total.",
    f_entity:"Entidad", f_entities:"Entidades (varias se suman)", f_label:"Nombre",
    f_aggregate:"Cálculo", agg_sum:"Total", agg_mean:"Media", agg_max:"Valor máximo",
    agg_delta:"Contador, diferencia",
    f_unit:"Unidad", f_tostate:"Cuenta cuando cambia a", f_scale:"Multiplicar por",
    f_decimals:"Decimales", f_footnote:"Letra pequeña", f_more:"Más opciones",
    btn_remove:"Quitar", item_new:"Nueva entrada",
    sec_ai:"Textos de IA", d_ai:"Una frase corta para cada número. Solo se envían los totales, nunca tu historial.",
    l_ai:"Escrito por", opt_ai_auto:"Automático", opt_ai_task:"IA de Home Assistant",
    opt_ai_anthropic:"Claude, clave API propia", opt_ai_off:"Nadie, solo nombres",
    l_aientity:"Entidad de IA", d_aientity:"Se configura en Home Assistant en Ajustes, Sistema, General.",
    opt_aientity_default:"Predeterminada",
    l_apikey:"Clave API de Anthropic", d_apikey:"Solo hace falta para Claude.", ph_apikey:"sk-ant-",
    l_tone:"Tono", d_tone:"Con tus propias palabras.",
    sec_schedule:"Programación",
    l_auto:"Crear automáticamente", d_auto:"Justo al terminar un mes o un año.",
    opt_off:"Desactivado", opt_a_month:"Cada mes", opt_a_year:"Cada año", opt_both:"Cada mes y cada año",
    l_notify:"Notificación push", d_notify:"Una vez al año con el año hasta la fecha. Al tocarla se abre el wrapped.",
    l_nwhen:"Día y hora", l_ntargets:"Enviar a", d_ntargets:"Uno o varios servicios de notificación, normalmente tu móvil.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Texto propio", d_ntext:"{year} y {house} se rellenan solos.",
    btn_ntest:"Enviar prueba", st_nsent:"Prueba enviada", st_nfail:"La prueba falló", st_nnotarget:"Elige primero a dónde enviarla.",
    sec_advanced:"Avanzado", l_tz:"Desfase horario", d_tz:"Cuándo empiezan los días, meses y años.",
    dash_hint:"Para un panel, muestra {url} en una tarjeta de página web. Siempre tiene el más reciente.",
    auto_stdin:"Tu propio horario: una automatización puede llamar a {action} con addon: {slug} e input: generate (o monthly, yearly, this_month).",
    auto_next:"Próxima creación automática:", auto_nextpush:"Próxima notificación:", auto_last:"Última creación:",
    auto_ok:"hecha", auto_failed:"fallida", auto_retry:"Se reintentará. Último error:",
    st_saved:"Guardado", st_savefail:"No se pudo guardar", st_working:"En curso", st_generating:"Creando",
    st_done:"Hecho", st_failed:"Falló, mira el registro", st_error:"Error",
    pick_none:"Sin resultados. Escribe el ID completo de la entidad.", pick_loading:"Cargando entidades",
  },
  it: {
    title:"HA Wrapped",
    sec_latest:"Il tuo wrapped", latest_none:"Non è stato ancora creato nulla. Scegli qui sotto totali ed eventi, poi tocca Crea.",
    btn_open:"Apri", btn_download:"Scarica HTML", btn_generate:"Crea", btn_save:"Salva", btn_close:"Chiudi",
    sec_wrapped:"Wrapped",
    l_house:"Nome della casa", d_house:"Compare sulla prima e sull'ultima pagina.",
    l_period:"Periodo", d_period:"Lascia vuoti anno e mese per il più recente.",
    opt_p_year:"Anno", opt_p_month:"Mese",
    l_language:"Lingua", d_language:"Per il wrapped e per questa pagina.",
    l_numfmt:"Formato dei numeri",
    l_theme:"Aspetto", d_theme:"Chi lo guarda può comunque cambiarlo.",
    opt_auto:"Automatico", opt_dark:"Scuro", opt_light:"Chiaro",
    sec_stats:"Totali", d_stats:"Contatori e sensori con statistiche a lungo termine, come energia, acqua o temperatura.",
    sec_counts:"Eventi", d_counts:"Quante volte è successo qualcosa, come lavatrici o suoni del campanello.",
    btn_addstat:"Aggiungi totale", btn_addcount:"Aggiungi evento",
    sec_updates:"Aggiornamenti", d_updates:"Conta gli aggiornamenti installati: Home Assistant, il sistema, le app, HACS e il firmware dei dispositivi.",
    l_updates:"Mostra aggiornamenti", d_updates_on:"Da ora l'app annota ogni aggiornamento. Prima usa la cronologia e i backup.",
    l_usplit:"Una pagina per tipo", d_usplit:"Pagine in più per Core, app, HACS e il resto, oltre al totale.",
    f_entity:"Entità", f_entities:"Entità (più entità si sommano)", f_label:"Nome",
    f_aggregate:"Calcolo", agg_sum:"Totale", agg_mean:"Media", agg_max:"Valore massimo",
    agg_delta:"Contatore, differenza",
    f_unit:"Unità", f_tostate:"Conta quando passa a", f_scale:"Moltiplica per",
    f_decimals:"Decimali", f_footnote:"Nota in piccolo", f_more:"Altre opzioni",
    btn_remove:"Rimuovi", item_new:"Nuova voce",
    sec_ai:"Testi IA", d_ai:"Una frase breve per ogni numero. Vengono inviati solo i totali, mai la cronologia.",
    l_ai:"Scritto da", opt_ai_auto:"Automatico", opt_ai_task:"IA di Home Assistant",
    opt_ai_anthropic:"Claude, chiave API tua", opt_ai_off:"Nessuno, solo nomi",
    l_aientity:"Entità IA", d_aientity:"Si configura in Home Assistant in Impostazioni, Sistema, Generale.",
    opt_aientity_default:"Predefinita",
    l_apikey:"Chiave API Anthropic", d_apikey:"Serve solo per Claude.", ph_apikey:"sk-ant-",
    l_tone:"Tono", d_tone:"Con parole tue.",
    sec_schedule:"Pianificazione",
    l_auto:"Crea automaticamente", d_auto:"Appena finisce un mese o un anno.",
    opt_off:"Disattivato", opt_a_month:"Ogni mese", opt_a_year:"Ogni anno", opt_both:"Ogni mese e ogni anno",
    l_notify:"Notifica push", d_notify:"Una volta all'anno con l'anno finora. Toccandola si apre il wrapped.",
    l_nwhen:"Giorno e ora", l_ntargets:"Invia a", d_ntargets:"Uno o più servizi di notifica, di solito il telefono.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Testo personalizzato", d_ntext:"{year} e {house} vengono compilati.",
    btn_ntest:"Invia prova", st_nsent:"Prova inviata", st_nfail:"Prova non riuscita", st_nnotarget:"Scegli prima dove inviarla.",
    sec_advanced:"Avanzate", l_tz:"Fuso orario", d_tz:"Quando iniziano giorni, mesi e anni.",
    dash_hint:"Per una dashboard, mostra {url} in una scheda pagina web. Contiene sempre il più recente.",
    auto_stdin:"Pianificazione tua: un'automazione può chiamare {action} con addon: {slug} e input: generate (oppure monthly, yearly, this_month).",
    auto_next:"Prossima creazione automatica:", auto_nextpush:"Prossima notifica:", auto_last:"Ultima creazione:",
    auto_ok:"fatta", auto_failed:"non riuscita", auto_retry:"Nuovo tentativo. Ultimo errore:",
    st_saved:"Salvato", st_savefail:"Salvataggio non riuscito", st_working:"In corso", st_generating:"Creazione",
    st_done:"Fatto", st_failed:"Non riuscito, vedi il log", st_error:"Errore",
    pick_none:"Nessun risultato. Scrivi l'ID completo dell'entità.", pick_loading:"Caricamento entità",
  },
  nl: {
    title:"HA Wrapped",
    sec_latest:"Jouw wrapped", latest_none:"Nog niets gemaakt. Kies hieronder je totalen en gebeurtenissen en tik dan op Maken.",
    btn_open:"Openen", btn_download:"HTML downloaden", btn_generate:"Maken", btn_save:"Opslaan", btn_close:"Sluiten",
    sec_wrapped:"Wrapped",
    l_house:"Naam van je huis", d_house:"Staat op de eerste en laatste pagina.",
    l_period:"Periode", d_period:"Laat jaar en maand leeg voor de meest recente.",
    opt_p_year:"Jaar", opt_p_month:"Maand",
    l_language:"Taal", d_language:"Voor de wrapped en voor deze pagina.",
    l_numfmt:"Getalnotatie",
    l_theme:"Weergave", d_theme:"Wie het bekijkt, kan toch wisselen.",
    opt_auto:"Automatisch", opt_dark:"Donker", opt_light:"Licht",
    sec_stats:"Totalen", d_stats:"Meters en sensoren met langetermijnstatistieken, zoals energie, water of temperatuur.",
    sec_counts:"Gebeurtenissen", d_counts:"Hoe vaak iets gebeurde, zoals wasbeurten of keren dat de bel ging.",
    btn_addstat:"Totaal toevoegen", btn_addcount:"Gebeurtenis toevoegen",
    sec_updates:"Updates", d_updates:"Telt de geïnstalleerde updates: Home Assistant, het systeem, apps, HACS en firmware van apparaten.",
    l_updates:"Updates tonen", d_updates_on:"De app noteert vanaf nu elke update. Daarvoor gebruikt hij je geschiedenis en back-ups.",
    l_usplit:"Eén pagina per soort", d_usplit:"Extra pagina's voor Core, apps, HACS enzovoort, naast het totaal.",
    f_entity:"Entiteit", f_entities:"Entiteiten (meerdere tellen op)", f_label:"Naam",
    f_aggregate:"Berekening", agg_sum:"Totaal", agg_mean:"Gemiddelde", agg_max:"Hoogste waarde",
    agg_delta:"Meterstand, verschil",
    f_unit:"Eenheid", f_tostate:"Telt als hij wordt", f_scale:"Vermenigvuldigen met",
    f_decimals:"Decimalen", f_footnote:"Kleine lettertjes", f_more:"Meer opties",
    btn_remove:"Verwijderen", item_new:"Nieuw item",
    sec_ai:"AI-teksten", d_ai:"Een korte zin bij elk getal. Alleen de totalen worden verstuurd, nooit je geschiedenis.",
    l_ai:"Geschreven door", opt_ai_auto:"Automatisch", opt_ai_task:"Home Assistant AI",
    opt_ai_anthropic:"Claude, eigen API-sleutel", opt_ai_off:"Niemand, alleen namen",
    l_aientity:"AI-entiteit", d_aientity:"In te stellen in Home Assistant onder Instellingen, Systeem, Algemeen.",
    opt_aientity_default:"Standaard",
    l_apikey:"Anthropic API-sleutel", d_apikey:"Alleen nodig voor Claude.", ph_apikey:"sk-ant-",
    l_tone:"Toon", d_tone:"In je eigen woorden.",
    sec_schedule:"Planning",
    l_auto:"Automatisch maken", d_auto:"Meteen na het einde van een maand of jaar.",
    opt_off:"Uit", opt_a_month:"Elke maand", opt_a_year:"Elk jaar", opt_both:"Elke maand en elk jaar",
    l_notify:"Pushmelding", d_notify:"Eén keer per jaar met het jaar tot nu toe. Tikken opent de wrapped.",
    l_nwhen:"Dag en tijd", l_ntargets:"Versturen naar", d_ntargets:"Eén of meer meldingsdiensten, meestal je telefoon.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Eigen tekst", d_ntext:"{year} en {house} worden ingevuld.",
    btn_ntest:"Test versturen", st_nsent:"Test verstuurd", st_nfail:"Test mislukt", st_nnotarget:"Kies eerst waarheen.",
    sec_advanced:"Geavanceerd", l_tz:"Tijdzoneverschil", d_tz:"Wanneer dagen, maanden en jaren beginnen.",
    dash_hint:"Voor een dashboard: toon {url} in een webpaginakaart. Daar staat altijd de nieuwste.",
    auto_stdin:"Eigen schema: een automatisering kan {action} aanroepen met addon: {slug} en input: generate (of monthly, yearly, this_month).",
    auto_next:"Volgende automatische run:", auto_nextpush:"Volgende pushmelding:", auto_last:"Laatste run:",
    auto_ok:"klaar", auto_failed:"mislukt", auto_retry:"Wordt opnieuw geprobeerd. Laatste fout:",
    st_saved:"Opgeslagen", st_savefail:"Opslaan mislukt", st_working:"Bezig", st_generating:"Wordt gemaakt",
    st_done:"Klaar", st_failed:"Mislukt, zie het log", st_error:"Fout",
    pick_none:"Geen resultaat. Typ de volledige entiteit-ID.", pick_loading:"Entiteiten laden",
  },
  pt: {
    title:"HA Wrapped",
    sec_latest:"Seu wrapped", latest_none:"Nada criado ainda. Escolha abaixo seus totais e eventos e toque em Criar.",
    btn_open:"Abrir", btn_download:"Baixar HTML", btn_generate:"Criar", btn_save:"Salvar", btn_close:"Fechar",
    sec_wrapped:"Wrapped",
    l_house:"Nome da casa", d_house:"Aparece na primeira e na última página.",
    l_period:"Período", d_period:"Deixe ano e mês vazios para o mais recente.",
    opt_p_year:"Ano", opt_p_month:"Mês",
    l_language:"Idioma", d_language:"Para o wrapped e para esta página.",
    l_numfmt:"Formato de números",
    l_theme:"Aparência", d_theme:"Quem vê ainda pode trocar.",
    opt_auto:"Automática", opt_dark:"Escura", opt_light:"Clara",
    sec_stats:"Totais", d_stats:"Medidores e sensores com estatísticas de longo prazo, como energia, água ou temperatura.",
    sec_counts:"Eventos", d_counts:"Quantas vezes algo aconteceu, como lavagens ou toques da campainha.",
    btn_addstat:"Adicionar total", btn_addcount:"Adicionar evento",
    sec_updates:"Atualizações", d_updates:"Conta as atualizações instaladas: Home Assistant, o sistema, as apps, o HACS e o firmware dos dispositivos.",
    l_updates:"Mostrar atualizações", d_updates_on:"A app regista cada atualização a partir de agora. Antes disso usa o histórico e os backups.",
    l_usplit:"Uma página por tipo", d_usplit:"Páginas extra para Core, apps, HACS e o resto, além do total.",
    f_entity:"Entidade", f_entities:"Entidades (várias se somam)", f_label:"Nome",
    f_aggregate:"Cálculo", agg_sum:"Total", agg_mean:"Média", agg_max:"Valor máximo",
    agg_delta:"Contador, diferença",
    f_unit:"Unidade", f_tostate:"Conta quando muda para", f_scale:"Multiplicar por",
    f_decimals:"Casas decimais", f_footnote:"Letras miúdas", f_more:"Mais opções",
    btn_remove:"Remover", item_new:"Nova entrada",
    sec_ai:"Textos de IA", d_ai:"Uma frase curta para cada número. Só os totais são enviados, nunca o seu histórico.",
    l_ai:"Escrito por", opt_ai_auto:"Automático", opt_ai_task:"IA do Home Assistant",
    opt_ai_anthropic:"Claude, chave de API própria", opt_ai_off:"Ninguém, só nomes",
    l_aientity:"Entidade de IA", d_aientity:"Configurada no Home Assistant em Configurações, Sistema, Geral.",
    opt_aientity_default:"Padrão",
    l_apikey:"Chave de API da Anthropic", d_apikey:"Só é necessária para o Claude.", ph_apikey:"sk-ant-",
    l_tone:"Tom", d_tone:"Com suas próprias palavras.",
    sec_schedule:"Agendamento",
    l_auto:"Criar automaticamente", d_auto:"Logo depois que um mês ou ano termina.",
    opt_off:"Desligado", opt_a_month:"Todo mês", opt_a_year:"Todo ano", opt_both:"Todo mês e todo ano",
    l_notify:"Notificação push", d_notify:"Uma vez por ano com o ano até agora. Tocar nela abre o wrapped.",
    l_nwhen:"Dia e hora", l_ntargets:"Enviar para", d_ntargets:"Um ou mais serviços de notificação, geralmente o seu celular.",
    ph_ntargets:"notify.mobile_app_", l_ntext:"Texto próprio", d_ntext:"{year} e {house} são preenchidos.",
    btn_ntest:"Enviar teste", st_nsent:"Teste enviado", st_nfail:"O teste falhou", st_nnotarget:"Escolha primeiro para onde enviar.",
    sec_advanced:"Avançado", l_tz:"Diferença de fuso horário", d_tz:"Quando começam os dias, meses e anos.",
    dash_hint:"Para um painel, mostre {url} em um cartão de página web. Ele sempre tem o mais recente.",
    auto_stdin:"Seu próprio horário: uma automação pode chamar {action} com addon: {slug} e input: generate (ou monthly, yearly, this_month).",
    auto_next:"Próxima criação automática:", auto_nextpush:"Próxima notificação:", auto_last:"Última criação:",
    auto_ok:"concluída", auto_failed:"falhou", auto_retry:"Nova tentativa. Último erro:",
    st_saved:"Salvo", st_savefail:"Não foi possível salvar", st_working:"Em andamento", st_generating:"Criando",
    st_done:"Concluído", st_failed:"Falhou, veja o log", st_error:"Erro",
    pick_none:"Nada encontrado. Digite o ID completo da entidade.", pick_loading:"Carregando entidades",
  },
};

let LANG = "en";
const t = key => (I18N[LANG] && I18N[LANG][key]) || I18N.en[key] || key;

// (Re)apply the current language to every tagged node, static or added later.
function applyLang(lang){
  LANG = (I18N[lang] ? lang : "en");
  document.documentElement.lang = LANG;
  document.querySelectorAll("[data-i18n]").forEach(n => {
    n.textContent = t(n.getAttribute("data-i18n"));
  });
  document.querySelectorAll("[data-i18n-ph]").forEach(n => {
    n.setAttribute("placeholder", t(n.getAttribute("data-i18n-ph")));
  });
  document.querySelectorAll(".item").forEach(updateHead);
  fillNotifyTexts();
  renderNotes();
}

// The Look setting also drives this page: dark/light pin it, auto follows
// the system.
function applyTheme(theme){
  if(theme === "dark" || theme === "light")
    document.documentElement.setAttribute("data-theme", theme);
  else
    document.documentElement.removeAttribute("data-theme");
}

function el(tag, attrs={}, ...kids){
  const e=document.createElement(tag);
  for(const k in attrs){ if(k==="value") e.value=attrs[k]; else e.setAttribute(k,attrs[k]); }
  kids.forEach(c=>e.append(c)); return e;
}
function chev(){
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("class", "chev");
  const u = document.createElementNS("http://www.w3.org/2000/svg", "use");
  u.setAttribute("href", "#chev"); s.append(u); return s;
}

// Entity lists, loaded once and shared by every picker.
let STAT_LIST = [];
let ENT_LIST = [];
let NOTIFY_LIST = [];

// Entity picker that works in every WebView (the native datalist does not in
// the HA companion app). "notify" collects several, comma separated.
function comboField(key, i18nKey, val, src) {
  const d = el("div");
  if (i18nKey) d.append(el("label", {class: "lbl", "data-i18n": i18nKey}, t(i18nKey)));
  const cw = el("div", {class: "combo"});
  const inp = el("input", {class: "f", "data-k": key, value: val||"", autocomplete: "off",
                           autocapitalize: "off", spellcheck: "false"});
  const dl = el("div", {class: "combo-list"});
  let hiIdx = -1;
  const multi = src === "notify";
  function choose(id) {
    if (multi) {
      const parts = inp.value.split(",").map(x => x.trim());
      parts.pop();  // the half-typed query
      inp.value = [...parts.filter(Boolean), id].join(", ") + ", ";
    } else inp.value = id;
    inp.dispatchEvent(new Event("input", {bubbles: true}));
    cw.classList.remove("open");
  }
  function populate(q) {
    const all = src === "stats" ? STAT_LIST : src === "notify" ? NOTIFY_LIST : ENT_LIST;
    const ql = ((multi ? (q||"").split(",").pop() : q)||"").trim().toLowerCase();
    const hits = ql
      ? all.filter(e => e.entity_id.toLowerCase().includes(ql) || (e.name||"").toLowerCase().includes(ql))
      : all;
    dl.innerHTML = "";
    hiIdx = -1;
    hits.slice(0, 120).forEach(e => {
      const it = el("div", {class: "combo-item", "data-eid": e.entity_id});
      it.textContent = e.entity_id;
      if (e.name && e.name !== e.entity_id) {
        const sub = el("div", {class: "combo-sub"});
        sub.textContent = e.name;
        it.append(sub);
      }
      // mousedown, not click: fires before the blur, and WebViews synthesize
      // it from a tap
      it.addEventListener("mousedown", ev => { ev.preventDefault(); choose(e.entity_id); });
      dl.append(it);
    });
    if (!hits.length) {
      const empty = el("div", {class: "combo-empty"});
      empty.textContent = all.length ? t("pick_none") : t("pick_loading");
      dl.append(empty);
    }
    cw.classList.add("open");
  }
  inp.addEventListener("focus",  () => populate(inp.value));
  inp.addEventListener("input",  ev => { if (ev.isTrusted) populate(inp.value); });
  inp.addEventListener("blur",   () => setTimeout(() => cw.classList.remove("open"), 250));
  inp.addEventListener("keydown", ev => {
    const items = [...dl.querySelectorAll(".combo-item")];
    if (!items.length) return;
    if (ev.key === "ArrowDown")  { ev.preventDefault(); hiIdx = Math.min(hiIdx+1, items.length-1); }
    else if (ev.key === "ArrowUp") { ev.preventDefault(); hiIdx = Math.max(hiIdx-1, -1); }
    else if (ev.key === "Enter" && hiIdx >= 0) { ev.preventDefault(); choose(items[hiIdx].dataset.eid); return; }
    else if (ev.key === "Escape") { cw.classList.remove("open"); return; }
    items.forEach((it, i) => it.classList.toggle("hi", i === hiIdx));
    if (hiIdx >= 0) items[hiIdx].scrollIntoView({block:"nearest"});
  });
  cw.append(inp, dl);
  d.append(cw);
  return d;
}

// ---- totals and events: one collapsible entry each
function box(key, i18nKey, val, opts={}){
  const d = el("div", opts.wide ? {class: "wide"} : {});
  d.append(el("label", {class: "lbl", "data-i18n": i18nKey}, t(i18nKey)));
  if (opts.select) {
    const s = el("select", {class: "f", "data-k": key});
    opts.select.forEach(([v, k]) => {
      const o = el("option", {value: v, "data-i18n": k}, t(k));
      if (v === val) o.selected = true;
      s.append(o);
    });
    d.append(s);
  } else {
    const a = {class: "f", "data-k": key, value: val ?? ""};
    if (opts.type) a.type = opts.type;
    if (opts.inputmode) a.inputmode = opts.inputmode;
    d.append(el("input", a));
  }
  return d;
}
const AGG = [["sum","agg_sum"],["mean","agg_mean"],["max","agg_max"],["delta","agg_delta"]];

function makeItem(kind, d, open){
  const item = el("div", {class: "item" + (open ? " open" : ""), "data-kind": kind});
  const head = el("button", {class: "item-head", type: "button", "aria-expanded": String(!!open)});
  const txt = el("div", {class: "item-text"});
  txt.append(el("div", {class: "item-title"}), el("div", {class: "item-sub"}));
  head.append(txt, chev());
  head.onclick = () => {
    const o = item.classList.toggle("open");
    head.setAttribute("aria-expanded", String(o));
  };
  const body = el("div", {class: "item-body"});
  const fields = el("div", {class: "fields"});
  const more = el("div", {class: "fields"});
  if (kind === "stat") {
    fields.append(
      Object.assign(comboField("entity_id", "f_entity", d.entity_id || "", "stats"), {className: "wide"}),
      box("label", "f_label", d.label || ""),
      box("aggregate", "f_aggregate", d.aggregate || "sum", {select: AGG}),
      box("unit", "f_unit", d.unit || ""),
    );
  } else {
    const eid = Array.isArray(d.entity_id) ? d.entity_id.join(", ") : (d.entity_id || "");
    fields.append(
      Object.assign(comboField("entity_id", "f_entities", eid, "entities"), {className: "wide"}),
      box("label", "f_label", d.label || ""),
      box("to_state", "f_tostate", d.to_state || "on"),
      box("unit", "f_unit", d.unit || ""),
    );
  }
  more.append(
    box("scale", "f_scale", d.scale ?? "", {inputmode: "decimal"}),
    box("decimals", "f_decimals", d.decimals ?? "", {type: "number", inputmode: "numeric"}),
    box("footnote", "f_footnote", d.footnote || "", {wide: true}),
  );
  const det = el("details", {class: "more"});
  det.append(el("summary", {"data-i18n": "f_more"}, t("f_more")), more);
  if (d.scale != null || d.decimals != null || d.footnote) det.open = true;
  const foot = el("div", {class: "item-foot"});
  const rm = el("button", {class: "btn danger", type: "button", "data-i18n": "btn_remove"}, t("btn_remove"));
  rm.onclick = () => { item.remove(); markDirty(); };
  foot.append(rm);
  body.append(fields, det, foot);
  item.append(head, body);
  item.addEventListener("input", () => updateHead(item));
  item.addEventListener("change", () => updateHead(item));
  updateHead(item);
  return item;
}
function updateHead(item){
  const v = k => { const f = item.querySelector(`.f[data-k="${k}"]`); return f ? f.value.trim() : ""; };
  const label = v("label"), eid = v("entity_id").replace(/,\s*$/, "");
  item.querySelector(".item-title").textContent = label || eid || t("item_new");
  item.querySelector(".item-sub").textContent = label ? eid : "";
}
function addStat(s, open){ $("statistics").append(makeItem("stat", s || {}, open)); if (open) markDirty(); }
function addCount(c, open){ $("counts").append(makeItem("count", c || {}, open)); if (open) markDirty(); }

function readRows(containerId){
  return [...$(containerId).children].map(row=>{
    const o={};
    row.querySelectorAll(".f").forEach(f=>{
      let v=f.value.trim(); const k=f.dataset.k;
      if(v==="") return;
      if(k==="scale") v=parseFloat(String(v).replace(",", "."));
      else if(k==="decimals") v=parseInt(v,10);
      if(typeof v==="number" && !Number.isFinite(v)) return;
      o[k]=v;
    });
    return o;
  }).filter(o=>o.entity_id);
}

function collect(){
  const cfg={
    house_name:$("house_name").value, period:$("period").value,
    language:$("language").value, number_format:$("number_format").value,
    theme:$("theme").value, tz_offset:$("tz_offset").value,
    tone:$("tone").value, anthropic_api_key:$("anthropic_api_key").value,
    ai_provider:$("ai_provider").value, ai_task_entity:$("ai_task_entity").value,
    ...collectNotify(),
    auto_generate:$("auto_generate").value,
    statistics:readRows("statistics"), counts:readRows("counts"),
    updates:{...UPD_EXTRA, enabled:$("updates_enabled").checked, split:$("updates_split").checked},
  };
  const y=$("year").value.trim(), m=$("month").value.trim();
  if(y) cfg.year=parseInt(y,10);
  if(m && cfg.period==="monthly") cfg.month=parseInt(m,10);
  cfg.counts.forEach(c=>{
    if(typeof c.entity_id==="string" && c.entity_id.includes(",")){
      const l=c.entity_id.split(",").map(x=>x.trim()).filter(Boolean);
      c.entity_id = l.length===1 ? l[0] : l;
    }
  });
  return cfg;
}

// ---- unsaved changes: the Save button shows up, like in HA's editors
let READY = false;
function markDirty(){ if (READY) $("savebtn").classList.add("show"); }
async function saveConfig(){
  const r=await fetch("api/config",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify(collect())});
  $("status").textContent = r.ok ? t("st_saved") : t("st_savefail");
  if (r.ok) $("savebtn").classList.remove("show");
  setTimeout(loadStatus, 1500);  // the scheduler re-checks on save
  return r.ok;
}

// ---- status of the latest run
let STATUS = null, HAS_RESULT = false;
function fmtWhen(iso){
  try{ return new Date(iso).toLocaleString(LANG,{dateStyle:"medium",timeStyle:"short"}); }
  catch(e){ return iso; }
}
function renderStatus(){
  const st = STATUS, lines = [];
  if(st){
    if(st.last && st.last.at)
      lines.push(t("auto_last")+" "+fmtWhen(st.last.at)+" ("
        +(st.last.period ? st.last.period+", " : "")
        +(st.last.ok ? t("auto_ok") : t("auto_failed"))+")");
    if(st.next_run) lines.push(t("auto_next")+" "+fmtWhen(st.next_run));
    if(st.next_push) lines.push(t("auto_nextpush")+" "+fmtWhen(st.next_push));
    const fails = Object.values(st.failing||{});
    if(fails.length && fails[0].error) lines.push(t("auto_retry")+" "+fails[0].error);
    if(st.push_error) lines.push(t("auto_retry")+" "+st.push_error);
  }
  const p = $("latest_text"); p.textContent = "";
  if(!lines.length && !HAS_RESULT) lines.push(t("latest_none"));
  lines.forEach((l, i) => { if (i) p.append(el("br")); p.append(l); });
  renderNotes();
}
function renderNotes(){
  $("dash_hint").textContent = t("dash_hint").replace("{url}", "/local/ha-wrapped/latest.html");
  $("auto_hint").textContent = t("auto_stdin").replace("{action}", "hassio.addon_stdin")
    .replace("{slug}", (STATUS && STATUS.slug) || "<slug>");
}
async function loadStatus(){
  try{ STATUS = await fetch("api/status",{cache:"no-store"}).then(r=>r.json()); }
  catch(e){ STATUS = null; }
  renderStatus();
}

function showLinks(){ HAS_RESULT = true; $("lnk_view").hidden = false; $("lnk_dl").hidden = false; renderStatus(); }

// Open / download. Ingress URLs only work as requests from inside the HA
// frame (a new tab gets 401), so fetch the file and show it in an iframe here.
async function openWrapped(){
  $("status").textContent = t("st_working");
  try{
    const r = await fetch("view", {cache:"no-store"});
    if(!r.ok) throw new Error("HTTP "+r.status);
    $("viewer-frame").srcdoc = await r.text();
    $("viewer").classList.add("open");
    $("status").textContent = "";
  }catch(e){ $("status").textContent = t("st_error"); }
}
function closeWrapped(){
  $("viewer").classList.remove("open");
  $("viewer-frame").srcdoc = "";  // unload it so it stops animating
}
async function downloadWrapped(){
  try{
    const r = await fetch("download", {cache:"no-store"});
    if(!r.ok) throw new Error("HTTP "+r.status);
    const a = el("a", {href: URL.createObjectURL(await r.blob()), download: "ha_wrapped.html"});
    document.body.append(a); a.click(); a.remove();
  }catch(e){ $("status").textContent = t("st_error"); }
}

async function generate(){
  await saveConfig();
  const btn=$("genbtn"); btn.disabled=true; btn.textContent=t("st_generating");
  $("status").textContent=t("st_working"); $("log").hidden=false; $("log").textContent="";
  try{
    const r=await fetch("api/generate",{method:"POST"});
    const j=await r.json();
    $("log").textContent=(j.log||[]).join("\n")+(j.error?("\n[FAIL] "+j.error):"");
    if(j.ok){ $("status").textContent=t("st_done"); showLinks(); }
    else $("status").textContent=t("st_failed");
  }catch(e){ $("status").textContent=t("st_error"); $("log").textContent=String(e); }
  btn.disabled=false; btn.textContent=t("btn_generate");
  loadStatus();
}

// A wrapped from an earlier session is still on disk: offer Open/Download.
async function checkExisting(){
  try{
    const r=await fetch("view",{method:"HEAD"});
    if(r.ok) showLinks();
  }catch(e){ /* nothing generated yet */ }
}

// ---- AI texts
function setAiEntities(list, keep){
  const sel = $("ai_task_entity");
  const ids = list.map(e => e.entity_id);
  if (keep && !ids.includes(keep)) ids.push(keep);
  [...sel.options].slice(1).forEach(o => o.remove());
  ids.forEach(id => {
    const ent = list.find(e => e.entity_id === id);
    const label = ent && ent.name && ent.name !== id ? ent.name : id;
    sel.append(el("option", {value: id}, label));
  });
  sel.value = keep || "";
}
function syncAi(){
  const p = $("ai_provider").value;
  $("ai_task_wrap").hidden = !(p === "auto" || p === "ai_task");
  $("apikey_wrap").hidden  = !(p === "auto" || p === "anthropic");
}
// Empty year/month means "the latest": show that value as the placeholder.
function syncPeriod(){
  const monthly = $("period").value === "monthly";
  $("month").hidden = !monthly;
  const now = new Date(), last = new Date(now.getFullYear(), now.getMonth() - 1, 1);
  $("year").placeholder = String(monthly ? last.getFullYear() : now.getFullYear());
  $("month").placeholder = String(last.getMonth() + 1);
}

// ---- push notification
function fillNotifyTexts(){
  const sel = $("notify_month"); if(!sel) return;
  const keep = sel.value || "12";
  sel.innerHTML = "";
  const f = new Intl.DateTimeFormat(LANG, {month: "long"});
  for(let m = 1; m <= 12; m++)
    sel.append(el("option", {value: String(m)}, f.format(new Date(2000, m - 1, 15))));
  sel.value = keep;
  const NT = NOTIFY_DEFAULTS[LANG] || NOTIFY_DEFAULTS.en;
  $("notify_title").placeholder = NT[0]; $("notify_message").placeholder = NT[1];
}
const NOTIFY_DEFAULTS = {
  en:["Your {year} at home is ready","{house} Wrapped {year}: tap to see what your home got up to."],
  de:["Dein {year} zu Hause ist da","{house} Wrapped {year}: Tippen und sehen, was dein Zuhause so getrieben hat."],
  fr:["Ton année {year} à la maison est prête","{house} Wrapped {year} : touche pour voir ce que ta maison a fabriqué."],
  es:["Tu {year} en casa ya está aquí","{house} Wrapped {year}: toca para ver lo que ha hecho tu casa."],
  it:["Il tuo {year} a casa è pronto","{house} Wrapped {year}: tocca per vedere cosa ha combinato la tua casa."],
  nl:["Jouw {year} thuis staat klaar","{house} Wrapped {year}: tik om te zien wat je huis heeft uitgespookt."],
  pt:["Seu {year} em casa está pronto","{house} Wrapped {year}: toque para ver o que sua casa aprontou."],
};
// updates: keep any keys the UI does not show (label, ledger, ...)
let UPD_EXTRA = {};
const truthy = v => v === true || ["true","1","yes","on"].includes(String(v).toLowerCase());
function initUpdates(cfg){
  let u = cfg.updates;
  if (typeof u !== "object" || u === null) u = {enabled: truthy(u)};
  UPD_EXTRA = {...u};
  $("updates_enabled").checked = ("enabled" in u) ? truthy(u.enabled) : true;
  $("updates_split").checked = truthy(u.split);
  syncUpdates();
}
function syncUpdates(){ $("usplit_row").hidden = !$("updates_enabled").checked; }
function collectNotify(){
  const tf = document.querySelector('#ntargets_wrap .f');
  const targets = (tf ? tf.value : "").split(",").map(x => x.trim()).filter(Boolean);
  const day = parseInt($("notify_day").value, 10);
  return {
    notify_enabled: $("notify_enabled").checked,
    notify_day: Number.isFinite(day) ? Math.min(31, Math.max(1, day)) : 1,
    notify_month: parseInt($("notify_month").value, 10) || 12,
    notify_time: $("notify_time").value || "18:00",
    notify_targets: targets,
    notify_title: $("notify_title").value.trim(),
    notify_message: $("notify_message").value.trim(),
  };
}
function syncNotify(){
  const on = $("notify_enabled").checked;
  $("notify_more").hidden = !on;
  $("notify_actions").hidden = !on;
}
function initNotify(cfg){
  const on = cfg.notify_enabled === true || String(cfg.notify_enabled).toLowerCase() === "true";
  $("notify_enabled").checked = on;
  $("notify_day").value = cfg.notify_day || 1;
  fillNotifyTexts();
  $("notify_month").value = String(cfg.notify_month || 12);
  $("notify_time").value = cfg.notify_time || "18:00";
  $("notify_title").value = cfg.notify_title || "";
  $("notify_message").value = cfg.notify_message || "";
  if (cfg.notify_title || cfg.notify_message) document.querySelector("#notify_more details").open = true;
  const tg = Array.isArray(cfg.notify_targets) ? cfg.notify_targets.join(", ")
           : (cfg.notify_targets || "");
  const w = $("ntargets_wrap"); w.innerHTML = "";
  const f = comboField("notify_targets", null, tg, "notify");
  f.querySelector("input").setAttribute("data-i18n-ph", "ph_ntargets");
  f.querySelector("input").placeholder = t("ph_ntargets");
  w.append(f);
  syncNotify();
}
async function testNotify(){
  const btn = $("ntestbtn"); btn.disabled = true;
  $("nstatus").textContent = t("st_working");
  try{
    const r = await fetch("api/notify_test", {method:"POST",
      headers:{"content-type":"application/json"},
      body: JSON.stringify({...collectNotify(), language:$("language").value,
                            house_name:$("house_name").value, tz_offset:$("tz_offset").value})});
    const j = await r.json();
    const bad = (j.results||[]).filter(x => !x.ok);
    $("nstatus").textContent = !(j.results||[]).length ? t("st_nnotarget")
      : (j.ok ? t("st_nsent") : t("st_nfail"))
        + (bad.length ? ": " + bad.map(x => x.target + " " + (x.error||"")).join("; ") : "");
  }catch(e){ $("nstatus").textContent = t("st_error") + ": " + e; }
  btn.disabled = false;
}

async function loadEntities(){
  try{
    const [stats,ents,nsvc]=await Promise.all([
      fetch("api/statistics").then(r=>r.json()),
      fetch("api/entities").then(r=>r.json()),
      fetch("api/notify_services").then(r=>r.json()).catch(()=>[]),
    ]);
    if(Array.isArray(nsvc)) NOTIFY_LIST = nsvc;
    if(Array.isArray(stats)) STAT_LIST = stats;
    if(Array.isArray(ents))  ENT_LIST  = ents;
    setAiEntities(ENT_LIST.filter(e => e.domain === "ai_task"), $("ai_task_entity").value);
  }catch(e){ /* pickers are a nicety, typing still works */ }
}

// Deep link: HA's app panel at /app/<slug>/wrapped (where the push points)
// hands its route tail to this page once we subscribe; "/wrapped" opens the
// result instead of the settings.
let deepLinked = false;
window.addEventListener("message", ev => {
  const d = ev.data || {};
  if (ev.source !== window.parent || d.type !== "home-assistant/properties") return;
  const path = (d.route && d.route.path) || "";
  if (!deepLinked && /^\/(wrapped|view)\b/.test(path)) { deepLinked = true; openWrapped(); }
});
try { window.parent.postMessage({type: "home-assistant/subscribe-properties"}, "*"); } catch(e) {}

async function init(){
  const cfg=await fetch("api/config").then(r=>r.json());
  const NF_LEGACY={en:"comma_dot",de:"dot_comma"};
  if(cfg.number_format in NF_LEGACY) cfg.number_format=NF_LEGACY[cfg.number_format];
  if(cfg.ai_task_entity) setAiEntities([], cfg.ai_task_entity);
  ["house_name","period","language","number_format","theme","tz_offset","tone","anthropic_api_key","auto_generate","ai_provider","ai_task_entity"]
    .forEach(k=>{ if(cfg[k]!=null) $(k).value=cfg[k]; });
  // only real numbers: a legacy config could carry "None"/"auto" strings
  if(Number.isFinite(+cfg.year) && String(cfg.year).trim()!=="") $("year").value=cfg.year;
  if(Number.isFinite(+cfg.month) && String(cfg.month).trim()!=="") $("month").value=cfg.month;
  initNotify(cfg);
  initUpdates(cfg);
  syncAi(); syncPeriod();
  $("ai_provider").addEventListener("change", syncAi);
  $("period").addEventListener("change", syncPeriod);
  $("notify_enabled").addEventListener("change", syncNotify);
  $("updates_enabled").addEventListener("change", syncUpdates);
  $("language").addEventListener("change", e => { applyLang(e.target.value); renderStatus(); });
  $("theme").addEventListener("change", e => applyTheme(e.target.value));
  applyTheme($("theme").value || "auto");
  (cfg.statistics||[]).forEach(s => addStat(s, false));
  (cfg.counts||[]).forEach(c => addCount(c, false));
  if(!(cfg.statistics||[]).length && !(cfg.counts||[]).length){ addStat({}, true); addCount({}, true); }
  applyLang($("language").value || "en");
  const page = document.querySelector(".page");
  page.addEventListener("input", ev => { if (!ev.target.closest("#latest")) markDirty(); });
  page.addEventListener("change", ev => { if (!ev.target.closest("#latest")) markDirty(); });
  READY = true;
  renderStatus();
  loadEntities();
  checkExisting();
  loadStatus();
}
init();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=PORT)
