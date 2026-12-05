"""Lossless step references for new orchestrator run payloads.

Step rows remain authoritative; old inline JSON is supported. Never replace
a result unless the persisted step has precisely the same JSON value.
"""
import base64
import binascii
import hashlib
import zlib
import json
import orchestrator_cold_store as COLD

FORMAT = "orchestrator_step_refs_v1"
STEP_FORMAT = "orchestrator_snapshot_zlib_v1"
COMPRESSIBLE_STEPS = frozenset((
    "notification_cleanup",
    "recalculate_today",
    "daily_acquisition",
    "general_task_worker",
    "resolve_stale_drafts",
    "inbound_sync",
    "intake_research",
    "gate_recovery",
))
MAX_STEP_BYTES = 32 * 1024 * 1024


def _envelope_metadata(name, original):
    """Preserve tiny scalar fields queried directly by SQL indexes/reports."""
    meta = {}
    if name == "daily_acquisition":
        for key in ("discovery_run_id", "inventory_fingerprint"):
            val = original.get(key)
            if isinstance(val, str) and val and len(val) <= 128:
                meta[key] = val
        daily_run = original.get("daily_run")
        if isinstance(daily_run, dict):
            drid = daily_run.get("id")
            if isinstance(drid, str) and drid and len(drid) <= 128:
                meta["daily_run_id"] = drid
        res = original.get("result")
        if isinstance(res, dict):
            wrid = res.get("run_id")
            if isinstance(wrid, str) and wrid and len(wrid) <= 128:
                meta["work_run_id"] = wrid
    return meta


def encode_step(name, raw):
    if name not in COMPRESSIBLE_STEPS:
        return raw
    body = raw.encode("utf-8")
    if not 4096 <= len(body) <= MAX_STEP_BYTES:
        return raw
    try:
        original = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    if not isinstance(original, dict) or original.get("_step_storage_format") in (STEP_FORMAT, COLD.FORMAT):
        return raw
    envelope = {
        "_step_storage_format": STEP_FORMAT,
        "raw_bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "data": base64.b64encode(zlib.compress(body, 6)).decode("ascii"),
    }
    envelope.update(_envelope_metadata(name, original))
    packed = _json(envelope)
    return packed if len(packed.encode("utf-8")) < len(body) else raw


def decode_step(name, raw, *, conn=None):
    if name not in COMPRESSIBLE_STEPS or not raw:
        return raw
    data = json.loads(raw)
    if isinstance(data, dict) and data.get("_step_storage_format") == COLD.FORMAT:
        if conn is None:
            raise ValueError("Cold archive requires database context")
        return COLD.read(conn, name, data)
    if not isinstance(data, dict) or data.get("_step_storage_format") != STEP_FORMAT:
        return raw
    try:
        size = data["raw_bytes"]
        if not isinstance(size, int) or not 0 <= size <= MAX_STEP_BYTES:
            raise ValueError("Invalid step size")
        packed = base64.b64decode(data["data"], validate=True)
        decoder = zlib.decompressobj()
        body = decoder.decompress(packed, size + 1)
        if (len(body) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                or hashlib.sha256(body).hexdigest() != data["sha256"]):
            raise ValueError("Step content checksum or length mismatch")
        raw = body.decode("utf-8")
        if not isinstance(json.loads(raw), dict):
            raise ValueError("Invalid step payload")
        return raw
    except (KeyError, TypeError, ValueError, UnicodeError, zlib.error, binascii.Error) as exc:
        raise ValueError("Invalid compressed orchestrator step") from exc


def _json(value):
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def encode(conn, run_id, payload):
    steps = payload.get("steps")
    if not isinstance(steps, list):
        return _json(payload)
    refs = {}
    compact = []
    rows = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT step_index,step_name,result_json FROM worker_orchestrator_steps WHERE run_id=?",
        (run_id,))}
    for pos, step in enumerate(steps):
        row = rows.get(step.get("index"))
        if row and row[0] == step.get("name") and "result" in step:
            try:
                value = json.loads(decode_step(row[0], row[1], conn=conn))
            except (ValueError, TypeError):
                value = None
            if _json(value) == _json(step["result"]):
                refs[str(pos)] = [step["index"], _digest(value)]
                compact.append({k: v for k, v in step.items() if k != "result"})
                continue
        compact.append(step)
    if not refs:
        return _json(payload)
    original = _json(payload)
    encoded = _json({**payload, "steps": compact,
                     "_storage_format": FORMAT, "_step_refs": refs})
    return encoded if len(encoded.encode("utf-8")) < len(original.encode("utf-8")) else original


def decode(conn, run_id, raw):
    payload = json.loads(raw or "{}")
    if payload.get("_storage_format") != FORMAT:
        return payload
    rows = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT step_index,step_name,result_json FROM worker_orchestrator_steps WHERE run_id=?",
        (run_id,))}
    try:
        steps = payload["steps"]
        references = [(int(pos), idx, digest)
                      for pos, (idx, digest) in payload["_step_refs"].items()]
        if any(pos < 0 or pos >= len(steps) for pos, _, _ in references):
            raise ValueError("Invalid step position")
    except (TypeError, KeyError, AttributeError, IndexError, ValueError) as exc:
        raise ValueError("Malformed orchestrator reference payload") from exc
    for pos, idx, digest in references:
        step = steps[pos]
        row = rows.get(idx)
        if not row or step.get("index") != idx or step.get("name") != row[0]:
            raise ValueError("Missing or mismatched orchestrator step reference")
        value = json.loads(decode_step(row[0], row[1], conn=conn))
        if _digest(value) != digest:
            raise ValueError("Orchestrator step reference checksum mismatch")
        step["result"] = value
    del payload["_storage_format"]
    del payload["_step_refs"]
    return payload
