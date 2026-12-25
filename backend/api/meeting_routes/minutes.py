"""会议路由 - AI 提取、生成纪要、编辑纪要、历史版本、Word 导出"""
import asyncio
import io
from pathlib import Path
from tempfile import NamedTemporaryFile

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import get_current_user
from backend.core.access import current_loginid
from backend.core.database import get_db
from backend.core.datetime_utils import get_current_time
from backend.core.filename_utils import build_content_disposition, sanitize_filename
from backend.models.meeting import (
    Meeting,
    MeetingMinutesHistory,
    MeetingStatus,
)
from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
from backend.services.task_queue_service import (
    DuplicateActiveTaskError,
    is_mysql_deadlock_error,
)
from backend.schemas.meeting import (
    MeetingExtractInfoResponse,
    MeetingMinutesRequest,
    MeetingMinutesUpdateRequest,
    MeetingResponse,
)
from backend.api.meeting_routes.common import (
    _facade,
    _internal_error_detail,
    _meeting_to_response,
    _replace_speaker_names,
    logger,
)

router = APIRouter(prefix="/meetings", tags=["meetings"], dependencies=[Depends(get_current_user)])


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


@router.post("/{meeting_id}/extract-info", response_model=MeetingExtractInfoResponse)
async def extract_meeting_info(
    meeting_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """AI 从转写中提取会议信息（仅返回预填结果，不直接落库）"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    if not (m.transcript_markdown or "").strip():
        raise HTTPException(status_code=400, detail="转写尚未完成，无法提取会议信息")
    try:
        result = await _facade().extract_meeting_info_service(
            m.transcript_markdown, m.speaker_cnt or 0
        )
    except Exception as e:
        logger.error(f"提取会议信息失败 meeting={meeting_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=_internal_error_detail("提取会议信息失败", e),
        )
    await _facade().record_action(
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
    await _facade().load_visible_meeting(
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
    name="restore_minutes_version",
)
async def restore_minutes_history(
    meeting_id: int,
    history_id: int,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """恢复指定历史版本：先快照当前内容，再写回目标版本"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    history = (await db.execute(
        select(MeetingMinutesHistory).where(
            MeetingMinutesHistory.id == history_id,
            MeetingMinutesHistory.meeting_id == meeting_id,
        )
    )).scalar_one_or_none()
    if history is None:
        raise HTTPException(status_code=404, detail="历史版本不存在")

    await _facade().snapshot_meeting_minutes(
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
    await _facade().record_action(
        actor=user_info, action="meeting.restore_minutes",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"history_id": history_id, "version_no": history.version_no},
    )
    return _meeting_to_response(m)


# 兼容旧名称
restore_minutes_version = restore_minutes_history


@router.put("/{meeting_id}/minutes", response_model=MeetingResponse)
async def update_minutes(
    meeting_id: int,
    body: MeetingMinutesUpdateRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """在线编辑并保存会议纪要（非空且原为已转写时推进为已完成）"""
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    await _facade().snapshot_meeting_minutes(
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
        m.error_code = None
    await db.commit()
    await _facade().record_action(
        actor=user_info, action="meeting.update_minutes",
        target_type="meeting", target_id=str(meeting_id),
        target_label=m.file_name,
        request=request,
        detail={"length": len(body.meeting_minutes or "")},
    )
    return _meeting_to_response(m)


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
    m = await _facade().load_visible_meeting(db, meeting_id, user_info)
    if not m.transcript_markdown:
        raise HTTPException(status_code=400, detail="转写尚未完成，无法生成纪要")

    # 防重入：已有活跃的纪要任务时明确返回 409，避免重复入队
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
        raise HTTPException(status_code=409, detail="会议纪要生成进行中，请勿重复提交")

    # 元数据更新与任务入队在同一事务提交（先入队，冲突时不污染元数据）
    try:
        task = await _facade().task_queue_service.enqueue(
            db, type=TaskType.GENERATE_MINUTES, meeting_id=meeting_id, commit=False,
        )
        m.meeting_time = body.meeting_time
        m.meeting_topic = body.meeting_topic
        m.meeting_agenda = body.meeting_agenda
        m.meeting_address = body.meeting_address
        m.speaker_names = body.speaker_names
        m.speaker_titles = body.speaker_titles
        m.template_key = body.template_key
        m.error_code = None
        await db.commit()
    except (DuplicateActiveTaskError, IntegrityError):
        await db.rollback()
        raise HTTPException(status_code=409, detail="会议纪要生成进行中，请勿重复提交")
    except OperationalError as e:
        # MySQL 1213 并发死锁：回滚后按重复提交返回 409，其余数据库错误继续抛出
        if not is_mysql_deadlock_error(e):
            raise
        await db.rollback()
        raise HTTPException(status_code=409, detail="会议纪要生成进行中，请勿重复提交")

    await _facade().record_action(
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


@router.get("/{meeting_id}/export-docx")
async def export_docx(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(get_current_user),
):
    """导出包含会议纪要 + 转写全文的 Word 文档（pypandoc）"""
    m = await _facade().load_visible_meeting(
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
        docx_bytes = await asyncio.to_thread(_facade()._pandoc_md_to_bytes, md_content)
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
