#!/usr/bin/env python3
"""Re-render the GitHub Pages demo (docs/demo.html) from template.html.

docs/index.html is the hand-written landing page that shows this demo in a
phone frame; this script never touches it.

Takes the sample payload out of the current docs/demo.html, keeps
`demo: true` (the template then moves the sample year to the visitor's
current year), renders it into template.html and adds what only the public
demo needs: search/social meta tags, structured data and a link back to the
repository. The wrapped pages people generate for themselves never get any
of this, it lives here and not in the template.

    python3 tools/render_demo.py
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "docs" / "demo.html"
TEMPLATE = ROOT / "template.html"

SITE = "https://3djupp.github.io/ha-wrapped/"
REPO = "https://github.com/3DJupp/ha-wrapped"
URL = SITE + "demo.html"
TITLE = "Live demo: Home Assistant Wrapped with sample data | HA Wrapped"
DESC = ("A Spotify-Wrapped-style year in review for your smart home. "
        "Home Assistant app: laundry loads, liters of water, kWh and doorbell "
        "rings as a story, with AI one-liners from Home Assistant's own AI.")

HEAD = f"""<title>{TITLE}</title>
<meta name="description" content="{DESC}">
<link rel="canonical" href="{URL}">
<link rel="icon" href="favicon.ico" sizes="32x32">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<link rel="manifest" href="site.webmanifest">
<meta property="og:type" content="website">
<meta property="og:site_name" content="HA Wrapped">
<meta property="og:title" content="{TITLE}">
<meta property="og:description" content="{DESC}">
<meta property="og:url" content="{URL}">
<meta property="og:image" content="{SITE}og.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{TITLE}">
<meta name="twitter:description" content="{DESC}">
<meta name="twitter:image" content="{SITE}og.png">
<meta name="theme-color" content="#0e0e12">
<script>
  // inside the landing page's phone frame: start dark, the frame is dark
  if (window.self !== window.top || new URLSearchParams(location.search).has("embed"))
    document.documentElement.classList.add("embed"),
    document.documentElement.dataset.theme = "dark";
</script>"""

# a small, fixed link to the repo; the demo is where people decide to install
CTA = f"""
<style>
  .get{{position:fixed; top:14px; right:14px; z-index:10; padding:9px 16px;
    border-radius:999px; background:#1db954; color:#0e0e12; text-decoration:none;
    font:700 12px/1 "IBM Plex Mono",ui-monospace,monospace;
    letter-spacing:.12em; text-transform:uppercase}}
  .get:hover{{filter:brightness(1.1)}}
  .embed .get{{display:none}}
  .embed .card{{border:0}}
  .embed .theme, .embed .dbg-btn{{display:none}}
</style>
<a class="get" href="./">Get it for your Home Assistant</a>
<noscript><p style="padding:24px">HA Wrapped is a Spotify-Wrapped-style year in
review for Home Assistant. <a href="./">See how to install it</a>.</p></noscript>
"""


def main():
    demo = DEMO.read_text()
    m = re.search(r"let DATA = (\{.*?\});\n", demo, re.S)
    if not m:
        raise SystemExit("no `let DATA = {...};` in docs/index.html")
    payload = json.loads(m.group(1))
    payload["demo"] = True
    html = TEMPLATE.read_text().replace(
        '"__WRAPPED_DATA__"', json.dumps(payload, ensure_ascii=False), 1)
    html, n = re.subn(r"<title>.*?</title>", lambda _: HEAD, html, count=1)
    assert n == 1, "template has no <title>"
    html = html.replace("<body>", "<body>" + CTA, 1)
    DEMO.write_text(html)
    print(f"rendered {DEMO.relative_to(ROOT)} ({len(payload.get('stats', []))} stats)")


if __name__ == "__main__":
    main()
