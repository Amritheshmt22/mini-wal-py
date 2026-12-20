"""One segment file, and the record framing inside it.

A record on disk is:

    +--------+--------+------------------+
    | length | crc32  | payload          |
    | 4 LE   | 4 LE   | `length` bytes   |
    +--------+--------+------------------+

The length comes first so a reader knows how much to read, and the checksum
comes next so it can tell whether what it read is what was written. Both are
needed: without a length a reader cannot skip a record, and without a checksum a
half-written record looks exactly like a complete one.

Payloads are opaque here. Interpreting them is the log's job, not the file's.
"""

import os
import struct
import zlib

HEADER = struct.Struct("<II")
HEADER_SIZE = HEADER.size
MAX_PAYLOAD = 64 * 1024 * 1024  # a length beyond this is treated as corruption


class TornRecord(Exception):
    """A record that was only partly written, almost always a crash."""


class CorruptRecord(Exception):
    """A record whose bytes do not match its checksum."""


def append_record(path, payload, sync=False):
    """Appends one framed record and returns the file offset it started at.

    The whole record goes out in a single ``write`` call. That is not a
    durability guarantee on its own - only fsync is - but it does mean the
    kernel sees one contiguous append, so a crash leaves either all of the
    record or a prefix of it, never a record with a hole in the middle.
    """
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload too large: {len(payload)} bytes")
    header = HEADER.pack(len(payload), zlib.crc32(payload) & 0xFFFFFFFF)
    offset = os.path.getsize(path) if os.path.exists(path) else 0
    with open(path, "ab") as f:
        f.write(header + payload)
        if sync:
            f.flush()
            os.fsync(f.fileno())
    return offset


def read_records(path):
    """Reads every intact record in a segment.

    Returns ``(payloads, valid_end, problem)``:

    * ``payloads`` is the list of payloads that verified.
    * ``valid_end`` is the byte offset just past the last good record, which is
      where a caller should truncate to drop a damaged tail.
    * ``problem`` is None, or a ``(kind, offset, detail)`` tuple describing the
      first record that did not verify.

    Reading stops at the first bad record. Everything after it is untrustworthy:
    if the length field is wrong then the offset of the next record is unknown,
    so continuing would be guessing.
    """
    payloads = []
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return payloads, 0, None

    pos = 0
    while pos < len(data):
        if len(data) - pos < HEADER_SIZE:
            return payloads, pos, ("torn", pos, "partial header at end of segment")
        length, crc = HEADER.unpack_from(data, pos)
        if length > MAX_PAYLOAD:
            return payloads, pos, ("corrupt", pos, f"length {length} is impossible")
        start = pos + HEADER_SIZE
        end = start + length
        if end > len(data):
            return payloads, pos, ("torn", pos, f"record claims {length} bytes, {len(data) - start} present")
        payload = data[start:end]
        if zlib.crc32(payload) & 0xFFFFFFFF != crc:
            return payloads, pos, ("corrupt", pos, "checksum mismatch")
        payloads.append(payload)
        pos = end
    return payloads, pos, None
