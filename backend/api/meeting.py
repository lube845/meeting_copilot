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

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request, Header
from fastapi.responses import StreamingResponse, Response
from sqlalchemy import delete, select, func, or_, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.core import auth_token
from backend.core.config import settings
from backend.core.database import get_db
from backend.core.datetime_utils import get_current_time
from backend.core.access import (
    current_loginid,
    is_admin,
    is_meeting_shared,
    load_visible_meeting,
    owner_scope,
)
from backend.core.filename_utils import build_content_disposition, sanitize_filename
from backend.models.meeting import (
    Meeting,
    MeetingMinutesHistory,
    MeetingShare,
    MeetingStatus,
    TranscriptSegment,
)
from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
from backend.models.user import User
from backend.schemas.meeting import (
    MAX_UPLOAD_BYTES,
    MeetingExtractInfoResponse,
    MeetingInitUploadRequest,
    MeetingInitUploadResponse,
    MeetingListResponse,
    MeetingMinutesRequest,
    MeetingMinutesUpdateRequest,
    MeetingResponse,
    MeetingShareRequest,
    MeetingTranscriptResponse,
    MeetingTranscriptUpdateRequest,
    TranscriptSegmentItem,
)
from backend.services import task_queue_service
from backend.services.audit_service import record_action
from backend.services.meeting_service import (
    extract_meeting_info as extract_meeting_info_service,
    snapshot_meeting_minutes,
)
from backend.services.oss_service import oss_service
from backend.services.template_service import load_templates, get_template_keys
from backend.api.auth import get_current_user

router = APIRouter(prefix="/meetings", tags=["meetings"], dependencies=[Depends(get_current_user)])
# 音频流路由独立于登录态路由：<audio> 标签不会携带 X-User-Info 头，
# 改由查询参数 ticket（短效 HMAC 票据）鉴权，避免被路由级 get_current_user 拦截。
audio_router = APIRouter(prefix="/meetings", tags=["meetings-audio"])
logger = logging.getLogger(__name__)

AUDIO_TICKET_TTL = 3600
AUDIO_CHUNK_BYTES = 64 * 1024
_CANCELLED_BY_USER_MESSAGE = "用户已取消"

_AUDIO_MIME_TYPES = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "webm": "audio/webm",
    "amr": "audio/amr",
}


def _issue_audio_ticket(meeting_id: int, loginid: str, ttl: int = AUDIO_TICKET_TTL) -> str:
    """签发短效音频播放票据（绑定 scope / meeting_id / loginid）"""
    return auth_token.sign(
        {"scope": "audio", "meeting_id": meeting_id, "loginid": loginid},
        ttl=ttl,
    )


def _verify_audio_ticket(ticket: Optional[str], meeting_id: int) -> dict:
    """校验音频播放票据：非法/过期 401，跨会议/作用域不符 403"""
    if not ticket:
        raise HTTPException(status_code=401, detail="缺少播放票据")
    payload = auth_token.verify(ticket)
    if not payload:
        raise HTTPException(status_code=401, detail="播放票据无效或已过期")
    if payload.get("scope") != "audio":
        raise HTTPException(status_code=403, detail="票据作用域不匹配")
    try:
        token_meeting_id = int(payload.get("meeting_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="票据会议信息非法")
    if token_meeting_id != meeting_id:
        raise HTTPException(status_code=403, detail="票据与会议不匹配")
    return payload


def _parse_range_header(range_header: str, total_size: int) -> tuple[int, int]:
    """解析单个 HTTP Range（bytes=start-end / start- / -suffix），返回闭区间 (start, end)

    非法、越界、多段或空对象一律抛 ValueError，由调用方返回 416。
    """
    if not range_header or not range_header.strip():
        raise ValueError("缺少 Range")
    value = range_header.strip()
    if not value.lower().startswith("bytes="):
        raise ValueError("仅支持 bytes 范围")
    spec = value[len("bytes="):].strip()
    if not spec or "," in spec or "-" not in spec or total_size <= 0:
        raise ValueError("非法 Range")
    start_s, end_s = spec.split("-", 1)

    if start_s == "":
        if not end_s.isdigit():
            raise ValueError("非法后缀范围")
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("后缀长度非法")
        start = max(total_size - suffix, 0)
        end = total_size - 1
    else:
        if not start_s.isdigit():
            raise ValueError("起始位置非法")
        start = int(start_s)
        if end_s == "":
            end = total_size - 1
        else:
            if not end_s.isdigit():
                raise ValueError("结束位置非法")
            end = int(end_s)
        if start >= total_size or end < start:
            raise ValueError("Range 越界")
        if end >= total_size:
            end = total_size - 1
    return start, end


def _infer_audio_content_type(object_key: str, fallback: Optional[str] = None) -> str:
    """按对象键扩展名推断音频 Content-Type"""
    ext = object_key.rsplit(".", 1)[-1].lower() if "." in (object_key or "") else ""
    if ext in _AUDIO_MIME_TYPES:
        return _AUDIO_MIME_TYPES[ext]
    return fallback or "application/octet-stream"


def _close_object_response(response) -> None:
    if response is None:
        return
    try:
        response.close()
    except Exception:
        pass
    try:
        response.release_conn()
    except Exception:
        pass


async def _iter_object_stream(response, chunk_size: int = AUDIO_CHUNK_BYTES):
    """流式输出 MinIO 响应，结束时（含异常/客户端断开）关闭并释放连接"""
    try:
        while True:
            chunk = await asyncio.to_thread(response.read, chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        await asyncio.to_thread(_close_object_response, response)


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
        is_shared=bool(getattr(m, "_is_shared", False)),
        can_edit=bool(getattr(m, "_can_edit", True)),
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


def _serialize_minutes_history(h: MeetingMinutesHistory) -> dict:
    content = h.content or ""
    return {
        "id": h.id,
        "version_no": h.version_no,
        "template_key": h.template_key,
        "source": h.source,
        "created_by": h.created_by,
        "created_at": h.created_at.isoformat() if h.created_at else None,
        "preview": content[:100],
        "content": content,
    }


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


@router.get("/{meeting_id}", response_model=MeetingResponse)
async def get_meeting(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    m = await load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )
    return _meeting_to_response(m)


@router.post("/{meeting_id}/extract-info", response_model=MeetingExtractInfoResponse)
async def extract_meeting_info(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """AI 从转写中提取会议信息（仅返回预填结果，不直接落库）"""
    m = await load_visible_meeting(db, meeting_id, user_info)
    if not (m.transcript_markdown or "").strip():
        raise HTTPException(status_code=400, detail="转写尚未完成，无法提取会议信息")
    try:
        result = await extract_meeting_info_service(
            m.transcript_markdown, m.speaker_cnt or 0
        )
    except Exception as e:
        logger.error(f"提取会议信息失败 meeting={meeting_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=_internal_error_detail("提取会议信息失败", e),
        )
    await record_action(
        actor=user_info, action="meeting.extract_info",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"speaker_cnt": m.speaker_cnt or 0},
    )
    return result


@router.get("/{meeting_id}/minutes/history")
async def list_minutes_history(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """纪要历史版本列表（归属人、管理员、只读被分享人均可读）"""
    await load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )
    rows = (await db.execute(
        select(MeetingMinutesHistory)
        .where(MeetingMinutesHistory.meeting_id == meeting_id)
        .order_by(
            MeetingMinutesHistory.version_no.desc(),
            MeetingMinutesHistory.id.desc(),
        )
    )).scalars().all()
    return {
        "success": True,
        "items": [_serialize_minutes_history(h) for h in rows],
    }


@router.post(
    "/{meeting_id}/minutes/history/{history_id}/restore",
    response_model=MeetingResponse,
)
async def restore_minutes_version(
    meeting_id: int,
    history_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """恢复指定历史版本：先快照当前内容，再写回目标版本"""
    m = await load_visible_meeting(db, meeting_id, user_info)
    history = (await db.execute(
        select(MeetingMinutesHistory).where(
            MeetingMinutesHistory.id == history_id,
            MeetingMinutesHistory.meeting_id == meeting_id,
        )
    )).scalar_one_or_none()
    if history is None:
        raise HTTPException(status_code=404, detail="历史版本不存在")

    await snapshot_meeting_minutes(
        db,
        m,
        "restore",
        current_loginid(user_info),
        new_content=history.content,
    )
    m.meeting_minutes = history.content
    if (history.content or "").strip() and m.status == MeetingStatus.TRANSCRIBED:
        m.status = MeetingStatus.READY
    await db.commit()
    await record_action(
        actor=user_info, action="meeting.restore_minutes",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"history_id": history_id, "version_no": history.version_no},
    )
    return _meeting_to_response(m)


@router.get("/{meeting_id}/shares")
async def get_meeting_shares(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """获取会议当前分享名单（仅归属人/管理员）"""
    await load_visible_meeting(db, meeting_id, user_info)
    items = await _serialize_meeting_shares(db, meeting_id)
    return {"success": True, "items": items}


@router.post("/{meeting_id}/shares")
async def add_meeting_shares(
    meeting_id: int,
    body: MeetingShareRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """批量分享会议给同事（只读），幂等；跳过归属人自身"""
    m = await load_visible_meeting(db, meeting_id, user_info)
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
    await record_action(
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
    m = await load_visible_meeting(db, meeting_id, user_info)
    await db.execute(
        delete(MeetingShare).where(
            MeetingShare.meeting_id == meeting_id,
            MeetingShare.shared_with_loginid == loginid,
        )
    )
    await db.commit()
    await record_action(
        actor=user_info, action="meeting.unshare",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"loginid": loginid},
    )
    return {"success": True}


@router.put("/{meeting_id}/transcript", response_model=MeetingResponse)
async def update_transcript(
    meeting_id: int,
    body: MeetingTranscriptUpdateRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """在线编辑并保存转写全文（导出 Word 时读取最新内容）"""
    m = await load_visible_meeting(db, meeting_id, user_info)
    m.transcript_markdown = body.transcript_markdown
    if (body.transcript_markdown or "").strip() and m.status == MeetingStatus.UPLOADED:
        m.status = MeetingStatus.TRANSCRIBED
        m.error_message = None
    await db.commit()
    await record_action(
        actor=user_info, action="meeting.update_transcript",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"length": len(body.transcript_markdown or "")},
    )
    return _meeting_to_response(m)


@router.put("/{meeting_id}/minutes", response_model=MeetingResponse)
async def update_minutes(
    meeting_id: int,
    body: MeetingMinutesUpdateRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """在线编辑并保存会议纪要（非空且原为已转写时推进为已完成）"""
    m = await load_visible_meeting(db, meeting_id, user_info)
    await snapshot_meeting_minutes(
        db,
        m,
        "manual_edit",
        current_loginid(user_info),
        new_content=body.meeting_minutes,
    )
    m.meeting_minutes = body.meeting_minutes
    if (body.meeting_minutes or "").strip() and m.status in (
        MeetingStatus.UPLOADED,
        MeetingStatus.TRANSCRIBED,
        MeetingStatus.FAILED,
    ):
        m.status = MeetingStatus.READY
        m.error_message = None
    await db.commit()
    await record_action(
        actor=user_info, action="meeting.update_minutes",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"length": len(body.meeting_minutes or "")},
    )
    return _meeting_to_response(m)


@router.delete("/{meeting_id}/audio")
async def delete_meeting_audio(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """清理会议原始音频（保留转写、段落、纪要及会议状态，释放存储空间）"""
    m = await load_visible_meeting(db, meeting_id, user_info)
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
            await oss_service.delete_file(object_key)
            object_deleted = True
        except Exception as e:
            # 对象已不存在时按容错处理，DB 引用已清理
            logger.warning(f"清理音频对象失败（按已丢失跳过）meeting={meeting_id}: {e}")

    await record_action(
        actor=user_info, action="meeting.delete_audio",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"freed_bytes": freed_bytes, "object_deleted": object_deleted},
    )
    return {"freed_bytes": freed_bytes, "has_audio": False}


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
    await load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )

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


@router.post("/{meeting_id}/task/cancel")
async def cancel_meeting_task(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """手动取消该会议所有活跃任务，并把会议状态恢复到最近一次可用结果"""
    m = await load_visible_meeting(db, meeting_id, user_info)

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
        task.progress_text = "已取消"
        task.locked_by = None
        task.locked_at = None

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

    await db.commit()
    await record_action(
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
    m = await load_visible_meeting(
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
        stat = await oss_service.stat_file(object_key)
    except Exception as e:
        logger.warning(f"音频对象信息读取失败 meeting={meeting_id}: {e}")
        raise HTTPException(status_code=404, detail="音频文件不存在")

    total_size = int(stat.get("size") or 0)
    content_type = _infer_audio_content_type(object_key, stat.get("content_type"))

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
        response = await oss_service.get_file_range(object_key, start, length)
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

    response = await oss_service.get_file_range(object_key, 0, total_size)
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


@router.get("/{meeting_id}/export-docx")
async def export_docx(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """导出包含会议纪要 + 转写全文的 Word 文档（pypandoc）"""
    m = await load_visible_meeting(
        db, meeting_id, user_info, allow_shared=True
    )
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