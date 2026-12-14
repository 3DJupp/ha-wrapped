#!/usr/bin/env python3
"""
HA Wrapped - a Spotify-Wrapped-style year review for your Home Assistant.

Pulls long-term statistics (WebSocket API) and state-change counts (REST API)
for a configurable list of entities, optionally generates witty copy (in the
configured language) via Home Assistant's own AI Task or the Claude API, and
renders a self-contained shareable HTML file.

Usage:
    export HA_TOKEN="<long-lived access token>"
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional; without it the copy
                                            # comes from HA's AI Task, if set up
    python3 wrapped.py --config config.yaml

Requires: pip install websockets pyyaml requests
"""

import argparse
import asyncio
import calendar
import datetime as dt
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote

import requests
import websockets
import yaml

# ---------------------------------------------------------------- helpers


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S%z")


# month abbreviations for the chart axis and the partial-year range label
MONTHS = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "de": ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun",
           "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"],
    "fr": ["Janv", "Févr", "Mars", "Avr", "Mai", "Juin",
           "Juil", "Août", "Sept", "Oct", "Nov", "Déc"],
    "es": ["Ene", "Feb", "Mar", "Abr", "May", "Jun",
           "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"],
    "it": ["Gen", "Feb", "Mar", "Apr", "Mag", "Giu",
           "Lug", "Ago", "Set", "Ott", "Nov", "Dic"],
    "nl": ["Jan", "Feb", "Mrt", "Apr", "Mei", "Jun",
           "Jul", "Aug", "Sep", "Okt", "Nov", "Dec"],
    "pt": ["Jan", "Fev", "Mar", "Abr", "Mai", "Jun",
           "Jul", "Ago", "Set", "Out", "Nov", "Dez"],
}

# Thousands / decimal separators, keyed by neutral names (so the option is
# named after how the number looks, not after a country). Legacy "en"/"de"
# configs still resolve via NUMBER_FORMAT_ALIASES.
NUMBER_FORMATS = {
    "comma_dot": (",", "."),    # 1,234.5
    "dot_comma": (".", ","),    # 1.234,5
    "space_comma": (" ", ","),  # 1 234,5  (narrow no-break space)
    "plain_dot": ("", "."),     # 1234.5
    "plain_comma": ("", ","),   # 1234,5
}
NUMBER_FORMAT_ALIASES = {"en": "comma_dot", "de": "dot_comma"}

# Sensible default separators per language, used only when number_format is
# not set explicitly.
LANG_NUMBER_DEFAULT = {
    "en": "comma_dot", "de": "dot_comma", "fr": "space_comma",
    "es": "dot_comma", "it": "dot_comma", "nl": "dot_comma",
    "pt": "dot_comma",
}


def find_template() -> Path:
    """Locate template.html next to the script or in an installed prefix."""
    candidates = [
        Path(__file__).resolve().parent / "template.html",
        Path(sys.prefix) / "share" / "ha-wrapped" / "template.html",
    ]
    for p in candidates:
        if p.exists():
            return p
    sys.exit("template.html not found (looked in: "
             + ", ".join(str(p) for p in candidates) + ")")


def check_api(ha_url: str, token: str) -> str:
    """Ping the HA REST API; returns the API message or raises RuntimeError.

    Raises rather than exits so the add-on server (which runs the engine in a
    worker thread) can turn a failure into a clean error response instead of
    killing the request. The CLI's main() catches it and exits with help."""
    try:
        r = requests.get(f"{ha_url.rstrip('/')}/api/",
                         headers={"Authorization": f"Bearer {token}"},
                         timeout=15)
    except requests.RequestException as e:
        raise RuntimeError(f"cannot reach {ha_url}: {e}")
    if r.status_code == 401:
        raise RuntimeError(
            "HA rejected the token (401). On the CLI, create a fresh "
            "long-lived access token in your HA profile.")
    r.raise_for_status()
    return r.json().get("message", "API running.")


def resolve_connection(cfg: dict):
    """Work out how to reach Home Assistant.

    Returns ``(ha_url, token, ws_url)``. When running inside Home Assistant
    as an add-on (``SUPERVISOR_TOKEN`` set), talk to Core through the
    Supervisor proxy -- no long-lived token, no ``ha_url`` needed. Otherwise
    fall back to ``ha_url`` + ``HA_TOKEN``/``token:`` as before.
    """
    sup = os.environ.get("SUPERVISOR_TOKEN")
    if sup:
        return ("http://supervisor/core", sup,
                "ws://supervisor/core/websocket")
    ha_url = cfg.get("ha_url")
    if not ha_url:
        sys.exit("Set 'ha_url' in the config (or run inside HA as an add-on).")
    token = os.environ.get("HA_TOKEN") or cfg.get("token")
    if not token:
        sys.exit("Set HA_TOKEN or put 'token:' in the config.")
    ws_url = (ha_url.replace("http://", "ws://").replace("https://", "wss://")
              .rstrip("/") + "/api/websocket")
    return (ha_url, token, ws_url)


def _tzinfo(tz_offset: str) -> dt.tzinfo:
    return dt.datetime.fromisoformat(f"2000-01-01T00:00:00{tz_offset}").tzinfo


def _opt_int(value):
    """Read an optional integer config value, treating blanks as unset.

    The add-on persists year/month as plain config keys, and an empty field
    can come back as None, "", or even the string "None"/"auto". Returning
    None for all of those lets the caller's `or default` pick the right
    fallback instead of crashing on `int("None")` or interpolating a stray
    string into an ISO timestamp.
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


def compute_period(cfg: dict, tz_offset: str = "+01:00") -> dict:
    """Work out the time window for the configured period.

    ``period: yearly`` (default) wraps a full calendar year (``year:``,
    default the current year). ``period: monthly`` wraps a single month
    (``year:``/``month:``, default the month that just ended -- so a run
    on the 1st of a month covers the previous one).
    """
    mode = cfg.get("period", "yearly")
    now_utc = dt.datetime.now(dt.timezone.utc)

    if mode == "monthly":
        today = dt.datetime.now(_tzinfo(tz_offset))
        last_month_end = today.replace(day=1) - dt.timedelta(days=1)
        # `or`, not a .get() default: the add-on's merged config carries
        # explicit year/month keys set to None (or a blank string), so a
        # plain default never fires. _opt_int coerces those blanks to None.
        year = _opt_int(cfg.get("year")) or last_month_end.year
        month = _opt_int(cfg.get("month")) or last_month_end.month
        start = dt.datetime.fromisoformat(
            f"{year}-{month:02d}-01T00:00:00{tz_offset}")
        n_periods = calendar.monthrange(year, month)[1]
        full_end = start + dt.timedelta(days=n_periods)
    else:
        year = _opt_int(cfg.get("year")) or dt.date.today().year
        month = None
        start = dt.datetime.fromisoformat(f"{year}-01-01T00:00:00{tz_offset}")
        full_end = dt.datetime.fromisoformat(f"{year + 1}-01-01T00:00:00{tz_offset}")
        n_periods = 12

    end = full_end
    if end.astimezone(dt.timezone.utc) > now_utc:
        end = now_utc

    return {"mode": mode, "year": year, "month": month, "start": start,
            "end": end, "full_end": full_end, "n_periods": n_periods}


# ------------------------------------------------- long-term statistics


async def fetch_statistics(ws_url, token, statistic_ids, start, end, period="month"):
    """recorder/statistics_during_period over the WebSocket API.

    `period` is "month" for a yearly wrapped (12 rows) or "day" for a
    monthly wrapped (one row per day of that month). `ws_url` is the full
    WebSocket endpoint (``.../api/websocket`` for a direct connection,
    ``ws://supervisor/core/websocket`` via the add-on Supervisor proxy)."""
    async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth_ok":
            raise RuntimeError(f"WebSocket auth failed: {auth}")

        await ws.send(json.dumps({
            "id": 1,
            "type": "recorder/statistics_during_period",
            "start_time": iso(start),
            "end_time": iso(end),
            "statistic_ids": statistic_ids,
            "period": period,
            "types": ["sum", "mean", "max", "min", "state", "change"],
        }))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1 and msg.get("type") == "result":
                if not msg.get("success"):
                    raise RuntimeError(f"statistics query failed: {msg}")
                return msg["result"]


async def list_statistic_ids(ws_url, token):
    """recorder/list_statistic_ids over the WebSocket API.

    Returns the entities that have long-term statistics, each with
    ``statistic_id``, ``has_sum``/``has_mean`` and ``unit_of_measurement`` --
    used by the add-on UI to offer a statistics-aware entity picker."""
    async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth_ok":
            raise RuntimeError(f"WebSocket auth failed: {auth}")
        await ws.send(json.dumps({"id": 1,
                                  "type": "recorder/list_statistic_ids"}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1 and msg.get("type") == "result":
                if not msg.get("success"):
                    raise RuntimeError(f"list_statistic_ids failed: {msg}")
                return msg["result"]


def _row_start(row) -> dt.datetime:
    """Start of a statistics row (HA sends epoch ms, older versions ISO)."""
    value = row.get("start")
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc)
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


# HA cuts days and months at its own local midnight, our window at the fixed
# `tz_offset`. The two can be an hour or two apart (summer time).
BOUNDARY_SLACK = dt.timedelta(hours=12)


def rows_between(rows, lo=None, hi=None):
    """Statistics rows whose period begins in [lo, hi).

    HA widens month/day queries to whole periods, so a request ending at
    `hi` also returns the period that *begins* there."""
    return [r for r in rows
            if (lo is None or _row_start(r) >= lo - BOUNDARY_SLACK)
            and (hi is None or _row_start(r) < hi - BOUNDARY_SLACK)]


def baseline_state(rows, start):
    """Last counter reading from a period that began before `start`."""
    states = [r["state"] for r in rows_between(rows, hi=start)
              if r.get("state") is not None]
    return states[-1] if states else None


def reduce_stat(rows, aggregate, baseline=None):
    """Collapse monthly statistic rows into (total, monthly_series).

    `baseline` (``delta`` only) is the counter reading at the end of the
    period *before* the window. Each row's ``state`` is the reading at the
    end of that row's period, so without it the first period has nothing to
    subtract from and its increase is lost."""
    if not rows:
        return None, []

    if aggregate == "sum":
        # 'change' is the exact per-period delta; sum it for the total.
        if any(r.get("change") is not None for r in rows):
            series = [r.get("change") or 0.0 for r in rows]
            return sum(series), series
        # fallback for older HA without 'change': 'sum' is cumulative, the
        # yearly total is last - first (misses the first month's delta).
        series, prev = [], None
        for r in rows:
            s = r.get("sum")
            if s is None:
                series.append(0.0)
                continue
            series.append(0.0 if prev is None else max(0.0, s - prev))
            prev = s
        sums = [r["sum"] for r in rows if r.get("sum") is not None]
        total = (sums[-1] - sums[0]) + series[0] if sums else 0.0
        # series[0] delta vs. before-window is unknown; fall back to the
        # plain difference if that looks degenerate
        if total <= 0 and sums:
            total = sums[-1] - sums[0]
        return total, series

    if aggregate == "mean":
        vals = [r["mean"] for r in rows if r.get("mean") is not None]
        series = [r.get("mean") or 0.0 for r in rows]
        return (sum(vals) / len(vals) if vals else None), series

    if aggregate == "max":
        vals = [r["max"] for r in rows if r.get("max") is not None]
        series = [r.get("max") or 0.0 for r in rows]
        return (max(vals) if vals else None), series

    if aggregate == "delta":
        # for sensors that report an absolute/lifetime counter (e.g. a
        # coffee machine's total brew count, state_class: total_increasing)
        # rather than a recorder-tracked 'sum': the period total is the
        # last reading minus the first, not the sum of the readings.
        if baseline is None:
            # no earlier period (new sensor): HA's 'change' says what the
            # counter did within the first one. Ignore it if it can't be
            # true (bigger than the reading itself: a recorder glitch).
            state, change = rows[0].get("state"), rows[0].get("change")
            if (state is not None and change is not None
                    and 0 <= change <= state):
                baseline = state - change
        series, prev = [], baseline
        for r in rows:
            s = r.get("state")
            if s is None:
                series.append(0.0)
                continue
            series.append(0.0 if prev is None else max(0.0, s - prev))
            prev = s
        states = [r["state"] for r in rows if r.get("state") is not None]
        if states and baseline is not None:
            total = states[-1] - baseline
        else:
            total = (states[-1] - states[0]) if len(states) >= 2 else 0.0
        return total, series

    raise ValueError(f"unknown aggregate: {aggregate}")


# ------------------------------------------------- state-change counts


def fetch_count(ha_url, token, entity_ids, to_state, start, end,
                n_periods=12, period_unit="month"):
    """Count transitions into `to_state` using the REST history API.

    `entity_ids` may be a single entity id or a list -- counts and the
    per-period series are summed across all of them (e.g. several covers
    that should read as one "shutter travel" stat). `period_unit` is
    "month" for a yearly wrapped or "day" for a monthly wrapped."""
    if isinstance(entity_ids, str):
        entity_ids = [entity_ids]
    # timestamps must be URL-encoded: a raw '+' in the query string is
    # decoded as a space and HA answers 400 Bad Request
    url = (f"{ha_url.rstrip('/')}/api/history/period/"
           + quote(iso(start), safe=""))
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                     params={"filter_entity_id": ",".join(entity_ids),
                             "end_time": iso(end),
                             "minimal_response": "",
                             "no_attributes": ""},
                     timeout=300)
    r.raise_for_status()
    data = r.json()

    count = 0
    series = [0] * n_periods
    for history in data:
        prev = None
        for i, st in enumerate(history):
            state = st.get("state")
            when = st.get("last_changed") or st.get("last_updated")
            # HA answers in UTC; bucket in the wrapped's own offset, or an
            # event just after local midnight lands on the previous day (or,
            # on the 1st, the previous month -- and drops out of a monthly
            # series entirely)
            ts = (dt.datetime.fromisoformat(when).astimezone(start.tzinfo)
                  if when else None)
            # the first row is the entity's state *at* `start` (HA stamps it
            # with the window start): a baseline, not a transition inside the
            # window -- counting it would add one phantom event whenever the
            # entity already sat in `to_state` when the period began
            if i == 0 and (ts is None or ts <= start):
                prev = state
                continue
            if state == to_state and prev != to_state:
                count += 1
                if ts:
                    idx = (ts.day if period_unit == "day" else ts.month) - 1
                    if 0 <= idx < n_periods:
                        series[idx] += 1
            prev = state
    return count, series


# ------------------------------------------------------------ updates
#
# "How many updates did this home install?" Home Assistant has no update
# log, so the events are pieced together from up to three sources and then
# de-duplicated by (what, new version):
#   ledger   -> the app's own version log (`update_ledger_tick()`, run by
#               server.py every few minutes). The only source that reaches
#               back a full year on a default install. CLI runs can point
#               `updates: ledger:` at a file kept the same way.
#   recorder -> `installed_version` changes of update.* entities in the
#               state history. Default recorder keeps 10 days, so this mostly
#               fills the last days before the ledger existed.
#   backups  -> app and Core versions stored in every backup. Daily
#               automatic backups show which versions changed from one day
#               to the next. Only pairs of backups at most
#               UPDATE_BACKUP_MAX_GAP apart count, a version jump across a
#               long gap would be one fake update on a random date.
# Groups: Home Assistant Core, OS, Supervisor, apps (add-ons), HACS, and
# everything else (device firmware, other integrations).

UPDATE_GROUPS = ("core", "os", "supervisor", "apps", "hacs", "devices")
UPDATE_HACS_PLATFORMS = {"hacs", "marketplace"}  # HACS shows up under both
UPDATE_BACKUP_MAX_GAP = dt.timedelta(days=7)

UPDATE_I18N = {
    "en": {"label": "Updates installed", "unit": "updates",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "Apps", "hacs": "HACS", "devices": "Devices",
           "g_label": {"core": "Home Assistant Core updates",
                       "os": "Operating system updates",
                       "supervisor": "Supervisor updates",
                       "apps": "App updates", "hacs": "HACS updates",
                       "devices": "Device and integration updates"},
           "top": "Most often: {name} ({n}x).",
           "since": "Recorded since {date}."},
    "de": {"label": "Installierte Updates", "unit": "Updates",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "Apps", "hacs": "HACS", "devices": "Geräte",
           "g_label": {"core": "Home Assistant Core Updates",
                       "os": "Betriebssystem-Updates",
                       "supervisor": "Supervisor-Updates",
                       "apps": "App-Updates", "hacs": "HACS-Updates",
                       "devices": "Geräte- und Integrations-Updates"},
           "top": "Am häufigsten: {name} ({n}x).",
           "since": "Erfasst seit {date}."},
    "fr": {"label": "Mises à jour installées", "unit": "mises à jour",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "Applis", "hacs": "HACS", "devices": "Appareils",
           "g_label": {"core": "Mises à jour de Home Assistant Core",
                       "os": "Mises à jour du système",
                       "supervisor": "Mises à jour du Supervisor",
                       "apps": "Mises à jour des applis",
                       "hacs": "Mises à jour HACS",
                       "devices": "Mises à jour d'appareils et d'intégrations"},
           "top": "Le plus souvent : {name} ({n}x).",
           "since": "Enregistré depuis le {date}."},
    "es": {"label": "Actualizaciones instaladas", "unit": "actualizaciones",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "Apps", "hacs": "HACS", "devices": "Dispositivos",
           "g_label": {"core": "Actualizaciones de Home Assistant Core",
                       "os": "Actualizaciones del sistema",
                       "supervisor": "Actualizaciones del Supervisor",
                       "apps": "Actualizaciones de apps",
                       "hacs": "Actualizaciones de HACS",
                       "devices": "Actualizaciones de dispositivos e integraciones"},
           "top": "La que más: {name} ({n}x).",
           "since": "Registrado desde el {date}."},
    "it": {"label": "Aggiornamenti installati", "unit": "aggiornamenti",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "App", "hacs": "HACS", "devices": "Dispositivi",
           "g_label": {"core": "Aggiornamenti di Home Assistant Core",
                       "os": "Aggiornamenti del sistema",
                       "supervisor": "Aggiornamenti del Supervisor",
                       "apps": "Aggiornamenti delle app",
                       "hacs": "Aggiornamenti HACS",
                       "devices": "Aggiornamenti di dispositivi e integrazioni"},
           "top": "Il più frequente: {name} ({n}x).",
           "since": "Registrato dal {date}."},
    "nl": {"label": "Geïnstalleerde updates", "unit": "updates",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "Apps", "hacs": "HACS", "devices": "Apparaten",
           "g_label": {"core": "Home Assistant Core-updates",
                       "os": "Besturingssysteem-updates",
                       "supervisor": "Supervisor-updates",
                       "apps": "App-updates", "hacs": "HACS-updates",
                       "devices": "Updates van apparaten en integraties"},
           "top": "Vaakst: {name} ({n}x).",
           "since": "Bijgehouden sinds {date}."},
    "pt": {"label": "Atualizações instaladas", "unit": "atualizações",
           "core": "Core", "os": "OS", "supervisor": "Supervisor",
           "apps": "Apps", "hacs": "HACS", "devices": "Dispositivos",
           "g_label": {"core": "Atualizações do Home Assistant Core",
                       "os": "Atualizações do sistema",
                       "supervisor": "Atualizações do Supervisor",
                       "apps": "Atualizações de apps",
                       "hacs": "Atualizações do HACS",
                       "devices": "Atualizações de dispositivos e integrações"},
           "top": "Mais vezes: {name} ({n}x).",
           "since": "Registado desde {date}."},
}


def updates_cfg(cfg: dict) -> dict:
    """Normalise the `updates:` config entry (bool or mapping) to a dict.

    Off unless set: `updates: true` or `updates: {enabled: true, ...}`."""
    u = cfg.get("updates")
    if isinstance(u, bool):
        u = {"enabled": u}
    if not isinstance(u, dict):
        return {"enabled": False}
    u = dict(u)
    en = u.get("enabled", True)
    u["enabled"] = en is True or str(en).lower() in ("true", "1", "yes", "on")
    sp = u.get("split", False)
    u["split"] = sp is True or str(sp).lower() in ("true", "1", "yes", "on")
    return u


def classify_update(entity_id, attrs, reg=None):
    """(key, group, name) for one update.* entity.

    `reg` is the entity registry entry (platform, unique_id) when we have
    it. Supervisor entities get stable keys (`core`, `os`, `supervisor`,
    `app:<slug>`) so the ledger, the recorder and the backups all name the
    same thing the same way, whatever the user renamed the entity to."""
    attrs = attrs or {}
    reg = reg or {}
    platform = reg.get("platform") or ""
    uid = reg.get("unique_id") or ""
    title = str(attrs.get("title") or "").strip()
    pic = str(attrs.get("entity_picture") or "")
    name = (title if title and title != "None" else None) \
        or attrs.get("friendly_name") or entity_id

    if pic.startswith("/api/hassio/addons/"):
        slug = pic.split("/")[4] if len(pic.split("/")) > 4 else entity_id
        return f"app:{slug}", "apps", name
    if platform == "hassio" or title.startswith("Home Assistant "):
        if uid == "home_assistant_core_version_latest" or title == "Home Assistant Core":
            return "core", "core", "Home Assistant Core"
        if uid == "home_assistant_os_version_latest" or title == "Home Assistant Operating System":
            return "os", "os", "Home Assistant OS"
        if uid == "home_assistant_supervisor_version_latest" or title == "Home Assistant Supervisor":
            return "supervisor", "supervisor", "Home Assistant Supervisor"
        if platform == "hassio" and uid.endswith("_version_latest"):
            return f"app:{uid[:-len('_version_latest')]}", "apps", name
    if platform in UPDATE_HACS_PLATFORMS:
        return entity_id, "hacs", name
    return entity_id, "devices", name


async def _ws_call(ws_url, token, msg_type, **payload):
    """One authenticated WebSocket command, returns its result."""
    async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
        await ws.recv()  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth = json.loads(await ws.recv())
        if auth.get("type") != "auth_ok":
            raise RuntimeError(f"WebSocket auth failed: {auth}")
        await ws.send(json.dumps({"id": 1, "type": msg_type, **payload}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1 and msg.get("type") == "result":
                if not msg.get("success"):
                    raise RuntimeError(f"{msg_type} failed: {msg.get('error')}")
                return msg["result"]


def fetch_update_inventory(ha_url, token, ws_url=None):
    """Every update.* entity right now: {entity_id: {key, group, name,
    version}}. The registry (for platform/unique_id) is best-effort."""
    r = requests.get(f"{ha_url.rstrip('/')}/api/states",
                     headers={"Authorization": f"Bearer {token}"}, timeout=60)
    r.raise_for_status()
    reg = {}
    if ws_url:
        try:
            for e in asyncio.run(_ws_call(ws_url, token,
                                          "config/entity_registry/list")):
                if str(e.get("entity_id", "")).startswith("update."):
                    reg[e["entity_id"]] = e
        except Exception:  # noqa: BLE001 -- titles/pictures still work
            pass
    inv = {}
    for st in r.json():
        eid = st.get("entity_id", "")
        if not eid.startswith("update."):
            continue
        attrs = st.get("attributes") or {}
        key, group, name = classify_update(eid, attrs, reg.get(eid))
        inv[eid] = {"key": key, "group": group, "name": name,
                    "version": attrs.get("installed_version")}
    return inv


def _vnorm(v) -> str:
    s = str(v or "").strip()
    return s[1:] if s[:1] in ("v", "V") and s[1:2].isdigit() else s


def update_ledger_tick(path, ha_url, token, ws_url=None, now=None):
    """Record installed_version changes of all update.* entities in `path`.

    Meant to run every few minutes (the app's scheduler does). The first run
    only stores the versions it finds; every later run appends one event per
    version that changed since. Returns the number of new events."""
    path = Path(path)
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        ledger = json.loads(path.read_text())
    except (OSError, ValueError):
        ledger = {}
    versions = ledger.setdefault("versions", {})
    events = ledger.setdefault("events", [])
    ledger.setdefault("since", now.isoformat(timespec="seconds"))
    new = 0
    for eid, item in fetch_update_inventory(ha_url, token, ws_url).items():
        v = item["version"]
        if v in (None, "", "unknown", "unavailable"):
            continue  # offline device: keep its last known version
        prev = versions.get(item["key"], {}).get("v")
        if prev is not None and _vnorm(prev) != _vnorm(v):
            events.append({"ts": now.isoformat(timespec="seconds"),
                           "key": item["key"], "group": item["group"],
                           "name": item["name"], "from": prev, "to": v,
                           "src": "ledger"})
            new += 1
        versions[item["key"]] = {"v": v, "name": item["name"],
                                 "group": item["group"], "entity_id": eid}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False))
    tmp.replace(path)
    return new


def _parse_ts(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def update_events_from_ledger(path):
    """(events, since) from a ledger file; ([], None) when there is none."""
    try:
        ledger = json.loads(Path(path).read_text())
    except (OSError, ValueError, TypeError):
        return [], None
    events = []
    for e in ledger.get("events", []):
        ts = _parse_ts(e.get("ts"))
        if ts:
            events.append({**e, "ts": ts, "src": "ledger"})
    return events, _parse_ts(ledger.get("since"))


def update_events_from_history(ha_url, token, inventory, start, end):
    """(events, since) from installed_version changes in the recorder."""
    if not inventory:
        return [], None
    url = (f"{ha_url.rstrip('/')}/api/history/period/"
           + quote(iso(start), safe=""))
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                     params={"filter_entity_id": ",".join(sorted(inventory)),
                             "end_time": iso(end),
                             "significant_changes_only": "0"},
                     timeout=300)
    r.raise_for_status()
    events, since = [], None
    for history in r.json():
        if not history:
            continue
        eid = history[0].get("entity_id")
        item = inventory.get(eid)
        if not item:
            continue
        prev = None
        for i, st in enumerate(history):
            ts = _parse_ts(st.get("last_updated") or st.get("last_changed"))
            if i == 0 and ts and (since is None or ts < since):
                since = ts
            v = (st.get("attributes") or {}).get("installed_version")
            if v in (None, "", "unknown", "unavailable"):
                continue
            if prev is not None and _vnorm(prev) != _vnorm(v) and ts:
                events.append({"ts": ts, "key": item["key"],
                               "group": item["group"], "name": item["name"],
                               "from": prev, "to": v, "src": "recorder"})
            prev = v
    return events, since


def update_events_from_backups(ws_url, token, start, end):
    """(events, since) from the app and Core versions stored in backups."""
    info = asyncio.run(_ws_call(ws_url, token, "backup/info"))
    backups = []
    for b in info.get("backups", []):
        ts = _parse_ts(b.get("date"))
        if ts:
            backups.append((ts, b))
    backups.sort(key=lambda x: x[0])
    known = {}        # key -> (version, ts of the backup it came from)
    events, chain_start, last_ts = [], None, None
    for ts, b in backups:
        if last_ts is None or ts - last_ts > UPDATE_BACKUP_MAX_GAP:
            chain_start = ts
        last_ts = ts
        found = [(f"app:{a.get('slug')}", "apps", a.get("name") or a.get("slug"),
                  a.get("version")) for a in b.get("addons") or [] if a.get("slug")]
        if b.get("homeassistant_version"):
            found.append(("core", "core", "Home Assistant Core",
                          b["homeassistant_version"]))
        for key, group, name, v in found:
            if not v:
                continue
            old = known.get(key)
            if (old and _vnorm(old[0]) != _vnorm(v)
                    and ts - old[1] <= UPDATE_BACKUP_MAX_GAP
                    and start <= ts < end):
                events.append({"ts": ts, "key": key, "group": group,
                               "name": name, "from": old[0], "to": v,
                               "src": "backups"})
            known[key] = (v, ts)
    # coverage: the latest unbroken run of backups (a gap restarts it)
    since = chain_start if last_ts and end - last_ts <= UPDATE_BACKUP_MAX_GAP else None
    return events, since


def merge_update_events(*lists):
    """One event per (key, new version), the earliest sighting wins.

    The ledger notices an update within minutes, the recorder to the
    second, a backup only the next morning -- so earliest = most exact."""
    best = {}
    for lst in lists:
        for e in lst:
            k = (e["key"], _vnorm(e["to"]))
            if k not in best or e["ts"] < best[k]["ts"]:
                best[k] = e
    return sorted(best.values(), key=lambda e: e["ts"])


def collect_update_events(cfg, ucfg, ha_url, token, ws_url, start, end, log=print):
    """Gather update events from every source that answers.

    Returns (events within [start, end), since, sources-used)."""
    lists, sinces, used = [], [], []
    ledger_path = ucfg.get("ledger") or cfg.get("_update_ledger")
    if ledger_path:
        ev, since = update_events_from_ledger(ledger_path)
        if since:
            lists.append(ev)
            sinces.append(since)
            used.append(f"ledger ({len(ev)})")
    try:
        inventory = fetch_update_inventory(ha_url, token, ws_url)
        log(f"  [ OK ] {len(inventory)} update entities")
    except Exception as e:  # noqa: BLE001
        log(f"  ! update entities: {e}")
        inventory = {}
    try:
        ev, since = update_events_from_history(ha_url, token, inventory, start, end)
        if since:
            lists.append(ev)
            sinces.append(since)
            used.append(f"recorder ({len(ev)})")
        else:
            log("  [WARN] recorder holds no history for update entities")
    except Exception as e:  # noqa: BLE001
        log(f"  ! recorder history for updates: {e}")
    if ucfg.get("backups", True) and ws_url:
        try:
            ev, since = update_events_from_backups(ws_url, token, start, end)
            if since:
                lists.append(ev)
                sinces.append(since)
                used.append(f"backups ({len(ev)})")
        except Exception as e:  # noqa: BLE001
            log(f"  ! backups for updates: {e}")
    events = [e for e in merge_update_events(*lists) if start <= e["ts"] < end]
    since = min(sinces) if sinces else None
    return events, since, used


def build_update_stats(events, since, ucfg, *, start, lang, nfmt, mode,
                       n_periods):
    """Turn update events into stat dicts (total card + optional per group)."""
    tr = UPDATE_I18N.get(lang, UPDATE_I18N["en"])
    tz = start.tzinfo

    def series_of(evs):
        series = [0] * n_periods
        for e in evs:
            t = e["ts"].astimezone(tz)
            idx = (t.day if mode == "monthly" else t.month) - 1
            if 0 <= idx < n_periods:
                series[idx] += 1
        return series

    def top_of(evs):
        counts = {}
        for e in evs:
            name, n = counts.get(e["key"], (e["name"], 0))
            counts[e["key"]] = (name, n + 1)
        if not counts:
            return None
        name, n = max(counts.values(), key=lambda x: x[1])
        return (name, n) if n > 1 else None

    since_note = ""
    if since and since > start + dt.timedelta(days=2):
        d = since.astimezone(tz)
        since_note = tr["since"].format(date=f"{d.day}.{d.month}.{d.year}"
                                        if lang in ("de", "nl") else d.date().isoformat())

    by_group = {g: [e for e in events if e.get("group") == g] for g in UPDATE_GROUPS}
    parts = [f"{tr[g]} {len(by_group[g])}" for g in UPDATE_GROUPS if by_group[g]]
    top = top_of(events)
    foot = ", ".join(parts) + "." if parts else ""
    if top:
        foot += " " + tr["top"].format(name=top[0], n=top[1])
    if since_note:
        foot += " " + since_note
    details = {"by_group": {g: len(v) for g, v in by_group.items() if v}}
    if top:
        details["most_updated"] = {"name": top[0], "times": top[1]}

    n = len(events)
    stats = [{
        "id": "update.*",
        "label": ucfg.get("label") or tr["label"],
        "unit": ucfg.get("unit") or tr["unit"],
        "value": n, "decimals": 0,
        "display_value": fmt(n, 0, nfmt),
        "series": series_of(events),
        "footnote": (ucfg.get("footnote") or foot).strip(),
        "details": details,
    }]
    if ucfg.get("split"):
        for g in UPDATE_GROUPS:
            evs = by_group[g]
            if not evs:
                continue
            gt = top_of(evs)
            stats.append({
                "id": f"update.*/{g}",
                "label": tr["g_label"][g],
                "unit": ucfg.get("unit") or tr["unit"],
                "value": len(evs), "decimals": 0,
                "display_value": fmt(len(evs), 0, nfmt),
                "series": series_of(evs),
                "footnote": tr["top"].format(name=gt[0], n=gt[1]) if gt else "",
                "details": ({"most_updated": {"name": gt[0], "times": gt[1]}}
                            if gt else {}),
            })
    return stats


# --------------------------------------------------------------- AI copy
#
# Two ways to get the witty one-liners, picked by `ai_provider`:
#   ai_task   -> Home Assistant's own `ai_task.generate_data` action, so
#                whatever AI the user already set up in HA (OpenAI, Gemini,
#                Anthropic, a local Ollama ...) writes the copy. No extra key.
#   anthropic -> the Claude API directly, with `anthropic_api_key`.
#   auto      -> anthropic if a key is set (keeps existing setups as they
#                were), otherwise ai_task if HA has an AI Task entity.
#   off       -> plain labels.
# Every path sends aggregated numbers only and returns {} on any failure.

AI_PROVIDERS = ("auto", "ai_task", "anthropic", "off")


def copy_prompt(stats, period_label, language="en",
                tone="dry, witty, deadpan", period_kind="yearly") -> str:
    """The copywriting prompt, shared by every provider."""
    # `value` must be unambiguous regardless of the target language: a
    # locale-formatted string like the German "4,343" (= 4.343) reads as
    # "four thousand three hundred forty-three" under the far more common
    # comma-thousands convention, and the model reliably mis-parses it --
    # then writes the wrong magnitude back out in the quip. Plain notation
    # (period as decimal point, never a thousands separator) has only one
    # possible reading.
    facts = [
        {"id": s["id"], "label": s["label"],
         "value": fmt(s["value"], s.get("decimals", 0), "plain_dot"),
         "unit": s.get("unit", ""),
         **({"details": s["details"]} if s.get("details") else {})}
        for s in stats
    ]
    span = "a single month" if period_kind == "monthly" else "a full year"
    ahead = "next month" if period_kind == "monthly" else "next year"
    return (
        f"You write the copy for a 'Home Assistant Wrapped' page covering "
        f"'{period_label}', a Spotify-Wrapped-style review for a smart "
        "home.\n"
        f"This recap covers {span}, so any forward-looking line (the outro) "
        f"should look ahead to {ahead}, not to a year.\n"
        "Each stat's `value` is plain notation: a period is always the "
        "decimal point, there is never a thousands separator, so its exact "
        "magnitude is unambiguous. When you write that number out in "
        f"{language}, use {language}'s normal formatting conventions but "
        "keep the exact magnitude -- do not reinterpret the separator.\n"
        f"Language: {language}. Tone: {tone}. Short and punchy.\n"
        "Write like a person, not a marketing deck or an AI assistant: "
        "plain words, no cringe, no emojis, no exclamation-mark spam, no "
        "em dashes or en dashes (use commas, periods or parentheses), and "
        "skip filler like 'dive in', 'unleash', 'elevate' or 'in a world "
        "where'.\n"
        "Accuracy beats punchlines. The only numbers you may state are the "
        "values given below. Do not compare them with real-world sizes or "
        "distances (mountains, sports fields, marathons and so on), do not "
        "convert units, and do not work out totals, ratios, rates or "
        "frequencies such as 'one every other day'. A sensor may have "
        "recorded only part of the period, so never assume a value covers "
        "all of it. Do not invent causes or events that are not in the "
        "data.\n\n"
        "Some stats carry `details` (a breakdown, the most updated thing "
        "and so on). Use them for colour if they help, the same rules "
        "apply: only state numbers that appear there.\n\n"
        f"Here are the stats for this period as JSON:\n"
        f"{json.dumps(facts, ensure_ascii=False)}\n\n"
        "Respond ONLY with a JSON object, no markdown fences:\n"
        "{\n"
        '  "intro_title": "...", "intro_sub": "...",\n'
        '  "outro_title": "...", "outro_sub": "...",\n'
        '  "cards": { "<id>": {"headline": "...", "quip": "..."} }\n'
        "}\n"
        "headline = short title (max 6 words, without the number), "
        "quip = one deadpan line reacting to the number, with no new figures."
    )


def parse_copy_json(text) -> dict:
    """Pull the JSON object out of a model answer.

    Claude sticks to the format; smaller (local) models like to wrap it in
    fences or a sentence of preamble, so take the outermost {...} span."""
    if isinstance(text, dict):
        return text
    text = str(text or "").replace("```json", "").replace("```", "").strip()
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        raise ValueError("no JSON object in the AI answer")
    data = json.loads(text[a:b + 1])
    if not isinstance(data, dict):
        raise ValueError("AI answer is not a JSON object")
    return data


def claude_copy(stats, period_label, language="en", tone="dry, witty, deadpan",
                api_key=None, period_kind="yearly", log=print):
    """Ask Claude for witty one-liners. Returns {} on any failure.

    `api_key` lets the add-on pass the key from its config; falls back to
    the ``ANTHROPIC_API_KEY`` env var for the CLI path. `period_kind`
    (``yearly``/``monthly``) keeps the intro/outro time scope right -- a
    monthly recap looks ahead to next month, not next year."""
    key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        log("  (no Anthropic API key set, skipping witty copy)")
        return {}
    prompt = copy_prompt(stats, period_label, language, tone, period_kind)
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 4000,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=120,
        )
        r.raise_for_status()
        return parse_copy_json(
            "".join(b.get("text", "") for b in r.json()["content"]))
    except Exception as e:  # noqa: BLE001
        log(f"  (Claude copy failed, using plain labels: {e})")
        return {}


def list_ai_task_entities(ha_url: str, token: str) -> list[str]:
    """IDs of the `ai_task.*` entities HA has (empty if none / unreachable)."""
    try:
        r = requests.get(f"{ha_url.rstrip('/')}/api/states",
                         headers={"Authorization": f"Bearer {token}"},
                         timeout=30)
        r.raise_for_status()
        return sorted(s["entity_id"] for s in r.json()
                      if str(s.get("entity_id", "")).startswith("ai_task.")
                      and s.get("state") != "unavailable")
    except Exception:  # noqa: BLE001
        return []


def _ai_task_call(ha_url, token, prompt, entity_id=None):
    body = {"task_name": "HA Wrapped copy", "instructions": prompt}
    if entity_id:
        body["entity_id"] = entity_id
    r = requests.post(
        f"{ha_url.rstrip('/')}/api/services/ai_task/generate_data"
        "?return_response",
        headers={"Authorization": f"Bearer {token}",
                 "content-type": "application/json"},
        json=body,
        # local models on small hardware can take minutes for a full year
        timeout=300,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    resp = r.json()
    resp = resp.get("service_response", resp) if isinstance(resp, dict) else {}
    return parse_copy_json(resp.get("data", ""))


def ai_task_copy(stats, period_label, language="en",
                 tone="dry, witty, deadpan", *, ha_url, token,
                 entity_id=None, period_kind="yearly", log=print):
    """Let Home Assistant's own AI (`ai_task.generate_data`) write the copy.

    With no `entity_id`, HA uses the default AI Task entity from
    Settings > System > General (AI suggestions). If that isn't set, fall
    back to the first AI Task entity there is. Returns {} on any failure."""
    entity_id = (entity_id or "").strip() or None
    available = list_ai_task_entities(ha_url, token)
    if not entity_id and not available:
        log("  (no AI Task entity in Home Assistant, skipping witty copy)")
        return {}
    prompt = copy_prompt(stats, period_label, language, tone, period_kind)
    try:
        try:
            return _ai_task_call(ha_url, token, prompt, entity_id)
        except RuntimeError:
            # no default AI Task entity set in HA -> pick one ourselves
            if entity_id or not available:
                raise
            log(f"  (no default AI Task entity, using {available[0]})")
            return _ai_task_call(ha_url, token, prompt, available[0])
    except Exception as e:  # noqa: BLE001
        log(f"  (AI Task copy failed, using plain labels: {e})")
        return {}


def resolve_ai_provider(cfg: dict, api_key, ha_url, token) -> str:
    """Turn `ai_provider` (incl. `auto`) into the provider to actually use."""
    want = str(cfg.get("ai_provider") or "auto").strip().lower()
    if want not in AI_PROVIDERS:
        want = "auto"
    if want != "auto":
        return want
    if api_key:
        return "anthropic"
    if cfg.get("ai_task_entity") or list_ai_task_entities(ha_url, token):
        return "ai_task"
    return "off"


def generate_copy(cfg, stats, period_label, *, provider, api_key, ha_url,
                  token, period_kind="yearly", log=print) -> tuple[dict, str]:
    """Run the chosen provider. Returns (copy dict, provider actually used)."""
    lang = cfg.get("language", "en")
    tone = cfg.get("tone", "dry, witty, deadpan")
    if provider == "anthropic":
        return (claude_copy(stats, period_label, lang, tone, api_key=api_key,
                            period_kind=period_kind, log=log), "anthropic")
    if provider == "ai_task":
        return (ai_task_copy(stats, period_label, lang, tone, ha_url=ha_url,
                             token=token, entity_id=cfg.get("ai_task_entity"),
                             period_kind=period_kind, log=log), "ai_task")
    return {}, "off"


# --------------------------------------------------------- social export


def export_summary_png(html_path: Path, out_path: Path, width: int, height: int):
    """Screenshot the .summary recap card as a ready-to-post PNG."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("--export-summary needs Playwright: "
                 "pip install 'ha-wrapped[export]' && playwright install chromium")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.goto(f"file://{html_path.resolve()}")
        page.locator(".summary").scroll_into_view_if_needed()
        page.wait_for_timeout(2500)  # let the fade-up animation settle
        # many stats make the recap taller than the image; zoom it out to fit
        # instead of cutting off the bottom rows
        page.evaluate("""() => {
            // a share image doesn't need the page's own buttons
            for (const el of document.querySelectorAll('.theme,.dots,.dbg-btn,.dbg,.save,.shot'))
                el.style.display = 'none';
            const card = document.querySelector('.summary');
            const h = card.getBoundingClientRect().height;
            if (h > innerHeight) {
                document.documentElement.style.zoom = innerHeight / h;
            }
            card.scrollIntoView({block: 'start', behavior: 'instant'});
        }""")
        page.wait_for_timeout(300)
        page.screenshot(path=str(out_path))
        browser.close()


# ------------------------------------------------------------- main


def fmt(value, decimals, number_format="comma_dot"):
    if value is None:
        return "?"
    decimals = 0 if decimals is None else int(decimals)
    nf = NUMBER_FORMAT_ALIASES.get(number_format, number_format)
    thousands, decimal = NUMBER_FORMATS.get(nf, NUMBER_FORMATS["comma_dot"])
    # build with canonical separators, then swap via placeholders so the
    # source separators never clobber the target ones
    s = f"{value:,.{decimals}f}"
    s = s.replace(",", "\x00").replace(".", "\x01")
    return s.replace("\x00", thousands).replace("\x01", decimal)


def collect_and_render(cfg, *, ha_url, token, ws_url, output=None,
                       debug=False, export_summary=False,
                       summary_size="1080x1080", log=print):
    """Collect the configured stats and render the wrapped HTML.

    The shared engine behind both entry points: the CLI (`main`) and the
    add-on web UI (`server.py`). Connection details come from
    `resolve_connection()`. `log` is a callable for progress lines (the
    add-on captures these for its UI). Returns a result dict with the output
    path, per-entity status, and whether the AI copy was used.
    """
    lang = cfg.get("language", "en")
    nfmt = cfg.get("number_format") or LANG_NUMBER_DEFAULT.get(lang, "comma_dot")
    tz = cfg.get("tz_offset", "+01:00")
    api_key = cfg.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY")

    period = compute_period(cfg, tz)
    mode, year, month = period["mode"], period["year"], period["month"]
    start, end, full_end = period["start"], period["end"], period["full_end"]
    n_periods = period["n_periods"]
    stat_period = "day" if mode == "monthly" else "month"

    # a period still in progress only has data up to "now"; flag it so the
    # page can say "Jan – Jun" / "1.–13." instead of pretending the empty
    # trailing periods are zeros
    partial = end.astimezone(dt.timezone.utc) < full_end.astimezone(dt.timezone.utc)
    # `end` is "now" in UTC for a running period; read its day/month in the
    # wrapped's own offset so the covered range flips at local midnight
    end_local = end.astimezone(start.tzinfo)
    periods_covered = ((end_local.day if mode == "monthly" else end_local.month)
                       if partial else n_periods)

    # --- preflight: report what is configured before touching the network
    n_stats = len(cfg.get("statistics", []))
    n_counts = len(cfg.get("counts", []))
    ucfg = updates_cfg(cfg)
    period_id = f"{year}-{month:02d}" if mode == "monthly" else str(year)
    log(f"HA Wrapped {period_id}: {iso(start)} .. {iso(end)}")
    log(f"  [ OK ] config: {n_stats} statistics, {n_counts} counts"
        + (", updates" if ucfg["enabled"] else ""))
    if n_stats + n_counts == 0 and not ucfg["enabled"]:
        raise ValueError("no 'statistics:' or 'counts:' entries configured.")
    log(f"  [ OK ] {ha_url}: {check_api(ha_url, token)}")
    provider = resolve_ai_provider(cfg, api_key, ha_url, token)
    if provider == "anthropic":
        if api_key:
            log("  [ OK ] AI copy: Claude API (Anthropic key set)")
        else:
            log("  [WARN] AI copy: Claude API chosen, but no key set")
    elif provider == "ai_task":
        ent = cfg.get("ai_task_entity") or "HA default AI Task entity"
        log(f"  [ OK ] AI copy: Home Assistant AI Task ({ent})")
    else:
        log("  [WARN] AI copy: off, plain labels only (set up an AI Task "
            "entity in HA or add an Anthropic key)")

    stats_out = []
    entity_status = []

    # --- numeric long-term statistics
    stat_cfgs = cfg.get("statistics", [])
    if stat_cfgs:
        ids = [s["entity_id"] for s in stat_cfgs]
        log(f"Fetching long-term statistics for {len(ids)} entities ...")
        result = asyncio.run(fetch_statistics(ws_url, token, ids, start, end, stat_period))
        # `delta` needs the counter reading from just before the window,
        # else the first month (or day) of the period is never counted
        baselines = {}
        delta_ids = [s["entity_id"] for s in stat_cfgs
                     if s.get("aggregate") == "delta"]
        if delta_ids:
            pre_start = ((start - dt.timedelta(days=1)).replace(day=1)
                         if stat_period == "month"
                         else start - dt.timedelta(days=1))
            try:
                pre = asyncio.run(fetch_statistics(
                    ws_url, token, delta_ids, pre_start, start, stat_period))
            except Exception as e:  # noqa: BLE001
                log(f"  ! baseline for delta stats failed: {e}")
                pre = {}
            for eid in delta_ids:
                value = baseline_state(pre.get(eid, []), start)
                if value is not None:
                    baselines[eid] = value
        for s in stat_cfgs:
            rows = rows_between(result.get(s["entity_id"], []), start, full_end)
            total, series = reduce_stat(rows, s.get("aggregate", "sum"),
                                        baselines.get(s["entity_id"]))
            if debug:
                agg = s.get("aggregate", "sum")
                log(f"  [debug] {s['entity_id']} (aggregate={agg}, "
                    f"{len(rows)} rows):")
                for r in rows:
                    ts = r.get("start")
                    if isinstance(ts, (int, float)):  # HA sends epoch ms
                        ts = dt.datetime.fromtimestamp(
                            ts / 1000, _tzinfo(tz)).date().isoformat()
                    log(f"    start={ts} state={r.get('state')} "
                        f"sum={r.get('sum')} change={r.get('change')}")
                if s["entity_id"] in baselines:
                    log(f"    baseline state={baselines[s['entity_id']]}")
                log(f"    -> raw total={total} series={series}")
            if total is None:
                log(f"  ! no data for {s['entity_id']}")
                entity_status.append({"id": s["entity_id"],
                                      "kind": "statistics",
                                      "status": "no data"})
                continue
            unit_word = "days" if mode == "monthly" else "months"
            entity_status.append({"id": s["entity_id"], "kind": "statistics",
                                  "status": f"ok ({len(rows)} {unit_word})"})
            scale = s.get("scale") or 1.0
            total *= scale
            series = [v * scale for v in series]
            label = s.get("label") or s.get("entity_id", "?")
            stats_out.append({
                "id": s["entity_id"],
                "label": label,
                "unit": s.get("unit", ""),
                "value": total,
                "decimals": s.get("decimals", 0),
                "display_value": fmt(total, s.get("decimals", 0), nfmt),
                "series": series,
                "footnote": s.get("footnote", ""),
            })
            log(f"  {label}: {total:.1f} {s.get('unit','')}")

    # --- state-change counts
    for c in cfg.get("counts", []):
        entity_ids = c["entity_id"]
        ids_list = entity_ids if isinstance(entity_ids, list) else [entity_ids]
        ids_label = ", ".join(ids_list)
        log(f"Counting {ids_label} -> '{c['to_state']}' ...")
        try:
            n, series = fetch_count(ha_url, token, ids_list, c["to_state"],
                                    start, end, n_periods,
                                    "day" if mode == "monthly" else "month")
        except Exception as e:  # noqa: BLE001
            log(f"  ! failed: {e}")
            entity_status.append({"id": ids_label, "kind": "counts",
                                  "status": f"error: {e}"})
            continue
        entity_status.append({"id": ids_label, "kind": "counts",
                              "status": f"ok ({n} events)" if n
                              else "no events"})
        scale = c.get("scale") or 1.0
        value = n * scale
        label = c.get("label") or ids_label
        stats_out.append({
            "id": ids_label,
            "label": label,
            "unit": c.get("unit", "x"),
            "value": value,
            "decimals": c.get("decimals", 0),
            "display_value": fmt(value, c.get("decimals", 0), nfmt),
            "series": [v * scale for v in series],
            "footnote": c.get("footnote", ""),
        })
        log(f"  {label}: {n} events")

    # --- installed updates (Core, OS, Supervisor, apps, HACS, devices)
    if ucfg["enabled"]:
        log("Collecting installed updates ...")
        events, since, used = collect_update_events(
            cfg, ucfg, ha_url, token, ws_url, start, end, log=log)
        if not used:
            log("  ! no source for update history (no ledger, recorder or "
                "backups)")
            entity_status.append({"id": "updates", "kind": "updates",
                                  "status": "no data"})
        else:
            ustats = build_update_stats(events, since, ucfg, start=start,
                                        lang=lang, nfmt=nfmt, mode=mode,
                                        n_periods=n_periods)
            stats_out.extend(ustats)
            entity_status.append({"id": "updates", "kind": "updates",
                                  "status": f"ok ({len(events)} updates; "
                                            + ", ".join(used) + ")"})
            log(f"  {ustats[0]['label']}: {len(events)} "
                f"(sources: {', '.join(used)})")
            if debug:
                for e in events:
                    log(f"    [debug] {e['ts'].isoformat()} {e['key']} "
                        f"{e['from']} -> {e['to']} ({e['src']})")

    if not stats_out:
        raise ValueError("No stats collected, nothing to render.")

    # --- partial period: drop the not-yet-happened trailing months/days so
    # their zeros don't read as a real cliff in the charts
    if partial:
        for s in stats_out:
            if s["series"]:
                s["series"] = s["series"][:periods_covered]

    # range label + chart axis labels: bare year / month name for a
    # complete period, "Jan – Jun 2025" / "1.–13. May 2025" while in progress
    month_names = MONTHS.get(lang, MONTHS["en"])
    if mode == "monthly":
        period_labels_full = [str(d) for d in range(1, n_periods + 1)]
        if partial:
            period_label = f"1.–{periods_covered}. {month_names[month - 1]} {year}"
        else:
            period_label = f"{month_names[month - 1]} {year}"
    else:
        period_labels_full = month_names
        period_label = (f"{month_names[0]} – {month_names[periods_covered - 1]} "
                        f"{year}") if partial else str(year)
    period_labels = period_labels_full[:periods_covered]

    # --- copywriting
    log("Generating copy ...")
    copy, provider = generate_copy(
        cfg, stats_out, period_label, provider=provider, api_key=api_key,
        ha_url=ha_url, token=token, period_kind=mode, log=log)
    cards_copy = copy.get("cards", {})
    for s in stats_out:
        cc = cards_copy.get(s["id"], {})
        s["headline"] = cc.get("headline", s["label"])
        s["quip"] = cc.get("quip", "")

    # intro_sub / outro_title come in a yearly and a monthly flavour -- the
    # "see you next year" line only makes sense for a yearly wrapped, a
    # monthly one says "next month". The right one is picked by `mode` below.
    i18n = {
        "en": {"scroll": "scroll", "trend": "trend",
               "theme": "light / dark",
               "intro_sub": {"yearly": "What your home got up to this year.",
                             "monthly": "What your home got up to this month."},
               "outro_title": {"yearly": "See you next year.",
                               "monthly": "See you next month."},
               "summary_title": "The Recap",
               "generated_by": "Generated by Home Assistant",
               "save_image": "Save story image", "save_share": "Share",
               "save_download": "Download", "save_close": "Close",
               "save_hint": "On a phone: press and hold the image to save it."},
        "de": {"scroll": "scrollen", "trend": "Verlauf",
               "theme": "Hell / Dunkel",
               "intro_sub": {"yearly": "Was dein Zuhause dieses Jahr so getrieben hat.",
                             "monthly": "Was dein Zuhause diesen Monat so getrieben hat."},
               "outro_title": {"yearly": "Bis nächstes Jahr.",
                               "monthly": "Bis nächsten Monat."},
               "summary_title": "Die Bilanz",
               "generated_by": "Erstellt mit Home Assistant",
               "save_image": "Als Story-Bild speichern", "save_share": "Teilen",
               "save_download": "Herunterladen", "save_close": "Schließen",
               "save_hint": "Am Handy: Bild gedrückt halten, um es zu speichern."},
        "fr": {"scroll": "défiler", "trend": "tendance",
               "theme": "clair / sombre",
               "intro_sub": {"yearly": "Ce que votre maison a fait cette année.",
                             "monthly": "Ce que votre maison a fait ce mois-ci."},
               "outro_title": {"yearly": "À l'année prochaine.",
                               "monthly": "Au mois prochain."},
               "summary_title": "Le récap",
               "generated_by": "Généré par Home Assistant",
               "save_image": "Enregistrer en image story", "save_share": "Partager",
               "save_download": "Télécharger", "save_close": "Fermer",
               "save_hint": "Sur mobile : appuie longuement sur l'image pour l'enregistrer."},
        "es": {"scroll": "desplázate", "trend": "tendencia",
               "theme": "claro / oscuro",
               "intro_sub": {"yearly": "Lo que hizo tu casa este año.",
                             "monthly": "Lo que hizo tu casa este mes."},
               "outro_title": {"yearly": "Hasta el año que viene.",
                               "monthly": "Hasta el mes que viene."},
               "summary_title": "El resumen",
               "generated_by": "Generado por Home Assistant",
               "save_image": "Guardar como imagen de historia", "save_share": "Compartir",
               "save_download": "Descargar", "save_close": "Cerrar",
               "save_hint": "En el móvil: mantén pulsada la imagen para guardarla."},
        "it": {"scroll": "scorri", "trend": "andamento",
               "theme": "chiaro / scuro",
               "intro_sub": {"yearly": "Cosa ha combinato casa tua quest'anno.",
                             "monthly": "Cosa ha combinato casa tua questo mese."},
               "outro_title": {"yearly": "Al prossimo anno.",
                               "monthly": "Al prossimo mese."},
               "summary_title": "Il riepilogo",
               "generated_by": "Generato da Home Assistant",
               "save_image": "Salva come immagine storia", "save_share": "Condividi",
               "save_download": "Scarica", "save_close": "Chiudi",
               "save_hint": "Sul telefono: tieni premuta l'immagine per salvarla."},
        "nl": {"scroll": "scroll", "trend": "trend",
               "theme": "licht / donker",
               "intro_sub": {"yearly": "Wat je huis dit jaar heeft uitgespookt.",
                             "monthly": "Wat je huis deze maand heeft uitgespookt."},
               "outro_title": {"yearly": "Tot volgend jaar.",
                               "monthly": "Tot volgende maand."},
               "summary_title": "De samenvatting",
               "generated_by": "Gegenereerd door Home Assistant",
               "save_image": "Opslaan als story-afbeelding", "save_share": "Delen",
               "save_download": "Downloaden", "save_close": "Sluiten",
               "save_hint": "Op je telefoon: houd de afbeelding ingedrukt om hem op te slaan."},
        "pt": {"scroll": "rolar", "trend": "tendência",
               "theme": "claro / escuro",
               "intro_sub": {"yearly": "O que a sua casa fez este ano.",
                             "monthly": "O que a sua casa fez este mês."},
               "outro_title": {"yearly": "Até para o ano.",
                               "monthly": "Até ao próximo mês."},
               "summary_title": "O resumo",
               "generated_by": "Gerado pelo Home Assistant",
               "save_image": "Salvar como imagem de story", "save_share": "Compartilhar",
               "save_download": "Baixar", "save_close": "Fechar",
               "save_hint": "No celular: mantenha a imagem pressionada para salvá-la."},
    }.get(lang, None) or {
        "scroll": "scroll", "trend": "trend", "jan": "Jan", "dec": "Dec",
        "theme": "light / dark",
        "intro_sub": "", "outro_title": f"Wrapped {period_label}",
        "summary_title": "Recap",
        "generated_by": "Generated by Home Assistant",
        "save_image": "Save story image", "save_share": "Share",
        "save_download": "Download", "save_close": "Close",
        "save_hint": "On a phone: press and hold the image to save it."}
    # collapse the yearly/monthly flavour down to the active period's string
    for _k in ("intro_sub", "outro_title"):
        _v = i18n.get(_k)
        if isinstance(_v, dict):
            i18n[_k] = _v.get(mode) or _v.get("yearly") or ""
    i18n["months"] = month_names

    payload = {
        "year": year,
        "lang": lang,
        "house": cfg.get("house_name", "My Home"),
        "theme": cfg.get("theme", "auto"),
        "period_label": period_label,
        "period": {"mode": mode, "labels": period_labels},
        "i18n": i18n,
        "intro_title": copy.get("intro_title", f"Wrapped {period_label}"),
        "intro_sub": copy.get("intro_sub", i18n["intro_sub"]),
        "outro_title": copy.get("outro_title", i18n["outro_title"]),
        "outro_sub": copy.get("outro_sub", ""),
        "stats": stats_out,
        # self-debug info, shown in the page's status panel
        "meta": {
            "generated_at": dt.datetime.now().astimezone()
                              .isoformat(timespec="seconds"),
            "range": [iso(start), iso(end)],
            "ai_copy": bool(copy),
            "ai_provider": provider if copy else "off",
            "entities": entity_status,
        },
    }

    # --- render
    template = find_template().read_text()
    token_str = '"__WRAPPED_DATA__"'
    if token_str not in template:
        token_str = "__WRAPPED_DATA__"
    html = template.replace(token_str,
                            json.dumps(payload, ensure_ascii=False))
    default_name = (f"ha_wrapped_{year}-{month:02d}.html" if mode == "monthly"
                    else f"ha_wrapped_{year}.html")
    out = Path(output or default_name)
    out.write_text(html)

    ok = sum(1 for e in entity_status if e["status"].startswith("ok"))
    log(f"Status: {ok}/{len(entity_status)} entities delivered data, "
        f"AI copy: {'generated' if copy else 'fallback labels'}")
    log(f"Done -> {out.resolve()}")

    png_out = None
    if export_summary:
        try:
            w, h = (int(x) for x in summary_size.lower().split("x", 1))
        except ValueError:
            raise ValueError(f"summary size must be WIDTHxHEIGHT, "
                             f"got {summary_size!r}")
        png_out = out.with_name(out.stem + "_summary.png")
        log(f"Exporting recap card ({w}x{h}) ...")
        export_summary_png(out, png_out, w, h)
        log(f"Done -> {png_out.resolve()}")

    return {
        "output": str(out.resolve()),
        "summary_png": str(png_out.resolve()) if png_out else None,
        "entities": entity_status,
        "ai_copy": bool(copy),
        "ai_provider": provider if copy else "off",
        "period_label": period_label,
        "ok": ok,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--output", default=None)
    ap.add_argument("--export-summary", action="store_true",
                     help="also export the recap card as a PNG, ready for "
                          "social media (needs Playwright; "
                          "pip install 'ha-wrapped[export]')")
    ap.add_argument("--summary-size", default="1080x1080",
                     help="WIDTHxHEIGHT for --export-summary "
                          "(default 1080x1080; use 1080x1920 for a 9:16 "
                          "story format)")
    ap.add_argument("--debug", action="store_true",
                     help="dump the raw statistics rows (start/state/sum/"
                          "change) and the computed series per entity, to "
                          "sanity-check the numbers")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text())
    ha_url, token, ws_url = resolve_connection(cfg)
    src = ("Supervisor proxy" if os.environ.get("SUPERVISOR_TOKEN")
           else "env HA_TOKEN" if os.environ.get("HA_TOKEN")
           else "config 'token:'")
    print("Preflight:")
    print(f"  [ OK ] config: {args.config}")
    print(f"  [ OK ] HA token: via {src}")
    try:
        collect_and_render(cfg, ha_url=ha_url, token=token, ws_url=ws_url,
                           output=args.output, debug=args.debug,
                           export_summary=args.export_summary,
                           summary_size=args.summary_size)
    except (ValueError, RuntimeError) as e:
        sys.exit(f"  [FAIL] {e}")


if __name__ == "__main__":
    main()
