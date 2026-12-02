"""Validate editing decisions independently of asset preparation and rendering."""

import math

from jsonschema import Draft202012Validator

from pipeline import media_analysis as media
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, read_json
from pipeline.editing_media import MAX_PNG_BYTES, dimensions, inspect_bookend, local_file, source_times

SCHEMA = media.ROOT / "schemas/editing.schema.json"
NEUTRAL = {"background": "#121826", "foreground": "#FFFFFF", "accent": "#67E8F9", "intro": None, "outro": None}
NAMESPACE = "video-tutorial-editing"


def validate(document, kind):
    schema = {"$defs": read_json(SCHEMA)["$defs"], "$ref": f"#/$defs/{kind}"}
    error = next(Draft202012Validator(schema).iter_errors(document), None)
    if error is not None:
        location = ".".join(map(str, error.absolute_path))
        raise AnalysisError(f"Invalid editing {kind} at {location or 'root'} ({error.validator})")
    return document


def finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise AnalysisError("Editing settings must be finite")
    if isinstance(value, dict):
        for item in value.values():
            finite(item)
    if isinstance(value, list):
        for item in value:
            finite(item)


def contrast(left, right):
    def luminance(color):
        rgb = [int(color[offset:offset + 2], 16) / 255 for offset in (1, 3, 5)]
        linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055)**2.4 for c in rgb]
        return sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))
    a, b = sorted((luminance(left), luminance(right)))
    return (b + .05) / (a + .05)


def settings(path):
    raw = read_json(path) if path else {}
    finite(raw)
    validate(raw, "input")
    brand_input = raw.get("branding", {})
    brand = {**NEUTRAL, **{key: value for key, value in brand_input.items() if key != "logo"}}
    if contrast(brand["background"], brand["foreground"]) < 4.5:
        raise AnalysisError("Brand foreground and background provide insufficient text contrast")
    if contrast(brand["background"], brand["accent"]) < 3:
        raise AnalysisError("Brand accent provides insufficient contrast against its background")
    logo = None
    if "logo" in brand_input:
        if not (brand["intro"] or brand["outro"]):
            raise AnalysisError("A logo requires an intro or outro card so it cannot cover demonstrated actions")
        asset = local_file(path.resolve().parent / brand_input["logo"], path.resolve().parent)
        checksum, _ = media.file_hash(asset, MAX_PNG_BYTES)
        with asset.open("rb") as stream:
            size = dimensions(stream.read(24))
        logo = (asset, checksum)
        brand = {**brand, "logo_width": size[0], "logo_height": size[1]}
    brand["logo_sha256"] = logo[1] if logo else None
    return raw.get("effects", []), brand, {"position": "bottom", "band": .23, **raw.get("captions", {})}, logo


def inside(inner, outer):
    return all(outer[axis] <= inner[axis] and inner[axis] + inner[size] <= outer[axis] + outer[size] + 1e-12
               for axis, size in (("x", "w"), ("y", "h")))


def targets(effects, timeline, scenes, manifest):
    frame_times = {row["id"]: row["timestamp_us"] for row in manifest["frames"]}
    total = timeline["duration_frames"]
    edges = {frame for effect in effects for frame in (effect["frames"][0], effect["frames"][1] - 1)
             if 0 <= frame < total}
    clocks = {}
    if edges:
        for frame, when in enumerate(source_times(timeline)):
            if frame in edges:
                clocks[frame] = when * 1_000_000
                if len(clocks) == len(edges):
                    break
    seen, active = set(), []
    for effect in sorted(effects, key=lambda row: (row["frames"][0], row["id"])):
        start, stop = effect["frames"]
        kind = effect["type"]
        if not 0 <= start < stop <= total or 2 * effect["ease_frames"] > stop - start - 1:
            raise AnalysisError("An effect or its animation lies outside its half-open frame range")
        if effect["id"] in seen:
            raise AnalysisError("Duplicate effect ID")
        seen.add(effect["id"])
        active = [row for row in active if row["frames"][1] > start]
        if any(row["layer"] == effect["layer"] or kind == row["type"] == "zoom" for row in active):
            raise AnalysisError("Overlapping effects require distinct layers and a single camera")
        for previous in active:
            if "target" in previous and "target" in effect and "zoom" in {kind, previous["type"]}:
                zoom, cue = (effect, previous) if kind == "zoom" else (previous, effect)
                if not inside(cue["target"], zoom["target"]):
                    raise AnalysisError("A zoom would obscure a concurrently annotated target")
        active.append(effect)
        if kind == "transition":
            if (start != 0 and stop != total) or stop - start > max(1, timeline["config"]["fps"] // 4):
                raise AnalysisError("Transitions must be confined to a short content boundary")
            continue
        box = effect["target"]
        if kind == "zoom" and (not effect["ease_frames"] or max(box["w"], box["h"]) * effect["scale"] > 1):
            raise AnalysisError("A zoom must animate smoothly and keep its approved target in view")
        if (box["x"] + box["w"] > 1 + 1e-12 or box["y"] + box["h"] > 1 + 1e-12
                or min(box["w"], box["h"]) <= 0):
            raise AnalysisError("Target coordinates exceed the source image")
        proof = effect["evidence"]
        scene = scenes.get(proof["scene_id"])
        observation = next((row for row in scene["observations"] if row["id"] == proof["observation_id"]), None) if scene else None
        observed = frame_times.get(proof["frame_id"])
        if (not observation or observation["question"] is not None or
                observation["kind"] not in {"screen_content", "interface_element", "state_change"} or
                proof["frame_id"] not in observation["frame_ids"] or observed is None or
                not scene["start_us"] <= clocks[start] <= clocks[stop - 1] <= scene["end_us"] or
                not scene["start_us"] <= observed <= scene["end_us"]):
            raise AnalysisError("Effect requires current, resolved evidence in its own scene")
        if kind == "cursor":
            # A screenshot can establish one cursor location. It cannot establish a trajectory.
            if stop - start != 1 or effect["ease_frames"] or abs(clocks[start] - observed) * timeline["config"]["fps"] > 1_000_000:
                raise AnalysisError("A cursor effect requires a single frame adjacent to directly cited cursor evidence")
    return sorted(effects, key=lambda row: (row["layer"], row["id"]))


def build(timeline, timeline_sha, script, scenes, manifest, config, implementation):
    effects, brand, style, logo = settings(config)
    effects = targets(effects, timeline, scenes, manifest)
    fps = timeline["config"]["fps"]
    if any(card and card["frames"] > 30 * fps for card in (brand["intro"], brand["outro"])):
        raise AnalysisError("Intro and outro cards must be at most 30 seconds each")
    clips = {}
    if config:
        requested = read_json(config).get("bookends", {})
        for role, filename in requested.items():
            if brand[role]:
                raise AnalysisError("Use either an original clip or a title card for each bookend")
            clip = local_file(config.resolve().parent / filename, config.resolve().parent)
            clips[role] = inspect_bookend(clip, fps)
    if clips:
        brand["bookends"] = clips
    intro, outro = (clips[name]["frames"] if name in clips else brand[name]["frames"] if brand[name] else 0
                    for name in ("intro", "outro"))
    width, height = (timeline["config"][key] for key in ("width", "height"))
    # Even dimensions are required by the existing H.264 export toolchain.
    if min(width, height) < 144 or width % 2 or height % 2:
        raise AnalysisError("P5 requires even output dimensions of at least 144 pixels")
    captions = []
    texts = {row["id"]: row["text"] for row in script["segments"]}
    for row in timeline["narration"]:
        if not timeline["fixture"]:
            captions.append({"id": row["id"], "frames": [frame + intro for frame in row["frames"]],
                             "text": texts[row["id"]]})
    if intro + timeline["duration_frames"] + outro > 1_800_000:
        raise AnalysisError("Assembled composition exceeds the frame safety limit")
    branding = {"version": 1, **brand, "intro_frames": intro, "outro_frames": outro}
    caption_plan = {"version": 1, **style, "language": script["language"], "segments": captions,
                    "time_basis": "output_frames_exclusive_end", "layout": "reserved_band"}
    plan = {"version": 1, "fixture": timeline["fixture"], "timeline_sha256": timeline_sha,
            "bindings": timeline["bindings"], "timing_approval": timeline["approval"], "implementation_sha256": implementation,
            "effects": effects, "branding_sha256": digest(branding), "captions_sha256": digest(caption_plan),
            "source_audio": "excluded", "music": False, "sound_effects": False,
            "approval_required": bool(effects or brand != {**NEUTRAL, "logo_sha256": None}
                                      or style != {"position": "bottom", "band": .23}),
            "output": {"width": width, "height": height, "fps": fps,
                       "duration_frames": intro + timeline["duration_frames"] + outro}}
    return plan, branding, caption_plan, logo
