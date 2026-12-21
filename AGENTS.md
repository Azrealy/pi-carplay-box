# Working on Pi CarPlay Box

Read [README.md](README.md). Use system Python 3 and Debian packages. Keep ordinary web
apps data-only. Work locally until the owner requests a deployment or publication.

## Install a box

Follow [docs/agent-install.md](docs/agent-install.md) and [docs/setup.md](docs/setup.md).
Distinguish an offline preview, a disconnected Pi install and a parked test. Only the last
one involves the car. Never interrupt a live session, rebind an active USB controller or
change the car screen for testing. Never request a phone identifier for installation.

If the owner specifically asks about their iPhone hardware ID, see the
[optional private lookup](docs/iphone-id.md). The owner alone may reveal the value.
Do not collect IDs, pairing files, credentials, browser profiles, screenshots of personal
content or raw protocol captures. Build USB interfaces in [link/usb_profile.py](link/usb_profile.py).
Use generated fixtures in tests. Never paste a device dump into source code or Git history.

## Add a Chromium app

1. Get the official HTTPS destination and name. Append an object to [apps.json](apps.json).
   Keep YouTube first and preserve the other entries. The launcher inserts iPhone Share second.
2. For an ordinary tile edit only that file. Validate any requested options against the table.
   Reject credentials, tokens, private addresses, custom ports, commands, scripts and browser flags.
   A valid domain can redirect. Check that the destination is the one the owner requested.
3. Run `make test`, `git diff --check` and `git diff -- apps.json`. Show the change and state
   which tests ran. Website touch behavior, sign-in and playback need separate checks.
4. On Linux, [preview](docs/setup.md#preview-without-a-car) both a small and a large display.
   The offline preview shows the URL on tap. It never loads the site. With authorization, follow
   [update apps](docs/setup.md#update-apps) while disconnected.

| Field | Values |
| --- | --- |
| `id` | Unique lowercase identifier starting with a letter. Letters, digits and hyphens, up to 32 characters. `share` is reserved. |
| `name` | Unique printable label of 1–28 characters. `iPhone Share` is reserved. |
| `url` | A public HTTPS domain and path. Use the site's touch-friendly page when available. |
| `layout` | Optional. `desktop` by default. `tablet` requests a touch layout through the browser user agent. |
| `zoom` | Optional. A numeric Chromium scale factor from 0.75 to 2. Larger values enlarge text and controls. |
| `color` | Optional. A `#RRGGBB` accent for the border and letter icon. |
| `video` | Optional. `auto` lets Chromium choose, `software` disables accelerated decoding for this app, `h264` prefers AVC on YouTube only. |

A minimal entry looks like this. The launcher supplies a letter icon and two tiles per page.

```json
{ "id": "example", "name": "Example", "url": "https://example.org/" }
```

## Beyond an app tile

- Keep Chromium arguments in [ui/programs.py](ui/programs.py) and input validation in
  [ui/catalog.py](ui/catalog.py). No shell interpolation, arbitrary switches, sandbox overrides
  or debugging ports. Keep extension matches narrow and review [site scripts](ui/youtube/) separately.
- Keep Home reachable above full-screen apps. Edit [ui/main.py](ui/main.py),
  [ui/style.css](ui/style.css) and [ui/controls.py](ui/controls.py) for the native shell.
- Keep the encoder canvas, visible desktop and absolute touch bounds in sync via
  [link/display.py](link/display.py). Avoid model-specific sizes. Keep hardware and pairing logic
  in [link/](link/). Preserve car camera and audio handoffs.
- For code changes add regression tests and run [make check on Debian](docs/setup.md#development-checks).
  Verify staged install paths. Report any gaps in real hardware coverage.
