"""
数据可见性控制

规则：
- 普通用户：只能看到 / 操作自己创建的会议（meetings.owner_loginid == 自己的 loginid）
- 管理员（is_admin）：可以看所有人的数据

设计要点：
- 非归属用户访问某条会议时统一返回 404（而不是 403），避免通过状态码探测
  「这条会议是否存在」
- 历史数据（owner_loginid 为 NULL）在升级脚本里回填给默认管理员，
  因此普通用户看不到、但管理员仍能看到，不会出现谁都看不见的孤儿数据
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.meeting import Meeting


def is_admin(user_info: dict | None) -> bool:
    """是否管理员"""
    return bool((user_info or {}).get("is_admin"))


def current_loginid(user_info: dict | None) -> str:
    """当前登录账号（loginid）"""
    return (user_info or {}).get("loginid") or ""


def owner_scope(user_info: dict | None, column=Meeting.owner_loginid):
    """返回限定可见范围的 SQL 条件；管理员返回 None（不限制）

    Usage:
        stmt = select(Meeting)
        cond = owner_scope(user_info)
        if cond is not None:
            stmt = stmt.where(cond)
    """
    if is_admin(user_info):
        return None
    return column == current_loginid(user_info)


async def load_visible_meeting(
    db: AsyncSession,
    meeting_id: int,
    user_info: dict,
    options: Optional[list] = None,
) -> Meeting:
    """取会议并校验可见性；不可见或不存在都返回 404"""
    stmt = select(Meeting).where(Meeting.id == meeting_id)
    cond = owner_scope(user_info)
    if cond is not None:
        stmt = stmt.where(cond)
    if options:
        stmt = stmt.options(*options)

    m = (await db.execute(stmt)).scalar_one_or_none()
    if m is None:
        raise HTTPException(status_code=404, detail="会议不存在")
    return m
