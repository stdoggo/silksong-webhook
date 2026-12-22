import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

# Settings
NOTIFY_NEW_MODS = True  # False: only announce updates, not newly uploaded mods
COLOR_UPDATE = 0x3498DB  # blue
COLOR_NEW = 0x2ECC71  # green
COLOR_AI = 0xE74C3C  # red, used for both new and updated AI generated mods
AI_CATEGORY = "AI Generated"
AI_WARNING = "⚠️ **AI GENERATED MOD**"
EXCLUDED_CATEGORIES = set()  # Skip mods with any of these tags, e.g. {"Modpacks"}
API_URL = os.environ.get(
    "THUNDERSTORE_API_URL",
    "https://thunderstore.io/c/hollow-knight-silksong/api/v1/package-listing-index/",
)
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

USER_AGENT = "silksong-mod-webhook/1.0"
EMBEDS_PER_MESSAGE = 10  # Discord limit


def parse_date(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def fetch_json(url):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        body = response.read()
    # Files are gzipped but the header may not say so, so check the content.
    while body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    return json.loads(body)


def has_category(package, names):
    wanted = {name.casefold() for name in names}
    return any(c.casefold() in wanted for c in package.get("categories") or [])


def is_ai_generated(package):
    return has_category(package, {AI_CATEGORY})


def fetch_packages():
    """The index holds URLs to the chunks of the package list."""
    packages = [package for url in fetch_json(API_URL) for package in fetch_json(url)]
    if not packages:
        raise RuntimeError("Thunderstore returned an empty list")
    return [package for package in packages if not has_category(package, EXCLUDED_CATEGORIES)]


def latest_version(package):
    return max(package["versions"], key=lambda v: parse_date(v["date_created"]))


def find_changes(packages, state):
    """List of (package, latest version, old record or None), oldest first."""
    changes = []
    for package in packages:
        if not package.get("versions"):
            continue
        latest = latest_version(package)
        old = state.get(package["full_name"])
        # Comparing dates avoids repeat posts if the API returns a stale cache.
        if old is None or parse_date(latest["date_created"]) > parse_date(old["date"]):
            changes.append((package, latest, old))
    changes.sort(key=lambda change: parse_date(change[1]["date_created"]))
    return changes


def build_embed(package, latest, is_new):
    name = package["name"].replace("_", " ")
    downloads = sum(version["downloads"] for version in package["versions"])
    fields = [{"name": "Total downloads", "value": str(downloads)}]
    if package.get("categories"):  # Discord rejects empty field values
        categories = ", ".join(package["categories"])
        fields.append({"name": "Categories", "value": categories[:1024]})
    description = (latest.get("description") or "")[:1000]
    color = COLOR_NEW if is_new else COLOR_UPDATE
    if is_ai_generated(package):
        description = f"{AI_WARNING}\n{description}"
        color = COLOR_AI
    return {
        "author": {"name": package["owner"][:256]},
        "title": f"{name} v{latest['version_number']}"[:256],
        "url": package["package_url"],
        "description": description,
        "color": color,
        "thumbnail": {"url": latest["icon"]},
        "fields": fields,
        "timestamp": latest["date_created"],
    }


def send(webhook_url, payload):
    payload = {**payload, "allowed_mentions": {"parse": []}}
    for _ in range(5):
        request = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=30):
                return
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")
            if error.code != 429:
                raise RuntimeError(f"Discord error {error.code}: {detail}") from None
            time.sleep(float(error.headers.get("Retry-After") or 5) + 0.5)
    raise RuntimeError("Still rate limited by Discord, will retry on the next run")


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(STATE_FILE)


def main():
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        sys.exit("DISCORD_WEBHOOK_URL is not set")

    if "--test" in sys.argv:
        packages = sorted(
            (p for p in fetch_packages() if p.get("versions")),
            key=lambda p: parse_date(latest_version(p)["date_created"]),
            reverse=True,
        )
        normal = next((p for p in packages if not is_ai_generated(p)), None)
        ai = next((p for p in packages if is_ai_generated(p)), None)
        embeds = [
            build_embed(package, latest_version(package), is_new)
            for package, is_new in ((normal, False), (normal, True), (ai, False))
            if package
        ]
        content = "Test message (blue: update, green: new mod, red: AI generated)"
        send(webhook_url, {"content": content, "embeds": embeds})
        print("Test message sent")
        return

    first_run = not STATE_FILE.exists()
    state = {} if first_run else json.loads(STATE_FILE.read_text(encoding="utf-8"))

    to_send = []
    for package, latest, old in find_changes(fetch_packages(), state):
        record = {"version": latest["version_number"], "date": latest["date_created"]}
        if first_run or (old is None and not NOTIFY_NEW_MODS):
            state[package["full_name"]] = record
        else:
            to_send.append((package["full_name"], record, build_embed(package, latest, old is None)))
    save_state(state)

    # State is updated only after a post succeeds, so failures are retried next run.
    for start in range(0, len(to_send), EMBEDS_PER_MESSAGE):
        batch = to_send[start : start + EMBEDS_PER_MESSAGE]
        send(webhook_url, {"embeds": [embed for _, _, embed in batch]})
        state.update({name: record for name, record, _ in batch})
        save_state(state)

    if first_run:
        print(f"First run: saved {len(state)} mods, posted nothing")
    else:
        print(f"Sent {len(to_send)} notification(s)")


if __name__ == "__main__":
    main()