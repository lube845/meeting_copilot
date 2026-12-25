"""会议路由共享常量与纯函数"""
import asyncio
import logging
import re

from fastapi import HTTPException

from backend.core import auth_token
from backend.core.config import settings
from backend.schemas.meeting import MAX_UPLOAD_BYTES, MeetingResponse

logger = logging.getLogger("backend.api.meeting")

# 上传大小上限（MAX_UPLOAD_BYTES 定义在 schemas/meeting.py，供路由与校验共用）
UPLOAD_CHUNK_SIZE = 4 * 1024 * 1024   # 4MB
STREAM_CHUNK_BYTES = UPLOAD_CHUNK_SIZE

AUDIO_TICKET_TTL = 3600
AUDIO_CHUNK_BYTES = 64 * 1024
_CANCELLED_BY_USER_MESSAGE = "用户已取消"

AUDIO_MEDIA_TYPES = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "webm": "audio/webm",
    "amr": "audio/amr",
}
_AUDIO_MIME_TYPES = AUDIO_MEDIA_TYPES


def _facade():
    """延迟获取聚合入口模块，确保对 facade 属性的 patch（如 record_action）生效"""
    import backend.api.meeting as facade
    return facade


def _issue_audio_ticket(meeting_id: int, loginid: str, ttl: int = AUDIO_TICKET_TTL) -> str:
    """签发短效音频播放票据（绑定 scope / meeting_id / loginid）"""
    return auth_token.sign(
        {"scope": "audio", "meeting_id": meeting_id, "loginid": loginid},
        ttl=ttl,
    )


def _verify_audio_ticket(ticket: str | None, meeting_id: int) -> dict:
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


def _guess_audio_media_type(object_key: str, fallback: str | None = None) -> str:
    """按对象键扩展名推断音频 Content-Type"""
    ext = object_key.rsplit(".", 1)[-1].lower() if "." in (object_key or "") else ""
    if ext in AUDIO_MEDIA_TYPES:
        return AUDIO_MEDIA_TYPES[ext]
    return fallback or "application/octet-stream"


# 向后兼容旧名称
_infer_audio_content_type = _guess_audio_media_type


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


def _meeting_to_response(m) -> MeetingResponse:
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
        error_code=getattr(m, "error_code", None),
        created_at=m.created_at,
        updated_at=m.updated_at,
        transcript_markdown=m.transcript_markdown,
        meeting_minutes=m.meeting_minutes,
        owner_loginid=m.owner_loginid,
        has_audio=bool(m.oss_object_key),
        is_shared=bool(getattr(m, "_is_shared", False)),
        can_edit=bool(getattr(m, "_can_edit", True)),
    )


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
