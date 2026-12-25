"""
Phase A 核心产品体验功能测试。

覆盖：
- 短效音频播放票据签发 / 校验（合法、跨会议篡改、非法、过期）
- HTTP Range 解析与 206 / 416 / 200 音频流响应头、连接释放
- 转写全文 / 会议纪要在线编辑接口与状态流转
- 手动取消任务及 worker 取消后不覆盖结果保护
"""
import asyncio
import io
import os
import tempfile
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "3306")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "meeting_copilot_test")
os.environ.setdefault("AUTH_SECRET", "test-secret")
os.environ.setdefault("DEFAULT_ADMIN_USER", "admin")
os.environ.setdefault("DEFAULT_ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("OSS_ENDPOINT", "localhost:9000")
os.environ.setdefault("OSS_ACCESS_KEY", "minio")
os.environ.setdefault("OSS_SECRET_KEY", "minio-secret")
os.environ.setdefault("LLM_API_ENDPOINT", "http://127.0.0.1:6028/v1/chat/completions")
os.environ.setdefault("ASR_API_URL", "http://127.0.0.1:6028")


def _fake_meeting(**overrides):
    data = dict(
        id=7,
        file_name="meeting.mp3",
        file_size=10,
        file_type="mp3",
        duration=None,
        status=None,
        speaker_cnt=0,
        meeting_time=None,
        meeting_topic=None,
        meeting_agenda=None,
        meeting_address=None,
        speaker_names=[],
        speaker_titles=[],
        template_key=None,
        error_message=None,
        created_at=None,
        updated_at=None,
        transcript_markdown=None,
        meeting_minutes=None,
        owner_loginid="u1",
        oss_object_key="meetings/audio.mp3",
        segments=[],
    )
    data.update(overrides)
    return SimpleNamespace(**data)


class AudioTicketTests(unittest.TestCase):
    def test_ticket_roundtrip_and_cross_meeting_rejected(self):
        from fastapi import HTTPException
        from backend.api import meeting

        ticket = meeting._issue_audio_ticket(42, "u1", ttl=3600)
        payload = meeting._verify_audio_ticket(ticket, 42)
        self.assertEqual(payload["scope"], "audio")
        self.assertEqual(payload["meeting_id"], 42)
        self.assertEqual(payload["loginid"], "u1")
        self.assertGreater(payload["exp"], time.time())

        with self.assertRaises(HTTPException) as ctx:
            meeting._verify_audio_ticket(ticket, 43)
        self.assertIn(ctx.exception.status_code, (401, 403))

    def test_invalid_and_expired_ticket_rejected(self):
        from fastapi import HTTPException
        from backend.api import meeting

        with self.assertRaises(HTTPException) as ctx:
            meeting._verify_audio_ticket("not-a-token", 42)
        self.assertEqual(ctx.exception.status_code, 401)

        with self.assertRaises(HTTPException) as ctx:
            meeting._verify_audio_ticket(None, 42)
        self.assertEqual(ctx.exception.status_code, 401)

        # 篡改签名
        ticket = meeting._issue_audio_ticket(42, "u1", ttl=3600)
        tampered = ticket[:-1] + ("0" if ticket[-1] != "0" else "1")
        with self.assertRaises(HTTPException) as ctx:
            meeting._verify_audio_ticket(tampered, 42)
        self.assertEqual(ctx.exception.status_code, 401)

        expired = meeting._issue_audio_ticket(42, "u1", ttl=-1)
        with self.assertRaises(HTTPException) as ctx:
            meeting._verify_audio_ticket(expired, 42)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_play_url_uses_relative_audio_endpoint_and_ticket(self):
        from backend.api import meeting

        m = _fake_meeting()
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ):
            res = asyncio.run(
                meeting.get_play_url(
                    meeting_id=7, db=AsyncMock(), user_info={"loginid": "u1"}
                )
            )
        self.assertEqual(res["expires_in"], 3600)
        self.assertTrue(res["play_url"].startswith("/api/v1/meetings/7/audio?ticket="))
        ticket = res["play_url"].split("ticket=", 1)[1]
        payload = meeting._verify_audio_ticket(ticket, 7)
        self.assertEqual(payload["loginid"], "u1")


class RangeParsingTests(unittest.TestCase):
    def test_valid_ranges(self):
        from backend.api.meeting import _parse_range_header

        self.assertEqual(_parse_range_header("bytes=0-99", 1000), (0, 99))
        self.assertEqual(_parse_range_header("bytes=100-", 1000), (100, 999))
        self.assertEqual(_parse_range_header("bytes=-100", 1000), (900, 999))
        # 结束位置超出总长时按 RFC 收敛到末尾
        self.assertEqual(_parse_range_header("bytes=900-5000", 1000), (900, 999))

    def test_invalid_ranges_raise(self):
        from backend.api.meeting import _parse_range_header

        for value in (
            "bytes=1000-",
            "bytes=5-3",
            "bytes=abc-def",
            "items=0-1",
            "bytes=-0",
            "bytes=0-1,2-3",
        ):
            with self.assertRaises(ValueError, msg=value):
                _parse_range_header(value, 1000)

        with self.assertRaises(ValueError):
            _parse_range_header("bytes=0-0", 0)

    def test_content_type_inferred_from_extension(self):
        from backend.api.meeting import _infer_audio_content_type

        self.assertEqual(_infer_audio_content_type("meetings/a.mp3"), "audio/mpeg")
        self.assertEqual(_infer_audio_content_type("meetings/a.wav"), "audio/wav")
        self.assertEqual(_infer_audio_content_type("meetings/a.m4a"), "audio/mp4")
        self.assertEqual(_infer_audio_content_type("meetings/a.ogg"), "audio/ogg")
        self.assertEqual(_infer_audio_content_type("meetings/a.flac"), "audio/flac")
        self.assertEqual(_infer_audio_content_type("meetings/a.webm"), "audio/webm")


class AudioStreamEndpointTests(unittest.TestCase):
    @staticmethod
    def _make_app(active=True):
        from fastapi import FastAPI
        from backend.api import meeting
        from backend.core.database import get_db

        class FakeResult:
            def __init__(self, user):
                self.user = user

            def scalar_one_or_none(self):
                return self.user

        class FakeDb:
            async def get(self, model, ident):
                return SimpleNamespace(id=ident, oss_object_key="meetings/audio.mp3")

            async def execute(self, stmt):
                from backend.models.user import User

                if "users" in str(stmt):
                    return FakeResult(
                        SimpleNamespace(loginid="u1", is_active=active)
                    )
                return FakeResult(None)

        app = FastAPI()
        app.include_router(meeting.audio_router, prefix="/api/v1")
        app.dependency_overrides[get_db] = lambda: FakeDb()
        return app

    @staticmethod
    def _fake_response(payload: bytes):
        class FakeResponse:
            def __init__(self):
                self._buf = io.BytesIO(payload)
                self.closed = False
                self.released = False

            def read(self, size=-1):
                return self._buf.read(size)

            def close(self):
                self.closed = True

            def release_conn(self):
                self.released = True

        return FakeResponse()

    def test_partial_content_206_without_auth_header_and_connection_cleanup(self):
        from fastapi.testclient import TestClient
        from backend.api import meeting

        ticket = meeting._issue_audio_ticket(7, "u1", ttl=3600)
        resp_obj = self._fake_response(b"2345")
        client = TestClient(self._make_app())
        with patch.object(
            meeting.oss_service,
            "stat_file",
            new=AsyncMock(return_value={"size": 10, "content_type": "audio/mpeg"}),
        ), patch.object(
            meeting.oss_service,
            "get_file_range",
            new=AsyncMock(return_value=resp_obj),
        ) as get_range:
            # 不携带 Authorization / X-User-Info 头，模拟 <audio> 标签请求
            r = client.get(
                f"/api/v1/meetings/7/audio?ticket={ticket}",
                headers={"Range": "bytes=2-5"},
            )

        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"2345")
        self.assertEqual(r.headers["accept-ranges"], "bytes")
        self.assertEqual(r.headers["content-range"], "bytes 2-5/10")
        self.assertEqual(r.headers["content-length"], "4")
        self.assertEqual(r.headers["content-type"], "audio/mpeg")
        get_range.assert_awaited_once_with("meetings/audio.mp3", 2, 4)
        self.assertTrue(resp_obj.closed)
        self.assertTrue(resp_obj.released)

    def test_full_content_200_without_range(self):
        from fastapi.testclient import TestClient
        from backend.api import meeting

        ticket = meeting._issue_audio_ticket(7, "u1", ttl=3600)
        resp_obj = self._fake_response(b"abcdefghij")
        client = TestClient(self._make_app())
        with patch.object(
            meeting.oss_service,
            "stat_file",
            new=AsyncMock(return_value={"size": 10, "content_type": "audio/mpeg"}),
        ), patch.object(
            meeting.oss_service,
            "get_file_range",
            new=AsyncMock(return_value=resp_obj),
        ) as get_range:
            r = client.get(f"/api/v1/meetings/7/audio?ticket={ticket}")

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"abcdefghij")
        self.assertEqual(r.headers["accept-ranges"], "bytes")
        self.assertEqual(r.headers["content-length"], "10")
        self.assertEqual(r.headers["content-type"], "audio/mpeg")
        get_range.assert_awaited_once_with("meetings/audio.mp3", 0, 10)
        self.assertTrue(resp_obj.closed)
        self.assertTrue(resp_obj.released)

    def test_out_of_bounds_range_returns_416(self):
        from fastapi.testclient import TestClient
        from backend.api import meeting

        ticket = meeting._issue_audio_ticket(7, "u1", ttl=3600)
        client = TestClient(self._make_app())
        with patch.object(
            meeting.oss_service,
            "stat_file",
            new=AsyncMock(return_value={"size": 10, "content_type": "audio/mpeg"}),
        ), patch.object(
            meeting.oss_service, "get_file_range", new=AsyncMock()
        ) as get_range:
            r = client.get(
                f"/api/v1/meetings/7/audio?ticket={ticket}",
                headers={"Range": "bytes=50-60"},
            )

        self.assertEqual(r.status_code, 416)
        self.assertEqual(r.headers["content-range"], "bytes */10")
        get_range.assert_not_awaited()

    def test_invalid_missing_and_cross_meeting_tickets_rejected(self):
        from fastapi.testclient import TestClient
        from backend.api import meeting

        client = TestClient(self._make_app())
        # 缺失 / 非法 ticket
        r = client.get("/api/v1/meetings/7/audio")
        self.assertEqual(r.status_code, 401)
        r = client.get("/api/v1/meetings/7/audio?ticket=garbage")
        self.assertEqual(r.status_code, 401)
        # 用 meeting 8 的 ticket 访问 meeting 7
        ticket8 = meeting._issue_audio_ticket(8, "u1", ttl=3600)
        r = client.get(f"/api/v1/meetings/7/audio?ticket={ticket8}")
        self.assertIn(r.status_code, (401, 403))

    def test_disabled_user_ticket_rejected(self):
        from fastapi.testclient import TestClient
        from backend.api import meeting

        ticket = meeting._issue_audio_ticket(7, "u1", ttl=3600)
        client = TestClient(self._make_app(active=False))
        r = client.get(f"/api/v1/meetings/7/audio?ticket={ticket}")
        self.assertEqual(r.status_code, 401)


class OssRangeMethodsTests(unittest.TestCase):
    def test_stat_file_and_get_file_range_delegate_to_minio(self):
        from backend.services.oss_service import OSSService

        calls = {}

        class FakeClient:
            def stat_object(self, bucket, key):
                calls["stat"] = (bucket, key)
                return SimpleNamespace(
                    size=1234,
                    content_type="audio/wav",
                    etag="etag",
                    last_modified=None,
                )

            def get_object(self, bucket, key, offset=None, length=None):
                calls["get"] = (bucket, key, offset, length)
                return "stream-object"

        svc = OSSService.__new__(OSSService)
        svc.bucket = "b"
        svc.client = FakeClient()

        stat = asyncio.run(svc.stat_file("k"))
        self.assertEqual(stat["size"], 1234)
        self.assertEqual(stat["content_type"], "audio/wav")
        self.assertEqual(calls["stat"], ("b", "k"))

        obj = asyncio.run(svc.get_file_range("k", 10, 20))
        self.assertEqual(obj, "stream-object")
        self.assertEqual(calls["get"], ("b", "k", 10, 20))


class TranscriptAndMinutesEditTests(unittest.TestCase):
    def test_update_transcript_persists_and_audits(self):
        from backend.api import meeting
        from backend.schemas.meeting import MeetingTranscriptUpdateRequest
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(status=MeetingStatus.TRANSCRIBED, transcript_markdown="旧内容")
        db = AsyncMock()
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                meeting.update_transcript(
                    meeting_id=7,
                    body=MeetingTranscriptUpdateRequest(transcript_markdown="# 新转写"),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )
        self.assertEqual(m.transcript_markdown, "# 新转写")
        self.assertEqual(res.transcript_markdown, "# 新转写")
        db.commit.assert_awaited()
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.update_transcript")

    def test_update_minutes_transitions_transcribed_to_ready(self):
        from backend.api import meeting
        from backend.schemas.meeting import MeetingMinutesUpdateRequest
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(status=MeetingStatus.TRANSCRIBED, transcript_markdown="tr")
        db = AsyncMock()
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                meeting.update_minutes(
                    meeting_id=7,
                    body=MeetingMinutesUpdateRequest(meeting_minutes="# 纪要"),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )
        self.assertEqual(m.meeting_minutes, "# 纪要")
        self.assertEqual(m.status, MeetingStatus.READY)
        self.assertEqual(res.status, "ready")
        db.commit.assert_awaited()
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.update_minutes")

    def test_update_minutes_empty_does_not_upgrade_status(self):
        from backend.api import meeting
        from backend.schemas.meeting import MeetingMinutesUpdateRequest
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(status=MeetingStatus.TRANSCRIBED, transcript_markdown="tr")
        db = AsyncMock()
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            asyncio.run(
                meeting.update_minutes(
                    meeting_id=7,
                    body=MeetingMinutesUpdateRequest(meeting_minutes="   "),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )
        self.assertEqual(m.status, MeetingStatus.TRANSCRIBED)


class CancelTaskTests(unittest.TestCase):
    @staticmethod
    def _task(tid=1, status=None, max_attempts=3):
        from backend.models.task_queue import TaskStatus

        return SimpleNamespace(
            id=tid,
            meeting_id=7,
            type=None,
            status=status or TaskStatus.RUNNING,
            attempts=1,
            max_attempts=max_attempts,
            progress=40,
            progress_text="转写中",
            error_message=None,
            locked_by="worker-1",
            locked_at="now",
            next_run_at=None,
        )

    @staticmethod
    def _fake_db(tasks):
        class FakeResult:
            def scalars(self):
                return self

            def all(self):
                return tasks

        class FakeDb:
            async def execute(self, stmt):
                return FakeResult()

            async def commit(self):
                pass

        return FakeDb()

    def test_cancel_active_tasks_restores_ready_when_minutes_exist(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus

        tasks = [self._task(1), self._task(2, status=TaskStatus.PENDING)]
        m = _fake_meeting(
            status=MeetingStatus.TRANSCRIBING,
            transcript_markdown="tr",
            meeting_minutes="# 已有纪要",
            error_message="旧错误",
        )
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                meeting.cancel_meeting_task(
                    meeting_id=7,
                    request=None,
                    db=self._fake_db(tasks),
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(res, {"cancelled_count": 2, "status": "ready"})
        self.assertEqual(m.status, MeetingStatus.READY)
        self.assertIsNone(m.error_message)
        for t in tasks:
            self.assertEqual(t.status, TaskStatus.FAILED)
            self.assertEqual(t.attempts, t.max_attempts)
            self.assertEqual(t.error_message, "用户已取消")
            self.assertEqual(t.progress_text, "已取消")
            self.assertIsNone(t.locked_by)
            self.assertIsNone(t.locked_at)
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.cancel_task")

    def test_cancel_restores_transcribed_or_uploaded(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        for minutes, transcript, expected in (
            (None, "tr", MeetingStatus.TRANSCRIBED),
            (None, None, MeetingStatus.UPLOADED),
        ):
            m = _fake_meeting(
                status=MeetingStatus.TRANSCRIBING,
                transcript_markdown=transcript,
                meeting_minutes=minutes,
                error_message="err",
            )
            with patch.object(
                meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
            ), patch.object(meeting, "record_action", new=AsyncMock()):
                res = asyncio.run(
                    meeting.cancel_meeting_task(
                        meeting_id=7,
                        request=None,
                        db=self._fake_db([self._task()]),
                        user_info={"loginid": "u1"},
                    )
                )
            self.assertEqual(m.status, expected)
            self.assertEqual(res["status"], expected.value)


class WorkerCancellationGuardTests(unittest.TestCase):
    @staticmethod
    def _fake_session(state):
        class FakeTxn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def begin(self):
                return FakeTxn()

            async def get(self, model, ident, **kwargs):
                from backend.models.task_queue import TaskQueue
                from backend.models.meeting import Meeting

                if model is TaskQueue:
                    return state["task"]
                if model is Meeting:
                    return state["meeting"]
                return None

            async def commit(self):
                pass

            async def flush(self):
                pass

            async def delete(self, obj):
                pass

            def add(self, obj):
                pass

        return FakeSession()

    def test_run_minutes_abandons_writeback_when_cancelled(self):
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.models.meeting import MeetingStatus
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=3,
            meeting_id=7,
            type=TaskType.GENERATE_MINUTES,
            status=TaskStatus.FAILED,
            attempts=3,
            max_attempts=3,
            progress=30,
            progress_text="已取消",
            error_message="用户已取消",
            locked_by=None,
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.TRANSCRIBED,
            transcript_markdown="旧转写",
            meeting_minutes=None,
            error_message=None,
            meeting_time="t",
            meeting_topic="topic",
            meeting_agenda="",
            meeting_address="",
            speaker_names=[],
            speaker_titles=[],
            speaker_cnt=0,
            template_key="标准会议纪要",
        )
        state = {"task": task, "meeting": meeting}

        with patch.object(
            tq, "AsyncSessionLocal", lambda: self._fake_session(state)
        ), patch.object(
            tq, "load_templates", return_value={"标准会议纪要": "模板"}
        ), patch.object(
            tq, "generate_minutes", new=AsyncMock(return_value="新纪要")
        ):
            asyncio.run(tq._run_minutes(3))

        self.assertIsNone(meeting.meeting_minutes)
        self.assertEqual(task.error_message, "用户已取消")

    def test_run_transcribe_abandons_writeback_when_cancelled(self):
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.models.meeting import MeetingStatus
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=4,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.FAILED,
            attempts=3,
            max_attempts=3,
            progress=95,
            progress_text="已取消",
            error_message="用户已取消",
            locked_by=None,
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.UPLOADED,
            transcript_markdown="旧转写",
            meeting_minutes=None,
            error_message=None,
            oss_object_key="meetings/a.mp3",
            file_name="a.mp3",
            speaker_cnt=0,
            segments=[],
        )
        state = {"task": task, "meeting": meeting}
        fd, tmp_audio = tempfile.mkstemp(prefix="mc_test_audio_", suffix=".wav")
        os.close(fd)

        with patch.object(
            tq, "AsyncSessionLocal", lambda: self._fake_session(state)
        ), patch.object(
            tq, "oss_service"
        ) as oss_mock, patch.object(tq, "asr_service") as asr_mock:
            oss_mock.download_to_file = AsyncMock(return_value=tmp_audio)
            asr_mock.transcribe_file = AsyncMock(
                return_value={
                    "markdown": "新转写",
                    "speaker_cnt": 1,
                    "segments": [{"speaker": "speaker_0", "start": 0, "end": 1000, "text": "hi"}],
                }
            )
            asyncio.run(tq._run_transcribe(4))

        self.assertEqual(meeting.transcript_markdown, "旧转写")
        self.assertEqual(meeting.segments, [])
        self.assertFalse(os.path.exists(tmp_audio))

    def test_mark_success_does_not_override_cancelled_task(self):
        from backend.models.task_queue import TaskStatus
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=5,
            meeting_id=7,
            status=TaskStatus.FAILED,
            error_message="用户已取消",
            progress=0,
            progress_text="已取消",
            locked_by=None,
            locked_at=None,
        )
        state = {"task": task, "meeting": None}
        with patch.object(tq, "AsyncSessionLocal", lambda: self._fake_session(state)):
            asyncio.run(tq.mark_success(5))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.error_message, "用户已取消")


class _FakeResult:
    """兼容 scalar / scalars().all() / one() / all() 的轻量查询结果"""

    def __init__(self, rows, scalar_value=None):
        self.rows = list(rows)
        self._scalar = scalar_value

    def scalar(self):
        if self._scalar is not None:
            return self._scalar
        return self.rows[0] if self.rows else None

    def one(self):
        return self.rows[0]

    def all(self):
        return self.rows

    def scalars(self):
        return self

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class _RecordingDb:
    """按调用顺序返回结果并记录 SQL 语句的 Fake Session"""

    def __init__(self, results):
        self._results = list(results)
        self.statements = []
        self.committed = 0

    async def execute(self, stmt):
        self.statements.append(stmt)
        if not self._results:
            raise AssertionError("execute() 调用次数超过预期")
        return self._results.pop(0)

    async def commit(self):
        self.committed += 1


def _fake_user(**overrides):
    data = dict(
        loginid="u1",
        name="张三",
        department="研发部",
        job_title="工程师",
        auth_source="local",
        is_admin=False,
        is_active=True,
        created_at=datetime(2025, 1, 2, 3, 4, 5),
        last_login_at=None,
    )
    data.update(overrides)
    return SimpleNamespace(**data)


class MeetingStatsTests(unittest.TestCase):
    def test_stats_aggregates_status_speakers_and_audio(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        status_rows = [
            (MeetingStatus.READY, 2),
            (MeetingStatus.TRANSCRIBED, 3),
            (MeetingStatus.TRANSCRIBING, 1),
            (MeetingStatus.TRANSCRIBE_FAILED, 1),
            (MeetingStatus.UPLOAD_FAILED, 1),
            (None, 1),
        ]
        agg_row = (12, 4, 4 * 1024 * 1024 + 99)
        db = _RecordingDb([
            _FakeResult(status_rows),
            _FakeResult([agg_row]),
        ])

        res = asyncio.run(
            meeting.get_meeting_stats(
                db=db, user_info={"loginid": "u1", "is_admin": False}
            )
        )

        self.assertEqual(res["total_meetings"], 9)
        self.assertEqual(res["ready_count"], 2)
        self.assertEqual(res["failed_count"], 2)
        self.assertEqual(res["transcribing_count"], 1)
        self.assertEqual(res["total_speakers"], 12)
        self.assertEqual(res["audio_file_count"], 4)
        self.assertEqual(res["total_audio_bytes"], 4 * 1024 * 1024 + 99)
        # 普通用户统计必须带 owner_loginid 隔离条件
        for stmt in db.statements:
            self.assertIn("owner_loginid", str(stmt))
            self.assertIn("u1", stmt.compile().params.values())

    def test_stats_admin_has_no_owner_filter(self):
        from backend.api import meeting

        db = _RecordingDb([
            _FakeResult([]),
            _FakeResult([(0, 0, 0)]),
        ])
        res = asyncio.run(
            meeting.get_meeting_stats(
                db=db, user_info={"loginid": "admin", "is_admin": True}
            )
        )
        self.assertEqual(res["total_meetings"], 0)
        for stmt in db.statements:
            self.assertNotIn("owner_loginid", str(stmt))

    def test_stats_route_registered_before_meeting_id(self):
        from backend.api import meeting

        paths = [getattr(r, "path", "") for r in meeting.router.routes]
        self.assertLess(paths.index("/meetings/stats"), paths.index("/meetings/{meeting_id}"))


class AdminUserTests(unittest.TestCase):
    def test_list_users_keyword_pagination_and_serialization(self):
        from backend.api import users as users_api

        user = _fake_user(loginid="u1", last_login_at=datetime(2025, 2, 3, 4, 5, 6))
        db = _RecordingDb([
            _FakeResult([], scalar_value=1),
            _FakeResult([user]),
        ])
        res = asyncio.run(
            users_api.list_users(
                keyword="a%b_c",
                page=2,
                page_size=10,
                db=db,
                user_info={"loginid": "admin", "is_admin": True},
            )
        )

        self.assertEqual(res["total"], 1)
        self.assertEqual(res["page"], 2)
        self.assertEqual(res["page_size"], 10)
        self.assertEqual(len(res["items"]), 1)
        item = res["items"][0]
        self.assertEqual(item["id"], "u1")
        self.assertEqual(item["loginid"], "u1")
        self.assertEqual(item["name"], "张三")
        self.assertEqual(item["department"], "研发部")
        self.assertEqual(item["auth_source"], "local")
        self.assertFalse(item["is_admin"])
        self.assertTrue(item["is_active"])
        self.assertIsNotNone(item["created_at"])
        self.assertIsNotNone(item["last_login_at"])
        # LIKE 通配符已转义
        list_stmt = db.statements[1]
        self.assertTrue(any("a\\%b\\_c" in str(v) for v in list_stmt.compile().params.values()))

    def test_update_user_success_and_audit(self):
        from backend.api import users as users_api

        user = _fake_user(loginid="u1", is_admin=False, is_active=True)

        class _OneResult(_FakeResult):
            def scalar_one_or_none(self):
                return self.rows[0] if self.rows else None

        db = _RecordingDb([_OneResult([user])])

        with patch.object(users_api, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                users_api.update_user(
                    user_id="u1",
                    body=users_api.UserUpdateRequest(is_admin=True, is_active=False),
                    request=None,
                    db=db,
                    user_info={"loginid": "admin", "is_admin": True},
                )
            )

        self.assertTrue(user.is_admin)
        self.assertFalse(user.is_active)
        self.assertEqual(db.committed, 1)
        self.assertEqual(res["item"]["id"], "u1")
        self.assertTrue(res["item"]["is_admin"])
        self.assertFalse(res["item"]["is_active"])
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "user.update")
        self.assertEqual(rec.await_args.kwargs["target_id"], "u1")

    def test_admin_cannot_demote_or_disable_self(self):
        from fastapi import HTTPException
        from backend.api import users as users_api

        for body in (
            users_api.UserUpdateRequest(is_admin=False),
            users_api.UserUpdateRequest(is_active=False),
        ):
            admin = _fake_user(loginid="admin", is_admin=True, is_active=True)

            class _OneResult(_FakeResult):
                def scalar_one_or_none(self):
                    return self.rows[0] if self.rows else None

            db = _RecordingDb([_OneResult([admin])])
            with patch.object(users_api, "record_action", new=AsyncMock()) as rec:
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(
                        users_api.update_user(
                            user_id="admin",
                            body=body,
                            request=None,
                            db=db,
                            user_info={"loginid": "admin", "is_admin": True},
                        )
                    )
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(db.committed, 0)
            rec.assert_not_awaited()
            self.assertTrue(admin.is_admin)
            self.assertTrue(admin.is_active)

    def test_disabled_user_cannot_login(self):
        from backend.api import auth

        disabled = _fake_user(
            loginid="u1", is_admin=False, is_active=False, salt="s", password_hash="h"
        )

        class _OneResult(_FakeResult):
            def scalar_one_or_none(self):
                return self.rows[0] if self.rows else None

        db = _RecordingDb([_OneResult([disabled])])
        with patch.object(auth, "verify_password", return_value=True) as verify, patch.object(
            auth, "record_action", new=AsyncMock()
        ):
            res = asyncio.run(
                auth.login(
                    body=auth.LoginRequest(loginid="u1", password="pwd"),
                    request=None,
                    db=db,
                )
            )

        self.assertFalse(res.success)
        self.assertIsNone(res.token)
        self.assertIn("禁用", res.message)
        verify.assert_not_called()
        self.assertEqual(db.committed, 0)


class DeleteAudioTests(unittest.TestCase):
    def test_delete_audio_removes_object_and_keeps_transcript_and_minutes(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(
            status=MeetingStatus.READY,
            file_size=123456,
            transcript_markdown="# 转写全文",
            meeting_minutes="# 会议纪要",
            segments=[{"speaker": "speaker_0", "text": "hi"}],
        )
        db = _RecordingDb([_FakeResult([])])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting.oss_service, "delete_file", new=AsyncMock(return_value=True)
        ) as delete_file, patch.object(
            meeting, "record_action", new=AsyncMock()
        ) as rec:
            res = asyncio.run(
                meeting.delete_meeting_audio(
                    meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                )
            )

        delete_file.assert_awaited_once_with("meetings/audio.mp3")
        self.assertIsNone(m.oss_object_key)
        self.assertEqual(m.file_size, 0)
        self.assertEqual(m.transcript_markdown, "# 转写全文")
        self.assertEqual(m.meeting_minutes, "# 会议纪要")
        self.assertEqual(m.status, MeetingStatus.READY)
        self.assertEqual(m.segments, [{"speaker": "speaker_0", "text": "hi"}])
        self.assertEqual(res, {"freed_bytes": 123456, "has_audio": False})
        self.assertEqual(db.committed, 1)
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.delete_audio")

    def test_delete_audio_tolerates_missing_object(self):
        from backend.api import meeting

        m = _fake_meeting(file_size=2048, transcript_markdown="tr", meeting_minutes="min")
        db = _RecordingDb([_FakeResult([])])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting.oss_service,
            "delete_file",
            new=AsyncMock(side_effect=Exception("NoSuchKey")),
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            res = asyncio.run(
                meeting.delete_meeting_audio(
                    meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                )
            )

        self.assertIsNone(m.oss_object_key)
        self.assertEqual(m.file_size, 0)
        self.assertEqual(res, {"freed_bytes": 2048, "has_audio": False})


class StorageCleanupTests(unittest.TestCase):
    def test_storage_stats_reports_disk_and_audio_totals(self):
        from backend.api import settings as settings_api

        db = _RecordingDb([_FakeResult([(3, 987654321)])])
        usage = SimpleNamespace(total=1000, used=250, free=750)
        with patch.object(settings_api.shutil, "disk_usage", return_value=usage) as disk:
            res = asyncio.run(settings_api.get_storage_stats(db=db))

        expected_path = "/workspace" if os.path.isdir("/workspace") else os.getcwd()
        disk.assert_called_once_with(expected_path)
        self.assertEqual(res["audio_file_count"], 3)
        self.assertEqual(res["total_audio_bytes"], 987654321)
        self.assertEqual(res["disk_total_bytes"], 1000)
        self.assertEqual(res["disk_used_bytes"], 250)
        self.assertEqual(res["disk_free_bytes"], 750)
        self.assertEqual(res["disk_used_percent"], 25.0)

    def test_cleanup_audio_dry_run_only_counts(self):
        from backend.api import settings as settings_api

        m1 = _fake_meeting(id=1, file_size=1000)
        m2 = _fake_meeting(id=2, file_size=2000)
        db = _RecordingDb([_FakeResult([m1, m2])])
        with patch.object(
            settings_api, "record_action", new=AsyncMock()
        ) as rec, patch.object(
            settings_api.oss_service, "delete_file", new=AsyncMock()
        ) as delete_file:
            res = asyncio.run(
                settings_api.cleanup_audio(
                    body=settings_api.StorageCleanupRequest(
                        older_than_days=30, dry_run=True
                    ),
                    request=None,
                    db=db,
                    user_info={"loginid": "admin", "is_admin": True},
                )
            )

        self.assertEqual(
            res,
            {"dry_run": True, "matched_count": 2, "deleted_count": 0, "freed_bytes": 3000},
        )
        delete_file.assert_not_awaited()
        rec.assert_not_awaited()
        self.assertEqual(db.committed, 0)
        stmt = str(db.statements[0])
        self.assertIn("meetings.oss_object_key IS NOT NULL", stmt)
        self.assertIn("meetings.created_at <", stmt)

    def test_cleanup_audio_actual_deletes_and_audits(self):
        from backend.api import settings as settings_api

        m1 = _fake_meeting(id=1, file_size=1000, oss_object_key="meetings/a.mp3")
        m2 = _fake_meeting(id=2, file_size=2000, oss_object_key="meetings/b.mp3")
        db = _RecordingDb([_FakeResult([m1, m2])])
        with patch.object(
            settings_api, "record_action", new=AsyncMock()
        ) as rec, patch.object(
            settings_api.oss_service,
            "delete_file",
            new=AsyncMock(return_value=True),
        ) as delete_file:
            res = asyncio.run(
                settings_api.cleanup_audio(
                    body=settings_api.StorageCleanupRequest(
                        older_than_days=7, dry_run=False
                    ),
                    request=None,
                    db=db,
                    user_info={"loginid": "admin", "is_admin": True},
                )
            )

        self.assertEqual(
            res,
            {"dry_run": False, "matched_count": 2, "deleted_count": 2, "freed_bytes": 3000},
        )
        self.assertEqual(delete_file.await_count, 2)
        for m in (m1, m2):
            self.assertIsNone(m.oss_object_key)
            self.assertEqual(m.file_size, 0)
        self.assertEqual(db.committed, 1)
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "storage.cleanup_audio")


class AuthScopeAndActiveUserTests(unittest.TestCase):
    @staticmethod
    def _db_with_user(user):
        class Result:
            def scalar_one_or_none(self):
                return user

        class Db:
            async def execute(self, stmt):
                return Result()

        return Db()

    def test_audio_ticket_rejected_as_session_token(self):
        from fastapi import HTTPException
        from backend.api import auth, meeting

        ticket = meeting._issue_audio_ticket(7, "u1", ttl=3600)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                auth.get_current_user(x_user_info=ticket, db=self._db_with_user(_fake_user()))
            )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_session_token_has_scope_and_accepts_live_user(self):
        from backend.api import auth
        from backend.core.auth_token import verify

        user = _fake_user(loginid="u1", is_admin=True, is_active=True)
        token = auth._issue_token(user)
        payload = verify(token)
        self.assertEqual(payload.get("scope"), "session")

        current = asyncio.run(
            auth.get_current_user(x_user_info=token, db=self._db_with_user(user))
        )
        self.assertEqual(current["loginid"], "u1")
        self.assertTrue(current["is_admin"])

    def test_disabled_user_session_rejected_immediately(self):
        from fastapi import HTTPException
        from backend.api import auth

        token = auth._issue_token(_fake_user(loginid="u1", is_admin=False, is_active=True))
        disabled = _fake_user(loginid="u1", is_admin=False, is_active=False)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                auth.get_current_user(
                    x_user_info=token, db=self._db_with_user(disabled)
                )
            )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_missing_user_session_rejected(self):
        from fastapi import HTTPException
        from backend.api import auth

        token = auth._issue_token(_fake_user(loginid="ghost", is_admin=False, is_active=True))
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                auth.get_current_user(x_user_info=token, db=self._db_with_user(None))
            )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_demoted_admin_reflected_from_db(self):
        from backend.api import auth

        token = auth._issue_token(_fake_user(loginid="u1", is_admin=True, is_active=True))
        demoted = _fake_user(loginid="u1", is_admin=False, is_active=True)
        current = asyncio.run(
            auth.get_current_user(x_user_info=token, db=self._db_with_user(demoted))
        )
        self.assertFalse(current["is_admin"])

    def test_audit_actor_rejects_audio_scope(self):
        from starlette.requests import Request
        from backend.api import meeting
        from backend.middleware.audit_middleware import _try_get_actor

        ticket = meeting._issue_audio_ticket(7, "u1", ttl=3600)
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/meetings/7/minutes",
                "headers": [(b"x-user-info", ticket.encode())],
                "query_string": b"",
                "server": ("testserver", 80),
                "scheme": "http",
            }
        )
        self.assertIsNone(asyncio.run(_try_get_actor(request)))


class DeleteAudioGuardTests(unittest.TestCase):
    def test_delete_audio_rejected_while_transcribing(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(status=MeetingStatus.TRANSCRIBING)
        db = _RecordingDb([])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting.oss_service, "delete_file", new=AsyncMock()
        ) as delete_file, patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.delete_meeting_audio(
                        meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        delete_file.assert_not_awaited()
        self.assertEqual(m.oss_object_key, "meetings/audio.mp3")
        self.assertEqual(db.committed, 0)

    def test_delete_audio_rejected_with_active_transcribe_task(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(status=MeetingStatus.READY)
        db = _RecordingDb([_FakeResult([SimpleNamespace(id=11)])])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting.oss_service, "delete_file", new=AsyncMock()
        ) as delete_file, patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.delete_meeting_audio(
                        meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        delete_file.assert_not_awaited()
        self.assertEqual(m.oss_object_key, "meetings/audio.mp3")
        self.assertEqual(db.committed, 0)
        self.assertIn("task_queues", str(db.statements[0]))

    def test_delete_audio_commits_db_before_deleting_object(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        events = []

        class TrackingDb(_RecordingDb):
            async def commit(self):
                events.append("commit")
                await super().commit()

        async def fake_delete(key):
            events.append(f"delete:{key}")
            return True

        m = _fake_meeting(status=MeetingStatus.READY, file_size=100)
        db = TrackingDb([_FakeResult([])])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting.oss_service, "delete_file", new=AsyncMock(side_effect=fake_delete)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            asyncio.run(
                meeting.delete_meeting_audio(
                    meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                )
            )
        self.assertEqual(events, ["commit", "delete:meetings/audio.mp3"])
        self.assertIsNone(m.oss_object_key)
        self.assertEqual(m.file_size, 0)


class StorageCleanupOrderTests(unittest.TestCase):
    def test_cleanup_commits_before_deleting_objects(self):
        from backend.api import settings as settings_api

        events = []

        class TrackingDb(_RecordingDb):
            async def commit(self):
                events.append("commit")
                await super().commit()

        async def fake_delete(key):
            events.append(f"delete:{key}")
            return True

        m1 = _fake_meeting(id=1, file_size=1000, oss_object_key="meetings/a.mp3")
        m2 = _fake_meeting(id=2, file_size=2000, oss_object_key="meetings/b.mp3")
        db = TrackingDb([_FakeResult([m1, m2])])
        with patch.object(
            settings_api, "record_action", new=AsyncMock()
        ), patch.object(
            settings_api.oss_service,
            "delete_file",
            new=AsyncMock(side_effect=fake_delete),
        ):
            res = asyncio.run(
                settings_api.cleanup_audio(
                    body=settings_api.StorageCleanupRequest(
                        older_than_days=7, dry_run=False
                    ),
                    request=None,
                    db=db,
                    user_info={"loginid": "admin", "is_admin": True},
                )
            )
        self.assertEqual(res["deleted_count"], 2)
        self.assertEqual(events[0], "commit")
        self.assertEqual(events.count("commit"), 1)
        self.assertEqual(events.count("delete:meetings/a.mp3"), 1)
        self.assertEqual(events.count("delete:meetings/b.mp3"), 1)


class TaskCancellationGuardExtraTests(unittest.TestCase):
    def test_mark_retry_or_failed_ignores_cancelled_task(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=9,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.FAILED,
            attempts=1,
            max_attempts=3,
            progress=40,
            progress_text="已取消",
            error_message="用户已取消",
            locked_by=None,
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.UPLOADED,
            error_message=None,
            transcript_markdown=None,
        )
        state = {"task": task, "meeting": meeting}
        with patch.object(
            tq,
            "AsyncSessionLocal",
            lambda: WorkerCancellationGuardTests._fake_session(state),
        ), patch.object(tq, "record_action", new=AsyncMock()) as rec:
            asyncio.run(tq.mark_retry_or_failed(9, 7, "boom"))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.error_message, "用户已取消")
        self.assertEqual(task.progress_text, "已取消")
        self.assertEqual(meeting.status, MeetingStatus.UPLOADED)
        self.assertIsNone(meeting.error_message)
        rec.assert_not_awaited()

    def test_update_progress_ignores_cancelled_task(self):
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=9,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.FAILED,
            attempts=1,
            max_attempts=3,
            progress=40,
            progress_text="已取消",
            error_message="用户已取消",
            locked_by=None,
            locked_at=None,
            next_run_at=None,
        )
        state = {"task": task, "meeting": None}
        with patch.object(
            tq,
            "AsyncSessionLocal",
            lambda: WorkerCancellationGuardTests._fake_session(state),
        ):
            asyncio.run(tq.update_progress(9, 90, "ASR 转写中"))
        self.assertEqual(task.progress, 40)
        self.assertEqual(task.progress_text, "已取消")


class CancelTaskStateGuardTests(unittest.TestCase):
    def test_cancel_without_active_tasks_preserves_uploading(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(
            status=MeetingStatus.UPLOADING,
            oss_object_key=None,
            error_message="keep-me",
        )
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            res = asyncio.run(
                meeting.cancel_meeting_task(
                    meeting_id=7,
                    request=None,
                    db=CancelTaskTests._fake_db([]),
                    user_info={"loginid": "u1"},
                )
            )
        self.assertEqual(m.status, MeetingStatus.UPLOADING)
        self.assertEqual(m.error_message, "keep-me")
        self.assertEqual(res, {"cancelled_count": 0, "status": "uploading"})

    def test_cancel_with_tasks_and_missing_audio_key_stays_uploading(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _fake_meeting(status=MeetingStatus.TRANSCRIBING, oss_object_key=None)
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            res = asyncio.run(
                meeting.cancel_meeting_task(
                    meeting_id=7,
                    request=None,
                    db=CancelTaskTests._fake_db([CancelTaskTests._task()]),
                    user_info={"loginid": "u1"},
                )
            )
        self.assertEqual(m.status, MeetingStatus.UPLOADING)
        self.assertEqual(res["status"], "uploading")


class ConfigReasoningEffortTests(unittest.TestCase):
    @staticmethod
    def _session(row_value):
        class Result:
            def scalars(self):
                return self

            def all(self):
                return [SimpleNamespace(key="LLM_REASONING_EFFORT", value=row_value)]

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, stmt):
                return Result()

        return Session

    def test_empty_db_value_overrides_non_empty_env_default(self):
        import backend.services.config_service as cs

        with patch.object(cs, "AsyncSessionLocal", self._session("")), patch.object(
            cs.default_settings, "LLM_REASONING_EFFORT", "high"
        ):
            cfg = asyncio.run(cs.ConfigService.get_llm_config())
        self.assertEqual(cfg["reasoning_effort"], "")

    def test_missing_db_value_falls_back_to_env_default(self):
        import backend.services.config_service as cs

        with patch.object(cs, "AsyncSessionLocal", self._session(None)), patch.object(
            cs.default_settings, "LLM_REASONING_EFFORT", "medium"
        ):
            cfg = asyncio.run(cs.ConfigService.get_llm_config())
        self.assertEqual(cfg["reasoning_effort"], "medium")


class TestLlmConnectionAlignmentTests(unittest.TestCase):
    @staticmethod
    def _capture(**kwargs):
        from backend.services import meeting_service

        captured = {}

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "连接成功"}}]}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                captured["payload"] = json
                return FakeResp()

        with patch("httpx.AsyncClient", lambda *a, **k: FakeClient()):
            result = asyncio.run(
                meeting_service.test_llm_connection(
                    api_endpoint="http://127.0.0.1:6028/v1/chat/completions",
                    api_key="k",
                    model="Qwen3-32B",
                    **kwargs,
                )
            )
        return result, captured["payload"]

    def test_empty_reasoning_effort_sends_chat_template_kwargs(self):
        result, payload = self._capture(reasoning_effort="", enable_thinking=True)
        self.assertTrue(result["success"])
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(
            payload["chat_template_kwargs"],
            {"enable_thinking": True, "thinking": True},
        )

    def test_non_empty_reasoning_effort_omits_chat_template_kwargs(self):
        result, payload = self._capture(reasoning_effort="high", enable_thinking=True)
        self.assertTrue(result["success"])
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertNotIn("chat_template_kwargs", payload)


class AuditMiddlewareSkipExtraRoutesTests(unittest.TestCase):
    ROUTES = [
        ("PUT", "/api/v1/meetings/7/transcript"),
        ("PUT", "/api/v1/meetings/7/minutes"),
        ("DELETE", "/api/v1/meetings/7/audio"),
        ("POST", "/api/v1/meetings/7/task/cancel"),
        ("PUT", "/api/v1/admin/users/u1"),
        ("POST", "/api/v1/admin/storage/cleanup-audio"),
    ]

    def test_six_write_routes_skip_audit_middleware(self):
        import importlib
        from starlette.requests import Request
        from starlette.responses import JSONResponse

        am = importlib.import_module("backend.middleware.audit_middleware")

        async def call_next(_request):
            return JSONResponse({"success": True})

        for method, path in self.ROUTES:
            request = Request(
                {
                    "type": "http",
                    "method": method,
                    "path": path,
                    "headers": [],
                    "query_string": b"",
                    "server": ("testserver", 80),
                    "scheme": "http",
                }
            )
            with patch.object(am, "record_action", new=AsyncMock()) as rec:
                resp = asyncio.run(am.audit_middleware(request, call_next))
            self.assertEqual(resp.status_code, 200, f"{method} {path}")
            rec.assert_not_awaited()

    def test_unmatched_write_route_still_audited(self):
        import importlib
        from starlette.requests import Request
        from starlette.responses import JSONResponse
        from backend.api import auth

        am = importlib.import_module("backend.middleware.audit_middleware")
        token = auth._issue_token(_fake_user(loginid="u1", is_admin=False, is_active=True))

        async def call_next(_request):
            return JSONResponse({"success": True})

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/meetings/7/unknown-write",
                "headers": [(b"x-user-info", token.encode())],
                "query_string": b"",
                "server": ("testserver", 80),
                "scheme": "http",
            }
        )
        with patch.object(am, "record_action", new=AsyncMock()) as rec:
            resp = asyncio.run(am.audit_middleware(request, call_next))
        self.assertEqual(resp.status_code, 200)
        rec.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
