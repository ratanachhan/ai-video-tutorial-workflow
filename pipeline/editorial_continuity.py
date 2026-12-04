"""Plan unsigned review cuts from source-frame evidence and a locked narration clock."""

import argparse
import json
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from pathlib import Path


@dataclass(frozen=True)
class Beat:
    narration_end: int
    ranges: tuple[tuple[int, int], ...]
    label: str
    reading_end: int | None = None


@dataclass(frozen=True)
class ProtectedAction:
    label: str
    approach: int
    response: int
    kind: str


@dataclass(frozen=True)
class Chapter:
    text: str
    source_frame: int
    narration_frame: int
    max_lag: int
    duration: int
    safe_until: int


# Minimum recorded reading time after an observed result. Navigation gets no
# automatic pause. An editor can allow a longer recorded reading range.
READING_SECONDS = {
    "navigation": Fraction(0),
    "configuration": Fraction(3, 2),
    "deployment": Fraction(2),
    "verification": Fraction(5, 2),
}


def plan_review(beats, actions, chapters, quiet_frames, *, fps=30, source_frames):
    """Keep source ranges at 1×, extend only into available recorded context.

    All frame ranges are half-open. Extra picture time goes at a supplied
    inter-sentence boundary and never changes the speech rate. The caller
    must independently verify each nominated quiet point in the actual audio.
    Protected actions must fit in one continuous source run. Title cues use
    both a visible source anchor and the shifted narration clock.
    """
    if fps <= 0 or not beats or source_frames <= 0:
        raise ValueError("A positive source duration, frame rate and at least one beat are required")
    protected = []
    for action in actions:
        if action.kind not in READING_SECONDS or not 0 <= action.approach <= action.response < source_frames:
            raise ValueError(f"Invalid protected action {action.label!r}")
        protected.append((action, action.response + 1 + ceil(READING_SECONDS[action.kind] * fps)))
    master = cursor = 0
    runs, pauses = [], []
    for index, beat in enumerate(beats):
        duration = beat.narration_end - master
        if duration <= 0 or not beat.ranges:
            raise ValueError(f"Invalid narration order for {beat.label!r}")
        ranges = list(beat.ranges)
        if any(not 0 <= start < stop <= source_frames for start, stop in ranges):
            raise ValueError(f"Invalid source range for {beat.label!r}")
        total = sum(stop - start for start, stop in ranges)
        start, stop = ranges[-1]
        required = max((end for action, end in protected
                        if beat.reading_end is not None and start <= action.approach <= action.response < stop),
                       default=stop)
        extension = max(0, duration - total, required - stop)
        if extension:
            following = beats[index + 1].ranges if index + 1 < len(beats) else ()
            limit = min(beat.reading_end or stop, following[0][0] if following else source_frames, source_frames)
            if stop + extension > limit:
                raise ValueError(f"Insufficient reviewed footage for {beat.label!r}")
            ranges[-1] = (start, stop + extension)
            total += extension
        if total > duration:
            if beat.narration_end not in quiet_frames:
                raise ValueError(f"More reading time for {beat.label!r} needs a verified quiet boundary")
            pauses.append((beat.narration_end, total - duration))
        for start, stop in ranges:
            if not 0 <= start < stop <= source_frames or (runs and start < runs[-1]["source_end"]):
                raise ValueError(f"Source ranges overlap, reverse or exceed the recording for {beat.label!r}")
            end = cursor + stop - start
            if runs and start == runs[-1]["source_end"]:
                runs[-1].update(source_end=stop, output_end=end)
                if beat.label not in runs[-1]["actions"]:
                    runs[-1]["actions"].append(beat.label)
            else:
                runs.append({"source_start": start, "source_end": stop, "output_start": cursor,
                             "output_end": end, "actions": [beat.label]})
            cursor = end
        master = beat.narration_end

    for action, reading_end in protected:
        if not any(row["source_start"] <= action.approach and reading_end <= row["source_end"] for row in runs):
            raise ValueError(f"A cut interrupts {action.label!r} or its result reading time")

    titles = []
    for chapter in chapters:
        if not 0 <= chapter.narration_frame < master or chapter.max_lag < 0 or chapter.duration <= 0:
            raise ValueError(f"Invalid title timing for {chapter.text!r}")
        row = next((r for r in runs if r["source_start"] <= chapter.source_frame < r["source_end"]), None)
        if row is None:
            raise ValueError(f"The visual anchor for {chapter.text!r} was cut")
        spoken = chapter.narration_frame + sum(length for at, length in pauses if at <= chapter.narration_frame)
        start = max(spoken, row["output_start"] + chapter.source_frame - row["source_start"])
        safe_until = row["output_start"] + min(chapter.safe_until, row["source_end"]) - row["source_start"]
        stop = min(start + chapter.duration, safe_until)
        if start - spoken > chapter.max_lag or stop <= start or (titles and start < titles[-1]["end"]):
            raise ValueError(f"No safe title window near the spoken cue for {chapter.text!r}")
        titles.append({"text": chapter.text, "start": start, "end": stop})
    return {"fps": fps, "demonstration_frames": cursor, "voice_pauses": pauses, "shots": runs, "titles": titles}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review_input", type=Path, help="Private JSON with reviewed frame ranges and quiet candidates")
    args = parser.parse_args()
    try:
        job = json.loads(args.review_input.read_text(encoding="utf-8"))
        result = plan_review([Beat(**row) for row in job["beats"]],
                             [ProtectedAction(**row) for row in job["actions"]],
                             [Chapter(**row) for row in job["chapters"]],
                             set(job["quiet_frames"]), fps=job.get("fps", 30),
                             source_frames=job["source_frames"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
