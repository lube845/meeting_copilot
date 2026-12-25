"""
会议路由聚合入口：实际实现位于 backend.api.meeting_routes 子包。
按严格路由优先级聚合 router、导出 audio_router，并 re-export 全部符号以保持兼容。
"""
from fastapi import APIRouter

from backend.core.access import (
    current_loginid, is_admin, is_meeting_shared, load_visible_meeting, owner_scope,
)
from backend.models.meeting import Meeting, MeetingMinutesHistory, MeetingShare, MeetingStatus
from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
from backend.models.user import User
from backend.schemas.meeting import (
    MeetingExtractInfoResponse, MeetingInitUploadRequest, MeetingInitUploadResponse,
    MeetingListResponse, MeetingMinutesRequest, MeetingMinutesUpdateRequest,
    MeetingResponse, MeetingShareRequest, MeetingTranscriptUpdateRequest,
)
from backend.services import task_queue_service
from backend.services.audit_service import record_action
from backend.services.meeting_service import (
    extract_meeting_info as extract_meeting_info_service, snapshot_meeting_minutes,
)
from backend.services.oss_service import oss_service

from backend.api.meeting_routes import crud, minutes, shares, upload
from backend.api.meeting_routes.common import (
    AUDIO_CHUNK_BYTES, AUDIO_MEDIA_TYPES, AUDIO_TICKET_TTL, MAX_UPLOAD_BYTES,
    STREAM_CHUNK_BYTES, UPLOAD_CHUNK_SIZE, _AUDIO_MIME_TYPES, _CANCELLED_BY_USER_MESSAGE,
    _close_object_response, _escape_like, _format_participants, _guess_audio_media_type,
    _infer_audio_content_type, _internal_error_detail, _issue_audio_ticket,
    _iter_object_stream, _meeting_to_response, _parse_range_header,
    _replace_speaker_names, _verify_audio_ticket, logger,
)
from backend.api.meeting_routes.crud import (
    delete_meeting, get_meeting, get_meeting_stats, list_meetings, list_owners,
    update_meeting_transcript, update_transcript,
)
from backend.api.meeting_routes.minutes import (
    _pandoc_md_to_bytes, _serialize_minutes_history, export_docx, extract_meeting_info,
    generate_meeting_minutes, list_minutes_history, restore_minutes_history,
    restore_minutes_version, update_minutes,
)
from backend.api.meeting_routes.shares import (
    _serialize_meeting_shares, add_meeting_shares, get_meeting_shares,
    list_meeting_shares, list_share_candidates, remove_meeting_share,
)
from backend.api.meeting_routes.upload import (
    _hash_stream, cancel_meeting_task, delete_meeting_audio, get_latest_task,
    get_play_url, init_upload, retranscribe_meeting, stream_meeting_audio, upload_file,
)

audio_router = upload.audio_router


def _route(source_router: APIRouter, endpoint):
    for route in source_router.routes:
        if route.endpoint is endpoint:
            return route
    raise RuntimeError(f"route not found for endpoint: {endpoint}")


# 静态路径（/init-upload、/owners、/stats、/share-candidates）必须位于 /{meeting_id} 之前。
router = APIRouter()
router.routes.extend([
    _route(upload.router, upload.init_upload),
    _route(upload.router, upload.upload_file),
    _route(crud.router, crud.list_meetings),
    _route(crud.router, crud.list_owners),
    _route(crud.router, crud.get_meeting_stats),
    _route(shares.router, shares.list_share_candidates),
    _route(crud.router, crud.get_meeting),
    _route(minutes.router, minutes.extract_meeting_info),
    _route(minutes.router, minutes.list_minutes_history),
    _route(minutes.router, minutes.restore_minutes_history),
    _route(shares.router, shares.list_meeting_shares),
    _route(shares.router, shares.add_meeting_shares),
    _route(shares.router, shares.remove_meeting_share),
    _route(crud.router, crud.update_meeting_transcript),
    _route(minutes.router, minutes.update_minutes),
    _route(upload.router, upload.delete_meeting_audio),
    _route(crud.router, crud.delete_meeting),
    _route(upload.router, upload.retranscribe_meeting),
    _route(minutes.router, minutes.generate_meeting_minutes),
    _route(upload.router, upload.get_latest_task),
    _route(upload.router, upload.cancel_meeting_task),
    _route(upload.router, upload.get_play_url),
    _route(minutes.router, minutes.export_docx),
])
