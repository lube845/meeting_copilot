"""
Phase 1（后端 V2 三大能力）测试：

1. AI 智能提取会议信息（extract-info）
2. 会议纪要历史版本（自动快照、保留 10 条、恢复版本）
3. 会议只读分享协作（分享管理、只读访问、写操作隔离、删除级联清理）
"""
import asyncio
import os
import re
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


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

class _FakeResult:
    """兼容 ORM 查询结果的轻量返回值"""

    def __init__(self, rows=None, scalar_value=None):
        self.rows = list(rows or [])
        self._scalar = scalar_value

    def scalar(self):
        if self._scalar is not None:
            return self._scalar
        return self.rows[0] if self.rows else None

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None

    def one(self):
        return self.rows[0]

    def all(self):
        return self.rows

    def scalars(self):
        return self


def _meeting(**overrides):
    data = dict(
        id=7,
        file_name="meeting.mp3",
        file_size=1024,
        file_type="mp3",
        duration=None,
        status=None,
        speaker_cnt=2,
        meeting_time="2026-01-01 10:00",
        meeting_topic="旧主题",
        meeting_agenda="旧议题",
        meeting_address="旧地址",
        speaker_names=["", ""],
        speaker_titles=["", ""],
        template_key="标准会议纪要",
        error_message=None,
        created_at=datetime(2026, 1, 1, 10, 0, 0),
        updated_at=datetime(2026, 1, 1, 10, 0, 0),
        transcript_markdown="# 转写全文",
        meeting_minutes="# 旧纪要",
        owner_loginid="u1",
        oss_object_key="meetings/audio.mp3",
        oss_bucket="bucket",
        file_md5="md5",
        segments=[],
    )
    data.update(overrides)
    return SimpleNamespace(**data)


def _user(loginid, name="", department="", is_active=True, is_admin=False):
    return SimpleNamespace(
        loginid=loginid,
        name=name,
        department=department,
        job_title="",
        auth_source="local",
        is_active=is_active,
        is_admin=is_admin,
        created_at=datetime(2026, 1, 1),
        last_login_at=None,
    )


def _flat_param_values(params):
    out = []
    for v in params.values():
        if isinstance(v, (list, tuple, set)):
            out.extend(v)
        else:
            out.append(v)
    return out


def _share(meeting_id, loginid, shared_by="u1", sid=1):
    from backend.models.meeting import MeetingShare

    s = MeetingShare(
        meeting_id=meeting_id,
        shared_with_loginid=loginid,
        shared_by_loginid=shared_by,
    )
    s.id = sid
    s.created_at = datetime(2026, 1, 1, 12, 0, 0)
    return s


class _V2Db:
    """覆盖新能力涉及查询的内存 Fake Session"""

    def __init__(self, meeting=None, users=None, shares=None, history=None):
        from backend.models.meeting import MeetingMinutesHistory, MeetingShare

        self.meeting = meeting
        self.users = list(users or [])
        self.shares = list(shares or [])
        self.history = list(history or [])
        for h in self.history:
            if getattr(h, "created_at", None) is None:
                h.created_at = datetime(2026, 1, 1, 12, 0, 0)
        self.statements = []
        self.added = []
        self.ops = []
        self.commits = 0
        self.flushes = 0
        self.deleted = []
        self._next_share_id = max(
            [getattr(s, "id", 0) or 0 for s in self.shares], default=0
        ) + 1
        self._next_history_id = max(
            [getattr(h, "id", 0) or 0 for h in self.history], default=0
        ) + 1
        for h in self.history:
            if getattr(h, "id", None) is None:
                h.id = self._next_history_id
                self._next_history_id += 1

    async def get(self, model, ident, **kwargs):
        from backend.models.meeting import Meeting

        if model is Meeting and self.meeting is not None:
            return self.meeting if self.meeting.id == ident else None
        return None

    def _meeting_id(self):
        return self.meeting.id if self.meeting is not None else None

    async def execute(self, stmt):
        from backend.models.meeting import MeetingMinutesHistory

        self.statements.append(stmt)
        text = str(stmt)
        params = stmt.compile().params
        upper = text.upper()

        if upper.startswith("DELETE"):
            return self._apply_delete(text, params)

        if "FROM meeting_minutes_history" in text:
            return self._query_history(stmt, text, params)

        if "FROM meeting_shares" in text:
            return self._query_shares(stmt, text, params)

        if "FROM users" in text:
            return self._query_users(stmt, text, params)

        if "FROM meetings" in text:
            return _FakeResult([self.meeting] if self.meeting is not None else [])

        if "FROM task_queues" in text:
            return _FakeResult([])

        return _FakeResult([])

    def _apply_delete(self, text, params):
        vals = set(_flat_param_values(params))
        ints = {v for v in vals if isinstance(v, int)}
        strs = {v for v in vals if isinstance(v, str)}
        if "meeting_minutes_history" in text:
            if ".ID IN" in text.upper():
                self.history = [h for h in self.history if h.id not in ints]
            else:
                self.history = [
                    h for h in self.history if h.meeting_id not in ints
                ]
            self.ops.append(("delete_history", ints))
        elif "meeting_shares" in text:
            self.shares = [
                s
                for s in self.shares
                if not (
                    s.meeting_id in ints
                    and (not strs or s.shared_with_loginid in strs)
                )
            ]
            self.ops.append(("delete_share", vals))
        elif "task_queues" in text:
            self.ops.append(("delete_tasks", vals))
        return _FakeResult([])

    def _query_history(self, stmt, text, params):
        cols = [c.get("name") for c in stmt.column_descriptions]
        if "max(" in text:
            mx = max([h.version_no for h in self.history], default=0)
            return _FakeResult([], scalar_value=mx)
        if cols == ["id"] and "OFFSET" in text.upper():
            ordered = sorted(
                self.history, key=lambda h: (h.version_no, h.id), reverse=True
            )
            return _FakeResult([h.id for h in ordered[10:]])
        ints = {v for v in _flat_param_values(params) if isinstance(v, int)}
        if (
            "meeting_minutes_history.id =" in text
            and "meeting_minutes_history.meeting_id =" in text
        ):
            for h in self.history:
                if h.id in ints and h.meeting_id in ints:
                    return _FakeResult([h])
            return _FakeResult([])
        ordered = sorted(
            self.history, key=lambda h: (h.version_no, h.id), reverse=True
        )
        return _FakeResult(ordered)

    def _query_shares(self, stmt, text, params):
        cols = [c.get("name") for c in stmt.column_descriptions]
        if len(cols) >= 1 and cols[0] == "MeetingShare":
            meeting_id = self._meeting_id()
            rows = []
            for s in sorted(self.shares, key=lambda x: (x.id or 0)):
                if meeting_id is not None and s.meeting_id != meeting_id:
                    continue
                u = next(
                    (u for u in self.users if u.loginid == s.shared_with_loginid),
                    None,
                )
                rows.append(
                    (
                        s,
                        u.name if u is not None else None,
                        u.department if u is not None else None,
                    )
                )
            return _FakeResult(rows)
        strs = {v for v in _flat_param_values(params) if isinstance(v, str)}
        ints = {v for v in _flat_param_values(params) if isinstance(v, int)}
        if cols == ["id"]:
            for s in self.shares:
                if s.shared_with_loginid in strs and (
                    not ints or s.meeting_id in ints
                ):
                    return _FakeResult([s.id])
            return _FakeResult([])
        if cols == ["shared_with_loginid"]:
            meeting_id = self._meeting_id()
            return _FakeResult(
                [
                    s.shared_with_loginid
                    for s in self.shares
                    if s.meeting_id == meeting_id
                    and s.shared_with_loginid in strs
                ]
            )
        if cols == ["meeting_id"]:
            return _FakeResult(
                list(
                    {
                        s.meeting_id
                        for s in self.shares
                        if s.shared_with_loginid in strs
                    }
                )
            )
        return _FakeResult([])

    def _query_users(self, stmt, text, params):
        cols = [c.get("name") for c in stmt.column_descriptions]
        if "users.password_hash" in text:
            strs = {v for v in _flat_param_values(params) if isinstance(v, str)}
            for u in self.users:
                if u.loginid in strs:
                    return _FakeResult([u])
            return _FakeResult([])
        if "LIMIT" in text.upper() and cols == ["loginid", "name", "department"]:
            like_inner = None
            self_loginids = set()
            for v in params.values():
                if isinstance(v, str):
                    if len(v) >= 2 and v.startswith("%") and v.endswith("%"):
                        like_inner = re.sub(r"\\(.)", r"\1", v[1:-1])
                    else:
                        self_loginids.add(v)
            rows = []
            for u in sorted(self.users, key=lambda x: x.loginid):
                if getattr(u, "is_active", True) is not True:
                    continue
                if u.loginid in self_loginids:
                    continue
                if like_inner is not None:
                    hay = [
                        u.loginid or "",
                        u.name or "",
                        u.department or "",
                    ]
                    if not any(like_inner.lower() in h.lower() for h in hay):
                        continue
                rows.append((u.loginid, u.name, u.department))
            return _FakeResult(rows[:50])
        if cols == ["loginid"]:
            strs = {v for v in _flat_param_values(params) if isinstance(v, str)}
            return _FakeResult(
                [
                    u.loginid
                    for u in self.users
                    if getattr(u, "is_active", True) is True
                    and u.loginid in strs
                ]
            )
        if len(cols) == 1 and cols[0] == "User":
            strs = {v for v in _flat_param_values(params) if isinstance(v, str)}
            for u in self.users:
                if u.loginid in strs:
                    return _FakeResult([u])
            return _FakeResult([])
        return _FakeResult([])

    def add(self, obj):
        from backend.models.meeting import MeetingMinutesHistory, MeetingShare

        self.added.append(obj)
        if isinstance(obj, MeetingMinutesHistory):
            if getattr(obj, "id", None) is None:
                obj.id = self._next_history_id
                self._next_history_id += 1
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime(2026, 1, 1, 13, 0, 0)
            self.history.append(obj)
        elif isinstance(obj, MeetingShare):
            if getattr(obj, "id", None) is None:
                obj.id = self._next_share_id
                self._next_share_id += 1
            if getattr(obj, "created_at", None) is None:
                obj.created_at = datetime(2026, 1, 1, 13, 0, 0)
            self.shares.append(obj)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def refresh(self, obj):
        pass

    async def delete(self, obj):
        self.deleted.append(obj)


# ---------------------------------------------------------------------------
# 模型定义
# ---------------------------------------------------------------------------

class V2ModelTests(unittest.TestCase):
    def test_meeting_minutes_history_model_columns_and_table(self):
        from backend.models.meeting import MeetingMinutesHistory

        table = MeetingMinutesHistory.__table__
        self.assertEqual(table.name, "meeting_minutes_history")
        cols = set(table.columns.keys())
        for name in (
            "id",
            "meeting_id",
            "version_no",
            "template_key",
            "source",
            "content",
            "created_by",
            "created_at",
        ):
            self.assertIn(name, cols)
        self.assertEqual(len(table.foreign_keys), 1)
        self.assertTrue(table.c.version_no.nullable is False)
        self.assertTrue(table.c.source.nullable is False)
        self.assertTrue(table.c.content.nullable is False)
        self.assertTrue(table.c.meeting_id.index)

    def test_meeting_share_model_unique_constraint(self):
        from backend.models.meeting import MeetingShare

        table = MeetingShare.__table__
        self.assertEqual(table.name, "meeting_shares")
        for name in (
            "id",
            "meeting_id",
            "shared_with_loginid",
            "shared_by_loginid",
            "created_at",
        ):
            self.assertIn(name, table.columns.keys())
        uniques = [
            c for c in table.constraints if c.name == "uq_meeting_share"
        ]
        self.assertEqual(len(uniques), 1)
        self.assertEqual(
            {col.name for col in uniques[0].columns},
            {"meeting_id", "shared_with_loginid"},
        )
        self.assertTrue(table.c.shared_with_loginid.index)
        self.assertEqual(len(table.foreign_keys), 1)

    def test_meeting_response_flags_defaults(self):
        from backend.schemas.meeting import MeetingResponse
        from backend.api.meeting import _meeting_to_response

        base = MeetingResponse(id=1, file_name="a.mp3")
        self.assertFalse(base.is_shared)
        self.assertTrue(base.can_edit)

        m = _meeting()
        m._is_shared = True
        m._can_edit = False
        res = _meeting_to_response(m)
        self.assertTrue(res.is_shared)
        self.assertFalse(res.can_edit)


# ---------------------------------------------------------------------------
# 只读分享访问控制
# ---------------------------------------------------------------------------

class AccessControlTests(unittest.TestCase):
    def _db(self, shared_with=()):
        m = _meeting(owner_loginid="u1")
        shares = [_share(7, lid, sid=i + 1) for i, lid in enumerate(shared_with)]
        return _V2Db(meeting=m, shares=shares)

    def test_owner_and_admin_can_edit_meeting(self):
        from backend.core.access import load_visible_meeting
        from backend.api.meeting import _meeting_to_response

        for user in (
            {"loginid": "u1", "is_admin": False},
            {"loginid": "admin", "is_admin": True},
        ):
            m = asyncio.run(
                load_visible_meeting(self._db(), 7, user, allow_shared=False)
            )
            res = _meeting_to_response(m)
            self.assertFalse(res.is_shared)
            self.assertTrue(res.can_edit)

    def test_shared_user_visible_only_when_allow_shared(self):
        from fastapi import HTTPException
        from backend.core.access import load_visible_meeting
        from backend.api.meeting import _meeting_to_response

        db = self._db(shared_with=["u2"])
        m = asyncio.run(
            load_visible_meeting(
                db, 7, {"loginid": "u2", "is_admin": False}, allow_shared=True
            )
        )
        res = _meeting_to_response(m)
        self.assertTrue(res.is_shared)
        self.assertFalse(res.can_edit)

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                load_visible_meeting(
                    db, 7, {"loginid": "u2", "is_admin": False}, allow_shared=False
                )
            )
        self.assertIn(ctx.exception.status_code, (403, 404))

    def test_stranger_and_missing_meeting_rejected(self):
        from fastapi import HTTPException
        from backend.core.access import load_visible_meeting

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                load_visible_meeting(
                    self._db(shared_with=["u2"]),
                    7,
                    {"loginid": "u3", "is_admin": False},
                    allow_shared=True,
                )
            )
        self.assertIn(ctx.exception.status_code, (403, 404))

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                load_visible_meeting(
                    _V2Db(meeting=None),
                    7,
                    {"loginid": "u1", "is_admin": False},
                    allow_shared=True,
                )
            )
        self.assertEqual(ctx.exception.status_code, 404)


# ---------------------------------------------------------------------------
# AI 智能提取会议信息
# ---------------------------------------------------------------------------

class ExtractInfoTests(unittest.TestCase):
    def test_service_truncates_transcript_and_normalizes_speakers(self):
        from backend.services import meeting_service
        from backend.services import config_service as cs_mod

        transcript = ("H" * 6000) + ("M" * 1500) + ("T" * 2000)
        llm_result = {
            "meeting_topic": " 季度复盘 ",
            "meeting_agenda": "回顾目标",
            "meeting_address": "3F 会议室",
            "speaker_names": ["张三", "李四", "王五", "赵六"],
            "speaker_titles": ["CEO"],
        }
        with patch.object(
            cs_mod.config_service,
            "get_prompt",
            new=AsyncMock(return_value=cs_mod.DEFAULT_PROMPTS["prompt_extract_info"]),
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(return_value=llm_result),
        ) as call_json:
            res = asyncio.run(
                meeting_service.extract_meeting_info(transcript, speaker_cnt=3)
            )

        self.assertEqual(res["meeting_topic"], "季度复盘")
        self.assertEqual(res["meeting_agenda"], "回顾目标")
        self.assertEqual(res["meeting_address"], "3F 会议室")
        self.assertEqual(res["speaker_names"], ["张三", "李四", "王五"])
        self.assertEqual(res["speaker_titles"], ["CEO", "", ""])

        call_json.assert_awaited_once()
        prompt = call_json.await_args.kwargs.get("prompt") or call_json.await_args.args[0]
        self.assertIn("H" * 6000, prompt)
        self.assertIn("T" * 2000, prompt)
        self.assertNotIn("M" * 1500, prompt)
        self.assertTrue(call_json.await_args.kwargs.get("system_message"))

    def test_service_short_transcript_and_missing_fields_padded(self):
        from backend.services import meeting_service
        from backend.services import config_service as cs_mod

        with patch.object(
            cs_mod.config_service,
            "get_prompt",
            new=AsyncMock(return_value=cs_mod.DEFAULT_PROMPTS["prompt_extract_info"]),
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(
                return_value={
                    "speaker_names": None,
                    "speaker_titles": ["CTO"],
                    "extra": "ignored",
                }
            ),
        ) as call_json:
            res = asyncio.run(
                meeting_service.extract_meeting_info("短转写", speaker_cnt=2)
            )

        self.assertEqual(res["speaker_names"], ["", ""])
        self.assertEqual(res["speaker_titles"], ["CTO", ""])
        self.assertEqual(res["meeting_topic"], "")
        self.assertEqual(res["meeting_agenda"], "")
        self.assertEqual(res["meeting_address"], "")
        prompt = call_json.await_args.kwargs.get("prompt") or call_json.await_args.args[0]
        self.assertIn("短转写", prompt)

        with patch.object(
            cs_mod.config_service,
            "get_prompt",
            new=AsyncMock(return_value=cs_mod.DEFAULT_PROMPTS["prompt_extract_info"]),
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(
                return_value={
                    "speaker_names": ["甲"],
                    "speaker_titles": ["乙"],
                }
            ),
        ):
            res0 = asyncio.run(
                meeting_service.extract_meeting_info("短转写", speaker_cnt=0)
            )
        self.assertEqual(res0["speaker_names"], [])
        self.assertEqual(res0["speaker_titles"], [])

    def test_route_returns_prefill_without_overwriting_db_and_audits(self):
        from backend.api import meeting
        from backend.services import meeting_service
        from backend.services import config_service as cs_mod

        m = _meeting(
            status=None,
            transcript_markdown="# 完整转写",
            speaker_cnt=2,
            meeting_topic="旧主题",
        )
        llm_result = {
            "meeting_topic": "新主题",
            "meeting_agenda": "新议题",
            "meeting_address": "新地址",
            "speaker_names": ["张三", "李四"],
            "speaker_titles": ["CEO", "CTO"],
        }
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ) as load, patch.object(
            cs_mod.config_service,
            "get_prompt",
            new=AsyncMock(return_value=cs_mod.DEFAULT_PROMPTS["prompt_extract_info"]),
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(return_value=llm_result),
        ), patch.object(
            meeting, "record_action", new=AsyncMock()
        ) as rec:
            res = asyncio.run(
                meeting.extract_meeting_info(
                    meeting_id=7,
                    request=None,
                    db=AsyncMock(),
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(res["meeting_topic"], "新主题")
        self.assertEqual(res["speaker_names"], ["张三", "李四"])
        # 不直接覆盖数据库字段
        self.assertEqual(m.meeting_topic, "旧主题")
        self.assertEqual(m.meeting_agenda, "旧议题")
        load.assert_awaited_once()
        self.assertFalse(load.await_args.kwargs.get("allow_shared", False))
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.extract_info")
        self.assertEqual(rec.await_args.kwargs["target_id"], "7")

    def test_route_rejects_empty_transcript_with_400(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.services import meeting_service

        m = _meeting(transcript_markdown="   ", speaker_cnt=2)
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(),
        ) as call_json:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.extract_meeting_info(
                        meeting_id=7,
                        request=None,
                        db=AsyncMock(),
                        user_info={"loginid": "u1"},
                    )
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.detail, "转写尚未完成，无法提取会议信息")
        call_json.assert_not_awaited()

    def test_route_rejects_shared_readonly_user(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.services import meeting_service

        db = _V2Db(meeting=_meeting(owner_loginid="u1"), shares=[_share(7, "u2")])
        with patch.object(
            meeting_service.llm_service, "call_json", new=AsyncMock()
        ) as call_json, patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.extract_meeting_info(
                        meeting_id=7,
                        request=None,
                        db=db,
                        user_info={"loginid": "u2", "is_admin": False},
                    )
                )
        self.assertIn(ctx.exception.status_code, (403, 404))
        call_json.assert_not_awaited()


# ---------------------------------------------------------------------------
# 会议纪要历史版本
# ---------------------------------------------------------------------------

class MinutesHistoryTests(unittest.TestCase):
    def test_snapshot_skips_empty_and_unchanged_content(self):
        from backend.services import meeting_service
        from backend.models.meeting import MeetingMinutesHistory

        db = _V2Db()
        m = _meeting(meeting_minutes=None)
        res = asyncio.run(
            meeting_service.snapshot_meeting_minutes(db, m, "llm", None, new_content="# 新")
        )
        self.assertIsNone(res)
        self.assertEqual(len(db.history), 0)

        m2 = _meeting(meeting_minutes="# 相同")
        res2 = asyncio.run(
            meeting_service.snapshot_meeting_minutes(
                db, m2, "manual_edit", "u1", new_content="# 相同"
            )
        )
        self.assertIsNone(res2)
        self.assertEqual(len(db.history), 0)
        self.assertEqual(len(db.added), 0)
        self.assertIsInstance(MeetingMinutesHistory, type)

    def test_snapshot_creates_version_with_metadata(self):
        from backend.services import meeting_service

        db = _V2Db()
        m = _meeting(meeting_minutes="# 旧内容", template_key="周会模板")
        h = asyncio.run(
            meeting_service.snapshot_meeting_minutes(
                db, m, "manual_edit", "u1", new_content="# 新内容"
            )
        )
        self.assertIsNotNone(h)
        self.assertEqual(h.meeting_id, 7)
        self.assertEqual(h.version_no, 1)
        self.assertEqual(h.content, "# 旧内容")
        self.assertEqual(h.source, "manual_edit")
        self.assertEqual(h.created_by, "u1")
        self.assertEqual(h.template_key, "周会模板")
        self.assertEqual(len(db.history), 1)
        self.assertGreaterEqual(db.flushes, 1)

    def test_snapshot_keeps_only_latest_10_versions(self):
        from backend.services import meeting_service

        db = _V2Db()
        m = _meeting(meeting_minutes="# v0")
        for i in range(1, 12):
            asyncio.run(
                meeting_service.snapshot_meeting_minutes(
                    db, m, "manual_edit", "u1", new_content=f"# v{i}"
                )
            )
            m.meeting_minutes = f"# v{i}"

        self.assertEqual(len(db.history), 10)
        versions = sorted(h.version_no for h in db.history)
        self.assertEqual(versions, list(range(2, 12)))
        contents = {h.content for h in db.history}
        self.assertNotIn("# v0", contents)
        self.assertIn("# v10", contents)

    def test_put_minutes_snapshots_old_content_before_overwrite(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _meeting(
            status=MeetingStatus.TRANSCRIBED,
            meeting_minutes="# 旧纪要",
            template_key="标准会议纪要",
        )
        db = _V2Db(meeting=m)
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                meeting.update_minutes(
                    meeting_id=7,
                    body=meeting.MeetingMinutesUpdateRequest(meeting_minutes="# 新纪要"),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(res.meeting_minutes, "# 新纪要")
        self.assertEqual(m.meeting_minutes, "# 新纪要")
        self.assertEqual(len(db.history), 1)
        snap = db.history[0]
        self.assertEqual(snap.content, "# 旧纪要")
        self.assertEqual(snap.source, "manual_edit")
        self.assertEqual(snap.created_by, "u1")
        self.assertEqual(snap.version_no, 1)
        self.assertEqual(snap.template_key, "标准会议纪要")
        self.assertGreaterEqual(db.commits, 1)
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.update_minutes")

    def test_put_transcript_uploaded_advances_to_transcribed_and_clears_error(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _meeting(
            status=MeetingStatus.UPLOADED,
            error_message="上传后遗留错误",
            transcript_markdown="",
        )
        db = _V2Db(meeting=m)
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            asyncio.run(
                meeting.update_transcript(
                    meeting_id=7,
                    body=meeting.MeetingTranscriptUpdateRequest(
                        transcript_markdown="# 手动转写"
                    ),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(m.status, MeetingStatus.TRANSCRIBED)
        self.assertIsNone(m.error_message)
        self.assertGreaterEqual(db.commits, 1)

    def test_put_transcript_blank_content_does_not_advance_status(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _meeting(
            status=MeetingStatus.UPLOADED,
            error_message="保留错误",
            transcript_markdown="",
        )
        db = _V2Db(meeting=m)
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            asyncio.run(
                meeting.update_transcript(
                    meeting_id=7,
                    body=meeting.MeetingTranscriptUpdateRequest(
                        transcript_markdown="   "
                    ),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(m.status, MeetingStatus.UPLOADED)
        self.assertEqual(m.error_message, "保留错误")

    def test_put_minutes_advances_to_ready_from_uploaded_transcribed_or_failed(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        for initial_status in (
            MeetingStatus.UPLOADED,
            MeetingStatus.TRANSCRIBED,
            MeetingStatus.FAILED,
        ):
            with self.subTest(initial=initial_status):
                m = _meeting(
                    status=initial_status,
                    error_message="旧错误",
                    meeting_minutes="",
                )
                db = _V2Db(meeting=m)
                with patch.object(
                    meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
                ), patch.object(meeting, "record_action", new=AsyncMock()):
                    asyncio.run(
                        meeting.update_minutes(
                            meeting_id=7,
                            body=meeting.MeetingMinutesUpdateRequest(
                                meeting_minutes="# 手动纪要"
                            ),
                            request=None,
                            db=db,
                            user_info={"loginid": "u1"},
                        )
                    )

                self.assertEqual(m.status, MeetingStatus.READY)
                self.assertIsNone(m.error_message)

    def test_put_minutes_blank_content_does_not_advance_status(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingStatus

        m = _meeting(
            status=MeetingStatus.TRANSCRIBED,
            error_message="保留错误",
            meeting_minutes="",
        )
        db = _V2Db(meeting=m)
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            asyncio.run(
                meeting.update_minutes(
                    meeting_id=7,
                    body=meeting.MeetingMinutesUpdateRequest(meeting_minutes=""),
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(m.status, MeetingStatus.TRANSCRIBED)
        self.assertEqual(m.error_message, "保留错误")

    def test_worker_minutes_snapshots_before_overwrite(self):
        from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
        from backend.models.meeting import MeetingStatus, MeetingMinutesHistory
        from backend.services import task_queue_service as tq

        task = SimpleNamespace(
            id=3,
            meeting_id=7,
            type=TaskType.GENERATE_MINUTES,
            status=TaskStatus.RUNNING,
            attempts=1,
            max_attempts=3,
            progress=20,
            progress_text="生成中",
            error_message=None,
            locked_by="w",
            locked_at=None,
            next_run_at=None,
        )
        m = _meeting(
            status=MeetingStatus.TRANSCRIBED,
            meeting_minutes="# 旧 LLM 纪要",
            template_key="标准会议纪要",
        )
        state = {"task": task, "meeting": m}

        class FakeTxn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class WorkerSession:
            def __init__(self):
                self.added = []
                self.history = []
                self.commits = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def begin(self):
                return FakeTxn()

            async def get(self, model, ident, **kwargs):
                if model is TaskQueue:
                    return task
                if model is tq.Meeting:
                    return m
                return None

            async def execute(self, stmt):
                text = str(stmt)
                if "meeting_minutes_history" in text:
                    if "max(" in text:
                        return _FakeResult([], scalar_value=0)
                    return _FakeResult([])
                return _FakeResult([])

            def add(self, obj):
                self.added.append(obj)

            async def flush(self):
                pass

            async def commit(self):
                self.commits += 1

            async def delete(self, obj):
                pass

        sessions = []

        def make_session():
            s = WorkerSession()
            sessions.append(s)
            return s

        with patch.object(tq, "AsyncSessionLocal", make_session), patch.object(
            tq, "load_templates", return_value={"标准会议纪要": "模板"}
        ), patch.object(
            tq, "generate_minutes", new=AsyncMock(return_value="# 新 LLM 纪要")
        ):
            asyncio.run(tq._run_minutes(3))

        self.assertEqual(m.meeting_minutes, "# 新 LLM 纪要")
        snapshots = [
            x for s in sessions for x in s.added
            if isinstance(x, MeetingMinutesHistory)
        ]
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].content, "# 旧 LLM 纪要")
        self.assertEqual(snapshots[0].source, "llm")
        self.assertEqual(snapshots[0].version_no, 1)

    def test_restore_snapshots_current_content_and_writes_target(self):
        from backend.api import meeting
        from backend.models.meeting import MeetingMinutesHistory, MeetingStatus

        target = MeetingMinutesHistory(
            id=10,
            meeting_id=7,
            version_no=1,
            template_key="旧模板",
            source="manual_edit",
            content="# 目标版本",
            created_by="u1",
        )
        current = MeetingMinutesHistory(
            id=11,
            meeting_id=7,
            version_no=2,
            template_key="标准会议纪要",
            source="llm",
            content="# 当前内容",
            created_by=None,
        )
        m = _meeting(
            status=MeetingStatus.TRANSCRIBED,
            meeting_minutes="# 当前内容",
            transcript_markdown="# 转写",
        )
        db = _V2Db(meeting=m, history=[target, current])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ) as load, patch.object(meeting, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                meeting.restore_minutes_version(
                    meeting_id=7,
                    history_id=10,
                    request=None,
                    db=db,
                    user_info={"loginid": "u1"},
                )
            )

        self.assertEqual(res.meeting_minutes, "# 目标版本")
        self.assertEqual(m.meeting_minutes, "# 目标版本")
        self.assertEqual(m.status, MeetingStatus.READY)
        self.assertEqual(len(db.history), 3)
        latest = max(db.history, key=lambda h: h.version_no)
        self.assertEqual(latest.version_no, 3)
        self.assertEqual(latest.content, "# 当前内容")
        self.assertEqual(latest.source, "restore")
        self.assertEqual(latest.created_by, "u1")
        load.assert_awaited_once()
        self.assertFalse(load.await_args.kwargs.get("allow_shared", False))
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.restore_minutes")

    def test_restore_missing_history_returns_404(self):
        from fastapi import HTTPException
        from backend.api import meeting

        m = _meeting()
        db = _V2Db(meeting=m, history=[])
        with patch.object(
            meeting, "load_visible_meeting", new=AsyncMock(return_value=m)
        ), patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.restore_minutes_version(
                        meeting_id=7,
                        history_id=99,
                        request=None,
                        db=db,
                        user_info={"loginid": "u1"},
                    )
                )
        self.assertEqual(ctx.exception.status_code, 404)

    def test_shared_user_can_list_history_but_not_restore(self):
        from fastapi import HTTPException
        from backend.api import meeting
        from backend.models.meeting import MeetingMinutesHistory

        m = _meeting(owner_loginid="u1", meeting_minutes="# 当前")
        h2 = MeetingMinutesHistory(
            id=12, meeting_id=7, version_no=2, template_key="T",
            source="manual_edit", content="# v2 内容" * 30, created_by="u1",
        )
        h1 = MeetingMinutesHistory(
            id=11, meeting_id=7, version_no=1, template_key="T",
            source="llm", content="# v1 内容", created_by=None,
        )
        db = _V2Db(meeting=m, users=[_user("u1"), _user("u2")],
                   shares=[_share(7, "u2")], history=[h1, h2])
        shared = {"loginid": "u2", "is_admin": False}

        with patch.object(meeting, "record_action", new=AsyncMock()):
            res = asyncio.run(
                meeting.list_minutes_history(
                    meeting_id=7, db=db, user_info=shared
                )
            )
        items = res["items"]
        self.assertEqual([i["version_no"] for i in items], [2, 1])
        for item in items:
            for key in (
                "id", "version_no", "template_key", "source",
                "created_by", "created_at", "preview", "content",
            ):
                self.assertIn(key, item)
        self.assertEqual(items[0]["content"], "# v2 内容" * 30)
        self.assertTrue(items[0]["preview"].startswith("# v2 内容"))
        self.assertEqual(items[0]["created_at"], h2.created_at.isoformat())

        with patch.object(meeting, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting.restore_minutes_version(
                        meeting_id=7,
                        history_id=11,
                        request=None,
                        db=db,
                        user_info=shared,
                    )
                )
        self.assertIn(ctx.exception.status_code, (403, 404))
        self.assertEqual(m.meeting_minutes, "# 当前")
        self.assertEqual(len(db.history), 2)


# ---------------------------------------------------------------------------
# 会议只读分享 / 协作
# ---------------------------------------------------------------------------

class ShareManagementTests(unittest.TestCase):
    def test_share_candidates_filters_active_excludes_self_and_escapes_like(self):
        from backend.api import meeting

        db = _V2Db(
            users=[
                _user("u1", "自己", "研发部"),
                _user("u2", "张三", "研发部"),
                _user("u3", "张%三", "市场部"),
                _user("u4", "离职", "研发部", is_active=False),
                _user("u5", "李四", "财务部"),
            ]
        )
        res = asyncio.run(
            meeting.list_share_candidates(
                keyword=None, db=db, user_info={"loginid": "u1"}
            )
        )
        lids = [i["loginid"] for i in res["items"]]
        self.assertNotIn("u1", lids)
        self.assertNotIn("u4", lids)
        self.assertEqual(lids, ["u2", "u3", "u5"])
        for item in res["items"]:
            self.assertEqual(set(item.keys()), {"loginid", "name", "department"})
        stmt_text = str(db.statements[0])
        self.assertIn("is_active", stmt_text)
        self.assertIn("LIMIT", stmt_text.upper())

        db2 = _V2Db(
            users=[
                _user("u1", "自己", "研发部"),
                _user("u2", "张三", "研发部"),
                _user("u3", "张%三", "市场部"),
            ]
        )
        res2 = asyncio.run(
            meeting.list_share_candidates(
                keyword="张%", db=db2, user_info={"loginid": "u1"}
            )
        )
        self.assertEqual([i["loginid"] for i in res2["items"]], ["u3"])
        params = db2.statements[0].compile().params
        self.assertTrue(any("\\%" in str(v) for v in params.values()))

    def test_add_share_skips_owner_dedupes_and_is_idempotent(self):
        from backend.api import meeting

        m = _meeting(owner_loginid="u1")
        db = _V2Db(
            meeting=m,
            users=[
                _user("u1", "归属人", "研发部"),
                _user("u2", "张三", "研发部"),
            ],
        )
        user_info = {"loginid": "u1", "is_admin": False}
        with patch.object(meeting, "record_action", new=AsyncMock()) as rec:
            res = asyncio.run(
                meeting.add_meeting_shares(
                    meeting_id=7,
                    body=meeting.MeetingShareRequest(loginids=["u2", "u2", "u1"]),
                    request=None,
                    db=db,
                    user_info=user_info,
                )
            )
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["loginid"], "u2")
        self.assertEqual(res["items"][0]["name"], "张三")
        self.assertEqual(res["items"][0]["department"], "研发部")
        self.assertEqual(len(db.shares), 1)
        self.assertEqual(db.shares[0].shared_by_loginid, "u1")
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "meeting.share")

        # 幂等：重复分享不新增行
        with patch.object(meeting, "record_action", new=AsyncMock()):
            res2 = asyncio.run(
                meeting.add_meeting_shares(
                    meeting_id=7,
                    body=meeting.MeetingShareRequest(loginids=["u2"]),
                    request=None,
                    db=db,
                    user_info=user_info,
                )
            )
        self.assertEqual(len(db.shares), 1)
        self.assertEqual(len(res2["items"]), 1)

        # 查询分享列表
        res_list = asyncio.run(
            meeting.get_meeting_shares(
                meeting_id=7, db=db, user_info=user_info
            )
        )
        self.assertEqual(len(res_list["items"]), 1)
        self.assertEqual(res_list["items"][0]["name"], "张三")
        self.assertEqual(res_list["items"][0]["department"], "研发部")

        # 移除分享
        with patch.object(meeting, "record_action", new=AsyncMock()) as rec_del:
            res_del = asyncio.run(
                meeting.remove_meeting_share(
                    meeting_id=7,
                    loginid="u2",
                    request=None,
                    db=db,
                    user_info=user_info,
                )
            )
        self.assertTrue(res_del["success"])
        self.assertEqual(len(db.shares), 0)
        self.assertEqual(rec_del.await_args.kwargs["action"], "meeting.unshare")

    def test_add_share_rejects_unknown_or_disabled_targets(self):
        from fastapi import HTTPException
        from backend.api import meeting

        db = _V2Db(
            meeting=_meeting(owner_loginid="u1"),
            users=[
                _user("u1", "归属人"),
                _user("u2", "张三"),
                _user("u3", "离职", is_active=False),
            ],
        )
        for loginids in (["u2", "ghost"], ["u3"]):
            with patch.object(meeting, "record_action", new=AsyncMock()) as rec:
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(
                        meeting.add_meeting_shares(
                            meeting_id=7,
                            body=meeting.MeetingShareRequest(loginids=loginids),
                            request=None,
                            db=db,
                            user_info={"loginid": "u1", "is_admin": False},
                        )
                    )
            self.assertEqual(ctx.exception.status_code, 400)
            rec.assert_not_awaited()
            self.assertEqual(len(db.shares), 0)

    def test_shared_user_cannot_manage_shares(self):
        from fastapi import HTTPException
        from backend.api import meeting

        db = _V2Db(
            meeting=_meeting(owner_loginid="u1"),
            users=[_user("u1"), _user("u2"), _user("u3")],
            shares=[_share(7, "u2")],
        )
        shared = {"loginid": "u2", "is_admin": False}
        calls = [
            lambda: meeting.get_meeting_shares(
                meeting_id=7, db=db, user_info=shared
            ),
            lambda: meeting.add_meeting_shares(
                meeting_id=7,
                body=meeting.MeetingShareRequest(loginids=["u3"]),
                request=None,
                db=db,
                user_info=shared,
            ),
            lambda: meeting.remove_meeting_share(
                meeting_id=7,
                loginid="u2",
                request=None,
                db=db,
                user_info=shared,
            ),
        ]
        for fn in calls:
            with patch.object(meeting, "record_action", new=AsyncMock()):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(fn())
            self.assertIn(ctx.exception.status_code, (403, 404))
        self.assertEqual(len(db.shares), 1)


class SharedReadAccessTests(unittest.TestCase):
    def _db(self, shared=True, **meeting_overrides):
        m = _meeting(owner_loginid="u1", **meeting_overrides)
        shares = [_share(7, "u2")] if shared else []
        return _V2Db(
            meeting=m,
            users=[_user("u1", "归属人"), _user("u2", "只读同事")],
            shares=shares,
            history=[],
        )

    def test_shared_user_can_read_detail_transcript_play_history_task_export(self):
        from backend.api import meeting as meeting_api
        from backend.api import transcript as transcript_api

        shared = {"loginid": "u2", "is_admin": False}

        # 详情
        db = self._db()
        res = asyncio.run(
            meeting_api.get_meeting(meeting_id=7, db=db, user_info=shared)
        )
        self.assertTrue(res.is_shared)
        self.assertFalse(res.can_edit)

        # 转写
        db = self._db()
        tr = asyncio.run(
            transcript_api.get_transcript(meeting_id=7, db=db, user_info=shared)
        )
        self.assertEqual(tr.meeting_id, 7)
        self.assertEqual(tr.transcript_markdown, "# 转写全文")

        # 播放票据
        db = self._db()
        play = asyncio.run(
            meeting_api.get_play_url(meeting_id=7, db=db, user_info=shared)
        )
        ticket = play["play_url"].split("ticket=", 1)[1]
        payload = meeting_api._verify_audio_ticket(ticket, 7)
        self.assertEqual(payload["loginid"], "u2")

        # 历史版本列表
        db = self._db()
        hist = asyncio.run(
            meeting_api.list_minutes_history(
                meeting_id=7, db=db, user_info=shared
            )
        )
        self.assertIn("items", hist)

        # 任务进度
        db = self._db()
        task = SimpleNamespace(
            id=5,
            type=SimpleNamespace(value="transcribe"),
            status=SimpleNamespace(value="running"),
            progress=50,
            progress_text="转写中",
            attempts=1,
            max_attempts=3,
            error_message=None,
            created_at=None,
            updated_at=None,
        )
        with patch.object(
            meeting_api.task_queue_service,
            "get_latest_for_meeting",
            new=AsyncMock(return_value=task),
        ):
            task_res = asyncio.run(
                meeting_api.get_latest_task(
                    meeting_id=7, db=db, user_info=shared
                )
            )
        self.assertEqual(task_res["status"], "running")

        # 导出 Word（pandoc 用 mock 避免依赖）
        db = self._db()
        with patch.object(
            meeting_api, "_pandoc_md_to_bytes", return_value=b"docx-bytes"
        ):
            resp = asyncio.run(
                meeting_api.export_docx(
                    meeting_id=7, db=db, user_info=shared
                )
            )
        self.assertEqual(
            resp.media_type,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def test_shared_user_audio_stream_allowed_and_revoked_ticket_rejected(self):
        from fastapi import HTTPException
        from backend.api import meeting as meeting_api

        shared = {"loginid": "u2", "is_admin": False}
        ticket = meeting_api._issue_audio_ticket(7, "u2", ttl=3600)

        class FakeObj:
            def __init__(self):
                self.closed = False
                self.released = False

            def read(self, size=-1):
                data = getattr(self, "_data", b"audio-bytes")
                self._data = b""
                return data

            def close(self):
                self.closed = True

            def release_conn(self):
                self.released = True

        obj = FakeObj()
        db = self._db()
        with patch.object(
            meeting_api.oss_service,
            "stat_file",
            new=AsyncMock(return_value={"size": 11, "content_type": "audio/mpeg"}),
        ), patch.object(
            meeting_api.oss_service,
            "get_file_range",
            new=AsyncMock(return_value=obj),
        ) as get_range:
            resp = asyncio.run(
                meeting_api.stream_meeting_audio(
                    meeting_id=7,
                    ticket=ticket,
                    range_header=None,
                    db=db,
                )
            )
            chunks = asyncio.run(_collect_stream(resp))
        self.assertEqual(chunks, b"audio-bytes")
        get_range.assert_awaited_once()
        self.assertTrue(obj.closed)
        self.assertTrue(obj.released)

        # 分享被撤销后，旧票据立即不可读
        review_db = self._db(shared=False)
        with patch.object(
            meeting_api.oss_service,
            "stat_file",
            new=AsyncMock(),
        ) as stat_file:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting_api.stream_meeting_audio(
                        meeting_id=7,
                        ticket=ticket,
                        range_header=None,
                        db=review_db,
                    )
                )
        self.assertIn(ctx.exception.status_code, (403, 404))
        stat_file.assert_not_awaited()

    def test_shared_user_rejected_from_all_write_endpoints(self):
        from fastapi import HTTPException
        from backend.api import meeting as meeting_api
        from backend.schemas.meeting import (
            MeetingMinutesRequest,
            MeetingMinutesUpdateRequest,
            MeetingTranscriptUpdateRequest,
        )

        shared = {"loginid": "u2", "is_admin": False}
        calls = []

        def with_db(fn):
            db = self._db()
            return fn(db)

        calls.append(
            lambda: with_db(
                lambda db: meeting_api.update_transcript(
                    meeting_id=7,
                    body=MeetingTranscriptUpdateRequest(transcript_markdown="改"),
                    request=None,
                    db=db,
                    user_info=shared,
                )
            )
        )
        calls.append(
            lambda: with_db(
                lambda db: meeting_api.update_minutes(
                    meeting_id=7,
                    body=MeetingMinutesUpdateRequest(meeting_minutes="改"),
                    request=None,
                    db=db,
                    user_info=shared,
                )
            )
        )
        calls.append(
            lambda: with_db(
                lambda db: meeting_api.delete_meeting_audio(
                    meeting_id=7, request=None, db=db, user_info=shared
                )
            )
        )
        calls.append(
            lambda: with_db(
                lambda db: meeting_api.cancel_meeting_task(
                    meeting_id=7, request=None, db=db, user_info=shared
                )
            )
        )
        calls.append(
            lambda: with_db(
                lambda db: meeting_api.delete_meeting(
                    meeting_id=7, request=None, db=db, user_info=shared
                )
            )
        )
        calls.append(
            lambda: with_db(
                lambda db: meeting_api.retranscribe_meeting(
                    meeting_id=7, request=None, db=db, user_info=shared
                )
            )
        )
        calls.append(
            lambda: with_db(
                lambda db: meeting_api.generate_meeting_minutes(
                    meeting_id=7,
                    body=MeetingMinutesRequest(
                        meeting_time="t",
                        meeting_topic="topic",
                        template_key="标准会议纪要",
                    ),
                    request=None,
                    db=db,
                    user_info=shared,
                )
            )
        )

        for fn in calls:
            with patch.object(meeting_api, "record_action", new=AsyncMock()), patch.object(
                meeting_api.oss_service, "delete_file", new=AsyncMock()
            ) as delete_file:
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(fn())
            self.assertIn(ctx.exception.status_code, (403, 404))
            delete_file.assert_not_awaited()


class SharedWriteIsolationExtraTests(unittest.TestCase):
    def test_shared_user_cannot_extract_or_restore(self):
        from fastapi import HTTPException
        from backend.api import meeting as meeting_api

        shared = {"loginid": "u2", "is_admin": False}
        m = _meeting(owner_loginid="u1")
        db = _V2Db(
            meeting=m,
            users=[_user("u1"), _user("u2")],
            shares=[_share(7, "u2")],
            history=[],
        )
        with patch.object(meeting_api, "record_action", new=AsyncMock()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    meeting_api.extract_meeting_info(
                        meeting_id=7, request=None, db=db, user_info=shared
                    )
                )
            self.assertIn(ctx.exception.status_code, (403, 404))

            with self.assertRaises(HTTPException) as ctx2:
                asyncio.run(
                    meeting_api.restore_minutes_version(
                        meeting_id=7,
                        history_id=1,
                        request=None,
                        db=db,
                        user_info=shared,
                    )
                )
            self.assertIn(ctx2.exception.status_code, (403, 404))


class MeetingListSharedTests(unittest.TestCase):
    def test_list_marks_owned_and_shared_meetings(self):
        from backend.api import meeting as meeting_api

        own = _meeting(
            id=1, owner_loginid="u1", created_at=datetime(2026, 1, 2),
            transcript_markdown="t", meeting_minutes="m", speaker_cnt=0,
        )
        shared_m = _meeting(
            id=2, owner_loginid="u3", created_at=datetime(2026, 1, 3),
            transcript_markdown="t", meeting_minutes="m", speaker_cnt=0,
        )
        other = _meeting(
            id=3, owner_loginid="u4", created_at=datetime(2026, 1, 4),
            transcript_markdown="t", meeting_minutes="m", speaker_cnt=0,
        )
        db = _ListDb(
            meetings=[own, shared_m, other],
            shares=[(2, "u1")],
            loginid="u1",
        )
        res = asyncio.run(
            meeting_api.list_meetings(
                page=1,
                page_size=20,
                keyword=None,
                status_filter=None,
                date_from=None,
                date_to=None,
                owner=None,
                db=db,
                user_info={"loginid": "u1", "is_admin": False},
            )
        )
        by_id = {i.id: i for i in res.items}
        self.assertEqual(set(by_id), {1, 2})
        self.assertFalse(by_id[1].is_shared)
        self.assertTrue(by_id[1].can_edit)
        self.assertTrue(by_id[2].is_shared)
        self.assertFalse(by_id[2].can_edit)
        self.assertEqual(res.total, 2)

    def test_admin_list_sees_all_can_edit(self):
        from backend.api import meeting as meeting_api

        m1 = _meeting(id=1, owner_loginid="u1", created_at=datetime(2026, 1, 2),
                      speaker_cnt=0)
        m2 = _meeting(id=2, owner_loginid="u2", created_at=datetime(2026, 1, 3),
                      speaker_cnt=0)
        db = _ListDb(meetings=[m1, m2], shares=[], loginid="admin", is_admin=True)
        res = asyncio.run(
            meeting_api.list_meetings(
                page=1,
                page_size=20,
                keyword=None,
                status_filter=None,
                date_from=None,
                date_to=None,
                owner=None,
                db=db,
                user_info={"loginid": "admin", "is_admin": True},
            )
        )
        self.assertEqual({i.id for i in res.items}, {1, 2})
        for item in res.items:
            self.assertFalse(item.is_shared)
            self.assertTrue(item.can_edit)


class _ListDb:
    def __init__(self, meetings, shares, loginid, is_admin=False):
        self.meetings = list(meetings)
        self.shares = list(shares)  # (meeting_id, shared_with)
        self.loginid = loginid
        self.is_admin = is_admin
        self.statements = []

    def _visible(self):
        if self.is_admin:
            return list(self.meetings)
        shared_ids = {mid for mid, lid in self.shares if lid == self.loginid}
        return [
            m for m in self.meetings
            if m.owner_loginid == self.loginid or m.id in shared_ids
        ]

    async def execute(self, stmt):
        self.statements.append(stmt)
        text = str(stmt)
        if "count(" in text:
            return _FakeResult([], scalar_value=len(self._visible()))
        if text.lstrip().startswith("SELECT meeting_shares"):
            return _FakeResult(
                [mid for mid, lid in self.shares if lid == self.loginid]
            )
        if "FROM meetings" in text:
            items = sorted(
                self._visible(),
                key=lambda m: m.created_at or datetime.min,
                reverse=True,
            )
            return _FakeResult(items)
        return _FakeResult([])


async def _collect_stream(resp):
    chunks = []
    async for chunk in resp.body_iterator:
        chunks.append(chunk)
    return b"".join(chunks)


class DeleteMeetingCleanupTests(unittest.TestCase):
    def test_delete_meeting_removes_history_and_shares_before_meeting(self):
        from backend.api import meeting as meeting_api
        from backend.models.meeting import MeetingMinutesHistory

        m = _meeting(owner_loginid="u1", oss_object_key="meetings/a.mp3")
        db = _V2Db(
            meeting=m,
            users=[_user("u1"), _user("u2")],
            shares=[_share(7, "u2")],
            history=[
                MeetingMinutesHistory(
                    id=1, meeting_id=7, version_no=1, source="manual_edit",
                    content="# 旧",
                )
            ],
        )
        original_delete = db.delete

        async def tracking_delete(obj):
            db.ops.append(("delete_meeting", obj))
            await original_delete(obj)

        db.delete = tracking_delete
        with patch.object(
            meeting_api, "record_action", new=AsyncMock()
        ), patch.object(
            meeting_api.oss_service, "delete_file", new=AsyncMock(return_value=True)
        ) as delete_file:
            res = asyncio.run(
                meeting_api.delete_meeting(
                    meeting_id=7,
                    request=None,
                    db=db,
                    user_info={"loginid": "u1", "is_admin": False},
                )
            )

        self.assertEqual(res, {"success": True})
        self.assertEqual(db.history, [])
        self.assertEqual(db.shares, [])
        self.assertEqual(db.deleted, [m])
        delete_file.assert_awaited_once_with("meetings/a.mp3")
        kinds = [op[0] for op in db.ops]
        self.assertIn("delete_history", kinds)
        self.assertIn("delete_share", kinds)
        self.assertIn("delete_tasks", kinds)
        self.assertEqual(kinds[-1], "delete_meeting")
        self.assertLess(kinds.index("delete_history"), kinds.index("delete_meeting"))
        self.assertLess(kinds.index("delete_share"), kinds.index("delete_meeting"))


# ---------------------------------------------------------------------------
# 路由注册与审计跳过
# ---------------------------------------------------------------------------

class V2RouteAndAuditTests(unittest.TestCase):
    def test_static_share_candidates_route_before_meeting_id(self):
        from backend.api import meeting

        paths = [getattr(r, "path", "") for r in meeting.router.routes]
        self.assertIn("/meetings/share-candidates", paths)
        self.assertLess(
            paths.index("/meetings/share-candidates"),
            paths.index("/meetings/{meeting_id}"),
        )
        for expected in (
            "/meetings/{meeting_id}/extract-info",
            "/meetings/{meeting_id}/shares",
            "/meetings/{meeting_id}/shares/{loginid}",
            "/meetings/{meeting_id}/minutes/history",
            "/meetings/{meeting_id}/minutes/history/{history_id}/restore",
        ):
            self.assertIn(expected, paths)

    def test_new_manual_audit_routes_skip_middleware(self):
        from starlette.requests import Request
        from starlette.responses import JSONResponse
        from backend.middleware import audit_middleware as am

        routes = [
            ("POST", "/api/v1/meetings/7/extract-info"),
            ("POST", "/api/v1/meetings/7/minutes/history/3/restore"),
            ("POST", "/api/v1/meetings/7/shares"),
            ("DELETE", "/api/v1/meetings/7/shares/u2"),
        ]

        async def call_next(_request):
            return JSONResponse({"success": True})

        for method, path in routes:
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


# ---------------------------------------------------------------------------
# Prompt 提示词在线配置
# ---------------------------------------------------------------------------

class _FakeSettingsSession:
    """覆盖 config_service 对 system_settings 的读写操作"""

    def __init__(self, store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        text = str(stmt)
        params = stmt.compile().params
        keys = {v for v in _flat_param_values(params) if isinstance(v, str)}
        if text.lstrip().upper().startswith("DELETE"):
            deleted = [k for k in list(self.store) if not keys or k in keys]
            for k in deleted:
                self.store.pop(k, None)
            return _FakeResult([], scalar_value=len(deleted))
        if keys:
            return _FakeResult([self.store[k] for k in self.store if k in keys])
        return _FakeResult(list(self.store.values()))

    def add(self, obj):
        self.store[obj.key] = obj

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


class PromptRenderTests(unittest.TestCase):
    def test_render_prompt_template_keeps_json_and_unknown_placeholders(self):
        from backend.services import meeting_service

        template = (
            '输出 {"meeting_topic": "", "items": [{"a": 1}]}\n'
            "转写：{transcript}\n说话人数：{speaker_cnt}\n未知：{unknown}"
        )
        out = meeting_service.render_prompt_template(
            template, {"transcript": "大家好", "speaker_cnt": "2"}
        )
        self.assertIn('{"meeting_topic": "", "items": [{"a": 1}]}', out)
        self.assertIn("转写：大家好", out)
        self.assertIn("说话人数：2", out)
        self.assertIn("未知：{unknown}", out)

    def test_build_minutes_prompt_uses_safe_placeholder_rendering(self):
        from backend.models.system_settings import SystemSettings
        from backend.services import meeting_service
        from backend.services import config_service as cs_mod

        store = {
            "prompt_meeting_minutes_system": SystemSettings(
                key="prompt_meeting_minutes_system", value="自定义纪要系统"
            ),
            "prompt_meeting_minutes_user": SystemSettings(
                key="prompt_meeting_minutes_user",
                value='模板 {"meeting_topic": ""}\n{filled_template}\n{transcript}\n{unknown}',
            ),
        }
        with patch.object(
            cs_mod, "AsyncSessionLocal", new=lambda: _FakeSettingsSession(store)
        ):
            system_message, user_prompt = asyncio.run(
                meeting_service.build_minutes_prompt(
                    meeting_time="2026-01-01",
                    meeting_topic="主题",
                    meeting_agenda="议题",
                    meeting_address="地址",
                    speaker_map="说话人0 -> 张三",
                    filled_template="# 已填模板",
                    transcript="完整转写",
                )
            )
        self.assertEqual(system_message, "自定义纪要系统")
        self.assertIn('{"meeting_topic": ""}', user_prompt)
        self.assertIn("# 已填模板", user_prompt)
        self.assertIn("完整转写", user_prompt)
        self.assertIn("{unknown}", user_prompt)


class SettingsPromptTests(unittest.TestCase):
    def _call(self, store, fn):
        from backend.services import config_service as cs_mod

        with patch.object(
            cs_mod, "AsyncSessionLocal", new=lambda: _FakeSettingsSession(store)
        ):
            return asyncio.run(fn())

    def test_get_prompts_returns_two_default_prompts(self):
        from backend.api import settings as settings_api

        res = self._call({}, settings_api.get_prompts)
        prompts = res["prompts"]
        self.assertEqual(
            [p["key"] for p in prompts],
            ["prompt_meeting_minutes", "prompt_extract_info"],
        )
        by_key = {p["key"]: p for p in prompts}
        for p in prompts:
            for field in (
                "key",
                "label",
                "description",
                "placeholders",
                "system_prompt",
                "user_prompt",
                "is_custom",
            ):
                self.assertIn(field, p)
            self.assertFalse(p["is_custom"])
        extract = by_key["prompt_extract_info"]
        self.assertTrue(extract["label"])
        self.assertIn("{transcript}", extract["user_prompt"])
        self.assertIn("{speaker_cnt}", extract["user_prompt"])
        self.assertIn("{transcript}", extract["placeholders"])
        self.assertIn("{speaker_cnt}", extract["placeholders"])
        minutes = by_key["prompt_meeting_minutes"]
        self.assertEqual(
            minutes["placeholders"],
            [
                "{meeting_time}",
                "{meeting_topic}",
                "{meeting_agenda}",
                "{meeting_address}",
                "{speaker_map}",
                "{filled_template}",
                "{transcript}",
            ],
        )

    def test_put_prompt_rejects_invalid_key_with_404(self):
        from fastapi import HTTPException
        from backend.api import settings as settings_api

        body = settings_api.PromptUpdateRequest(
            system_prompt="sys", user_prompt="usr"
        )

        async def run():
            return await settings_api.update_prompt(
                prompt_key="not_exists",
                body=body,
                request=None,
                user_info={"loginid": "admin", "is_admin": True},
            )

        with self.assertRaises(HTTPException) as ctx:
            self._call({}, run)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_put_prompt_rejects_empty_user_prompt_with_400(self):
        from fastapi import HTTPException
        from backend.api import settings as settings_api

        body = settings_api.PromptUpdateRequest(
            system_prompt="sys", user_prompt="   "
        )

        async def run():
            return await settings_api.update_prompt(
                prompt_key="prompt_extract_info",
                body=body,
                request=None,
                user_info={"loginid": "admin", "is_admin": True},
            )

        with self.assertRaises(HTTPException) as ctx:
            self._call({}, run)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_put_prompt_saves_custom_values_and_audits(self):
        from backend.api import settings as settings_api

        store = {}
        body = settings_api.PromptUpdateRequest(
            system_prompt="自定义系统提示词",
            user_prompt="自定义：{speaker_cnt} {transcript}",
        )

        async def run():
            with patch.object(
                settings_api, "record_action", new=AsyncMock()
            ) as rec:
                res = await settings_api.update_prompt(
                    prompt_key="prompt_extract_info",
                    body=body,
                    request=None,
                    user_info={"loginid": "admin", "is_admin": True},
                )
                return res, rec

        res, rec = self._call(store, run)
        self.assertEqual(store["prompt_extract_info_system"].value, "自定义系统提示词")
        self.assertEqual(
            store["prompt_extract_info_user"].value,
            "自定义：{speaker_cnt} {transcript}",
        )
        self.assertTrue(res["is_custom"])
        self.assertEqual(res["system_prompt"], "自定义系统提示词")
        self.assertEqual(res["user_prompt"], "自定义：{speaker_cnt} {transcript}")
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "settings.update_prompt")
        self.assertEqual(rec.await_args.kwargs["target_id"], "prompt_extract_info")

    def test_reset_prompt_removes_custom_rows_and_audits(self):
        from backend.api import settings as settings_api
        from backend.models.system_settings import SystemSettings

        store = {
            "prompt_extract_info_system": SystemSettings(
                key="prompt_extract_info_system", value="自定义系统提示词"
            ),
            "prompt_extract_info_user": SystemSettings(
                key="prompt_extract_info_user", value="自定义 {transcript}"
            ),
        }

        async def run():
            with patch.object(
                settings_api, "record_action", new=AsyncMock()
            ) as rec:
                res = await settings_api.reset_prompt(
                    prompt_key="prompt_extract_info",
                    request=None,
                    user_info={"loginid": "admin", "is_admin": True},
                )
                return res, rec

        res, rec = self._call(store, run)
        self.assertNotIn("prompt_extract_info_system", store)
        self.assertNotIn("prompt_extract_info_user", store)
        self.assertFalse(res["is_custom"])
        self.assertEqual(res["key"], "prompt_extract_info")
        self.assertIn("{transcript}", res["user_prompt"])
        rec.assert_awaited_once()
        self.assertEqual(rec.await_args.kwargs["action"], "settings.reset_prompt")
        self.assertEqual(rec.await_args.kwargs["target_id"], "prompt_extract_info")

    def test_reset_prompt_rejects_invalid_key_with_404(self):
        from fastapi import HTTPException
        from backend.api import settings as settings_api

        async def run():
            return await settings_api.reset_prompt(
                prompt_key="not_exists",
                request=None,
                user_info={"loginid": "admin", "is_admin": True},
            )

        with self.assertRaises(HTTPException) as ctx:
            self._call({}, run)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_extract_meeting_info_uses_database_custom_prompt(self):
        from backend.models.system_settings import SystemSettings
        from backend.services import meeting_service
        from backend.services import config_service as cs_mod

        store = {
            "prompt_extract_info_system": SystemSettings(
                key="prompt_extract_info_system", value="数据库自定义系统提示"
            ),
            "prompt_extract_info_user": SystemSettings(
                key="prompt_extract_info_user",
                value=(
                    '返回 {"meeting_topic": ""}；说话人数={speaker_cnt}；'
                    "转写={transcript}；{unknown}"
                ),
            ),
        }
        with patch.object(
            cs_mod, "AsyncSessionLocal", new=lambda: _FakeSettingsSession(store)
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(return_value={"meeting_topic": "新主题"}),
        ) as call_json:
            res = asyncio.run(
                meeting_service.extract_meeting_info("这是转写内容", speaker_cnt=3)
            )

        self.assertEqual(res["meeting_topic"], "新主题")
        kwargs = call_json.await_args.kwargs
        self.assertEqual(kwargs["system_message"], "数据库自定义系统提示")
        self.assertIn('{"meeting_topic": ""}', kwargs["prompt"])
        self.assertIn("说话人数=3", kwargs["prompt"])
        self.assertIn("转写=这是转写内容", kwargs["prompt"])
        self.assertIn("{unknown}", kwargs["prompt"])

    def test_extract_meeting_info_respects_empty_custom_system_prompt(self):
        from backend.models.system_settings import SystemSettings
        from backend.services import meeting_service
        from backend.services import config_service as cs_mod

        store = {
            "prompt_extract_info_system": SystemSettings(
                key="prompt_extract_info_system", value=""
            ),
        }
        with patch.object(
            cs_mod, "AsyncSessionLocal", new=lambda: _FakeSettingsSession(store)
        ), patch.object(
            meeting_service.llm_service,
            "call_json",
            new=AsyncMock(return_value={}),
        ) as call_json:
            asyncio.run(meeting_service.extract_meeting_info("转写", speaker_cnt=0))

        self.assertEqual(call_json.await_args.kwargs["system_message"], "")

    def test_prompt_audit_routes_skip_middleware(self):
        from starlette.requests import Request
        from starlette.responses import JSONResponse
        from backend.middleware import audit_middleware as am

        routes = [
            ("PUT", "/api/v1/settings/prompts/prompt_extract_info"),
            ("POST", "/api/v1/settings/prompts/prompt_extract_info/reset"),
        ]

        async def call_next(_request):
            return JSONResponse({"success": True})

        for method, path in routes:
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


if __name__ == "__main__":
    unittest.main()
