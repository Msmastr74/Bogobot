"""Record format of the compact monitor archive (`monitor.bga`).

Version 1 records are `dt,value;`. Version 2 records are `dt,value,arrangement;`,
where the arrangement holds one letter per section (`a` = 1, `b` = 2, ...) and is
empty when it was not available.
"""

from array import array
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
import re

import numpy as np
from numpy.typing import NDArray


MONITOR_ARCHIVE_VERSION = 2
SUPPORTED_MONITOR_ARCHIVE_VERSIONS = frozenset({1, 2})
MAX_ARRANGEMENT_VALUE = 26

_HEADER_RE = re.compile(rb'\{"version":(\d+),"base_epoch_time":([0-9.eE+-]+)')


def encode_arrangement(values: Sequence[int]) -> str:
    """Encode section values as letters, or return an empty string if they do not fit."""
    if not values or any(value < 1 or value > MAX_ARRANGEMENT_VALUE for value in values):
        return ""
    return "".join(chr(ord("a") + value - 1) for value in values)


def decode_arrangement(text: str) -> tuple[int, ...]:
    return tuple(ord(letter) - ord("a") + 1 for letter in text)


def format_record(dt_centiseconds: int, value: int, arrangement: Sequence[int] = ()) -> str:
    return f"{dt_centiseconds},{value},{encode_arrangement(arrangement)};"


def parse_record(token: str) -> tuple[int, int, tuple[int, ...]]:
    """Parse one record without its trailing `;`. Raises ValueError if malformed."""
    parts = token.split(",")
    if len(parts) not in (2, 3):
        raise ValueError(f"Malformed monitor archive record: {token!r}")
    arrangement = decode_arrangement(parts[2]) if len(parts) == 3 else ()
    return int(parts[0]), int(parts[1]), arrangement


@lru_cache(maxsize=2)
def _read_headers(path: Path, size: int, mtime_ns: int) -> NDArray[np.float64]:
    """List the body start, body end, version and time of every chunk, one per row.

    The size and modification time are only there to refresh the cache.
    """
    headers = array("d")
    position = 0
    # Reading line by line keeps the rest of the file out of memory.
    with path.open("rb") as f:
        for line in f:
            if line.startswith(b"{"):
                if headers:
                    headers[-3] = position
                match = _HEADER_RE.match(line)
                if match is not None:
                    body_start = position + len(line)
                    headers.extend((body_start, size, int(match.group(1)), float(match.group(2))))
            position += len(line)
    return np.array(headers, dtype=np.float64).reshape(-1, 4)


def read_ticks(
    path: Path,
    start_timestamp: float,
    end_timestamp: float,
) -> tuple[NDArray[np.float64], NDArray[np.int64]]:
    """Return the sorted timestamps and values archived within an interval."""
    timestamps: list[float] = []
    values: list[int] = []
    stat = path.stat() if path.exists() else None
    if stat is not None and stat.st_size > 0:
        headers = _read_headers(path, stat.st_size, stat.st_mtime_ns)
        # Every header is checked because chunk times can step backwards. A chunk normally
        # covers minutes, and one day leaves room for a pause within it.
        times = headers[:, 3]
        nearby = headers[(times <= end_timestamp) & (times >= start_timestamp - 24 * 60 * 60)]
        with path.open("rb") as f:
            for body_start, body_end, version, timestamp in nearby.tolist():
                if int(version) not in SUPPORTED_MONITOR_ARCHIVE_VERSIONS:
                    continue
                f.seek(int(body_start))
                body = f.read(int(body_end - body_start)).decode("ascii", errors="ignore")
                for token in body.split(";"):
                    try:
                        dt_centiseconds, value, _ = parse_record(token.strip())
                    except ValueError:
                        continue
                    timestamp += dt_centiseconds / 100
                    if start_timestamp <= timestamp <= end_timestamp:
                        timestamps.append(timestamp)
                        values.append(value)

    timestamp_array = np.asarray(timestamps, dtype=np.float64)
    order = np.argsort(timestamp_array, kind="stable")
    return timestamp_array[order], np.asarray(values, dtype=np.int64)[order]
