"""
审计日志查询 API（移植自 VoxAudit）

- GET  列表：分页 + 筛选（admin）
- GET  actions / actors：枚举下拉选项（admin）
- GET  export：导出 CSV（admin）
- POST record：前端埋点写入入口（任意已登录用户）
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.database import get_db
from backend.core.datetime_utils import get_current_time
from backend.core.filename_utils import build_content_disposition
from backend.models.audit_log import AuditLog
from backend.api.auth import require_admin, get_current_user_required
from backend.services.audit_service import record_action


router = APIRouter(tags=["审计日志"])


def _escape_like(value: str) -> str:
    """转义 SQL LIKE 通配符"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _csv_safe(value: Any) -> str:
    """防止 CSV 公式注入：以 = + - @ \\t \\r 开头的单元格前加单引号"""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def _is_allowed_record_action(action: str) -> bool:
    """前端埋点 action 白名单：仅 page.view 或 ui.*"""
    if action == "page.view":
        return True
    return action.startswith("ui.") and len(action) > 3


# ——— 入参 ———
class RecordRequest(BaseModel):
    """前端埋点写入入口"""
    action: str = Field(..., min_length=1, max_length=100)
    target_type: str | None = Field(None, max_length=64)
    target_id: str | None = Field(None, max_length=128)
    detail: dict[str, Any] | None = None

    @field_validator("detail")
    @classmethod
    def _validate_detail_size(cls, v):
        # 限制 detail 序列化后的体积，防止前端写入超大 JSON
        if v is None:
            return v
        serialized = json.dumps(v, ensure_ascii=False, default=str)
        if len(serialized) > 4096:
            raise ValueError("detail 内容过大（最多 4096 字符）")
        return v


# ——— 序列化 ———
def _serialize(row: AuditLog) -> dict:
    return {
        "id": row.id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "actor_loginid": row.actor_loginid,
        "actor_name": row.actor_name,
        "actor_role": row.actor_role,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "target_label": row.target_label,
        "ip": row.ip,
        "user_agent": row.user_agent,
        "result": row.result,
        "detail": row.detail,
    }


# ——— 接口 ———
@router.get("/admin/audit-logs", dependencies=[Depends(require_admin)])
async def list_audit_logs(
    actor_loginid: str | None = None,
    action: str | None = None,
    target_type: str | None = None,
    keyword: str | None = None,
    start_time: str | None = None,  # ISO
    end_time: str | None = None,
    include_page_view: bool = Query(False, description="是否包含 page.view 类，默认 false"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """审计日志列表（admin）"""
    stmt = select(AuditLog)
    count_stmt = select(func.count(AuditLog.id))

    # 默认隐藏 page.view 类噪音（页面访问量大且价值低）
    if not include_page_view:
        stmt = stmt.where(AuditLog.action != "page.view")
        count_stmt = count_stmt.where(AuditLog.action != "page.view")

    if actor_loginid:
        stmt = stmt.where(AuditLog.actor_loginid == actor_loginid)
        count_stmt = count_stmt.where(AuditLog.actor_loginid == actor_loginid)

    if action:
        # 支持前缀匹配（meeting. 匹配所有 meeting.*）
        like_pat = f"{_escape_like(action)}%"
        stmt = stmt.where(AuditLog.action.like(like_pat, escape="\\"))
        count_stmt = count_stmt.where(AuditLog.action.like(like_pat, escape="\\"))

    if target_type:
        stmt = stmt.where(AuditLog.target_type == target_type)
        count_stmt = count_stmt.where(AuditLog.target_type == target_type)

    if keyword:
        like_kw = f"%{_escape_like(keyword)}%"
        kw_cond = or_(
            AuditLog.target_label.like(like_kw, escape="\\"),
            AuditLog.actor_loginid.like(like_kw, escape="\\"),
            AuditLog.actor_name.like(like_kw, escape="\\"),
        )
        stmt = stmt.where(kw_cond)
        count_stmt = count_stmt.where(kw_cond)

    if start_time:
        try:
            dt = datetime.fromisoformat(start_time)
            stmt = stmt.where(AuditLog.created_at >= dt)
            count_stmt = count_stmt.where(AuditLog.created_at >= dt)
        except ValueError:
            pass

    if end_time:
        try:
            dt = datetime.fromisoformat(end_time)
            stmt = stmt.where(AuditLog.created_at <= dt)
            count_stmt = count_stmt.where(AuditLog.created_at <= dt)
        except ValueError:
            pass

    total = (await db.execute(count_stmt)).scalar() or 0

    offset = (page - 1) * page_size
    stmt = stmt.order_by(AuditLog.created_at.desc()).offset(offset).limit(page_size)
    rows = (await db.execute(stmt)).scalars().all()
    items = [_serialize(r) for r in rows]

    return {"success": True, "items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/admin/audit-logs/actions", dependencies=[Depends(require_admin)])
async def list_actions(db: AsyncSession = Depends(get_db)):
    """枚举所有出现过的 action（admin，下拉用）"""
    stmt = (
        select(AuditLog.action, func.count(AuditLog.id).label("cnt"))
        .group_by(AuditLog.action)
        .order_by(func.count(AuditLog.id).desc())
    )
    rows = (await db.execute(stmt)).all()
    items = [{"action": r[0], "count": r[1]} for r in rows]
    return {"success": True, "items": items}


@router.get("/admin/audit-logs/actors", dependencies=[Depends(require_admin)])
async def list_actors(db: AsyncSession = Depends(get_db)):
    """枚举所有出现过的操作人（admin，下拉用）"""
    stmt = (
        select(
            AuditLog.actor_loginid,
            AuditLog.actor_name,
            AuditLog.actor_role,
            func.count(AuditLog.id).label("cnt"),
        )
        .group_by(AuditLog.actor_loginid, AuditLog.actor_name, AuditLog.actor_role)
        .order_by(func.count(AuditLog.id).desc())
    )
    rows = (await db.execute(stmt)).all()
    items = [
        {"loginid": r[0], "name": r[1], "role": r[2], "count": r[3]}
        for r in rows
    ]
    return {"success": True, "items": items}


@router.get("/admin/audit-logs/export", dependencies=[Depends(require_admin)])
async def export_logs(
    actor_loginid: str | None = None,
    action: str | None = None,
    target_type: str | None = None,
    keyword: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    include_page_view: bool = Query(False, description="是否包含 page.view 类，默认 false"),
    db: AsyncSession = Depends(get_db),
):
    """导出筛选结果为 CSV（admin）"""
    stmt = select(AuditLog)
    if not include_page_view:
        stmt = stmt.where(AuditLog.action != "page.view")
    if actor_loginid:
        stmt = stmt.where(AuditLog.actor_loginid == actor_loginid)
    if action:
        stmt = stmt.where(AuditLog.action.like(f"{_escape_like(action)}%", escape="\\"))
    if target_type:
        stmt = stmt.where(AuditLog.target_type == target_type)
    if keyword:
        like_kw = f"%{_escape_like(keyword)}%"
        stmt = stmt.where(or_(
            AuditLog.target_label.like(like_kw, escape="\\"),
            AuditLog.actor_loginid.like(like_kw, escape="\\"),
            AuditLog.actor_name.like(like_kw, escape="\\"),
        ))
    if start_time:
        try:
            dt = datetime.fromisoformat(start_time)
            stmt = stmt.where(AuditLog.created_at >= dt)
        except ValueError:
            pass
    if end_time:
        try:
            dt = datetime.fromisoformat(end_time)
            stmt = stmt.where(AuditLog.created_at <= dt)
        except ValueError:
            pass

    stmt = stmt.order_by(AuditLog.created_at.desc()).limit(10000)
    rows = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "id", "created_at", "actor_loginid", "actor_name", "actor_role",
        "action", "target_type", "target_id", "target_label",
        "ip", "user_agent", "result", "detail",
    ])
    for r in rows:
        row = [
            r.id,
            r.created_at.isoformat() if r.created_at else "",
            r.actor_loginid, r.actor_name or "", r.actor_role or "",
            r.action, r.target_type or "", r.target_id or "", r.target_label or "",
            r.ip or "", r.user_agent or "", r.result,
            json.dumps(r.detail, ensure_ascii=False) if r.detail else "",
        ]
        writer.writerow([_csv_safe(cell) for cell in row])

    csv_bytes = buf.getvalue().encode("utf-8-sig")  # BOM 便于 Excel 打开
    filename = f"audit_logs_{get_current_time().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": build_content_disposition(filename)},
    )


@router.post("/admin/audit-logs/record")
async def record_frontend_action(
    payload: RecordRequest,
    request: Request,
    user_info: dict = Depends(get_current_user_required),
):
    """前端埋点写入入口（任意已登录用户）

    用于 page.view / Tab 切换 / 筛选按钮等纯 UI 操作。
    """
    if not _is_allowed_record_action(payload.action):
        raise HTTPException(status_code=400, detail="不允许记录的 action")
    await record_action(
        actor=user_info,
        action=payload.action,
        target_type=payload.target_type,
        target_id=payload.target_id,
        request=request,
        detail=payload.detail,
    )
    return {"success": True}
