"""Validate app tiles before turning their data into GTK styles or Chromium options."""

import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

REGISTRY = Path(__file__).resolve().parents[1] / "apps.json"
REQUIRED = {"id", "name", "url"}
OPTIONAL = {"color", "layout", "zoom", "video"}
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII | re.I)


def clean_text(value):
    return isinstance(value, str) and all(not unicodedata.category(c).startswith("C") for c in value)


def validate_url(url):
    if not clean_text(url) or len(url) > 2048 or "\\" in url or any(c.isspace() for c in url):
        raise ValueError("expected an HTTPS URL without spaces or control characters")
    parts = urlsplit(url)
    host = parts.hostname or ""
    labels = host.split(".")
    if (parts.scheme != "https" or parts.netloc.lower() != host or len(host) > 253 or
            len(labels) < 2 or not all(LABEL.fullmatch(x) for x in labels) or
            not labels[-1].isalpha() or labels[-1] in {"localhost", "local", "internal"}):
        raise ValueError("use a public HTTPS domain without credentials, IP address or custom port")


def load_apps(path=REGISTRY):
    apps = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(apps, list) or not apps:
        raise ValueError("apps.json must be a nonempty list")
    ids, names = {"share"}, {"iphone share"}
    for i, entry in enumerate(apps, 1):
        if not isinstance(entry, dict) or not REQUIRED <= entry.keys() <= REQUIRED | OPTIONAL:
            raise ValueError(f"app {i} needs id, name and url, with only supported options")
        key, title = entry["id"], entry["name"]
        if not isinstance(key, str) or not re.fullmatch("[a-z][a-z0-9-]{0,31}", key) or key in ids:
            raise ValueError(f"app {i} needs a unique lowercase id (share is reserved)")
        if (not clean_text(title) or not 1 <= len(title) <= 28 or title != title.strip()
                or title.casefold() in names):
            raise ValueError(f"app {i} needs a unique, printable name of 1–28 characters")
        validate_url(entry["url"])
        color = entry.get("color", "#85eed0")
        if not isinstance(color, str) or not re.fullmatch("#[0-9a-fA-F]{6}", color):
            raise ValueError(f"app {i} color must be #RRGGBB")
        if entry.get("layout", "desktop") not in ("desktop", "tablet"):
            raise ValueError(f"app {i} layout must be desktop or tablet")
        zoom = entry.get("zoom", 1)
        if type(zoom) not in (float, int) or not 0.75 <= zoom <= 2:
            raise ValueError(f"app {i} zoom must be a number between 0.75 and 2")
        video = entry.get("video", "auto")
        if video not in ("auto", "h264", "software"):
            raise ValueError(f"app {i} video must be auto, h264 or software")
        if video == "h264" and urlsplit(entry["url"]).hostname not in (
                "youtube.com", "m.youtube.com", "www.youtube.com"):
            raise ValueError("the h264 preference is specific to YouTube")
        ids.add(key)
        names.add(title.casefold())
    return apps


if __name__ == "__main__":
    try:
        apps = load_apps()
    except (OSError, ValueError) as error:
        sys.exit(f"Invalid app registry: {error}")
    print("Web apps:", ", ".join(app["name"] for app in apps))
