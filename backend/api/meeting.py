"""
会议路由 - 上传、列表、详情、删除、纪要生成（异步）、播放、导出、任务进度查询
"""
import asyncio
import hashlib
import io
import logging
import re
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.core.config import settings
from backend.core.database import get_db
from backend.core.datetime_utils import get_current_time
from backend.core.access import (
    current_loginid,
    is_admin,
    load_visible_meeting,
    owner_scope,
)
from backend.core.filename_utils import build_content_disposition, sanitize_filename
from backend.models.meeting import Meeting, MeetingStatus, TranscriptSegment
from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
from backend.models.user import User
from backend.schemas.meeting import (
    MAX_UPLOAD_BYTES,
    MeetingInitUploadRequest,
    MeetingInitUploadResponse,
    MeetingListResponse,
    MeetingMinutesRequest,
    MeetingResponse,
    MeetingTranscriptResponse,
    TranscriptSegmentItem,
)
from backend.services import task_queue_service
from backend.services.audit_service import record_action
from backend.services.oss_service import oss_service
from backend.services.template_service import load_templates, get_template_keys
from backend.api.auth import get_current_user

router = APIRouter(prefix="/meetings", tags=["meetings"], dependencies=[Depends(get_current_user)])
logger = logging.getLogger(__name__)


def _escape_like(value: str) -> str:
    """转义 SQL LIKE 通配符，避免用户输入 % / _ 变成通配查询"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _internal_error_detail(prefix: str, exc: Exception) -> str:
    """500 响应文案：仅 DEBUG 下暴露异常详情，否则返回通用提示"""
    if settings.DEBUG:
        return f"{prefix}: {exc}"
    return prefix


def _meeting_to_response(m: Meeting) -> MeetingResponse:
    """ORM → Response（处理 JSON 字段 fallback）"""
    return MeetingResponse(
        id=m.id,
        file_name=m.file_name,
        file_size=m.file_size or 0,
        file_type=m.file_type,
        duration=m.duration,
        status=m.status.value if m.status else None,
        speaker_cnt=m.speaker_cnt or 0,
        meeting_time=m.meeting_time,
        meeting_topic=m.meeting_topic,
        meeting_agenda=m.meeting_agenda,
        meeting_address=m.meeting_address,
        speaker_names=m.speaker_names or [],
        speaker_titles=m.speaker_titles or [],
        template_key=m.template_key,
        error_message=m.error_message,
        created_at=m.created_at,
        updated_at=m.updated_at,
        transcript_markdown=m.transcript_markdown,
        meeting_minutes=m.meeting_minutes,
        owner_loginid=m.owner_loginid,
        has_audio=bool(m.oss_object_key),
    )


def _speaker_map(speaker_names: list, speaker_titles: list, cnt: int) -> str:
    """构建说话人映射字符串（用于模型参考：说话人N -> 真实身份）"""
    lines = []
    for i in range(cnt):
        name = (speaker_names[i] if i < len(speaker_names) else "") or ""
        title = (speaker_titles[i] if i < len(speaker_titles) else "") or ""
        name = name.strip()
        title = title.strip()
        if name or title:
            full = name if not title else f"{name}({title})"
            lines.append(f"说话人{i} -> {full}")
        else:
            lines.append(f"说话人{i} -> 说话人{i}")
    return "\n".join(lines)


def _format_participants(speaker_names: list, speaker_titles: list) -> str:
    """格式化为「参会人员」展示串：'张三(CEO)、李四(CTO)'"""
    parts = []
    for i, name in enumerate(speaker_names):
        name = (name or "").strip()
        title = (speaker_titles[i] if i < len(speaker_titles) else "").strip() if i < len(speaker_titles) else ""
        if name or title:
            full = name if not title else f"{name}({title})"
            parts.append(full)
    return "、".join(parts) if parts else "未填写"


def _replace_speaker_names(content: str, speaker_names: list, speaker_titles: list) -> str:
    """把 说话人0/1/... 替换为真实姓名（带数字边界，避免说话人10 被说话人1 误伤）"""
    for i, name in enumerate(speaker_names):
        name = (name or "").strip()
        title = (speaker_titles[i] if i < len(speaker_titles) else "").strip() if i < len(speaker_titles) else ""
        if name or title:
            full = name if not title else f"{name}({title})"
            content = re.sub(rf"说话人{i}(?!\d)", full, content)
    return content


# ---------- 路由 ----------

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
    await record_action(
        actor=user_info, action="meeting.init_upload",
        target_type="meeting", target_id=str(m.id),
        target_label=body.file_name,
        request=request,
        detail={"file_size": body.file_size, "file_type": body.file_type},
    )
    return MeetingInitUploadResponse(meeting_id=m.id, duplicate=False)


# 上传大小上限（MAX_UPLOAD_BYTES 定义在 schemas/meeting.py，供路由与校验共用）
STREAM_CHUNK_BYTES = 4 * 1024 * 1024   # 4MB


def _hash_stream(file_obj) -> tuple[str, int]:
    """分块计算文件 MD5 与大小（不把整个文件读进内存）

    file_obj 是 Starlette 已经落盘/缓存的 SpooledTemporaryFile，
    这里只按 4MB 块读取，计算完成后把指针复位到 0 供上传使用。
    """
    md5 = hashlib.md5()
    total = 0
    file_obj.seek(0)
    while True:
        chunk = file_obj.read(STREAM_CHUNK_BYTES)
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
    m = await load_visible_meeting(db, meeting_id, user_info)

    # 防重入：已上传过音频或状态不是 UPLOADING 的会议禁止重复上传
    if m.oss_object_key or m.status != MeetingStatus.UPLOADING:
        raise HTTPException(
            status_code=409, detail="该会议已上传音频或当前状态不允许重复上传"
        )

    object_key = oss_service.generate_object_key(upload_file.filename or m.file_name)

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
            await record_action(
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

        await oss_service.upload_stream(
            upload_file.file,
            object_key,
            total,
            content_type=upload_file.content_type or "audio/mpeg",
        )

        m.oss_object_key = object_key
        m.oss_bucket = oss_service.bucket
        m.file_size = total
        m.file_md5 = digest
        m.status = MeetingStatus.UPLOADED
        # 会议状态更新与任务入队在同一个事务提交，避免中间失败留下孤立状态
        await task_queue_service.enqueue(
            db, type=TaskType.TRANSCRIBE, meeting_id=meeting_id, commit=False,
        )
        await db.commit()

        await record_action(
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
        try:
            await db.rollback()
        except Exception:
            pass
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

    # 归属过滤：管理员不加限制，普通用户限定 owner_loginid == 自己
    scope = owner_scope(user_info)
    if scope is not None:
        stmt = stmt.where(scope)
        count_stmt = count_stmt.where(scope)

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

    return MeetingListResponse(
        items=[_meeting_to_response(m) for m in items],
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


@router.get("/{meeting_id}", response_model=MeetingResponse)
async def get_meeting(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    m = await load_visible_meeting(db, meeting_id, user_info)
    return _meeting_to_response(m)


@router.delete("/{meeting_id}")
async def delete_meeting(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    m = await load_visible_meeting(db, meeting_id, user_info)

    file_name = m.file_name
    oss_key = m.oss_object_key

    # 先删依赖行：task_queues.meeting_id 是 NO ACTION 外键，不先删会 1451。
    # 任务行与会议行在同一事务里删除，避免“任务还在、会议没了”。
    await db.execute(delete(TaskQueue).where(TaskQueue.meeting_id == meeting_id))
    await db.delete(m)
    await db.commit()

    await record_action(
        actor=user_info, action="meeting.delete",
        target_type="meeting", target_id=str(meeting_id),
        target_label=file_name,
        request=request,
    )

    # DB 提交成功后再删对象：即使对象删除失败，也只会残留垃圾文件，
    # 不会出现“数据库记录还在、音频已被删”的坏数据。
    if oss_key:
        try:
            await oss_service.delete_file(oss_key)
        except Exception as e:
            logger.warning(f"删除 OSS 对象失败（会议记录已删除）: {e}")

    return {"success": True}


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
    m = await load_visible_meeting(db, meeting_id, user_info)
    if not m.oss_object_key:
        raise HTTPException(status_code=400, detail="音频文件已丢失，请重新上传")

    # 已有排队中/执行中的转写任务 → 直接返回，避免重复入队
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
        return {
            "meeting_id": meeting_id,
            "task_id": pending.id,
            "status": pending.status.value,
            "message": "转写任务正在处理中",
        }

    m.status = MeetingStatus.UPLOADED
    m.error_message = None
    task = await task_queue_service.enqueue(
        db, type=TaskType.TRANSCRIBE, meeting_id=meeting_id, commit=False,
    )
    await db.commit()

    await record_action(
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


@router.post("/{meeting_id}/minutes")
async def generate_meeting_minutes(
    meeting_id: int,
    body: MeetingMinutesRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """生成会议纪要：异步任务

    立即把元数据存库 + 入队 LLM 任务，返回 task_id。前端通过 GET /{meeting_id}/task 轮询进度。
    """
    m = await load_visible_meeting(db, meeting_id, user_info)
    if not m.transcript_markdown:
        raise HTTPException(status_code=400, detail="转写尚未完成，无法生成纪要")

    # 防重入：已有活跃的纪要任务时直接返回该任务，避免重复入队
    pending = (await db.execute(
        select(TaskQueue).where(
            TaskQueue.meeting_id == meeting_id,
            TaskQueue.type == TaskType.GENERATE_MINUTES,
            TaskQueue.status.in_(
                [TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY]
            ),
        ).limit(1)
    )).scalar_one_or_none()
    if pending is not None:
        return {
            "meeting_id": meeting_id,
            "task_id": pending.id,
            "status": pending.status.value,
            "message": "会议纪要生成任务正在处理中",
        }

    # 元数据先存（即使纪要还没生成），让 worker 能拿到
    m.meeting_time = body.meeting_time
    m.meeting_topic = body.meeting_topic
    m.meeting_agenda = body.meeting_agenda
    m.meeting_address = body.meeting_address
    m.speaker_names = body.speaker_names
    m.speaker_titles = body.speaker_titles
    m.template_key = body.template_key
    # 元数据更新与任务入队在同一事务提交
    task = await task_queue_service.enqueue(
        db, type=TaskType.GENERATE_MINUTES, meeting_id=meeting_id, commit=False,
    )
    await db.commit()

    await record_action(
        actor=user_info, action="meeting.generate_minutes",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"template_key": body.template_key, "task_id": task.id},
    )

    return {
        "meeting_id": meeting_id,
        "task_id": task.id,
        "status": "pending",
        "message": "会议纪要生成任务已入队，请通过 /meetings/{id}/task 轮询进度",
    }


@router.get("/{meeting_id}/task")
async def get_latest_task(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """获取会议最新一条任务的进度（前端轮询用，2s 一次）"""
    # 先校验会议可见性，避免通过任务接口探测他人会议
    await load_visible_meeting(db, meeting_id, user_info)

    task = await task_queue_service.get_latest_for_meeting(db, meeting_id)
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
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }


@router.get("/{meeting_id}/play")
async def get_play_url(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """获取 MinIO presigned 播放 URL"""
    m = await load_visible_meeting(db, meeting_id, user_info)
    if not m.oss_object_key:
        raise HTTPException(status_code=400, detail="音频尚未上传")
    signed = await oss_service.get_presigned_url(m.oss_object_key, expires=3600)
    return {"play_url": signed, "expires_in": 3600}


@router.get("/{meeting_id}/export-docx")
async def export_docx(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """导出包含会议纪要 + 转写全文的 Word 文档（pypandoc）"""
    m = await load_visible_meeting(db, meeting_id, user_info)
    if not m.meeting_minutes:
        raise HTTPException(status_code=400, detail="尚未生成会议纪要，无法导出")

    # 处理转写（替换说话人）
    speaker_names = m.speaker_names or []
    speaker_titles = m.speaker_titles or []
    processed_transcript = _replace_speaker_names(m.transcript_markdown or "", speaker_names, speaker_titles)

    # 参会人员
    participants = []
    for i, name in enumerate(speaker_names):
        name = (name or "").strip()
        title = (speaker_titles[i] if i < len(speaker_titles) else "").strip() if i < len(speaker_titles) else ""
        if name or title:
            full = name if not title else f"{name}({title})"
            participants.append(full)
    participants_str = ", ".join(participants) if participants else "未填写"

    md_content = (
        f"# 会议纪要\n\n"
        f"## 会议信息\n\n"
        f"**会议时间**: {m.meeting_time or '未填写'}\n\n"
        f"**会议主题**: {m.meeting_topic or '未填写'}\n\n"
        f"**参会人员**: {participants_str}\n\n"
        f"**会议议题**: {m.meeting_agenda or '未填写'}\n\n"
        f"**会议地址**: {m.meeting_address or '未填写'}\n\n"
        f"---\n\n"
        f"{m.meeting_minutes}\n\n"
        f"---\n\n"
        f"## 附录：转写全文\n\n"
        f"{processed_transcript}\n"
    )

    try:
        docx_bytes = await asyncio.to_thread(_pandoc_md_to_bytes, md_content)
    except Exception as e:
        logger.error(f"pandoc 转换失败: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=_internal_error_detail("Word 导出失败", e),
        )

    ts = get_current_time().strftime("%Y%m%d_%H%M%S")
    base = sanitize_filename(m.file_name, max_len=120, default="meeting")
    base = base.rsplit(".", 1)[0] if "." in base else base
    filename = f"会议纪要_{base}_{ts}.docx"
    return StreamingResponse(
        io.BytesIO(docx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": build_content_disposition(
                filename, fallback=f"meeting_minutes_{ts}.docx"
            )
        },
    )


def _pandoc_md_to_bytes(md_text: str) -> bytes:
    """通过 pypandoc 把 Markdown 转为 docx 字节流"""
    from pypandoc import convert_file

    md_path = None
    target_path = None
    try:
        with NamedTemporaryFile(suffix=".md", delete=False) as md_file:
            md_file.write(md_text.encode("utf-8"))
            md_file.flush()
            md_path = md_file.name
        with NamedTemporaryFile(suffix=".docx", delete=False) as target:
            target_path = target.name
        convert_file(
            source_file=md_path,
            format="markdown",
            to="docx",
            outputfile=target_path,
            extra_args=["--standalone"],
        )
        return Path(target_path).read_bytes()
    finally:
        if md_path and Path(md_path).exists():
            Path(md_path).unlink()
        if target_path and Path(target_path).exists():
            Path(target_path).unlink()