# Changelog

## 1.0.18

- **New: Updates.** How many updates your home installed, month by month:
  Home Assistant Core, OS, Supervisor, apps, HACS and device firmware, with
  the one that got updated most often. Switch it on in the new *Updates*
  card. *One page per kind* adds a page for each of them.
- Home Assistant keeps no update log, so the app now notes the installed
  version of every update entity every 10 minutes. For the time before
  that it uses the history and your backups.

## 1.0.17

- **Fixed: *Counter difference* still missed the first month** (or day, for a
  monthly wrapped). Home Assistant also returns the first period when asked
  for the time before it, and that reading was used as the starting point.
- **Fixed: a finished month or year also counted the first day or month
  after it**, for every calculation.
- A sensor that only began recording during the period now counts its first
  month or day too.
- The AI copy may no longer make up comparisons or do its own maths.

## 1.0.16

- **Settings page rebuilt to look and work like Home Assistant's own.**
  Cards with settings rows (name and a short description on the left, the
  control on the right), HA's filled fields and switch, and a Save button
  that only shows up when something changed.
- Plain words instead of technical ones: *Totals* and *Events* instead of
  statistics and counts, *Calculation* (Total, Average, Highest value,
  Counter difference) instead of `aggregate`, *Counts when it turns*
  instead of `to_state`, *Multiply by* instead of `scale`.
- Each total and event is one line you can open; *More options* keeps the
  rarely used fields out of the way. Generate, Open and Download sit in a
  *Your wrapped* card at the top, with the last and next runs.
- The time zone offset and the dashboard and automation hints moved to
  *Advanced*. Shorter texts everywhere, all seven languages.

## 1.0.15

- **Fixed: tapping the push did nothing useful.** It pointed at a file
  (`/local/...`), and the Companion app only opens Home Assistant pages. It
  now opens the app's own page (`/app/<slug>/wrapped`), which shows the
  wrapped straight away. Works even when the app isn't in the sidebar.
- **Story image is ready the moment you tap.** The picture is now built in
  the background as soon as the page has loaded, instead of after the tap.

## 1.0.14

- **Push notification for Wrapped season.** New *Push notification*
  section: pick the day (default 1 December), the time and one or more
  notify services. On that day the app renders the year so far and sends
  "Your 2026 at home is ready"; tapping it in the Companion app opens the
  wrapped. Title and text are optional (`{year}`, `{house}`). **Send test**
  sends it right away. A day in January announces the year that just ended.
  The status line shows when the next push goes out.
- **Save story image.** The recap card has a new button that turns the
  recap into a 1080×1920 PNG for Instagram or WhatsApp stories, drawn right
  in the browser. Share sheet on phones, download everywhere else.

## 1.0.13

- **Witty AI copy without an extra API key.** HA Wrapped can now let
  Home Assistant's own AI write the one-liners, through the AI Task
  (`ai_task.generate_data`). Whatever you set up in HA works: OpenAI,
  Google Gemini, Anthropic, or a local model via Ollama. New **Witty AI
  copy** setting: *automatic* (default), *Home Assistant AI Task*,
  *Claude API* or *off*, plus an optional **AI Task entity** picker.
  *automatic* keeps an existing Anthropic key in charge, so nothing changes
  for current setups; without a key it now uses the AI Task if there is one.
- Answers from smaller models that wrap the JSON in chatter or code fences
  are now understood instead of falling back to plain labels.
- The page's ⓘ panel and the log show which AI wrote the copy.
- Home Assistant calls add-ons **apps** since 2026.2. Docs, store name and
  description follow suit.

## 1.0.12

- **More colors.** The wrapped page now rotates through 12 accent colors
  instead of 6, so up to 12 stats each get their own. A stat's card and its
  recap tile now share the same color (they used to be off by one).
- **Recap with an odd number of stats** no longer leaves a hole: the last
  tile spans the full width, number on the left, chart on the right.
- `--export-summary` scales the recap down to fit the image when there are
  many stats, instead of cutting off the bottom rows, and leaves the page
  buttons out of the picture.
- Fixed: `aggregate: delta` missed the first month (or day, for a monthly
  wrapped). It now reads the counter from just before the period as the
  starting point.
- The witty copy request has more room, so many stats no longer risk a cut
  off answer and a silent fallback to plain labels.

## 1.0.11

- **Auto-generate is now dependable and visible.** The config page shows
  when the next automatic run is due, how the last run went and, if a run
  failed, the error and that it will be retried. `sensor.ha_wrapped_last_run`
  gains `next_run`, `auto_generate` and `error` attributes, and it no longer
  disappears after a Home Assistant restart (the add-on re-publishes it).
- The scheduler now checks every 10 minutes instead of once an hour counted
  from whenever the add-on started, waits 30 minutes past midnight on the 1st
  so the last hour of the month is in the statistics, and re-checks the
  moment you save the config. A failed run is retried hourly (6-hourly after
  six failures) instead of silently every hour forever.
- Fixed: an unexpected engine exit during an automatic run could stop the
  whole add-on. Manual, automatic and triggered runs no longer overlap.
- **New: trigger a run from an automation.** The add-on accepts commands via
  the `hassio.addon_stdin` action (`generate`, `monthly`, `yearly`,
  `this_month`, `this_year`, or `{"period": ..., "year": ..., "month": ...}`),
  so any schedule HA can express works: weekly, daily refreshes of the
  current month, after a trip. See the Documentation tab.
- **Fixed: counts landed on the wrong day or month.** State changes were
  bucketed by their UTC date, so an event shortly after local midnight was
  charted on the previous day (on the 1st it dropped out of a monthly chart
  completely). A count also picked up one phantom event when the entity was
  already in the counted state when the period began.
- The "covered so far" range of a running period (`1.–13.`) now flips at
  local midnight instead of UTC midnight.

## 1.0.10

- **Fixed: AI copy sometimes inflated a number by 1000x.** The Claude prompt
  was handed the page's own locale-formatted number (e.g. the German
  "4,343" for 4.343 kWh). That string is genuinely ambiguous -- under the
  far more common comma-thousands convention it reads as four thousand
  three hundred forty-three -- and the model would occasionally misread it
  and write the wrong magnitude into the quip. Facts sent to Claude now use
  an unambiguous plain-notation number (period as decimal point, never a
  thousands separator), and the prompt tells it to reformat that number for
  the target language rather than re-derive it from a pre-formatted string.
- **New: `sensor.ha_wrapped_last_run`.** Every generate (manual or via
  auto-generate) now updates a Home Assistant sensor with the timestamp of
  the last run (`ok`, `period` and `mode` as attributes), so you can see it
  on a dashboard or trigger automations off it without opening the add-on
  panel.

## 1.0.9

- **Dashboards always show the newest wrapped.** Home Assistant serves files
  under `/local` with a long browser cache, so an iframe pointed straight at
  `ha_wrapped.html` kept showing the previously cached run after a
  re-generate (even though the add-on's own preview was already current).
  Each generation now also writes a tiny `latest.html` wrapper next to the
  file; it reloads the real wrapped with a fresh cache-busting timestamp on
  every page load. Point your dashboard's Webpage/iframe card at
  `/local/ha-wrapped/latest.html` and it will always show the latest run with
  no manual refresh. A hint in the config UI spells this out.

## 1.0.8

- **Updates now actually ship the latest engine.** The image installs the
  engine (`wrapped.py` + `template.html`) from the `main` branch, but Docker
  cached that layer, so a version bump could advertise a new version while
  still running stale engine code (e.g. the 1.0.7 wording fix not taking
  effect). A per-release cache-bust token now forces the engine to be
  re-pulled in lock-step with the add-on version.

## 1.0.7

- **Monthly recaps now read like monthly recaps.** The intro and outro copy
  ("What your home got up to this year", "See you next year") was hardwired to
  the yearly wording. Monthly reports now say "this month" / "next month" in
  every language, and the AI copy is told whether it's writing a monthly or a
  yearly recap so its forward-looking line points at the right horizon.

## 1.0.6

- **Open wrapped now opens full-screen inside the add-on panel** (with a
  ← Back button) instead of a new browser tab. New tabs hit Home Assistant's
  Ingress 401 and showed an ugly `blob:` URL; this works everywhere, the HA
  app included.
- **Embed the result in a dashboard.** The wrapped is now also written to the
  HA config's `www/` folder, so it's reachable at
  `/local/ha-wrapped/ha_wrapped.html` and can be dropped into a dashboard with
  a **Webpage card**. Auto-generated runs also publish stable
  `/local/ha-wrapped/monthly.html` and `/local/ha-wrapped/yearly.html`.
- **Automatic generation.** New **Auto-generate** option (off / monthly /
  yearly / both). A built-in scheduler renders the most recently completed
  month at the start of each month, and the previous year on 1 January, using
  your saved config. Off by default.

## 1.0.5

- Fixed: **Open wrapped gave `401: Unauthorized`.** It opened the Ingress
  `view` URL in a new browser tab, but Home Assistant only accepts Ingress
  paths as requests from inside its own iframe -- a top-level new tab is
  rejected. Both Open and Download now fetch the file the way the rest of the
  UI talks to the add-on (carrying the Ingress session) and hand the browser
  a local blob, so opening in a new tab works.
- Fixed: **Open / Download didn't reappear after reopening the add-on.** They
  only showed right after generating; the page now detects an existing result
  on load and shows them straight away.
- The view/download responses send `Cache-Control: no-store` so re-opening
  after a regenerate never serves a stale cached copy.

## 1.0.4

- Entity picker now works in the HA companion app on Android and iOS. The
  native browser datalist (unreliable inside the app's WebView) is replaced
  by a custom searchable dropdown: tap the field to see all entities, type to
  filter by ID or friendly name, tap an entry to select it. Keyboard
  navigation (arrows, Enter, Escape) works on desktop too.
- Fixed a crash when a statistics or counts entry was saved without a label
  (the engine now falls back to the entity ID instead of raising KeyError).

## 1.0.3

- Fixed a crash when saving the config (`module 'wrapped' has no attribute
  '_opt_int'`). The year/month normaliser is now defined inside the add-on
  itself instead of reaching into the engine, so saving no longer depends on
  the exact engine version the image was built against.

## 1.0.2

- Fixed another Generate crash (`Invalid isoformat string:
  'None-01-01...'`) that could happen if a stray "None"/"auto" year or month
  ever got saved. Year and month are now coerced to a real number (or
  dropped) both when saved and when read.
- New number format `1234,5` (no thousands separator, comma decimal).
- The Theme dropdown now re-themes the config UI itself the moment you pick
  dark/light/auto, so you see what you'll get.
- Mobile layout: fields get two columns with more breathing room instead of
  being crammed, and the remove button drops to its own line. Long labels
  (e.g. French) no longer push their input out of line.
- Set `log_level` to `debug` or `trace` (Configuration tab) to dump the raw
  statistic rows into the log when you Generate, for chasing down empty or
  odd stats.

## 1.0.1

- Fixed a crash on Generate (`unsupported format string passed to
  NoneType.__format__`) when year/month were left on auto.
- New add-on icon and sidebar icon (a blue bar-chart mark, matching Home
  Assistant) instead of the violet gift.
- Config UI restyled to match Home Assistant (HA blue accent, light/dark
  surfaces) and made wider so the entity rows are easier to fill in.
  Dropdowns now follow the theme instead of staying white.
- The config UI is fully translated and switches language the moment you
  pick one. Languages: English, Deutsch, Français, Español, Italiano,
  Nederlands, Português.
- Number format is now named by how the number looks (1,234.5 / 1.234,5 /
  1 234,5 / 1234.5) instead of by country.
- Toned down the AI copy so it reads less like an AI and drops em dashes.

## 1.0.0

- First release of the HA Wrapped add-on.
- Ingress web UI: configure entities (with live pickers) and all options,
  generate on demand, and view/download the result inside Home Assistant.
- Reaches Core via the Supervisor proxy — no long-lived access token needed.
- Output mirrored to `/share/ha-wrapped/` for Samba/SSH access.
