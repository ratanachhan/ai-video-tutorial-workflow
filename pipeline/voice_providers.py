"""Segment sources and bounded HTTPS transport for the P3 voice providers."""

import hashlib
import http.client
import json
import os
import signal
import struct
import wave
from dataclasses import dataclass

from pipeline.media_analysis import AnalysisError

MAX_AUDIO_BYTES = 32 * 1024**2
ADAPTER_VERSION = "voice-adapters-v1"
API_KEYS = {"openai": "OPENAI_API_KEY", "elevenlabs": "ELEVENLABS_API_KEY"}
PAID = frozenset(API_KEYS)


@dataclass(frozen=True)
class SpeechRequest:
    host: str
    path: str
    body: dict
    format: str


def request_for(voice, text):
    provider = voice["provider"]
    if provider == "openai":
        body = {"input": text, "model": voice["model"], "voice": voice["voice"],
                "response_format": voice["response_format"]}
        if voice["speed"] is not None:
            body["speed"] = voice["speed"]
        if voice["guidance"]:
            body["instructions"] = voice["guidance"]
        return SpeechRequest("api.openai.com", "/v1/audio/speech", body, voice["response_format"])
    if provider == "elevenlabs":
        body = {"text": text, "model_id": voice["model"]}
        if voice["model"] != "eleven_multilingual_v2":
            body["language_code"] = voice["language"]
        settings = dict(voice["provider_settings"])
        if voice["speed"] is not None:
            settings["speed"] = voice["speed"]
        if settings:
            body["voice_settings"] = settings
        if voice["dictionaries"]:
            body["pronunciation_dictionary_locators"] = voice["dictionaries"]
        endpoint = f"/v1/text-to-speech/{voice['voice']}?output_format={voice['response_format']}"
        return SpeechRequest("api.elevenlabs.io", endpoint, body, "mp3")
    raise AnalysisError("The selected provider has no external request adapter")


def credential(provider):
    key = os.environ.get(API_KEYS[provider], "")
    if not key or any(not 33 <= ord(char) <= 126 for char in key):
        raise AnalysisError(f"Set a valid {API_KEYS[provider]} in the environment")
    return key


def transport(request, provider, key, timeout, destination):
    """One attempt, fixed HTTPS destinations, no redirects or automatic retries."""
    headers = {"Content-Type": "application/json", "Accept": "audio/*"}
    if provider == "openai":
        headers["Authorization"] = f"Bearer {key}"
    else:
        headers["xi-api-key"] = key

    def expire(_signum, _frame):
        raise TimeoutError

    connection = http.client.HTTPSConnection(request.host, timeout=timeout)
    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        connection.request("POST", request.path, json.dumps(request.body).encode(), headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise AnalysisError(f"Provider returned HTTP {response.status}; billing outcome unknown")
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].lower()
            if not (content_type.startswith("audio/") or content_type == "application/octet-stream"):
                raise AnalysisError("Provider returned an unexpected content type; billing outcome unknown")
            size = 0
            with destination.open("xb") as output:
                while True:
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_AUDIO_BYTES:
                        raise AnalysisError("Provider audio exceeded the response size limit")
                    output.write(chunk)
                declared = response.getheader("Content-Length")
                if not size or (declared is not None and size != int(declared)):
                    raise AnalysisError("Provider audio response was empty or incomplete")
                output.flush()
                os.fsync(output.fileno())
    except (OSError, ValueError, http.client.HTTPException):
        # Provider error bodies, exception text and headers can contain secrets.
        raise AnalysisError("Provider transport failed or timed out; billing outcome unknown") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        connection.close()


def synthetic(text, path):
    """Deterministic tone for verification. It does not contain spoken words."""
    tag = hashlib.sha256(text.encode()).digest()
    rate = 48000
    period = 80 + tag[0]
    count = rate * min(1200, 120 + 18 * len(text)) // 1000
    samples = bytearray(count * 2)
    for index in range(count):
        phase = index % period
        sample = phase * 1400 // period - 700
        struct.pack_into("<h", samples, index * 2, sample)
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        output.writeframes(samples)
