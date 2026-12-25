"""
健康检查 / 依赖探活 与 任务入队幂等 测试。

覆盖：
- /health 返回 boot_id / started_at / version 及 4 项依赖状态
- MinIO 异常 → minio.error、整体 degraded、HTTP 仍为 200
- ASR 不可达 / 返回 503 → asr.error、整体 degraded
- 单项探活超时（sleep 5s）→ 2.5s 截断、整体 3s 内返回
- /api/v1/admin/health 普通用户 403、管理员 200
- 任务入队幂等：已有活跃任务 409、并发 IntegrityError 转换、终态释放 active_lock_key 后可再次入队
"""
import asyncio
import os
import time
import unittest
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


class _Result:
    def __init__(self, rows=None, scalar_value=None):
        self.rows = list(rows or [])
        self._scalar = scalar_value

    def scalar_one_or_none(self):
        if self._scalar is not None:
            return self._scalar
        return self.rows[0] if self.rows else None

    def scalar(self):
        if self._scalar is not None:
            return self._scalar
        return self.rows[0] if self.rows else None

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _FakeSession:
    """可复用的轻量 Fake AsyncSession（独立 session + begin 事务）"""

    def __init__(self, state):
        self.state = state

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self

    async def get(self, model, ident, **kwargs):
        from backend.models.meeting import Meeting
        from backend.models.task_queue import TaskQueue

        if model is TaskQueue:
            return self.state.get("task")
        if model is Meeting:
            return self.state.get("meeting")
        return None

    async def execute(self, stmt):
        return self.state.get("result") or _Result([])

    async def commit(self):
        return None

    async def flush(self):
        return None

    async def rollback(self):
        self.state["rolled_back"] = True

    async def delete(self, obj):
        return None

    def add(self, obj):
        self.state.setdefault("added", []).append(obj)


class HealthReportTests(unittest.TestCase):
    @staticmethod
    def _ok_components():
        return {
            "mysql": {"status": "ok", "latency_ms": 1, "detail": "连接正常"},
            "minio": {
                "status": "ok", "bucket": "b", "bucket_exists": True,
                "latency_ms": 1, "detail": "连接正常",
            },
            "asr": {"status": "ok", "latency_ms": 1, "detail": "ASR 健康检查正常"},
            "llm": {"status": "ok", "latency_ms": 1, "detail": "TCP 连通正常"},
        }

    def test_health_endpoint_exposes_boot_and_all_dependencies(self):
        from fastapi.testclient import TestClient
        from backend import main
        from backend.core.config import settings
        from backend.services import health_service

        comp = self._ok_components()
        with patch.object(health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])), \
             patch.object(health_service, "_check_minio", new=AsyncMock(return_value=comp["minio"])), \
             patch.object(health_service, "_check_asr", new=AsyncMock(return_value=comp["asr"])), \
             patch.object(health_service, "_check_llm", new=AsyncMock(return_value=comp["llm"])):
            resp = TestClient(main.app).get("/health")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["degraded_components"], [])
        self.assertEqual(data["boot_id"], health_service.BOOT_ID)
        self.assertEqual(data["started_at"], health_service.STARTED_AT)
        self.assertEqual(data["version"], settings.APP_VERSION)
        for key in ("mysql", "minio", "asr", "llm"):
            self.assertEqual(data["components"][key]["status"], "ok")
            self.assertEqual(data[key]["status"], "ok")

    def test_minio_error_marks_degraded_but_http_still_200(self):
        from fastapi.testclient import TestClient
        from backend import main
        from backend.services import health_service

        comp = self._ok_components()
        with patch.object(
            health_service.oss_service.client, "bucket_exists",
            side_effect=RuntimeError("minio down"),
        ), patch.object(
            health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])
        ), patch.object(
            health_service, "_check_asr", new=AsyncMock(return_value=comp["asr"])
        ), patch.object(
            health_service, "_check_llm", new=AsyncMock(return_value=comp["llm"])
        ):
            resp = TestClient(main.app).get("/health")

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(data["degraded_components"], ["minio"])
        self.assertEqual(data["minio"]["status"], "error")
        self.assertEqual(data["components"]["minio"]["status"], "error")
        self.assertEqual(data["mysql"]["status"], "ok")
        self.assertEqual(data["asr"]["status"], "ok")
        self.assertEqual(data["llm"]["status"], "ok")

    def test_minio_missing_bucket_is_error(self):
        from backend.services import health_service

        comp = self._ok_components()
        with patch.object(
            health_service.oss_service.client, "bucket_exists", return_value=False
        ), patch.object(
            health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])
        ), patch.object(
            health_service, "_check_asr", new=AsyncMock(return_value=comp["asr"])
        ), patch.object(
            health_service, "_check_llm", new=AsyncMock(return_value=comp["llm"])
        ):
            report = asyncio.run(health_service.get_health_report())

        self.assertEqual(report["minio"]["status"], "error")
        self.assertFalse(report["minio"]["bucket_exists"])
        self.assertEqual(report["status"], "degraded")

    def test_asr_unreachable_marks_error_and_degraded(self):
        import httpx
        from backend.services import health_service
        from backend.services.config_service import config_service

        comp = self._ok_components()

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                raise httpx.ConnectError("connection refused")

        with patch.object(
            health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])
        ), patch.object(
            health_service, "_check_minio", new=AsyncMock(return_value=comp["minio"])
        ), patch.object(
            health_service, "_check_llm", new=AsyncMock(return_value=comp["llm"])
        ), patch.object(
            config_service, "get_asr_config",
            new=AsyncMock(return_value={"api_url": "http://192.0.2.10:6028"}),
        ), patch.object(
            health_service, "assert_safe_http_url_async", new=AsyncMock(return_value=None)
        ), patch.object(health_service.httpx, "AsyncClient", _FakeClient):
            report = asyncio.run(health_service.get_health_report())

        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["asr"]["status"], "error")
        self.assertIn("不可达", report["asr"]["detail"])
        self.assertEqual(report["degraded_components"], ["asr"])

    def test_asr_http_503_reports_simple_chinese_reason(self):
        from backend.services import health_service
        from backend.services.config_service import config_service

        comp = self._ok_components()

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                return SimpleNamespace(status_code=503)

        with patch.object(
            health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])
        ), patch.object(
            health_service, "_check_minio", new=AsyncMock(return_value=comp["minio"])
        ), patch.object(
            health_service, "_check_llm", new=AsyncMock(return_value=comp["llm"])
        ), patch.object(
            config_service, "get_asr_config",
            new=AsyncMock(return_value={"api_url": "http://192.0.2.10:6028"}),
        ), patch.object(
            health_service, "assert_safe_http_url_async", new=AsyncMock(return_value=None)
        ), patch.object(health_service.httpx, "AsyncClient", _FakeClient):
            report = asyncio.run(health_service.get_health_report())

        self.assertEqual(report["asr"]["status"], "error")
        self.assertEqual(report["asr"]["detail"], "ASR 健康检查返回 HTTP 503")

    def test_asr_health_probe_sends_bearer_token_when_configured(self):
        from backend.services import health_service
        from backend.services.config_service import config_service

        captured = {}

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                captured["url"] = url
                captured["headers"] = headers
                return SimpleNamespace(status_code=200)

        with patch.object(
            config_service, "get_asr_config",
            new=AsyncMock(return_value={
                "api_url": "http://192.0.2.10:6028", "api_key": "asr-secret",
            }),
        ), patch.object(
            health_service, "assert_safe_http_url_async", new=AsyncMock(return_value=None)
        ), patch.object(health_service.httpx, "AsyncClient", _FakeClient):
            report = asyncio.run(health_service._check_asr())

        self.assertEqual(report["status"], "ok")
        self.assertEqual(captured["url"], "http://192.0.2.10:6028/health")
        self.assertEqual(captured["headers"], {"Authorization": "Bearer asr-secret"})

    def test_asr_health_probe_omits_authorization_when_key_empty(self):
        from backend.services import health_service
        from backend.services.config_service import config_service

        captured = {}

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                captured["headers"] = headers
                return SimpleNamespace(status_code=200)

        with patch.object(
            config_service, "get_asr_config",
            new=AsyncMock(return_value={"api_url": "http://192.0.2.10:6028", "api_key": ""}),
        ), patch.object(
            health_service, "assert_safe_http_url_async", new=AsyncMock(return_value=None)
        ), patch.object(health_service.httpx, "AsyncClient", _FakeClient):
            report = asyncio.run(health_service._check_asr())

        self.assertEqual(report["status"], "ok")
        self.assertIsNone(captured["headers"])

    def test_unconfigured_asr_and_llm_do_not_degrade(self):
        from backend.services import health_service
        from backend.services.config_service import config_service

        comp = self._ok_components()
        with patch.object(
            health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])
        ), patch.object(
            health_service, "_check_minio", new=AsyncMock(return_value=comp["minio"])
        ), patch.object(
            config_service, "get_asr_config", new=AsyncMock(return_value={"api_url": ""})
        ), patch.object(
            config_service, "get_llm_config", new=AsyncMock(return_value={"api_endpoint": ""})
        ):
            report = asyncio.run(health_service.get_health_report())

        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["asr"]["status"], "unconfigured")
        self.assertEqual(report["llm"]["status"], "unconfigured")
        self.assertEqual(report["degraded_components"], [])

    def test_slow_dependency_times_out_within_three_seconds(self):
        from backend.services import health_service
        from backend.services.config_service import config_service

        comp = self._ok_components()

        async def _hang():
            await asyncio.sleep(5)
            return {"api_endpoint": "http://192.0.2.1:6028/v1"}

        started = time.monotonic()
        with patch.object(
            health_service, "_check_mysql", new=AsyncMock(return_value=comp["mysql"])
        ), patch.object(
            health_service, "_check_minio", new=AsyncMock(return_value=comp["minio"])
        ), patch.object(
            health_service, "_check_asr", new=AsyncMock(return_value=comp["asr"])
        ), patch.object(config_service, "get_llm_config", new=_hang):
            report = asyncio.run(health_service.get_health_report())
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 3.0)
        self.assertEqual(report["llm"]["status"], "error")
        self.assertIn("超时", report["llm"]["detail"])
        self.assertEqual(report["status"], "degraded")

    def test_admin_health_requires_admin(self):
        from fastapi.testclient import TestClient
        from backend import main
        from backend.api.auth import get_current_user
        from backend.services import health_service

        report = {"status": "ok", "degraded_components": [], "components": {}}
        client = TestClient(main.app)
        try:
            main.app.dependency_overrides[get_current_user] = lambda: {
                "loginid": "u1", "is_admin": False,
            }
            with patch.object(main, "record_error", new=AsyncMock(return_value="ERR-TEST")), \
                 patch.object(
                     health_service, "get_health_report",
                     new=AsyncMock(return_value=report),
                 ):
                resp = client.get("/api/v1/admin/health")
            self.assertEqual(resp.status_code, 403)

            main.app.dependency_overrides[get_current_user] = lambda: {
                "loginid": "admin", "is_admin": True,
            }
            with patch.object(
                health_service, "get_health_report", new=AsyncMock(return_value=report)
            ):
                resp_admin = client.get("/api/v1/admin/health")
            self.assertEqual(resp_admin.status_code, 200)
            self.assertEqual(resp_admin.json()["status"], "ok")
        finally:
            main.app.dependency_overrides.pop(get_current_user, None)


class IdempotencyEnqueueTests(unittest.TestCase):
    def test_enqueue_rejects_existing_active_task(self):
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        existing = SimpleNamespace(id=9, status=TaskStatus.RUNNING)
        state = {}

        class Db(_FakeSession):
            async def execute(self, stmt):
                return _Result([existing])

        db = Db(state)
        with self.assertRaises(tq.DuplicateActiveTaskError) as ctx:
            asyncio.run(
                tq.enqueue(db, type=TaskType.TRANSCRIBE, meeting_id=7, commit=False)
            )
        self.assertEqual(ctx.exception.task_type, TaskType.TRANSCRIBE)
        self.assertEqual(str(ctx.exception), "转写进行中，请勿重复提交")
        self.assertEqual(state.get("added", []), [])

        with self.assertRaises(tq.DuplicateActiveTaskError) as ctx2:
            asyncio.run(
                tq.enqueue(
                    db, type=TaskType.GENERATE_MINUTES, meeting_id=7, commit=False
                )
            )
        self.assertEqual(ctx2.exception.task_type, TaskType.GENERATE_MINUTES)
        self.assertEqual(str(ctx2.exception), "会议纪要生成进行中，请勿重复提交")

    def test_enqueue_writes_active_lock_key_and_converts_integrity_error(self):
        from sqlalchemy.exc import IntegrityError
        from backend.models.task_queue import TaskType
        from backend.services import task_queue_service as tq

        for commit in (True, False):
            state = {}

            class Db(_FakeSession):
                async def execute(self, stmt):
                    return _Result([])

                async def commit(self):
                    raise IntegrityError(
                        "INSERT INTO task_queues", {},
                        Exception("Duplicate entry '7:transcribe' for key 'uq_task_queues_active_lock'"),
                    )

                async def flush(self):
                    raise IntegrityError(
                        "INSERT INTO task_queues", {},
                        Exception("Duplicate entry '7:transcribe' for key 'uq_task_queues_active_lock'"),
                    )

            db = Db(state)
            with self.assertRaises(tq.DuplicateActiveTaskError) as ctx:
                asyncio.run(
                    tq.enqueue(
                        db, type=TaskType.TRANSCRIBE, meeting_id=7, commit=commit
                    )
                )
            self.assertEqual(ctx.exception.task_type, TaskType.TRANSCRIBE)
            self.assertEqual(str(ctx.exception), "转写进行中，请勿重复提交")
            self.assertTrue(state.get("rolled_back"))
            added = state.get("added", [])
            self.assertEqual(len(added), 1)
            self.assertEqual(added[0].active_lock_key, "7:transcribe")
            self.assertEqual(added[0].meeting_id, 7)

    def test_enqueue_success_sets_lock_key(self):
        from backend.models.task_queue import TaskType
        from backend.services import task_queue_service as tq

        state = {}

        class Db(_FakeSession):
            async def execute(self, stmt):
                return _Result([])

        db = Db(state)
        task = asyncio.run(
            tq.enqueue(db, type=TaskType.GENERATE_MINUTES, meeting_id=5, commit=False)
        )
        self.assertEqual(task.active_lock_key, "5:minutes")
        self.assertEqual(state["added"][0].active_lock_key, "5:minutes")

    def test_enqueue_converts_mysql_1213_deadlock_to_duplicate_error(self):
        from sqlalchemy.exc import OperationalError
        from backend.models.task_queue import TaskType
        from backend.services import task_queue_service as tq

        deadlock = OperationalError(
            "INSERT INTO task_queues () VALUES ()",
            {},
            Exception(
                1213,
                "Deadlock found when trying to get lock; try restarting transaction",
            ),
        )
        for commit in (True, False):
            state = {}

            class Db(_FakeSession):
                async def execute(self, stmt):
                    return _Result([])

                async def commit(self):
                    raise deadlock

                async def flush(self):
                    raise deadlock

            db = Db(state)
            with self.assertRaises(tq.DuplicateActiveTaskError) as ctx:
                asyncio.run(
                    tq.enqueue(
                        db, type=TaskType.TRANSCRIBE, meeting_id=7, commit=commit
                    )
                )
            self.assertEqual(ctx.exception.task_type, TaskType.TRANSCRIBE)
            self.assertEqual(str(ctx.exception), "转写进行中，请勿重复提交")
            self.assertTrue(state.get("rolled_back"))

    def test_enqueue_does_not_convert_non_deadlock_operational_error(self):
        from sqlalchemy.exc import OperationalError
        from backend.models.task_queue import TaskType
        from backend.services import task_queue_service as tq

        class Db(_FakeSession):
            async def execute(self, stmt):
                return _Result([])

            async def flush(self):
                raise OperationalError(
                    "INSERT INTO task_queues",
                    {},
                    Exception(1045, "Access denied for user"),
                )

        db = Db({})
        with self.assertRaises(OperationalError):
            asyncio.run(
                tq.enqueue(db, type=TaskType.TRANSCRIBE, meeting_id=7, commit=False)
            )


class EndpointDuplicateTaskTests(unittest.TestCase):
    @staticmethod
    def _meeting(**overrides):
        data = dict(
            id=7,
            file_name="meeting.mp3",
            status=None,
            transcript_markdown="转写内容",
            meeting_time=None,
            meeting_topic=None,
            meeting_agenda=None,
            meeting_address=None,
            speaker_names=[],
            speaker_titles=[],
            template_key=None,
            error_message=None,
            error_code=None,
            oss_object_key="meetings/a.mp3",
        )
        data.update(overrides)
        return SimpleNamespace(**data)

    @staticmethod
    def _db_with(result):
        class Db:
            def __init__(self):
                self.statements = []
                self.committed = 0

            async def execute(self, stmt):
                self.statements.append(stmt)
                return result

            async def commit(self):
                self.committed += 1

            async def rollback(self):
                pass

        return Db()

    def test_retranscribe_returns_409_when_active_task_exists(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.task_queue import TaskStatus
        from backend.models.meeting import MeetingStatus

        m = self._meeting(status=MeetingStatus.UPLOADED)
        db = self._db_with(_Result([SimpleNamespace(id=11, status=TaskStatus.RUNNING)]))
        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.retranscribe_meeting(
                        meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "转写进行中，请勿重复提交")
        self.assertEqual(db.committed, 0)

    def test_retranscribe_converts_concurrent_duplicate_to_409(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskType
        from backend.services.task_queue_service import DuplicateActiveTaskError

        m = self._meeting(status=MeetingStatus.UPLOADED)
        db = self._db_with(_Result([]))
        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()), \
             patch.object(
                 meeting.task_queue_service, "enqueue",
                 new=AsyncMock(side_effect=DuplicateActiveTaskError(TaskType.TRANSCRIBE)),
             ):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.retranscribe_meeting(
                        meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "转写进行中，请勿重复提交")

    def test_generate_minutes_returns_409_when_active_task_exists(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.task_queue import TaskStatus
        from backend.schemas.meeting import MeetingMinutesRequest

        m = self._meeting()
        db = self._db_with(_Result([SimpleNamespace(id=12, status=TaskStatus.PENDING)]))
        body = MeetingMinutesRequest(
            meeting_time="2026-12-25 10:00",
            meeting_topic="周会",
            template_key="标准会议纪要",
        )
        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.generate_meeting_minutes(
                        meeting_id=7, body=body, request=None, db=db,
                        user_info={"loginid": "u1"},
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "会议纪要生成进行中，请勿重复提交")
        self.assertEqual(db.committed, 0)

    def test_generate_minutes_converts_concurrent_duplicate_to_409(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.task_queue import TaskType
        from backend.schemas.meeting import MeetingMinutesRequest
        from backend.services.task_queue_service import DuplicateActiveTaskError

        m = self._meeting()
        db = self._db_with(_Result([]))
        body = MeetingMinutesRequest(
            meeting_time="2026-12-25 10:00",
            meeting_topic="周会",
            template_key="标准会议纪要",
        )
        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()), \
             patch.object(
                 meeting.task_queue_service, "enqueue",
                 new=AsyncMock(
                     side_effect=DuplicateActiveTaskError(TaskType.GENERATE_MINUTES)
                 ),
             ):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.generate_meeting_minutes(
                        meeting_id=7, body=body, request=None, db=db,
                        user_info={"loginid": "u1"},
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "会议纪要生成进行中，请勿重复提交")

    def test_retranscribe_converts_mysql_deadlock_on_commit_to_409(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import OperationalError
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = self._meeting(status=MeetingStatus.UPLOADED)

        class DeadlockDb:
            def __init__(self):
                self.rolled_back = 0
                self.execute_calls = 0

            async def execute(self, stmt):
                self.execute_calls += 1
                return _Result([])

            def add(self, obj):
                pass

            async def flush(self):
                pass

            async def commit(self):
                raise OperationalError(
                    "UPDATE meetings SET status=%s",
                    {},
                    Exception(
                        1213,
                        "Deadlock found when trying to get lock; try restarting transaction",
                    ),
                )

            async def rollback(self):
                self.rolled_back += 1

        db = DeadlockDb()
        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.retranscribe_meeting(
                        meeting_id=7, request=None, db=db, user_info={"loginid": "u1"}
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "转写进行中，请勿重复提交")
        self.assertGreaterEqual(db.rolled_back, 1)

    def test_generate_minutes_converts_mysql_deadlock_on_commit_to_409(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import OperationalError
        from backend.api import meeting
        from backend.schemas.meeting import MeetingMinutesRequest

        m = self._meeting()
        body = MeetingMinutesRequest(
            meeting_time="2026-12-25 10:00",
            meeting_topic="周会",
            template_key="标准会议纪要",
        )

        class DeadlockDb:
            def __init__(self):
                self.rolled_back = 0

            async def execute(self, stmt):
                return _Result([])

            def add(self, obj):
                pass

            async def flush(self):
                pass

            async def commit(self):
                raise OperationalError(
                    "UPDATE meetings SET meeting_topic=%s",
                    {},
                    Exception(
                        1213,
                        "Deadlock found when trying to get lock; try restarting transaction",
                    ),
                )

            async def rollback(self):
                self.rolled_back += 1

        db = DeadlockDb()
        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.generate_meeting_minutes(
                        meeting_id=7, body=body, request=None, db=db,
                        user_info={"loginid": "u1"},
                    )
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "会议纪要生成进行中，请勿重复提交")
        self.assertGreaterEqual(db.rolled_back, 1)


class ActiveLockReleaseTests(unittest.TestCase):
    @staticmethod
    def _task(**overrides):
        from backend.models.task_queue import TaskStatus, TaskType

        data = dict(
            id=21,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=1,
            max_attempts=3,
            progress=40,
            progress_text="处理中",
            error_message=None,
            error_code=None,
            locked_by="worker",
            locked_at=None,
            next_run_at=None,
            active_lock_key="7:transcribe",
        )
        data.update(overrides)
        return SimpleNamespace(**data)

    def _mark_success(self, task):
        from backend.services import task_queue_service as tq

        state = {"task": task, "meeting": None}
        with patch.object(tq, "AsyncSessionLocal", lambda: _FakeSession(state)):
            asyncio.run(tq.mark_success(task.id))
        return state

    def test_mark_success_releases_lock_and_allows_reenqueue(self):
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = self._task()
        self._mark_success(task)
        self.assertEqual(task.status, TaskStatus.SUCCESS)
        self.assertIsNone(task.active_lock_key)

        class StatefulDb(_FakeSession):
            def __init__(self, tasks):
                super().__init__({})
                self.tasks = tasks

            async def execute(self, stmt):
                active = [
                    t for t in self.tasks
                    if t.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY)
                ]
                return _Result(active[:1])

        db = StatefulDb([task])
        new_task = asyncio.run(
            tq.enqueue(db, type=TaskType.TRANSCRIBE, meeting_id=7, commit=False)
        )
        self.assertEqual(new_task.active_lock_key, "7:transcribe")

    def test_mark_retry_exhausted_releases_lock_but_intermediate_retry_keeps_it(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus
        from backend.services import task_queue_service as tq

        task = self._task(attempts=1, max_attempts=3)
        meeting = SimpleNamespace(
            id=7, status=MeetingStatus.TRANSCRIBING,
            error_message=None, error_code=None, transcript_markdown=None,
        )
        state = {"task": task, "meeting": meeting}
        with patch.object(tq, "AsyncSessionLocal", lambda: _FakeSession(state)), \
             patch.object(tq, "record_error", new=AsyncMock(return_value="ERR-1")), \
             patch.object(tq, "record_action", new=AsyncMock()):
            asyncio.run(tq.mark_retry_or_failed(task.id, 7, "boom"))
        self.assertEqual(task.status, TaskStatus.RETRY)
        self.assertEqual(task.active_lock_key, "7:transcribe")

        exhausted = self._task(attempts=3, max_attempts=3)
        meeting2 = SimpleNamespace(
            id=7, status=MeetingStatus.TRANSCRIBING,
            error_message=None, error_code=None, transcript_markdown=None,
        )
        state2 = {"task": exhausted, "meeting": meeting2}
        with patch.object(tq, "AsyncSessionLocal", lambda: _FakeSession(state2)), \
             patch.object(tq, "record_error", new=AsyncMock(return_value="ERR-2")), \
             patch.object(tq, "record_action", new=AsyncMock()):
            asyncio.run(tq.mark_retry_or_failed(exhausted.id, 7, "boom"))
        self.assertEqual(exhausted.status, TaskStatus.FAILED)
        self.assertIsNone(exhausted.active_lock_key)

    def test_mark_failed_by_id_releases_lock(self):
        from backend.models.task_queue import TaskStatus
        from backend.services import task_queue_service as tq

        task = self._task()
        state = {"task": task, "meeting": None}
        with patch.object(tq, "AsyncSessionLocal", lambda: _FakeSession(state)):
            asyncio.run(tq._mark_failed_by_id(task.id, "fatal"))
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIsNone(task.active_lock_key)

    def test_recover_running_tasks_exhausted_releases_lock(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus
        from backend.services import task_queue_service as tq

        task = self._task(attempts=3, max_attempts=3)
        task.type = tq.TaskType.TRANSCRIBE
        meeting = SimpleNamespace(
            id=7, status=MeetingStatus.TRANSCRIBING,
            error_message=None, error_code=None, transcript_markdown=None,
        )
        state = {"task": task, "meeting": meeting, "result": _Result([task])}
        with patch.object(tq, "AsyncSessionLocal", lambda: _FakeSession(state)), \
             patch.object(tq, "record_error", new=AsyncMock(return_value="ERR-3")):
            recovered = asyncio.run(tq.recover_running_tasks())

        self.assertEqual(recovered, 1)
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIsNone(task.active_lock_key)

    def test_cancel_meeting_task_releases_all_locks_and_allows_reenqueue(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        t1 = self._task(id=1)
        t2 = self._task(id=2, status=TaskStatus.PENDING, type=TaskType.GENERATE_MINUTES,
                        active_lock_key="7:minutes")
        m = SimpleNamespace(
            id=7, file_name="m.mp3", status=MeetingStatus.TRANSCRIBING,
            transcript_markdown="tr", meeting_minutes=None,
            oss_object_key="meetings/a.mp3", error_message=None, error_code=None,
        )

        class Db:
            async def execute(self, stmt):
                return _Result([t1, t2])

            async def commit(self):
                pass

        with patch.object(meeting, "load_visible_meeting", new=AsyncMock(return_value=m)), \
             patch.object(meeting, "record_action", new=AsyncMock()):
            res = asyncio.run(
                meeting.cancel_meeting_task(
                    meeting_id=7, request=None, db=Db(), user_info={"loginid": "u1"}
                )
            )
        self.assertEqual(res["cancelled_count"], 2)
        self.assertIsNone(t1.active_lock_key)
        self.assertIsNone(t2.active_lock_key)
        self.assertEqual(t1.status, TaskStatus.FAILED)
        self.assertEqual(t2.status, TaskStatus.FAILED)

        class StatefulDb(_FakeSession):
            def __init__(self, tasks):
                super().__init__({})
                self.tasks = tasks

            async def execute(self, stmt):
                active = [
                    t for t in self.tasks
                    if t.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY)
                ]
                return _Result(active[:1])

        new_task = asyncio.run(
            tq.enqueue(StatefulDb([t1, t2]), type=TaskType.TRANSCRIBE, meeting_id=7, commit=False)
        )
        self.assertEqual(new_task.active_lock_key, "7:transcribe")


class ActiveLockModelAndMigrationTests(unittest.TestCase):
    def test_task_queue_model_has_unique_active_lock_key(self):
        from backend.models.task_queue import TaskQueue

        col = TaskQueue.__table__.columns["active_lock_key"]
        self.assertTrue(col.nullable)
        self.assertTrue(col.unique)
        self.assertEqual(col.type.length, 64)

    def test_init_db_calls_active_lock_migration(self):
        import inspect
        from backend.core import database

        self.assertTrue(hasattr(database, "_upgrade_task_active_lock_key"))
        source = inspect.getsource(database.init_db)
        self.assertIn("_upgrade_task_active_lock_key", source)

    @staticmethod
    def _run_active_lock_migration(statistics_rows):
        from backend.core import database

        executed = []

        class Result:
            def __init__(self, rows):
                self.rows = rows

            def all(self):
                return self.rows

        class Conn:
            async def execute(self, stmt, params=None):
                sql = str(stmt)
                executed.append(sql)
                if "information_schema.COLUMNS" in sql:
                    return Result([("active_lock_key",)])
                if "information_schema.STATISTICS" in sql:
                    return Result(statistics_rows)
                return Result([])

        class Txn:
            async def __aenter__(self):
                return Conn()

            async def __aexit__(self, *args):
                return False

        class Engine:
            def begin(self):
                return Txn()

        with patch.object(database, "engine", Engine()):
            asyncio.run(database._upgrade_task_active_lock_key())
        return executed

    def test_active_lock_migration_skips_duplicate_unique_index_any_name(self):
        for existing_index_name in ("active_lock_key", "uq_task_queues_active_lock"):
            executed = self._run_active_lock_migration([(existing_index_name,)])
            unique_alters = [
                sql for sql in executed
                if "ADD UNIQUE INDEX" in sql
            ]
            self.assertEqual(unique_alters, [], existing_index_name)
            stat_sqls = [sql for sql in executed if "information_schema.STATISTICS" in sql]
            self.assertTrue(stat_sqls)
            self.assertIn("COLUMN_NAME", stat_sqls[0])
            self.assertIn("NON_UNIQUE = 0", stat_sqls[0])

    def test_active_lock_migration_adds_unique_index_when_absent(self):
        executed = self._run_active_lock_migration([])
        unique_alters = [sql for sql in executed if "ADD UNIQUE INDEX" in sql]
        self.assertEqual(len(unique_alters), 1)
        self.assertIn("uq_task_queues_active_lock", unique_alters[0])


class UploadFileCleanupTests(unittest.TestCase):
    @staticmethod
    def _meeting():
        from backend.models.meeting import MeetingStatus

        return SimpleNamespace(
            id=7,
            file_name="meeting.mp3",
            status=MeetingStatus.UPLOADING,
            oss_object_key=None,
            oss_bucket=None,
            file_size=0,
            file_md5=None,
            owner_loginid="u1",
            error_message=None,
            error_code=None,
        )

    class _UploadDb:
        def __init__(self, commit_exc=None):
            self.commit_exc = commit_exc
            self.commits = 0
            self.rolled_back = 0
            self.statements = []

        async def execute(self, stmt):
            self.statements.append(stmt)
            return _Result([])

        async def commit(self):
            self.commits += 1
            if self.commit_exc is not None:
                raise self.commit_exc

        async def rollback(self):
            self.rolled_back += 1

        async def get(self, model, ident, **kwargs):
            return None

    def _run_upload(self, db, enqueue_exc=None, delete_exc=None):
        import io
        from backend.api import meeting

        upload = SimpleNamespace(
            file=io.BytesIO(b"fake-audio-bytes"),
            filename="meeting.mp3",
            content_type="audio/mpeg",
        )
        delete_mock = AsyncMock(side_effect=delete_exc)
        upload_mock = AsyncMock()
        oss = SimpleNamespace(
            bucket="test-bucket",
            generate_object_key=lambda fn: "meetings/obj-key.mp3",
            upload_stream=upload_mock,
            delete_file=delete_mock,
        )
        enqueue_mock = AsyncMock(
            side_effect=enqueue_exc
            if enqueue_exc is not None
            else (lambda *a, **k: SimpleNamespace(id=1))
        )
        tq = SimpleNamespace(enqueue=enqueue_mock)
        m = self._meeting()
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting, "record_action", new=AsyncMock()
        ), patch.object(
            meeting, "oss_service", oss
        ), patch.object(
            meeting, "task_queue_service", tq
        ):
            try:
                asyncio.run(
                    meeting.upload_file(
                        meeting_id=7,
                        upload_file=upload,
                        request=None,
                        db=db,
                        user_info={"loginid": "u1"},
                    )
                )
                raised = None
            except Exception as exc:  # noqa: BLE001
                raised = exc
        return raised, upload_mock, delete_mock, enqueue_mock, m

    def test_upload_enqueue_duplicate_returns_409_and_cleans_object(self):
        from fastapi import HTTPException
        from backend.models.task_queue import TaskType
        from backend.services.task_queue_service import DuplicateActiveTaskError

        db = self._UploadDb()
        raised, upload_mock, delete_mock, _, _ = self._run_upload(
            db, enqueue_exc=DuplicateActiveTaskError(TaskType.TRANSCRIBE)
        )
        self.assertIsInstance(raised, HTTPException)
        self.assertEqual(raised.status_code, 409)
        upload_mock.assert_awaited_once()
        delete_mock.assert_awaited_once_with("meetings/obj-key.mp3")
        self.assertGreaterEqual(db.rolled_back, 1)

    def test_upload_commit_integrity_error_returns_409_and_cleans_object(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import IntegrityError

        err = IntegrityError(
            "INSERT INTO task_queues",
            {},
            Exception("Duplicate entry '7:transcribe' for key 'uq_task_queues_active_lock'"),
        )
        db = self._UploadDb(commit_exc=err)
        raised, _, delete_mock, _, _ = self._run_upload(db)
        self.assertIsInstance(raised, HTTPException)
        self.assertEqual(raised.status_code, 409)
        delete_mock.assert_awaited_once_with("meetings/obj-key.mp3")
        self.assertGreaterEqual(db.rolled_back, 1)

    def test_upload_commit_deadlock_returns_409_and_cleans_object(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import OperationalError

        deadlock = OperationalError(
            "UPDATE meetings SET status=%s",
            {},
            Exception(
                1213,
                "Deadlock found when trying to get lock; try restarting transaction",
            ),
        )
        db = self._UploadDb(commit_exc=deadlock)
        raised, _, delete_mock, _, _ = self._run_upload(db)
        self.assertIsInstance(raised, HTTPException)
        self.assertEqual(raised.status_code, 409)
        delete_mock.assert_awaited_once_with("meetings/obj-key.mp3")
        self.assertGreaterEqual(db.rolled_back, 1)

    def test_upload_unexpected_commit_failure_returns_500_and_cleans_object(self):
        from fastapi import HTTPException

        db = self._UploadDb(commit_exc=RuntimeError("db exploded"))
        raised, _, delete_mock, _, _ = self._run_upload(db)
        self.assertIsInstance(raised, HTTPException)
        self.assertEqual(raised.status_code, 500)
        delete_mock.assert_awaited_once_with("meetings/obj-key.mp3")

    def test_upload_cleanup_failure_is_tolerated(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import IntegrityError

        err = IntegrityError(
            "INSERT INTO task_queues",
            {},
            Exception("Duplicate entry '7:transcribe' for key 'uq_task_queues_active_lock'"),
        )
        db = self._UploadDb(commit_exc=err)
        raised, _, delete_mock, _, _ = self._run_upload(
            db, delete_exc=RuntimeError("minio cleanup failed")
        )
        delete_mock.assert_awaited_once_with("meetings/obj-key.mp3")
        self.assertIsInstance(raised, HTTPException)
        self.assertEqual(raised.status_code, 409)


class SettingsClearUrlTests(unittest.TestCase):
    def test_update_asr_allows_empty_string_and_skips_validation(self):
        from backend.api import settings as settings_api
        from backend.schemas.meeting import ASRConfigRequest

        upsert = AsyncMock()
        with patch.object(settings_api.config_service, "upsert_setting", new=upsert), \
             patch.object(
                 settings_api.config_service, "get_asr_config",
                 new=AsyncMock(return_value={"api_url": "", "api_key": ""}),
             ), \
             patch.object(settings_api.asr_service, "refresh_config", new=AsyncMock()), \
             patch.object(settings_api, "_assert_service_url", new=AsyncMock()) as assert_url:
            res = asyncio.run(
                settings_api.update_asr_config(ASRConfigRequest(api_url=""))
            )
        self.assertEqual(res.api_url, "")
        assert_url.assert_not_called()
        upsert.assert_awaited_once_with("ASR_API_URL", "")

    def test_update_asr_still_validates_non_empty_url(self):
        from fastapi import HTTPException
        from backend.api import settings as settings_api
        from backend.schemas.meeting import ASRConfigRequest

        upsert = AsyncMock()
        with patch.object(settings_api.config_service, "upsert_setting", new=upsert), \
             patch.object(
                 settings_api, "_assert_service_url",
                 new=AsyncMock(side_effect=HTTPException(400, detail="ASR API URL 不合法")),
             ) as assert_url:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    settings_api.update_asr_config(
                        ASRConfigRequest(api_url="http://169.254.169.254")
                    )
                )
        self.assertEqual(ctx.exception.status_code, 400)
        assert_url.assert_awaited_once_with("http://169.254.169.254", "ASR API URL")
        upsert.assert_not_called()

    def test_update_llm_allows_empty_endpoint_and_skips_validation(self):
        from backend.api import settings as settings_api
        from backend.schemas.meeting import LLMConfigRequest

        upsert = AsyncMock()
        with patch.object(settings_api.config_service, "upsert_setting", new=upsert), \
             patch.object(
                 settings_api.config_service, "get_llm_config",
                 new=AsyncMock(return_value={
                     "api_key": "", "model": "Qwen3-32B", "api_endpoint": "",
                     "temperature": 0.1, "max_tokens": 16384,
                     "enable_thinking": False, "reasoning_effort": "",
                 }),
             ), \
             patch.object(settings_api.llm_service, "refresh_config", new=AsyncMock()), \
             patch.object(settings_api.asr_service, "refresh_config", new=AsyncMock()), \
             patch.object(settings_api, "_assert_service_url", new=AsyncMock()) as assert_url:
            res = asyncio.run(
                settings_api.update_llm_config(LLMConfigRequest(api_endpoint=""))
            )
        self.assertEqual(res.api_endpoint, "")
        assert_url.assert_not_called()
        upsert.assert_awaited_once_with("LLM_API_ENDPOINT", "", is_secret=False)

    def test_update_llm_still_validates_non_empty_endpoint(self):
        from fastapi import HTTPException
        from backend.api import settings as settings_api
        from backend.schemas.meeting import LLMConfigRequest

        upsert = AsyncMock()
        with patch.object(settings_api.config_service, "upsert_setting", new=upsert), \
             patch.object(
                 settings_api, "_assert_service_url",
                 new=AsyncMock(side_effect=HTTPException(400, detail="LLM API URL 不合法")),
             ) as assert_url:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    settings_api.update_llm_config(
                        LLMConfigRequest(api_endpoint="http://169.254.169.254/v1")
                    )
                )
        self.assertEqual(ctx.exception.status_code, 400)
        assert_url.assert_awaited_once_with("http://169.254.169.254/v1", "LLM API URL")
        upsert.assert_not_called()


if __name__ == "__main__":
    unittest.main()
