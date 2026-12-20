"""mini-wal-py: a write-ahead log with segment rotation and crash recovery."""

from .log import WriteAheadLog, decode_record, encode_record, open_log
from .segment import CorruptRecord, TornRecord, append_record, read_records

__all__ = [
    "WriteAheadLog",
    "open_log",
    "encode_record",
    "decode_record",
    "append_record",
    "read_records",
    "TornRecord",
    "CorruptRecord",
]

__version__ = "1.0.0"
