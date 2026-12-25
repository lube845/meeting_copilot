"""
错误追踪服务

职责：
- 生成用户可读的错误追踪编号 ERR-YYYYMMDD-XXXXXX
- 把技术异常转成不含堆栈/SQL/内网地址的人话提示
- 独立 AsyncSession 写入 error_logs（失败不影响主流程）
- 清理过期错误日志
"""
from __future__ import annotations

import asyncio
import secrets
import string
from datetime import timedelta
from typing import Any, Optional

from loguru import logger
from sqlalchemy import delete

from backend.core.database import AsyncSessionLocal
from backend.core.datetime_utils import get_current_time
from backend.models.error_log import ErrorLog
from backend.services.audit_service import _sanitize


_CODE_ALPHABET = string.ascii_uppercase + string.digits
_CODE_RANDOM_LEN = 6


def generate_error_code() -> str:
    """生成 ERR-YYYYMMDD-XXXXXX 格式的追踪编号"""
    date_part = get_current_time().strftime("%Y%m%d")
    random_part = "".join(
        secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_RANDOM_LEN)
    )
    return f"ERR-{date_part}-{random_part}"


def _source_kind(source: str, raw_lower: str, exc: Optional[BaseException]) -> str:
    """粗略判断错误来自转写 / 大模型 / 通用请求"""
    src = (source or "").lower()
    if src:
        if "transcribe" in src or "asr" in src:
            return "transcribe"
        if "minutes" in src or "llm" in src:
            return "minutes"
        return "generic"
    if "transcribe" in raw_lower or "asr" in raw_lower or "转写" in raw_lower:
        return "transcribe"
    if (
        "minutes" in raw_lower
        or "llm" in raw_lower
        or "大模型" in raw_lower
        or "纪要" in raw_lower
    ):
        return "minutes"
    return "generic"


def _is_timeout(raw_lower: str, exc: Optional[BaseException]) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    if exc is not None and "timeout" in type(exc).__name__.lower():
        return True
    return (
        "timeout" in raw_lower
        or "timed out" in raw_lower
        or "超时" in raw_lower
    )


def _is_connection_error(raw_lower: str, exc: Optional[BaseException]) -> bool:
    if isinstance(exc, ConnectionError):
        return True
    if exc is not None and any(
        token in type(exc).__name__.lower()
        for token in ("connect", "unreachable")
    ):
        return True
    return any(
        keyword in raw_lower
        for keyword in (
            "connection refused",
            "connection reset",
            "connection error",
            "connecterror",
            "connect error",
            "unreachable",
            "name or service not known",
            "no route to host",
            "network is unreachable",
            "max retries exceeded",
            "broken pipe",
            "reset by peer",
            "eof occurred",
            "failed to establish a new connection",
        )
    )


def _is_database_error(raw_lower: str, exc: Optional[BaseException]) -> bool:
    if exc is not None:
        module = type(exc).__module__.lower()
        if any(k in module for k in ("sqlalchemy", "pymysql", "aiomysql", "mysql", "sqlite")):
            return True
    return any(
        keyword in raw_lower
        for keyword in (
            "sqlalchemy",
            "pymysql",
            "aiomysql",
            "mysql",
            "sqlite",
            "database",
            "operationalerror",
            "integrityerror",
            "dataerror",
            "deadlock",
            "duplicate entry",
            "1406",
            "syntax error",
        )
    )


def humanize_error(
    raw_message: str,
    source: str = "",
    exc: Optional[BaseException] = None,
) -> str:
    """把技术异常转成简洁人话，保证不含堆栈、SQL、内网 IP/端口或 URL"""
    raw = raw_message or ""
    raw_lower = raw.lower()
    kind = _source_kind(source, raw_lower, exc)

    if _is_timeout(raw_lower, exc):
        if kind == "transcribe":
            return "转写服务超时"
        if kind == "minutes":
            return "大模型生成超时"
        return "请求超时，请稍后重试"

    if _is_connection_error(raw_lower, exc):
        if kind == "transcribe":
            return "转写服务暂时不可达"
        if kind == "minutes":
            return "大模型服务暂时不可达"
        return "服务暂时不可达，请稍后重试"

    if _is_database_error(raw_lower, exc):
        return "系统数据处理异常"

    return "系统处理异常，请稍后重试"


async def record_error(
    *,
    source: str,
    category: str,
    actor_loginid: Optional[str] = None,
    status_code: Optional[int] = None,
    meeting_id: Optional[int] = None,
    task_id: Optional[int] = None,
    exception_type: Optional[str] = None,
    exception_message: Optional[str] = None,
    user_message: Optional[str] = None,
    stack_trace: Optional[str] = None,
    request_summary: Optional[Any] = None,
    is_final: bool = True,
    error_code: Optional[str] = None,
) -> str:
    """写入一条错误追踪记录，始终返回 error_code（写库失败也不抛出）"""
    code = error_code or generate_error_code()
    try:
        sanitized_summary = (
            _sanitize(request_summary) if request_summary is not None else None
        )
        row = ErrorLog(
            error_code=code,
            actor_loginid=(actor_loginid or None) and str(actor_loginid)[:64],
            source=str(source or "")[:200],
            category=str(category or "http")[:16],
            status_code=status_code,
            meeting_id=meeting_id,
            task_id=task_id,
            exception_type=(str(exception_type)[:120] if exception_type else None),
            exception_message=(
                str(exception_message)[:60000] if exception_message else None
            ),
            user_message=(str(user_message)[:300] if user_message else None),
            stack_trace=stack_trace,
            request_summary=sanitized_summary,
            is_final=bool(is_final),
        )
        async with AsyncSessionLocal() as session:
            session.add(row)
            await session.commit()
    except Exception as e:
        # 错误追踪写库失败绝不能影响主流程
        logger.warning(f"error_service.record_error 写入失败: {e}")
    return code


async def cleanup_expired_error_logs(retention_days: int = 90) -> int:
    """删除早于 retention_days 天的错误日志，返回删除条数"""
    cutoff = get_current_time() - timedelta(days=retention_days)
    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                delete(ErrorLog).where(ErrorLog.created_at < cutoff)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)
    except Exception as e:
        logger.warning(f"cleanup_expired_error_logs 失败: {e}")
        return 0
