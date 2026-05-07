# raystownevents

Cross-poster that mirrors the public events calendar at
[raystown.org](https://raystown.org/calendar-of-events/) to
[Nostr](https://nostr.com) as [NIP-52](https://github.com/nostr-protocol/nips/blob/master/52.md)
calendar events.

A small Python service polls the RSS feed at
`https://raystown.org/event/rss/`, scrapes each event's detail page for full
metadata (description, location, lat/lng, recurrence, multiple images), and
republishes it to a configured set of Nostr relays under a dedicated
`Raystown Events` identity. Output is suitable for any Nostr client that
renders calendar events (Ditto, Coracle, Flockstr, etc.).

Designed to run as a `systemd` user timer.

## Live profile

`npub1zqw892med4g39tvu4rner26qmmzd8gnxphjlxq4en9rvsy8vz2pqkuffw7`

- <https://primal.net/p/npub1zqw892med4g39tvu4rner26qmmzd8gnxphjlxq4en9rvsy8vz2pqkuffw7>
- <https://ditto.pub/npub1zqw892med4g39tvu4rner26qmmzd8gnxphjlxq4en9rvsy8vz2pqkuffw7>

## What gets published

- **kind 0** — profile metadata (`Raystown Events`, about, website, picture)
- **kind 31922** — date-based calendar event when no time is detected in the description
- **kind 31923** — time-based calendar event when an unambiguous time is detected;
  recurring events ("Recurring weekly on Wednesday", "Recurring daily") are expanded
  to one event per occurrence with per-occurrence `d` tags

For each calendar event the publisher emits these tags:

| tag | example |
| --- | --- |
| `d` | `raystown-5568` *(or `raystown-5568-20260408` for an occurrence)* |
| `title` | `Migration Morning Bird Walks at Shaver's Creek Environmental Center` |
| `start` / `end` | `2026-04-01` for kind 31922; unix seconds for kind 31923 |
| `start_tzid` / `end_tzid` | `America/New_York` (kind 31923 only) |
| `summary` | first sentence of the description |
| `image` | one or more full-size CDN URLs |
| `location` | `Shaver's Creek Env. Center, 3400 Discovery Road, Petersburg, PA 16669` |
| `g` | geohash of the venue |
| `t` | hashtags from RSS categories + scraped subcategories + `raystown` + `huntingdoncountypa` |
| `r` | canonical event URL plus the host's external website if different |

The full HTML description (paragraph-stripped) becomes the event content.

## Default relays

```
wss://relay.ditto.pub
wss://relay.damus.io
wss://nos.lol
wss://relay.primal.net
```

Edit the `RELAYS` list in `raystownbot.py` to change.

## Install

Requires Python 3.11+, [`nak`](https://github.com/fiatjaf/nak), and `systemd` (Linux).

```sh
git clone https://github.com/derekross/raystownevents.git
cd raystownevents
./setup.sh
```

The installer:

1. creates a `.venv` and installs dependencies,
2. generates a fresh `nsec` at `~/.config/raystownevents/nsec` *(chmod 600)* if one isn't present,
3. publishes the kind-0 profile metadata,
4. installs the user-mode `systemd` units, and
5. enables the hourly timer.

The first sync runs ~2 minutes after the timer is enabled; subsequent runs fire every hour.

## CLI

```sh
.venv/bin/python raystownbot.py sync                 # main loop (what the timer runs)
.venv/bin/python raystownbot.py sync --dry-run       # build events, print, don't publish
.venv/bin/python raystownbot.py sync --no-time-parse # force kind 31922 for everything
.venv/bin/python raystownbot.py fetch                # print parsed events, no Nostr
.venv/bin/python raystownbot.py publish-profile      # (re)publish kind 0 metadata
.venv/bin/python raystownbot.py --self-test          # run time-parser unit tests
```

## Files

| path | purpose |
| --- | --- |
| `raystownbot.py` | single-file CLI |
| `requirements.txt` | `requests`, `feedparser`, `python-dateutil` |
| `setup.sh` | idempotent installer |
| `systemd/raystownevents.{service,timer}` | user-mode systemd units |
| `~/.config/raystownevents/nsec` | secret key (chmod 600, never committed) |
| `~/.config/raystownevents/state.json` | content-hash dedupe state |

## Operations

```sh
systemctl --user status raystownevents.timer
systemctl --user list-timers raystownevents.timer
journalctl --user -u raystownevents.service --since '1 hour ago'

# trigger an immediate run
systemctl --user start raystownevents.service
```

To change the polling interval, edit `OnUnitActiveSec` in
`~/.config/systemd/user/raystownevents.timer` and run
`systemctl --user daemon-reload && systemctl --user restart raystownevents.timer`.

## How it works

1. **Discover.** `feedparser` reads `https://raystown.org/event/rss/` for the
   list of event URLs and their RSS-level categories.
2. **Scrape.** For each URL, fetch the detail page once with `requests` and
   extract two payloads:
   - the `schema.org/Event` JSON-LD (`startDate`, `endDate`, `image`, `location`, `geo`),
   - the inline `var data = {...};` JS block (`description`, `media_raw[]`,
     `linkUrl`, `recurrence`, `categories`).
3. **Time-parse.** A conservative regex walks the description looking for
   times preceded by cue words ("starts at", "show at", "@", etc.), per-weekday
   maps ("Tuesday: 6 p.m. Wednesday: 11 a.m."), or ranges ("2 pm to 5 pm").
   Recurrences in `data.recurrence` are expanded with `dateutil.rrule`,
   bounded by the date range and capped at 60 occurrences per source event.
4. **Build.** Each occurrence becomes a `NostrEvent` with kind 31922 or 31923
   and a stable `d` tag.
5. **Dedupe.** A canonical hash (kind + d + sorted tags + content) is compared
   against `state.json`. Unchanged events are skipped.
6. **Publish.** Changed events are signed and broadcast via `nak event` to
   the relay list. NIP-52 events are addressable, so a republish with the same
   `d` tag cleanly replaces the prior version.

## Known limitations

- **Damus.io's strfry instance** silently filters most events from
  brand-new pubkeys. The other three default relays accept everything.
- **Time extraction is regex-based.** Ambiguous descriptions fall back to
  date-only kind 31922 — the bot prefers a missing time to a wrong time.
- **No deletion sweep.** Events that drop off the source RSS feed are left
  on relays as-is. Re-running `sync` only republishes what's currently in the feed.
- **`nak req` querying** appears unreliable on some Linux builds — connections
  open but events don't stream back. Use any standard Nostr client to verify
  what's actually live.

## License

MIT — see [LICENSE](LICENSE).
