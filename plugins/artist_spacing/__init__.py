# Artist Spacing - https://github.com/iChenchus/audiomuse-artist-spacing
# SPDX-License-Identifier: AGPL-3.0-only

"""Artist Spacing - an AudioMuse-AI plugin.

AudioMuse-AI caps how many songs of one artist a similarity search returns
(MAX_SONGS_PER_ARTIST), but it does not care where they land in the list, so an
Instant Mix often plays the same artist two or three times in a row.

This plugin mirrors the AudioMuse-AI API under /plugins/artist_spacing/api/...
Every call is handed to the real endpoint untouched. For the endpoints that
answer with a list of similar tracks, the list is reordered on the way back so
that two songs of the same artist are separated by at least N songs of other
artists (N = 3 by default), and two takes of the same song (a cover, a live
version, a demo, a remix) by at least M songs (M = 10 by default). The seed
song counts for both. Nothing is added or removed.

Point the Navidrome plugin (or any other client) at
    http://<audiomuse-host>:8000/plugins/artist_spacing
instead of
    http://<audiomuse-host>:8000
and keep the same API token.
"""

import html
import json
import logging
import re
import unicodedata
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from flask import Blueprint, Response, current_app, redirect, request

from plugin.api import get_setting, manage_plugins_url, render_page, set_setting

PLUGIN_ID = "artist_spacing"
DEFAULT_GAP = 3
MAX_GAP = 20
DEFAULT_SONG_GAP = 10
MAX_SONG_GAP = 50
CORE_TIMEOUT = 280

logger = logging.getLogger(__name__)
bp = Blueprint(PLUGIN_ID, __name__)

# Endpoints whose answer is a list of similar tracks, and where that list
# lives: None means the JSON body is the list itself, a string is the key.
TRACK_ENDPOINTS = {
    "similar_tracks": None,
    "sem_grove/search": "results",
    "hyperbolic/similar": "results",
    "clap/search_by_song": "results",
    "alchemy": "results",
}

FORWARDED_HEADERS = ("Authorization", "Cookie", "Content-Type", "Accept")

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="artist-spacing")


# --------------------------------------------------------------------------
# The reordering itself (pure functions, no Flask)
# --------------------------------------------------------------------------

# Words that join a main artist to guests: "Roxette & Per Gessle",
# "X feat. Y", "Ana Belen y Victor Manuel". Only the part before the first one
# is kept, so a collaboration counts as its main artist.
_ARTIST_JOINERS = re.compile(
    r"\s+(?:&|\+|/|x|vs\.?|feat\.?|ft\.?|featuring|with|and|con|y)\s+|\s*[,;]\s*",
    re.IGNORECASE,
)
# "(Live)", "[Remastered 2011]", "{Demo}" and similar.
_BRACKETS = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
# "Song - Live at ...", "Song - 2011 Remaster".
_TITLE_SUFFIX = re.compile(r"\s+[-\u2013\u2014]\s+.*$")
_TITLE_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE)
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)


def _fold(text):
    """Lower case, no accents, single spaces."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.split()).casefold()


def artist_key(track):
    """Main artist of a track, or None when it has none."""
    if not isinstance(track, dict):
        return None
    author = track.get("author")
    if not isinstance(author, str):
        return None
    author = _fold(author)
    main = _ARTIST_JOINERS.split(author, maxsplit=1)[0].strip()
    return main or author or None


def song_key(track):
    """The bare song title, so covers, live takes, demos and remixes match."""
    if not isinstance(track, dict):
        return None
    title = track.get("title")
    if not isinstance(title, str):
        return None
    title = _BRACKETS.sub(" ", title)
    title = _TITLE_SUFFIX.sub("", title)
    title = _TITLE_FEAT.sub("", title)
    title = _NON_WORD.sub(" ", _fold(title)).strip()
    return title or None


def _rules(gap, song_gap):
    return [(key, n) for key, n in ((artist_key, gap), (song_key, song_gap)) if n > 0]


def _seed_keys(rules, seed):
    return [key(seed) if seed else None for key, _ in rules]


def _fits(out, index, track, rules, seed_keys):
    """Can `track` be inserted at `index` of `out` without breaking a rule?"""
    for (key, gap), seed_key in zip(rules, seed_keys):
        value = key(track)
        if value is None:
            continue
        if seed_key == value and index < gap:
            return False
        lo = max(0, index - gap)
        hi = min(len(out), index + gap)
        if any(key(out[i]) == value for i in range(lo, hi)):
            return False
    return True


def space_tracks(tracks, gap=DEFAULT_GAP, song_gap=DEFAULT_SONG_GAP, seed=None):
    """Reorder `tracks` so the same artist is at least `gap` songs apart and
    the same song (cover, live take, remix...) at least `song_gap` apart.

    The incoming order (most similar first) is kept as far as possible: each
    slot takes the first remaining track that breaks no rule. Tracks that do
    not fit anywhere at the end are slotted back into the latest earlier
    position that respects the rules. If the list simply lacks the variety,
    the leftovers go last. Tracks without an artist or title are never moved
    out of the way by that rule and never block anything. `seed` (a dict with
    author and title) counts as the song that has just played.
    """
    tracks = list(tracks)
    rules = _rules(gap, song_gap)
    if not rules or len(tracks) < 1:
        return tracks
    seed_keys = _seed_keys(rules, seed)

    pending = tracks
    out = []
    while pending:
        pick = None
        for i, track in enumerate(pending):
            if _fits(out, len(out), track, rules, seed_keys):
                pick = i
                break
        if pick is None:
            break
        out.append(pending.pop(pick))

    for track in pending:
        spot = None
        for index in range(len(out), -1, -1):
            if _fits(out, index, track, rules, seed_keys):
                spot = index
                break
        if spot is None:
            out.append(track)
        else:
            out.insert(spot, track)
    return out


def count_violations(tracks, gap=DEFAULT_GAP, song_gap=DEFAULT_SONG_GAP, seed=None):
    """How many tracks sit too close to the same artist or the same song."""
    rules = _rules(gap, song_gap)
    seed_keys = _seed_keys(rules, seed)
    bad = 0
    for i, track in enumerate(tracks):
        for (key, n), seed_key in zip(rules, seed_keys):
            value = key(track)
            if value is None:
                continue
            if (seed_key == value and i < n) or any(
                key(tracks[j]) == value for j in range(max(0, i - n), i)
            ):
                bad += 1
                break
    return bad


# Kept for anyone importing the 0.1 name.
def space_artists(tracks, gap=DEFAULT_GAP, seed_artist=None):
    seed = {"author": seed_artist} if seed_artist else None
    return space_tracks(tracks, gap, 0, seed)


# --------------------------------------------------------------------------
# Talking to the core
# --------------------------------------------------------------------------

def _call_core(app, method, path, query, body, headers, remote_addr):
    """Run one request through the app itself, in its own context.

    It goes through the normal WSGI entry point, so the core authenticates and
    answers it exactly as if the caller had hit the real endpoint. It runs on
    another thread so it gets a fresh application context instead of sharing
    (and tearing down) the one of the request we are serving.
    """
    client = app.test_client(use_cookies=False)
    resp = client.open(
        path,
        method=method,
        query_string=query,
        data=body,
        headers=headers,
        environ_base={"REMOTE_ADDR": remote_addr or "127.0.0.1"},
    )
    return resp.status_code, resp.get_data(), resp.headers.get("Content-Type")


def _seed_id(rest, payload):
    raw = request.args.get("item_id")
    if raw:
        return raw
    if not isinstance(payload, dict):
        return None
    if payload.get("item_id"):
        return str(payload["item_id"])
    if rest == "alchemy":
        items = payload.get("items")
        if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
            if str(items[0].get("op", "ADD")).upper() == "ADD" and items[0].get("id"):
                return str(items[0]["id"])
    return None


def _seed_info(rest, payload):
    """Author and title of the seed song, or None when unknown."""
    raw = _seed_id(rest, payload)
    if not raw:
        return None
    try:
        import app_server_context
        from plugin.api import get_score_data_by_ids

        canonical = app_server_context.resolve_input_item_id(
            raw, payload if isinstance(payload, dict) else None
        )
        for row in get_score_data_by_ids([canonical]) or []:
            return {"author": row["author"], "title": row["title"]}
    except Exception:
        logger.debug("artist_spacing: seed lookup failed", exc_info=True)
    return None


def _setting(name, default, top):
    try:
        return max(0, min(top, int(get_setting(name, default))))
    except (TypeError, ValueError):
        return default


def _gap():
    return _setting("gap", DEFAULT_GAP, MAX_GAP)


def _song_gap():
    return _setting("song_gap", DEFAULT_SONG_GAP, MAX_SONG_GAP)


def _respace(rest, raw_body, payload, gap, song_gap):
    """Return the reordered JSON body, or None to pass the original through."""
    data = json.loads(raw_body)
    list_key = TRACK_ENDPOINTS[rest]
    rows = data if list_key is None else (data.get(list_key) if isinstance(data, dict) else None)
    if not isinstance(rows, list) or len(rows) < 1:
        return None
    if not all(isinstance(row, dict) for row in rows):
        return None

    seeds = [row for row in rows if row.get("is_seed")]
    others = [row for row in rows if not row.get("is_seed")]
    seed = seeds[-1] if seeds else _seed_info(rest, payload)

    before = count_violations(others, gap, song_gap, seed)
    if before == 0:
        return None
    spaced = seeds + space_tracks(others, gap, song_gap, seed)
    after = count_violations(spaced[len(seeds):], gap, song_gap, seed)
    logger.info(
        "artist_spacing: %s - %d tracks, artist gap %d, song gap %d, seed %s, clashes %d -> %d",
        rest, len(others), gap, song_gap, "known" if seed else "unknown", before, after,
    )

    if list_key is None:
        data = spaced
    else:
        data[list_key] = spaced
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


@bp.route("/api/<path:rest>", methods=["GET", "POST"])
def mirror(rest):
    app = current_app._get_current_object()
    body = request.get_data()
    headers = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
    future = _pool.submit(
        _call_core,
        app,
        request.method,
        "/api/" + quote(rest, safe="/"),
        request.query_string.decode("utf-8", "replace"),
        body,
        headers,
        request.remote_addr,
    )
    status, raw_body, content_type = future.result(timeout=CORE_TIMEOUT)

    gap, song_gap = _gap(), _song_gap()
    if status == 200 and (gap or song_gap) and rest.strip("/") in TRACK_ENDPOINTS:
        try:
            payload = json.loads(body) if body else None
            spaced = _respace(rest.strip("/"), raw_body, payload, gap, song_gap)
            if spaced is not None:
                raw_body = spaced
        except Exception:
            # Whatever goes wrong here, the caller still gets the core's answer.
            logger.exception("artist_spacing: could not reorder %s, passing it through", rest)

    return Response(raw_body, status=status, content_type=content_type or "application/json")


# --------------------------------------------------------------------------
# Settings page (admin only, opened from Manage Plugins)
# --------------------------------------------------------------------------

@bp.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        for name, default, top in (("gap", DEFAULT_GAP, MAX_GAP), ("song_gap", DEFAULT_SONG_GAP, MAX_SONG_GAP)):
            try:
                value = max(0, min(top, int(request.form.get(name, default))))
            except (TypeError, ValueError):
                value = default
            set_setting(name, value)
        return redirect(manage_plugins_url())

    base = request.host_url.rstrip("/") + request.script_root + "/plugins/" + PLUGIN_ID
    body = (
        '<form method="post">'
        "<p><label>Songs of other artists between two songs of the same artist "
        f'<input type="number" name="gap" min="0" max="{MAX_GAP}" value="{_gap()}" '
        'style="width:5em"></label> (0 turns it off)</p>'
        "<p><label>Other songs between two takes of the same song (covers, live, demos, remixes) "
        f'<input type="number" name="song_gap" min="0" max="{MAX_SONG_GAP}" value="{_song_gap()}" '
        'style="width:5em"></label> (0 turns it off)</p>'
        '<button type="submit">Save</button>'
        "</form>"
        "<p>Collaborations count as their main artist (&quot;Roxette &amp; Per Gessle&quot; is Roxette). "
        "Songs are matched by their bare title, without anything in brackets or after a dash.</p>"
        "<p>To use it, set the AudioMuse-AI API URL of your client "
        "(for example the Navidrome plugin) to the address AudioMuse-AI is "
        f"reached at, followed by <code>/plugins/{PLUGIN_ID}</code>. From this "
        f"browser that would be <code>{html.escape(base)}</code>. Keep the same API token.</p>"
        "<p>The number of songs per artist is still decided by the "
        "<code>MAX_SONGS_PER_ARTIST</code> setting of AudioMuse-AI; this plugin "
        "only changes where they land.</p>"
    )
    return render_page(body, title="Artist Spacing")


def register(ctx):
    ctx.add_blueprint(bp)
