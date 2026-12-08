"""ESPuino MediaHub — lightweight local hub for centrally managing the
RFID assignments of multiple ESPuinos.

See ../mediahub-konzept.md for the full specification.
"""

import errno
import json
import os
import posixpath
import shutil

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_babel import Babel, get_locale, gettext as _, ngettext
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import manifest as manifest_lib
import media_library
import store as store_lib
from espuino_client import delete_rfid_on_device

DATA_DIR = os.environ.get("MEDIAHUB_DATA", "/data")
MEDIA_DIR = os.environ.get("MEDIAHUB_MEDIA", "/media")
LANGUAGES = ["de", "en", "fr"]

app = Flask(__name__)
app.config["BABEL_DEFAULT_LOCALE"] = "de"
# gunicorn itself only ever speaks plain HTTP (see Dockerfile) — https only
# reaches the ESP32 at all via a reverse proxy terminating TLS in front of
# this container. Without ProxyFix, Flask builds url_for(_external=True)
# URLs (filesBaseUrl in the manifest) from the proxy's internal plain-HTTP
# request and silently downgrades them to http://, even though the ESPuino
# reached the manifest endpoint itself over https.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
store = store_lib.Store(DATA_DIR)


def _secret_key():
    """A one-time, persisted secret is enough for flash messages and the language cookie."""
    path = os.path.join(DATA_DIR, "secret.key")
    if not os.path.exists(path):
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(os.urandom(32))
    with open(path, "rb") as f:
        return f.read()


app.secret_key = _secret_key()


def _select_locale():
    lang = session.get("lang")
    if lang in LANGUAGES:
        return lang
    return request.accept_languages.best_match(LANGUAGES, "de")


babel = Babel(app, locale_selector=_select_locale)

# Flask-Babel only registers gettext/ngettext as Jinja globals; `_` (used
# throughout the templates) and `get_locale` (for <html lang> and the
# language switcher) need to be added explicitly.
app.jinja_env.globals["_"] = app.jinja_env.globals["gettext"]
app.jinja_env.globals["get_locale"] = get_locale


def _short_datetime(value):
    """"2026-07-15T13:56:58+00:00" -> "2026-07-15 13:56" — timestamps are
    always UTC (now_iso()), so the seconds/offset just add width without
    adding information for an at-a-glance table."""
    return value[:16].replace("T", " ") if value else value


app.jinja_env.filters["shortdt"] = _short_datetime


@app.route("/lang/<lang_code>")
def set_language(lang_code):
    if lang_code in LANGUAGES:
        session["lang"] = lang_code
    return redirect(request.args.get("next") or url_for("index"))


# --------------------------------------------------------------------------
# Optional hub password (admin UI only — the ESPuino-facing API stays open,
# see PUBLIC_ENDPOINTS below; concept §2/§19 originally ruled out auth
# entirely, revised to make it optional since the hub may be reachable
# beyond a single trusted household).
# --------------------------------------------------------------------------
PUBLIC_ENDPOINTS = {"login", "set_language", "health", "card_manifest", "serve_media", "static"}


@app.before_request
def _require_login():
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
        return
    if store.get_settings().get("password_hash") and not session.get("authenticated"):
        return redirect(url_for("login", next=request.path))


@app.context_processor
def _inject_auth_state():
    return {"hub_password_set": bool(store.get_settings().get("password_hash"))}


@app.route("/login", methods=["GET", "POST"])
def login():
    password_hash = store.get_settings().get("password_hash")
    if not password_hash:
        return redirect(url_for("index"))
    next_url = request.values.get("next") or url_for("index")
    if request.method == "POST":
        if check_password_hash(password_hash, request.form.get("password", "")):
            session["authenticated"] = True
            return redirect(next_url)
        flash(_("Incorrect password."), "error")
    return render_template("login.html", next=next_url)


@app.route("/logout", methods=["POST"])
def logout():
    session.pop("authenticated", None)
    return redirect(url_for("index"))


# --------------------------------------------------------------------------
# Web UI: dashboard
# --------------------------------------------------------------------------
@app.route("/")
def index():
    cards = store.list_cards()
    devices = store.list_devices()
    pending_count = sum(1 for c in cards.values() if c["status"] == "pending")
    assigned_count = sum(1 for c in cards.values() if c["status"] == "assigned")
    total_bytes = sum(
        f["size"] for c in cards.values() if c["kind"] == "files" for f in c.get("files", [])
    )
    device_label = ngettext("%(num)s device", "%(num)s devices", len(devices)) % {"num": len(devices)}
    return render_template(
        "index.html",
        device_label=device_label,
        pending_count=pending_count,
        assigned_count=assigned_count,
        total_bytes=total_bytes,
    )


@app.route("/health")
def health():
    return jsonify(status="ok", service="espuino-mediahub")


# --------------------------------------------------------------------------
# Web UI: devices
# --------------------------------------------------------------------------
def _delete_device_confirm(esp_id, card_count):
    if not card_count:
        return _("Delete ESPuino %(esp_id)s?", esp_id=esp_id)
    return ngettext(
        "There is still %(num)s card assignment for this ESPuino, which must be "
        "deleted first. Delete it automatically? Note: cards are only removed "
        "locally in MediaHub.",
        "There are still %(num)s card assignments for this ESPuino, which must "
        "be deleted first. Delete them automatically? Note: cards are only "
        "removed locally in MediaHub.",
        card_count,
    ) % {"num": card_count}


@app.route("/devices")
def devices():
    devices_by_id = store.list_devices()
    rows = []
    for esp_id, dev in devices_by_id.items():
        card_count = store.count_cards_for_device(esp_id)
        rows.append((esp_id, dev, card_count, _delete_device_confirm(esp_id, card_count)))
    rows.sort(key=lambda row: row[1]["last_seen"], reverse=True)
    return render_template("devices.html", devices=rows)


@app.route("/devices/<esp_id>/alias", methods=["POST"])
def set_device_alias(esp_id):
    if esp_id not in store.list_devices():
        abort(404)
    store.set_device_alias(esp_id, request.form.get("alias", "").strip())
    flash(_("Alias saved."), "success")
    return redirect(url_for("devices"))


@app.route("/devices/<esp_id>/delete", methods=["POST"])
def delete_device(esp_id):
    if esp_id not in store.list_devices():
        abort(404)
    n = store.delete_device(esp_id)
    if n:
        flash(_("Device %(esp_id)s and its %(num)s card assignment(s) deleted (locally in MediaHub only).", esp_id=esp_id, num=n), "success")
    else:
        flash(_("Device %(esp_id)s deleted.", esp_id=esp_id), "success")
    return redirect(url_for("devices"))


# --------------------------------------------------------------------------
# Web UI: cards & assignments
# --------------------------------------------------------------------------
def _content_label(card):
    if card["kind"] == "webradio":
        return "📻 " + _("Webradio")
    files = card.get("files", [])
    n = len(files)
    label = "📁 " + ngettext("%(num)s file", "%(num)s files", n) % {"num": n}
    if n:
        size_mb = round(sum(f["size"] for f in files) / 1048576, 1)
        label += f" ({size_mb} MB)"
    return label


def _content_detail(card):
    """What's actually behind the label — one file's path, a shared folder
    if every file sits in the same one, or the full file list as a last
    resort. Shown truncated in the table with this as the hover tooltip."""
    if card["kind"] == "webradio":
        return card.get("stream_url") or ""
    files = card.get("files", [])
    if not files:
        return ""
    if len(files) == 1:
        return files[0]["path"]
    dirs = {os.path.dirname(f["path"]) for f in files}
    if len(dirs) == 1:
        return next(iter(dirs)) or "/"
    return ", ".join(f["path"] for f in files)


def _assignment_targets(esp_id):
    """The devices one save writes to: the card being edited, plus every
    other ESPuino ticked in the form. Unticking a box never deletes an
    existing assignment — that stays the explicit Delete button in the card
    list, because a delete can call DELETE /rfid on the device (secure
    delete) and that is no business of a Save button."""
    known = store.list_devices()
    targets = [esp_id]
    for target_esp_id in request.form.getlist("target_esp_ids"):
        if target_esp_id != esp_id and target_esp_id in known:
            targets.append(target_esp_id)
    return targets


def _assignment_target_choices(esp_id, card_id):
    """The other known ESPuinos offered as additional targets, each with the
    label to show and whether it already carries this card. Already-assigned
    ones are pre-ticked so an edit doesn't silently let sibling assignments
    drift apart; everything else follows the default_assign_scope setting."""
    scope = store.get_settings().get("default_assign_scope", "reporting")
    choices = []
    for other_esp_id, dev in store.list_devices().items():
        if other_esp_id == esp_id:
            continue
        other = store.get_card(other_esp_id, card_id)
        assigned = other is not None and other["status"] == "assigned"
        choices.append(
            {
                "esp_id": other_esp_id,
                "label": dev.get("alias") or other_esp_id,
                "assigned": assigned,
                "checked": assigned or scope == "all",
            }
        )
    choices.sort(key=lambda choice: choice["label"].lower())
    return choices


def _cards_revision():
    """Short fingerprint of everything the card list and the dashboard's
    "new cards" badge show: how many cards exist, how many are still
    pending, and the newest tap/change timestamp."""
    cards_by_key = store.list_cards()
    pending = sum(1 for c in cards_by_key.values() if c["status"] == "pending")
    last_seen = max((c.get("last_seen") or "" for c in cards_by_key.values()), default="")
    updated = max((c.get("updated_at") or "" for c in cards_by_key.values()), default="")
    return f"{len(cards_by_key)}:{pending}:{last_seen}:{updated}"


@app.route("/cards/state")
def cards_state():
    """Lets an open admin page notice a card that was just tapped without
    the admin reloading. Deliberately polled by the browser instead of
    pushed from here: gunicorn runs two sync workers (see Dockerfile), so a
    held-open SSE stream would occupy one of them for as long as its tab
    stays open — two tabs and the ESPuino-facing API starves. A poll is an
    ordinary short request and gives its worker straight back."""
    return jsonify(revision=_cards_revision())


@app.context_processor
def _inject_live_cards():
    """Only the pages showing card counts get a revision, which is what
    switches on the auto-refresh markup in base.html."""
    if request.endpoint in ("index", "cards"):
        return {"live_cards_revision": _cards_revision()}
    return {}


@app.route("/cards")
def cards():
    only_pending = request.args.get("pending") == "1"
    esp_id_filter = request.args.get("esp_id") or ""
    cards_by_key = store.list_cards()
    devices_by_id = store.list_devices()
    rows = [
        (
            c,
            _content_label(c),
            _content_detail(c),
            devices_by_id.get(c["esp_id"], {}).get("alias") or c["esp_id"],
        )
        for c in cards_by_key.values()
        if (not only_pending or c["status"] == "pending")
        and (not esp_id_filter or c["esp_id"] == esp_id_filter)
    ]
    rows.sort(key=lambda row: row[0]["last_seen"], reverse=True)
    return render_template(
        "cards.html",
        cards=rows,
        only_pending=only_pending,
        devices=devices_by_id,
        esp_id_filter=esp_id_filter,
        esp_id_filter_label=(devices_by_id.get(esp_id_filter, {}).get("alias") or esp_id_filter),
    )


@app.route("/cards/add", methods=["POST"])
def add_card():
    esp_id = request.form.get("esp_id", "").strip()
    card_id = request.form.get("card_id", "").strip()

    if not manifest_lib.is_valid_card_id(card_id):
        flash(_("Card ID must be exactly 12 digits."), "error")
        return redirect(url_for("cards"))

    if esp_id not in store.list_devices():
        flash(_("Please choose a known ESPuino."), "error")
        return redirect(url_for("cards"))

    existing = store.get_card(esp_id, card_id)
    if existing and existing["status"] == "assigned":
        # Not an error — "Add" doubles as "jump to this assignment's edit
        # form" — but flag it so a card ID typo doesn't silently overwrite
        # an already-configured assignment without the admin noticing.
        flash(
            _("Card %(id)s is already assigned on this ESPuino — opening it for editing.", id=card_id),
            "info",
        )
    return redirect(url_for("assign_card", esp_id=esp_id, card_id=card_id))


@app.route("/cards/<esp_id>/<card_id>/duplicate", methods=["POST"])
def duplicate_card(esp_id, card_id):
    source = store.get_card(esp_id, card_id)
    if source is None or source["status"] != "assigned":
        abort(404)

    target_esp_id = request.form.get("target_esp_id", "").strip()
    if target_esp_id == esp_id or target_esp_id not in store.list_devices():
        flash(_("Please choose a different, known ESPuino."), "error")
        return redirect(url_for("cards"))

    existing = store.get_card(target_esp_id, card_id)
    if existing and existing["status"] == "assigned":
        flash(
            _("Card %(id)s is already assigned on this ESPuino — opening it for editing.", id=card_id),
            "info",
        )
        return redirect(url_for("assign_card", esp_id=target_esp_id, card_id=card_id))

    store.save_assignment(
        target_esp_id,
        card_id,
        source["name"],
        source["kind"],
        source["play_mode"],
        source["stream_url"],
        source["files"],
        source.get("play_root", ""),
    )
    flash(_("Card %(id)s duplicated to %(esp_id)s.", id=card_id, esp_id=target_esp_id), "success")
    return redirect(url_for("cards"))


@app.route("/cards/<esp_id>/<card_id>/assign", methods=["GET", "POST"])
def assign_card(esp_id, card_id):
    card = store.get_card(esp_id, card_id) or {
        "esp_id": esp_id,
        "card_id": card_id,
        "status": "pending",
        "name": "",
        "kind": "files",
        "play_mode": None,
        "stream_url": "",
        "files": [],
    }

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        kind = request.form.get("kind", "files")

        if kind == "webradio":
            stream_url = request.form.get("stream_url", "").strip()
            if not stream_url:
                flash(_("A stream URL is required for webradio."), "error")
                return redirect(url_for("assign_card", esp_id=esp_id, card_id=card_id))
            payload = (name, "webradio", None, stream_url, [], "")
        else:
            try:
                play_mode = int(request.form.get("play_mode", ""))
            except ValueError:
                play_mode = -1
            if not manifest_lib.is_valid_file_play_mode(play_mode):
                flash(_("Please choose a valid play mode."), "error")
                return redirect(url_for("assign_card", esp_id=esp_id, card_id=card_id))

            try:
                selected_paths = json.loads(request.form.get("selected_paths_json", "[]"))
            except ValueError:
                selected_paths = []

            files, missing = [], []
            for relpath in selected_paths:
                info = media_library.stat_and_hash(MEDIA_DIR, relpath)
                if info is None:
                    missing.append(relpath)
                else:
                    files.append(info)

            if missing:
                flash(
                    _(
                        "Some selected files could not be used (missing, or not "
                        "readable by the container's user) and were skipped: "
                        "%(paths)s",
                        paths=", ".join(missing),
                    ),
                    "error",
                )

            if not files:
                flash(_("At least one audio file is required."), "error")
                return redirect(url_for("assign_card", esp_id=esp_id, card_id=card_id))

            if play_mode in manifest_lib.SINGLE_FILE_PLAY_MODES and len(files) > 1:
                flash(_("This play mode only supports a single file — please select just one."), "error")
                return redirect(url_for("assign_card", esp_id=esp_id, card_id=card_id))

            # The ESPuino is handed a folder, not a file list (see
            # SINGLE_FOLDER_PLAY_MODES): with files from several folders these
            # modes find nothing to play at all. The browser already refuses
            # the combination, but a form can be submitted without it.
            folders = {posixpath.dirname(f["path"]) for f in files}
            if play_mode in manifest_lib.SINGLE_FOLDER_PLAY_MODES and len(folders) > 1:
                flash(
                    _(
                        "This play mode plays a single folder, but the selected files "
                        "lie in %(num)s different ones. Choose a recursive play mode, "
                        "or pick files from one folder only.",
                        num=len(folders),
                    ),
                    "error",
                )
                return redirect(url_for("assign_card", esp_id=esp_id, card_id=card_id))

            files.sort(key=lambda f: f["path"])
            # The folder "use folder" was applied to, if that is how the
            # selection came about. Validated against the library rather than
            # trusted: it is a hidden form field, and it ends up in the
            # manifest as the folder an ESPuino will play.
            play_root = (request.form.get("play_root") or "").strip().strip("/").strip()
            if play_root and media_library.list_directory(MEDIA_DIR, play_root) is None:
                play_root = ""
            payload = (name, "files", play_mode, None, files, play_root)

        # Same content, one independent assignment per device — the ESPuinos
        # keep their own play positions and caches.
        targets = _assignment_targets(esp_id)
        for target_esp_id in targets:
            store.save_assignment(target_esp_id, card_id, *payload)

        if len(targets) == 1:
            flash(_("Card %(id)s assigned.", id=card_id), "success")
        else:
            flash(
                _("Card %(id)s assigned on %(num)s ESPuinos.", id=card_id, num=len(targets)),
                "success",
            )
        return redirect(url_for("cards"))

    return render_template(
        "card_form.html",
        esp_id=esp_id,
        card_id=card_id,
        card=card,
        device=store.list_devices().get(esp_id),
        target_choices=_assignment_target_choices(esp_id, card_id),
        play_modes=manifest_lib.FILE_PLAY_MODES,
        single_file_play_modes=list(manifest_lib.SINGLE_FILE_PLAY_MODES),
        recursive_play_modes=list(manifest_lib.RECURSIVE_PLAY_MODES),
        single_folder_play_modes=list(manifest_lib.SINGLE_FOLDER_PLAY_MODES),
        gather_recursive_play_modes=list(manifest_lib.GATHER_RECURSIVE_PLAY_MODES),
        **_upload_context(),
    )


@app.route("/cards/<esp_id>/<card_id>/force-refresh", methods=["POST"])
def force_refresh_card(esp_id, card_id):
    if store.bump_force_epoch(esp_id, card_id) is None:
        abort(404)
    flash(_("Force refresh triggered for card %(id)s.", id=card_id), "success")
    return redirect(url_for("cards"))


@app.route("/cards/force-refresh-all", methods=["POST"])
def force_refresh_all():
    n = store.bump_force_epoch_all()
    flash(_("Force refresh triggered for all %(num)s cards.", num=n), "success")
    return redirect(url_for("cards"))


@app.route("/cards/<esp_id>/<card_id>/delete", methods=["POST"])
def delete_card(esp_id, card_id):
    card = store.get_card(esp_id, card_id)
    if card is None:
        abort(404)

    delete_mode = store.get_settings()["delete_mode"]
    if delete_mode == "secure" and card["status"] == "assigned":
        # The assignment already names its one ESPuino — no more guessing
        # from whichever device last happened to tap the card.
        device = store.list_devices().get(esp_id)
        ip = device.get("ip") if device else None
        if not delete_rfid_on_device(ip, card_id):
            flash(
                _(
                    "Secure delete: ESPuino (%(esp_id)s) did not confirm the deletion. "
                    "Card was kept, please retry.",
                    esp_id=esp_id,
                ),
                "error",
            )
            return redirect(url_for("cards"))

    # Only the assignment (NVS-equivalent entry) is removed — the underlying
    # files belong to the admin's own media library, not to MediaHub, and
    # are never touched here.
    store.delete_card(esp_id, card_id)

    flash(_("Card %(id)s deleted (%(mode)s).", id=card_id, mode=delete_mode), "success")
    return redirect(url_for("cards"))


@app.route("/cards/<esp_id>/<card_id>/manifest-preview")
def manifest_preview(esp_id, card_id):
    """Admin-only preview of the manifest an ESPuino would receive for this
    card — same builder as card_manifest(), but without its side effects
    (no device/card "last seen" tracking, no pending-registration)."""
    card = store.get_card(esp_id, card_id)
    if card is None or card["status"] != "assigned":
        abort(404)
    files_base_url = url_for("serve_media", filename="", _external=True)
    return jsonify(manifest_lib.build_manifest(card_id, card, files_base_url))


# --------------------------------------------------------------------------
# Web UI: media (library management, per-card storage usage)
# --------------------------------------------------------------------------
def _upload_context():
    """What templates/_media_upload.html needs - shared by the Media page and
    the card assignment form."""
    return {
        "media_writable": media_library.is_writable(MEDIA_DIR),
        "audio_extensions": sorted(media_library.AUDIO_EXTENSIONS),
        "audio_accept": ",".join(sorted(media_library.AUDIO_EXTENSIONS)),
    }


@app.route("/media")
def media_overview():
    cards_by_key = store.list_cards()
    devices_by_id = store.list_devices()
    rows = [
        (
            c,
            sum(f["size"] for f in c.get("files", [])),
            devices_by_id.get(c["esp_id"], {}).get("alias") or c["esp_id"],
        )
        for c in cards_by_key.values()
        if c["kind"] == "files" and c.get("files")
    ]
    rows.sort(key=lambda row: row[1], reverse=True)
    try:
        disk = shutil.disk_usage(MEDIA_DIR)
    except OSError:
        disk = None
    return render_template("media.html", rows=rows, disk=disk, **_upload_context())


def _library_usage():
    """Every card that plays files, as (label, its file paths, its play
    root) - what decides whether a library entry may be deleted."""
    devices_by_id = store.list_devices()
    usage = []
    for card in store.list_cards().values():
        paths = {f["path"] for f in card.get("files", [])}
        if card["kind"] != "files" or not paths:
            continue
        device = devices_by_id.get(card["esp_id"], {}).get("alias") or card["esp_id"]
        label = f"{card.get('name') or card['card_id']} ({device})"
        usage.append((label, paths, card.get("play_root") or ""))
    return usage


def _used_by(usage, relpath, is_dir):
    """Labels of the cards that would lose files if relpath went away."""
    if not is_dir:
        return sorted(label for label, paths, _root in usage if relpath in paths)
    prefix = relpath + "/"
    return sorted(
        label
        for label, paths, root in usage
        if root == relpath or root.startswith(prefix) or any(p.startswith(prefix) for p in paths)
    )


@app.route("/media/manage")
def media_manage_list():
    """Directory listing for the library management on the Media page
    (static/js/media-manager.js): like /media/browse, plus file sizes and,
    for every entry, the cards that use it - those can't be deleted."""
    relpath = (request.args.get("path", "") or "").strip("/")
    listing = media_library.list_directory_detailed(MEDIA_DIR, relpath)
    if listing is None:
        abort(404)
    usage = _library_usage()

    def child(name):
        return f"{relpath}/{name}" if relpath else name

    return jsonify(
        path=relpath,
        dirs=[{"name": d, "used_by": _used_by(usage, child(d), True)} for d in listing["dirs"]],
        files=[
            {"name": f["name"], "size": f["size"], "used_by": _used_by(usage, child(f["name"]), False)}
            for f in listing["files"]
        ],
    )


@app.route("/media/browse")
def media_browse():
    """JSON directory listing under MEDIA_DIR, consumed by the card
    assignment form's inline file tree (static/js/media-browser.js)."""
    relpath = request.args.get("path", "")
    listing = media_library.list_directory(MEDIA_DIR, relpath)
    if listing is None:
        abort(404)
    return jsonify(path=relpath.strip("/"), dirs=listing["dirs"], files=listing["files"])


@app.route("/media/browse-recursive")
def media_browse_recursive():
    """Like /media/browse, but gathers audio files from subfolders too (up
    to the configured recursion depth) — used by "use folder" when the
    card's play mode is one of the recursive ones."""
    relpath = request.args.get("path", "")
    if media_library.list_directory(MEDIA_DIR, relpath) is None:
        abort(404)
    depth = store.get_settings().get("recursion_depth", store_lib.DEFAULT_RECURSION_DEPTH)
    files = media_library.list_audio_files_recursive(MEDIA_DIR, relpath, depth)
    return jsonify(path=relpath.strip("/"), files=files)


def _library_error(message, status):
    return jsonify(ok=False, error=message), status


def _check_library_write():
    """Shared guard of the two endpoints that change the library. The custom
    header is the CSRF guard - a cross-site page can't set it without a CORS
    preflight this app never answers. Returns an error response, or None."""
    if request.headers.get("X-MediaHub-Write") != "1":
        abort(400)
    if not media_library.is_writable(MEDIA_DIR):
        return _library_error(
            _("The media library is read-only. Set MEDIAHUB_MEDIA_ACCESS=rw in .env to allow changes."),
            403,
        )
    return None


def _library_failure(e, action):
    """Turns a refused or failed library write into its JSON response."""
    if isinstance(e, media_library.LibraryError):
        messages = {
            "invalid_name": (_("This file or folder name can't be used."), 400),
            "not_audio": (_("Not an audio file the ESPuino can play."), 415),
            "exists": (_("A file with this name already exists — it was left unchanged."), 409),
            "incomplete": (_("The upload was interrupted."), 400),
            "not_found": (_("This file or folder no longer exists."), 404),
        }
        return _library_error(*messages[e.reason])
    if e.errno == errno.ENOSPC:
        return _library_error(_("Not enough free disk space for this file."), 507)
    if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return _library_error(
            _("Permission denied — the container's user may not write to this folder."), 403
        )
    app.logger.exception("%s failed", action)
    if action == "delete":
        return _library_error(_("This could not be deleted."), 500)
    return _library_error(_("The file could not be saved."), 500)


@app.route("/media/upload", methods=["POST"])
def media_upload():
    """Adds one audio file to the library (only when it is mounted writable,
    see MEDIAHUB_MEDIA_ACCESS). The body is the raw file, not a multipart
    form: the browser sends one request per file, so the progress bar is
    per file, nothing is spooled to a temp copy first, and one request stays
    well inside gunicorn's --timeout even for a large audiobook."""
    refused = _check_library_write()
    if refused:
        return refused
    length = request.content_length
    if length is None:
        return _library_error(_("The upload did not say how large it is."), 411)
    if shutil.disk_usage(MEDIA_DIR).free < length:
        return _library_error(_("Not enough free disk space for this file."), 507)

    try:
        path = media_library.save_upload(
            MEDIA_DIR,
            request.args.get("dir", ""),
            request.args.get("name", ""),
            request.stream,
            length,
        )
    except (media_library.LibraryError, OSError) as e:
        return _library_failure(e, "upload")
    return jsonify(ok=True, path=path)


@app.route("/media/delete", methods=["POST"])
def media_delete():
    """Permanently removes one file or folder from the library - unless a
    card still plays it (or, for a folder, anything inside it). Deleting
    those would hand the ESPuino a manifest pointing at files that are gone;
    the assignment has to change first."""
    refused = _check_library_write()
    if refused:
        return refused
    relpath = (request.args.get("path", "") or "").strip().strip("/")
    if not relpath:
        return _library_error(_("This file or folder name can't be used."), 400)

    # Both checks regardless of what relpath is: a symlinked folder is
    # removed as a link, but the cards reaching files through it would
    # lose them all the same.
    usage = _library_usage()
    used_by = sorted(set(_used_by(usage, relpath, False)) | set(_used_by(usage, relpath, True)))
    if used_by:
        return _library_error(
            _("Still used by: %(cards)s. Change or delete these cards first.", cards=", ".join(used_by)),
            409,
        )

    try:
        kind = media_library.delete_entry(MEDIA_DIR, relpath)
    except (media_library.LibraryError, OSError) as e:
        return _library_failure(e, "delete")
    return jsonify(ok=True, path=relpath, kind=kind)


# --------------------------------------------------------------------------
# Web UI: settings
# --------------------------------------------------------------------------
@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        mode = request.form.get("delete_mode")
        if mode in ("lazy", "secure"):
            store.set_delete_mode(mode)

        scope = request.form.get("default_assign_scope")
        if scope in ("reporting", "all"):
            store.set_default_assign_scope(scope)

        try:
            depth = int(request.form.get("recursion_depth", ""))
        except ValueError:
            depth = -1
        if 0 <= depth <= 20:
            store.set_recursion_depth(depth)
        else:
            flash(_("Recursion depth must be between 0 and 20."), "error")
            return redirect(url_for("settings"))

        flash(_("Settings saved."), "success")
        return redirect(url_for("settings"))
    return render_template("settings.html", settings=store.get_settings())


@app.route("/settings/password", methods=["POST"])
def set_password():
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")
    if not new_password:
        flash(_("Please enter a password."), "error")
    elif new_password != confirm_password:
        flash(_("Passwords do not match."), "error")
    else:
        store.set_password_hash(generate_password_hash(new_password))
        flash(_("Hub password set."), "success")
    return redirect(url_for("settings"))


@app.route("/settings/password/remove", methods=["POST"])
def remove_password():
    store.set_password_hash(None)
    session.pop("authenticated", None)
    flash(_("Hub password removed."), "success")
    return redirect(url_for("settings"))


# --------------------------------------------------------------------------
# MediaHub API (see mediahub-konzept.md §6/§7)
# --------------------------------------------------------------------------
@app.route("/<esp_id>/card/<card_id>/manifest.json")
def card_manifest(esp_id, card_id):
    ts = store_lib.now_iso()
    store.touch_device(esp_id, request.remote_addr, card_id, ts)

    card = store.get_card(esp_id, card_id)
    if card is None:
        store.register_pending(esp_id, card_id, ts)
        return jsonify(error="unknown_card", status="pending"), 404

    store.touch_card_seen(esp_id, card_id, ts)
    if card["status"] != "assigned":
        return jsonify(error="not_assigned", status="pending"), 404

    files_base_url = url_for("serve_media", filename="", _external=True)
    return jsonify(manifest_lib.build_manifest(card_id, card, files_base_url))


@app.route("/media/<path:filename>")
def serve_media(filename):
    return send_from_directory(MEDIA_DIR, filename)


if __name__ == "__main__":
    # Development only; the container runs Gunicorn instead (see Dockerfile).
    app.run(host="0.0.0.0", port=8080, debug=True)
