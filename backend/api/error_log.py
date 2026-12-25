"""
错误追踪日志管理 API（管理员专属）

- GET /admin/error-logs         列表：筛选 + 分页
- GET /admin/error-logs/{code}  详情：完整上下文 + 同任务关联错误
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import require_admin
from backend.core.database import get_db
from backend.models.error_log import ErrorLog


router = APIRouter(tags=["错误追踪"], dependencies=[Depends(require_admin)])


def _escape_like(value: str) -> str:
    """转义 SQL LIKE 通配符，避免用户输入 % / _ 变成通配查询"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_code(value: str) -> str:
    return (value or "").strip().upper()


def _parse_date(value: Optional[str], end_of_day: bool = False) -> Optional[datetime]:
    if not value:
        return None
    raw = value.strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if end_of_day and len(raw) == 10:
        dt = dt + timedelta(days=1) - timedelta(microseconds=1)
    return dt


def _apply_filters(
    stmt,
    *,
    error_code: Optional[str],
    actor_loginid: Optional[str],
    source: Optional[str],
    category: Optional[str],
    meeting_id: Optional[int],
    task_id: Optional[int],
    date_from: Optional[str],
    date_to: Optional[str],
):
    if error_code and error_code.strip():
        stmt = stmt.where(ErrorLog.error_code == _normalize_code(error_code))
    if actor_loginid:
        stmt = stmt.where(ErrorLog.actor_loginid == actor_loginid)
    if source:
        pattern = f"%{_escape_like(source)}%"
        stmt = stmt.where(ErrorLog.source.like(pattern, escape="\\"))
    if category:
        stmt = stmt.where(ErrorLog.category == category)
    if meeting_id is not None:
        stmt = stmt.where(ErrorLog.meeting_id == meeting_id)
    if task_id is not None:
        stmt = stmt.where(ErrorLog.task_id == task_id)

    start_dt = _parse_date(date_from, end_of_day=False)
    if start_dt is not None:
        stmt = stmt.where(ErrorLog.created_at >= start_dt)
    end_dt = _parse_date(date_to, end_of_day=True)
    if end_dt is not None:
        stmt = stmt.where(ErrorLog.created_at <= end_dt)
    return stmt


def _serialize_list_item(row: ErrorLog) -> dict:
    return {
        "id": row.id,
        "error_code": row.error_code,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "actor_loginid": row.actor_loginid,
        "source": row.source,
        "category": row.category,
        "status_code": row.status_code,
        "meeting_id": row.meeting_id,
        "task_id": row.task_id,
        "exception_type": row.exception_type,
        "exception_message": row.exception_message,
        "user_message": row.user_message,
        "is_final": row.is_final,
    }


def _serialize_detail(row: ErrorLog) -> dict:
    data = _serialize_list_item(row)
    data.update(
        {
            "stack_trace": row.stack_trace,
            "request_summary": row.request_summary,
        }
    )
    return data


@router.get("/admin/error-logs", dependencies=[Depends(require_admin)])
async def list_error_logs(
    error_code: Optional[str] = None,
    actor_loginid: Optional[str] = None,
    source: Optional[str] = None,
    category: Optional[str] = None,
    meeting_id: Optional[int] = None,
    task_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """错误日志列表（admin）：按编号/操作人/来源/分类/会议/任务/日期筛选"""
    filter_kwargs = dict(
        error_code=error_code,
        actor_loginid=actor_loginid,
        source=source,
        category=category,
        meeting_id=meeting_id,
        task_id=task_id,
        date_from=date_from,
        date_to=date_to,
    )
    count_stmt = _apply_filters(
        select(func.count(ErrorLog.id)), **filter_kwargs
    )
    total = (await db.execute(count_stmt)).scalar() or 0

    stmt = _apply_filters(select(ErrorLog), **filter_kwargs)
    stmt = (
        stmt.order_by(ErrorLog.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "items": [_serialize_list_item(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/admin/error-logs/{error_code}", dependencies=[Depends(require_admin)])
async def get_error_log_detail(
    error_code: str,
    db: AsyncSession = Depends(get_db),
):
    """错误详情（admin）：完整异常上下文，以及同一任务的所有错误记录"""
    normalized = _normalize_code(error_code)
    stmt = select(ErrorLog).where(ErrorLog.error_code == normalized)
    rows = (await db.execute(stmt)).scalars().all()
    if not rows:
        raise HTTPException(status_code=404, detail="错误记录不存在")
    row = rows[0]

    related_task_errors = []
    if row.task_id is not None:
        related_stmt = (
            select(ErrorLog)
            .where(ErrorLog.task_id == row.task_id)
            .order_by(ErrorLog.created_at.asc())
        )
        related_rows = (await db.execute(related_stmt)).scalars().all()
        related_task_errors = [
            {
                "error_code": r.error_code,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "is_final": r.is_final,
                "exception_type": r.exception_type,
                "user_message": r.user_message,
            }
            for r in related_rows
        ]

    result = _serialize_detail(row)
    result["related_task_errors"] = related_task_errors
    return result
