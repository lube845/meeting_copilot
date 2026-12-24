"""
管理员用户与权限管理 API

全路由要求管理员权限：
- GET  /admin/users            分页列表（支持 keyword 搜索账号/姓名/部门）
- PUT  /admin/users/{user_id}  修改 is_admin / is_active
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import require_admin
from backend.core.access import current_loginid
from backend.core.database import get_db
from backend.models.user import User
from backend.services.audit_service import record_action

router = APIRouter(
    prefix="/admin/users",
    tags=["admin-users"],
    dependencies=[Depends(require_admin)],
)


class UserUpdateRequest(BaseModel):
    """管理员调整用户角色 / 启用状态（字段可选，只更新传入项）"""
    is_admin: Optional[bool] = None
    is_active: Optional[bool] = None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def _serialize_user(user: User) -> dict:
    return {
        # 当前 users 表以 loginid 为主键；id 字段向后兼容前端行标识
        "id": getattr(user, "id", None) or user.loginid,
        "loginid": user.loginid,
        "name": user.name,
        "department": user.department,
        "auth_source": user.auth_source or "local",
        "is_admin": bool(user.is_admin),
        "is_active": (
            True if getattr(user, "is_active", True) is None else bool(user.is_active)
        ),
        "created_at": _iso(user.created_at),
        "last_login_at": _iso(getattr(user, "last_login_at", None)),
    }


@router.get("")
async def list_users(
    keyword: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(require_admin),
):
    """分页查询用户列表（admin）"""
    page = max(1, page)
    page_size = max(1, min(page_size, 200))

    stmt = select(User)
    count_stmt = select(func.count(User.loginid))
    if keyword:
        like = f"%{_escape_like(keyword)}%"
        cond = or_(
            User.loginid.like(like, escape="\\"),
            User.name.like(like, escape="\\"),
            User.department.like(like, escape="\\"),
        )
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)

    total = (await db.execute(count_stmt)).scalar() or 0
    stmt = (
        stmt.order_by(User.created_at.desc(), User.loginid.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "success": True,
        "items": [_serialize_user(u) for u in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.put("/{user_id}")
async def update_user(
    user_id: str,
    body: UserUpdateRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(require_admin),
):
    """修改用户管理员 / 启用状态（禁止管理员对自己降权或禁用）"""
    row = (
        await db.execute(select(User).where(User.loginid == user_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="用户不存在")

    if row.loginid == current_loginid(user_info):
        if body.is_admin is False or body.is_active is False:
            raise HTTPException(status_code=400, detail="不能对自己降权或禁用")

    changes = {}
    if body.is_admin is not None:
        row.is_admin = body.is_admin
        changes["is_admin"] = body.is_admin
    if body.is_active is not None:
        row.is_active = body.is_active
        changes["is_active"] = body.is_active

    await db.commit()
    await record_action(
        actor=user_info, action="user.update",
        target_type="user", target_id=row.loginid,
        target_label=row.name or row.loginid,
        request=request,
        detail=changes,
    )
    return {"success": True, "item": _serialize_user(row)}
