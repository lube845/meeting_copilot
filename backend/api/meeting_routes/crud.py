"""会议路由 - 列表、统计、归属人、详情、删除、转写编辑"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import get_current_user
from backend.core.access import current_loginid, is_admin, owner_scope
from backend.core.database import get_db
from backend.models.meeting import (
    Meeting,
    MeetingMinutesHistory,
    MeetingShare,
    MeetingStatus,
)
from backend.models.task_queue import TaskQueue
from backend.models.user import User
from backend.schemas.meeting import (
    MeetingListResponse,
    MeetingResponse,
    MeetingTranscriptUpdateRequest,
)
from backend.api.meeting_routes.common import (
    _escape_like,
    _facade,
    _meeting_to_response,
    logger,
)

router = APIRouter(prefix="/meetings", tags=["meetings"], dependencies=[Depends(get_current_user)])


@router.get("", response_model=MeetingListResponse)
async def list_meetings(
    page: int = 1,
    page_size: Optional[int] = None,
    keyword: Optional[str] = None,
    status_filter: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    owner: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """分页获取会议列表

    数据隔离：普通用户只看自己的会议；管理员看全部，
    并可通过 owner 参数按归属账号筛选。
    """
    from backend.core.config import settings

    page = max(1, page)
    page_size = page_size or settings.DEFAULT_PAGE_SIZE
    page_size = min(page_size, settings.MAX_PAGE_SIZE)

    stmt = select(Meeting)
    count_stmt = select(func.count(Meeting.id))

    # 归属过滤：管理员不加限制，普通用户可见「自己创建的 + 被只读分享给我的」
    loginid = current_loginid(user_info)
    admin = is_admin(user_info)
    if not admin:
        shared_meeting_ids = select(MeetingShare.meeting_id).where(
            MeetingShare.shared_with_loginid == loginid
        )
        visible_cond = or_(
            Meeting.owner_loginid == loginid,
            Meeting.id.in_(shared_meeting_ids),
        )
        stmt = stmt.where(visible_cond)
        count_stmt = count_stmt.where(visible_cond)

    # 管理员可按归属账号筛选（普通用户传了也无效，避免越权查询）
    if owner and is_admin(user_info):
        stmt = stmt.where(Meeting.owner_loginid == owner)
        count_stmt = count_stmt.where(Meeting.owner_loginid == owner)

    if keyword:
        like = f"%{_escape_like(keyword)}%"
        cond = or_(
            Meeting.file_name.like(like, escape="\\"),
            Meeting.meeting_topic.like(like, escape="\\"),
        )
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)

    if status_filter:
        try:
            stmt = stmt.where(Meeting.status == MeetingStatus(status_filter))
            count_stmt = count_stmt.where(Meeting.status == MeetingStatus(status_filter))
        except ValueError:
            pass

    # 日期范围（按 created_at 过滤，前端传 'YYYY-MM-DD'）
    if date_from:
        try:
            start_dt = datetime.strptime(date_from, "%Y-%m-%d")
            stmt = stmt.where(Meeting.created_at >= start_dt)
            count_stmt = count_stmt.where(Meeting.created_at >= start_dt)
        except ValueError:
            pass
    if date_to:
        try:
            # 包含整个 date_to 日
            end_dt = datetime.strptime(date_to, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            stmt = stmt.where(Meeting.created_at <= end_dt)
            count_stmt = count_stmt.where(Meeting.created_at <= end_dt)
        except ValueError:
            pass

    stmt = stmt.order_by(Meeting.created_at.desc()).offset((page - 1) * page_size).limit(page_size)

    total = (await db.execute(count_stmt)).scalar() or 0
    items = (await db.execute(stmt)).scalars().all()

    shared_ids: set[int] = set()
    if not admin and items:
        item_ids = [m.id for m in items]
        rows = (await db.execute(
            select(MeetingShare.meeting_id).where(
                MeetingShare.shared_with_loginid == loginid,
                MeetingShare.meeting_id.in_(item_ids),
            )
        )).scalars().all()
        shared_ids = set(rows) & set(item_ids)

    responses = []
    for m in items:
        if admin:
            m._is_shared = False
            m._can_edit = True
        else:
            is_shared = m.id in shared_ids and m.owner_loginid != loginid
            m._is_shared = is_shared
            m._can_edit = not is_shared
        responses.append(_meeting_to_response(m))

    return MeetingListResponse(
        items=responses,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/owners")
async def list_owners(
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """列出所有有会议的归属账号（仅管理员，前端筛选用）

    注意：此路由必须注册在 `/{meeting_id}` 之前，否则 "owners" 会被当成
    meeting_id 解析失败（meeting_id 是 int 类型）。
    """
    if not is_admin(user_info):
        raise HTTPException(status_code=403, detail="仅管理员可访问")

    rows = (await db.execute(
        select(
            Meeting.owner_loginid,
            func.count(Meeting.id).label("cnt"),
        )
        .where(Meeting.owner_loginid.is_not(None))
        .group_by(Meeting.owner_loginid)
        .order_by(func.count(Meeting.id).desc())
    )).all()

    # 带上姓名（users 表里查，可能有人已离职查不到）
    loginids = [r[0] for r in rows]
    names: dict[str, str] = {}
    if loginids:
        user_rows = (await db.execute(
            select(User.loginid, User.name).where(User.loginid.in_(loginids))
        )).all()
        names = {r[0]: r[1] or r[0] for r in user_rows}

    return {
        "success": True,
        "items": [
            {"loginid": r[0], "name": names.get(r[0], r[0]), "count": r[1]}
            for r in rows
        ],
    }


@router.get("/stats")
async def get_meeting_stats(
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """当前可见会议的聚合统计（与列表同口径按 owner_scope 隔离）

    注意：必须注册在 `/{meeting_id}` 之前，否则 stats 会被当成 meeting_id。
    """
    scope = owner_scope(user_info)

    status_stmt = select(Meeting.status, func.count(Meeting.id)).group_by(Meeting.status)
    audio_cond = Meeting.oss_object_key.isnot(None)
    agg_stmt = select(
        func.coalesce(func.sum(Meeting.speaker_cnt), 0),
        func.coalesce(func.sum(case((audio_cond, 1), else_=0)), 0),
        func.coalesce(func.sum(case((audio_cond, Meeting.file_size), else_=0)), 0),
    )
    if scope is not None:
        status_stmt = status_stmt.where(scope)
        agg_stmt = agg_stmt.where(scope)

    status_rows = (await db.execute(status_stmt)).all()
    total_meetings = 0
    ready_count = 0
    failed_count = 0
    transcribing_count = 0
    failed_statuses = {
        MeetingStatus.FAILED,
        MeetingStatus.TRANSCRIBE_FAILED,
        MeetingStatus.UPLOAD_FAILED,
    }
    for status, count in status_rows:
        count = int(count or 0)
        total_meetings += count
        if status == MeetingStatus.READY:
            ready_count += count
        elif status == MeetingStatus.TRANSCRIBING:
            transcribing_count += count
        elif status in failed_statuses:
            failed_count += count

    agg_row = (await db.execute(agg_stmt)).one()
    total_speakers, audio_file_count, total_audio_bytes = agg_row

    return {
        "total_meetings": total_meetings,
        "ready_count": ready_count,
        "failed_count": failed_count,
        "transcribing_count": transcribing_count,
        "total_speakers": int(total_speakers or 0),
        "audio_file_count": int(audio_file_count or 0),
        "total_audio_bytes": int(total_audio_bytes or 0),
    }


@router.get("/{meeting_id}", response_model=MeetingResponse)
async def get_meeting(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    m = await _facade().load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )
    return _meeting_to_response(m)


@router.put("/{meeting_id}/transcript", response_model=MeetingResponse, name="update_transcript")
async def update_meeting_transcript(
    meeting_id: int,
    body: MeetingTranscriptUpdateRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """在线编辑并保存转写全文（导出 Word 时读取最新内容）"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    m.transcript_markdown = body.transcript_markdown
    if (body.transcript_markdown or "").strip() and m.status == MeetingStatus.UPLOADED:
        m.status = MeetingStatus.TRANSCRIBED
        m.error_message = None
        m.error_code = None
    await db.commit()
    await _facade().record_action(
        actor=user_info, action="meeting.update_transcript",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"length": len(body.transcript_markdown or "")},
    )
    return _meeting_to_response(m)


# 兼容旧名称
update_transcript = update_meeting_transcript


@router.delete("/{meeting_id}")
async def delete_meeting(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)

    file_name = m.file_name
    oss_key = m.oss_object_key

    # 先删依赖行：task_queues / meeting_minutes_history / meeting_shares
    # 的 meeting_id 都是外键，不先删会触发 MySQL 1451。
    # 依赖行与会议行在同一事务里删除，避免“依赖还在、会议没了”。
    await db.execute(
        delete(MeetingMinutesHistory).where(
            MeetingMinutesHistory.meeting_id == meeting_id
        )
    )
    await db.execute(
        delete(MeetingShare).where(MeetingShare.meeting_id == meeting_id)
    )
    await db.execute(delete(TaskQueue).where(TaskQueue.meeting_id == meeting_id))
    await db.delete(m)
    await db.commit()

    await _facade().record_action(
        actor=user_info, action="meeting.delete",
        target_type="meeting", target_id=str(meeting_id),
        target_label=file_name,
        request=request,
    )

    # DB 提交成功后再删对象：即使对象删除失败，也只会残留垃圾文件，
    # 不会出现“数据库记录还在、音频已被删”的坏数据。
    if oss_key:
        try:
            await _facade().oss_service.delete_file(oss_key)
        except Exception as e:
            logger.warning(f"删除 OSS 对象失败（会议记录已删除）: {e}")

    return {"success": True}
