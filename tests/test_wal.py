import os
import shutil
import struct
import tempfile
import unittest
import zlib

from wal import open_log, read_records
from wal.log import WriteAheadLog, decode_record, encode_record
from wal import segment


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wal-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def path(self, name="wal-00000001.log"):
        return os.path.join(self.dir, name)

    def fresh_copy(self, name="copy"):
        dest = os.path.join(tempfile.mkdtemp(prefix="wal-copy-"), name)
        shutil.copytree(self.dir, dest)
        self.addCleanup(shutil.rmtree, os.path.dirname(dest), True)
        return dest


class TestRecordFraming(TempDirTest):
    def test_layout_is_length_then_crc_then_payload(self):
        segment.append_record(self.path(), b"hello")
        with open(self.path(), "rb") as f:
            raw = f.read()
        length, crc = struct.unpack_from("<II", raw, 0)
        self.assertEqual(length, 5)
        self.assertEqual(crc, zlib.crc32(b"hello") & 0xFFFFFFFF)
        self.assertEqual(raw[8:], b"hello")

    def test_round_trip_of_many_records(self):
        for i in range(100):
            segment.append_record(self.path(), f"payload {i}".encode())
        payloads, valid_end, problem = read_records(self.path())
        self.assertIsNone(problem)
        self.assertEqual(len(payloads), 100)
        self.assertEqual(valid_end, os.path.getsize(self.path()))

    def test_impossible_length_is_reported_not_allocated(self):
        # A length field of 4 GB must be rejected before anything is allocated.
        with open(self.path(), "wb") as f:
            f.write(struct.pack("<II", 0xFFFFFFFF, 0) + b"x")
        payloads, valid_end, problem = read_records(self.path())
        self.assertEqual(payloads, [])
        self.assertEqual(valid_end, 0)
        self.assertEqual(problem[0], "corrupt")
        self.assertIn("impossible", problem[2])

    def test_checksum_mismatch_is_reported(self):
        segment.append_record(self.path(), b"hello")
        with open(self.path(), "r+b") as f:
            f.seek(9)
            f.write(b"j")  # one byte of the payload changed
        payloads, _, problem = read_records(self.path())
        self.assertEqual(payloads, [])
        self.assertEqual(problem[0], "corrupt")
        self.assertIn("checksum", problem[2])

    def test_missing_file_reads_as_empty(self):
        payloads, valid_end, problem = read_records(os.path.join(self.dir, "nope.log"))
        self.assertEqual((payloads, valid_end, problem), ([], 0, None))


class TestKeyValueEncoding(unittest.TestCase):
    def test_round_trip(self):
        key, value = "user:1", b"\x00\x01binary"
        self.assertEqual(decode_record(encode_record(key, value)), (key, value))

    def test_unicode_key(self):
        key = "उपयोगकर्ता:४२"
        self.assertEqual(decode_record(encode_record(key, b"v"))[0], key)

    def test_empty_value(self):
        self.assertEqual(decode_record(encode_record("k", b"")), ("k", b""))

    def test_truncated_payload_is_an_error(self):
        payload = encode_record("key", b"value")
        with self.assertRaises(ValueError):
            decode_record(payload[:2])
        with self.assertRaises(ValueError):
            decode_record(struct.pack("<H", 99) + b"short")


class TestAppendAndReplay(TempDirTest):
    def test_records_come_back_in_order(self):
        log = open_log(self.dir)
        for i in range(20):
            log.append(f"k{i}", f"v{i}")
        self.assertEqual(
            list(log.replay()),
            [(f"k{i}", f"v{i}".encode()) for i in range(20)],
        )

    def test_reopening_sees_everything(self):
        log = open_log(self.dir)
        for i in range(5):
            log.append("key", f"value {i}")
        log.close()

        again = open_log(self.dir)
        self.assertEqual(len(list(again.replay())), 5)
        self.assertEqual(again.snapshot(), {"key": b"value 4"})

    def test_snapshot_keeps_the_latest_value_per_key(self):
        log = open_log(self.dir)
        log.append("a", "first")
        log.append("b", "only")
        log.append("a", "second")
        self.assertEqual(log.snapshot(), {"a": b"second", "b": b"only"})

    def test_empty_log(self):
        log = open_log(self.dir)
        self.assertEqual(list(log.replay()), [])
        self.assertEqual(log.snapshot(), {})
        self.assertEqual(log.stats()["segments"], 1)

    def test_binary_and_large_values(self):
        log = open_log(self.dir)
        blob = bytes(range(256)) * 100
        log.append("blob", blob)
        log.append("empty", b"")
        snap = log.snapshot()
        self.assertEqual(snap["blob"], blob)
        self.assertEqual(snap["empty"], b"")


class TestRotation(TempDirTest):
    def test_rotation_creates_new_segments_and_keeps_order(self):
        log = open_log(self.dir, max_segment_bytes=100)
        for i in range(50):
            log.append(f"key{i}", "x" * 40)
        stats = log.stats()
        self.assertGreater(stats["segments"], 1)
        names = sorted(n for n in os.listdir(self.dir) if n.startswith("wal-"))
        self.assertEqual(len(names), stats["segments"])
        self.assertEqual(len(list(log.replay())), 50)

    def test_replay_crosses_segment_boundaries_in_order(self):
        log = open_log(self.dir, max_segment_bytes=60)
        for i in range(10):
            log.append("k", f"v{i}")
        log.close()
        again = open_log(self.dir, max_segment_bytes=60)
        self.assertEqual([v for _, v in again.replay()], [f"v{i}".encode() for i in range(10)])


class TestCrashRecovery(TempDirTest):
    def write_ten(self):
        log = open_log(self.dir, max_segment_bytes=1 << 20)
        for i in range(10):
            log.append("k", f"value {i}")
        log.close()

    def test_every_truncation_point_recovers_a_prefix(self):
        # The real test of a WAL: cut the file at every possible byte offset and
        # check that what comes back is a prefix of what went in, that the
        # damaged tail is dropped, and that the log is writable afterwards.
        self.write_ten()
        size = os.path.getsize(self.path())
        for cut in range(size + 1):
            with self.subTest(cut=cut):
                crash = self.fresh_copy(f"cut{cut}")
                with open(os.path.join(crash, "wal-00000001.log"), "r+b") as f:
                    f.truncate(cut)

                log = open_log(crash)
                self.assertIsNone(log.recovery["error"], log.recovery["error"])
                recovered = [v for _, v in log.replay()]
                self.assertEqual(recovered, [f"value {i}".encode() for i in range(len(recovered))])
                self.assertLessEqual(len(recovered), 10)
                # The file is now clean, and appending must continue from there.
                log.append("k", "after crash")
                log.close()

                again = open_log(crash)
                values = [v for _, v in again.replay()]
                self.assertEqual(values[-1], b"after crash")
                self.assertEqual(len(values), len(recovered) + 1)

    def test_a_torn_tail_is_truncated_and_reported(self):
        self.write_ten()
        size = os.path.getsize(self.path())
        with open(self.path(), "r+b") as f:
            f.truncate(size - 3)  # drop part of the last record
        cut_size = os.path.getsize(self.path())
        log = open_log(self.dir)
        # The whole last record goes, not just the three missing bytes: a record
        # is only usable if all of it is there, so recovery truncates back to
        # the start of the damaged record.
        self.assertIn("torn", log.recovery["problem"])
        self.assertGreater(log.recovery["truncated_bytes"], 3)
        self.assertEqual(len(list(log.replay())), 9)
        # The file now ends exactly where the last good record ended.
        self.assertEqual(os.path.getsize(self.path()), cut_size - log.recovery["truncated_bytes"])

    def test_corruption_in_the_last_segment_is_an_error_not_a_silent_drop(self):
        # A bad checksum is not a crash: the bytes are all there and they are
        # wrong. Dropping them would hide a real problem.
        self.write_ten()
        with open(self.path(), "r+b") as f:
            f.seek(12)  # inside the first record's payload
            f.write(b"\xff")
        log = open_log(self.dir)
        self.assertIsNotNone(log.recovery["error"])
        self.assertIn("checksum", log.recovery["error"])

    def test_corruption_in_an_earlier_segment_is_an_error(self):
        log = open_log(self.dir, max_segment_bytes=80)
        for i in range(20):
            log.append("k", f"value {i}")
        log.close()
        first = sorted(n for n in os.listdir(self.dir) if n.startswith("wal-"))[0]
        with open(os.path.join(self.dir, first), "r+b") as f:
            f.seek(10)
            f.write(b"\xff")
        again = open_log(self.dir, max_segment_bytes=80)
        self.assertIsNotNone(again.recovery["error"])
        self.assertIn(first, again.recovery["error"])

    def test_partial_header_at_the_end_is_torn(self):
        self.write_ten()
        with open(self.path(), "ab") as f:
            f.write(b"\x01\x02\x03")  # three bytes of a header, then nothing
        log = open_log(self.dir)
        self.assertIn("torn", log.recovery["problem"])
        self.assertEqual(log.recovery["truncated_bytes"], 3)


class TestCompaction(TempDirTest):
    def test_compaction_keeps_only_the_latest_values(self):
        log = open_log(self.dir)
        for i in range(100):
            log.append(f"key{i % 5}", f"value {i}")
        before = os.path.getsize(os.path.join(self.dir, log.stats()["active"]))
        result = log.compact()
        self.assertEqual(result["keys"], 5)
        self.assertEqual(log.snapshot(), {f"key{i}": f"value {i + 95}".encode() for i in range(5)})
        after = os.path.getsize(os.path.join(self.dir, log.stats()["active"]))
        self.assertLess(after, before)

    def test_compaction_leaves_one_segment_and_no_leftovers(self):
        log = open_log(self.dir, max_segment_bytes=100)
        for i in range(30):
            log.append("k", f"value {i}")
        self.assertGreater(log.stats()["segments"], 1)
        log.compact()
        names = sorted(n for n in os.listdir(self.dir))
        self.assertEqual(len(names), 1)
        self.assertFalse(any(n.endswith(".tmp") for n in names))

    def test_reopening_after_compaction(self):
        log = open_log(self.dir)
        log.append("a", "1")
        log.append("a", "2")
        log.compact()
        log.close()
        again = open_log(self.dir)
        self.assertEqual(again.snapshot(), {"a": b"2"})

    def test_a_leftover_temp_file_does_not_break_opening(self):
        # A crash during compaction leaves wal-compact.tmp behind. It must be
        # ignored: the previous segments are still the truth.
        log = open_log(self.dir)
        log.append("a", "1")
        with open(os.path.join(self.dir, "wal-compact.tmp"), "wb") as f:
            f.write(b"garbage from a crashed compaction")
        again = open_log(self.dir)
        self.assertEqual(again.snapshot(), {"a": b"1"})


if __name__ == "__main__":
    unittest.main()
