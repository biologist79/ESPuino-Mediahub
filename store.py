"""Persistent storage for devices, cards and settings.

A single JSON file (``db.json``) under ``DATA_DIR`` is plenty for the
expected scale (a handful of devices, a few dozen cards) — a database
server would be pure overhead here. Writes are serialized by a
process-local lock *and* an ``flock`` on a sibling file, then applied
atomically (tmp file + rename), mirroring the download pattern used on the
ESPuino itself (concept §13). The cross-process lock matters because the
container runs several gunicorn workers: without it, a read-modify-write in
one of them could silently drop a change another made in the meantime.
A mutation that leaves the data unchanged writes nothing at all — the legacy
migration runs in every worker on every boot, and re-saving Settings posts
values that already stand there.

Cards are keyed by (esp_id, card_id), not card_id alone — the same
physical card can be enrolled on several ESPuinos (that's the point of
the feature: kids swap cards between devices), and each device gets its
own independent assignment. This also makes secure delete unambiguous:
an assignment already knows exactly which one ESPuino to call, no more
guessing from whichever device last happened to tap the card.
"""

import fcntl
import json
import os
import threading
from datetime import datetime, timezone

_lock = threading.Lock()

DEFAULT_RECURSION_DEPTH = 3

_DEFAULT_DB = {
    "settings": {
        "delete_mode": "lazy",  # "lazy" | "secure" — see concept §13.1
        "password_hash": None,  # None = hub web UI has no login requirement
        "recursion_depth": DEFAULT_RECURSION_DEPTH,  # subfolder levels "use folder" descends into for recursive play modes
        # Which devices the assignment form pre-selects: "reporting" = only
        # the one being edited, "all" = every known ESPuino. Only the
        # pre-selection, never what is actually written — that is whatever
        # boxes are ticked when saving.
        "default_assign_scope": "reporting",  # "reporting" | "all"
        # Key for the API under /api/, created on the hub's API page. None =
        # switched off. MEDIAHUB_API_SECRET in the environment wins over it
        # (see api.active_secret). Kept in plain text on purpose, so it can
        # be looked up again when another tool is set up; the UI password
        # protects the page that shows it.
        "api_secret": None,
    },
    "devices": {},
    "cards": {},
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _card_key(esp_id, card_id):
    return f"{esp_id}/{card_id}"


class Store:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.db_path = os.path.join(data_dir, "db.json")
        self.lock_path = self.db_path + ".lock"
        try:
            os.makedirs(data_dir, exist_ok=True)
            self._ensure_db()
        except PermissionError as exc:
            # The one setup mistake that costs people the most time: Docker
            # creates a missing bind-mount path as root, while the service runs
            # as another uid. Without this, every worker dies inside
            # _ensure_db() with a bare traceback and the container
            # restart-loops, with nothing in the log that names the cause.
            # entrypoint.sh catches it before Python even starts; this covers a
            # run without the entrypoint, and a directory that stops being
            # writable later on.
            raise RuntimeError(
                f"cannot write to the data directory {data_dir!r} as uid {os.geteuid()} "
                f"({exc.strerror}) - on the host: "
                f"chown -R {os.geteuid()}:{os.getegid()} <that directory>"
            ) from exc

    def _ensure_db(self):
        """Creates db.json on first start, or migrates an existing one.

        Under the same cross-process lock as every other write: the container
        boots several gunicorn workers at once and each one constructs a
        Store, so on a fresh data volume they would otherwise all take the
        "file is missing" branch, write the temp file and rename it — the
        first one to finish leaves the others renaming a file that is no
        longer there, and those workers die on boot with ENOENT.
        """
        created = False
        with _lock, open(self.lock_path, "a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                if not os.path.exists(self.db_path):
                    self._write(_DEFAULT_DB)
                    created = True
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
        if not created:
            # Takes the lock itself, so it must run once this one is released.
            self._migrate_legacy_cards()

    # -- low-level ---------------------------------------------------
    def _read(self):
        with open(self.db_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _read_raw(self):
        """The database plus the exact text it came from — `_mutate` compares
        against that text to decide whether anything actually changed."""
        with open(self.db_path, "r", encoding="utf-8") as f:
            text = f.read()
        return text, json.loads(text)

    def _serialize(self, data):
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)

    def _write_text(self, text):
        # Process-unique temp name, so two writers can never rename each
        # other's file out from under themselves (see _ensure_db).
        tmp_path = f"{self.db_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_path, self.db_path)

    def _write(self, data):
        self._write_text(self._serialize(data))

    def _mutate(self, fn):
        """Read, let fn mutate the data in place, write back atomically.

        The whole read-modify-write runs under both locks, so it is atomic
        against the other threads of this process *and* against the other
        gunicorn workers.
        """
        with _lock, open(self.lock_path, "a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                before, data = self._read_raw()
                result = fn(data)
                # Mutations that change nothing are routine: every worker runs
                # the legacy migration on boot, and saving Settings posts values
                # that already stand there. Rewriting the whole database for
                # that is wasted I/O — and one more window to be interrupted in.
                after = self._serialize(data)
                if after != before:
                    self._write_text(after)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
            return result

    def _migrate_legacy_cards(self):
        """One-time upgrade from the pre-esp_id schema, where "cards" was
        keyed by card_id alone and carried a "last_seen_esp_id" field.
        Cards that never saw a device (no last_seen_esp_id) can't be
        migrated — there's nothing to attach them to — and are dropped.
        """

        def mutate(data):
            legacy = {
                key: card
                for key, card in data["cards"].items()
                if "esp_id" not in card
            }
            if not legacy:
                return 0
            for key, card in legacy.items():
                del data["cards"][key]
                esp_id = card.pop("last_seen_esp_id", None)
                if not esp_id:
                    continue
                card["esp_id"] = esp_id
                card["card_id"] = key
                data["cards"][_card_key(esp_id, key)] = card
            return len(legacy)

        self._mutate(mutate)

    # -- devices -------------------------------------------------------
    def list_devices(self):
        return self._read()["devices"]

    def touch_device(self, esp_id, ip, card_id, ts):
        def mutate(data):
            dev = data["devices"].setdefault(
                esp_id,
                {"first_seen": ts, "last_seen": ts, "ip": ip, "last_card_id": card_id, "alias": None},
            )
            dev["last_seen"] = ts
            dev["ip"] = ip
            dev["last_card_id"] = card_id
            return dev

        return self._mutate(mutate)

    def set_device_alias(self, esp_id, alias):
        def mutate(data):
            dev = data["devices"].get(esp_id)
            if dev is not None:
                dev["alias"] = alias or None
            return dev

        return self._mutate(mutate)

    def count_cards_for_device(self, esp_id):
        return sum(1 for c in self._read()["cards"].values() if c["esp_id"] == esp_id)

    def delete_device(self, esp_id):
        """Removes the device bookkeeping entry AND all of its card
        assignments (cascade) — the admin already confirmed the count
        client-side before this is called. Returns the number of card
        assignments removed."""

        def mutate(data):
            keys = [key for key, c in data["cards"].items() if c["esp_id"] == esp_id]
            for key in keys:
                del data["cards"][key]
            data["devices"].pop(esp_id, None)
            return len(keys)

        return self._mutate(mutate)

    # -- cards -----------------------------------------------------------
    def list_cards(self):
        return self._read()["cards"]

    def get_card(self, esp_id, card_id):
        return self._read()["cards"].get(_card_key(esp_id, card_id))

    def register_pending(self, esp_id, card_id, ts):
        """Registers a not-yet-known (esp_id, card_id) pair as 'pending'
        (concept §5.3)."""

        def mutate(data):
            key = _card_key(esp_id, card_id)
            if key in data["cards"]:
                card = data["cards"][key]
                card["last_seen"] = ts
                return card
            card = {
                "esp_id": esp_id,
                "card_id": card_id,
                "status": "pending",
                "name": "",
                "kind": "files",
                "play_mode": None,
                "stream_url": None,
                "files": [],
                "force_epoch": 0,
                "first_seen": ts,
                "last_seen": ts,
                "created_at": ts,
                "updated_at": ts,
            }
            data["cards"][key] = card
            return card

        return self._mutate(mutate)

    def touch_card_seen(self, esp_id, card_id, ts):
        def mutate(data):
            card = data["cards"].get(_card_key(esp_id, card_id))
            if card is not None:
                card["last_seen"] = ts
            return card

        return self._mutate(mutate)

    def save_assignment(self, esp_id, card_id, name, kind, play_mode, stream_url, files, play_root=""):
        """`play_root` is the folder the admin based the selection on, if they
        used "use folder" rather than ticking files by hand.

        The ESPuino is handed a folder, not a file list, and without this it
        has to guess that folder back from the common prefix of the paths -
        which is lossy. Pick a folder holding a single subfolder and the guess
        lands on the subfolder, one level below what was chosen; "random
        subfolder" then looks underneath it and finds nothing. Empty when the
        files were picked individually, and the device falls back to guessing,
        which is right for a selection that never had one folder behind it.
        """

        def mutate(data):
            ts = now_iso()
            key = _card_key(esp_id, card_id)
            card = data["cards"].setdefault(
                key,
                {
                    "esp_id": esp_id,
                    "card_id": card_id,
                    "status": "pending",
                    "force_epoch": 0,
                    "first_seen": ts,
                    "last_seen": ts,
                },
            )
            card["status"] = "assigned"
            card["name"] = name
            card["kind"] = kind
            card["play_mode"] = play_mode
            card["stream_url"] = stream_url
            card["files"] = files
            card["play_root"] = play_root or ""
            card["updated_at"] = ts
            return card

        return self._mutate(mutate)

    def bump_force_epoch(self, esp_id, card_id):
        def mutate(data):
            card = data["cards"].get(_card_key(esp_id, card_id))
            if card is not None:
                card["force_epoch"] = card.get("force_epoch", 0) + 1
                card["updated_at"] = now_iso()
            return card

        return self._mutate(mutate)

    def bump_force_epoch_all(self):
        def mutate(data):
            ts = now_iso()
            for card in data["cards"].values():
                card["force_epoch"] = card.get("force_epoch", 0) + 1
                card["updated_at"] = ts
            return len(data["cards"])

        return self._mutate(mutate)

    def delete_card(self, esp_id, card_id):
        def mutate(data):
            return data["cards"].pop(_card_key(esp_id, card_id), None)

        return self._mutate(mutate)

    # -- settings ----------------------------------------------------
    def get_settings(self):
        # Merge over defaults so a db.json predating a newly-added setting
        # (e.g. recursion_depth) still returns a usable value instead of
        # requiring an explicit migration step for every new setting.
        return {**_DEFAULT_DB["settings"], **self._read()["settings"]}

    def set_delete_mode(self, mode):
        def mutate(data):
            data["settings"]["delete_mode"] = mode
            return mode

        return self._mutate(mutate)

    def set_default_assign_scope(self, scope):
        def mutate(data):
            data["settings"]["default_assign_scope"] = scope
            return scope

        return self._mutate(mutate)

    def set_recursion_depth(self, depth):
        def mutate(data):
            data["settings"]["recursion_depth"] = depth
            return depth

        return self._mutate(mutate)

    def set_api_secret(self, secret):
        """secret is None to switch the API off (unless the environment sets one)."""

        def mutate(data):
            data["settings"]["api_secret"] = secret
            return secret

        return self._mutate(mutate)

    def set_password_hash(self, password_hash):
        """password_hash is None to disable the login requirement entirely."""

        def mutate(data):
            data["settings"]["password_hash"] = password_hash
            return password_hash

        return self._mutate(mutate)
