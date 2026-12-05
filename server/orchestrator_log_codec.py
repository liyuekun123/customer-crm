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


def _trim_large_list(value, *, max_items=5):
    if not isinstance(value, list) or len(value) <= max_items:
        return value
    return {"_trimmed": True, "count": len(value), "sample": value[:max_items]}


def trim_step_result_for_storage(name, result):
    """Trim repetitive write-only diagnostic blobs before persisting step JSON.

    Preserves all business IDs, error/partial-failure evidence, counts, SQL-indexed
    fields (discovery_run_id, inventory_fingerprint, daily_run.id, result.run_id),
    and fields read by acquisition_health_v3 (p3_budget, supply_alerts.source_roi_observation).
    """
    if not isinstance(result, dict):
        return result
    if name == "daily_acquisition":
        out = dict(result)
        preview = out.get("preview")
        if isinstance(preview, dict):
            run_obj = preview.get("run") if isinstance(preview.get("run"), dict) else {}
            out["preview"] = {
                "_trimmed": True,
                "run_id": run_obj.get("id"),
                "business_date": run_obj.get("business_date"),
                "metrics": preview.get("metrics"),
                "inventory": preview.get("inventory"),
            }
        sr = out.get("supply_recovery")
        if isinstance(sr, dict) and "plan" in sr:
            plan = sr.get("plan")
            out["supply_recovery"] = {
                k: v for k, v in sr.items() if k != "plan"
            }
            out["supply_recovery"]["plan"] = {
                "_trimmed": True,
                "size": len(plan) if isinstance(plan, (dict, list)) else 0,
            }
        scope = out.get("scope")
        if isinstance(scope, dict) and "learning_overlay" in scope:
            ov = scope.get("learning_overlay")
            out["scope"] = {
                k: v for k, v in scope.items() if k != "learning_overlay"
            }
            out["scope"]["learning_overlay"] = {
                "_trimmed": True,
                "keys": len(ov) if isinstance(ov, dict) else 0,
            }
        res = out.get("result")
        if isinstance(res, dict) and isinstance(res.get("results"), list) and len(res["results"]) > 5:
            out["result"] = dict(res)
            out["result"]["results"] = {
                "_trimmed": True,
                "count": len(res["results"]),
            }
        daily_run = out.get("daily_run")
        if isinstance(daily_run, dict) and len(_json(daily_run)) > 2048:
            keep = {
                k: daily_run[k]
                for k in ("id", "business_date", "status", "action", "stop_reason", "metrics", "counts", "updated_at")
                if k in daily_run
            }
            keep["_trimmed"] = True
            out["daily_run"] = keep
        return out

    if name == "resolve_stale_drafts":
        out = dict(result)
        p1 = out.get("p1_auto_verification")
        if isinstance(p1, dict) and isinstance(p1.get("items"), list) and len(p1["items"]) > 5:
            items = p1["items"]
            non_ok = [
                x for x in items
                if isinstance(x, dict) and str(x.get("status") or "").lower() not in ("ok", "pass", "verified", "skipped", "")
            ][:5]
            out["p1_auto_verification"] = {k: v for k, v in p1.items() if k != "items"}
            out["p1_auto_verification"]["items"] = {
                "_trimmed": True,
                "count": len(items),
                "non_ok_sample": non_ok,
            }
        inv = out.get("state_invariants")
        if isinstance(inv, dict) and "approval_bindings" in inv:
            ab = inv["approval_bindings"]
            if isinstance(ab, (dict, list)) and len(_json(ab)) > 1024:
                out["state_invariants"] = dict(inv)
                if isinstance(ab, dict):
                    compact_ab = {
                        k: ({"_trimmed": True, "count": len(v)} if isinstance(v, list) and len(v) > 5 else v)
                        for k, v in ab.items()
                    }
                    out["state_invariants"]["approval_bindings"] = compact_ab
                else:
                    out["state_invariants"]["approval_bindings"] = {"_trimmed": True, "count": len(ab)}
        return out

    if name == "general_task_worker":
        out = dict(result)
        ad = out.get("actionable_dispatch")
        if isinstance(ad, dict) and isinstance(ad.get("priority_items"), list) and len(ad["priority_items"]) > 5:
            out["actionable_dispatch"] = dict(ad)
            out["actionable_dispatch"]["priority_items"] = {
                "_trimmed": True,
                "count": len(ad["priority_items"]),
                "top_ids": [
                    x.get("customer_id") or x.get("id")
                    for x in ad["priority_items"][:5]
                    if isinstance(x, dict)
                ],
            }
        ab = out.get("approval_budget_before_draft")
        if isinstance(ab, dict) and len(_json(ab)) > 1024:
            out["approval_budget_before_draft"] = {
                k: v for k, v in ab.items()
                if not isinstance(v, (list, dict)) or len(_json(v)) <= 256
            }
            out["approval_budget_before_draft"]["_trimmed"] = True
        for sub_key in ("lanjing_commercial_activation", "lanjing_pool_research", "opportunity_tasks"):
            sub = out.get(sub_key)
            if isinstance(sub, dict) and len(_json(sub)) > 1536:
                compact = {}
                for k, v in sub.items():
                    if isinstance(v, list) and len(v) > 5:
                        compact[k] = {"_trimmed": True, "count": len(v)}
                    elif isinstance(v, dict) and len(_json(v)) > 1024:
                        compact[k] = {
                            sk: ({"_trimmed": True, "count": len(sv)} if isinstance(sv, list) and len(sv) > 5 else sv)
                            for sk, sv in v.items()
                        }
                    else:
                        compact[k] = v
                out[sub_key] = compact
        return out

    return result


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
