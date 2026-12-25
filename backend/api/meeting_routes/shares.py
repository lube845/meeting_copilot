"""会议路由 - 分享候选人与只读分享管理"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import get_current_user
from backend.core.access import current_loginid
from backend.core.database import get_db
from backend.models.meeting import MeetingShare
from backend.models.user import User
from backend.schemas.meeting import MeetingShareRequest
from backend.api.meeting_routes.common import _escape_like, _facade

router = APIRouter(prefix="/meetings", tags=["meetings"], dependencies=[Depends(get_current_user)])


async def _serialize_meeting_shares(db, meeting_id: int) -> list[dict]:
    rows = (await db.execute(
        select(MeetingShare, User.name, User.department)
        .outerjoin(User, User.loginid == MeetingShare.shared_with_loginid)
        .where(MeetingShare.meeting_id == meeting_id)
        .order_by(MeetingShare.created_at.asc(), MeetingShare.id.asc())
    )).all()
    items = []
    for share, name, department in rows:
        items.append({
            "loginid": share.shared_with_loginid,
            "name": name or share.shared_with_loginid,
            "department": department or "",
            "shared_by_loginid": share.shared_by_loginid,
            "created_at": (
                share.created_at.isoformat() if share.created_at else None
            ),
        })
    return items


@router.get("/share-candidates")
async def list_share_candidates(
    keyword: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """分享弹窗候选人：启用的同事（不含自己），仅返回最小必要字段"""
    loginid = current_loginid(user_info)
    stmt = select(User.loginid, User.name, User.department).where(
        User.is_active == True,  # noqa: E712
        User.loginid != loginid,
    )
    if keyword:
        like = f"%{_escape_like(keyword)}%"
        stmt = stmt.where(or_(
            User.loginid.like(like, escape="\\"),
            User.name.like(like, escape="\\"),
            User.department.like(like, escape="\\"),
        ))
    stmt = stmt.order_by(User.loginid.asc()).limit(50)
    rows = (await db.execute(stmt)).all()
    return {
        "success": True,
        "items": [
            {
                "loginid": row[0],
                "name": row[1] or "",
                "department": row[2] or "",
            }
            for row in rows
        ],
    }


@router.get("/{meeting_id}/shares", name="get_meeting_shares")
async def list_meeting_shares(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """获取会议当前分享名单（仅归属人/管理员）"""
    await _facade().load_visible_meeting(db, meeting_id, user_info)
    items = await _serialize_meeting_shares(db, meeting_id)
    return {"success": True, "items": items}


# 兼容旧名称
get_meeting_shares = list_meeting_shares


@router.post("/{meeting_id}/shares")
async def add_meeting_shares(
    meeting_id: int,
    body: MeetingShareRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """批量分享会议给同事（只读），幂等；跳过归属人自身"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    owner_loginid = m.owner_loginid

    requested: list[str] = []
    seen: set[str] = set()
    for raw in body.loginids or []:
        lid = (raw or "").strip()
        if not lid or lid in seen:
            continue
        seen.add(lid)
        if lid == owner_loginid:
            continue
        requested.append(lid)

    added: list[str] = []
    if requested:
        valid_rows = (await db.execute(
            select(User.loginid).where(
                User.loginid.in_(requested),
                User.is_active == True,  # noqa: E712
            )
        )).scalars().all()
        valid = set(valid_rows)
        invalid = [lid for lid in requested if lid not in valid]
        if invalid:
            raise HTTPException(
                status_code=400,
                detail=f"用户不存在或已被禁用: {invalid[0]}",
            )

        existing_rows = (await db.execute(
            select(MeetingShare.shared_with_loginid).where(
                MeetingShare.meeting_id == meeting_id,
                MeetingShare.shared_with_loginid.in_(requested),
            )
        )).scalars().all()
        existing = set(existing_rows)
        for lid in requested:
            if lid in existing:
                continue
            db.add(MeetingShare(
                meeting_id=meeting_id,
                shared_with_loginid=lid,
                shared_by_loginid=current_loginid(user_info),
            ))
            added.append(lid)

    await db.commit()
    await _facade().record_action(
        actor=user_info, action="meeting.share",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"loginids": requested, "added": added},
    )
    items = await _serialize_meeting_shares(db, meeting_id)
    return {"success": True, "items": items}


@router.delete("/{meeting_id}/shares/{loginid}")
async def remove_meeting_share(
    meeting_id: int,
    loginid: str,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """移除会议分享（仅归属人/管理员）"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    await db.execute(
        delete(MeetingShare).where(
            MeetingShare.meeting_id == meeting_id,
            MeetingShare.shared_with_loginid == loginid,
        )
    )
    await db.commit()
    await _facade().record_action(
        actor=user_info, action="meeting.unshare",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"loginid": loginid},
    )
    return {"success": True}
