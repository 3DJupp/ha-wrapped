# HA Wrapped, a Home Assistant app

A Spotify-Wrapped-style year (or month) review for your Home Assistant —
configured and served entirely inside HA. No long-lived token, no separate
VM, no copying HTML files around.

## Why the app

- **No token.** The app talks to Core through the Supervisor proxy using
  its own credentials. You never create a long-lived access token.
- **Config in the UI.** Entities *and* every other option (period, language,
  theme, tone, AI copy…) are set in the app's own web UI, which appears
  in the Home Assistant sidebar. The entity fields have pickers fed live
  from your instance (the statistics picker only lists entities that
  actually have long-term statistics).
- **Speaks your language.** The UI itself is available in English, German,
  French, Spanish, Italian, Dutch and Portuguese, and switches the moment
  you change the language dropdown. That dropdown also sets the language of
  the generated wrapped.
- **HA serves the page.** The rendered wrapped opens right in the sidebar
  (Ingress). It is also written to `/share/ha-wrapped/ha_wrapped.html` so you
  can grab it over Samba/SSH.

## Install

This is a Home Assistant **app** (called add-on before Home Assistant
2026.2), installed under Settings → Apps. It is *not* a Marketplace (HACS)
integration, the Marketplace does not manage apps.

One click to add the repository:

[![Add repository to your Home Assistant instance.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2F3DJupp%2Fha-wrapped)

Or manually: Settings → Apps, open the store, ⋮ → **Repositories**, add
`https://github.com/3DJupp/ha-wrapped`. Then install **HA Wrapped**, start it,
and open the UI (sidebar **Wrapped**, or the app's **Open Web UI**).

## Use

1. **Wrapped**: home name, period (a year or a month; leave year and month
   empty for the latest), language, number format and look.
2. **Totals**: meters and sensors with long-term statistics. *Calculation*
   is *Total* for meters (energy, water), *Average* or *Highest value* for
   sensors, *Counter, difference* for lifetime counters that never reset.
3. **Events**: how often something happened (laundry loads, doorbell
   rings). *Counts when it turns* is the state that counts (`on`,
   `closing`, ...). Several entities, comma separated, add up to one.
   Under **More options**: *Multiply by*, decimal places, small print.
4. **Updates**: how many updates the home installed, split into Core, OS,
   Supervisor, apps, HACS and devices (see below). *One page per kind*
   adds a page for each of them next to the total.
5. **AI texts**: who writes the one-liners (see below) and in which tone.
6. **Generate** (top card). **Open** shows the page full screen right in
   the app; **Download HTML** saves the self-contained file. A **Save**
   button appears as soon as you change something.

## Updates

Home Assistant keeps no log of installed updates, so the app keeps its own:
every 10 minutes it notes the installed version of each `update.*` entity
(in `/data/update_ledger.json`, it never leaves your system). It does this
from the moment the app runs, even while the page is switched off, so the
numbers are there once you want them.

For the time before that it uses what Home Assistant still has:

- the **history** of the update entities (the recorder keeps 10 days by
  default; nothing if you excluded the `update` domain from it), and
- your **backups**: each one stores the versions of Home Assistant Core
  and every app. With daily automatic backups the app sees which versions
  changed from one day to the next. Backups more than a week apart are not
  compared.

When the data only starts partway through the period, the page says since
when it counts. The small print lists the split by kind and what was
updated most often.

## AI texts

| Setting | What happens |
|---|---|
| **Automatic** (default) | Claude if an Anthropic key is set, otherwise Home Assistant's AI, otherwise plain names |
| **Home Assistant AI** | Calls the `ai_task.generate_data` action, so whatever AI you set up in Home Assistant writes the copy (OpenAI, Google Gemini, Anthropic, Ollama and other local models). No extra key. **AI entity** picks one; *Default* uses the one from Settings → System → General → AI suggestions, or the first AI Task entity if none is set there |
| **Claude, own API key** | Your own Anthropic API key, model `claude-sonnet-4-6` |
| **Nobody, plain names** | Your plain names |

AI Task needs Home Assistant 2025.8 or newer and at least one AI
integration that provides an AI Task entity. Local models on small
hardware can take a minute or two; the app waits up to five minutes and
falls back to plain labels if nothing usable comes back. The on-page ⓘ
panel and the log say which provider wrote the copy.

Only aggregated numbers (and your labels) are sent to the AI, and only if
one is enabled. No entity history is uploaded anywhere.

## Embed it in a dashboard

Every generated wrapped is also written to your HA config's `www/` folder, so
it is served by Home Assistant at:

- `/local/ha-wrapped/latest.html` — **use this in dashboards** (always shows
  the newest run, cache-proof — see the note below)
- `/local/ha-wrapped/ha_wrapped.html` — the latest generation (manual or auto)
- `/local/ha-wrapped/monthly.html` — the latest auto-generated month
- `/local/ha-wrapped/yearly.html` — the latest auto-generated year

To show it on a dashboard, add a **Webpage card** pointing at `latest.html`:

```yaml
type: iframe
url: /local/ha-wrapped/latest.html
aspect_ratio: 150%
```

> **Why `latest.html`?** Home Assistant serves files under `/local` with a
> long browser cache. An iframe pointed straight at `ha_wrapped.html` keeps
> showing the previously cached run after you re-generate (you'd have to hard
> refresh). `latest.html` is a tiny wrapper that reloads the real file with a
> fresh timestamp on every page load, so your dashboard always shows the most
> recent wrapped without any manual refresh.

(The files are also mirrored to `/share/ha-wrapped/` for Samba/SSH.)

## Push notification

Under **Schedule**, turn on **Push notification**, pick one or more notify
services under **Send to** (for the
Companion app that is `notify.mobile_app_<your phone>`;
`notify.persistent_notification` shows it inside Home Assistant), and choose
the day and time. Default: 1 December, 18:00.

On that day HA Wrapped renders the year so far and sends the push. Tapping it
in the Companion app opens the app's page at `/app/<slug>/wrapped`, which
shows the wrapped it just made (this works even when the app isn't in the
sidebar). You can use the same link in your own notifications or dashboard
buttons. A day in January announces the year that just ended instead. It
goes out once a year; if Home Assistant was down, it is retried for three
days, then skipped until next year.

**Own text** (title and message) is optional, the defaults follow the
wrapped's language.
`{year}` and `{house}` are filled in. **Send test** sends the push right away
with what's in the form (saved or not), pointing at the wrapped you already
have.

## Story image

The recap card at the end of every wrapped has a **Save story image** button.
It shows the recap as a 1080×1920 PNG, the size Instagram and WhatsApp
stories use, drawn in the browser in the background while you scroll. On a phone you get a **Share** button;
otherwise **Download**, or press and hold the picture to save it.

## Automatic generation

Set **Auto-generate** (General section) and hit **Save** to have the app
render the page on its own, no need to open it each time:

- **monthly**: shortly after midnight on the 1st (30 minutes grace, so the
  last hour of the month is in the statistics), renders the month that just
  ended.
- **yearly**: on 1 January, renders the year that just ended.
- **monthly + yearly**: both.
- **off** (default): only generate when you press Generate.

When you switch it on, the most recently completed month (or year) is
rendered right away; after that it runs once per period. The scheduler uses
your saved config (entities, language, tone, API key…) and the **Timezone
offset** to decide when a month/year has ended. The **Period**, **Year** and
**Month** fields only apply to the Generate button; automatic runs pick the
period themselves.

Below the buttons the config page shows when the next automatic run is due
and how the last one went. If a run fails (for example because Home
Assistant was restarting), the error is shown there and the run is retried
every hour (every 6 hours after six failures). The app log (tab **Log**)
has the details, prefixed `[auto]`.

Combined with a Webpage card pointing at `/local/ha-wrapped/monthly.html` or
`yearly.html`, your dashboard updates itself. The app has to be running
for any of this, so leave **Start on boot** on.

### Your own schedule (automations)

For anything the built-in schedule doesn't cover (weekly, a daily refresh of
the current month, right after a holiday…), trigger a run from a Home
Assistant automation with the `hassio.addon_stdin` action. The app's slug
is shown on the config page (it's also in the app's URL, for example
`a1b2c3d4_ha_wrapped`).

```yaml
automation:
  - alias: "HA Wrapped: refresh the current month every night"
    triggers:
      - trigger: time
        at: "03:00:00"
    actions:
      - action: hassio.addon_stdin
        data:
          addon: a1b2c3d4_ha_wrapped   # your slug
          input: this_month
```

Supported `input` values:

| input | renders |
|---|---|
| `generate` | same as the Generate button (saved config) |
| `monthly` | the month that just ended |
| `yearly` | the year that just ended |
| `this_month` | the current month so far |
| `this_year` | the current year so far |
| `auto` | whatever the Auto-generate schedule still owes |
| `{"period": "monthly", "year": 2025, "month": 8}` | the saved config with these keys overridden |

`monthly`/`yearly`/`this_*` also publish `monthly.html` / `yearly.html` and a
period-named copy (`ha_wrapped_2025-08.html`), like the automatic runs.
Output of triggered runs lands in the app log prefixed `[stdin]`.

### Last-run sensor

Every generate (manual, automatic or triggered) updates
`sensor.ha_wrapped_last_run` with the timestamp of that run, plus `ok`,
`period`, `mode`, `auto_generate`, `next_run` and (on failure) `error`
attributes. Use it on a dashboard or as an automation trigger, for example to
get a notification when a fresh wrapped is ready. The app re-publishes it
after a Home Assistant restart.

## Configuration tab

The native app **Configuration** tab only holds `log_level`. Everything
else lives in the app's own UI and is stored in `/data/config.yaml`
(persistent across restarts and updates).

## Notes

- The app image installs the engine (`wrapped.py` + `template.html`) from
  the git ref pinned by `HA_WRAPPED_REF` in `build.yaml` (default `main`).
- The on-page status panel (ⓘ button) reports which entities delivered data,
  which were skipped, and whether the AI copy was used.
- The PNG social-export (Playwright) is a CLI-only extra for now; the Ingress
  page itself is already shareable.
