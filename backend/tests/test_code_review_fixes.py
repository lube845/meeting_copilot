"""
Phase 1 后端代码评审问题修复的回归测试。

覆盖：SSRF IPv4-mapped IPv6、异步 URL 校验、filename_utils 中文/非 ASCII 后缀、
auth_token 缺 exp/exp=0、template_service 环境变量路径/副本/原子写、
oa_auth loginstatus 权威判定、llm_service temperature、config_service None 处理、
audit CSV 注入与 action 白名单、schemas 上传上限与 has_audio、OSS 资源释放等。
"""
import asyncio
import io
import json
import os
import re
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# 在导入 backend 模块前提供最小配置（避免依赖 .env / 数据库）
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


class UrlSafetyTests(unittest.TestCase):
    def test_ipv4_mapped_ipv6_is_unwrapped_and_blocked(self):
        from backend.core.url_safety import _ip_is_blocked

        self.assertTrue(_ip_is_blocked("::ffff:169.254.169.254", allow_private=True))
        self.assertTrue(_ip_is_blocked("::ffff:0.0.0.0", allow_private=True))
        # 普通公网 IPv4 不受影响
        self.assertFalse(_ip_is_blocked("8.8.8.8", allow_private=False))

    def test_async_assert_safe_http_url_rejects_mapped_metadata(self):
        from backend.core.url_safety import UnsafeURLError, assert_safe_http_url_async

        with self.assertRaises(UnsafeURLError):
            asyncio.run(
                assert_safe_http_url_async(
                    "http://[::ffff:169.254.169.254]/metadata", allow_private=True
                )
            )

    def test_async_assert_safe_http_url_accepts_public_literal(self):
        from backend.core.url_safety import assert_safe_http_url_async

        # 字面 IP 无需 DNS，异步包装也应正常返回
        asyncio.run(assert_safe_http_url_async("http://8.8.8.8/x", allow_private=False))


class FilenameUtilsTests(unittest.TestCase):
    def test_chinese_filename_keeps_extension_and_is_latin1_safe(self):
        from backend.core.filename_utils import build_content_disposition

        header = build_content_disposition("会议纪要.docx", fallback="meeting_minutes.docx")
        # Starlette 响应头要求 latin-1 可编码
        header.encode("latin-1")
        self.assertNotIn("docx.docx", header)
        m = re.search(r'filename="([^"]*)"', header)
        self.assertIsNotNone(m)
        m.group(1).encode("ascii")  # ASCII 兜底名必须纯 ASCII
        self.assertIn(".docx", m.group(1))
        self.assertIn("filename*=UTF-8''", header)

    def test_non_ascii_suffix_does_not_leak_into_ascii_header(self):
        from backend.core.filename_utils import build_content_disposition

        header = build_content_disposition("报告.文档", fallback="download.docx")
        header.encode("latin-1")
        m = re.search(r'filename="([^"]*)"', header)
        self.assertIsNotNone(m)
        m.group(1).encode("ascii")


class AuthTokenTests(unittest.TestCase):
    def test_missing_exp_rejected(self):
        from backend.core.auth_token import sign, verify

        token = sign({"loginid": "u1", "is_admin": False})
        self.assertIsNone(verify(token))

    def test_zero_exp_rejected(self):
        from backend.core.auth_token import sign, verify

        token = sign({"loginid": "u1", "is_admin": False, "exp": 0})
        self.assertIsNone(verify(token))

    def test_valid_exp_accepted(self):
        from backend.core.auth_token import sign, verify

        token = sign({"loginid": "u1", "is_admin": False, "exp": time.time() + 3600})
        payload = verify(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["loginid"], "u1")


class TemplateServiceTests(unittest.TestCase):
    def test_load_returns_copy_and_env_path_respected(self):
        from backend.services import template_service as ts

        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "my_templates.json")
            with patch.dict(os.environ, {"MEETING_TEMPLATES_PATH": path}):
                # 文件不存在：回退到默认模板，且必须是副本
                first = ts.load_templates()
                self.assertIsNot(first, ts.DEFAULT_TEMPLATES)
                first["被污染"] = "x"
                self.assertNotIn("被污染", ts.DEFAULT_TEMPLATES)
                self.assertNotIn("被污染", ts.load_templates())

                # 写入环境变量指定的路径，且原子替换后无残留临时文件
                saved = ts.upsert_template("新模板", "内容")
                self.assertEqual(saved["新模板"], "内容")
                self.assertTrue(os.path.exists(path))
                with open(path, "r", encoding="utf-8") as f:
                    on_disk = json.load(f)
                self.assertEqual(on_disk["新模板"], "内容")
                self.assertEqual(os.listdir(tmpdir), ["my_templates.json"])

                # 再读取能拿到刚写入的内容
                reloaded = ts.load_templates()
                self.assertEqual(reloaded["新模板"], "内容")
                self.assertIsNot(reloaded, ts.DEFAULT_TEMPLATES)


class OaAuthTests(unittest.TestCase):
    def test_loginstatus_false_overrides_code_one(self):
        import backend.oa_auth as oa

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"loginstatus": "false", "code": "1", "msg": "bad credentials"}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                return FakeResp()

        with patch.object(oa.settings, "OA_BASE_URL", "http://oa.example"), patch.object(
            oa.httpx, "AsyncClient", lambda *a, **k: FakeClient()
        ), patch.object(oa, "get_user_info_from_oa", new=AsyncMock(return_value={"姓名": "x"})) as get_user:
            ok, info, msg = asyncio.run(oa.oa_login_with_password("u1", "pwd"))

        self.assertFalse(ok)
        self.assertIsNone(info)
        self.assertEqual(msg, "bad credentials")
        get_user.assert_not_awaited()

    def test_loginstatus_true_succeeds(self):
        import backend.oa_auth as oa

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"loginstatus": "true"}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                return FakeResp()

        with patch.object(oa.settings, "OA_BASE_URL", "http://oa.example"), patch.object(
            oa.httpx, "AsyncClient", lambda *a, **k: FakeClient()
        ), patch.object(
            oa, "get_user_info_from_oa", new=AsyncMock(return_value={"姓名": "x"})
        ):
            ok, info, _ = asyncio.run(oa.oa_login_with_password("u1", "pwd"))

        self.assertTrue(ok)
        self.assertEqual(info["姓名"], "x")


class LlmServiceTests(unittest.TestCase):
    @staticmethod
    def _fake_client(captured):
        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": "ok"}}]}

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                captured["payload"] = json
                return FakeResp()

        return lambda *a, **k: FakeClient()

    def test_explicit_temperature_used(self):
        import backend.services.llm_service as llm_mod

        svc = llm_mod.LLMService()
        svc._config = {
            "api_key": "k",
            "model": "m",
            "api_endpoint": "http://llm.example/v1",
            "temperature": 0.2,
            "max_tokens": 100,
            "enable_thinking": False,
        }
        captured = {}
        with patch.object(llm_mod.httpx, "AsyncClient", self._fake_client(captured)):
            out = asyncio.run(svc.call("hi", temperature=0.7))
        self.assertEqual(out, "ok")
        self.assertEqual(captured["payload"]["temperature"], 0.7)

    def test_none_temperature_falls_back_to_config(self):
        import backend.services.llm_service as llm_mod

        svc = llm_mod.LLMService()
        svc._config = {
            "api_key": "k",
            "model": "m",
            "api_endpoint": "http://llm.example/v1",
            "temperature": 0.25,
            "max_tokens": 100,
            "enable_thinking": False,
        }
        captured = {}
        with patch.object(llm_mod.httpx, "AsyncClient", self._fake_client(captured)):
            asyncio.run(svc.call("hi"))
        self.assertEqual(captured["payload"]["temperature"], 0.25)

    def test_reasoning_effort_sends_field_and_omits_chat_template_kwargs(self):
        import backend.services.llm_service as llm_mod

        svc = llm_mod.LLMService()
        svc._config = {
            "api_key": "k",
            "model": "deepseek-v4-flash-0731",
            "api_endpoint": "http://llm.example/v1",
            "temperature": 0.1,
            "max_tokens": 100,
            "enable_thinking": True,
            "reasoning_effort": "max",
        }
        captured = {}
        with patch.object(llm_mod.httpx, "AsyncClient", self._fake_client(captured)):
            out = asyncio.run(svc.call("hi"))
        self.assertEqual(out, "ok")
        self.assertEqual(captured["payload"]["reasoning_effort"], "max")
        self.assertNotIn("chat_template_kwargs", captured["payload"])

    def test_empty_reasoning_effort_keeps_chat_template_kwargs(self):
        import backend.services.llm_service as llm_mod

        svc = llm_mod.LLMService()
        svc._config = {
            "api_key": "k",
            "model": "Qwen3-32B",
            "api_endpoint": "http://llm.example/v1",
            "temperature": 0.1,
            "max_tokens": 100,
            "enable_thinking": True,
            "reasoning_effort": "",
        }
        captured = {}
        with patch.object(llm_mod.httpx, "AsyncClient", self._fake_client(captured)):
            asyncio.run(svc.call("hi"))
        self.assertNotIn("reasoning_effort", captured["payload"])
        self.assertIn("chat_template_kwargs", captured["payload"])
        self.assertTrue(captured["payload"]["chat_template_kwargs"]["enable_thinking"])

    def test_generate_minutes_respects_enable_thinking_config(self):
        from backend.services import meeting_service
        import backend.services.llm_service as llm_mod

        captured = {}
        cfg = {
            "api_key": "k",
            "model": "m",
            "api_endpoint": "http://llm.example/v1",
            "temperature": 0.1,
            "max_tokens": 100,
            "enable_thinking": True,
        }
        with patch.object(
            meeting_service, "build_minutes_prompt", new=AsyncMock(return_value=("sys", "user"))
        ), patch.object(meeting_service.llm_service, "_config", cfg), patch.object(
            llm_mod.httpx, "AsyncClient", self._fake_client(captured)
        ):
            asyncio.run(
                meeting_service.generate_minutes(
                    meeting_time="t",
                    meeting_topic="topic",
                    meeting_agenda="",
                    meeting_address="",
                    participants="",
                    speaker_map="",
                    template="{{会议主题}}",
                    transcript="text",
                )
            )
        self.assertTrue(captured["payload"]["chat_template_kwargs"]["enable_thinking"])


class TestLlmConnectionTests(unittest.TestCase):
    def test_reasoning_effort_boosts_max_tokens_and_previews_reasoning_content(self):
        from backend.services import meeting_service

        captured = {}

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "reasoning_content": "先比较两个数的大小",
                            }
                        }
                    ]
                }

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
                    model="deepseek-v4-flash-0731",
                    temperature=0.1,
                    reasoning_effort="max",
                )
            )

        self.assertTrue(result["success"])
        self.assertEqual(captured["payload"]["reasoning_effort"], "max")
        self.assertGreaterEqual(captured["payload"]["max_tokens"], 1024)
        self.assertTrue(result["reply_preview"].startswith("[reasoning_content] "))
        self.assertIn("先比较两个数的大小", result["reply_preview"])


class ConfigServiceTests(unittest.TestCase):
    def test_enable_thinking_none_is_safe(self):
        import backend.services.config_service as cs

        class FakeResult:
            def __init__(self, rows):
                self.rows = rows

            def scalars(self):
                return self

            def all(self):
                return self.rows

        class FakeSession:
            def __init__(self, rows):
                self.rows = rows

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, stmt):
                return FakeResult(self.rows)

        rows = [
            SimpleNamespace(key="LLM_ENABLE_THINKING", value=None),
            SimpleNamespace(key="LLM_TEMPERATURE", value="0.5"),
        ]
        with patch.object(cs, "AsyncSessionLocal", lambda: FakeSession(rows)):
            cfg = asyncio.run(cs.ConfigService.get_llm_config())
        self.assertFalse(cfg["enable_thinking"])
        self.assertEqual(cfg["temperature"], 0.5)

    def test_enable_thinking_true_is_honoured(self):
        import backend.services.config_service as cs

        class FakeResult:
            def __init__(self, rows):
                self.rows = rows

            def scalars(self):
                return self

            def all(self):
                return self.rows

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, stmt):
                return FakeResult([SimpleNamespace(key="LLM_ENABLE_THINKING", value="true")])

        with patch.object(cs, "AsyncSessionLocal", lambda: FakeSession()):
            cfg = asyncio.run(cs.ConfigService.get_llm_config())
        self.assertTrue(cfg["enable_thinking"])


class AuditLogTests(unittest.TestCase):
    def test_csv_safe_prefixes_formula_chars(self):
        from backend.api.audit_log import _csv_safe

        for prefix in ("=", "+", "-", "@", "\t", "\r"):
            self.assertEqual(_csv_safe(prefix + "x"), "'" + prefix + "x")
        self.assertEqual(_csv_safe("normal"), "normal")
        self.assertEqual(_csv_safe(None), "")

    def test_record_action_whitelist(self):
        from backend.api import audit_log

        self.assertTrue(audit_log._is_allowed_record_action("page.view"))
        self.assertTrue(audit_log._is_allowed_record_action("ui.click"))
        self.assertFalse(audit_log._is_allowed_record_action("meeting.upload"))
        self.assertFalse(audit_log._is_allowed_record_action("ui."))

    def test_record_endpoint_rejects_disallowed_action(self):
        from fastapi import HTTPException
        from backend.api import audit_log

        with patch.object(audit_log, "record_action", new=AsyncMock()) as rec:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    audit_log.record_frontend_action(
                        audit_log.RecordRequest(action="meeting.delete"), request=None
                    )
                )
            self.assertEqual(ctx.exception.status_code, 400)
            rec.assert_not_awaited()

    def test_record_endpoint_accepts_allowed_action(self):
        from backend.api import audit_log

        with patch.object(audit_log, "record_action", new=AsyncMock()) as rec:
            asyncio.run(
                audit_log.record_frontend_action(
                    audit_log.RecordRequest(action="page.view", detail={"page": "/"}),
                    request=None,
                )
            )
            rec.assert_awaited_once()

    def test_record_request_max_length_validation(self):
        from pydantic import ValidationError
        from backend.api.audit_log import RecordRequest

        with self.assertRaises(ValidationError):
            RecordRequest(action="x" * 200)
        with self.assertRaises(ValidationError):
            RecordRequest(action="ui.click", target_type="t" * 200)

    def test_like_wildcards_escaped(self):
        from backend.api.audit_log import _escape_like as audit_escape
        from backend.api.meeting import _escape_like as meeting_escape

        for fn in (audit_escape, meeting_escape):
            self.assertEqual(fn("50%_\\x"), "50\\%\\_\\\\x")


class SchemaAndResponseTests(unittest.TestCase):
    def test_upload_file_size_limit(self):
        from pydantic import ValidationError
        from backend.schemas.meeting import MAX_UPLOAD_BYTES, MeetingInitUploadRequest

        self.assertEqual(MAX_UPLOAD_BYTES, 500 * 1024 * 1024)
        MeetingInitUploadRequest(file_name="a.mp3", file_size=MAX_UPLOAD_BYTES)
        with self.assertRaises(ValidationError):
            MeetingInitUploadRequest(file_name="a.mp3", file_size=MAX_UPLOAD_BYTES + 1)

    def test_has_audio_field_and_mapping(self):
        from backend.api.meeting import _meeting_to_response
        from backend.schemas.meeting import MeetingResponse

        self.assertFalse(MeetingResponse(id=1, file_name="a").has_audio)

        def fake_meeting(oss_key):
            return SimpleNamespace(
                id=1,
                file_name="a.mp3",
                file_size=1,
                file_type="mp3",
                duration=None,
                status=None,
                speaker_cnt=0,
                meeting_time=None,
                meeting_topic=None,
                meeting_agenda=None,
                meeting_address=None,
                speaker_names=None,
                speaker_titles=None,
                template_key=None,
                error_message=None,
                created_at=None,
                updated_at=None,
                transcript_markdown=None,
                meeting_minutes=None,
                owner_loginid="u1",
                oss_object_key=oss_key,
            )

        self.assertTrue(_meeting_to_response(fake_meeting("meetings/x.mp3")).has_audio)
        self.assertFalse(_meeting_to_response(fake_meeting(None)).has_audio)


class OssServiceTests(unittest.TestCase):
    def test_generate_object_key_sanitizes_extension(self):
        from backend.services.oss_service import OSSService

        svc = OSSService.__new__(OSSService)
        key = svc.generate_object_key("voice.WAV")
        self.assertRegex(key, r"^meetings/[0-9a-f]{32}\.WAV$")

        key_no_ext = svc.generate_object_key("voice")
        self.assertNotIn(".", key_no_ext)
        self.assertRegex(key_no_ext, r"^meetings/[0-9a-f]{32}$")

        key_trailing_dot = svc.generate_object_key("voice.")
        self.assertFalse(key_trailing_dot.endswith("."))

        key_bad_ext = svc.generate_object_key("voice.<script>alert(1)</script>")
        self.assertRegex(key_bad_ext, r"^meetings/[0-9a-f]{32}\.[A-Za-z0-9]*$")
        self.assertNotIn("<", key_bad_ext)

    def test_get_file_closes_and_releases_connection(self):
        from backend.services.oss_service import OSSService

        class FakeResponse:
            def __init__(self, fail=False):
                self.closed = False
                self.released = False
                self.fail = fail

            def read(self):
                if self.fail:
                    raise RuntimeError("boom")
                return b"audio-bytes"

            def close(self):
                self.closed = True

            def release_conn(self):
                self.released = True

        class FakeClient:
            def __init__(self, resp):
                self.resp = resp

            def get_object(self, bucket, key):
                return self.resp

        svc = OSSService.__new__(OSSService)
        svc.bucket = "b"

        ok_resp = FakeResponse()
        svc.client = FakeClient(ok_resp)
        self.assertEqual(asyncio.run(svc.get_file("k")), b"audio-bytes")
        self.assertTrue(ok_resp.closed)
        self.assertTrue(ok_resp.released)

        bad_resp = FakeResponse(fail=True)
        svc.client = FakeClient(bad_resp)
        with self.assertRaises(Exception):
            asyncio.run(svc.get_file("k"))
        self.assertTrue(bad_resp.closed)
        self.assertTrue(bad_resp.released)

    def test_download_to_file_streams_and_returns_path(self):
        from backend.services.oss_service import OSSService

        payload = b"hello audio" * 1024

        class FakeResponse(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.closed_flag = False
                self.released = False

            def close(self):
                self.closed_flag = True
                super().close()

            def release_conn(self):
                self.released = True

        resp = FakeResponse(payload)

        class FakeClient:
            def get_object(self, bucket, key):
                return resp

        svc = OSSService.__new__(OSSService)
        svc.bucket = "b"
        svc.client = FakeClient()
        path = asyncio.run(svc.download_to_file("k"))
        try:
            with open(path, "rb") as f:
                self.assertEqual(f.read(), payload)
        finally:
            os.unlink(path)
        self.assertTrue(resp.closed_flag)
        self.assertTrue(resp.released)


class DatabaseAndTaskQueueTests(unittest.TestCase):
    def test_engine_uses_real_pool(self):
        from sqlalchemy.pool import NullPool
        from backend.core.database import engine

        self.assertNotIsInstance(engine.pool, NullPool)

    def test_db_name_identifier_validation(self):
        from backend.core.database import _validate_db_name

        _validate_db_name("meeting_copilot")
        _validate_db_name("db_123")
        with self.assertRaises(ValueError):
            _validate_db_name("bad-name; DROP DATABASE x")
        with self.assertRaises(ValueError):
            _validate_db_name("")

    def test_mark_retry_preserves_ready_for_exhausted_minutes(self):
        from backend.models.meeting import MeetingStatus
        from backend.models.task_queue import TaskStatus, TaskType
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=1,
            type=TaskType.GENERATE_MINUTES,
            status=TaskStatus.RUNNING,
            attempts=3,
            max_attempts=3,
            next_run_at=None,
            progress_text="",
            error_message=None,
            locked_by="w",
            locked_at=None,
        )
        meeting = SimpleNamespace(
            id=7,
            status=MeetingStatus.READY,
            error_message=None,
            transcript_markdown="# transcript",
        )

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

            async def get(self, model, ident):
                if model is tq.TaskQueue:
                    return task
                if model is tq.Meeting:
                    return meeting
                return None

        sess = FakeSession()

        def make_session():
            # record_action 内部还会开独立 session；这里暴露当前业务 session 状态用于断言
            return sess

        with patch.object(tq, "AsyncSessionLocal", make_session), patch.object(
            tq, "record_action", new=AsyncMock()
        ) as rec:
            asyncio.run(tq.mark_retry_or_failed(1, 7, "llm failed"))

        self.assertEqual(meeting.status, MeetingStatus.READY)
        self.assertIsNone(meeting.error_message)
        self.assertEqual(task.status, TaskStatus.FAILED)
        rec.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
