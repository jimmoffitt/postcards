#!/usr/bin/env python3
"""Multi-feed Bluesky posting daemon.

One process, one thread per enabled feed in feeds.json, each posting at
fixed local times (config.slot_times -- by default 08:00, 14:00, 20:00, or per
weekday with "times").
At each slot, its worker picks a photo -- from up-next/ if there are any,
else from curated/; one taken on today's date in an earlier year if there is
one, else not from the region of the feed's last few posts (see order_candidates) -- posts it (alt text from
metadata_<Account>.json, post text from compose_message: caption + feed
hashtags + place hashtags), and moves the file into posted/. A photo in a
group (groups_<Account>.json) is posted together with the rest of its group,
as one post of up to 4 images with the group's message and place.

With nothing in up-next/ or curated/, a feed with "reruns" on (the default)
reposts from posted/ instead -- the photo whose last post is oldest first --
leaving the file where it is, and emails RERUN_ALERT_TO (else ALERT_TO, via
GMAIL_ADDRESS / GMAIL_APP_PASSWORD in .local.env) once per dry spell. The
next fresh photo ends the reruns.

feeds.json is re-read continuously, so hashtag and schedule edits apply to
the next post without a restart. Enabling a feed needs a restart.

Each feed's last post time is kept in state/<Account>.json, so a restart
never posts a slot twice. A slot missed while the Pi was down is still
posted if it's no more than LATE_GRACE late; otherwise it's skipped. Every
post is also recorded in state/posted_log.jsonl; a photo in that log or in
posted/ is never posted again, even if a sync copies it back into curated/.

Usage:
    python3 poster.py                             # run all enabled feeds, loop forever
    python3 poster.py --workers PostcardsFromHome # only these (must be enabled)
    python3 poster.py --check                     # validate config/logins, show what's queued
    python3 poster.py --once                      # post one photo per feed NOW (ignores the schedule)
    python3 poster.py --once --dry-run            # ...pick + log only, post/move nothing
    python3 poster.py --once --workers PostcardsFromHome --photo IMG_1234.jpg  # post that photo now
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import logging
import os
import random
import re
import signal
import sys
import threading
from pathlib import Path

import config
import metadata as md
import upload_prep

logger = logging.getLogger(__name__)

POLL_SECONDS = 30
LATE_GRACE = datetime.timedelta(hours=1)  # how late a missed slot may still be posted
PLACEHOLDER_PASSWORD = "xxxx-xxxx-xxxx-xxxx"  # as in .local.env.example

STATE_DIR = config.app_path("STATE_DIR", "state")
POSTED_LOG = STATE_DIR / "posted_log.jsonl"
_log_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Bluesky
# ---------------------------------------------------------------------------

def build_hashtag_facets(text: str):
    from atproto import models as atproto_models

    facets = []
    for match in re.finditer(r"#\w+", text):
        tag = match.group(0)[1:]
        byte_start = len(text[: match.start()].encode("utf-8"))
        byte_end = byte_start + len(match.group(0).encode("utf-8"))
        facets.append(
            atproto_models.AppBskyRichtextFacet.Main(
                index=atproto_models.AppBskyRichtextFacet.ByteSlice(byte_start=byte_start, byte_end=byte_end),
                features=[atproto_models.AppBskyRichtextFacet.Tag(tag=tag)],
            )
        )
    return facets


# atproto's default timeout is httpx's 5 s. On the Pi a DNS lookup can take that
# long by itself, and a ~1 MB photo upload over a busy Wi-Fi link stalls for
# longer than 5 s between writes: from Nov 29 to Dec 10, 2026 most missed slots
# were httpx WriteTimeout / name-resolution errors. 30 s is roomy and still gives up.
BSKY_TIMEOUT_S = 30.0
# Waits between attempts within one slot (about 33 minutes in all), so a
# network hiccup at the top of the hour no longer costs the whole slot.
POST_RETRY_WAITS = (60, 180, 300, 600, 840)
_STOP = threading.Event()   # set on SIGTERM/SIGINT, cuts retry waits short


def make_client():
    from atproto import Client
    from atproto_client.request import Request
    return Client(request=Request(timeout=BSKY_TIMEOUT_S))


def _already_posted(client, handle: str, message: str, since: datetime.datetime) -> str | None:
    """URI of a post with this text made since `since`: an attempt that timed out
    may still have gone through, and retrying it would post twice."""
    feed = client.get_author_feed(actor=handle, limit=5).feed
    for item in feed:
        record = item.post.record
        created = datetime.datetime.fromisoformat(record.created_at.replace("Z", "+00:00"))
        if record.text == message and created >= since - datetime.timedelta(minutes=1):
            return item.post.uri
    return None


def post_to_bluesky(handle: str, app_password: str, images: list[upload_prep.PreparedImage],
                    alt_texts: list[str], message: str, waits=POST_RETRY_WAITS) -> str:
    """Post, retrying network failures for about half an hour. A rejected login
    (wrong or revoked app password) is raised at once: Bluesky allows only 10
    failed logins a day, and retrying can't fix it."""
    from atproto_client.exceptions import NetworkError, InvokeTimeoutError, UnauthorizedError

    started = datetime.datetime.now(datetime.timezone.utc)
    for attempt_no, wait in enumerate((*waits, None), start=1):
        try:
            client = make_client()
            client.login(handle, app_password)
            if attempt_no > 1:
                uri = _already_posted(client, handle, message, started)
                if uri:
                    logger.info("[%s] the earlier attempt went through after all: %s", handle, uri)
                    return uri
            return _send(client, images, alt_texts, message)
        except UnauthorizedError:
            raise
        except (NetworkError, InvokeTimeoutError) as exc:
            if wait is None or _STOP.is_set():
                raise
            cause = exc.__cause__ or exc.__context__
            logger.warning("[%s] attempt %d failed (%s: %s); retrying in %d min", handle, attempt_no,
                           type(exc).__name__, cause or exc, wait // 60)
            if _STOP.wait(wait):
                raise


def _send(client, images: list[upload_prep.PreparedImage], alt_texts: list[str], message: str) -> str:
    from atproto import models

    resp = client.send_images(
        text=message,
        images=[image.data for image in images],
        image_alts=alt_texts,
        facets=build_hashtag_facets(message),
        # Without an aspect ratio Bluesky falls back to a square crop.
        image_aspect_ratios=[models.AppBskyEmbedDefs.AspectRatio(width=image.width, height=image.height)
                             for image in images],
    )
    return getattr(resp, "uri", "")


# ---------------------------------------------------------------------------
# Persistent state: last post time per feed + a log of every post
# ---------------------------------------------------------------------------

def _state_path(account: str) -> Path:
    return STATE_DIR / f"{account}.json"


def load_state(account: str) -> dict:
    path = _state_path(account)
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(account: str, state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = _state_path(account)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)


def record_post(account: str, filename: str, uri: str, when: datetime.datetime, rerun: bool = False) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    rec = {"account": account, "filename": filename, "uri": uri, "posted_at": when.isoformat()}
    if rerun:
        rec["rerun"] = True
    with _log_lock, open(POSTED_LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")


def last_posted_times(account: str) -> dict[str, datetime.datetime]:
    """{filename: when it was last posted (first time or rerun)}, from the log."""
    times = {}
    if POSTED_LOG.exists():
        with _log_lock, open(POSTED_LOG) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    when = datetime.datetime.fromisoformat(rec["posted_at"])
                except (ValueError, KeyError):
                    continue
                if rec.get("account") == account and when > times.get(rec.get("filename"), NEVER):
                    times[rec["filename"]] = when
    return times


def recent_regions(account: str, entries: dict, groups: dict, count: int) -> list[str]:
    """Regions (see md.region) of the feed's last `count` posts, newest
    first; posts with no place are skipped over, not counted. A group's
    photos share one post (one uri), so they count once."""
    if count <= 0 or not POSTED_LOG.exists():
        return []
    with _log_lock, open(POSTED_LOG) as f:
        lines = f.readlines()
    regions, seen_uris = [], set()
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("account") != account:
            continue
        uri = rec.get("uri")
        if uri:
            if uri in seen_uris:
                continue
            seen_uris.add(uri)
        r = md.region(md.effective_entry(rec.get("filename"), entries, groups).get("place"))
        if r:
            regions.append(r)
            if len(regions) == count:
                break
    return regions


def posted_filenames(account: str) -> set[str]:
    done = set(md.scan_posted(account))
    if POSTED_LOG.exists():
        with _log_lock, open(POSTED_LOG) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("account") == account:
                    done.add(rec["filename"])
    return done


NEVER = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def last_attempt(state: dict) -> datetime.datetime:
    """Most recent post or attempt (failure / empty queue count too)."""
    stamps = [state.get("last_posted_at"), state.get("last_attempt_at")]
    stamps = [datetime.datetime.fromisoformat(s) for s in stamps if s]
    return max(stamps) if stamps else NEVER


def due_slot(state: dict, feed_cfg: dict, now: datetime.datetime) -> datetime.datetime | None:
    """The slot to post for right now, or None: the latest slot counts if it
    hasn't been attempted yet and is no more than LATE_GRACE old."""
    slot = config.latest_slot(feed_cfg, now)
    if last_attempt(state) >= slot or now - slot > LATE_GRACE:
        return None
    return slot


def describe_next(state: dict, feed_cfg: dict) -> str:
    now = datetime.datetime.now(feed_cfg["tz"])
    slot = due_slot(state, feed_cfg, now)
    if slot:
        return f"now (the {slot:%H:%M} slot)"
    return f"{config.next_slot(feed_cfg, now):%Y-%m-%d %H:%M %Z}"


def describe_schedule(feed_cfg: dict) -> str:
    if feed_cfg["week"] is not None:
        return "; ".join(config.describe_week(feed_cfg)) + f" {feed_cfg['timezone']}"
    slots = [t.strftime("%H:%M") for t in config.week_slots(feed_cfg)[0]]
    if len(slots) > 6:
        return (f"every {round(feed_cfg['interval_hours'] * 60)} min, {slots[0]}-{slots[-1]} "
                f"{feed_cfg['timezone']} ({len(slots)}/day)")
    return ", ".join(slots) + f" {feed_cfg['timezone']}"


# ---------------------------------------------------------------------------
# Feed config, re-read whenever feeds.json changes
# ---------------------------------------------------------------------------

_feeds_lock = threading.Lock()
_feeds_cache: dict = {"mtime": None, "feeds": None}


def current_feeds() -> dict:
    with _feeds_lock:
        try:
            mtime = config.FEEDS_PATH.stat().st_mtime
            if mtime != _feeds_cache["mtime"]:
                feeds = config.load_feeds()
                if _feeds_cache["feeds"] is not None:
                    logger.info("feeds.json changed -- reloaded")
                _feeds_cache.update(mtime=mtime, feeds=feeds)
        except (OSError, ValueError) as exc:
            if _feeds_cache["feeds"] is None:
                raise
            logger.error("feeds.json is invalid, keeping previous settings: %s", exc)
            _feeds_cache["mtime"] = config.FEEDS_PATH.stat().st_mtime if config.FEEDS_PATH.exists() else None
        return _feeds_cache["feeds"]


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------

def queue(account: str) -> tuple[dict, list[str], set[str]]:
    """(metadata entries, filenames in up-next/ and curated/ that are safe
    to post, the subset of those in up-next/)."""
    entries = md.load_metadata(account)
    done = posted_filenames(account)
    up_next = set(md.scan_up_next(account))
    candidates = []
    for f in md.scan_up_next(account) + md.scan_curated(account):
        if f in done:
            logger.warning("[%s] %s is queued but was already posted -- skipping", account, f)
        elif f not in entries:
            logger.warning("[%s] %s has no metadata entry -- skipping", account, f)
        else:
            candidates.append(f)
    return entries, candidates, up_next & set(candidates)


def rerun_queue(account: str) -> tuple[dict, list[str]]:
    """(metadata entries, photos in posted/ that can be posted again)."""
    entries = md.load_metadata(account)
    return entries, [f for f in md.scan_posted(account) if f in entries]


def rerun_order(units: dict, unit_entries: dict, feed_cfg: dict, today: datetime.date,
                recent: list[str], last_times: dict) -> list[str]:
    """Posts to rerun, in the order to try them: taken on today's date first
    (with "on_this_day"), then not from a recent region, then the one whose
    last post is oldest -- so reruns work through the whole archive before
    repeating any of it."""
    recent = set(recent)

    def key(first):
        entry = unit_entries[first]
        on_this_day = feed_cfg["order"] == "on_this_day" and season_distance(entry.get("date_taken"), today) == 0
        last = max((last_times.get(f, NEVER) for f in units[first]), default=NEVER)
        return (not on_this_day, md.region(entry.get("place")) in recent, last)

    return sorted(random.sample(list(units), len(units)), key=key)


def post_units(candidates: list[str], groups: dict) -> dict[str, list[str]]:
    """The queue as posts: {first photo: [every photo in that post]}. A
    single photo is a post of its own; a group's queued photos go together,
    in the group's order."""
    queued, units, taken = set(candidates), {}, set()
    for f in candidates:
        if f in taken:
            continue
        gid = md.group_of(groups, f)
        photos = [p for p in groups[gid]["photos"] if p in queued][:md.MAX_GROUP_PHOTOS] if gid else [f]
        taken.update(photos)
        units[photos[0]] = photos
    return units


def up_next_ranks(account: str, units: dict, groups: dict) -> dict[str, int]:
    """{first photo of a post: its position in the up-next order}, the same
    order the curate app lists (unordered ones last, by filename)."""
    position = {k: i for i, k in enumerate(md.up_next_queue(account, groups))}
    return {first: position[md.unit_key(first, groups)] for first in units
            if md.unit_key(first, groups) in position}


def _day_of_year(month: int, day: int) -> int:
    # A non-leap year, so Feb 29 counts as Feb 28.
    return datetime.date(2001, month, min(day, 28) if month == 2 else day).timetuple().tm_yday


def season_distance(date_taken: str | None, today: datetime.date) -> int | None:
    """Days between the photo's calendar date (any year) and today's, going
    around the year the short way: Dec 30 and Jan 2 are 3 days apart."""
    try:
        _, month, day = (int(x) for x in date_taken.split("-"))
        taken = _day_of_year(month, day)
    except (AttributeError, ValueError):
        return None
    diff = abs(taken - _day_of_year(today.month, today.day))
    return min(diff, 365 - diff)


def order_candidates(candidates: list[str], entries: dict, feed_cfg: dict, today: datetime.date,
                     recent: list[str] = (), up_next: set[str] = frozenset(),
                     up_next_rank: dict = None) -> list[str]:
    """Candidates in the order to try them, sorted on these keys in turn:
    1. up-next/ photos before curated/ ones, and among up-next/ photos, the
       curator's order (up_next_rank: {candidate: position}) before anything
       else -- the rules below only break ties between unranked ones;
    2. "on_this_day": photos taken on today's month and day (any year) first;
    3. photos from a region in `recent` (the regions of the last few posts)
       after those from anywhere else, including photos with no place;
    4. "seasonal": taken within season_days of today's date (any year)
       first, then within 2x season_days, and so on; undated photos last.
    Random among photos that tie on all of them."""
    order, window = feed_cfg["order"], feed_cfg["season_days"]
    recent = set(recent)

    def key(filename):
        d = season_distance(entries[filename].get("date_taken"), today)
        on_this_day = order == "on_this_day" and d == 0
        band = 0 if order != "seasonal" else 10_000 if d is None else max(0, -(-d // window) - 1)  # ceil(d/window)-1
        rank = (up_next_rank or {}).get(filename, len(up_next_rank or {})) if filename in up_next else 0
        return (filename not in up_next, rank, not on_this_day,
                md.region(entries[filename].get("place")) in recent, band)

    return sorted(random.sample(candidates, len(candidates)), key=key)  # stable, so ties stay shuffled


def run_cycle(account: str, feed_cfg: dict, handle: str, app_password: str, dry_run: bool,
              photo: str = None) -> str | None:
    """Posts one photo, or one group -- `photo` (or its group) if given,
    else per the feed's order; with nothing queued, reruns one from posted/
    if the feed allows it. Returns "new" or "rerun" for what was posted (or,
    with dry_run, would have been), None if nothing."""
    entries, candidates, up_next = queue(account)
    groups = md.load_groups(account)
    units = post_units(candidates, groups)
    queued = len(units)
    rerun = False
    if photo:
        if photo not in candidates:
            logger.error("[%s] %s isn't an unposted photo in curated/ or up-next/ with metadata -- nothing posted", account, photo)
            return None
        units = {first: photos for first, photos in units.items() if photo in photos}
    if not units and not photo and feed_cfg["reruns"]:
        entries, posted = rerun_queue(account)
        units = post_units(posted, groups)
        rerun = bool(units)
        if rerun:
            logger.info("[%s] no curated photos ready to post -- rerunning one of %d past posts",
                        account, len(units))
    if not units:
        logger.info("[%s] no curated photos ready to post -- nothing to do", account)
        return None

    # Seasonal (or random) order; a post with a photo that can't be made safe
    # to upload (see upload_prep) is skipped in favour of the next, not posted as-is.
    today = datetime.datetime.now(feed_cfg["tz"]).date()
    recent = recent_regions(account, entries, groups, feed_cfg["region_cooldown"])
    unit_entries = {first: md.effective_entry(first, entries, groups) for first in units}
    if rerun:
        ordered = rerun_order(units, unit_entries, feed_cfg, today, recent, last_posted_times(account))
    else:
        ordered = order_candidates(list(units), unit_entries, feed_cfg, today, recent, up_next,
                                   up_next_ranks(account, units, groups))
    for first in ordered:
        try:
            images = [upload_prep.prepare(md.find_photo(account, f)[0]) for f in units[first]]
            break
        except Exception as exc:
            logger.error("[%s] skipping %s: %s", account, ", ".join(units[first]), exc)
    else:
        logger.error("[%s] none of the %d %s posts could be prepared -- nothing posted",
                     account, len(units), "past" if rerun else "queued")
        return None

    photos = units[first]
    meta = unit_entries[first]
    message = md.compose_message(meta, feed_cfg, md.load_location_tags())
    distance = season_distance(meta.get("date_taken"), today)
    region = md.region(meta.get("place"))
    what = first if len(photos) == 1 else f"a group of {len(photos)} ({', '.join(photos)})"
    last = max((last_posted_times(account).get(f, NEVER) for f in photos), default=NEVER) if rerun else None
    logger.info("[%s] selected %s%s, taken %s%s, in %s%s (%d queued; %s bytes, metadata stripped, %s)",
                account, what,
                (f" to rerun (last posted {last:%Y-%m-%d})" if last > NEVER else " to rerun") if rerun else " from up-next/" if first in up_next else "",
                meta.get("date_taken") or "on an unknown date",
                "" if distance is None else f", {distance} days from today's date",
                region or "no known region",
                f" -- repeats a recent region ({', '.join(dict.fromkeys(recent))}): nothing else was left"
                if region in recent and first not in up_next and distance != 0 and not rerun else "",
                queued, " + ".join(str(len(i.data)) for i in images), ", ".join(i.method for i in images))

    alt_texts = [entries[f].get("alt_text", "") for f in photos]
    for f, alt in zip(photos, alt_texts):
        if not alt:
            logger.warning("[%s] %s has no alt_text -- posting anyway", account, f)

    if dry_run:
        logger.info("[%s] [dry-run] would post %s\n%s\n  text: %s", account, what,
                    "\n".join(f"  alt ({f}, {i.width}x{i.height}): {alt}"
                              for f, i, alt in zip(photos, images, alt_texts)), message)
        return "rerun" if rerun else "new"

    uri = post_to_bluesky(handle, app_password, images, alt_texts, message)
    now = datetime.datetime.now(datetime.timezone.utc)
    # Log before moving: if the move fails, the log alone still stops a repost.
    for f in photos:
        record_post(account, f, uri, now, rerun=rerun)
    logger.info("[%s] %s %s -> %s", account, "reran" if rerun else "posted", what, uri)

    if rerun:
        return "rerun"  # already in posted/
    for f in photos:
        dest = md.move_to_posted(account, f)
        logger.info("[%s] moved %s -> %s", account, f, dest)
    return "new"


def alert_reruns(account: str, since: str) -> bool:
    """Emails RERUN_ALERT_TO (else ALERT_TO) that the feed has run out of
    fresh photos. True if sent; on failure it's retried at the next rerun."""
    import notify

    to = notify.recipients("RERUN_ALERT_TO")
    subject = f"Postcards: {account} is out of fresh photos"
    body = (f"{account} has nothing left in up-next/ or curated/, so since "
            f"{datetime.datetime.fromisoformat(since):%Y-%m-%d %H:%M} UTC it has been reposting photos "
            f"from posted/, oldest first.\n\nCurate more and run app/sync_to_pi.sh; fresh photos go "
            f"out again at the next slot. This is the only email until it runs out again.")
    try:
        notify.send(subject, body, to)
    except KeyError as exc:
        logger.error("[%s] rerun alert not sent: %s is not set in .local.env", account, exc)
        return False
    except Exception as exc:
        logger.error("[%s] rerun alert to %s failed: %s", account, ", ".join(to) or "(nobody)", exc)
        return False
    logger.info("[%s] emailed rerun alert to %s", account, ", ".join(to))
    return True


def attempt(account: str, feed_cfg: dict, handle: str, app_password: str, dry_run: bool,
            photo: str = None) -> None:
    state = load_state(account)
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        posted = run_cycle(account, feed_cfg, handle, app_password, dry_run, photo)
    except Exception:
        logger.exception("[%s] post cycle failed, will try again at the next slot", account)
        posted = None
    if posted and not dry_run:
        state["last_posted_at"] = now.isoformat()
        if posted == "rerun":
            state.setdefault("rerunning_since", now.isoformat())
            if not state.get("rerun_alert_sent_at") and alert_reruns(account, state["rerunning_since"]):
                state["rerun_alert_sent_at"] = now.isoformat()
        elif state.pop("rerunning_since", None):
            state.pop("rerun_alert_sent_at", None)
            logger.info("[%s] fresh photos again -- reruns over", account)
    if not dry_run:
        state["last_attempt_at"] = now.isoformat()
        save_state(account, state)


def worker_loop(account: str, dry_run: bool, once: bool, stop_event: threading.Event,
                photo: str = None) -> None:
    handle, app_password = config.credentials(account)
    if not dry_run and (not handle or not app_password):
        logger.error("[%s] missing %s_BSKY_HANDLE / %s_BSKY_APP_PASSWORD in .local.env",
                     account, account.upper(), account.upper())
        return

    if once:
        attempt(account, current_feeds()[account], handle, app_password, dry_run, photo)
        return

    cfg = current_feeds()[account]
    logger.info("[%s] starting -- posts at %s, next post %s",
                account, describe_schedule(cfg), describe_next(load_state(account), cfg))

    was_disabled = False
    schedule = describe_schedule(cfg)
    missed_logged = None
    while not stop_event.is_set():
        cfg = current_feeds().get(account)
        if not cfg or not cfg["enabled"]:
            if not was_disabled:
                logger.info("[%s] disabled in feeds.json -- idle until re-enabled", account)
            was_disabled = True
        else:
            was_disabled = False
            if describe_schedule(cfg) != schedule:
                schedule = describe_schedule(cfg)
                logger.info("[%s] schedule is now %s", account, schedule)
            now = datetime.datetime.now(cfg["tz"])
            state = load_state(account)
            if due_slot(state, cfg, now):
                attempt(account, cfg, handle, app_password, dry_run)
            else:
                latest = config.latest_slot(cfg, now)
                if last_attempt(state) < latest and latest != missed_logged:
                    logger.warning("[%s] missed the %s slot (more than %s ago) -- next post %s",
                                   account, f"{latest:%Y-%m-%d %H:%M}", LATE_GRACE,
                                   f"{config.next_slot(cfg, now):%H:%M}")
                    missed_logged = latest
        stop_event.wait(POLL_SECONDS)


# ---------------------------------------------------------------------------
# --check
# ---------------------------------------------------------------------------

def check(accounts: list[str], feeds: dict) -> bool:
    ok = True
    location_tags = md.load_location_tags()
    print(f"feeds.json OK -- {len(feeds)} feed(s): "
          + ", ".join(f"{a} ({'enabled' if c['enabled'] else 'disabled'})" for a, c in feeds.items()))
    print(f"photos: {md.PHOTOS_ROOT}\nstate:  {STATE_DIR}\n")

    for account in accounts:
        cfg = feeds[account]
        print(f"== {account}")
        print(f"   hashtags: {' '.join(cfg['hashtags']) or '(none)'}")
        handle, app_password = config.credentials(account)
        if not handle or not app_password or app_password == PLACEHOLDER_PASSWORD:
            # Don't attempt it: Bluesky allows only 10 failed logins a day.
            print(f"   ✗ {account.upper()}_BSKY_HANDLE / _APP_PASSWORD not set in .local.env")
            ok = False
        else:
            try:
                make_client().login(handle, app_password)
                print(f"   ✓ login as {handle}")
            except Exception as exc:
                content = getattr(getattr(exc, "response", None), "content", None)
                print(f"   ✗ login as {handle} failed: {getattr(content, 'message', None) or exc}")
                ok = False

        if not md.curated_dir(account).exists():
            print(f"   ✗ no folder {md.curated_dir(account)}")
            ok = False
        entries, candidates, up_next = queue(account)
        groups = md.load_groups(account)
        units = post_units(candidates, groups)
        unit_entries = {first: md.effective_entry(first, entries, groups) for first in units}
        # Run every queued photo through the same prep as a real post.
        unpostable, reencoded = [], 0
        for f in candidates:
            try:
                reencoded += upload_prep.prepare(md.find_photo(account, f)[0]).method == "re-encoded"
            except Exception as exc:
                unpostable.append(f"{f} ({exc})")
        no_alt = [f for f in candidates if not entries[f].get("alt_text")]
        per_day = config.posts_per_day(cfg)
        print(f"   schedule: {describe_schedule(cfg)}")
        if cfg["order"] == "seasonal":
            today = datetime.datetime.now(cfg["tz"]).date()
            dists = [season_distance(e.get("date_taken"), today) for e in unit_entries.values()]
            in_season = sum(1 for d in dists if d is not None and d <= cfg["season_days"])
            undated = sum(1 for d in dists if d is None)
            print(f"   order: seasonal -- {in_season} posts taken within ±{cfg['season_days']} days of "
                  f"{today:%b %d} (any year)" + (f", {undated} undated (posted last)" if undated else ""))
        elif cfg["order"] == "on_this_day":
            today = datetime.datetime.now(cfg["tz"]).date()
            on_day = sum(1 for e in unit_entries.values() if season_distance(e.get("date_taken"), today) == 0)
            print(f"   order: on_this_day -- {on_day} posts taken on {today:%b %d} in an earlier year "
                  f"(posted first); otherwise random")
        else:
            print("   order: random")
        recent = recent_regions(account, entries, groups, cfg["region_cooldown"])
        if cfg["region_cooldown"]:
            print(f"   regions: none repeated within {cfg['region_cooldown']} posts while others are queued; "
                  f"waiting now: {', '.join(dict.fromkeys(recent)) or '(none)'}")
            by_region = collections.Counter(md.region(e.get("place")) or "(no place)" for e in unit_entries.values())
            print("   queued by region: " + ", ".join(f"{r} {n}" for r, n in by_region.most_common()))
        up_next_posts = sum(1 for first in units if first in up_next)
        ranks = up_next_ranks(account, units, groups)
        if up_next_posts:
            in_order = sorted((f for f in units if f in up_next), key=lambda f: ranks.get(f, len(ranks)))
            print("   up next, in order: " + ", ".join(
                f if len(units[f]) == 1 else f"[group of {len(units[f])}: {f}, ...]" for f in in_order))
        grouped = sum(1 for photos in units.values() if len(photos) > 1)
        print(f"   queue: {len(units)} posts ready ({up_next_posts} up next, {len(units) - up_next_posts} curated"
              + (f"; {grouped} of them groups, {len(candidates)} photos in all" if grouped else "")
              + f"; ~{len(units) / per_day:.0f} days at {per_day:.3g}/day), {len(md.scan_posted(account))} photos posted")
        if unpostable:
            print(f"   ✗ can't be prepared for upload (will be skipped):\n      " + "\n      ".join(unpostable))
            ok = False
        else:
            print(f"   ✓ all {len(candidates)} upload clean: metadata stripped "
                  f"({len(candidates) - reencoded} lossless, {reencoded} rotated + re-encoded)")
        if no_alt:
            print(f"   ! no alt text: {', '.join(no_alt)}")
        print(f"   next post: {describe_next(load_state(account), cfg)}")
        if not units:
            if cfg["reruns"]:
                rerun_entries, posted = rerun_queue(account)
                past = post_units(posted, groups)
                since = load_state(account).get("rerunning_since")
                print(f"   ! nothing queued -- rerunning from {len(past)} past posts, oldest first"
                      + (f" (since {since[:10]})" if since else ""))
                import notify
                missing = [v for v in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD") if not os.environ.get(v)]
                to = notify.recipients("RERUN_ALERT_TO")
                if missing or not to:
                    print(f"   ✗ rerun alert email can't be sent: set {', '.join(missing + ([] if to else ['RERUN_ALERT_TO']))} in .local.env")
                    ok = False
            else:
                print("   ! nothing queued, and reruns are off -- the feed is idle")
        if units:
            sample = order_candidates(list(units), unit_entries, cfg, datetime.datetime.now(cfg["tz"]).date(),
                                      recent, up_next, ranks)[0]
            text = md.compose_message(unit_entries[sample], cfg, location_tags)
            print(f"   a likely next post ({', '.join(units[sample])}, "
                  f"taken {unit_entries[sample].get('date_taken') or 'undated'}):\n      "
                  + text.replace("\n", "\n      "))
        print()
    print("All checks passed." if ok else "Some checks FAILED.")
    return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workers", default=None, help="Comma-separated feed names (default: all enabled in feeds.json)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true", help="Post one photo per feed now, then exit")
    parser.add_argument("--check", action="store_true", help="Validate config and logins, show queues, then exit")
    parser.add_argument("--photo", default=None, metavar="FILENAME",
                        help="With --once and one --workers feed: post this photo (from curated/ or up-next/) instead of picking one")
    args = parser.parse_args()

    log_path = config.app_path("LOG_PATH", "logs/poster.log")
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    handlers = [logging.StreamHandler(sys.stdout)]
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path))
    except OSError as exc:
        print(f"Warning: could not open log file {log_path}: {exc}", file=sys.stderr)
    logging.basicConfig(level=getattr(logging, log_level, logging.INFO),
                        format="%(asctime)s %(levelname)-8s %(message)s", handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per Bluesky request otherwise

    feeds = current_feeds()
    if args.workers:
        selected = args.workers.split(",")
        unknown = [a for a in selected if a not in feeds]
        if unknown:
            parser.error(f"unknown feed(s) {unknown} -- feeds.json has {list(feeds)}")
        disabled = [a for a in selected if not feeds[a]["enabled"]]
        if disabled and not (args.check or args.once):
            parser.error(f"{disabled} disabled in feeds.json -- set \"enabled\": true to run the daemon for it")
        accounts = selected
    else:
        accounts = [a for a, c in feeds.items() if c["enabled"]]

    if args.photo and not (args.once and len(accounts) == 1):
        parser.error("--photo needs --once and exactly one feed in --workers")

    if args.check:
        sys.exit(0 if check(accounts, feeds) else 1)

    if not accounts:
        logger.error("No feeds enabled/selected -- check feeds.json and --workers")
        sys.exit(1)

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %d, shutting down", signum)
        stop_event.set()
        _STOP.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    threads = [
        threading.Thread(target=worker_loop, args=(account, args.dry_run, args.once, stop_event, args.photo),
                         name=f"worker-{account}", daemon=True)
        for account in accounts
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    logger.info("Stopped")


if __name__ == "__main__":
    main()
