"""A write-ahead log: append-only records, segment rotation, crash recovery.

The idea a WAL exists for: never modify the real data structure first. Write the
intent to a log, make sure it is on disk, and only then apply it. If the process
dies, replay the log on startup and the state comes back. The log is append-only
because appending is the only file operation that is cheap and safe to interrupt.

Recovery is the interesting part, and it is deliberately unglamorous: read every
segment in order, keep the records that verify, and if the last segment ends in a
half-written record, truncate it there. A half-written record at the end is not
corruption, it is a crash, and the correct response is to drop it.
"""

import os
import re
import shutil
import struct

from . import segment

SEGMENT_RE = re.compile(r"^wal-(\d{8})\.log$")
KEY_LEN = struct.Struct("<H")


def encode_record(key, value):
    """Encodes a key/value pair as one payload: key length, key, value."""
    key_bytes = key.encode("utf-8")
    if len(key_bytes) > 0xFFFF:
        raise ValueError("key is too long")
    return KEY_LEN.pack(len(key_bytes)) + key_bytes + value


def decode_record(payload):
    """Reverses :func:`encode_record`."""
    if len(payload) < KEY_LEN.size:
        raise ValueError("payload is too short to hold a key length")
    (key_len,) = KEY_LEN.unpack_from(payload, 0)
    start = KEY_LEN.size
    end = start + key_len
    if end > len(payload):
        raise ValueError("payload key length runs past the payload")
    return payload[start:end].decode("utf-8"), payload[end:]


class WriteAheadLog:
    """An append-only log of key/value records, split into segments."""

    def __init__(self, directory, max_segment_bytes=1 << 20, sync=False):
        self.directory = directory
        self.max_segment_bytes = max_segment_bytes
        self.sync = sync
        os.makedirs(directory, exist_ok=True)
        self._segments = self._list_segments()
        self.recovery = self._recover()
        if not self._segments:
            self._segments = [self._next_segment_path()]
        self._active = self._segments[-1]

    # --- recovery ---------------------------------------------------------

    def _list_segments(self):
        names = [n for n in os.listdir(self.directory) if SEGMENT_RE.match(n)]
        names.sort()
        return [os.path.join(self.directory, n) for n in names]

    def _next_segment_path(self):
        numbers = [int(SEGMENT_RE.match(os.path.basename(p)).group(1)) for p in self._segments]
        nxt = (max(numbers) + 1) if numbers else 1
        return os.path.join(self.directory, f"wal-{nxt:08d}.log")

    def _recover(self):
        """Scans every segment, truncates a torn tail, and reports what it found.

        Only the last segment may be truncated. A bad record in an earlier
        segment means something other than a crash happened - a disk error, a
        bug, a file edited by hand - and silently dropping data there would hide
        a real problem, so it is reported as an error instead.
        """
        info = {"records": 0, "truncated_bytes": 0, "problem": None, "error": None}
        for index, path in enumerate(self._segments):
            payloads, valid_end, problem = segment.read_records(path)
            info["records"] += len(payloads)
            if problem is None:
                continue
            kind, offset, detail = problem
            is_last = index == len(self._segments) - 1
            if not is_last:
                info["error"] = f"{os.path.basename(path)}: {kind} record at offset {offset}: {detail}"
                break
            if kind == "torn":
                # A crash mid-append: drop the partial record and carry on.
                size = os.path.getsize(path)
                with open(path, "r+b") as f:
                    f.truncate(valid_end)
                info["truncated_bytes"] = size - valid_end
                info["problem"] = f"torn record at offset {offset}: {detail}"
                break
            # A bad checksum in the last segment is corruption, not a crash.
            info["error"] = f"{os.path.basename(path)}: {kind} record at offset {offset}: {detail}"
            break
        return info

    # --- writing ----------------------------------------------------------

    def append(self, key, value):
        """Appends one record, rotating first if the active segment is full."""
        if isinstance(value, str):
            value = value.encode("utf-8")
        if os.path.exists(self._active) and os.path.getsize(self._active) >= self.max_segment_bytes:
            self.rotate()
        payload = encode_record(key, value)
        offset = segment.append_record(self._active, payload, sync=self.sync)
        return offset

    def rotate(self):
        """Starts a new segment. The old one is left untouched."""
        self._segments.append(self._next_segment_path())
        self._active = self._segments[-1]
        return self._active

    # --- reading ----------------------------------------------------------

    def replay(self):
        """Yields every intact (key, value) record in write order."""
        for path in self._segments:
            payloads, _, problem = segment.read_records(path)
            for payload in payloads:
                yield decode_record(payload)
            if problem is not None:
                # Recovery already handled the tail; nothing after it is readable.
                return

    def snapshot(self):
        """The latest value for each key, as replay would produce it."""
        latest = {}
        for key, value in self.replay():
            latest[key] = value
        return latest

    def stats(self):
        sizes = [os.path.getsize(p) for p in self._segments if os.path.exists(p)]
        return {
            "segments": len(self._segments),
            "bytes": sum(sizes),
            "active": os.path.basename(self._active),
            "records_recovered": self.recovery["records"],
            "truncated_bytes": self.recovery["truncated_bytes"],
        }

    # --- compaction -------------------------------------------------------

    def compact(self):
        """Rewrites the log as one segment holding only the latest value per key.

        The new segment is written next to the old ones and renamed into place,
        so a crash during compaction leaves the previous log intact. That is the
        whole reason compaction is safe: it never modifies a file in place.
        """
        latest = self.snapshot()
        tmp_dir = self.directory
        tmp_path = os.path.join(tmp_dir, "wal-compact.tmp")
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        open(tmp_path, "wb").close()
        for key, value in latest.items():
            segment.append_record(tmp_path, encode_record(key, value), sync=True)

        final = self._next_segment_path()
        os.replace(tmp_path, final)

        old = [p for p in self._segments if os.path.abspath(p) != os.path.abspath(final)]
        self._segments = [final]
        self._active = final
        for path in old:
            if os.path.exists(path):
                os.remove(path)
        return {"keys": len(latest), "segment": os.path.basename(final)}

    def close(self):
        """Nothing to flush: every append was written straight through."""
        return None


def open_log(directory, **kwargs):
    """Opens (and recovers) a log. Convenience wrapper for the common case."""
    return WriteAheadLog(directory, **kwargs)


def copy_dir(source, destination):
    """Test helper: copies a log directory so a crash can be simulated."""
    shutil.copytree(source, destination, dirs_exist_ok=True)
    return destination
