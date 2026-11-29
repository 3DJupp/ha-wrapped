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


async def scheduler(app: web.Application) -> None:
    """Check every few minutes (or right after a config save) whether the
    latest completed period still needs to be auto-generated."""
    await asyncio.sleep(15)  # let the server settle before the first run
    loop = asyncio.get_running_loop()
    wake: asyncio.Event = app["wake"]
    while True:
        wake.clear()
        for job in (run_auto_due, run_notify_due, repush_sensor):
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
  /* Home Assistant-flavoured palette: HA blue primary, HA's light/dark
     surfaces, so the add-on UI sits naturally inside the sidebar. */
  /* Light is the default; dark applies either when the system asks for it
     (auto, no explicit data-theme) or when the Theme dropdown is set to dark.
     The dropdown writes data-theme on <html> so the whole config UI flips
     live, matching what the generated page will use. */
  :root {
    color-scheme: light;
    --primary: #03a9f4;
    --bg: #f5f7fa;
    --card: #ffffff;
    --field: #ffffff;
    --text: #212121;
    --muted: #5b6470;
    --border: #d4d9e0;
    --row: #eef1f5;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --bg: #111417;
      --card: #1c1f24;
      --field: #22262d;
      --text: #e1e3e6;
      --muted: #9aa3ad;
      --border: #3a3f47;
      --row: #262a31;
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #111417;
    --card: #1c1f24;
    --field: #22262d;
    --text: #e1e3e6;
    --muted: #9aa3ad;
    --border: #3a3f47;
    --row: #262a31;
  }
  :root[data-theme="light"] {
    color-scheme: light;
    --bg: #f5f7fa;
    --card: #ffffff;
    --field: #ffffff;
    --text: #212121;
    --muted: #5b6470;
    --border: #d4d9e0;
    --row: #eef1f5;
  }
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         margin: 0; padding: 1.5rem 2rem; max-width: 1240px; margin-inline: auto;
         line-height: 1.45; background: var(--bg); color: var(--text); }
  h1 { font-size: 1.5rem; margin: 0 0 .25rem; }
  h2 { font-size: 1.1rem; margin: 1.75rem 0 .5rem; }
  p.sub { color: var(--muted); margin: 0 0 1rem; }
  fieldset { border: 1px solid var(--border); background: var(--card);
             border-radius: 12px; padding: 1rem; margin: 0 0 1rem; }
  label { display: block; font-size: .8rem; color: var(--muted); margin-bottom: .15rem; }
  input, select, textarea { width: 100%; padding: .5rem .6rem; border-radius: 8px;
    border: 1px solid var(--border); background: var(--field);
    color: var(--text); font: inherit; }
  select option { background: var(--field); color: var(--text); }
  input:focus, select:focus, textarea:focus {
    outline: none; border-color: var(--primary);
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 30%, transparent); }
  .grid { display: grid; gap: .75rem; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
  /* each cell stacks label over input; the label takes the slack so the
     inputs line up along the bottom even when a long (e.g. French) label
     wraps to two lines instead of shoving its field out of the row */
  .grid > div { display: flex; flex-direction: column; }
  .grid > div > label { flex: 1; }
  .row { display: grid; gap: .6rem; align-items: end;
         grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)) 2.5rem;
         padding: .7rem; border-radius: 10px;
         background: var(--row); margin-bottom: .5rem; }
  .row .del { height: 2.3rem; align-self: end; border: none; cursor: pointer;
    border-radius: 8px; background: #d9534f22; color: #d9534f; font-size: 1.1rem; }
  button { cursor: pointer; font: inherit; }
  .btn { padding: .6rem 1.1rem; border-radius: 10px; border: none;
         background: var(--primary); color: #fff; font-weight: 600; }
  .btn.secondary { background: transparent; color: var(--text);
    border: 1px solid var(--border); }
  .add { margin-top: .25rem; padding: .4rem .8rem; border-radius: 8px;
    border: 1px solid var(--border); background: transparent; color: var(--text); }
  .bar { display: flex; gap: .75rem; flex-wrap: wrap; align-items: center;
         position: sticky; bottom: 0; padding: 1rem 0;
         background: linear-gradient(transparent, var(--bg) 40%); }
  #log { white-space: pre-wrap; font-family: ui-monospace, monospace;
    font-size: .8rem; background: var(--row);
    border-radius: 10px; padding: .75rem; margin-top: .75rem; display: none;
    max-height: 320px; overflow: auto; }
  .links { margin-top: .75rem; display: none; gap: .75rem; flex-wrap: wrap; }
  .muted { color: var(--muted); font-size: .8rem; }

  /* phones: give the fields room to breathe instead of cramming five
     columns into a 360px screen. Two columns, a bit more padding, and the
     remove button drops to its own full-width line so it can't be mistaken
     for one of the fields. */
  @media (max-width: 600px) {
    body { padding: 1.25rem 1rem; }
    fieldset { padding: 1rem .85rem; }
    .grid { grid-template-columns: 1fr 1fr; gap: .9rem 1rem; }
    .row { grid-template-columns: 1fr 1fr; gap: .7rem .9rem; padding: .9rem; }
    .row .del { grid-column: 1 / -1; width: 100%; height: 2.1rem; }
    .bar { gap: .5rem; }
    .bar .btn { flex: 1 1 auto; }
  }
  @media (max-width: 380px) {
    .grid, .row { grid-template-columns: 1fr; }
  }

  /* custom entity combobox — replaces native datalist (unreliable in HA app) */
  .combo { position: relative; }
  .combo-list {
    position: absolute; left: 0; top: 100%; z-index: 600;
    /* entity_id is always the first (left) field, so a list wider than its
       narrow mobile cell can spill to the right and stay readable without
       running off-screen */
    min-width: 240px; max-width: min(92vw, 420px); width: max-content;
    background: var(--card); border: 1px solid var(--primary);
    border-top: none; border-radius: 0 0 8px 8px;
    max-height: 220px; overflow-y: auto; display: none;
    box-shadow: 0 6px 18px rgba(0,0,0,.22);
  }
  .combo.open .combo-list { display: block; }
  .combo-item {
    padding: .38rem .6rem; cursor: pointer; font-size: .8rem;
    line-height: 1.25; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    border-bottom: 1px solid var(--border);
  }
  .combo-item:last-child { border-bottom: none; }
  .combo-item:hover, .combo-item.hi { background: color-mix(in srgb, var(--primary) 18%, transparent); }
  .combo-sub { color: var(--muted); font-size: .72rem;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .combo-empty { padding: .38rem .6rem; font-size: .8rem; color: var(--muted); }

  /* full-screen viewer: the generated wrapped is shown right here in the
     add-on panel (in an isolated iframe) instead of a new browser tab --
     Home Assistant rejects Ingress URLs opened as a top-level new tab. */
  .viewer { position: fixed; inset: 0; z-index: 1000; background: var(--bg);
    display: none; flex-direction: column; }
  .viewer.open { display: flex; }
  .viewer-bar { flex: 0 0 auto; padding: .5rem .75rem;
    border-bottom: 1px solid var(--border); background: var(--card); }
  .viewer iframe { flex: 1 1 auto; width: 100%; border: 0; }
</style>
</head>
<body>
  <h1 data-i18n="title">HA Wrapped</h1>
  <p class="sub" data-i18n="subtitle">Your home's year (or month) in review,
     configured right here and served inside Home Assistant.</p>

  <fieldset>
    <h2 style="margin-top:0" data-i18n="sec_general">General</h2>
    <div class="grid">
      <div><label data-i18n="l_house">House name</label><input id="house_name"></div>
      <div><label data-i18n="l_period">Period</label>
        <select id="period"><option value="yearly" data-i18n="opt_yearly">yearly</option>
          <option value="monthly" data-i18n="opt_monthly">monthly</option></select></div>
      <div><label data-i18n="l_year">Year (optional)</label><input id="year" type="number" data-i18n-ph="ph_auto" placeholder="auto"></div>
      <div><label data-i18n="l_month">Month (monthly only)</label><input id="month" type="number" min="1" max="12" data-i18n-ph="ph_auto" placeholder="auto"></div>
      <div><label data-i18n="l_language">Language</label>
        <select id="language">
          <option value="en">English</option>
          <option value="de">Deutsch</option>
          <option value="fr">Français</option>
          <option value="es">Español</option>
          <option value="it">Italiano</option>
          <option value="nl">Nederlands</option>
          <option value="pt">Português</option>
        </select></div>
      <div><label data-i18n="l_numfmt">Number format</label>
        <select id="number_format">
          <option value="comma_dot">1,234.5</option>
          <option value="dot_comma">1.234,5</option>
          <option value="space_comma">1 234,5</option>
          <option value="plain_dot">1234.5</option>
          <option value="plain_comma">1234,5</option>
        </select></div>
      <div><label data-i18n="l_theme">Theme</label>
        <select id="theme"><option value="auto" data-i18n="opt_auto">auto</option>
          <option value="dark" data-i18n="opt_dark">dark</option>
          <option value="light" data-i18n="opt_light">light</option></select></div>
      <div><label data-i18n="l_tz">Timezone offset</label><input id="tz_offset" placeholder="+01:00"></div>
      <div><label data-i18n="l_auto">Auto-generate</label>
        <select id="auto_generate">
          <option value="off" data-i18n="opt_off">off</option>
          <option value="monthly" data-i18n="opt_monthly">monthly</option>
          <option value="yearly" data-i18n="opt_yearly">yearly</option>
          <option value="both" data-i18n="opt_both">monthly + yearly</option>
        </select></div>
    </div>
    <div style="margin-top:.75rem"><label data-i18n="l_tone">Tone (AI copy personality)</label><input id="tone"></div>
    <div class="grid" style="margin-top:.75rem">
      <div><label data-i18n="l_ai">Witty AI copy</label>
        <select id="ai_provider">
          <option value="auto" data-i18n="opt_ai_auto">automatic</option>
          <option value="ai_task" data-i18n="opt_ai_task">Home Assistant AI Task</option>
          <option value="anthropic" data-i18n="opt_ai_anthropic">Claude API (own key)</option>
          <option value="off" data-i18n="opt_ai_off">off (plain labels)</option>
        </select></div>
      <div id="ai_task_wrap"><label data-i18n="l_aientity">AI Task entity</label>
        <select id="ai_task_entity"><option value="" data-i18n="opt_aientity_default">default from HA settings</option></select></div>
    </div>
    <p class="muted" data-i18n="help_ai">AI Task uses the AI you already set up in Home Assistant (OpenAI, Gemini, Ollama ...), no extra key. Only the totals are sent, never your history.</p>
    <div id="apikey_wrap" style="margin-top:.75rem"><label data-i18n="l_apikey">Anthropic API key (only for the Claude API)</label>
      <input id="anthropic_api_key" type="password" data-i18n-ph="ph_apikey" placeholder="sk-ant-..."></div>
  </fieldset>

  <fieldset>
    <h2 style="margin-top:0" data-i18n="sec_notify">Push notification</h2>
    <p class="muted" data-i18n="help_notify">Once a year on the day you pick, HA Wrapped renders the year so far and sends a push. Tapping it opens the wrapped.</p>
    <div class="grid">
      <div><label data-i18n="l_notify">Send</label>
        <select id="notify_enabled"><option value="off" data-i18n="opt_off">off</option>
          <option value="on" data-i18n="opt_on">on</option></select></div>
      <div><label data-i18n="l_nday">Day</label><input id="notify_day" type="number" min="1" max="31" placeholder="1"></div>
      <div><label data-i18n="l_nmonth">Month</label><select id="notify_month"></select></div>
      <div><label data-i18n="l_ntime">Time</label><input id="notify_time" type="time" placeholder="18:00"></div>
    </div>
    <div id="ntargets_wrap" style="margin-top:.75rem"></div>
    <div class="grid" style="margin-top:.75rem">
      <div><label data-i18n="l_ntitle">Title (optional)</label><input id="notify_title"></div>
      <div><label data-i18n="l_nmsg">Message (optional)</label><input id="notify_message"></div>
    </div>
    <div class="bar" style="margin-top:.75rem">
      <button class="btn secondary" onclick="testNotify()" id="ntestbtn" data-i18n="btn_ntest">Send test</button>
      <span id="nstatus" class="muted"></span>
    </div>
  </fieldset>

  <fieldset>
    <h2 style="margin-top:0" data-i18n="sec_statistics">Statistics</h2>
    <p class="muted" data-i18n="help_stats">Long-term statistics (energy, water,
       temperatures). The picker lists entities that actually have statistics.</p>
    <div id="statistics"></div>
    <button class="add" onclick="addStat()" data-i18n="btn_addstat">+ Add statistic</button>
  </fieldset>

  <fieldset>
    <h2 style="margin-top:0" data-i18n="sec_counts">Counts</h2>
    <p class="muted" data-i18n="help_counts">State-change counts via the history
       API (laundry loads, doorbell rings). Comma-separate several entities to
       sum them as one.</p>
    <div id="counts"></div>
    <button class="add" onclick="addCount()" data-i18n="btn_addcount">+ Add count</button>
  </fieldset>

  <div class="bar">
    <button class="btn secondary" onclick="saveConfig()" data-i18n="btn_save">Save</button>
    <button class="btn" onclick="generate()" id="genbtn" data-i18n="btn_generate">Save &amp; Generate</button>
    <span id="status" class="muted"></span>
  </div>
  <div class="links" id="links">
    <button class="btn secondary" id="lnk_view" onclick="openWrapped()" data-i18n="link_open">Open wrapped</button>
    <button class="btn secondary" id="lnk_dl" onclick="downloadWrapped()" data-i18n="link_download">Download HTML</button>
  </div>
  <p class="muted" id="dash_hint" data-i18n="dash_hint">For dashboards, embed /local/ha-wrapped/latest.html — it always shows the newest run (no browser cache).</p>
  <p class="muted" id="auto_status"></p>
  <pre id="log"></pre>

  <div id="viewer" class="viewer">
    <div class="viewer-bar">
      <button class="btn secondary" onclick="closeWrapped()" data-i18n="link_back">← Back</button>
    </div>
    <iframe id="viewer-frame" title="HA Wrapped"></iframe>
  </div>

<script>
const $ = id => document.getElementById(id);
const GEN = ["sum","mean","max","delta"];

// UI strings per language. The wrapped *output* language is a separate thing
// (it can be any language Claude handles); this only translates this config
// page so it switches the moment you pick a language above.
const I18N = {
  en: {
    title:"HA Wrapped",
    subtitle:"Your home's year (or month) in review, configured right here and served inside Home Assistant.",
    sec_general:"General", sec_statistics:"Statistics", sec_counts:"Counts",
    l_house:"House name", l_period:"Period", l_year:"Year (optional)",
    l_month:"Month (monthly only)", l_language:"Language",
    l_numfmt:"Number format", l_theme:"Theme", l_tz:"Timezone offset",
    l_tone:"Tone (AI copy personality)",
    l_apikey:"Anthropic API key (only for the Claude API)",
    opt_yearly:"yearly", opt_monthly:"monthly",
    opt_auto:"auto", opt_dark:"dark", opt_light:"light",
    ph_auto:"auto", ph_apikey:"sk-ant-...",
    help_stats:"Long-term statistics (energy, water, temperatures). The picker lists entities that actually have statistics.",
    help_counts:"State-change counts via the history API (laundry loads, doorbell rings). Comma-separate several entities to sum them as one.",
    btn_addstat:"+ Add statistic", btn_addcount:"+ Add count",
    btn_save:"Save", btn_generate:"Save & Generate",
    link_open:"Open wrapped", link_download:"Download HTML", link_back:"← Back",
    dash_hint:"For dashboards, embed /local/ha-wrapped/latest.html — it always shows the newest run (no browser cache).",
    auto_next:"Next automatic run:", auto_last:"Last run:", auto_ok:"ok", auto_failed:"failed",
    auto_retry:"Will retry, last error:",
    auto_stdin:"Own schedule? An automation can call hassio.addon_stdin with addon: {slug} and input: generate (or monthly, yearly, this_month).",
    l_auto:"Auto-generate", opt_off:"off", opt_both:"monthly + yearly",
    col_entity:"entity", col_entities:"entity(ies)", col_label:"label",
    col_aggregate:"aggregate", col_unit:"unit", col_scale:"scale",
    col_decimals:"decimals", col_footnote:"footnote", col_tostate:"to_state",
    st_saved:"Saved ✓", st_savefail:"Save failed", st_working:"Working...",
    st_generating:"Generating...", st_done:"Done ✓",
    st_failed:"Failed", st_error:"Error",
    pick_none:"No matching entities. Type the full ID.",
    pick_loading:"Loading entities…",
    l_ai:"Witty AI copy", opt_ai_auto:"automatic", opt_ai_task:"Home Assistant AI Task", opt_ai_anthropic:"Claude API (own key)", opt_ai_off:"off (plain labels)", l_aientity:"AI Task entity", opt_aientity_default:"default from HA settings", help_ai:"AI Task uses the AI you already set up in Home Assistant (OpenAI, Gemini, Ollama ...), no extra key. Only the totals are sent, never your history.",
    sec_notify:"Push notification", help_notify:"Once a year on the day you pick, HA Wrapped renders the year so far and sends a push. Tapping it opens the wrapped. A day in January announces the year that just ended. {year} and {house} work in title and message.", l_notify:"Send", opt_on:"on", l_nday:"Day", l_nmonth:"Month", l_ntime:"Time", l_ntargets:"Notify services", ph_ntargets:"notify.mobile_app_... (pick one or more)", l_ntitle:"Title (optional)", l_nmsg:"Message (optional)", btn_ntest:"Send test", st_nsent:"Test sent ✓", st_nfail:"Test failed", st_nnotarget:"Pick at least one notify service first.", auto_nextpush:"Next push:",
  },
  de: {
    title:"HA Wrapped",
    subtitle:"Das Jahr (oder der Monat) deines Zuhauses im Rückblick, direkt hier eingerichtet und in Home Assistant angezeigt.",
    sec_general:"Allgemein", sec_statistics:"Statistiken", sec_counts:"Zählungen",
    l_house:"Name des Zuhauses", l_period:"Zeitraum", l_year:"Jahr (optional)",
    l_month:"Monat (nur monatlich)", l_language:"Sprache",
    l_numfmt:"Zahlenformat", l_theme:"Design", l_tz:"Zeitzonen-Offset",
    l_tone:"Tonfall (Stil der KI-Texte)",
    l_apikey:"Anthropic API-Key (nur für die Claude-API)",
    opt_yearly:"jährlich", opt_monthly:"monatlich",
    opt_auto:"automatisch", opt_dark:"dunkel", opt_light:"hell",
    ph_auto:"automatisch", ph_apikey:"sk-ant-...",
    help_stats:"Langzeitstatistiken (Energie, Wasser, Temperaturen). Die Auswahl listet Entitäten, die tatsächlich Statistiken haben.",
    help_counts:"Zustandswechsel über die Verlaufs-API (Waschgänge, Türklingeln). Mehrere Entitäten mit Komma trennen, um sie zusammenzuzählen.",
    btn_addstat:"+ Statistik hinzufügen", btn_addcount:"+ Zählung hinzufügen",
    btn_save:"Speichern", btn_generate:"Speichern & Erstellen",
    link_open:"Wrapped öffnen", link_download:"HTML herunterladen", link_back:"← Zurück",
    dash_hint:"Für Dashboards /local/ha-wrapped/latest.html einbinden — zeigt immer den neuesten Lauf (kein Browser-Cache).",
    auto_next:"Nächster automatischer Lauf:", auto_last:"Letzter Lauf:", auto_ok:"ok", auto_failed:"fehlgeschlagen",
    auto_retry:"Neuer Versuch folgt, letzter Fehler:",
    auto_stdin:"Eigener Zeitplan? Eine Automation kann hassio.addon_stdin mit addon: {slug} und input: generate (oder monthly, yearly, this_month) aufrufen.",
    l_auto:"Automatisch erstellen", opt_off:"aus", opt_both:"monatlich + jährlich",
    col_entity:"Entität", col_entities:"Entität(en)", col_label:"Bezeichnung",
    col_aggregate:"Aggregat", col_unit:"Einheit", col_scale:"Faktor",
    col_decimals:"Dezimalstellen", col_footnote:"Fußnote", col_tostate:"Zielzustand",
    st_saved:"Gespeichert ✓", st_savefail:"Speichern fehlgeschlagen",
    st_working:"Arbeite...", st_generating:"Erstelle...", st_done:"Fertig ✓",
    st_failed:"Fehlgeschlagen", st_error:"Fehler",
    pick_none:"Keine passende Entität. ID direkt eingeben.",
    pick_loading:"Entitäten werden geladen…",
    l_ai:"Witzige KI-Texte", opt_ai_auto:"automatisch", opt_ai_task:"Home Assistant KI-Aufgabe", opt_ai_anthropic:"Claude-API (eigener Key)", opt_ai_off:"aus (schlichte Beschriftungen)", l_aientity:"KI-Aufgaben-Entität", opt_aientity_default:"Standard aus den HA-Einstellungen", help_ai:"Die KI-Aufgabe nutzt die KI, die du in Home Assistant schon eingerichtet hast (OpenAI, Gemini, Ollama ...), ohne extra Key. Gesendet werden nur die Summen, nie dein Verlauf.",
    sec_notify:"Push-Benachrichtigung", help_notify:"Einmal im Jahr am gewählten Tag erstellt HA Wrapped das bisherige Jahr und schickt eine Push-Nachricht. Antippen öffnet das Wrapped. Ein Tag im Januar kündigt das gerade beendete Jahr an. {year} und {house} gehen in Titel und Text.", l_notify:"Senden", opt_on:"an", l_nday:"Tag", l_nmonth:"Monat", l_ntime:"Uhrzeit", l_ntargets:"Benachrichtigungsdienste", ph_ntargets:"notify.mobile_app_... (einen oder mehrere wählen)", l_ntitle:"Titel (optional)", l_nmsg:"Text (optional)", btn_ntest:"Test senden", st_nsent:"Test gesendet ✓", st_nfail:"Test fehlgeschlagen", st_nnotarget:"Wähle zuerst mindestens einen Benachrichtigungsdienst.", auto_nextpush:"Nächste Push-Nachricht:",
  },
  fr: {
    title:"HA Wrapped",
    subtitle:"L'année (ou le mois) de votre maison en rétrospective, configurée ici et affichée dans Home Assistant.",
    sec_general:"Général", sec_statistics:"Statistiques", sec_counts:"Comptages",
    l_house:"Nom de la maison", l_period:"Période", l_year:"Année (facultatif)",
    l_month:"Mois (mensuel uniquement)", l_language:"Langue",
    l_numfmt:"Format des nombres", l_theme:"Thème", l_tz:"Décalage horaire",
    l_tone:"Ton (style des textes IA)",
    l_apikey:"Clé API Anthropic (uniquement pour l'API Claude)",
    opt_yearly:"annuel", opt_monthly:"mensuel",
    opt_auto:"auto", opt_dark:"sombre", opt_light:"clair",
    ph_auto:"auto", ph_apikey:"sk-ant-...",
    help_stats:"Statistiques de long terme (énergie, eau, températures). Le sélecteur liste les entités qui ont réellement des statistiques.",
    help_counts:"Comptages de changements d'état via l'API d'historique (machines à laver, sonnettes). Séparez plusieurs entités par une virgule pour les additionner.",
    btn_addstat:"+ Ajouter une statistique", btn_addcount:"+ Ajouter un comptage",
    btn_save:"Enregistrer", btn_generate:"Enregistrer et générer",
    link_open:"Ouvrir le wrapped", link_download:"Télécharger le HTML", link_back:"← Retour",
    dash_hint:"Pour les tableaux de bord, intégrez /local/ha-wrapped/latest.html — affiche toujours la dernière version (sans cache navigateur).",
    auto_next:"Prochaine génération auto :", auto_last:"Dernière exécution :", auto_ok:"ok", auto_failed:"échec",
    auto_retry:"Nouvel essai prévu, dernière erreur :",
    auto_stdin:"Votre propre planning ? Une automatisation peut appeler hassio.addon_stdin avec addon: {slug} et input: generate (ou monthly, yearly, this_month).",
    l_auto:"Génération auto", opt_off:"désactivé", opt_both:"mensuel + annuel",
    col_entity:"entité", col_entities:"entité(s)", col_label:"libellé",
    col_aggregate:"agrégat", col_unit:"unité", col_scale:"facteur",
    col_decimals:"décimales", col_footnote:"note", col_tostate:"état cible",
    st_saved:"Enregistré ✓", st_savefail:"Échec de l'enregistrement",
    st_working:"En cours...", st_generating:"Génération...", st_done:"Terminé ✓",
    st_failed:"Échec", st_error:"Erreur",
    pick_none:"Aucune entité correspondante. Saisissez l'ID complet.",
    pick_loading:"Chargement des entités…",
    l_ai:"Textes IA spirituels", opt_ai_auto:"automatique", opt_ai_task:"Tâche IA de Home Assistant", opt_ai_anthropic:"API Claude (votre clé)", opt_ai_off:"désactivé (libellés simples)", l_aientity:"Entité de tâche IA", opt_aientity_default:"par défaut (réglages HA)", help_ai:"La tâche IA utilise l'IA déjà configurée dans Home Assistant (OpenAI, Gemini, Ollama ...), sans clé supplémentaire. Seuls les totaux sont envoyés, jamais votre historique.",
    sec_notify:"Notification push", help_notify:"Une fois par an, au jour choisi, HA Wrapped génère l'année en cours et envoie une notification. Un appui ouvre le wrapped. Un jour de janvier annonce l'année qui vient de se terminer. {year} et {house} fonctionnent dans le titre et le message.", l_notify:"Envoyer", opt_on:"activé", l_nday:"Jour", l_nmonth:"Mois", l_ntime:"Heure", l_ntargets:"Services de notification", ph_ntargets:"notify.mobile_app_... (un ou plusieurs)", l_ntitle:"Titre (facultatif)", l_nmsg:"Message (facultatif)", btn_ntest:"Envoyer un test", st_nsent:"Test envoyé ✓", st_nfail:"Échec du test", st_nnotarget:"Choisis d'abord au moins un service de notification.", auto_nextpush:"Prochaine notification :",
  },
  es: {
    title:"HA Wrapped",
    subtitle:"El año (o el mes) de tu casa en resumen, configurado aquí mismo y mostrado dentro de Home Assistant.",
    sec_general:"General", sec_statistics:"Estadísticas", sec_counts:"Recuentos",
    l_house:"Nombre de la casa", l_period:"Periodo", l_year:"Año (opcional)",
    l_month:"Mes (solo mensual)", l_language:"Idioma",
    l_numfmt:"Formato numérico", l_theme:"Tema", l_tz:"Desfase horario",
    l_tone:"Tono (estilo de los textos de IA)",
    l_apikey:"Clave API de Anthropic (solo para la API de Claude)",
    opt_yearly:"anual", opt_monthly:"mensual",
    opt_auto:"automático", opt_dark:"oscuro", opt_light:"claro",
    ph_auto:"automático", ph_apikey:"sk-ant-...",
    help_stats:"Estadísticas de largo plazo (energía, agua, temperaturas). El selector muestra las entidades que realmente tienen estadísticas.",
    help_counts:"Recuentos de cambios de estado mediante la API de historial (lavados, timbres). Separa varias entidades con comas para sumarlas como una.",
    btn_addstat:"+ Añadir estadística", btn_addcount:"+ Añadir recuento",
    btn_save:"Guardar", btn_generate:"Guardar y generar",
    link_open:"Abrir el wrapped", link_download:"Descargar HTML", link_back:"← Atrás",
    dash_hint:"Para paneles, incrusta /local/ha-wrapped/latest.html — siempre muestra la última versión (sin caché del navegador).",
    auto_next:"Próxima ejecución automática:", auto_last:"Última ejecución:", auto_ok:"ok", auto_failed:"fallida",
    auto_retry:"Se reintentará, último error:",
    auto_stdin:"¿Horario propio? Una automatización puede llamar a hassio.addon_stdin con addon: {slug} e input: generate (o monthly, yearly, this_month).",
    l_auto:"Generación automática", opt_off:"desactivado", opt_both:"mensual + anual",
    col_entity:"entidad", col_entities:"entidad(es)", col_label:"etiqueta",
    col_aggregate:"agregado", col_unit:"unidad", col_scale:"factor",
    col_decimals:"decimales", col_footnote:"nota", col_tostate:"estado destino",
    st_saved:"Guardado ✓", st_savefail:"Error al guardar",
    st_working:"Trabajando...", st_generating:"Generando...", st_done:"Listo ✓",
    st_failed:"Falló", st_error:"Error",
    pick_none:"Sin coincidencias. Escribe el ID completo.",
    pick_loading:"Cargando entidades…",
    l_ai:"Textos de IA ingeniosos", opt_ai_auto:"automático", opt_ai_task:"Tarea de IA de Home Assistant", opt_ai_anthropic:"API de Claude (clave propia)", opt_ai_off:"desactivado (etiquetas simples)", l_aientity:"Entidad de tarea de IA", opt_aientity_default:"predeterminada (ajustes de HA)", help_ai:"La tarea de IA usa la IA que ya configuraste en Home Assistant (OpenAI, Gemini, Ollama ...), sin clave extra. Solo se envían los totales, nunca tu historial.",
    sec_notify:"Notificación push", help_notify:"Una vez al año, el día que elijas, HA Wrapped genera el año hasta la fecha y envía una notificación. Al tocarla se abre el wrapped. Un día de enero anuncia el año que acaba de terminar. {year} y {house} funcionan en el título y el mensaje.", l_notify:"Enviar", opt_on:"activado", l_nday:"Día", l_nmonth:"Mes", l_ntime:"Hora", l_ntargets:"Servicios de notificación", ph_ntargets:"notify.mobile_app_... (elige uno o varios)", l_ntitle:"Título (opcional)", l_nmsg:"Mensaje (opcional)", btn_ntest:"Enviar prueba", st_nsent:"Prueba enviada ✓", st_nfail:"La prueba falló", st_nnotarget:"Elige primero al menos un servicio de notificación.", auto_nextpush:"Próxima notificación:",
  },
  it: {
    title:"HA Wrapped",
    subtitle:"L'anno (o il mese) della tua casa in sintesi, configurato qui e mostrato dentro Home Assistant.",
    sec_general:"Generale", sec_statistics:"Statistiche", sec_counts:"Conteggi",
    l_house:"Nome della casa", l_period:"Periodo", l_year:"Anno (opzionale)",
    l_month:"Mese (solo mensile)", l_language:"Lingua",
    l_numfmt:"Formato numeri", l_theme:"Tema", l_tz:"Fuso orario",
    l_tone:"Tono (stile dei testi IA)",
    l_apikey:"Chiave API Anthropic (solo per l'API Claude)",
    opt_yearly:"annuale", opt_monthly:"mensile",
    opt_auto:"auto", opt_dark:"scuro", opt_light:"chiaro",
    ph_auto:"auto", ph_apikey:"sk-ant-...",
    help_stats:"Statistiche a lungo termine (energia, acqua, temperature). Il selettore elenca le entità che hanno davvero statistiche.",
    help_counts:"Conteggi dei cambi di stato tramite l'API della cronologia (lavaggi, campanelli). Separa più entità con la virgola per sommarle come una.",
    btn_addstat:"+ Aggiungi statistica", btn_addcount:"+ Aggiungi conteggio",
    btn_save:"Salva", btn_generate:"Salva e genera",
    link_open:"Apri il wrapped", link_download:"Scarica HTML", link_back:"← Indietro",
    dash_hint:"Per le dashboard, incorpora /local/ha-wrapped/latest.html — mostra sempre l'ultima versione (nessuna cache del browser).",
    auto_next:"Prossima esecuzione automatica:", auto_last:"Ultima esecuzione:", auto_ok:"ok", auto_failed:"non riuscita",
    auto_retry:"Nuovo tentativo in arrivo, ultimo errore:",
    auto_stdin:"Pianificazione tua? Un'automazione può chiamare hassio.addon_stdin con addon: {slug} e input: generate (oppure monthly, yearly, this_month).",
    l_auto:"Generazione automatica", opt_off:"disattivato", opt_both:"mensile + annuale",
    col_entity:"entità", col_entities:"entità", col_label:"etichetta",
    col_aggregate:"aggregato", col_unit:"unità", col_scale:"fattore",
    col_decimals:"decimali", col_footnote:"nota", col_tostate:"stato finale",
    st_saved:"Salvato ✓", st_savefail:"Salvataggio non riuscito",
    st_working:"In corso...", st_generating:"Generazione...", st_done:"Fatto ✓",
    st_failed:"Non riuscito", st_error:"Errore",
    pick_none:"Nessuna corrispondenza. Digita l'ID completo.",
    pick_loading:"Caricamento entità…",
    l_ai:"Testi IA arguti", opt_ai_auto:"automatico", opt_ai_task:"Attività IA di Home Assistant", opt_ai_anthropic:"API Claude (chiave propria)", opt_ai_off:"disattivato (etichette semplici)", l_aientity:"Entità attività IA", opt_aientity_default:"predefinita (impostazioni HA)", help_ai:"L'attività IA usa l'IA già configurata in Home Assistant (OpenAI, Gemini, Ollama ...), senza chiavi extra. Vengono inviati solo i totali, mai la cronologia.",
    sec_notify:"Notifica push", help_notify:"Una volta all'anno, nel giorno scelto, HA Wrapped genera l'anno finora e invia una notifica. Toccandola si apre il wrapped. Un giorno di gennaio annuncia l'anno appena finito. {year} e {house} funzionano in titolo e messaggio.", l_notify:"Invia", opt_on:"attivo", l_nday:"Giorno", l_nmonth:"Mese", l_ntime:"Ora", l_ntargets:"Servizi di notifica", ph_ntargets:"notify.mobile_app_... (uno o più)", l_ntitle:"Titolo (facoltativo)", l_nmsg:"Messaggio (facoltativo)", btn_ntest:"Invia prova", st_nsent:"Prova inviata ✓", st_nfail:"Prova non riuscita", st_nnotarget:"Scegli prima almeno un servizio di notifica.", auto_nextpush:"Prossima notifica:",
  },
  nl: {
    title:"HA Wrapped",
    subtitle:"Het jaar (of de maand) van je huis in het kort, hier ingesteld en getoond in Home Assistant.",
    sec_general:"Algemeen", sec_statistics:"Statistieken", sec_counts:"Tellingen",
    l_house:"Naam van het huis", l_period:"Periode", l_year:"Jaar (optioneel)",
    l_month:"Maand (alleen maandelijks)", l_language:"Taal",
    l_numfmt:"Getalnotatie", l_theme:"Thema", l_tz:"Tijdzone-offset",
    l_tone:"Toon (stijl van AI-teksten)",
    l_apikey:"Anthropic API-sleutel (alleen voor de Claude-API)",
    opt_yearly:"jaarlijks", opt_monthly:"maandelijks",
    opt_auto:"auto", opt_dark:"donker", opt_light:"licht",
    ph_auto:"auto", ph_apikey:"sk-ant-...",
    help_stats:"Langetermijnstatistieken (energie, water, temperaturen). De keuzelijst toont entiteiten die echt statistieken hebben.",
    help_counts:"Tellingen van statuswijzigingen via de geschiedenis-API (wasbeurten, deurbellen). Scheid meerdere entiteiten met komma's om ze als één op te tellen.",
    btn_addstat:"+ Statistiek toevoegen", btn_addcount:"+ Telling toevoegen",
    btn_save:"Opslaan", btn_generate:"Opslaan en genereren",
    link_open:"Wrapped openen", link_download:"HTML downloaden", link_back:"← Terug",
    dash_hint:"Voor dashboards: gebruik /local/ha-wrapped/latest.html — toont altijd de nieuwste versie (geen browsercache).",
    auto_next:"Volgende automatische run:", auto_last:"Laatste run:", auto_ok:"ok", auto_failed:"mislukt",
    auto_retry:"Wordt opnieuw geprobeerd, laatste fout:",
    auto_stdin:"Eigen schema? Een automatisering kan hassio.addon_stdin aanroepen met addon: {slug} en input: generate (of monthly, yearly, this_month).",
    l_auto:"Automatisch genereren", opt_off:"uit", opt_both:"maandelijks + jaarlijks",
    col_entity:"entiteit", col_entities:"entiteit(en)", col_label:"label",
    col_aggregate:"aggregaat", col_unit:"eenheid", col_scale:"factor",
    col_decimals:"decimalen", col_footnote:"voetnoot", col_tostate:"doelstatus",
    st_saved:"Opgeslagen ✓", st_savefail:"Opslaan mislukt",
    st_working:"Bezig...", st_generating:"Genereren...", st_done:"Klaar ✓",
    st_failed:"Mislukt", st_error:"Fout",
    pick_none:"Geen overeenkomende entiteit. Typ de volledige ID.",
    pick_loading:"Entiteiten laden…",
    l_ai:"Geestige AI-teksten", opt_ai_auto:"automatisch", opt_ai_task:"Home Assistant AI-taak", opt_ai_anthropic:"Claude-API (eigen sleutel)", opt_ai_off:"uit (gewone labels)", l_aientity:"AI-taak-entiteit", opt_aientity_default:"standaard uit HA-instellingen", help_ai:"De AI-taak gebruikt de AI die je al in Home Assistant hebt ingesteld (OpenAI, Gemini, Ollama ...), zonder extra sleutel. Alleen de totalen worden verstuurd, nooit je geschiedenis.",
    sec_notify:"Pushmelding", help_notify:"Eén keer per jaar, op de dag die je kiest, maakt HA Wrapped het jaar tot nu toe en stuurt een pushmelding. Tikken opent de wrapped. Een dag in januari kondigt het net afgelopen jaar aan. {year} en {house} werken in titel en bericht.", l_notify:"Versturen", opt_on:"aan", l_nday:"Dag", l_nmonth:"Maand", l_ntime:"Tijd", l_ntargets:"Meldingsdiensten", ph_ntargets:"notify.mobile_app_... (kies er één of meer)", l_ntitle:"Titel (optioneel)", l_nmsg:"Bericht (optioneel)", btn_ntest:"Test versturen", st_nsent:"Test verstuurd ✓", st_nfail:"Test mislukt", st_nnotarget:"Kies eerst minstens één meldingsdienst.", auto_nextpush:"Volgende pushmelding:",
  },
  pt: {
    title:"HA Wrapped",
    subtitle:"O ano (ou o mês) da sua casa em resumo, configurado aqui e apresentado dentro do Home Assistant.",
    sec_general:"Geral", sec_statistics:"Estatísticas", sec_counts:"Contagens",
    l_house:"Nome da casa", l_period:"Período", l_year:"Ano (opcional)",
    l_month:"Mês (apenas mensal)", l_language:"Idioma",
    l_numfmt:"Formato dos números", l_theme:"Tema", l_tz:"Diferença de fuso horário",
    l_tone:"Tom (estilo dos textos de IA)",
    l_apikey:"Chave de API da Anthropic (só para a API do Claude)",
    opt_yearly:"anual", opt_monthly:"mensal",
    opt_auto:"auto", opt_dark:"escuro", opt_light:"claro",
    ph_auto:"auto", ph_apikey:"sk-ant-...",
    help_stats:"Estatísticas de longo prazo (energia, água, temperaturas). O seletor lista as entidades que realmente têm estatísticas.",
    help_counts:"Contagens de mudanças de estado via API de histórico (lavagens, campainhas). Separe várias entidades por vírgula para somá-las como uma.",
    btn_addstat:"+ Adicionar estatística", btn_addcount:"+ Adicionar contagem",
    btn_save:"Guardar", btn_generate:"Guardar e gerar",
    link_open:"Abrir o wrapped", link_download:"Transferir HTML", link_back:"← Voltar",
    dash_hint:"Para painéis, incorpore /local/ha-wrapped/latest.html — mostra sempre a versão mais recente (sem cache do navegador).",
    auto_next:"Próxima execução automática:", auto_last:"Última execução:", auto_ok:"ok", auto_failed:"falhou",
    auto_retry:"Nova tentativa agendada, último erro:",
    auto_stdin:"Horário próprio? Uma automação pode chamar hassio.addon_stdin com addon: {slug} e input: generate (ou monthly, yearly, this_month).",
    l_auto:"Geração automática", opt_off:"desligado", opt_both:"mensal + anual",
    col_entity:"entidade", col_entities:"entidade(s)", col_label:"rótulo",
    col_aggregate:"agregado", col_unit:"unidade", col_scale:"fator",
    col_decimals:"casas decimais", col_footnote:"nota de rodapé", col_tostate:"estado alvo",
    st_saved:"Guardado ✓", st_savefail:"Falha ao guardar",
    st_working:"A trabalhar...", st_generating:"A gerar...", st_done:"Concluído ✓",
    st_failed:"Falhou", st_error:"Erro",
    pick_none:"Nenhuma entidade correspondente. Escreva o ID completo.",
    pick_loading:"A carregar entidades…",
    l_ai:"Textos de IA espirituosos", opt_ai_auto:"automático", opt_ai_task:"Tarefa de IA do Home Assistant", opt_ai_anthropic:"API do Claude (chave própria)", opt_ai_off:"desligado (rótulos simples)", l_aientity:"Entidade de tarefa de IA", opt_aientity_default:"padrão (configurações do HA)", help_ai:"A tarefa de IA usa a IA que você já configurou no Home Assistant (OpenAI, Gemini, Ollama ...), sem chave extra. Só os totais são enviados, nunca o seu histórico.",
    sec_notify:"Notificação push", help_notify:"Uma vez por ano, no dia escolhido, o HA Wrapped gera o ano até agora e envia uma notificação. Tocar nela abre o wrapped. Um dia em janeiro anuncia o ano que acabou de terminar. {year} e {house} funcionam no título e na mensagem.", l_notify:"Enviar", opt_on:"ligado", l_nday:"Dia", l_nmonth:"Mês", l_ntime:"Hora", l_ntargets:"Serviços de notificação", ph_ntargets:"notify.mobile_app_... (escolha um ou mais)", l_ntitle:"Título (opcional)", l_nmsg:"Mensagem (opcional)", btn_ntest:"Enviar teste", st_nsent:"Teste enviado ✓", st_nfail:"O teste falhou", st_nnotarget:"Escolha primeiro pelo menos um serviço de notificação.", auto_nextpush:"Próxima notificação:",
  },
};
let LANG = "en";
const t = key => (I18N[LANG] && I18N[LANG][key]) || I18N.en[key] || key;

// Walk every tagged node and (re)apply the current language. Works on the
// static markup and on dynamically added stat/count rows alike.
function applyLang(lang){
  LANG = (I18N[lang] ? lang : "en");
  document.documentElement.lang = LANG;
  document.querySelectorAll("[data-i18n]").forEach(n => {
    n.textContent = t(n.getAttribute("data-i18n"));
  });
  document.querySelectorAll("[data-i18n-ph]").forEach(n => {
    n.setAttribute("placeholder", t(n.getAttribute("data-i18n-ph")));
  });
  if (typeof fillNotifyTexts === "function") fillNotifyTexts();
}

// Mirror the chosen theme onto the config UI itself: "dark"/"light" pin it,
// "auto" hands it back to the system preference (no data-theme attribute).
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

// Entity lists loaded once from the API and shared by all combobox instances.
let STAT_LIST = [];
let ENT_LIST = [];
let NOTIFY_LIST = [];

// Custom combobox that works in all WebViews (replaces native datalist which
// is unreliable in the HA companion app on mobile).
function comboField(key, i18nKey, val, src) {
  const d = el("div");
  d.append(el("label", {"data-i18n": i18nKey}, t(i18nKey)));
  const cw = el("div", {class: "combo"});
  const inp = el("input", {class: "f", "data-k": key, value: val||"", autocomplete: "off"});
  const dl = el("div", {class: "combo-list"});
  let hiIdx = -1;

  // "notify" picks several targets into one comma-separated field
  const multi = src === "notify";
  function choose(id) {
    if (multi) {
      const parts = inp.value.split(",").map(x => x.trim());
      parts.pop();  // the half-typed query
      inp.value = [...parts.filter(Boolean), id].join(", ") + ", ";
    } else inp.value = id;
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
      // mousedown (not click) so it fires before the input blurs; preventDefault
      // keeps focus in the field. WebViews synthesize this from a tap, so it
      // works in the HA companion app where the native datalist did not.
      it.addEventListener("mousedown", ev => { ev.preventDefault(); choose(e.entity_id); });
      dl.append(it);
    });
    if (!hits.length) {
      const empty = el("div", {class: "combo-empty"});
      empty.textContent = all.length ? t("pick_none") : t("pick_loading");
      dl.append(empty);
    }
    cw.classList.add("open");  // always open on interaction, even when empty,
                                // so the picker never looks dead
  }

  inp.addEventListener("focus",  () => populate(inp.value));
  inp.addEventListener("input",  () => populate(inp.value));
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

function statRow(s={}){
  const wrap=el("div",{class:"row"});
  wrap.append(
    comboField("entity_id","col_entity", s.entity_id||"", "stats"),
    field("label","col_label", s.label||""),
    selectField("aggregate", GEN, s.aggregate||"sum"),
    field("unit","col_unit", s.unit||""),
    field("scale","col_scale", s.scale??""),
    field("decimals","col_decimals", s.decimals??""),
    field("footnote","col_footnote", s.footnote||""),
  );
  wrap.append(delBtn(wrap));
  return wrap;
}
function countRow(c={}){
  const wrap=el("div",{class:"row"});
  const eid = Array.isArray(c.entity_id) ? c.entity_id.join(", ") : (c.entity_id||"");
  wrap.append(
    comboField("entity_id","col_entities", eid, "entities"),
    field("to_state","col_tostate", c.to_state||"on"),
    field("label","col_label", c.label||""),
    field("unit","col_unit", c.unit||""),
    field("scale","col_scale", c.scale??""),
    field("decimals","col_decimals", c.decimals??""),
    field("footnote","col_footnote", c.footnote||""),
  );
  wrap.append(delBtn(wrap));
  return wrap;
}
function field(key,i18nKey,val,list){
  const d=el("div");
  d.append(el("label",{["data-i18n"]:i18nKey}, t(i18nKey)));
  const attrs={class:"f",["data-k"]:key,value:val};
  if(list) attrs.list=list;
  d.append(el("input",attrs));
  return d;
}
function selectField(key,opts,val){
  // aggregate options (sum/mean/max/delta) are technical, left untranslated
  const d=el("div"); d.append(el("label",{["data-i18n"]:"col_"+key}, t("col_"+key)));
  const s=el("select",{class:"f",["data-k"]:key});
  opts.forEach(o=>{const op=el("option",{value:o},o); if(o===val)op.selected=true; s.append(op);});
  d.append(s); return d;
}
function delBtn(wrap){ const b=el("button",{class:"del",title:"remove"},"×");
  b.onclick=()=>wrap.remove(); return b; }
function addStat(s){ $("statistics").append(statRow(s)); }
function addCount(c){ $("counts").append(countRow(c)); }

function readRows(containerId){
  return [...$(containerId).children].map(row=>{
    const o={};
    row.querySelectorAll(".f").forEach(f=>{
      let v=f.value.trim(); const k=f.dataset.k;
      if(v==="") return;
      if(k==="scale") v=parseFloat(v);
      else if(k==="decimals") v=parseInt(v,10);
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
  };
  const y=$("year").value.trim(), m=$("month").value.trim();
  if(y) cfg.year=parseInt(y,10);
  if(m) cfg.month=parseInt(m,10);
  // counts: comma-separated -> list
  cfg.counts.forEach(c=>{
    if(typeof c.entity_id==="string" && c.entity_id.includes(",")){
      c.entity_id=c.entity_id.split(",").map(x=>x.trim()).filter(Boolean);
    }
  });
  return cfg;
}

async function saveConfig(){
  const r=await fetch("api/config",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify(collect())});
  $("status").textContent = r.ok ? t("st_saved") : t("st_savefail");
  // the scheduler re-checks on save; give it a moment, then show the result
  setTimeout(loadStatus, 1500);
}

// Auto-generate status line: next scheduled run, last run, pending retry,
// plus the hassio.addon_stdin hint for people who want their own schedule.
let STATUS = null;
function fmtWhen(iso){
  try{ return new Date(iso).toLocaleString(LANG,{dateStyle:"medium",timeStyle:"short"}); }
  catch(e){ return iso; }
}
function renderStatus(){
  const st = STATUS, parts = [];
  if(st){
    if(st.next_run) parts.push(t("auto_next")+" "+fmtWhen(st.next_run));
    if(st.last && st.last.at)
      parts.push(t("auto_last")+" "+fmtWhen(st.last.at)
        +(st.last.period ? " ("+st.last.period+", " : " (")
        +(st.last.ok ? t("auto_ok") : t("auto_failed"))+")");
    if(st.next_push) parts.push(t("auto_nextpush")+" "+fmtWhen(st.next_push));
    if(st.push_error) parts.push(t("auto_retry")+" "+st.push_error);
    const fails = Object.values(st.failing||{});
    if(fails.length && fails[0].error) parts.push(t("auto_retry")+" "+fails[0].error);
  }
  $("auto_status").textContent = parts.join(" · ");
  const hint = el("span");
  hint.textContent = t("auto_stdin").replace("{slug}", (st && st.slug) || "<slug>");
  if(parts.length) $("auto_status").append(el("br"));
  $("auto_status").append(hint);
}
async function loadStatus(){
  try{ STATUS = await fetch("api/status",{cache:"no-store"}).then(r=>r.json()); }
  catch(e){ STATUS = null; }
  renderStatus();
}

function showLinks(){ $("links").style.display="flex"; }

// Open / download the generated wrapped.
//
// We must NOT point a link (or a target=_blank tab) at the ingress "view"/
// "download" URLs: Home Assistant returns 401 for ingress paths opened as a
// top-level navigation in a new tab -- they are only valid as sub-requests
// from inside the authenticated HA iframe. So we fetch the file the same way
// the api/* calls already do (the request carries the ingress session) and
// show it full-screen in an isolated iframe right here in the panel.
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
  $("viewer-frame").srcdoc = "";  // unload the page so it stops animating
}

async function downloadWrapped(){
  try{
    const r = await fetch("download", {cache:"no-store"});
    if(!r.ok) throw new Error("HTTP "+r.status);
    const a = el("a", {href: URL.createObjectURL(await r.blob()),
                       download: "ha_wrapped.html"});
    document.body.append(a); a.click(); a.remove();
  }catch(e){ $("status").textContent = t("st_error"); }
}

async function generate(){
  await saveConfig();
  const btn=$("genbtn"); btn.disabled=true; btn.textContent=t("st_generating");
  $("status").textContent=t("st_working"); $("log").style.display="block"; $("log").textContent="";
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

// If a wrapped was generated in an earlier session it's still on disk, so
// reveal the links on load too -- otherwise the only way to open it would be
// to regenerate. A HEAD probe avoids pulling the whole file just to check.
async function checkExisting(){
  try{
    const r=await fetch("view",{method:"HEAD"});
    if(r.ok) showLinks();
  }catch(e){ /* nothing generated yet, or offline -- links stay hidden */ }
}

// AI Task entities for the "AI Task entity" dropdown. The saved value stays
// selectable even before (or without) the entity list loading.
function setAiEntities(list, keep){
  const sel = $("ai_task_entity");
  const ids = list.map(e => e.entity_id);
  if (keep && !ids.includes(keep)) ids.push(keep);
  [...sel.options].slice(1).forEach(o => o.remove());
  ids.forEach(id => {
    const ent = list.find(e => e.entity_id === id);
    const label = ent && ent.name && ent.name !== id ? `${ent.name} (${id})` : id;
    sel.append(el("option", {value: id}, label));
  });
  sel.value = keep || "";
}
// Show only the fields that matter for the chosen provider.
function syncAi(){
  const p = $("ai_provider").value;
  $("ai_task_wrap").style.display = (p === "auto" || p === "ai_task") ? "" : "none";
  $("apikey_wrap").style.display  = (p === "auto" || p === "anthropic") ? "" : "none";
}

// ---- push notification settings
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
function collectNotify(){
  const tf = document.querySelector('#ntargets_wrap .f');
  const targets = (tf ? tf.value : "").split(",").map(x => x.trim()).filter(Boolean);
  const day = parseInt($("notify_day").value, 10);
  return {
    notify_enabled: $("notify_enabled").value === "on",
    notify_day: Number.isFinite(day) ? Math.min(31, Math.max(1, day)) : 1,
    notify_month: parseInt($("notify_month").value, 10) || 12,
    notify_time: $("notify_time").value || "18:00",
    notify_targets: targets,
    notify_title: $("notify_title").value.trim(),
    notify_message: $("notify_message").value.trim(),
  };
}
function initNotify(cfg){
  const on = cfg.notify_enabled === true || String(cfg.notify_enabled).toLowerCase() === "true";
  $("notify_enabled").value = on ? "on" : "off";
  $("notify_day").value = cfg.notify_day || 1;
  fillNotifyTexts();
  $("notify_month").value = String(cfg.notify_month || 12);
  $("notify_time").value = cfg.notify_time || "18:00";
  $("notify_title").value = cfg.notify_title || "";
  $("notify_message").value = cfg.notify_message || "";
  const tg = Array.isArray(cfg.notify_targets) ? cfg.notify_targets.join(", ")
           : (cfg.notify_targets || "");
  const w = $("ntargets_wrap"); w.innerHTML = "";
  const f = comboField("notify_targets", "l_ntargets", tg, "notify");
  f.querySelector("input").setAttribute("data-i18n-ph", "ph_ntargets");
  f.querySelector("input").placeholder = t("ph_ntargets");
  w.append(f);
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
        + (bad.length ? " (" + bad.map(x => x.target + ": " + (x.error||"")).join("; ") + ")" : "");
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
  }catch(e){ /* pickers are a nicety; typing still works */ }
}

// Deep link: the HA app panel at /app/<slug>/wrapped (where a push points)
// sends its route tail to this page once we subscribe. "/wrapped" opens the
// result straight away instead of the settings.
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
  // migrate legacy country-named number formats to the neutral keys
  const NF_LEGACY={en:"comma_dot",de:"dot_comma"};
  if(cfg.number_format in NF_LEGACY) cfg.number_format=NF_LEGACY[cfg.number_format];
  if(cfg.ai_task_entity) setAiEntities([], cfg.ai_task_entity);
  ["house_name","period","language","number_format","theme","tz_offset","tone","anthropic_api_key","auto_generate","ai_provider","ai_task_entity"]
    .forEach(k=>{ if(cfg[k]!=null) $(k).value=cfg[k]; });
  syncAi();
  $("ai_provider").addEventListener("change", syncAi);
  initNotify(cfg);
  // only repopulate year/month from a real number -- a legacy config could
  // still carry a stray "None"/"auto" string we don't want to show as a value
  if(Number.isFinite(+cfg.year) && String(cfg.year).trim()!=="") $("year").value=cfg.year;
  if(Number.isFinite(+cfg.month) && String(cfg.month).trim()!=="") $("month").value=cfg.month;
  // switch the whole UI to the saved language, and again whenever it changes
  applyLang($("language").value || "en");
  $("language").addEventListener("change", e => { applyLang(e.target.value); renderStatus(); });
  // same for the theme: reflect the dropdown into the config UI live
  applyTheme($("theme").value || "auto");
  $("theme").addEventListener("change", e => applyTheme(e.target.value));
  (cfg.statistics||[]).forEach(addStat);
  (cfg.counts||[]).forEach(addCount);
  if(!(cfg.statistics||[]).length) addStat();
  if(!(cfg.counts||[]).length) addCount();
  applyLang($("language").value || "en");  // re-apply for the freshly added rows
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
