"""Enable exactly the four DS-04 pilot sources; keep every other source disabled."""
from __future__ import annotations
import json
from db import get_conn, now_str
from prospect_source_pilot import DS04_SOURCE_IDS, PILOT_SOURCE_RESULT_CAP


def activate(conn) -> dict:
    placeholders = ",".join("?" for _ in DS04_SOURCE_IDS)
    rows = [
        dict(row) for row in conn.execute(
            f"SELECT * FROM discovery_source_registry WHERE id IN ({placeholders}) ORDER BY id",
            DS04_SOURCE_IDS,
        )
    ]
    found = {row["id"] for row in rows}
    missing = [source_id for source_id in DS04_SOURCE_IDS if source_id not in found]
    if missing:
        raise RuntimeError("missing DS-04 source(s): " + ", ".join(missing))

    now = now_str()
    conn.execute("UPDATE discovery_source_registry SET is_enabled=0,updated_at=?", (now,))
    for row in rows:
        try:
            notes = json.loads(row.get("notes") or "{}")
        except (TypeError, json.JSONDecodeError):
            notes = {}
        direct = (notes.get("ds03a_compatibility") or {}).get("status") == "compatible"
        recovery = bool((notes.get("ds03b_recovery") or {}).get("pilot_ready"))
        if not (direct or recovery):
            raise RuntimeError(f"source is not compatibility-ready: {row['id']}")
        notes["ds04_pilot"] = {
            "enabled_at": now,
            "source_result_cap": PILOT_SOURCE_RESULT_CAP,
            "mode": "identity_web_recovery" if recovery else "direct_provider",
            "auto_first_touch": False,
            "threshold_override": False,
        }
        conn.execute(
            """UPDATE discovery_source_registry
               SET is_enabled=1,source_only=1,notes=?,updated_at=? WHERE id=?""",
            (json.dumps(notes, ensure_ascii=False, sort_keys=True), now, row["id"]),
        )
    conn.commit()
    enabled = [
        row["id"] for row in conn.execute(
            "SELECT id FROM discovery_source_registry WHERE is_enabled=1 ORDER BY id"
        )
    ]
    if set(enabled) != set(DS04_SOURCE_IDS):
        raise RuntimeError("DS-04 activation invariant failed")
    return {"enabled": enabled, "source_cap": PILOT_SOURCE_RESULT_CAP}


if __name__ == "__main__":
    conn = get_conn()
    try:
        print(json.dumps(activate(conn), ensure_ascii=False, sort_keys=True))
    finally:
        conn.close()
