"""Aligns visual archive files with the monitor archive.

A video file's own clock is wrong by the stream delay and by any delay when the
recording started, and that error can jump during a day. The bars in a frame show
how many sections were correct, so the frames of a day form a sequence of counts that
can be matched against the counts in the monitor archive. Keyframes cover the whole day
cheaply, and short runs of consecutive frames make each offset unambiguous. A recording that
kept stalling loses time at each stall, so its offset changes too often for that. Days with
a poor match are therefore read a second time with many more runs.

Offsets are seconds to add to a video label to get the monitor archive time. Results
are stored in a `YYYY-MM-DD.align` sidecar; video files are never modified.

The bot runs this module by itself for every finished day without a sidecar, and for poorly
matched days whose sidecar is from before the second pass was added. To run it by hand, which only prints unless `--write` is given:

    python -m utils.video_alignment archive/video archive/monitor.bga [--day DAY] [--write]
"""

import argparse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass, replace
from datetime import datetime
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import numpy as np
from numpy.typing import NDArray

from utils.monitor_archive import read_ticks


# First line of a sidecar. Each other line is one segment: start, end, offset ("-" if
# unmatched), agreement and frames.
ALIGNMENT_HEADER = "align 2"
# Written before poorly matched days were read a second time.
SINGLE_PASS_ALIGNMENT_HEADER = "align 1"
# Days with a smaller share matched are read a second time.
MIN_MATCHED_SHARE = 0.8
MIN_OFFSET_SECONDS = -60.0
MAX_OFFSET_SECONDS = 600.0
OFFSET_STEP_SECONDS = 0.25
FINE_OFFSET_STEP_SECONDS = 0.05
SECTION_COUNT = 25
# Share of frames expected to show the archived count at the correct offset. The rest
# are caught mid-animation or belong to a tick that was not polled.
MATCH_PROBABILITY = 0.8
# Log-likelihood cost of the offset jumping between two frames, and of drifting by one
# step. Thousands of offsets are tried, so a lower jump cost would follow lucky matches.
JUMP_PENALTY = 25.0
DRIFT_PENALTY = 3.0
# A section below this evidence is reported as unmatched instead of guessed.
MIN_SEGMENT_EVIDENCE = 30.0
# Time spent offline can be missing from a file's clock, which moves the rest of the day by
# up to hours. Stretches without a match nearby are searched for in this wider range.
WIDE_MIN_OFFSET_SECONDS = -2 * 60 * 60.0
WIDE_MAX_OFFSET_SECONDS = 24 * 60 * 60.0
WIDE_STEP_SECONDS = 0.5
WIDE_WINDOW_FRAMES = 150
WIDE_MARGIN_SECONDS = 90.0
# So many offsets are tried there that lucky matches score higher.
MIN_WIDE_SEGMENT_EVIDENCE = 45.0
FREQUENCY_WINDOW_SECONDS = 60 * 60.0
FREQUENCY_PRIOR_FRAMES = 20.0
# Single keyframes cover the day, and runs of consecutive frames pin down each offset.
KEYFRAME_INTERVAL_SECONDS = 5 * 60.0 - 30
RUN_INTERVAL_SECONDS = 60 * 60.0 - 30
DENSE_RUN_INTERVAL_SECONDS = 5 * 60.0 - 30
MAX_RUN_FRAMES = 90
# The stream delay can change while the stream or the bot is offline, so a run is also
# taken after every pause this long. Smaller clock steps are left to the matching.
GAP_SECONDS = 30.0
MIN_CHANNEL_DIFFERENCE = 30.0

# The bars in the 640x360 stream layout, sampled just above their baseline.
BARS_LEFT = 24 / 640
BARS_WIDTH = 470 / 640
BARS_ROW = 262 / 360
BARS_ROW_HEIGHT = 2
# Frames converted at a time, to keep memory use low.
COUNT_CHUNK_FRAMES = 1000

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]


@dataclass(frozen=True)
class AlignmentSegment:
    # First and last sampled frame, in seconds since the first frame of the file.
    start: float
    end: float
    # None when no offset could be established.
    offset: float | None
    agreement: float
    frames: int


@dataclass(frozen=True)
class VideoAlignment:
    segments: tuple[AlignmentSegment, ...]
    # False if a poor match was never followed by a second, denser pass.
    complete: bool = True

    @property
    def matched_share(self) -> float:
        """Return the share of the sampled time that has an offset."""
        total = sum(segment.end - segment.start for segment in self.segments)
        matched = sum(
            segment.end - segment.start
            for segment in self.segments
            if segment.offset is not None
        )
        return matched / total if total > 0 else float(self.matched)

    @property
    def needs_second_pass(self) -> bool:
        return not self.complete and self.matched_share < MIN_MATCHED_SHARE

    @property
    def matched(self) -> bool:
        return any(segment.offset is not None for segment in self.segments)

    def offsets_for(self, timeline_pts: FloatArray) -> FloatArray:
        """Return the offset of every frame in a file's timeline."""
        offsets = np.zeros(len(timeline_pts), dtype=np.float64)
        matched = [segment for segment in self.segments if segment.offset is not None]
        if not matched or not len(timeline_pts):
            return offsets

        offsets[:] = matched[0].offset
        for previous, segment in zip(matched, matched[1:]):
            # The jump is somewhere between two sampled frames. It normally comes from an
            # interruption, so place it at the longest pause between frames.
            first = max(1, int(np.searchsorted(timeline_pts, previous.end, side="right")))
            last = int(np.searchsorted(timeline_pts, segment.start, side="left"))
            if first >= len(timeline_pts):
                break
            last = min(max(first, last), len(timeline_pts) - 1)
            gaps = timeline_pts[first:last + 1] - timeline_pts[first - 1:last]
            offsets[first + int(np.argmax(gaps)):] = segment.offset
        return offsets


def alignment_path(directory: Path, day: str) -> Path:
    return directory / f"{day}.align"


def load_alignment(path: Path) -> VideoAlignment | None:
    try:
        header, *lines = path.read_text(encoding="ascii").splitlines()
        if header not in (ALIGNMENT_HEADER, SINGLE_PASS_ALIGNMENT_HEADER):
            return None
        segments: list[AlignmentSegment] = []
        for line in lines:
            start, end, offset, agreement, frames = line.split()
            segments.append(AlignmentSegment(
                start=float(start),
                end=float(end),
                offset=None if offset == "-" else float(offset),
                agreement=float(agreement),
                frames=int(frames),
            ))
        return VideoAlignment(tuple(segments), complete=header == ALIGNMENT_HEADER)
    except (OSError, ValueError):
        return None


def save_alignment(path: Path, alignment: VideoAlignment) -> None:
    lines = [ALIGNMENT_HEADER]
    for segment in alignment.segments:
        offset = "-" if segment.offset is None else f"{segment.offset:.3f}"
        lines.append(
            f"{segment.start:.3f} {segment.end:.3f} {offset} {segment.agreement:g} {segment.frames}"
        )
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text("\n".join(lines) + "\n", encoding="ascii")
    tmp_path.replace(path)


@dataclass(frozen=True)
class FrameIndex:
    """The frames of a video file, read from its packets without decoding."""

    # File times in playback order.
    pts: FloatArray
    # For each packet in file order, its place in playback order and whether it is a keyframe.
    positions: IntArray
    packet_pts: FloatArray
    keyframes: NDArray[np.bool_]


def read_frame_index(video_path: Path) -> FrameIndex:
    """Read the frame times of a file. Raises RuntimeError if it has none.

    Packets are stored in decoding order. They are sorted by time, except where a
    keyframe lies before earlier packets: there the clock went back because the recording
    restarted, and the parts before and after it are sorted separately.
    """
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,flags",
            "-of", "csv=p=0",
            str(video_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    times: list[float] = []
    keyframes: list[bool] = []
    parts = [0]
    latest = -math.inf
    for line in result.stdout.decode(errors="replace").splitlines():
        time_text, _, flags = line.strip().partition(",")
        try:
            time = float(time_text)
        except ValueError:
            continue
        keyframe = "K" in flags
        if keyframe and time < latest:
            parts.append(len(times))
            latest = -math.inf
        latest = max(latest, time)
        times.append(time)
        keyframes.append(keyframe)
    if result.returncode != 0 or not times:
        raise RuntimeError(f"Could not read the frame times of {video_path}")

    packet_pts = np.asarray(times, dtype=np.float64)
    order = np.concatenate([
        first + np.argsort(packet_pts[first:last], kind="stable")
        for first, last in zip(parts, [*parts[1:], len(times)])
    ])
    positions = np.empty(len(order), dtype=np.int64)
    positions[order] = np.arange(len(order))
    return FrameIndex(
        pts=packet_pts[order],
        positions=positions,
        packet_pts=packet_pts,
        keyframes=np.asarray(keyframes, dtype=np.bool_),
    )


def continuous_timeline(pts: FloatArray) -> FloatArray:
    """Count from the first frame, continuing where the clock left off when it goes back.

    After a pause, a few frames can carry the right time before the clock goes back to
    where the pause began. Continuing from the latest time keeps the length of the pause.
    """
    if not len(pts):
        return pts
    steps = np.diff(pts, prepend=pts[0])
    return np.cumsum(np.maximum(steps, 0.0))


def _select_packets(
    index: FrameIndex,
    timeline: FloatArray,
    interval: tuple[float, float] | None,
) -> list[tuple[int, int]]:
    """Choose packets to decode, as inclusive ranges that each start at a keyframe."""
    keyframe_interval, run_interval = (
        (KEYFRAME_INTERVAL_SECONDS, RUN_INTERVAL_SECONDS)
        if interval is None else
        (0.0, DENSE_RUN_INTERVAL_SECONDS)
    )
    starts = np.flatnonzero(index.keyframes)
    gaps = np.flatnonzero((np.diff(timeline) > GAP_SECONDS) | (np.diff(index.pts) < -GAP_SECONDS)) + 1
    gaps_seen = 0
    ranges: list[tuple[int, int]] = []
    next_keyframe = next_run = -math.inf
    for start, following in zip(starts, [*starts[1:], len(index.packet_pts)]):
        position = int(index.positions[start])
        time = float(timeline[position])
        gaps_before = int(np.searchsorted(gaps, position, side="right"))
        if gaps_before > gaps_seen:
            gaps_seen = gaps_before
            next_run = -math.inf
        if interval is not None and not interval[0] <= time <= interval[1]:
            continue
        if time >= next_run:
            ranges.append((int(start), int(min(following, start + MAX_RUN_FRAMES)) - 1))
            next_run = time + run_interval
            next_keyframe = time + keyframe_interval
        elif time >= next_keyframe:
            ranges.append((int(start), int(start)))
            next_keyframe = time + keyframe_interval
    return ranges


def _packet_expression(ranges: list[tuple[int, int]]) -> str:
    """Build an FFmpeg expression for these packets as a tree, as FFmpeg limits its depth."""
    if len(ranges) == 1:
        first, last = ranges[0]
        return f"between(n\\,{first}\\,{last})"
    middle = len(ranges) // 2
    before = _packet_expression(ranges[:middle])
    after = _packet_expression(ranges[middle:])
    return f"if(lt(n\\,{ranges[middle][0]})\\,{before}\\,{after})"


def read_sampled_counts(
    video_path: Path,
    width: int = 640,
    height: int = 360,
    interval: tuple[float, float] | None = None,
) -> tuple[FloatArray, IntArray]:
    """Return times since the first frame, and green bar counts, for the sampled frames.

    `interval` limits sampling to a part of the file, in seconds since the first frame, and
    samples that part more densely.
    Only the selected packets reach the decoder, so nothing else is decoded.
    """
    index = read_frame_index(video_path)
    timeline = continuous_timeline(index.pts)
    ranges = _select_packets(index, timeline, interval)
    if not ranges:
        return np.array([], dtype=np.float64), np.array([], dtype=np.int64)

    crop_width = round(BARS_WIDTH * width)
    crop = (
        f"crop={crop_width}:{BARS_ROW_HEIGHT}:{round(BARS_LEFT * width)}:{round(BARS_ROW * height)}:exact=1"
    )
    nice = ["nice", "-n", "10"] if shutil.which("nice") is not None else []
    select_command = [
        *nice, "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-copyts",
        "-i", str(video_path),
        "-map", "0:v:0", "-c", "copy",
        "-bsf:v", f"noise=drop=not({_packet_expression(ranges)})",
        "-avoid_negative_ts", "disabled", "-f", "matroska", "pipe:1",
    ]
    decode_command = [
        *nice, "ffmpeg", "-hide_banner", "-loglevel", "quiet", "-y",
        "-threads", "2", "-copyts",
        "-i", "pipe:0",
        "-vf", crop, "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        # A second output lists the frame times. The showinfo filter can do this too, but
        # printing its log takes longer than decoding.
        "-vf", crop, "-fps_mode", "passthrough", "-enc_time_base", "1:1000",
        "-c:v", "rawvideo", "-f", "framecrc",
    ]
    frame_size = crop_width * BARS_ROW_HEIGHT * 3
    bar_width = crop_width / SECTION_COUNT
    # Averages the middle of each bar.
    bar_weights = np.zeros((crop_width, SECTION_COUNT), dtype=np.float64)
    for bar in range(SECTION_COUNT):
        middle = slice(int((bar + 0.3) * bar_width), int((bar + 0.7) * bar_width) + 1)
        bar_weights[middle, bar] = 1 / (middle.stop - middle.start)
    with (
        tempfile.TemporaryDirectory(prefix="bogobot_alignment_") as temp_dir,
        subprocess.Popen(
            select_command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as selector,
        subprocess.Popen(
            [*decode_command, str(Path(temp_dir) / "times")],
            stdin=selector.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as decoder,
    ):
        assert selector.stdout is not None and decoder.stdout is not None
        selector.stdout.close()
        # At most about 50 MB of pixels, because the packets were selected.
        data = decoder.stdout.read()
        decoder.wait()
        selector.wait()
        try:
            frame_times = (Path(temp_dir) / "times").read_text(encoding="ascii")
        except OSError as e:
            raise RuntimeError(f"Could not read the frames of {video_path}") from e
    # Each line is "stream, dts, pts, ..." in milliseconds, after "#" header lines.
    frame_pts = [
        int(line.split(",")[2])
        for line in frame_times.splitlines()
        if line and not line.startswith("#")
    ]
    if (
        decoder.returncode != 0
        or selector.returncode != 0
        or len(data) != len(frame_pts) * frame_size
    ):
        raise RuntimeError(f"Could not read the frames of {video_path}")

    pixels = np.frombuffer(data, dtype=np.uint8).reshape(len(frame_pts), BARS_ROW_HEIGHT, crop_width, 3)
    differences = np.empty((len(frame_pts), SECTION_COUNT), dtype=np.float64)
    for first in range(0, len(frame_pts), COUNT_CHUNK_FRAMES):
        rows = pixels[first:first + COUNT_CHUNK_FRAMES].mean(axis=1)
        differences[first:first + COUNT_CHUNK_FRAMES] = (rows[:, :, 1] - rows[:, :, 0]) @ bar_weights
    readable = np.all(np.abs(differences) > MIN_CHANNEL_DIFFERENCE, axis=1)
    counts = np.where(readable, np.count_nonzero(differences > 0, axis=1), -1).tolist()

    # Match decoded frames to packets by file time. After a clock reset the same time can
    # occur twice, and such frames are left out.
    positions: dict[int, int | None] = {}
    for first, last in ranges:
        for packet in range(first, last + 1):
            key = round(float(index.packet_pts[packet]) * 1000)
            positions[key] = None if key in positions else int(index.positions[packet])
    # The last frames of a run can come out after the next keyframe. FFmpeg then repeats the
    # keyframe's time for them, so their own time is unknown.
    samples = sorted(
        (float(timeline[position]), count)
        for previous, time, count in zip([None, *frame_pts], frame_pts, counts)
        if count >= 0 and time != previous and (position := positions.get(time)) is not None
    )
    return (
        np.array([time for time, _ in samples], dtype=np.float64),
        np.array([count for _, count in samples], dtype=np.int64),
    )


def _ticks_at(
    tick_times: FloatArray,
    tick_values: IntArray,
    times: FloatArray,
) -> IntArray:
    """Return the archived value shown at each time, or -1 where nothing was archived."""
    indices = np.searchsorted(tick_times, times, side="right") - 1
    valid = indices >= 0
    indices = np.maximum(indices, 0)
    valid &= times - tick_times[indices] <= 5.0
    return np.where(valid, tick_values[indices], -1)


def _search_wide(
    labels: FloatArray,
    counts: IntArray,
    match_evidence: FloatArray,
    tick_times: FloatArray,
    tick_values: IntArray,
) -> list[float]:
    """Return the most likely offset of each window of frames, over the whole day."""
    grid_start = labels[0] + WIDE_MIN_OFFSET_SECONDS
    grid = _ticks_at(
        tick_times,
        tick_values,
        np.arange(grid_start, labels[-1] + WIDE_MAX_OFFSET_SECONDS + 1, WIDE_STEP_SECONDS),
    ).astype(np.int8)
    size = int((WIDE_MAX_OFFSET_SECONDS - WIDE_MIN_OFFSET_SECONDS) / WIDE_STEP_SECONDS)
    mismatch_evidence = math.log(1 - MATCH_PROBABILITY)
    centres: list[float] = []
    for first in range(0, len(labels), WIDE_WINDOW_FRAMES):
        score = np.zeros(size, dtype=np.float32)
        for index in range(first, min(first + WIDE_WINDOW_FRAMES, len(labels))):
            start = round((labels[index] - labels[0]) / WIDE_STEP_SECONDS)
            shown = grid[start:start + size]
            score[shown == counts[index]] += match_evidence[index] - mismatch_evidence
            score[shown >= 0] += mismatch_evidence
        centres.append(WIDE_MIN_OFFSET_SECONDS + int(score.argmax()) * WIDE_STEP_SECONDS)
    return centres


def align_counts(
    labels: FloatArray,
    counts: IntArray,
    tick_times: FloatArray,
    tick_values: IntArray,
    *,
    wide: bool = True,
    known_offsets: Sequence[float] = (),
) -> VideoAlignment:
    """Find the offset of each part of a recording. `labels` are absolute times.

    With `wide`, parts that match nothing nearby are searched for over the whole day.
    `known_offsets` are also tried, together with the offsets around them.
    """
    if not len(labels):
        return VideoAlignment(())
    if not len(tick_times):
        return VideoAlignment((
            AlignmentSegment(0.0, float(labels[-1] - labels[0]), None, 0.0, len(labels)),
        ))

    # Rare counts are strong evidence, common ones weak. What is common changes with the
    # crowd's speed, so a count is compared with the hours around it.
    size = max(int(tick_values.max()), int(counts.max()), SECTION_COUNT) + 1
    overall = np.bincount(tick_values, minlength=size) + 1.0
    overall /= overall.sum()
    frequency = np.empty(len(labels), dtype=np.float64)
    window_starts = np.searchsorted(labels, labels - FREQUENCY_WINDOW_SECONDS, side="left")
    window_ends = np.searchsorted(labels, labels + FREQUENCY_WINDOW_SECONDS, side="right")
    for index, (first, last) in enumerate(zip(window_starts, window_ends)):
        nearby = counts[first:last]
        occurrences = np.count_nonzero(nearby == counts[index])
        frequency[index] = (
            (occurrences + FREQUENCY_PRIOR_FRAMES * overall[counts[index]])
            / (len(nearby) + FREQUENCY_PRIOR_FRAMES)
        )
    match_evidence = np.log(MATCH_PROBABILITY / frequency + 1 - MATCH_PROBABILITY)

    offsets = np.arange(
        MIN_OFFSET_SECONDS,
        MAX_OFFSET_SECONDS + OFFSET_STEP_SECONDS / 2,
        OFFSET_STEP_SECONDS,
    )
    if known_offsets:
        # Rounded to the same steps, so that no two offsets are almost equal.
        around = np.arange(-WIDE_MARGIN_SECONDS, WIDE_MARGIN_SECONDS, OFFSET_STEP_SECONDS)
        offsets = np.unique(np.concatenate([
            offsets,
            *(
                round(offset / OFFSET_STEP_SECONDS) * OFFSET_STEP_SECONDS + around
                for offset in known_offsets
            ),
        ]))
    segments = _find_segments(labels, counts, match_evidence, tick_times, tick_values, offsets)
    relative = labels - labels[0]
    unmatched = np.zeros(len(labels), dtype=np.bool_)
    for segment in segments:
        if segment.offset is None:
            unmatched |= (relative >= segment.start - 0.001) & (relative <= segment.end + 0.001)
    if wide and np.count_nonzero(unmatched) >= WIDE_WINDOW_FRAMES // 3:
        centres = _search_wide(
            labels[unmatched],
            counts[unmatched],
            match_evidence[unmatched],
            tick_times,
            tick_values,
        )
        candidates = [
            np.arange(centre - WIDE_MARGIN_SECONDS, centre + WIDE_MARGIN_SECONDS, OFFSET_STEP_SECONDS)
            for centre in centres
        ]
        segments = _find_segments(
            labels,
            counts,
            match_evidence,
            tick_times,
            tick_values,
            np.unique(np.concatenate([offsets, *candidates])),
        )
    return VideoAlignment(tuple(segments))


def _find_segments(
    labels: FloatArray,
    counts: IntArray,
    match_evidence: FloatArray,
    tick_times: FloatArray,
    tick_values: IntArray,
    offsets: FloatArray,
) -> list[AlignmentSegment]:
    """Follow the best path through these offsets and split it where the offset changes."""
    mismatch_evidence = math.log(1 - MATCH_PROBABILITY)

    def evidence_at(index: int) -> FloatArray:
        """Score every offset for one frame. The last entry means "no match"."""
        shown = _ticks_at(tick_times, tick_values, labels[index] + offsets)
        evidence = np.where(shown == counts[index], match_evidence[index], mismatch_evidence)
        evidence[shown < 0] = 0.0
        return np.append(evidence, 0.0)

    # Viterbi search for the best offset path. For each frame and offset it keeps only how the
    # offset was reached, in one byte, as a whole day has tens of millions of these.
    stayed, moved_up, moved_down, jumped = range(4)
    state_count = len(offsets) + 1
    unmatched = state_count - 1
    moves = np.empty((len(labels), state_count), dtype=np.uint8)
    jump_sources = np.zeros(len(labels), dtype=np.int64)
    score = evidence_at(0)
    for index in range(1, len(labels)):
        best_state = int(score.argmax())
        best = score.copy()
        move = np.full(state_count, stayed, dtype=np.uint8)
        drift_up = np.full(state_count, -np.inf)
        drift_up[1:unmatched] = score[:unmatched - 1] - DRIFT_PENALTY
        drift_down = np.full(state_count, -np.inf)
        drift_down[:unmatched - 1] = score[1:unmatched] - DRIFT_PENALTY
        for candidate, candidate_move in (
            (drift_up, moved_up),
            (drift_down, moved_down),
            (np.full(state_count, score[best_state] - JUMP_PENALTY), jumped),
        ):
            better = candidate > best
            best[better] = candidate[better]
            move[better] = candidate_move
        moves[index] = move
        jump_sources[index] = best_state
        score = best + evidence_at(index)

    path = np.empty(len(labels), dtype=np.int64)
    path[-1] = int(score.argmax())
    for index in range(len(labels) - 1, 0, -1):
        state = int(path[index])
        move = int(moves[index, state])
        if move == jumped:
            state = int(jump_sources[index])
        elif move == moved_up:
            state -= 1
        elif move == moved_down:
            state += 1
        path[index - 1] = state

    bounds = [0]
    for index in range(1, len(path)):
        first = path[bounds[-1]]
        if (path[index] == unmatched) != (first == unmatched) or (
            first != unmatched and abs(offsets[path[index]] - offsets[first]) > 0.75
        ):
            bounds.append(index)
    bounds.append(len(path))

    segments: list[AlignmentSegment] = []
    for first, last in zip(bounds, bounds[1:]):
        rows = np.arange(first, last)
        relative = labels[rows] - labels[0]
        offset: float | None = None
        agreement = 0.0
        centre = 0.0 if path[first] == unmatched else float(np.median(offsets[path[rows]]))
        required_evidence = (
            MIN_SEGMENT_EVIDENCE
            if MIN_OFFSET_SECONDS <= centre <= MAX_OFFSET_SECONDS else
            MIN_WIDE_SEGMENT_EVIDENCE
        )
        if (
            path[first] != unmatched
            and sum(evidence_at(index)[path[index]] for index in range(first, last)) >= required_evidence
        ):
            fine = centre + np.arange(-1.5, 1.5 + FINE_OFFSET_STEP_SECONDS / 2, FINE_OFFSET_STEP_SECONDS)
            matches = np.empty(len(fine), dtype=np.float64)
            for index, value in enumerate(fine):
                shown = _ticks_at(tick_times, tick_values, labels[rows] + value)
                archived = np.count_nonzero(shown >= 0)
                matches[index] = np.count_nonzero(shown == counts[rows]) / max(1, archived)
            # Take the middle of the best plateau: any offset within a tick fits equally.
            offset = round(float(fine[matches >= matches.max() - 1e-9].mean()), 3)
            agreement = round(float(matches.max()), 3)
        segments.append(AlignmentSegment(
            start=round(float(relative[0]), 3),
            end=round(float(relative[-1]), 3),
            offset=offset,
            agreement=agreement,
            frames=len(rows),
        ))
    return segments


def align_video(
    video_path: Path,
    start_timestamp: float,
    monitor_path: Path,
    *,
    width: int = 640,
    height: int = 360,
    interval: tuple[float, float] | None = None,
) -> VideoAlignment:
    """Align a video file, or only an interval of it, in seconds since its first frame.

    A whole file with a poor match is read again with many more runs.
    """
    alignment = _align_samples(video_path, start_timestamp, monitor_path, width, height, interval)
    if interval is not None or alignment.matched_share >= MIN_MATCHED_SHARE:
        return alignment
    # Searching the whole day again would take too much memory with this many frames, so
    # distant offsets are only taken from the first pass.
    second = _align_samples(
        video_path,
        start_timestamp,
        monitor_path,
        width,
        height,
        (-math.inf, math.inf),
        known_offsets=[
            segment.offset
            for segment in alignment.segments
            if segment.offset is not None
            and not MIN_OFFSET_SECONDS <= segment.offset <= MAX_OFFSET_SECONDS
        ],
    )
    return second if second.matched_share > alignment.matched_share else alignment


def _align_samples(
    video_path: Path,
    start_timestamp: float,
    monitor_path: Path,
    width: int,
    height: int,
    interval: tuple[float, float] | None,
    known_offsets: Sequence[float] = (),
) -> VideoAlignment:
    """Sample a video file once and align the samples."""
    pts, counts = read_sampled_counts(video_path, width, height, interval)
    if not len(pts):
        return VideoAlignment(())
    labels = start_timestamp + pts
    distant = interval is None or bool(known_offsets)
    tick_times, tick_values = read_ticks(
        monitor_path,
        float(labels[0]) + (WIDE_MIN_OFFSET_SECONDS if distant else MIN_OFFSET_SECONDS) - 10,
        float(labels[-1]) + (WIDE_MAX_OFFSET_SECONDS if distant else MAX_OFFSET_SECONDS) + 10,
    )
    alignment = align_counts(
        labels,
        counts,
        tick_times,
        tick_values,
        wide=interval is None,
        known_offsets=known_offsets,
    )
    # Segment times must count from the first frame, even if that one was unreadable.
    return VideoAlignment(tuple(
        replace(
            segment,
            start=round(segment.start + float(pts[0]), 3),
            end=round(segment.end + float(pts[0]), 3),
        )
        for segment in alignment.segments
    ))


def main() -> None:
    from utils.video_archival import VideoArchiver

    parser = argparse.ArgumentParser(description="Align visual archive files with the monitor archive.")
    parser.add_argument("directory", type=Path)
    parser.add_argument("monitor", type=Path)
    parser.add_argument("--day", action="append", help="YYYY-MM-DD; may be repeated (default: all finished days)")
    parser.add_argument("--write", action="store_true", help="save the results next to the videos")
    parser.add_argument("--force", action="store_true", help="also redo days that already have a result")
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=360)
    parser.add_argument("--format", default="mkv", help="file type of finished days (default: mkv)")
    parser.add_argument("--jobs", type=int, default=2, help="days to read at the same time (default: 2)")
    args = parser.parse_args()

    # Under memory pressure, Linux should stop this instead of the bot.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000", encoding="ascii")
    if hasattr(os, "nice"):
        os.nice(10)

    archiver = VideoArchiver(
        directory=args.directory,
        width=args.width,
        height=args.height,
        final_format=args.format,
    )
    today = datetime.now().strftime("%Y-%m-%d")
    # The newest days are the most likely to be looked up, so they go first.
    days = args.day or [
        day for day in reversed(archiver.recorded_days())
        if day < today and archiver.video_path_for_day(day).exists()
    ]

    def align(day: str) -> str | None:
        output_path = alignment_path(args.directory, day)
        if not args.force and output_path.exists():
            saved = load_alignment(output_path)
            if saved is None or not saved.needs_second_pass:
                return None
        start_timestamp = archiver.start_timestamp_for_day(day)
        if start_timestamp is None:
            return f"{day}: no start time"
        try:
            alignment = align_video(
                archiver.video_path_for_day(day),
                start_timestamp,
                args.monitor,
                width=args.width,
                height=args.height,
            )
        except RuntimeError as e:
            return f"{day}: {e}"
        if args.write:
            save_alignment(output_path, alignment)
        return f"{day}: " + "; ".join(
            f"{segment.start / 3600:.2f}-{segment.end / 3600:.2f}h "
            + ("unmatched" if segment.offset is None else f"{segment.offset:+.2f}s ({segment.agreement:.0%})")
            for segment in alignment.segments
        )

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as executor:
        for line in executor.map(align, days):
            if line is not None:
                print(line, flush=True)


if __name__ == "__main__":
    main()
