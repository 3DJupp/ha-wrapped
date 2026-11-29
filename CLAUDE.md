# CLAUDE.md

## Project

HA Wrapped: a Spotify-Wrapped-style year review for Home Assistant.
`wrapped.py` pulls a year of stats from an HA instance, optionally generates
witty copy (via HA's own AI Task or the Anthropic API), and renders a
self-contained HTML story from `template.html`. It ships two ways: a
CLI/Docker one-liner, and a dedicated Home Assistant **app** (`ha_wrapped/`)
with an Ingress UI. HA renamed add-ons to apps in 2026.2; user-facing text
says "app", while code, manifest keys and HA APIs keep their add-on names
(`hassio.addon_stdin`, `supervisor_add_addon_repository`, ...).

## File map

- `wrapped.py` — collector + renderer engine. `collect_and_render(cfg, ...)`
  is the shared core behind both entry points (CLI `main()` and the add-on
  `server.py`); `resolve_connection(cfg)` returns `(ha_url, token, ws_url)`
  — the Supervisor proxy when `SUPERVISOR_TOKEN` is set (add-on), else
  `ha_url`+`HA_TOKEN` (CLI). `fetch_statistics`/`list_statistic_ids` take a
  full `ws_url`.
- `ha_wrapped/` — the Home Assistant add-on. `config.yaml` is the add-on
  manifest (`ingress: true`, `homeassistant_api: true`, minimal options
  schema), `server.py` is the aiohttp Ingress server (config UI with live
  entity pickers, `/api/generate` runs the engine in a worker thread since
  it spins up its own asyncio loop, `/view`+`/download` serve the result),
  auto-generation: `scheduler()` ticks every 10 min (and on config save),
  `run_auto_due()` renders the latest completed month/year per
  `auto_generate`, tracked in `/data/auto_state.json` (`m:YYYY-MM`/`y:YYYY`
  done, `_fail` retries with backoff, `_last` for the sensor, which is
  re-pushed each tick because REST-set states vanish on Core restart).
  `stdin: true` + `stdin_reader()`/`run_command()` let HA automations
  trigger runs via `hassio.addon_stdin` (JSON-encoded input, not always
  newline-terminated). `RUN_LOCK` serializes all generate paths.
  `/api/status` feeds the UI's next/last-run line.
  `Dockerfile`/`build.yaml`/`run.sh` build it (engine installed from git via
  the `HA_WRAPPED_REF` build arg), `DOCS.md`/`CHANGELOG.md` are add-on docs.
  `icon.png` (256x256) + `logo.png` (600x150) are the store/sidebar art (a
  blue bar-chart mark). `repository.yaml` (repo root) marks the repo as an
  add-on repository.
- `template.html` — HTML/CSS/JS template. The quoted token
  `"__WRAPPED_DATA__"` is replaced with a JSON payload at render time
  (quoted so the raw template stays valid JS and can self-diagnose).
  Keep it dependency-free and self-contained (Google Fonts is the only
  external resource).
- `pyproject.toml` — packaging for `uvx`/`pipx` one-liner runs; installs
  `template.html` to `<prefix>/share/ha-wrapped/` (see `find_template()`).
- `Dockerfile` — one-liner container run; `/data` is the work dir for
  `config.yaml` and the output file.
- `config.example.yaml` — documented example config. Real configs are
  `config.yaml` (gitignored).
- `docs/index.html` — pre-rendered demo with sample data, served via
  GitHub Pages (Settings: branch `main`, folder `/docs`) at
  https://3djupp.github.io/ha-wrapped/. Its payload carries `demo: true`,
  which makes `template.html` rewrite the sample year in every *string*
  (labels, quips, dates) to the visitor's current year at load time, so
  the demo never looks stale. Keep `demo: true` when re-rendering.
- `docs/screenshot.png` — README hero, 480x860 @2x of the first stat card.
- `docs/settings-overview.png` (EN, dark), `docs/settings-entry.png` (DE,
  light, a total opened with More options), `docs/settings-push.png` (EN,
  dark, Schedule card) and `docs/settings-phone.png` (DE, light, 390x844)
  — config-UI shots in the README's Configuration table. Regenerate on
  notable UI changes (see Verifying changes).

## Architecture notes

- `compute_period(cfg, tz)` resolves the time window: `period: yearly`
  (default, `year:`) or `period: monthly` (`year:`/`month:`, defaults to
  the month that just ended). Returns start/end/full_end, the mode, and
  `n_periods` (12 for yearly, days-in-month for monthly) — this drives
  both data paths below plus the partial-period trimming and the output
  filename (`ha_wrapped_<year>.html` vs `ha_wrapped_<year>-<month>.html`).
- Two data paths, both optional per config:
  - `statistics:` entries -> `recorder/statistics_during_period` over the
    HA WebSocket API, `"month"` period for yearly / `"day"` period for
    monthly. `reduce_stat()` collapses rows; `sum` aggregates use
    cumulative-sum deltas, `delta` uses `last_state - first_state` for
    absolute/lifetime counters (e.g. a coffee machine's total brew count
    — don't use `sum` for those, it adds the raw readings together).
    `delta` fetches one extra period before `start` as a baseline (each
    row's `state` is the reading at the *end* of its period), otherwise
    the first month/day would be lost.
  - `counts:` entries -> REST `/api/history/period` with
    `minimal_response&no_attributes`; counts transitions INTO `to_state`.
    `entity_id` may be a list — counts and the per-period series are
    summed across all of them (e.g. several shutters as one stat).
    `fetch_count()` buckets by day-of-month (monthly) or month (yearly),
    in the wrapped's own offset (HA returns UTC). The first history row is
    the state at `start` (a baseline), not a counted transition.
- Payload contract for the template: see `payload = {...}` in `main()`.
  Each stat: `id, label, unit, value, decimals, display_value,
  series[n_periods], headline, quip, footnote`. `decimals` is the raw
  precision behind `display_value` (unused by the template, but needed by
  `claude_copy()` to hand Claude an unambiguous plain-notation number rather
  than the locale-formatted string -- see the Claude copy note below). UI
  strings live in `payload.i18n`;
  `payload.theme` (`auto|dark|light`) sets the default theme;
  `payload.period_label` is the human-readable range (`"2025"`,
  `"Jan – Jun 2025"`, `"May 2025"`, `"1.–13. May 2025"`);
  `payload.period` is `{mode: "yearly"|"monthly", labels: [...]}` with one
  chart-axis label per series entry (month names or day numbers), used by
  `chart()` in `template.html`; `payload.meta` (generated_at, range,
  ai_copy, entities[]) feeds the on-page status panel. The template must
  degrade gracefully when `theme`/`meta`/`period` are missing.
- AI copy providers: `ai_provider` = `auto` (default) | `ai_task` |
  `anthropic` | `off`, resolved by `resolve_ai_provider()` and run by
  `generate_copy()`. `auto` = anthropic if a key is set (keeps existing
  setups unchanged), else ai_task if HA has an `ai_task.*` entity (or
  `ai_task_entity` is set), else off. `ai_task_copy()` POSTs
  `/api/services/ai_task/generate_data?return_response` with the shared
  `copy_prompt()`; no `entity_id` = HA's preferred AI Task entity, and if
  that call fails (none set) it retries once with the first `ai_task.*`
  entity. `parse_copy_json()` takes the outermost `{...}` so local models'
  fences/preamble don't break it. Timeout 300 s for slow local models. The
  provider used lands in `payload.meta.ai_provider` and the result dict.
  The app UI has a provider dropdown + an AI Task entity dropdown fed from
  `api/entities` (domain `ai_task`), and hides fields that don't apply.
- Push notification (`server.py`): `notify_enabled`, `notify_day`/
  `notify_month`/`notify_time` (default 1.12. 18:00), `notify_targets`
  (notify service names, `notify.` prefix optional), optional
  `notify_title`/`notify_message` with `{year}`/`{house}` (defaults in
  `NOTIFY_TEXT`, mirrored as placeholders in the UI's `NOTIFY_DEFAULTS`).
  `run_notify_due()` runs on each scheduler tick: on the day it
  `_run_one()`s the current year (January -> previous year,
  `notify_year()`), then `send_push()` to every target with
  `data.url`/`clickAction` = `notify_url()` = `/app/<slug>/wrapped`. The
  Companion app only follows frontend routes (a `/local/...` file does
  nothing). HA's app panel (`ha-panel-app`, generic `/app/<slug>` works
  without a sidebar entry) passes the route tail to the Ingress page via
  postMessage once the page sends `home-assistant/subscribe-properties`;
  INDEX_HTML listens for `home-assistant/properties` and calls
  `openWrapped()` when `route.path` is `/wrapped` (or `/view`). Once per year
  (`n:YYYY` in AUTO_STATE), retried with `_retry_wait` backoff on failure
  (`_fail["n:YYYY"]`, surfaced as `push_error` in `/api/status`, kept out of
  `failing`), skipped after `NOTIFY_WINDOW` (3 days). `api/notify_services`
  lists notify services for the multi-select combo (`comboField(...,
  "notify")` appends comma-separated), `api/notify_test` sends immediately
  with the posted form values, no render.
- Story image (`template.html`): `prepareStory()` builds the PNG once in the
  background (on `load` + idle, after `document.fonts.ready` or 4 s) and
  caches the promise; the recap card's `#save-story` button only awaits it.
  `drawStory()` (sync) paints a 1080x1920 PNG on a canvas straight from
  `DATA` (dark palette, up to 10 stats, 1 or 2 columns, mini bar charts), no
  library. Preview overlay `.shot` with Web Share (files) when available,
  else a download link; a press-and-hold hint for WebViews. Strings
  `save_image`/`save_share`/`save_download`/`save_close`/`save_hint` live in
  the engine `i18n` dict. `export_summary_png()` hides `.save`/`.shot`.
- Claude copy: `claude_copy()` sends aggregated numbers only (never raw
  history) and expects strict JSON back; any failure falls back to plain
  labels. Model: `claude-sonnet-4-6`. `language`, `tone` and
  `period_label` come from config/`compute_period()`. Each fact's `value`
  is formatted `plain_dot` (period decimal point, never a thousands
  separator) regardless of the page's own `number_format` -- a
  locale-formatted string like the German "4,343" (= 4.343) is genuinely
  ambiguous to the model (it reads as 4,343 under the comma-thousands
  convention) and it will misreport the magnitude in the quip. The prompt
  tells Claude to reformat that unambiguous number for `language` itself,
  not to re-derive it from a pre-formatted string.
- Auth via env: `HA_TOKEN` (required), `ANTHROPIC_API_KEY` (optional; the
  AI Task path needs no extra key, it reuses the HA token).
- Recap card: the last `.summary` section in `template.html` renders a
  compact grid of every stat (`display_value` + `unit` + `headline`),
  built for screenshots/social sharing. `--export-summary` (in `main()`)
  uses `export_summary_png()` to screenshot just that card via Playwright;
  `--summary-size WIDTHxHEIGHT` controls the output (default `1080x1080`,
  use `1080x1920` for a 9:16 story); if the recap is taller than that it is
  zoomed out to fit, and the page chrome (theme/dots/status buttons) is
  hidden. Uses the same payload as the rest of the page — no new fields.
  The grid is two columns; with an odd stat count the last tile spans both
  (number left, chart right).
- Accents: 12 hues (`--acc0..--acc11`, dark + darker light-theme variants,
  defined in all three theme blocks). Stat `i` uses `accOf(i)` = `(i+1)%12`
  on both its card and its recap tile; `acc0` (green) belongs to the intro.

## Conventions

- Repo language is English; generated output language is a config option.
- No personal data in the repo: no real entity IDs, hostnames, names, or
  real consumption numbers. Demo data is invented.
- Number formatting is manual (`fmt()`), not locale-dependent, so output
  is reproducible on any system. `number_format` is named after how the
  number looks, not after a country: `comma_dot` (1,234.5), `dot_comma`
  (1.234,5), `space_comma` (1 234,5), `plain_dot` (1234.5). Legacy `en`/`de`
  still resolve via `NUMBER_FORMAT_ALIASES`; the add-on UI migrates them.
- Languages: en, de, fr, es, it, nl, pt. Adding one means month names +
  output strings in `wrapped.py` (`MONTHS`, the `i18n` dict) **and** the
  full UI string set in `server.py`'s `I18N` (all keys, every language —
  the add-on UI is fully translated and switches live on the language
  dropdown). Keep new copy short and natural.

### Add-on versioning

- Bump `ha_wrapped/config.yaml` `version:` by a **0.0.1 patch each release**
  (e.g. 1.0.0 -> 1.0.1 -> 1.0.2), and add a matching `CHANGELOG.md` heading.
  No minor/major jumps unless the owner explicitly asks. The Home Assistant
  store reads `main` and compares this version against what's installed, so
  the bump must reach `main` for an update to show.
- **Set `ENGINE_CACHE_BUST` in `ha_wrapped/build.yaml` to the same version
  on every release.** The image installs the engine from the moving `main`
  branch, so without this Docker reuses the cached `pip install` layer and an
  update ships stale `wrapped.py`/`template.html` while advertising the new
  version. The bust token must change for the engine layer to rebuild — keep
  it in lock-step with `config.yaml` `version:`.

### Look & voice (owner preferences)

- The **add-on config UI matches Home Assistant**: HA blue (`#03a9f4`)
  accent, HA-flavoured light/dark surfaces, native dropdowns themed (not
  white). No violet, no gift emoji — `ha_wrapped/icon.png` + `logo.png` are
  a blue bar-chart mark, `panel_icon` is `mdi:chart-box`. The *generated
  wrapped page* keeps its Spotify-green look on purpose (it's the homage);
  only the config UI tracks HA.
- **Voice:** generated copy and UI text avoid the over-polished AI register
  and em/en dashes (the Claude prompt says so explicitly). Date ranges
  (`Jan – Jun 2025`) keep the en-dash — that's typography, not flourish.
- Keep `wrapped.py` stdlib + `websockets`/`pyyaml`/`requests` only.
  Playwright is an optional extra (`pyproject.toml` `[export]`), lazily
  imported only inside `export_summary_png()` for `--export-summary`.

## Verifying changes

- `python3 -m py_compile wrapped.py`
- Re-render the demo after template changes: `python3 tools/render_demo.py`.
  It takes the sample payload from `docs/index.html` (`let DATA =`), keeps
  `demo: true`, renders it into `template.html` and adds the demo-only
  extras: SEO/social `<head>` tags (title, description, canonical, Open
  Graph/Twitter with `docs/og.png`, JSON-LD SoftwareApplication) and the
  fixed "Get it for your Home Assistant" link to the repo. Generated user
  wrapped pages never get these; keep them out of `template.html`.
- `docs/` also holds files search engines fetch, do not delete or rename
  them: `google785be0fbad25f98e.html` (Search Console ownership for the
  URL-prefix property https://3djupp.github.io/ha-wrapped/), the IndexNow key
  `4b9af3c0c1ce51405a0eb77fac7d759f.txt` (submit with
  `keyLocation=https://3djupp.github.io/ha-wrapped/<key>.txt`, it only covers
  URLs under /ha-wrapped/), `sitemap.xml` (bump `lastmod` when the demo
  changes), and `og.png` (1200x630 social preview).
- Regenerate `docs/screenshot.png` with Playwright after visual changes:
  480x860 viewport, deviceScaleFactor 2, scroll to `.card` index 1, wait
  ~2.5s for the odometer animation.
- The app config UI (`INDEX_HTML` in `server.py`) is built like an HA
  settings page: `.card` with an `h2`, `.row` = `.info` (`.name` + `.desc`)
  left and `.ctl` right (stacks under 600px), `.actions` footer per card,
  HA filled fields, `.switch` checkbox, `.fab` Save that appears on the
  first edit (`markDirty()`). Totals/Events entries are `makeItem()`
  collapsibles: `.item-head` (title = name or entity) and `.item-body` with
  the `.f[data-k]` fields `readRows()` collects; scale/decimals/footnote sit
  in a `details.more`. Copy is plain and user-facing (see `I18N`): no
  config keys like `to_state`/`aggregate` in labels, no em dashes, no
  emoji or check marks, sentence case. Keep it that way.
- **After any notable add-on UI change, regenerate the config-UI
  screenshots** (the four `docs/settings-*.png`). Recipe: extract
  `INDEX_HTML` from `server.py`, stub `window.fetch` so `api/config`,
  `api/status`, `api/entities`, `api/notify_services` return a small sample
  config (two totals, one event, push on) in the target language + a
  matching `number_format`. Playwright at 1000px wide, deviceScaleFactor 2
  (phone: 390x844 @3), `colorScheme` per shot; element screenshots of the
  card (overview = clip from the top to the end of the second card). Run
  with `LANG=en_GB.UTF-8` so the time field shows 18:00, not 06:00 PM, and
  wait ~400 ms after opening an entry (the chevron animates). No full-page
  shots: they're too tall for the README.

## Open ideas (not commitments)

- Chunked monthly history queries for `counts` on large recorder DBs.
- `min`/`count_distinct_days` aggregates; "busiest day" stat.
