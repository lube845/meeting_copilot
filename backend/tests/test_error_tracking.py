"""
错误追踪编号（Error Tracking ID）Phase 1 测试。

覆盖：
- 编号格式与随机唯一性
- 错误人话化与脱敏
- error_logs 写库失败容错、敏感字段脱敏
- 同步 HTTP 4xx / 422 / 500 错误编号响应与 X-Error-Code
- 异步任务重试中间失败 / 最终耗尽失败
- 管理员错误日志查询接口与权限
- 过期日志清理
"""
import asyncio
import os
import re
import time
import unittest
from datetime import datetime, timedelta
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
    """兼容常见 SQLAlchemy 结果接口的轻量返回值"""

    def __init__(self, rows=None, scalar_value=None, rowcount=0):
        self.rows = list(rows or [])
        self._scalar = scalar_value
        self.rowcount = rowcount

    def scalar(self):
        return self._scalar if self._scalar is not None else (self.rows[0] if self.rows else None)

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None

    def scalars(self):
        return self

    def all(self):
        return self.rows

    def one(self):
        return self.rows[0]


class _CaptureSession:
    """记录 add/execute/commit 的 Fake AsyncSession"""

    def __init__(self, commit_exc=None, execute_result=None):
        self.added = []
        self.statements = []
        self.commits = 0
        self.commit_exc = commit_exc
        self.execute_result = execute_result or _Result()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def add(self, obj):
        self.added.append(obj)

    async def execute(self, stmt):
        self.statements.append(stmt)
        return self.execute_result

    async def commit(self):
        if self.commit_exc is not None:
            raise self.commit_exc
        self.commits += 1


class _NoopTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _OuterTrackingSession:
    """记录外层 Session 上下文是否已退出，用于验证 record_error 不在事务内调用"""

    def __init__(self, state):
        self.state = state
        self.active = False

    async def __aenter__(self):
        self.active = True
        return self

    async def __aexit__(self, *args):
        self.active = False
        return False

    def begin(self):
        return _NoopTxn()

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


class ErrorCodeAndHumanizeTests(unittest.TestCase):
    def test_generate_error_code_format_and_uniqueness(self):
        from backend.services.error_service import generate_error_code

        codes = [generate_error_code() for _ in range(200)]
        pattern = re.compile(r"^ERR-\d{8}-[A-Z0-9]{6}$")
        for code in codes:
            self.assertRegex(code, pattern)
        self.assertEqual(len(set(codes)), len(codes))

    def test_humanize_error_maps_common_errors_without_leaking(self):
        from backend.services.error_service import humanize_error

        raw_timeout = (
            "httpx.ReadTimeout: timed out while requesting "
            "http://192.168.10.20:6028/asr Traceback (most recent call last)"
        )
        self.assertEqual(
            humanize_error(raw_timeout, source="task.transcribe"),
            "转写服务超时",
        )
        self.assertEqual(
            humanize_error(raw_timeout, source="task.minutes"),
            "大模型生成超时",
        )
        self.assertEqual(
            humanize_error(raw_timeout, source="POST /api/v1/meetings/1/upload"),
            "请求超时，请稍后重试",
        )

        raw_conn = (
            "httpx.ConnectError: Connection refused to http://10.0.0.8:9000 "
            "name or service not known"
        )
        self.assertEqual(
            humanize_error(raw_conn, source="task.transcribe"),
            "转写服务暂时不可达",
        )
        self.assertEqual(
            humanize_error(raw_conn, source="task.minutes"),
            "大模型服务暂时不可达",
        )

        raw_sql = (
            "sqlalchemy.exc.OperationalError: (pymysql.err.OperationalError) "
            "(2003, \"Can't connect\") SELECT * FROM users WHERE password='x' "
            "at 172.16.0.9:3306"
        )
        self.assertEqual(
            humanize_error(raw_sql, source="POST /api/v1/meetings/5/upload"),
            "系统数据处理异常",
        )

        raw_unknown = (
            "Traceback (most recent call last):\n"
            "  File \"/app/x.py\", line 1, in <module>\n"
            "RuntimeError: SELECT secret FROM t -- http://10.1.2.3:8080"
        )
        friendly = humanize_error(raw_unknown, source="unknown")
        self.assertEqual(friendly, "系统处理异常，请稍后重试")
        for leaked in ("Traceback", "SELECT", "10.1.2.3", "8080", "http://", "secret"):
            self.assertNotIn(leaked, friendly)

    def test_humanize_uses_exception_type_when_message_empty(self):
        from backend.services.error_service import humanize_error

        self.assertEqual(
            humanize_error("", source="task.minutes", exc=TimeoutError("boom")),
            "大模型生成超时",
        )


class RecordErrorTests(unittest.TestCase):
    def test_record_error_sanitizes_sensitive_request_summary(self):
        from backend.services import error_service

        session = _CaptureSession()
        with patch.object(error_service, "AsyncSessionLocal", lambda: session):
            code = asyncio.run(
                error_service.record_error(
                    source="POST /api/v1/meetings/5/upload",
                    category="http",
                    actor_loginid="u1",
                    status_code=500,
                    meeting_id=5,
                    task_id=9,
                    exception_type="RuntimeError",
                    exception_message="boom",
                    user_message="系统处理异常，请稍后重试",
                    stack_trace="Traceback...",
                    request_summary={
                        "password": "p@ssw0rd",
                        "api_key": "sk-secret",
                        "token": "tok-123",
                        "ticket": "hmac-ticket-secret",
                        "secret": "s3cr3t",
                        "authorization": "Bearer abc",
                        "normal": "keep-me",
                        "nested": {"password": "inner", "ticket": "nested-ticket", "name": "n"},
                        "items": [{"token": "t1"}],
                    },
                )
            )

        self.assertRegex(code, r"^ERR-\d{8}-[A-Z0-9]{6}$")
        self.assertEqual(len(session.added), 1)
        row = session.added[0]
        self.assertEqual(row.error_code, code)
        self.assertEqual(row.source, "POST /api/v1/meetings/5/upload")
        self.assertEqual(row.category, "http")
        self.assertTrue(row.is_final)
        summary = row.request_summary
        self.assertEqual(summary["normal"], "keep-me")
        self.assertEqual(summary["nested"]["name"], "n")
        self.assertEqual(summary["ticket"], "***")
        self.assertEqual(summary["nested"]["ticket"], "***")
        for value in (
            summary["password"],
            summary["api_key"],
            summary["token"],
            summary["ticket"],
            summary["secret"],
            summary["authorization"],
            summary["nested"]["password"],
            summary["nested"]["ticket"],
            summary["items"][0]["token"],
        ):
            self.assertIn(value, ("***",))
            self.assertNotIn(value, ("p@ssw0rd", "sk-secret", "tok-123", "hmac-ticket-secret", "s3cr3t", "Bearer abc", "inner", "nested-ticket", "t1"))
        serialized = str(summary)
        for leaked in ("p@ssw0rd", "sk-secret", "tok-123", "hmac-ticket-secret", "s3cr3t", "Bearer abc", "inner", "nested-ticket", "t1"):
            self.assertNotIn(leaked, serialized)
        self.assertEqual(session.commits, 1)

    def test_record_error_truncates_exception_message_to_16000(self):
        from backend.services import error_service

        session = _CaptureSession()
        long_message = "x" * 20000
        with patch.object(error_service, "AsyncSessionLocal", lambda: session):
            asyncio.run(
                error_service.record_error(
                    source="POST /api/v1/meetings/5/upload",
                    category="http",
                    exception_type="RuntimeError",
                    exception_message=long_message,
                )
            )

        row = session.added[0]
        self.assertEqual(len(row.exception_message), 16000)
        self.assertEqual(row.exception_message, "x" * 16000)

    def test_record_error_returns_code_when_database_write_fails(self):
        from backend.services import error_service

        session = _CaptureSession(commit_exc=RuntimeError("db down"))
        with patch.object(error_service, "AsyncSessionLocal", lambda: session):
            code = asyncio.run(
                error_service.record_error(
                    source="task.transcribe",
                    category="task",
                    meeting_id=7,
                    task_id=11,
                    user_message="转写服务超时",
                    is_final=False,
                )
            )
        self.assertRegex(code, r"^ERR-\d{8}-[A-Z0-9]{6}$")

        def broken_factory():
            raise RuntimeError("cannot connect")

        with patch.object(error_service, "AsyncSessionLocal", broken_factory):
            code2 = asyncio.run(
                error_service.record_error(
                    source="task.minutes", category="task"
                )
            )
        self.assertRegex(code2, r"^ERR-\d{8}-[A-Z0-9]{6}$")

    def test_record_error_accepts_custom_code(self):
        from backend.services import error_service

        session = _CaptureSession()
        with patch.object(error_service, "AsyncSessionLocal", lambda: session):
            code = asyncio.run(
                error_service.record_error(
                    source="s", category="http", error_code="ERR-20260101-ABC123"
                )
            )
        self.assertEqual(code, "ERR-20260101-ABC123")
        self.assertEqual(session.added[0].error_code, code)


class CleanupExpiredLogsTests(unittest.TestCase):
    def test_cleanup_expired_error_logs_deletes_older_than_retention(self):
        from backend.services import error_service

        fixed_now = datetime(2026, 12, 25, 12, 0, 0)
        session = _CaptureSession(execute_result=_Result(rowcount=4))
        with patch.object(error_service, "AsyncSessionLocal", lambda: session), patch.object(
            error_service, "get_current_time", return_value=fixed_now
        ):
            deleted = asyncio.run(error_service.cleanup_expired_error_logs(90))

        self.assertEqual(deleted, 4)
        self.assertEqual(len(session.statements), 1)
        sql = str(session.statements[0])
        self.assertIn("DELETE FROM error_logs", sql)
        self.assertIn("created_at <", sql)
        params = session.statements[0].compile().params
        self.assertIn(fixed_now - timedelta(days=90), params.values())
        self.assertEqual(session.commits, 1)


class SyncHttpErrorTests(unittest.TestCase):
    @staticmethod
    def _make_app():
        from fastapi import FastAPI, HTTPException
        from fastapi.exceptions import RequestValidationError
        from pydantic import BaseModel
        from starlette.exceptions import HTTPException as StarletteHTTPException
        from backend import main

        app = FastAPI()
        app.add_exception_handler(StarletteHTTPException, main.http_exception_handler)
        app.add_exception_handler(RequestValidationError, main.validation_exception_handler)
        app.add_exception_handler(Exception, main.global_exception_handler)

        @app.get("/api/v1/meetings/{meeting_id}/missing")
        async def missing(meeting_id: int):
            raise HTTPException(status_code=404, detail="会议不存在")

        @app.get("/api/v1/meetings/{meeting_id}/http500")
        async def http500(meeting_id: int):
            raise HTTPException(
                status_code=500,
                detail="SELECT * FROM users at 10.0.0.5 http://internal:8080 Traceback",
            )

        class Body(BaseModel):
            count: int

        @app.post("/api/v1/meetings/{meeting_id}/validate")
        async def validate(meeting_id: int, body: Body):
            return {"ok": body.count}

        @app.get("/api/v1/meetings/{meeting_id}/crash")
        async def crash(meeting_id: int):
            raise RuntimeError(
                "SELECT * FROM meetings WHERE secret='x' at 192.168.1.9:3306 "
                "http://internal:9000 Traceback"
            )

        return app

    @staticmethod
    def _client(app):
        from fastapi.testclient import TestClient

        return TestClient(app, raise_server_exceptions=False)

    def test_http_4xx_returns_detail_error_code_and_tracks_actor_and_meeting(self):
        from backend import main
        from backend.core.auth_token import sign

        app = self._make_app()
        token = sign(
            {
                "loginid": "u1",
                "is_admin": False,
                "scope": "session",
                "exp": time.time() + 3600,
            }
        )
        code = "ERR-20261225-ABC123"
        with patch.object(main, "record_error", new=AsyncMock(return_value=code)) as rec:
            resp = self._client(app).get(
                "/api/v1/meetings/5/missing?token=secret-token&x=1",
                headers={"X-User-Info": token},
            )

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()["detail"], "会议不存在")
        self.assertEqual(resp.json()["error_code"], code)
        self.assertEqual(resp.headers["X-Error-Code"], code)
        rec.assert_awaited_once()
        kwargs = rec.await_args.kwargs
        self.assertEqual(kwargs["category"], "http")
        self.assertEqual(kwargs["status_code"], 404)
        self.assertEqual(kwargs["source"], "GET /api/v1/meetings/5/missing")
        self.assertEqual(kwargs["actor_loginid"], "u1")
        self.assertEqual(kwargs["meeting_id"], 5)
        self.assertNotIn("secret-token", str(kwargs["request_summary"]))

    def test_http_500_returns_humanized_detail_without_leaking(self):
        from backend import main

        app = self._make_app()
        code = "ERR-20261225-DEF456"
        with patch.object(main, "record_error", new=AsyncMock(return_value=code)) as rec:
            resp = self._client(app).get("/api/v1/meetings/5/http500")

        self.assertEqual(resp.status_code, 500)
        body = resp.json()
        self.assertEqual(body["detail"], "系统处理异常，请稍后重试")
        self.assertEqual(body["error_code"], code)
        self.assertEqual(resp.headers["X-Error-Code"], code)
        for leaked in ("SELECT", "10.0.0.5", "internal:8080", "Traceback"):
            self.assertNotIn(leaked, resp.text)
        kwargs = rec.await_args.kwargs
        self.assertEqual(kwargs["status_code"], 500)
        self.assertEqual(kwargs["user_message"], "系统处理异常，请稍后重试")

    def test_validation_422_returns_error_code_and_header(self):
        from backend import main

        app = self._make_app()
        code = "ERR-20261225-VAL999"
        with patch.object(main, "record_error", new=AsyncMock(return_value=code)) as rec:
            resp = self._client(app).post(
                "/api/v1/meetings/5/validate", json={"count": "not-a-number"}
            )

        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertIn("detail", body)
        self.assertEqual(body["error_code"], code)
        self.assertEqual(resp.headers["X-Error-Code"], code)
        kwargs = rec.await_args.kwargs
        self.assertEqual(kwargs["status_code"], 422)
        self.assertEqual(kwargs["category"], "http")
        self.assertEqual(kwargs["meeting_id"], 5)

    def test_unhandled_500_returns_generic_body_and_logs_stack(self):
        from backend import main

        app = self._make_app()
        code = "ERR-20261225-GEN777"
        with patch.object(main, "record_error", new=AsyncMock(return_value=code)) as rec:
            resp = self._client(app).get("/api/v1/meetings/5/crash")

        self.assertEqual(resp.status_code, 500)
        body = resp.json()
        self.assertEqual(
            body,
            {
                "detail": "服务器内部错误",
                "message": "服务器内部错误",
                "error_code": code,
            },
        )
        self.assertEqual(resp.headers["X-Error-Code"], code)
        for leaked in (
            "SELECT",
            "secret",
            "192.168.1.9",
            "3306",
            "http://",
            "Traceback",
            "RuntimeError",
        ):
            self.assertNotIn(leaked, resp.text)
        kwargs = rec.await_args.kwargs
        self.assertEqual(kwargs["category"], "http")
        self.assertEqual(kwargs["status_code"], 500)
        self.assertEqual(kwargs["exception_type"], "RuntimeError")
        self.assertIn("RuntimeError", kwargs["exception_message"])
        self.assertIn("Traceback", kwargs["stack_trace"])
        self.assertIn("RuntimeError", kwargs["stack_trace"])
        self.assertEqual(kwargs["user_message"], "服务器内部错误")
        self.assertEqual(kwargs["source"], "GET /api/v1/meetings/5/crash")
        self.assertEqual(kwargs["meeting_id"], 5)

    def test_main_app_registers_all_global_handlers(self):
        from fastapi.exceptions import RequestValidationError
        from starlette.exceptions import HTTPException as StarletteHTTPException
        from backend import main

        self.assertIn(StarletteHTTPException, main.app.exception_handlers)
        self.assertIn(RequestValidationError, main.app.exception_handlers)
        self.assertIn(Exception, main.app.exception_handlers)

    def test_main_app_cors_exposes_error_code_and_content_disposition(self):
        from fastapi.testclient import TestClient
        from backend import main
        from backend.core.config import settings

        origin = settings.cors_origins_list[0]
        resp = TestClient(main.app).get("/", headers={"Origin": origin})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("access-control-allow-origin"), origin)
        expose = resp.headers.get("access-control-expose-headers", "")
        self.assertIn("X-Error-Code", expose)
        self.assertIn("Content-Disposition", expose)

    def test_global_500_preserves_cors_headers_for_allowed_origin(self):
        from fastapi import FastAPI
        from fastapi.middleware.cors import CORSMiddleware
        from backend import main
        from backend.core.config import settings

        app = FastAPI()
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins_list,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Error-Code", "Content-Disposition"],
        )

        @app.get("/boom")
        async def boom():
            raise RuntimeError("boom")

        app.add_exception_handler(Exception, main.global_exception_handler)
        origin = settings.cors_origins_list[0]
        code = "ERR-20261225-CORS01"
        with patch.object(main, "record_error", new=AsyncMock(return_value=code)):
            resp = self._client(app).get("/boom", headers={"Origin": origin})

        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.headers["access-control-allow-origin"], origin)
        self.assertEqual(resp.headers["access-control-allow-credentials"], "true")
        expose = resp.headers["access-control-expose-headers"]
        self.assertIn("X-Error-Code", expose)
        self.assertIn("Content-Disposition", expose)
        self.assertEqual(resp.headers["X-Error-Code"], code)

    def test_global_500_does_not_echo_disallowed_origin(self):
        from fastapi import FastAPI
        from fastapi.middleware.cors import CORSMiddleware
        from backend import main
        from backend.core.config import settings

        app = FastAPI()
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins_list,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Error-Code", "Content-Disposition"],
        )

        @app.get("/boom")
        async def boom():
            raise RuntimeError("boom")

        app.add_exception_handler(Exception, main.global_exception_handler)
        with patch.object(main, "record_error", new=AsyncMock(return_value="ERR-20261225-CORS02")):
            resp = self._client(app).get(
                "/boom", headers={"Origin": "https://evil.example"}
            )

        self.assertEqual(resp.status_code, 500)
        self.assertNotIn("access-control-allow-origin", resp.headers)
        self.assertNotIn("access-control-expose-headers", resp.headers)


class AsyncTaskErrorTests(unittest.TestCase):
    @staticmethod
    def _fake_session(task, meeting):
        class FakeTxn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self):
                self.active = False

            async def __aenter__(self):
                self.active = True
                return self

            async def __aexit__(self, *args):
                self.active = False
                return False

            def begin(self):
                return FakeTxn()

            async def commit(self):
                return None

            async def flush(self):
                return None

            async def delete(self, obj):
                return None

            def add(self, obj):
                return None

            async def get(self, model, ident, **kwargs):
                from backend.models.task_queue import TaskQueue
                from backend.models.meeting import Meeting

                if model is TaskQueue:
                    return task
                if model is Meeting:
                    return meeting
                return None

        return FakeSession()

    def test_mark_retry_intermediate_records_non_final_error_hidden_from_user(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=11,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=1,
            max_attempts=3,
            progress=40,
            progress_text="ASR",
            error_message=None,
            error_code="ERR-OLD",
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.TRANSCRIBING,
            error_message=None,
            error_code=None,
            transcript_markdown=None,
        )
        session = self._fake_session(task, meeting)
        code = "ERR-20261225-RET001"
        observed_active = []

        async def _record_error(**kwargs):
            observed_active.append(session.active)
            return kwargs.get("error_code")

        with patch.object(tq, "AsyncSessionLocal", lambda: session), patch.object(
            tq, "generate_error_code", return_value=code
        ), patch.object(
            tq, "record_error", new=AsyncMock(side_effect=_record_error)
        ) as rec, patch.object(tq, "record_action", new=AsyncMock()) as rec_audit:
            asyncio.run(
                tq.mark_retry_or_failed(
                    11,
                    7,
                    "httpx.ReadTimeout: timed out http://10.0.0.2:6028",
                    exc=TimeoutError("timed out"),
                    stack_trace="Traceback: TimeoutError",
                )
            )

        self.assertEqual(task.status, TaskStatus.RETRY)
        self.assertIsNone(task.error_code)
        self.assertEqual(task.error_message, "转写服务超时")
        self.assertEqual(meeting.status, MeetingStatus.TRANSCRIBING)
        self.assertIsNone(meeting.error_code)
        rec.assert_awaited_once()
        self.assertEqual(observed_active, [False])
        kwargs = rec.await_args.kwargs
        self.assertEqual(kwargs["category"], "task")
        self.assertEqual(kwargs["source"], "task.transcribe")
        self.assertEqual(kwargs["error_code"], code)
        self.assertIs(kwargs["is_final"], False)
        self.assertEqual(kwargs["meeting_id"], 7)
        self.assertEqual(kwargs["task_id"], 11)
        self.assertEqual(kwargs["user_message"], "转写服务超时")
        self.assertEqual(kwargs["exception_type"], "TimeoutError")
        self.assertIn("Traceback", kwargs["stack_trace"])
        rec_audit.assert_not_awaited()

    def test_mark_retry_exhausted_records_final_error_and_writes_task_meeting(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=12,
            meeting_id=7,
            type=TaskType.GENERATE_MINUTES,
            status=TaskStatus.RUNNING,
            attempts=3,
            max_attempts=3,
            progress=80,
            progress_text="LLM",
            error_message=None,
            error_code=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.TRANSCRIBED,
            error_message=None,
            error_code=None,
            transcript_markdown="# 转写",
        )
        code = "ERR-20261225-FIN001"
        session = self._fake_session(task, meeting)
        observed_active = []

        async def _record_error(**kwargs):
            observed_active.append(session.active)
            return kwargs.get("error_code")

        with patch.object(tq, "AsyncSessionLocal", lambda: session), patch.object(
            tq, "generate_error_code", return_value=code
        ), patch.object(
            tq, "record_error", new=AsyncMock(side_effect=_record_error)
        ) as rec, patch.object(tq, "record_action", new=AsyncMock()) as rec_audit:
            asyncio.run(
                tq.mark_retry_or_failed(
                    12,
                    7,
                    "httpx.ConnectError: Connection refused http://10.0.0.3:6028",
                    exc=ConnectionError("Connection refused"),
                    stack_trace="Traceback: ConnectError",
                )
            )

        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.error_code, code)
        self.assertEqual(task.error_message, "大模型服务暂时不可达")
        # 已转写会议保留原状态，但错误记录仍最终落库
        self.assertEqual(meeting.status, MeetingStatus.TRANSCRIBED)
        rec.assert_awaited_once()
        self.assertEqual(observed_active, [False])
        kwargs = rec.await_args.kwargs
        self.assertEqual(kwargs["source"], "task.minutes")
        self.assertEqual(kwargs["error_code"], code)
        self.assertIs(kwargs["is_final"], True)
        self.assertEqual(kwargs["user_message"], "大模型服务暂时不可达")
        rec_audit.assert_awaited_once()
        self.assertEqual(rec_audit.await_args.kwargs["action"], "meeting.minutes_fail")

    def test_mark_retry_exhausted_transcribe_sets_meeting_error_code(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=13,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=3,
            max_attempts=3,
            progress=50,
            progress_text="ASR",
            error_message=None,
            error_code=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.TRANSCRIBING,
            error_message=None,
            error_code=None,
            transcript_markdown=None,
        )
        code = "ERR-20261225-FIN002"
        session = self._fake_session(task, meeting)
        observed_active = []

        async def _record_error(**kwargs):
            observed_active.append(session.active)
            return kwargs.get("error_code")

        with patch.object(tq, "AsyncSessionLocal", lambda: session), patch.object(
            tq, "generate_error_code", return_value=code
        ), patch.object(
            tq, "record_error", new=AsyncMock(side_effect=_record_error)
        ) as rec, patch.object(tq, "record_action", new=AsyncMock()):
            asyncio.run(tq.mark_retry_or_failed(13, 7, "sqlalchemy OperationalError SELECT * FROM x"))

        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.error_code, code)
        self.assertEqual(task.error_message, "系统数据处理异常")
        self.assertEqual(meeting.status, MeetingStatus.FAILED)
        self.assertEqual(meeting.error_code, code)
        self.assertEqual(meeting.error_message, "系统数据处理异常")
        self.assertEqual(observed_active, [False])
        self.assertEqual(rec.await_args.kwargs["error_code"], code)

    def test_mark_retry_cancelled_task_skips_error_log(self):
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=14,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.FAILED,
            attempts=1,
            max_attempts=3,
            progress=0,
            progress_text="已取消",
            error_message="用户已取消",
            error_code=None,
            locked_by=None,
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7, status=None, error_message=None, error_code=None, transcript_markdown=None
        )
        session = self._fake_session(task, meeting)
        with patch.object(tq, "AsyncSessionLocal", lambda: session), patch.object(
            tq, "record_error", new=AsyncMock()
        ) as rec, patch.object(tq, "record_action", new=AsyncMock()):
            asyncio.run(tq.mark_retry_or_failed(14, 7, "boom"))
        rec.assert_not_awaited()

    def test_run_transcribe_passes_exception_and_traceback_to_mark_retry(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=15,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=1,
            max_attempts=3,
            progress=0,
            progress_text="",
            error_message=None,
            error_code=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.UPLOADED,
            error_message=None,
            error_code=None,
            oss_object_key="meetings/a.mp3",
            file_name="a.mp3",
            speaker_cnt=0,
            transcript_markdown=None,
            segments=[],
        )
        session = self._fake_session(task, meeting)
        with patch.object(tq, "AsyncSessionLocal", lambda: session), patch.object(
            tq, "oss_service"
        ) as oss_mock, patch.object(tq, "asr_service") as asr_mock, patch.object(
            tq, "mark_retry_or_failed", new=AsyncMock()
        ) as mark_mock:
            oss_mock.download_to_file = AsyncMock(return_value="/tmp/nonexistent.mp3")
            asr_mock.transcribe_file = AsyncMock(
                side_effect=TimeoutError("ASR timeout at 10.0.0.1:6028")
            )
            asyncio.run(tq._run_transcribe(15))

        mark_mock.assert_awaited_once()
        args = mark_mock.await_args
        self.assertEqual(args.args[0], 15)
        self.assertEqual(args.args[1], 7)
        self.assertIn("ASR timeout", args.args[2])
        self.assertIsInstance(args.kwargs.get("exc"), TimeoutError)
        self.assertIn("Traceback", args.kwargs.get("stack_trace", ""))
        self.assertIn("TimeoutError", args.kwargs.get("stack_trace", ""))

    def test_mark_success_clears_error_code(self):
        from backend.models.task_queue import TaskStatus
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=16,
            meeting_id=7,
            status=TaskStatus.RUNNING,
            error_message="old",
            error_code="ERR-OLD",
            progress=0,
            progress_text="",
            locked_by="w",
            locked_at=None,
        )
        session = self._fake_session(task, None)
        with patch.object(tq, "AsyncSessionLocal", lambda: session):
            asyncio.run(tq.mark_success(16))
        self.assertEqual(task.status, TaskStatus.SUCCESS)
        self.assertIsNone(task.error_message)
        self.assertIsNone(task.error_code)

    def test_recover_running_tasks_exhausted_generates_error_code(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=17,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=3,
            max_attempts=3,
            progress=30,
            progress_text="",
            error_message=None,
            error_code=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7, status=MeetingStatus.TRANSCRIBING, error_message=None, error_code=None
        )

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def begin(self):
                return self

            async def __aenter_txn__(self):
                return self

            async def execute(self, stmt):
                return _Result(rows=[task])

            async def get(self, model, ident):
                if model is tq.Meeting:
                    return meeting
                return task

        # begin() 需要同时可作 async context manager
        class Txn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class BetterSession(FakeSession):
            def begin(self):
                return Txn()

        code = "ERR-20261225-REC001"
        with patch.object(tq, "AsyncSessionLocal", lambda: BetterSession()), patch.object(
            tq, "generate_error_code", return_value=code
        ), patch.object(
            tq, "record_error", new=AsyncMock(return_value=code)
        ) as rec:
            recovered = asyncio.run(tq.recover_running_tasks())

        self.assertEqual(recovered, 1)
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertEqual(task.error_code, code)
        self.assertEqual(meeting.status, MeetingStatus.FAILED)
        self.assertEqual(meeting.error_code, code)
        self.assertEqual(meeting.error_message, task.error_message)
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["error_code"], code)
        self.assertIs(rec.await_args.kwargs["is_final"], True)
        self.assertEqual(rec.await_args.kwargs["source"], "task.transcribe")

    def test_mark_retry_and_recover_call_record_error_outside_session(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=18,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=3,
            max_attempts=3,
            progress=0,
            progress_text="",
            error_message=None,
            error_code=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting = SimpleNamespace(
            id=7, status=MeetingStatus.TRANSCRIBING, error_message=None, error_code=None,
            transcript_markdown=None,
        )
        session = self._fake_session(task, meeting)
        observed_active = []

        async def _record_error(**kwargs):
            observed_active.append(session.active)
            return kwargs.get("error_code")

        with patch.object(tq, "AsyncSessionLocal", lambda: session), patch.object(
            tq, "generate_error_code", return_value="ERR-20261225-OUT001"
        ), patch.object(
            tq, "record_error", new=AsyncMock(side_effect=_record_error)
        ), patch.object(tq, "record_action", new=AsyncMock()):
            asyncio.run(tq.mark_retry_or_failed(18, 7, "boom"))
        self.assertEqual(observed_active, [False])

        recreate = SimpleNamespace(
            id=19,
            meeting_id=7,
            type=TaskType.TRANSCRIBE,
            status=TaskStatus.RUNNING,
            attempts=3,
            max_attempts=3,
            progress=0,
            progress_text="",
            error_message=None,
            error_code=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        meeting2 = SimpleNamespace(
            id=7, status=MeetingStatus.TRANSCRIBING, error_message=None, error_code=None,
        )
        state = {"task": recreate, "meeting": meeting2, "result": _Result([recreate])}
        session2 = _OuterTrackingSession(state)
        observed_active2 = []

        async def _record_error2(**kwargs):
            observed_active2.append(session2.active)
            return kwargs.get("error_code")

        with patch.object(tq, "AsyncSessionLocal", lambda: session2), patch.object(
            tq, "generate_error_code", return_value="ERR-20261225-OUT002"
        ), patch.object(
            tq, "record_error", new=AsyncMock(side_effect=_record_error2)
        ):
            asyncio.run(tq.recover_running_tasks())
        self.assertEqual(observed_active2, [False])


class AdminErrorLogApiTests(unittest.TestCase):
    @staticmethod
    def _row(**overrides):
        data = dict(
            id=1,
            error_code="ERR-20261225-ABC123",
            created_at=datetime(2026, 12, 25, 10, 0, 0),
            actor_loginid="u1",
            source="POST /api/v1/meetings/5/upload",
            category="http",
            status_code=500,
            meeting_id=5,
            task_id=9,
            exception_type="RuntimeError",
            exception_message="boom at 10.0.0.1",
            user_message="系统处理异常，请稍后重试",
            stack_trace="Traceback: RuntimeError",
            request_summary={"token": "***"},
            is_final=True,
        )
        data.update(overrides)
        return SimpleNamespace(**data)

    def test_list_filters_and_pagination(self):
        from backend.api import error_log as error_log_api

        row = self._row()
        db = _CaptureSession()
        db.execute_result = _Result(rows=[row], scalar_value=2)
        # 两次 execute 分别取 count 与 rows，需分次返回
        results = [_Result(scalar_value=2), _Result(rows=[row])]

        class Db:
            def __init__(self):
                self.statements = []

            async def execute(self, stmt):
                self.statements.append(stmt)
                return results.pop(0)

        db = Db()
        res = asyncio.run(
            error_log_api.list_error_logs(
                error_code="  err-20261225-abc123  ",
                actor_loginid="u1",
                source="meeting%_upload",
                category="http",
                meeting_id=5,
                task_id=9,
                date_from="2026-01-01",
                date_to="2026-01-02",
                page=2,
                page_size=10,
                db=db,
            )
        )

        self.assertEqual(res["total"], 2)
        self.assertEqual(res["page"], 2)
        self.assertEqual(res["page_size"], 10)
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["error_code"], row.error_code)
        self.assertEqual(res["items"][0]["is_final"], True)
        self.assertEqual(res["items"][0]["created_at"], "2026-12-25T10:00:00")

        self.assertEqual(len(db.statements), 2)
        params = db.statements[0].compile().params
        values = list(params.values())
        self.assertIn("ERR-20261225-ABC123", values)
        self.assertIn("u1", values)
        self.assertIn("%meeting\\%\\_upload%", values)
        self.assertIn("http", values)
        self.assertIn(5, values)
        self.assertIn(9, values)
        self.assertIn(datetime(2026, 1, 1, 0, 0, 0), values)
        self.assertIn(datetime(2026, 1, 2, 23, 59, 59, 999999), values)
        list_sql = str(db.statements[1])
        self.assertIn("ORDER BY error_logs.created_at DESC", list_sql)
        self.assertIn("LIMIT", list_sql)

    def test_detail_returns_stack_and_related_task_errors(self):
        from backend.api import error_log as error_log_api

        row = self._row()
        related_rows = [
            self._row(
                id=2,
                error_code="ERR-20261225-ABC124",
                created_at=datetime(2026, 12, 25, 10, 1, 0),
                is_final=False,
                exception_type="TimeoutError",
                user_message="转写服务超时",
            ),
            row,
        ]
        results = [_Result(rows=[row]), _Result(rows=related_rows)]

        class Db:
            def __init__(self):
                self.statements = []

            async def execute(self, stmt):
                self.statements.append(stmt)
                return results.pop(0)

        db = Db()
        res = asyncio.run(error_log_api.get_error_log_detail("err-20261225-abc123", db=db))

        self.assertEqual(res["error_code"], row.error_code)
        self.assertEqual(res["stack_trace"], "Traceback: RuntimeError")
        self.assertEqual(res["request_summary"], {"token": "***"})
        self.assertEqual(res["exception_type"], "RuntimeError")
        self.assertEqual(res["exception_message"], "boom at 10.0.0.1")
        self.assertEqual(res["user_message"], "系统处理异常，请稍后重试")
        self.assertEqual(res["meeting_id"], 5)
        self.assertEqual(res["task_id"], 9)
        self.assertIs(res["is_final"], True)
        self.assertEqual(len(res["related_task_errors"]), 2)
        first = res["related_task_errors"][0]
        self.assertEqual(first["error_code"], "ERR-20261225-ABC124")
        self.assertIs(first["is_final"], False)
        self.assertEqual(first["exception_type"], "TimeoutError")
        self.assertEqual(first["user_message"], "转写服务超时")
        self.assertIn("created_at", first)
        self.assertIn("ORDER BY error_logs.created_at ASC", str(db.statements[1]))
        params = db.statements[0].compile().params
        self.assertIn("ERR-20261225-ABC123", list(params.values()))

    def test_detail_not_found_returns_404(self):
        from fastapi import HTTPException
        from backend.api import error_log as error_log_api

        class Db:
            async def execute(self, stmt):
                return _Result(rows=[])

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(error_log_api.get_error_log_detail("ERR-NOPE", db=Db()))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_normal_user_gets_403_admin_can_access(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api import error_log as error_log_api
        from backend.api.auth import get_current_user
        from backend.core.database import get_db

        app = FastAPI()
        app.include_router(error_log_api.router, prefix="/api/v1")

        class Db:
            async def execute(self, stmt):
                return _Result(rows=[], scalar_value=0)

        app.dependency_overrides[get_db] = lambda: Db()
        app.dependency_overrides[get_current_user] = lambda: {
            "loginid": "u1", "is_admin": False
        }
        client = TestClient(app)
        resp = client.get("/api/v1/admin/error-logs")
        self.assertEqual(resp.status_code, 403)

        app.dependency_overrides[get_current_user] = lambda: {
            "loginid": "admin", "is_admin": True
        }
        resp_admin = client.get("/api/v1/admin/error-logs")
        self.assertEqual(resp_admin.status_code, 200)
        self.assertEqual(resp_admin.json()["items"], [])
        self.assertEqual(resp_admin.json()["total"], 0)


class ModelAndMigrationTests(unittest.TestCase):
    def test_error_log_model_columns_and_constraints(self):
        from backend.models.error_log import ErrorLog

        table = ErrorLog.__table__
        self.assertEqual(table.name, "error_logs")
        expected = {
            "id", "error_code", "created_at", "actor_loginid", "source",
            "category", "status_code", "meeting_id", "task_id",
            "exception_type", "exception_message", "user_message",
            "stack_trace", "request_summary", "is_final",
        }
        self.assertEqual(set(table.columns.keys()), expected)
        self.assertFalse(table.c.error_code.nullable)
        self.assertTrue(table.c.error_code.index)
        self.assertTrue(table.c.error_code.unique)
        self.assertFalse(table.c.created_at.nullable)
        self.assertTrue(table.c.created_at.index)
        self.assertTrue(table.c.source.index and table.c.category.index)
        self.assertFalse(table.c.is_final.nullable)
        self.assertEqual(table.c.is_final.default.arg, True)

    def test_error_log_exception_message_is_longtext_on_mysql(self):
        from sqlalchemy.dialects import mysql
        from sqlalchemy.dialects.mysql import LONGTEXT
        from backend.models.error_log import ErrorLog

        col_type = ErrorLog.__table__.c.exception_message.type
        impl = col_type.dialect_impl(mysql.dialect())
        self.assertIsInstance(impl, LONGTEXT)

    def test_meeting_and_task_have_error_code_column(self):
        from backend.models.meeting import Meeting
        from backend.models.task_queue import TaskQueue

        for model in (Meeting, TaskQueue):
            col = model.__table__.c.error_code
            self.assertTrue(col.nullable)
            self.assertEqual(col.type.length, 32)

    def test_response_and_latest_task_expose_error_code(self):
        from backend.api.meeting import _meeting_to_response, get_latest_task
        from backend.schemas.meeting import MeetingResponse

        self.assertIn("error_code", MeetingResponse.model_fields)
        m = SimpleNamespace(
            id=1, file_name="a.mp3", file_size=1, file_type="mp3", duration=None,
            status=None, speaker_cnt=0, meeting_time=None, meeting_topic=None,
            meeting_agenda=None, meeting_address=None, speaker_names=None,
            speaker_titles=None, template_key=None, error_message="err",
            error_code="ERR-20261225-ABC123", created_at=None, updated_at=None,
            transcript_markdown=None, meeting_minutes=None, owner_loginid="u1",
            oss_object_key=None,
        )
        self.assertEqual(_meeting_to_response(m).error_code, "ERR-20261225-ABC123")

        task = SimpleNamespace(
            id=5, type=SimpleNamespace(value="transcribe"),
            status=SimpleNamespace(value="failed"), progress=0,
            progress_text="失败", attempts=3, max_attempts=3,
            error_message="err", error_code="ERR-20261225-DEF456",
            created_at=None, updated_at=None,
        )
        with patch("backend.api.meeting.load_visible_meeting", new=AsyncMock(return_value=m)), patch(
            "backend.api.meeting.task_queue_service.get_latest_for_meeting",
            new=AsyncMock(return_value=task),
        ):
            res = asyncio.run(
                get_latest_task(meeting_id=1, db=AsyncMock(), user_info={"loginid": "u1"})
            )
        self.assertEqual(res["error_code"], "ERR-20261225-DEF456")

    def test_upgrade_error_code_columns_is_idempotent(self):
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
                executed.append((sql, params))
                if "information_schema" in sql:
                    table = (params or {}).get("table")
                    if table == "meetings":
                        return Result([("error_code",)])
                    return Result([])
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
            asyncio.run(database._upgrade_error_code_columns())

        alters = [sql for sql, _ in executed if "ALTER TABLE" in sql]
        self.assertEqual(len(alters), 1)
        self.assertIn("task_queues", alters[0])
        self.assertIn("error_code", alters[0])
        self.assertIn("VARCHAR(32)", alters[0])


if __name__ == "__main__":
    unittest.main()
