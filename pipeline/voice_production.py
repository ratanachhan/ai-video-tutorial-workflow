"""P3 planning, authorized voice production, and audio evidence."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from jsonschema import Draft202012Validator

from pipeline import semantic_analysis as p2
from pipeline.contracts import approval_matches, digest
from pipeline.media_analysis import AnalysisError, MAX_JSON_BYTES, ROOT, read_json, sync_directory, write_json
from pipeline.semantic_contracts import safe_text, validate as validate_semantic
from pipeline.voice_audio import FORMAT, inspect_audio, normalize
from pipeline.voice_providers import (
    ADAPTER_VERSION, MAX_AUDIO_BYTES, PAID, credential, request_for, synthetic, transport,
)

CACHE_VERSION = "voice-cache-v1"
SPENDING_NAMESPACE = "video-tutorial-tts-spend"
SCHEMA = ROOT / "schemas/voice-production.schema.json"
OPENAI_MODELS = {"tts-1", "tts-1-hd", "gpt-4o-mini-tts",
                 "gpt-4o-mini-tts-2025-03-20", "gpt-4o-mini-tts-2025-12-15"}
ELEVEN_MODELS = {"eleven_multilingual_v2", "eleven_flash_v2", "eleven_flash_v2_5",
                 "eleven_turbo_v2", "eleven_turbo_v2_5", "eleven_v3", "eleven_v4", "eleven_v4_turbo"}
VOICE_FIELDS = ("provider", "model", "voice", "language", "speed", "guidance", "dictionaries",
                "provider_settings", "response_format", "output_format")
DEFAULTS = {
    "provider": "synthetic", "model": None, "voice": None, "speed": None, "guidance": "",
    "dictionaries": [], "provider_settings": {}, "response_format": None, "output_format": FORMAT,
    "allow_paid_tts": False, "max_requests": 0, "max_billable_text_bytes": 0, "max_spend_microusd": 0,
    "max_price_per_request_microusd": None, "pricing_reference": None,
    "network_timeout_seconds": 40, "subprocess_timeout_seconds": 60,
}


def validate(value, contract):
    validator = Draft202012Validator({**read_json(SCHEMA), "$ref": "#/$defs/" + contract})
    error = next(validator.iter_errors(value), None)
    if error is not None:
        field = ".".join(map(str, error.absolute_path))
        raise AnalysisError(f"Invalid {contract} at {field or 'root'} ({error.validator})")
    return value


def configuration(overrides, language):
    if not isinstance(overrides, dict):
        raise AnalysisError("Voice configuration must be an object")
    cfg = validate({**DEFAULTS, "language": language, **overrides}, "config")
    provider = cfg["provider"]
    if cfg["language"] != language:
        raise AnalysisError("Voice language must match the approved script language")
    for field in ("guidance", "pricing_reference", "model", "voice"):
        if cfg[field]:
            safe_text(cfg[field])
    if bool(cfg["pricing_reference"]) != bool(cfg["max_price_per_request_microusd"]):
        raise AnalysisError("A request price ceiling requires its verified tariff reference")
    if provider in PAID and (not cfg["model"] or not cfg["voice"]):
        raise AnalysisError("Paid providers require an explicit model and voice")
    if provider == "openai":
        if (cfg["model"] not in OPENAI_MODELS or cfg["response_format"] not in {"wav", "mp3"} or
                cfg["provider_settings"] or cfg["dictionaries"]):
            raise AnalysisError("Unsupported OpenAI speech model, format or settings")
        if cfg["guidance"] and cfg["model"] in {"tts-1", "tts-1-hd"}:
            raise AnalysisError("OpenAI tts-1 models do not support instructions")
    elif provider == "elevenlabs":
        speed = cfg["speed"]
        if (cfg["model"] not in ELEVEN_MODELS or cfg["response_format"] != "mp3_44100_128" or
                cfg["guidance"] or not re.fullmatch(r"[a-z]{2}", cfg["language"]) or
                not re.fullmatch(r"[A-Za-z0-9]+", cfg["voice"])):
            raise AnalysisError("Unsupported ElevenLabs model, voice, format or language")
        if speed is not None and (not .7 <= speed <= 1.2 or cfg["model"] in {
                "eleven_v3", "eleven_v4", "eleven_v4_turbo"}):
            raise AnalysisError("Unsupported ElevenLabs speed for this model")
    elif any(cfg[field] for field in ("model", "voice", "speed", "guidance", "dictionaries",
                                     "provider_settings", "response_format", "pricing_reference")):
        raise AnalysisError("Local providers do not accept paid voice or pricing settings")
    return cfg


def script_snapshot(path):
    if path.is_symlink() or not path.is_file():
        raise AnalysisError("Missing or invalid narration script")
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON_BYTES + 1)
    if len(data) > MAX_JSON_BYTES:
        raise AnalysisError("Narration script exceeds the JSON size limit")
    return validate_semantic(json.loads(data), "script"), hashlib.sha256(data).hexdigest()


def approved_script(p2_root, source, manifest, signers):
    if signers.resolve().is_relative_to(p2_root):
        raise AnalysisError("Narration signer trust must be outside the P2 workspace")
    current, context = p2.current_context(p2_root, source, manifest)
    artifact = p2.approval_artifact(p2_root, current, context)
    approval = p2.check_approval(p2_root, current, artifact, signers)
    review, _ = p2.active_review(p2_root, current)
    script, sha = script_snapshot(review / "script.json")
    if sha != current["review_files"]["script.json"]:
        raise AnalysisError("Narration script differs from the verified approval")
    return script, sha, approval["artifact_sha256"], False


def fixture_script(path, approval):
    script, sha = script_snapshot(path)
    if script["provenance"]["kind"] != "fixture" or script["issues"]:
        raise AnalysisError("Fixture mode requires a fixture script without blocking narration issues")
    artifact = {"scope": "p3-offline-fixture-only", "script_sha256": sha}
    record = validate_semantic(read_json(approval), "p1:approval")
    if record["reviewer"] != "offline-fixture" or not approval_matches(record, artifact, "script"):
        raise AnalysisError("Missing or stale offline fixture approval")
    return script, sha, digest(artifact), True


def atomic_json(path, value):
    with tempfile.TemporaryDirectory(prefix=".write-", dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        write_json(temporary, value)
        temporary.replace(path)
        sync_directory(path.parent)


def private_dir(path):
    if path.is_symlink():
        raise AnalysisError("Symbolic links are not allowed for P3 storage")
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def scope_for(cfg, approval, script_sha, segments):
    return digest({"version": CACHE_VERSION, "adapter": ADAPTER_VERSION, "config": cfg,
                   "approval_sha256": approval, "script_sha256": script_sha,
                   "keys": [segment["key"] for segment in segments]})


def prepare_segments(script, cfg, imports):
    mapped = read_json(imports) if imports else {}
    ids = [item["id"] for item in script["segments"]]
    if len(set(ids)) != len(ids) or (cfg["provider"] == "manual" and (
            not isinstance(mapped, dict) or set(mapped) != set(ids))):
        raise AnalysisError("Manual import requires one recording path per unique segment ID")
    if cfg["provider"] != "manual" and imports:
        raise AnalysisError("Import mappings are only valid for the manual provider")
    voice = {key: cfg[key] for key in VOICE_FIELDS}
    outputs = []
    for segment in script["segments"]:
        text = segment["text"]
        safe_text(text)
        if not 0 <= segment["start_us"] < segment["end_us"]:
            raise AnalysisError("Invalid approved narration window")
        path, checksum = None, None
        if cfg["provider"] == "manual":
            raw = mapped[segment["id"]]
            if not isinstance(raw, str) or not raw:
                raise AnalysisError("Manual import path must be a nonempty string")
            path = imports.parent / raw
            checksum = p2.file_sha(path, MAX_AUDIO_BYTES)
        text_sha = hashlib.sha256(text.encode()).hexdigest()
        # Segment IDs and time windows do not affect the generated audio bytes.
        key = digest({"version": CACHE_VERSION, "adapter": ADAPTER_VERSION,
                      "text_sha256": text_sha, "voice": voice, "import_sha256": checksum})
        outputs.append({**segment, "key": key, "text_sha256": text_sha, "import": path,
                        "import_sha256": checksum,
                        "quantity": len(text.encode()) + len(cfg["guidance"].encode())})
    return outputs


def cache_entry(root, key):
    directory = root / "cache" / key
    try:
        if directory.is_symlink() or not directory.is_dir():
            return None
        record = read_json(directory / "metadata.json")
        if record["key"] != key or record["version"] != CACHE_VERSION:
            return None
        for kind, name in (("original", "original.audio"), ("audio", "audio.wav")):
            metadata = validate(record[kind], "audio_file")
            path = directory / name
            if (p2.file_sha(path, MAX_AUDIO_BYTES) != metadata["sha256"] or
                    path.stat().st_size != metadata["size_bytes"]):
                return None
        audio = record["audio"]
        if (audio["codec"], audio["sample_rate_hz"], audio["channels"]) != ("pcm_s16le", 48000, 1):
            return None
        return audio
    except (AnalysisError, OSError, ValueError, TypeError, KeyError):
        return None


def request_status(root, key):
    ledger = root / "requests" / key
    if not ledger.exists():
        return {}, False, False
    if ledger.is_symlink() or not ledger.is_dir():
        raise AnalysisError("Invalid request ledger directory")
    intent = read_json(ledger / "intent.json")
    if intent.get("key") != key:
        raise AnalysisError("Invalid request ledger binding")
    return intent, (ledger / "attempt.json").is_file(), (ledger / "response.audio").is_file()


def make_plan(root, cfg, approved, segments):
    _, script_sha, approval, fixture = approved
    identity = read_json(root / "workspace-id.json")["id"]
    scope = digest({"workspace": identity, "path_sha256": hashlib.sha256(str(root).encode()).hexdigest(),
                    "job": scope_for(cfg, approval, script_sha, segments)})
    paid = cfg["provider"] in PAID
    seen = set()
    pending = reserved_quantity = reserved = attempted = confirmed = unknown = cached = 0
    rows = []
    for segment in segments:
        key = segment["key"]
        first = key not in seen
        quantity = 0
        if paid and first:
            intent, attempt, response = request_status(root, key)
            if intent.get("scope") == scope:
                reserved += 1
                reserved_quantity += intent["billable_text_bytes"]
                attempted += int(attempt)
                confirmed += int(response)
            unknown += int(bool(intent) and not response)
        elif paid:
            intent, _, response = request_status(root, key)
        else:
            intent, response = {}, False

        if cache_entry(root, key):
            status = "cached"
            cached += 1
        elif response:
            status = "response_saved"
        elif intent:
            status = "unknown"
        elif paid:
            status = "planned"
            if first:
                pending += 1
                quantity = segment["quantity"]
        else:
            status = "local"
        seen.add(key)
        rows.append({"id": segment["id"], "text_sha256": segment["text_sha256"], "cache_key": key,
                     "start_us": segment["start_us"], "end_us": segment["end_us"], "status": status,
                     "billable_text_bytes": quantity})

    quantity = sum(row["billable_text_bytes"] for row in rows)
    price = cfg["max_price_per_request_microusd"]
    cost = (reserved + pending) * price if price else None
    issues = []
    if unknown:
        issues.append("unknown_request_outcome")
    if pending:
        if not cfg["allow_paid_tts"]:
            issues.append("paid_tts_disabled")
        if reserved + pending > cfg["max_requests"]:
            issues.append("request_limit_exceeded")
        if reserved_quantity + quantity > cfg["max_billable_text_bytes"]:
            issues.append("billable_quantity_limit_exceeded")
        if cost is None:
            issues.append("verified_price_ceiling_unavailable")
        elif cost > cfg["max_spend_microusd"]:
            issues.append("spending_limit_exceeded")
    pricing = "not_applicable" if not paid else ("operator_supplied_upper_bound" if price else "unavailable")
    totals = {"planned_requests": pending, "reserved_requests": reserved,
              "attempted_requests": attempted, "confirmed_responses": confirmed,
              "unknown_outcomes": unknown, "cached_segments": cached,
              "actual_cost_microusd": None if paid else 0}
    return validate({
        "version": 1, "plan_scope_sha256": scope, "approval_sha256": approval, "script_sha256": script_sha,
        "fixture": fixture, "config": cfg, "totals": totals, "billable_text_bytes": reserved_quantity + quantity,
        "cost_upper_bound_microusd": cost if paid else 0, "pricing_status": pricing,
        "budget_issues": issues, "segments": rows,
    }, "plan")


def spend_record(plan, reviewer, expires):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@+-]{0,99}", reviewer):
        raise AnalysisError("A single spending signer principal is required")
    if not int(time.time()) < expires <= int(time.time()) + 86400:
        raise AnalysisError("Spending authorization expiry must be within the next 24 hours")
    cfg = plan["config"]
    return {"version": 1, "decision": "authorize_paid_tts", "reviewer": reviewer,
            "expires_epoch": expires, "plan_scope_sha256": plan["plan_scope_sha256"],
            "provider": cfg["provider"], "max_requests": cfg["max_requests"],
            "max_billable_text_bytes": cfg["max_billable_text_bytes"],
            "max_spend_microusd": cfg["max_spend_microusd"],
            "max_price_per_request_microusd": cfg["max_price_per_request_microusd"],
            "pricing_reference": cfg["pricing_reference"],
            "pricing_basis": "signer_attests_to_contractual_all_in_request_ceiling"}


def live_authorization(root, plan, args):
    if not args.live or not all((args.spend_signers, args.spend_record, args.spend_signature)):
        raise AnalysisError("Live calls require --live and independent signed spending authorization")
    trust = args.spend_signers.resolve()
    if trust.is_relative_to(root) or (args.p2_dir and trust.is_relative_to(args.p2_dir.resolve())):
        raise AnalysisError("Spending signer trust must be outside the P2 and P3 workspaces")
    record = read_json(args.spend_record)
    try:
        expected = spend_record(plan, record["reviewer"], record["expires_epoch"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError("Malformed spending authorization") from exc
    if p2.json_bytes(record) != p2.json_bytes(expected):
        raise AnalysisError("Spending authorization differs from the current voice plan")
    p2.file_sha(args.spend_signers)
    p2.file_sha(args.spend_signature, 8192)
    try:
        result = subprocess.run([
            "ssh-keygen", "-Y", "verify", "-f", str(trust),
            "-I", expected["reviewer"], "-n", SPENDING_NAMESPACE, "-s", str(args.spend_signature.resolve()),
        ], input=p2.json_bytes(expected), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AnalysisError("Cannot verify spending authorization locally") from exc
    if result.returncode:
        raise AnalysisError("Spending signature invalid or signer not trusted")
    return expected


def paid_response(root, segment, plan, authorization, key):
    cfg = plan["config"]
    ledger = root / "requests" / segment["key"]
    if ledger.exists():
        _, _, saved = request_status(root, segment["key"])
        if not saved:
            raise AnalysisError("Request outcome is unknown; automatic duplicate generation is blocked")
        return ledger / "response.audio", "recovered"
    if authorization is None or int(time.time()) >= authorization["expires_epoch"]:
        raise AnalysisError("Fresh spending authorization is required")
    request = request_for(cfg, segment["text"])
    # One durable reservation per distinct segment, before any transport operation.
    with tempfile.TemporaryDirectory(prefix=".intent-", dir=ledger.parent) as staging:
        staging = Path(staging)
        write_json(staging / "intent.json", {"key": segment["key"], "scope": plan["plan_scope_sha256"],
                   "billable_text_bytes": segment["quantity"], "authorization_sha256": digest(authorization)})
        sync_directory(staging)
        staging.rename(ledger)
        sync_directory(ledger.parent)
    atomic_json(ledger / "attempt.json", {"status": "transport_start_recorded"})
    with tempfile.TemporaryDirectory(prefix=".response-", dir=ledger) as staging:
        candidate = Path(staging) / "body"
        try:
            transport(request, cfg["provider"], key, cfg["network_timeout_seconds"], candidate)
        except Exception:
            atomic_json(ledger / "result.json", {"status": "unknown"})
            # Transport exceptions and response bodies are never exposed.
            raise AnalysisError("Provider request outcome is unknown; automatic retry is blocked") from None
        checksum = p2.file_sha(candidate, MAX_AUDIO_BYTES)
        if candidate.stat().st_size == 0:
            raise AnalysisError("Provider response is empty; request outcome requires reconciliation")
        candidate.replace(ledger / "response.audio")
        sync_directory(ledger)
        atomic_json(ledger / "result.json", {"status": "response_saved", "sha256": checksum})
    return ledger / "response.audio", "generated"


def copy_audio(source, target, expected=None):
    p2.file_sha(source, MAX_AUDIO_BYTES)
    with source.open("rb") as input_file, target.open("xb") as output:
        size = 0
        for block in iter(lambda: input_file.read(65536), b""):
            size += len(block)
            if size > MAX_AUDIO_BYTES:
                raise AnalysisError("Audio input exceeded the size limit")
            output.write(block)
        output.flush()
        os.fsync(output.fileno())
    checksum = p2.file_sha(target, MAX_AUDIO_BYTES)
    if expected is not None and checksum != expected:
        raise AnalysisError("Audio input changed after planning")


def produce_segment(root, segment, plan, authorization, key, log):
    cache_key = segment["key"]
    cached = cache_entry(root, cache_key)
    if cached:
        return cached, "cached"
    cfg = plan["config"]
    provider = cfg["provider"]
    with tempfile.TemporaryDirectory(prefix=".audio-", dir=root / "cache") as staging:
        staging = Path(staging)
        original = staging / "original.audio"
        if provider in PAID:
            path, origin = paid_response(root, segment, plan, authorization, key)
            recorded = path.parent / "result.json"
            expected = read_json(recorded).get("sha256") if recorded.exists() else None
            copy_audio(path, original, expected)
        elif provider == "manual":
            copy_audio(segment["import"], original, segment["import_sha256"])
            origin = "imported"
        else:
            synthetic(segment["text"], original)
            origin = "synthetic"

        audio = staging / "audio.wav"
        original_info, metadata = normalize(original, audio, cfg["subprocess_timeout_seconds"], log)
        if provider in PAID:
            expected_format = "wav" if cfg["response_format"] == "wav" else "mp3"
            if original_info["container_format"] != expected_format:
                raise AnalysisError("Provider audio does not match the requested format")
        write_json(staging / "metadata.json", {"version": CACHE_VERSION, "key": cache_key,
                                              "original": original_info, "audio": metadata})
        for target in (original, audio):
            with target.open("rb") as stream:
                os.fsync(stream.fileno())
        sync_directory(staging)
        destination = root / "cache" / cache_key
        if destination.exists() or destination.is_symlink():
            with tempfile.TemporaryDirectory(prefix=".corrupt-", dir=destination.parent) as quarantine:
                destination.rename(Path(quarantine) / "entry")
                staging.rename(destination)
        else:
            staging.rename(destination)
        sync_directory(destination.parent)
    return metadata, origin


def initialize(root):
    private_dir(root / "cache")
    private_dir(root / "requests")
    identity = root / "workspace-id.json"
    if not identity.exists():
        atomic_json(identity, {"id": uuid.uuid4().hex})
    value = read_json(identity).get("id")
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise AnalysisError("Invalid voice workspace identity")


def publish_plan(root, plan):
    location = p2.publish(root, "plan", {"voice-plan.json": p2.json_bytes(plan)})
    return root / location / "voice-plan.json"


def generate(root, args, approved):
    script, script_sha, approval, fixture = approved
    cfg = configuration(read_json(args.config) if args.config else {}, script["language"])
    if fixture and (cfg["provider"] != "synthetic" or args.live):
        raise AnalysisError("Offline fixture approval authorizes synthetic audio only")
    segments = prepare_segments(script, cfg, args.imports)
    if any(p.is_relative_to(root) for p in (segment["import"].resolve()
           for segment in segments if segment["import"] is not None)):
        raise AnalysisError("Manual audio inputs must be outside the managed P3 output directory")
    initialize(root)
    plan = make_plan(root, cfg, approved, segments)
    path = publish_plan(root, plan)
    summary = {"voice_plan": str(path), "budget_issues": plan["budget_issues"],
               "budget_status": "BLOCKED" if plan["budget_issues"] else "PASS",
               "planned_requests": plan["totals"]["planned_requests"]}
    if args.action == "plan" or args.dry_run:
        return {**summary, "status": "PASS", "execution": "NOT RUN"}
    if plan["budget_issues"]:
        raise AnalysisError("Voice plan is blocked: " + ", ".join(plan["budget_issues"]) + f" ({path})")
    if args.action == "spend-challenge":
        if not plan["totals"]["planned_requests"]:
            raise AnalysisError("The plan does not require new paid requests")
        return spend_record(plan, args.reviewer, args.expires_epoch)

    authorization, key = None, None
    if plan["totals"]["planned_requests"]:
        authorization = live_authorization(root, plan, args)
        key = credential(cfg["provider"])
    # The workspace lock excludes concurrent consumption of the same budget.
    permitted = {row["cache_key"] for row in plan["segments"] if row["billable_text_bytes"]}
    remaining_requests = cfg["max_requests"] - plan["totals"]["reserved_requests"]
    remaining_quantity = cfg["max_billable_text_bytes"] - plan["billable_text_bytes"] + sum(
        row["billable_text_bytes"] for row in plan["segments"])
    remaining_spend = cfg["max_spend_microusd"] - (
        (cfg["max_price_per_request_microusd"] or 0) * plan["totals"]["reserved_requests"])
    results = []
    log_path = path.with_name("audio-processing.log")
    with log_path.open("xb") as log:
        for segment in segments:
            cache_key = segment["key"]
            if cache_key in permitted:
                price = cfg["max_price_per_request_microusd"]
                remaining_requests -= 1
                remaining_quantity -= segment["quantity"]
                remaining_spend -= price
                if min(remaining_requests, remaining_quantity, remaining_spend) < 0:
                    raise AnalysisError("Authorized provider budget exhausted before transport")
                permitted.remove(cache_key)
                segment_authorization = authorization
            else:
                segment_authorization = None
            metadata, origin = produce_segment(root, segment, plan, segment_authorization, key, log)
            available = segment["end_us"] - segment["start_us"]
            results.append({"id": segment["id"], "cache_key": cache_key,
                            "text_sha256": segment["text_sha256"], "audio": f"cache/{cache_key}/audio.wav",
                            "source": origin,
                            "spoken_narration": None if cfg["provider"] == "manual" else cfg["provider"] != "synthetic",
                            "start_us": segment["start_us"], "end_us": segment["end_us"],
                            "available_duration_us": available, "metadata": metadata,
                            "exceeds_window": metadata["duration_us"] > available})
    totals = make_plan(root, cfg, approved, segments)["totals"]
    totals["planned_requests"] = plan["totals"]["planned_requests"]
    totals["cached_segments"] = sum(row["source"] == "cached" for row in results)
    artifact = validate({
        "version": 1, "fixture": fixture, "provider": cfg["provider"], "format": FORMAT,
        "approval_sha256": approval, "script_sha256": script_sha, "plan_scope_sha256": plan["plan_scope_sha256"],
        "totals": totals, "segments": results,
    }, "audio")
    generation = p2.publish(root, "audio", {"audio.json": p2.json_bytes(artifact)})
    target = root / generation / "audio.json"
    p2.switch_state(root, {"audio": generation, "audio_sha256": p2.file_sha(target)})
    return {**summary, "status": "PASS", "audio_manifest": str(target), "totals": totals,
            "overlong_segments": [row["id"] for row in results if row["exceeds_window"]]}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path)
    cli.add_argument("--manifest", type=Path, help="Active P1 frame manifest")
    cli.add_argument("--p2-dir", type=Path)
    cli.add_argument("--allowed-signers", type=Path, help="Human-managed P2 narration trust file")
    cli.add_argument("--fixture-script", type=Path)
    cli.add_argument("--fixture-approval", type=Path)
    cli.add_argument("--output-dir", type=Path, required=True)
    cli.add_argument("--config", type=Path)
    cli.add_argument("--imports", type=Path, help="Manual segment ID to local audio path mapping")
    actions = cli.add_subparsers(dest="action", required=True)
    actions.add_parser("plan")
    run = actions.add_parser("generate", aliases=["recover"])
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--live", action="store_true")
    run.add_argument("--spend-signers", type=Path)
    run.add_argument("--spend-record", type=Path)
    run.add_argument("--spend-signature", type=Path)
    challenge = actions.add_parser("spend-challenge")
    challenge.add_argument("--reviewer", required=True)
    challenge.add_argument("--expires-epoch", required=True, type=int)
    validate_audio = actions.add_parser("validate-audio")
    validate_audio.add_argument("path", type=Path)
    cli.set_defaults(dry_run=False, live=False, spend_signers=None, spend_record=None, spend_signature=None)
    return cli


def execute(args):
    if args.action == "validate-audio":
        with tempfile.TemporaryFile() as log:
            return validate(inspect_audio(args.path, DEFAULTS["subprocess_timeout_seconds"], log), "audio_file")
    output = args.output_dir.resolve()
    for path in (args.config, args.imports, args.spend_record, args.spend_signature):
        if path is not None and path.resolve().is_relative_to(output):
            raise AnalysisError("Configuration, import mapping and spending inputs must be outside the managed output directory")
    production = (args.source, args.manifest, args.p2_dir, args.allowed_signers)
    if args.fixture_script or args.fixture_approval:
        if not args.fixture_script or not args.fixture_approval or any(production):
            raise AnalysisError("Offline fixture inputs must be provided together and separately from production inputs")
        if args.fixture_approval.resolve().is_relative_to(args.output_dir.resolve()):
            raise AnalysisError("Keep fixture approval outside the managed P3 output directory")
        with p2.workspace(args.output_dir, args.fixture_script) as root:
            return generate(root, args, fixture_script(args.fixture_script, args.fixture_approval))
    if not all(production):
        raise AnalysisError("Production mode requires --source, --manifest, --p2-dir and --allowed-signers")
    p2_dir = args.p2_dir.resolve()
    if p2_dir.is_relative_to(output) or output.is_relative_to(p2_dir):
        raise AnalysisError("P2 and P3 workspaces must be separate directories")
    if args.allowed_signers.resolve().is_relative_to(output):
        raise AnalysisError("Narration signer trust must be outside the P3 workspace")
    with p2.workspace(args.p2_dir, args.source, args.manifest) as p2_root:
        approved = approved_script(p2_root, args.source, args.manifest, args.allowed_signers)
        with p2.workspace(args.output_dir, args.source, args.manifest) as root:
            return generate(root, args, approved)


def main():
    args = parser().parse_args()
    try:
        result = execute(args)
    except (AnalysisError, OSError, ValueError, TypeError, KeyError) as exc:
        print(f"Voice production failed: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(p2.json_bytes(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
