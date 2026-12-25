"""会议路由 - 上传、音频播放/流、删音频、重转写、任务进度与取消"""
import asyncio
import hashlib
from typing import Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import get_current_user
from backend.core.access import current_loginid, is_meeting_shared
from backend.core.database import get_db
from backend.models.meeting import Meeting, MeetingStatus
from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
from backend.models.user import User
from backend.services.task_queue_service import (
    DuplicateActiveTaskError,
    is_mysql_deadlock_error,
)
from backend.schemas.meeting import (
    MeetingInitUploadRequest,
    MeetingInitUploadResponse,
)
from backend.api.meeting_routes.common import (
    AUDIO_TICKET_TTL,
    MAX_UPLOAD_BYTES,
    UPLOAD_CHUNK_SIZE,
    _CANCELLED_BY_USER_MESSAGE,
    _guess_audio_media_type,
    _internal_error_detail,
    _iter_object_stream,
    _issue_audio_ticket,
    _parse_range_header,
    _verify_audio_ticket,
    _facade,
    logger,
)

router = APIRouter(prefix="/meetings", tags=["meetings"], dependencies=[Depends(get_current_user)])
# 音频流路由独立于登录态路由：<audio> 标签不会携带 X-User-Info 头，
# 改由查询参数 ticket（短效 HMAC 票据）鉴权，避免被路由级 get_current_user 拦截。
audio_router = APIRouter(prefix="/meetings", tags=["meetings-audio"])


@router.post("/init-upload", response_model=MeetingInitUploadResponse)
async def init_upload(
    body: MeetingInitUploadRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """初始化上传：创建 Meeting 记录（MD5 等文件读完后由服务端计算）

    记录归属账号，后续普通用户只能看到自己的会议。
    """
    m = Meeting(
        file_name=body.file_name,
        file_size=body.file_size,
        file_type=body.file_type,
        status=MeetingStatus.UPLOADING,
        owner_loginid=current_loginid(user_info),
    )
    db.add(m)
    await db.commit()
    await db.refresh(m)
    await _facade().record_action(
        actor=user_info, action="meeting.init_upload",
        target_type="meeting", target_id=str(m.id),
        target_label=body.file_name,
        request=request,
        detail={"file_size": body.file_size, "file_type": body.file_type},
    )
    return MeetingInitUploadResponse(meeting_id=m.id, duplicate=False)


def _hash_stream(file_obj) -> tuple[str, int]:
    """分块计算文件 MD5 与大小（不把整个文件读进内存）

    file_obj 是 Starlette 已经落盘/缓存的 SpooledTemporaryFile，
    这里只按 4MB 块读取，计算完成后把指针复位到 0 供上传使用。
    """
    md5 = hashlib.md5()
    total = 0
    file_obj.seek(0)
    while True:
        chunk = file_obj.read(UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"文件过大（>{MAX_UPLOAD_BYTES // (1024 * 1024)} MB），已拒绝",
            )
        md5.update(chunk)
    file_obj.seek(0)
    return md5.hexdigest(), total


async def _safe_rollback(db: AsyncSession) -> None:
    try:
        await db.rollback()
    except Exception:
        pass


async def _cleanup_uploaded_object(object_key: str) -> None:
    """入队/提交失败时回收刚上传的 MinIO 对象，避免孤儿对象残留"""
    try:
        await _facade().oss_service.delete_file(object_key)
    except Exception as e:
        logger.warning(f"清理上传失败的 MinIO 对象失败 {object_key}: {e}")


@router.post("/{meeting_id}/upload")
async def upload_file(
    meeting_id: int,
    upload_file: UploadFile = File(...),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """上传音频文件到 MinIO（流式 + 边读边算 MD5），并入队转写任务

    关键变化：
    - 分块计算 MD5（4MB/块），不把整个文件读进内存
    - 以文件流直接上传 MinIO，避免整文件常驻内存（OOM 防护）
    - MD5 在服务端增量计算，避免前端自报
    - 文件写完后做 MD5 去重：若已存在同 MD5 的会议 → 复用旧记录，删除新上传的对象
    - 完成后入队 task_queue（worker_loop 自动认领执行），不再用 BackgroundTasks

    数据隔离：只允许操作自己的会议（管理员不受限）；MD5 去重也只在
    同一归属账号范围内生效，避免复用他人会议记录造成越权。
    """
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)

    # 防重入：已上传过音频或状态不是 UPLOADING 的会议禁止重复上传
    if m.oss_object_key or m.status != MeetingStatus.UPLOADING:
        raise HTTPException(
            status_code=409, detail="该会议已上传音频或当前状态不允许重复上传"
        )

    object_key = _facade().oss_service.generate_object_key(upload_file.filename or m.file_name)
    uploaded = False

    try:
        # 先分块算 MD5/大小（流式，不占内存），再流式上传到 MinIO
        digest, total = await asyncio.to_thread(_hash_stream, upload_file.file)
        if total == 0:
            raise HTTPException(status_code=400, detail="上传文件为空")

        # 去重：若 DB 已存在同 MD5 且音频确实已落库 → 复用旧记录
        # 注意 file_md5 没有唯一索引，可能匹配到多条；优先挑已有 object_key 的，
        # 否则（旧记录上传中途失败）当作未命中，继续本次上传。
        # 去重范围限定在同一归属账号内：否则会把别人的会议记录复用到当前用户，
        # 既越权又让当前用户拿到一条自己看不见的会议（前端直接 404）。
        rows = (await db.execute(
            select(Meeting)
            .where(
                Meeting.file_md5 == digest,
                Meeting.id != meeting_id,
                Meeting.owner_loginid == m.owner_loginid,
            )
            .order_by(Meeting.id)
        )).scalars().all()
        existing_meeting = next((x for x in rows if x.oss_object_key), None)
        if existing_meeting is not None:
            # 把当前 meeting 标记为 duplicate，删掉空记录；前端会拿到 duplicate=true
            await db.delete(m)
            await db.commit()
            await _facade().record_action(
                actor=user_info, action="meeting.upload",
                target_type="meeting", target_id=str(existing_meeting.id),
                target_label=existing_meeting.file_name,
                request=request, result="success",
                detail={"duplicate": True, "file_md5": digest},
            )
            return {
                "meeting_id": existing_meeting.id,
                "status": "duplicate",
                "object_key": existing_meeting.oss_object_key,
            }

        await _facade().oss_service.upload_stream(
            upload_file.file,
            object_key,
            total,
            content_type=upload_file.content_type or "audio/mpeg",
        )
        uploaded = True

        m.oss_object_key = object_key
        m.oss_bucket = _facade().oss_service.bucket
        m.file_size = total
        m.file_md5 = digest
        m.status = MeetingStatus.UPLOADED
        # 会议状态更新与任务入队在同一个事务提交，避免中间失败留下孤立状态
        try:
            await _facade().task_queue_service.enqueue(
                db, type=TaskType.TRANSCRIBE, meeting_id=meeting_id, commit=False,
            )
            await db.commit()
        except (DuplicateActiveTaskError, IntegrityError) as e:
            await _safe_rollback(db)
            await _cleanup_uploaded_object(object_key)
            detail = (
                str(e) if isinstance(e, DuplicateActiveTaskError)
                else "转写进行中，请勿重复提交"
            )
            raise HTTPException(status_code=409, detail=detail)
        except OperationalError as e:
            if not is_mysql_deadlock_error(e):
                raise
            await _safe_rollback(db)
            await _cleanup_uploaded_object(object_key)
            raise HTTPException(status_code=409, detail="转写进行中，请勿重复提交")

        await _facade().record_action(
            actor=user_info, action="meeting.upload",
            target_type="meeting", target_id=str(meeting_id),
            target_label=m.file_name,
            request=request,
            detail={"file_size": total, "file_md5": digest},
        )

        return {"meeting_id": meeting_id, "status": "uploaded", "object_key": object_key}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"上传会议 {meeting_id} 失败: {e}", exc_info=True)
        await _safe_rollback(db)
        if uploaded:
            await _cleanup_uploaded_object(object_key)
        try:
            m2 = await db.get(Meeting, meeting_id)
            if m2 is not None and not m2.oss_object_key:
                m2.status = MeetingStatus.FAILED
                m2.error_message = _internal_error_detail("上传失败", e)
                await db.commit()
        except Exception:
            pass
        raise HTTPException(
            status_code=500, detail=_internal_error_detail("上传失败", e)
        )


@router.delete("/{meeting_id}/audio")
async def delete_meeting_audio(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """清理会议原始音频（保留转写、段落、纪要及会议状态，释放存储空间）"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    if m.status in (
        MeetingStatus.UPLOADING,
        MeetingStatus.UPLOADED,
        MeetingStatus.TRANSCRIBING,
    ):
        raise HTTPException(
            status_code=409, detail="会议正在上传或转写中，暂不能清理音频"
        )
    active_task = (await db.execute(
        select(TaskQueue).where(
            TaskQueue.meeting_id == meeting_id,
            TaskQueue.type == TaskType.TRANSCRIBE,
            TaskQueue.status.in_(
                [TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY]
            ),
        ).limit(1)
    )).scalar_one_or_none()
    if active_task is not None:
        raise HTTPException(
            status_code=409, detail="该会议存在进行中的转写任务，暂不能清理音频"
        )

    object_key = m.oss_object_key
    freed_bytes = int(m.file_size or 0) if object_key else 0
    m.oss_object_key = None
    m.file_size = 0
    # 先提交 DB 清除引用，成功后再删 MinIO 对象：
    # 即使对象删除失败也只会残留垃圾对象，不会出现指针悬空/DB 回滚。
    await db.commit()

    object_deleted = False
    if object_key:
        try:
            await _facade().oss_service.delete_file(object_key)
            object_deleted = True
        except Exception as e:
            # 对象已不存在时按容错处理，DB 引用已清理
            logger.warning(f"清理音频对象失败（按已丢失跳过）meeting={meeting_id}: {e}")

    await _facade().record_action(
        actor=user_info, action="meeting.delete_audio",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"freed_bytes": freed_bytes, "object_deleted": object_deleted},
    )
    return {"freed_bytes": freed_bytes, "has_audio": False}


@router.post("/{meeting_id}/retranscribe")
async def retranscribe_meeting(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """重新转写：复用已上传的音频重新入队 ASR 任务

    用于转写失败、或希望用同一份音频重新跑一遍 ASR 的场景。
    """
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    if not m.oss_object_key:
        raise HTTPException(status_code=400, detail="音频文件已丢失，请重新上传")

    # 已有排队中/执行中的转写任务 → 明确返回 409，避免重复入队
    pending = (await db.execute(
        select(TaskQueue).where(
            TaskQueue.meeting_id == meeting_id,
            TaskQueue.type == TaskType.TRANSCRIBE,
            TaskQueue.status.in_(
                [TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY]
            ),
        ).limit(1)
    )).scalar_one_or_none()
    if pending is not None:
        raise HTTPException(status_code=409, detail="转写进行中，请勿重复提交")

    try:
        task = await _facade().task_queue_service.enqueue(
            db, type=TaskType.TRANSCRIBE, meeting_id=meeting_id, commit=False,
        )
        m.status = MeetingStatus.UPLOADED
        m.error_message = None
        m.error_code = None
        await db.commit()
    except (DuplicateActiveTaskError, IntegrityError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="转写进行中，请勿重复提交")
    except OperationalError as e:
        # MySQL 1213 并发死锁：回滚后按重复提交返回 409，其余数据库错误继续抛出
        if not is_mysql_deadlock_error(e):
            raise
        await db.rollback()
        raise HTTPException(status_code=409, detail="转写进行中，请勿重复提交")

    await _facade().record_action(
        actor=user_info, action="meeting.retranscribe",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"task_id": task.id},
    )

    return {
        "meeting_id": meeting_id,
        "task_id": task.id,
        "status": "pending",
        "message": "转写任务已重新入队",
    }


@router.get("/{meeting_id}/task")
async def get_latest_task(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """获取会议最新一条任务的进度（前端轮询用，2s 一次）"""
    # 先校验会议可见性，避免通过任务接口探测他人会议
    await _facade().load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )

    task = await _facade().task_queue_service.get_latest_for_meeting(db, meeting_id)
    if not task:
        return {"status": "none"}
    return {
        "task_id": task.id,
        "type": task.type.value,
        "status": task.status.value,
        "progress": task.progress,
        "progress_text": task.progress_text,
        "attempts": task.attempts,
        "max_attempts": task.max_attempts,
        "error_message": task.error_message,
        "error_code": getattr(task, "error_code", None),
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }


@router.post("/{meeting_id}/task/cancel")
async def cancel_meeting_task(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """手动取消该会议所有活跃任务，并把会议状态恢复到最近一次可用结果"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)

    rows = (await db.execute(
        select(TaskQueue).where(
            TaskQueue.meeting_id == meeting_id,
            TaskQueue.status.in_(
                [TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY]
            ),
        )
    )).scalars().all()
    tasks = list(rows)
    for task in tasks:
        task.status = TaskStatus.FAILED
        task.attempts = task.max_attempts
        task.error_message = _CANCELLED_BY_USER_MESSAGE
        task.error_code = None
        task.progress_text = "已取消"
        task.locked_by = None
        task.locked_at = None
        task.active_lock_key = None

    if tasks:
        if m.meeting_minutes:
            m.status = MeetingStatus.READY
        elif m.transcript_markdown:
            m.status = MeetingStatus.TRANSCRIBED
        elif m.oss_object_key:
            m.status = MeetingStatus.UPLOADED
        else:
            m.status = MeetingStatus.UPLOADING
        m.error_message = None
        m.error_code = None

    await db.commit()
    await _facade().record_action(
        actor=user_info, action="meeting.cancel_task",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"cancelled_count": len(tasks)},
    )
    return {"cancelled_count": len(tasks), "status": m.status.value}


@router.get("/{meeting_id}/play")
async def get_play_url(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """签发短效播放票据并返回前端可达的音频代理 URL"""
    m = await _facade().load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )
    if not m.oss_object_key:
        raise HTTPException(status_code=400, detail="音频尚未上传")
    ticket = _issue_audio_ticket(
        meeting_id, current_loginid(user_info), ttl=AUDIO_TICKET_TTL
    )
    return {
        "play_url": f"/api/v1/meetings/{meeting_id}/audio?ticket={ticket}",
        "expires_in": AUDIO_TICKET_TTL,
    }


@audio_router.get("/{meeting_id}/audio")
async def stream_meeting_audio(
    meeting_id: int,
    ticket: Optional[str] = None,
    range_header: Optional[str] = Header(None, alias="Range"),
    db: AsyncSession = Depends(get_db),
):
    """HTTP Range 音频流代理（通过 query ticket 鉴权，供 <audio> 标签直接使用）"""
    ticket_payload = _verify_audio_ticket(ticket, meeting_id)

    # 实时校验票据所属账号仍然有效：被禁用/删除后票据立即失效
    user_row = (await db.execute(
        select(User).where(User.loginid == ticket_payload.get("loginid"))
    )).scalar_one_or_none()
    if user_row is None or getattr(user_row, "is_active", True) is False:
        raise HTTPException(status_code=401, detail="账号已被禁用或不存在")

    m = await db.get(Meeting, meeting_id)
    if m is None:
        raise HTTPException(status_code=404, detail="会议不存在")

    # 票据签发后分享可能被撤销：实时复核归属/管理员/只读分享关系
    ticket_loginid = ticket_payload.get("loginid") or ""
    if hasattr(m, "owner_loginid"):
        is_owner = bool(ticket_loginid) and m.owner_loginid == ticket_loginid
        is_admin_user = bool(getattr(user_row, "is_admin", False))
        if not is_owner and not is_admin_user:
            if not await is_meeting_shared(db, meeting_id, ticket_loginid):
                raise HTTPException(status_code=403, detail="无权访问该会议音频")

    object_key = m.oss_object_key
    if not object_key:
        raise HTTPException(status_code=400, detail="音频尚未上传")

    try:
        stat = await _facade().oss_service.stat_file(object_key)
    except Exception as e:
        logger.warning(f"音频对象信息读取失败 meeting={meeting_id}: {e}")
        raise HTTPException(status_code=404, detail="音频文件不存在")

    total_size = int(stat.get("size") or 0)
    content_type = _guess_audio_media_type(object_key, stat.get("content_type"))

    if range_header:
        try:
            start, end = _parse_range_header(range_header, total_size)
        except ValueError:
            return Response(
                status_code=416,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes */{total_size}",
                },
            )
        length = end - start + 1
        response = await _facade().oss_service.get_file_range(object_key, start, length)
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{total_size}",
            "Content-Length": str(length),
        }
        return StreamingResponse(
            _iter_object_stream(response),
            status_code=206,
            media_type=content_type,
            headers=headers,
        )

    response = await _facade().oss_service.get_file_range(object_key, 0, total_size)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(total_size),
    }
    return StreamingResponse(
        _iter_object_stream(response),
        status_code=200,
        media_type=content_type,
        headers=headers,
    )
