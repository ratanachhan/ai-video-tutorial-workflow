"""Inspect and normalize local audio without changing playback speed."""

import json
from fractions import Fraction

from pipeline.media_analysis import AnalysisError, command
from pipeline.semantic_analysis import file_sha
from pipeline.voice_providers import MAX_AUDIO_BYTES

FORMAT = "wav_pcm_s16le_48000_mono"
LOCAL_AUDIO = ["-protocol_whitelist", "file", "-format_whitelist",
               "wav,mp3,aac,flac,ogg,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"]
MAX_DURATION_US = 300_000_000


def ffmpeg(path):
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
            "-err_detect", "explode", *LOCAL_AUDIO, "-i", str(path),
            "-map", "0:a:0", "-vn", "-sn", "-dn"]


def inspect_audio(path, timeout, log, *, decode=True):
    checksum = file_sha(path, MAX_AUDIO_BYTES)
    output, errors = command([
        "ffprobe", "-v", "error", *LOCAL_AUDIO, "-show_streams", "-show_format",
        "-show_entries", "stream=codec_type,codec_name,duration,duration_ts,time_base,sample_rate,channels:format=duration,format_name",
        "-of", "json", str(path),
    ], timeout, log)
    try:
        metadata = json.loads(output)
        stream, = metadata["streams"]
        if stream["codec_type"] != "audio" or errors:
            raise ValueError
        if "duration_ts" in stream and "time_base" in stream:
            duration = stream["duration_ts"] * Fraction(stream["time_base"])
        else:
            duration = Fraction(stream.get("duration") or metadata["format"]["duration"])
        duration_us = round(duration * 1_000_000)
        rate, channels = int(stream["sample_rate"]), int(stream["channels"])
        if not (0 < duration_us <= MAX_DURATION_US and 0 < rate <= 384000 and 0 < channels <= 32):
            raise ValueError
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise AnalysisError("Invalid audio metadata; expected one timed audio stream up to 300 seconds") from exc
    if decode:
        _, errors = command([*ffmpeg(path), "-f", "null", "-"], timeout, log)
        if errors:
            raise AnalysisError("Audio decoding reported corruption")
    return {"sha256": checksum, "size_bytes": path.stat().st_size, "duration_us": duration_us,
            "codec": stream["codec_name"], "sample_rate_hz": rate, "channels": channels,
            "container_format": metadata["format"]["format_name"],
            "decode_integrity": "PASS" if decode else "not_checked"}


def normalize(source, target, timeout, log):
    original = inspect_audio(source, timeout, log, decode=False)
    _, errors = command([
        *ffmpeg(source), "-map_metadata", "-1", "-map_chapters", "-1", "-fflags", "+bitexact",
        "-threads", "1", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le",
        "-fs", str(MAX_AUDIO_BYTES + 1), "-f", "wav", str(target),
    ], timeout, log)
    if errors:
        raise AnalysisError("Audio normalization reported corruption")
    normalized = inspect_audio(target, timeout, log)
    if (normalized["codec"], normalized["sample_rate_hz"], normalized["channels"]) != ("pcm_s16le", 48000, 1):
        raise AnalysisError("Normalized audio does not match the production WAV format")
    if abs(normalized["duration_us"] - original["duration_us"]) > 500_000:
        raise AnalysisError("Normalization output duration differs from the input")
    original["decode_integrity"] = "PASS"
    return original, normalized
