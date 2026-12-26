"""Proof of a previous successful resume decode. This is not a substitute for final verification."""
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import threading
from pathlib import Path


def context_key(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                                     sort_keys=True).encode("ascii")).hexdigest()


def file_id(path):
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def is_linklike(path):
    """Refuse symlinks, NTFS junctions, and other reparse points in the private cache."""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(entry.st_mode) or bool(getattr(entry, "st_file_attributes", 0)
                                                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


_TOOL_CACHE = {}
_TOOL_LOCK = threading.Lock()


def _binary_digest(path, stopped):
    path = Path(path).resolve()
    initial = file_id(path)
    key = (str(path), tuple(initial))
    with _TOOL_LOCK:
        value = _TOOL_CACHE.get(key)
    if value:
        return value
    h = hashlib.sha256()
    with path.open("rb") as f:
        while not stopped():
            block = f.read(1024 * 1024)
            if not block:
                break
            h.update(block)
        else:
            return None
    if stopped() or file_id(path) != initial:
        return None
    value = h.hexdigest()
    with _TOOL_LOCK:
        if len(_TOOL_CACHE) >= 8:
            _TOOL_CACHE.clear()
        _TOOL_CACHE[key] = value
    return value


def receipt_context(src_id, fingerprint, settings, bounds, seg_args, merge_args,
                    audio_in_parts, tail_revision, ffmpeg, ffprobe, stopped):
    """A full tool digest binds even local/identically versioned binaries."""
    try:
        tools = [_binary_digest(get_binary(), stopped) for get_binary in (ffmpeg, ffprobe)]
        if not all(tools):
            return None
        return context_key({"validator_rev": 1, "src_id": src_id, "job": fingerprint,
                            "settings": settings, "tail": tail_revision, "bounds": bounds,
                            "streams": seg_args, "merge": merge_args, "audio_in_parts": audio_in_parts,
                            "executables": tools})
    except (OSError, ValueError, TypeError):
        return None


def decode_resume_stream(command, stopped, flags):
    """Decode a legacy segment; keep only 'any stderr' for receipt eligibility, not its contents."""
    if stopped():
        return -1, False
    saw_error = threading.Event()
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, **flags)
    def drain():
        with proc.stderr:
            while proc.stderr.read(16 * 1024):
                saw_error.set()
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        while True:
            if stopped():
                return -1, False
            try:
                code = proc.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                continue
            reader.join()
            return code, not saw_error.is_set()
    finally:
        if proc.poll() is None:
            # Only the child created above, never a user's independent FFmpeg process.
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        reader.join()


class PartReceipt:
    """An optional cache; I/O/parse failures fall back to the original validation."""
    def __init__(self, part, key, source_unchanged=lambda: True):
        self.part = part
        self.path = part.with_name(part.name + ".checked.json")
        self.key = key
        self.source_unchanged = source_unchanged

    def _hash(self, stopped):
        h = hashlib.sha256()
        with self.part.open("rb") as stream:
            while not stopped():
                block = stream.read(1024 * 1024)
                if not block:
                    return h.hexdigest()
                h.update(block)
        return None

    def lookup(self, stopped):
        """True=identical verified bytes, False=known invalidated/changed; None=deep scan."""
        try:
            if (not self.source_unchanged() or is_linklike(self.part.parent) or is_linklike(self.part)
                    or is_linklike(self.path) or self.path.stat().st_size > 2048):
                return None
            receipt = json.loads(self.path.read_bytes())
            if not isinstance(receipt, dict) or receipt.get("key") != self.key:
                return None
            digest = receipt.get("sha256")
            if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                return None
            before = file_id(self.part)
            if (receipt.get("size") == before[2] and self._hash(stopped) == digest
                    and file_id(self.part) == before and self.source_unchanged()):
                return True
            if stopped():
                return False
            # Do not accept changed data as the previously checked segment. Clear only this
            # receipt; if re-encoded cleanly, the replacement may be verified on a future run.
            self.path.unlink(missing_ok=True)
            return False
        except (OSError, ValueError, TypeError, UnicodeError):
            return None

    def record(self, initial_id, stopped):
        """Only after metadata/duration and a full zero-error decode. Never trust concurrent writes."""
        tmp = None
        try:
            if (stopped() or not self.source_unchanged() or is_linklike(self.part.parent)
                    or is_linklike(self.part) or is_linklike(self.path) or file_id(self.part) != initial_id):
                return
            digest = self._hash(stopped)
            if not digest or file_id(self.part) != initial_id or stopped():
                return
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.part.parent,
                                              prefix=self.path.name + ".", suffix=".tmp", delete=False) as f:
                tmp = Path(f.name)
                json.dump({"key": self.key, "size": initial_id[2], "sha256": digest}, f)
                f.flush()
            if not stopped() and file_id(self.part) == initial_id and self.source_unchanged():
                os.replace(tmp, self.path)
        except (OSError, ValueError):
            pass
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
