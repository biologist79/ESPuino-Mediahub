"""Access to the media library under MEDIA_DIR.

The admin mounts their own existing library into the container (see
docker-compose.yml) and cards only *point* at files/folders there (concept:
the hub is the source of truth for playMode and file list, not for the bytes
themselves). This module resolves browser-supplied relative paths safely
against the library root and lists/hashes files on demand.

Writing is the exception, and opt-in: when the library is mounted writable
(MEDIAHUB_MEDIA_ACCESS=rw), the admin can manage it from the browser - for a
hub on a Raspberry Pi whose library lives on another computer. save_upload()
adds files (never replacing one), delete_entry() removes a file or folder;
the caller is responsible for not deleting anything a card still plays.
"""

import hashlib
import os
import shutil
import tempfile

# Extensions the ESPuino firmware actually recognizes as playable audio
# (see `fileValid()` / `audioFileSufix` in src/SdCard.cpp). Playlist formats
# (.m3u, .pls, ...) are deliberately excluded — MediaHub doesn't support
# LOCAL_M3U (see concept §7.2); selecting a whole folder already covers the
# "multiple tracks" case.
AUDIO_EXTENSIONS = {".mp3", ".aac", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".opus"}


def is_audio_file(name):
    return os.path.splitext(name)[1].lower() in AUDIO_EXTENSIONS


def resolve(media_root, relpath):
    """Resolves a browser-supplied relative path against media_root.

    Returns the absolute path, or None if it would escape media_root
    (traversal attempt) or media_root itself doesn't exist.
    """
    media_root = os.path.realpath(media_root)
    relpath = (relpath or "").strip().strip("/")
    candidate = os.path.realpath(os.path.join(media_root, relpath))
    if candidate != media_root and not candidate.startswith(media_root + os.sep):
        return None
    return candidate


def list_directory(media_root, relpath):
    """Lists one directory level: subfolders and audio files, dirs first,
    both natural-sorted case-insensitively. Returns None if relpath doesn't
    resolve to a directory inside media_root.
    """
    abs_path = resolve(media_root, relpath)
    if abs_path is None or not os.path.isdir(abs_path):
        return None

    dirs, files = [], []
    try:
        with os.scandir(abs_path) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append(entry.name)
                    elif entry.is_file(follow_symlinks=False) and is_audio_file(entry.name):
                        files.append(entry.name)
                except OSError:
                    # Individual entry unreadable (permissions, broken symlink, ...) — skip it,
                    # don't fail the whole listing over one bad entry.
                    continue
    except OSError:
        # Directory itself not readable/traversable by the container's user.
        return None

    dirs.sort(key=str.casefold)
    files.sort(key=str.casefold)
    return {"dirs": dirs, "files": files}


def list_audio_files_in_directory(media_root, relpath):
    """Relative paths (media_root-rooted) of all direct audio file children
    of relpath, sorted. Used for the "use this whole folder" selection.
    """
    listing = list_directory(media_root, relpath)
    if listing is None:
        return []
    relpath = (relpath or "").strip().strip("/")
    return [f"{relpath}/{name}" if relpath else name for name in listing["files"]]


def list_audio_files_recursive(media_root, relpath, max_depth):
    """All audio files under relpath, descending up to max_depth levels of
    subfolders (0 = relpath's own files only). Used for "use folder" when
    the card's play mode is one of the recursive ones (manifest.py
    RECURSIVE_PLAY_MODES) — mirrors what the ESPuino itself would recurse
    into, capped so a huge library can't produce an unbounded manifest.
    """
    results = []

    def walk(rel, depth_left):
        listing = list_directory(media_root, rel)
        if listing is None:
            return
        base = rel.strip("/")
        for name in listing["files"]:
            results.append(f"{base}/{name}" if base else name)
        if depth_left <= 0:
            return
        for name in listing["dirs"]:
            child = f"{base}/{name}" if base else name
            walk(child, depth_left - 1)

    walk(relpath, max_depth)
    results.sort()
    return results


def stat_and_hash(media_root, relpath):
    """Validates relpath is a real, readable audio file inside media_root and
    returns {"path", "size", "sha256"} (path normalized with forward
    slashes), or None if it doesn't qualify — including when the container's
    user lacks read permission on the file (directory listing and file
    reading are separate Unix permissions; a file can be visible in the
    browser yet unreadable, e.g. mode 600 owned by someone else).
    """
    abs_path = resolve(media_root, relpath)
    if abs_path is None or not os.path.isfile(abs_path) or not is_audio_file(abs_path):
        return None

    hasher = hashlib.sha256()
    size = 0
    try:
        with open(abs_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
    except OSError:
        return None

    normalized = os.path.relpath(abs_path, os.path.realpath(media_root)).replace(os.sep, "/")
    return {"path": normalized, "size": size, "sha256": hasher.hexdigest()}


class LibraryError(Exception):
    """A write the library refused. `reason` is one of: "invalid_name",
    "not_audio", "exists", "incomplete", "not_found" - the caller turns it
    into a message."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def is_writable(media_root):
    """Whether files can be added to the library at all - False for the
    default read-only mount, and for a writable one the container's user
    doesn't own."""
    return os.path.isdir(media_root) and os.access(media_root, os.W_OK | os.X_OK)


def _clean_parts(relpath, allow_empty):
    """Splits a browser-supplied relative path into its components, refusing
    anything that isn't a plain name: "..", ".", empty segments in the middle,
    backslashes, NUL, and names starting with "." (the listing hides those,
    so an upload must not create files it would never show)."""
    relpath = (relpath or "").strip().strip("/")
    if not relpath:
        if allow_empty:
            return []
        raise LibraryError("invalid_name")
    parts = relpath.split("/")
    for part in parts:
        if not part or part.startswith(".") or "\\" in part or "\0" in part or part != part.strip():
            raise LibraryError("invalid_name")
    return parts


def save_upload(media_root, target_dir, name, stream, length):
    """Writes one uploaded file to <target_dir>/<name> inside media_root and
    returns its library-relative path. `name` may itself contain subfolders
    (a folder upload keeps its structure); missing folders are created.

    Streams to a hidden temp file next to the target and only renames it into
    place once all `length` bytes arrived, so an aborted upload never leaves a
    truncated track behind for a card to pick. Never overwrites: a card stores
    each file's size and hash, and silently swapping the bytes behind one
    would break every ESPuino that already cached it.
    """
    parts = _clean_parts(target_dir, allow_empty=True) + _clean_parts(name, allow_empty=False)
    if not is_audio_file(parts[-1]):
        raise LibraryError("not_audio")

    relpath = "/".join(parts)
    abs_path = resolve(media_root, relpath)
    if abs_path is None:
        raise LibraryError("invalid_name")
    if os.path.lexists(abs_path):
        raise LibraryError("exists")

    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    # makedirs may have walked through a symlinked folder - check again where
    # the file really ends up.
    if resolve(media_root, os.path.relpath(parent, os.path.realpath(media_root))) is None:
        raise LibraryError("invalid_name")

    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".upload-", suffix=".part")
    try:
        written = 0
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
        if written != length:
            raise LibraryError("incomplete")
        # mkstemp creates 0600; the file should be as readable as the rest of
        # the library (e.g. for a Samba share of the same folder).
        os.chmod(tmp_path, 0o644)
        if os.path.lexists(abs_path):
            raise LibraryError("exists")
        os.replace(tmp_path, abs_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    return relpath


def list_directory_detailed(media_root, relpath):
    """Like list_directory(), but each file comes with its size - for the
    library management on the Media page. Files whose size can't be read
    are still listed, with size None."""
    listing = list_directory(media_root, relpath)
    if listing is None:
        return None
    base = resolve(media_root, relpath)
    files = []
    for name in listing["files"]:
        try:
            size = os.stat(os.path.join(base, name)).st_size
        except OSError:
            size = None
        files.append({"name": name, "size": size})
    return {"dirs": listing["dirs"], "files": files}


def delete_entry(media_root, relpath):
    """Permanently removes one audio file, or one folder with everything in
    it, and returns "file" or "dir". The library root itself, hidden names
    and non-audio files can't be targeted (the browser never shows them).

    A symlink is removed as a link - resolve() would follow it, and the
    target may be a folder the admin never meant to delete, or one outside
    the library altogether. rmtree() likewise only unlinks symlinks it
    meets inside a folder instead of descending into them.
    """
    parts = _clean_parts(relpath, allow_empty=False)
    parent = resolve(media_root, "/".join(parts[:-1]))
    if parent is None:
        raise LibraryError("invalid_name")
    abs_path = os.path.join(parent, parts[-1])

    if os.path.islink(abs_path):
        os.unlink(abs_path)
        return "file"
    if os.path.isdir(abs_path):
        shutil.rmtree(abs_path)
        return "dir"
    if os.path.isfile(abs_path):
        if not is_audio_file(abs_path):
            raise LibraryError("not_audio")
        os.remove(abs_path)
        return "file"
    raise LibraryError("not_found")
