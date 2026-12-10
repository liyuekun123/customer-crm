"""API Router for Customs Bill-of-Lading Anomaly Detection (Customs Radar).

Standalone customs analytics inside Lanjing CRM:
- Dedicated PostgreSQL tables ``customs_radar_*`` only.
- Never reads/mutates ``customers``, ``contacts``, ``email_outbox``, or ``tasks``.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from db import DB_ACCESS, get_conn
import customs_radar_service as CR

router = APIRouter(prefix="/api/customs-radar", tags=["customs-radar"])


class UploadPreviewIn(BaseModel):
    filename: str
    content_b64: str


class UploadCommitIn(BaseModel):
    filename: str
    content_b64: str
    column_map: dict[str, int | None] | None = None
    header_row_index: int | None = None


class BuyerMarkIn(BaseModel):
    mark_status: str | None = None
    note: str | None = None
    alias_of: str | None = None


class BlocklistAddIn(BaseModel):
    kind: str = "forwarder_name"
    pattern: str


class SettingsUpdateIn(BaseModel):
    trial_window_days: int | None = None
    trial_max_kg: float | None = None
    trial_min_history_shipments: int | None = None
    drop_silent_days: int | None = None
    drop_pct_threshold: float | None = None
    core_supplier_min_share: float | None = None
    core_supplier_min_shipments: int | None = None
    growth_pct_threshold: float | None = None
    growth_min_delta_kg: float | None = None
    single_supplier_share: float | None = None
    high_price_premium_pct: float | None = None


def _actor_from_request(request: Request) -> str:
    return str(getattr(request.state, "crm_user_id", None) or "alex")


@router.get("/overview")
def customs_radar_overview():
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.get_overview(conn)
    finally:
        conn.close()


@router.post("/imports/preview")
def customs_radar_import_preview(body: UploadPreviewIn):
    try:
        raw = CR.decode_upload_bytes(body.content_b64)
        return CR.preview_upload(body.filename, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"解析失败：{type(exc).__name__}: {exc}") from exc


@router.post("/imports/commit")
def customs_radar_import_commit(body: UploadCommitIn, request: Request):
    try:
        raw = CR.decode_upload_bytes(body.content_b64)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.commit_upload(
                conn,
                filename=body.filename,
                content_bytes=raw,
                column_map=body.column_map,
                header_row_index=body.header_row_index,
                uploaded_by=_actor_from_request(request),
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


@router.get("/batches")
def customs_radar_batches():
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return {"ok": True, "items": CR.list_batches(conn)}
    finally:
        conn.close()


@router.delete("/batches/{batch_id}")
def customs_radar_delete_batch(batch_id: str):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            res = CR.delete_batch(conn, batch_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error") or "batch_not_found")
        return res
    finally:
        conn.close()


@router.get("/buyers")
def customs_radar_buyers(
    signal: str = Query("all"),
    country: str = Query(""),
    market_group: str = Query(""),
    category: str = Query(""),
    grade: str = Query(""),
    size_band: str = Query(""),
    mark: str = Query("active"),
    q: str = Query(""),
    sort: str = Query("score"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.list_buyers(
                conn,
                signal=signal,
                country=country,
                market_group=market_group,
                category=category,
                grade=grade,
                size_band=size_band,
                mark=mark,
                q=q,
                sort=sort,
                page=page,
                page_size=page_size,
            )
    finally:
        conn.close()


@router.get("/buyers/{buyer_norm:path}")
def customs_radar_buyer_detail(buyer_norm: str):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            res = CR.get_buyer_detail(conn, buyer_norm)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error") or "buyer_not_found")
        return res
    finally:
        conn.close()


@router.post("/buyer-mark")
def customs_radar_buyer_mark(body: BuyerMarkIn, request: Request, buyer_norm: str = Query(...)):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.set_buyer_mark(
                conn,
                buyer_norm,
                mark_status=body.mark_status,
                note=body.note,
                alias_of=body.alias_of,
                actor=_actor_from_request(request),
            )
    finally:
        conn.close()


@router.post("/blocklist")
def customs_radar_add_blocklist(body: BlocklistAddIn, request: Request):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.add_blocklist_entry(
                conn,
                kind=body.kind,
                pattern=body.pattern,
                actor=_actor_from_request(request),
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


@router.delete("/blocklist/{entry_id}")
def customs_radar_delete_blocklist(entry_id: int):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            res = CR.delete_blocklist_entry(conn, entry_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error") or "entry_not_found")
        return res
    finally:
        conn.close()


@router.put("/settings")
def customs_radar_update_settings(body: SettingsUpdateIn, request: Request):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.update_settings(
                conn,
                body.model_dump(exclude_none=True),
                actor=_actor_from_request(request),
            )
    finally:
        conn.close()


@router.post("/recompute")
def customs_radar_recompute():
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            res = CR.recompute_rollups(conn, refresh_blocklist=True)
        return {"ok": True, **res}
    finally:
        conn.close()


@router.get("/suppliers")
def customs_radar_suppliers(
    q: str = Query(""),
    tier: str = Query(""),
    buyer_country: str = Query(""),
    limit: int = Query(60, ge=1, le=200),
):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.search_suppliers(conn, q=q, tier=tier, buyer_country=buyer_country, limit=limit)
    finally:
        conn.close()


@router.get("/supplier-buyers")
def customs_radar_supplier_buyers(q: str = Query(..., min_length=1)):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            return CR.get_supplier_buyers(conn, q)
    finally:
        conn.close()


@router.get("/export/xlsx")
def customs_radar_export_xlsx(
    signal: str = Query("all"),
    country: str = Query(""),
    market_group: str = Query(""),
    category: str = Query(""),
    grade: str = Query(""),
    size_band: str = Query(""),
    mark: str = Query("active"),
    q: str = Query(""),
    sort: str = Query("score"),
):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            raw = CR.export_xlsx_bytes(
                conn,
                signal=signal,
                country=country,
                market_group=market_group,
                category=category,
                grade=grade,
                size_band=size_band,
                mark=mark,
                q=q,
                sort=sort,
            )
    finally:
        conn.close()
    fname = quote("澜晶海关异动榜单.xlsx")
    return Response(
        content=raw,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )


@router.get("/export/html")
def customs_radar_export_html(
    signal: str = Query("all"),
    country: str = Query(""),
    market_group: str = Query(""),
    category: str = Query(""),
    grade: str = Query(""),
    size_band: str = Query(""),
    mark: str = Query("active"),
    q: str = Query(""),
    sort: str = Query("score"),
):
    conn = get_conn()
    try:
        with DB_ACCESS.begin_write(conn):
            doc = CR.export_html_report(
                conn,
                signal=signal,
                country=country,
                market_group=market_group,
                category=category,
                grade=grade,
                size_band=size_band,
                mark=mark,
                q=q,
                sort=sort,
            )
    finally:
        conn.close()
    fname = quote("澜晶海关异动战报.html")
    return HTMLResponse(
        content=doc,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )
