# mini-wal-py

A write-ahead log in Python, on the standard library only: length-and-checksum
framed records, segment rotation, crash recovery that truncates a torn tail,
and compaction. 25 tests, including one that cuts the log at every possible byte
offset and checks that what comes back is always a prefix of what went in.

A write-ahead log is the piece of a database that makes a crash survivable: write
the intent to an append-only file first, make sure it is on disk, and only then
change the real data. If the process dies, replay the log and the state returns.

## Real session

```
$ for i in 1 2 3; do python3 -m wal --dir /tmp/wal append --key "user:$i" --value "name $i"; done
{"appended": "user:1", "stats": {"segments": 1, "bytes": 33, ...}}
{"appended": "user:2", "stats": {"segments": 1, "bytes": 66, ...}}
{"appended": "user:3", "stats": {"segments": 1, "bytes": 99, ...}}

$ python3 -m wal --dir /tmp/wal append --key "user:1" --value "name one, updated"

$ python3 -m wal --dir /tmp/wal dump
{"key": "user:1", "value": "name 1"}
{"key": "user:2", "value": "name 2"}
{"key": "user:3", "value": "name 3"}
{"key": "user:1", "value": "name one, updated"}
```

Now a crash: cut the last record in half, then reopen.

```
$ truncate -s 93 /tmp/wal/wal-00000001.log     # 99 -> 93, mid-record

$ python3 -m wal --dir /tmp/wal verify
{
  "records": 3,
  "keys": 3,
  "truncated_bytes": 27,
  "problem": "torn record at offset 66: record claims 25 bytes, 19 present",
  "stats": {"segments": 1, "bytes": 66, ...}
}
```

Three records came back, the half-written one was dropped, and the file was
truncated back to 66 bytes so the next append starts at a clean boundary.

```
$ python3 -m wal --dir /tmp/wal compact
{"keys": 3, "segment": "wal-00000002.log"}
```

The four records became three: the duplicate key was collapsed to its latest
value, and the whole log is now one 66-byte segment.

The test suite:

```
$ python3 -m unittest discover -s tests
Ran 25 tests in 0.057s
OK
```

## What it does

- **Appends** key/value records, each framed with its length and CRC32.
- **Rotates** into a new segment when the active one passes a size limit.
- **Recovers** on open: every segment is read, a half-written record at the end
  of the last segment is dropped and the file truncated, and anything worse is
  reported as an error instead of being silently discarded.
- **Replays** records in write order across all segments, and gives the latest
  value per key.
- **Compacts** by writing one fresh segment with only the latest values and
  renaming it into place, so a crash during compaction leaves the old log usable.

## How it works

### The record format

```
+--------+--------+------------------+
| length | crc32  | payload          |
| 4 LE   | 4 LE   | `length` bytes   |
+--------+--------+------------------+
payload = key length (2 LE) | key (UTF-8) | value (bytes)
```

The length is first so a reader knows where the next record starts. The checksum
is second so a reader knows whether what it read is what was written. Both are
needed, and the two failure modes are different:

- **Torn**: the file ends before `length` bytes arrived. The process died
  mid-append. This is expected and the record is dropped.
- **Corrupt**: all the bytes are there and the checksum disagrees. Something
  other than a crash happened. This is reported, not dropped.

Reading stops at the first bad record either way, because a wrong length means
the position of every later record is unknown.

### One write call per record

`append_record` builds the header and payload and writes them with a single
`write`. That does not make the data durable - only `fsync` does, which is what
`sync=True` adds - but it does mean the kernel sees one contiguous append, so a
crash leaves all of a record or a prefix of it. A record with a hole in the
middle is the one state that would be unrecoverable, and one write avoids it.

### Why only the last segment may be truncated

A torn record at the end of the newest segment is the normal shape of a crash:
the process was writing and stopped. A bad record in an older segment is not a
crash, because those files were finished before the newer ones were started. It
means a disk error, a bug, or a file edited by hand, and quietly dropping data
there would hide the real problem. So recovery truncates only the tail and
reports everything else.

### Compaction never edits in place

`compact` writes `wal-compact.tmp`, fsyncs it, renames it to the next segment
name, and only then removes the old segments. A crash at any point leaves either
the old log or the new one - never a half-rewritten file. The rename is the
commit point, and it is atomic on POSIX.

### Replay is the contract

`replay()` yields records in write order across segments; `snapshot()` folds them
into the latest value per key. Everything else in the library exists to make
those two functions correct after a crash.

## Key files

| File | What is inside |
| --- | --- |
| `wal/segment.py` | The record framing: append, read, the torn/corrupt distinction. |
| `wal/log.py` | Segments, rotation, recovery, replay, snapshot, compaction. |
| `wal/__main__.py` | CLI: append, dump, verify, compact, stats. |
| `tests/test_wal.py` | 25 tests: framing, encoding, rotation, crash recovery, compaction. |

## How to run

Needs Python 3.8 or newer. No dependencies.

```bash
python3 -m unittest discover -s tests -v      # 25 tests
python3 -m wal --dir /tmp/wal append --key user:1 --value alice
python3 -m wal --dir /tmp/wal dump
python3 -m wal --dir /tmp/wal verify
python3 -m wal --dir /tmp/wal compact
```

As a library:

```python
from wal import open_log

log = open_log("/tmp/wal", max_segment_bytes=1 << 20, sync=True)
log.append("user:1", b"alice")
print(log.snapshot())      # {'user:1': b'alice'}
log.compact()
```

## What I learned

- **A checksum turns "looks right" into "is right".** Without one, a record whose
  payload was partly overwritten reads back as a shorter valid-looking record and
  the corruption only shows up much later, somewhere else.
- **Torn and corrupt are different failures and deserve different responses.**
  A torn tail is a crash: drop it. A bad checksum is damage: report it. The first
  version of this treated both as "drop it", which would have silently eaten data
  on a bad disk.
- **Truncation is measured from the record start, not the cut point.** Cutting
  three bytes off the end drops a whole 15-byte record, because a partial record
  is not usable. My first test asserted the wrong number and the code was right.
- **Only the newest segment may be truncated**, for the reason above: older
  segments were closed cleanly, so damage there is not a crash.
- **One write per record, and rename for compaction.** Both are about leaving no
  state that cannot be recovered: either the old bytes or the new ones, never a
  mixture.
- **The crash test is the test that matters.** Cutting the file at every byte
  offset from 0 to its full size, reopening, and checking the result is always a
  prefix - and that appending still works afterwards - is the only test that
  actually exercises recovery rather than describing it.

## Limits and next steps

- Single writer, no locking: two processes opening the same directory will
  corrupt it.
- No group commit and no batching; `sync=True` fsyncs every append, which is
  correct and slow.
- No index, so `snapshot()` and compaction are O(records); a real store keeps an
  in-memory key index with the latest offset per key.
- Records are not deleted, only compacted; there is no tombstone or TTL.
- Values are held in memory during replay, so a very large log needs a streaming
  reader.
- Next steps: an offset index for point lookups, group commit, tombstones for
  deletes, and a checksum over the header as well as the payload.

## AI assistance

Built with an AI pair programmer (Instinct) writing code, tests and this README
alongside me. The design decisions (length-then-checksum framing, the
torn-versus-corrupt split, truncating only the newest segment, compaction by
rename), the exhaustive truncation test, and the session transcript in this
README were done in the same session. Treat it as AI-assisted work, not purely
hand-written code.
