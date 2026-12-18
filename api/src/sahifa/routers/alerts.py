"""Alert channels and what they sent (spec 035).

A workspace's channels are managed here (admin: an alert sends finding summaries out of the
install); a viewer reads the channels and the deliveries. Channels are created with one target
— an email address or an http(s) webhook URL — and their deliveries are written by scans and
sent by the periodic job (`sahifa.jobs.deliver_alerts`).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..auth.deps import actor_of
from ..db.models import AlertChannel, AlertDelivery
from ..deps import access, session
from ..schemas import AlertChannelIn, AlertChannelOut, AlertChannelPatch, AlertDeliveryOut, Items
from ..services import audit
from ..services.alerts import AlertError, check_secret_ref, check_target

router = APIRouter(prefix="/api/alerts", tags=["alerts"])
DELIVERIES_LIMIT = 200


def to_out(channel: AlertChannel) -> AlertChannelOut:
    return AlertChannelOut(
        id=channel.id,
        kind=channel.kind,
        target=channel.target,
        secret_ref=channel.secret_ref,
        enabled=channel.enabled,
        created_at=channel.created_at,
        created_by=channel.created_by,
    )


def delivery_out(d: AlertDelivery) -> AlertDeliveryOut:
    return AlertDeliveryOut(
        id=d.id,
        channel_id=d.channel_id,
        scan_id=d.scan_id,
        finding_id=d.finding_id,
        event=d.event,
        status=d.status,
        attempts=d.attempts,
        created_at=d.created_at,
        last_attempt_at=d.last_attempt_at,
        sent_at=d.sent_at,
        error=d.error,
    )


@router.get("/channels", response_model=Items[AlertChannelOut])
async def list_channels(
    workspace_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Items[AlertChannelOut]:
    stmt = select(AlertChannel).order_by(AlertChannel.created_at, AlertChannel.id)
    if workspace_id is not None:
        stmt = stmt.where(AlertChannel.workspace_id == workspace_id)
    rows = await db.scalars(stmt)
    return Items[AlertChannelOut](items=[caller.stamp(to_out(c), c.workspace_id) for c in rows])


@router.post("/channels", response_model=AlertChannelOut, status_code=status.HTTP_201_CREATED)
async def create_channel(
    body: AlertChannelIn, db: AsyncSession = Depends(session), caller: Access = Depends(access)
) -> AlertChannelOut:
    workspace_id = caller.pick(body.workspace_id, "admin", action="alert_channel.create")
    try:
        target = check_target(body.kind, body.target)
        secret_ref = check_secret_ref(body.secret_ref) if body.kind == "webhook" else None
    except AlertError as e:
        raise HTTPException(422, str(e)) from e
    if body.kind == "email" and body.secret_ref:
        raise HTTPException(422, "an email channel has no signing secret")
    channel = AlertChannel(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        kind=body.kind,
        target=target,
        secret_ref=secret_ref,
        enabled=body.enabled,
        created_by=actor_of(caller.principal),
    )
    db.add(channel)
    audit.record(
        db,
        caller,
        action="alert_channel.created",
        workspace_id=workspace_id,
        object_type="alert_channel",
        object_id=channel.id,
        summary=f"Added an alert channel ({channel.kind})",
        after={"kind": channel.kind, "target": channel.target, "enabled": channel.enabled},
    )
    try:
        await db.commit()
    except IntegrityError as e:
        raise HTTPException(409, "an alert channel with this target exists in the workspace") from e
    await db.refresh(channel)
    return caller.stamp(to_out(channel), channel.workspace_id)


async def _channel(db: AsyncSession, channel_id: uuid.UUID) -> AlertChannel:
    channel = await db.get(AlertChannel, channel_id)
    if channel is None:
        raise HTTPException(404, "alert channel not found")
    return channel


@router.patch("/channels/{channel_id}", response_model=AlertChannelOut)
async def patch_channel(
    channel_id: uuid.UUID,
    body: AlertChannelPatch,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> AlertChannelOut:
    channel = await _channel(db, channel_id)
    caller.require(channel.workspace_id, "admin", action="alert_channel.update")
    before = {"enabled": channel.enabled}
    channel.enabled = body.enabled
    audit.record(
        db,
        caller,
        action="alert_channel.updated",
        workspace_id=channel.workspace_id,
        object_type="alert_channel",
        object_id=channel.id,
        summary=f"Switched an alert channel {'on' if channel.enabled else 'off'}",
        before=before,
        after={"enabled": channel.enabled},
    )
    await db.commit()
    await db.refresh(channel)
    return caller.stamp(to_out(channel), channel.workspace_id)


@router.delete("/channels/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_channel(
    channel_id: uuid.UUID, db: AsyncSession = Depends(session), caller: Access = Depends(access)
) -> Response:
    channel = await _channel(db, channel_id)
    caller.require(channel.workspace_id, "admin", action="alert_channel.delete")
    audit.record(
        db,
        caller,
        action="alert_channel.deleted",
        workspace_id=channel.workspace_id,
        object_type="alert_channel",
        object_id=channel.id,
        summary=f"Removed an alert channel ({channel.kind})",
        before={"kind": channel.kind, "target": channel.target, "enabled": channel.enabled},
    )
    await db.delete(channel)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/deliveries", response_model=Items[AlertDeliveryOut])
async def list_deliveries(
    channel_id: uuid.UUID | None = None,
    status_filter: str | None = None,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Items[AlertDeliveryOut]:
    stmt = (
        select(AlertDelivery)
        .order_by(AlertDelivery.created_at.desc(), AlertDelivery.id)
        .limit(DELIVERIES_LIMIT)
    )
    if channel_id is not None:
        stmt = stmt.where(AlertDelivery.channel_id == channel_id)
    if status_filter is not None:
        stmt = stmt.where(AlertDelivery.status == status_filter)
    rows = await db.scalars(stmt)
    return Items[AlertDeliveryOut](items=[caller.stamp(delivery_out(d), d.workspace_id) for d in rows])
