"""
系统设置路由 - LLM/ASR/模板配置 + 测试连接

权限：
- 读接口（GET）  : 登录即可
- 写/测接口      : 仅管理员（require_admin）
"""
import asyncio
import logging
import os
import shutil
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.config_service import config_service, DEFAULT_PROMPTS
from backend.services.template_service import (
    load_templates,
    upsert_template,
    delete_template,
)
from backend.services.meeting_service import test_llm_connection, test_asr_connection
from backend.services.llm_service import llm_service
from backend.services.asr_service import asr_service
from backend.services.oss_service import oss_service
from backend.services.audit_service import record_action
from backend.core.config import settings
from backend.core.database import get_db
from backend.core.datetime_utils import get_current_time
from backend.core.url_safety import assert_safe_http_url_async, UnsafeURLError
from backend.models.meeting import Meeting, MeetingStatus
from backend.schemas.meeting import (
    LLMConfigRequest,
    LLMConfigResponse,
    ASRConfigRequest,
    ASRConfigResponse,
    TemplatesResponse,
    PromptUpdateRequest,
)
from backend.api.auth import get_current_user, require_admin

router = APIRouter(prefix="/settings", tags=["settings"], dependencies=[Depends(get_current_user)])
storage_router = APIRouter(
    prefix="/admin/storage",
    tags=["storage"],
    dependencies=[Depends(require_admin)],
)
logger = logging.getLogger(__name__)


class StorageCleanupRequest(BaseModel):
    """清理较早会议原始音频的请求体"""
    older_than_days: int = Field(30, ge=1)
    dry_run: bool = True


@storage_router.get("/stats")
async def get_storage_stats(db: AsyncSession = Depends(get_db)):
    """存储与磁盘占用概览（admin）"""
    audio_cond = and_(
        Meeting.oss_object_key.isnot(None),
        Meeting.oss_object_key != "",
    )
    row = (await db.execute(
        select(
            func.count(Meeting.id),
            func.coalesce(func.sum(Meeting.file_size), 0),
        ).where(audio_cond)
    )).one()
    audio_file_count, total_audio_bytes = row

    usage_path = "/workspace" if os.path.isdir("/workspace") else os.getcwd()
    usage = await asyncio.to_thread(shutil.disk_usage, usage_path)
    used_percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
    return {
        "audio_file_count": int(audio_file_count or 0),
        "total_audio_bytes": int(total_audio_bytes or 0),
        "disk_total_bytes": int(usage.total),
        "disk_used_bytes": int(usage.used),
        "disk_free_bytes": int(usage.free),
        "disk_used_percent": used_percent,
    }


@storage_router.post("/cleanup-audio")
async def cleanup_audio(
    body: StorageCleanupRequest,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_info: dict = Depends(require_admin),
):
    """清理指定天数前已完成/已转写会议的原始音频（admin）

    dry_run=True 仅统计，不删除对象与数据库引用。
    """
    cutoff = get_current_time() - timedelta(days=body.older_than_days)
    stmt = select(Meeting).where(
        Meeting.oss_object_key.isnot(None),
        Meeting.oss_object_key != "",
        Meeting.status.in_([MeetingStatus.READY, MeetingStatus.TRANSCRIBED]),
        Meeting.created_at < cutoff,
    )
    rows = list((await db.execute(stmt)).scalars().all())
    matched_count = len(rows)
    matched_bytes = sum(int(m.file_size or 0) for m in rows)

    if body.dry_run:
        return {
            "dry_run": True,
            "matched_count": matched_count,
            "deleted_count": 0,
            "freed_bytes": matched_bytes,
        }

    deleted_count = 0
    freed_bytes = 0
    object_keys = []
    for m in rows:
        object_key = m.oss_object_key
        if not object_key:
            continue
        object_keys.append(object_key)
        freed_bytes += int(m.file_size or 0)
        m.oss_object_key = None
        m.file_size = 0
        deleted_count += 1

    # 先提交 DB 清除引用，再删 MinIO 对象，避免 DB 回滚后指针悬空
    await db.commit()
    for object_key in object_keys:
        try:
            await oss_service.delete_file(object_key)
        except Exception as e:
            logger.warning(f"清理音频对象失败（DB 引用已清理）key={object_key}: {e}")

    await record_action(
        actor=user_info, action="storage.cleanup_audio",
        target_type="storage", target_id="audio",
        request=request,
        detail={
            "older_than_days": body.older_than_days,
            "matched_count": matched_count,
            "deleted_count": deleted_count,
            "freed_bytes": freed_bytes,
        },
    )
    return {
        "dry_run": False,
        "matched_count": matched_count,
        "deleted_count": deleted_count,
        "freed_bytes": freed_bytes,
    }


async def _assert_service_url(url: str, label: str) -> None:
    """统一的 LLM/ASR 地址校验（SSRF 防护，异步避免 DNS 阻塞事件循环）

    按 ALLOW_INTERNAL_SERVICE_URLS 决定是否允许指向内网地址：
    - True（默认）：允许回环与 RFC1918 / fc00::/7（ASR、LLM 常与后端同机同网段）
    - False：完全禁止内网地址
    链路本地（169.254/16，云元数据）、非 http(s) 协议永远拒绝。
    """
    try:
        await assert_safe_http_url_async(
            url, allow_private=settings.ALLOW_INTERNAL_SERVICE_URLS
        )
    except UnsafeURLError as e:
        raise HTTPException(status_code=400, detail=f"{label} 不合法: {e}")


class TemplateUpsertRequest(BaseModel):
    """新增/更新一个模板"""
    key: str
    content: str


@router.get("/llm", response_model=LLMConfigResponse)
async def get_llm_config():
    """获取 LLM 配置（敏感字段脱敏：api_key 用 ***）"""
    cfg = await config_service.get_llm_config()
    return LLMConfigResponse(
        api_key="***" if cfg.get("api_key") else "",
        model=cfg.get("model", ""),
        api_endpoint=cfg.get("api_endpoint", ""),
        temperature=cfg.get("temperature", 0.1),
        max_tokens=cfg.get("max_tokens", 16384),
        enable_thinking=cfg.get("enable_thinking", False),
        reasoning_effort=cfg.get("reasoning_effort", ""),
    )


@router.put("/llm", response_model=LLMConfigResponse, dependencies=[Depends(require_admin)])
async def update_llm_config(body: LLMConfigRequest):
    """更新 LLM 配置到数据库（仅管理员）"""
    updates = []
    if body.api_key is not None and body.api_key != "***":
        updates.append(("LLM_API_KEY", body.api_key, True))
    if body.model is not None:
        updates.append(("LLM_MODEL", body.model, False))
    if body.api_endpoint is not None:
        # 空字符串允许清空地址回未配置状态；非空时严格做 SSRF 校验
        if body.api_endpoint:
            await _assert_service_url(body.api_endpoint, "LLM API URL")
        updates.append(("LLM_API_ENDPOINT", body.api_endpoint, False))
    if body.temperature is not None:
        updates.append(("LLM_TEMPERATURE", str(body.temperature), False))
    if body.max_tokens is not None:
        updates.append(("LLM_MAX_TOKENS", str(body.max_tokens), False))
    if body.enable_thinking is not None:
        updates.append(("LLM_ENABLE_THINKING", "true" if body.enable_thinking else "false", False))
    if body.reasoning_effort is not None:
        updates.append(("LLM_REASONING_EFFORT", body.reasoning_effort.strip(), False))

    for key, value, is_secret in updates:
        await config_service.upsert_setting(key, value, is_secret=is_secret)

    # 立即刷新缓存（LLM + ASR，避免后续请求拿到旧值）
    await llm_service.refresh_config()
    await asr_service.refresh_config()
    return await get_llm_config()


@router.post("/llm/test", dependencies=[Depends(require_admin)])
async def test_llm(body: LLMConfigRequest):
    """测试 LLM 配置是否可用（仅管理员）"""
    # 优先使用 body 中的值（用户尚未保存也想测），回退到数据库
    cfg = await config_service.get_llm_config()
    api_endpoint = body.api_endpoint or cfg.get("api_endpoint", "")
    api_key = body.api_key if body.api_key and body.api_key != "***" else cfg.get("api_key", "")
    model = body.model or cfg.get("model", "")
    temperature = body.temperature if body.temperature is not None else cfg.get("temperature", 0.1)
    reasoning_effort = (
        body.reasoning_effort
        if body.reasoning_effort is not None
        else cfg.get("reasoning_effort", "")
    )
    enable_thinking = (
        body.enable_thinking
        if body.enable_thinking is not None
        else cfg.get("enable_thinking", False)
    )

    if not api_endpoint:
        raise HTTPException(status_code=400, detail="LLM API URL 未配置")
    if not model:
        raise HTTPException(status_code=400, detail="LLM 模型未配置")
    # SSRF 防护：测试接口同样会让服务端发起请求，必须校验
    await _assert_service_url(api_endpoint, "LLM API URL")

    result = await test_llm_connection(
        api_endpoint=api_endpoint,
        api_key=api_key,
        model=model,
        temperature=temperature,
        reasoning_effort=reasoning_effort or "",
        enable_thinking=bool(enable_thinking),
    )
    return result


@router.get("/asr", response_model=ASRConfigResponse)
async def get_asr_config():
    """获取 ASR 配置（脱敏）"""
    cfg = await config_service.get_asr_config()
    return ASRConfigResponse(
        api_url=cfg.get("api_url", ""),
        api_key="***" if cfg.get("api_key") else "",
    )


@router.put("/asr", response_model=ASRConfigResponse, dependencies=[Depends(require_admin)])
async def update_asr_config(body: ASRConfigRequest):
    """更新 ASR 配置（仅管理员）"""
    if body.api_url is not None:
        # 空字符串允许清空地址回未配置状态；非空时严格做 SSRF 校验
        if body.api_url:
            await _assert_service_url(body.api_url, "ASR API URL")
        await config_service.upsert_setting("ASR_API_URL", body.api_url)
    if body.api_key is not None and body.api_key != "***":
        await config_service.upsert_setting("ASR_API_KEY", body.api_key, is_secret=True)
    # 立即让 asr_service 重新加载（否则下一次转写仍打到旧 URL）
    await asr_service.refresh_config()
    return await get_asr_config()


@router.post("/asr/test", dependencies=[Depends(require_admin)])
async def test_asr(body: ASRConfigRequest):
    """测试 ASR 服务连通性（仅管理员）"""
    cfg = await config_service.get_asr_config()
    api_url = body.api_url or cfg.get("api_url", "")
    api_key = (
        body.api_key
        if body.api_key and body.api_key != "***"
        else cfg.get("api_key", "")
    )
    if not api_url:
        raise HTTPException(status_code=400, detail="ASR API URL 未配置")
    await _assert_service_url(api_url, "ASR API URL")
    return await test_asr_connection(api_url, api_key)


@router.get("/prompts")
async def get_prompts():
    """获取所有系统 Prompt 的当前生效值及是否自定义（登录用户可读）"""
    return {"prompts": await config_service.list_prompts()}


@router.put("/prompts/{prompt_key}")
async def update_prompt(
    prompt_key: str,
    body: PromptUpdateRequest,
    request: Request,
    user_info: dict = Depends(require_admin),
):
    """更新指定系统 Prompt（仅管理员）"""
    if prompt_key not in DEFAULT_PROMPTS:
        raise HTTPException(status_code=404, detail=f"未知 Prompt: {prompt_key}")
    user_prompt = body.user_prompt or ""
    if not user_prompt.strip():
        raise HTTPException(status_code=400, detail="User Prompt 不能为空")
    system_prompt = (
        body.system_prompt
        if body.system_prompt is not None
        else DEFAULT_PROMPTS[prompt_key]["system_prompt"]
    )
    await config_service.upsert_setting(f"{prompt_key}_system", system_prompt)
    await config_service.upsert_setting(f"{prompt_key}_user", user_prompt)
    item = await config_service.get_prompt_item(prompt_key)
    await record_action(
        actor=user_info,
        action="settings.update_prompt",
        target_type="prompt",
        target_id=prompt_key,
        request=request,
        detail={
            "system_prompt_length": len(system_prompt),
            "user_prompt_length": len(user_prompt),
        },
    )
    return item


@router.post("/prompts/{prompt_key}/reset")
async def reset_prompt(
    prompt_key: str,
    request: Request,
    user_info: dict = Depends(require_admin),
):
    """恢复指定系统 Prompt 为默认值（仅管理员）"""
    if prompt_key not in DEFAULT_PROMPTS:
        raise HTTPException(status_code=404, detail=f"未知 Prompt: {prompt_key}")
    await config_service.reset_prompt(prompt_key)
    item = await config_service.get_prompt_item(prompt_key)
    await record_action(
        actor=user_info,
        action="settings.reset_prompt",
        target_type="prompt",
        target_id=prompt_key,
        request=request,
    )
    return item


@router.get("/templates", response_model=TemplatesResponse)
async def get_templates():
    """获取会议纪要模板列表"""
    templates = await asyncio.to_thread(load_templates)
    return TemplatesResponse(templates=templates)


@router.put("/templates", response_model=TemplatesResponse, dependencies=[Depends(require_admin)])
async def upsert_template_endpoint(body: TemplateUpsertRequest):
    """新增或更新一个模板（按 key 唯一，仅管理员）"""
    try:
        templates = await asyncio.to_thread(upsert_template, body.key, body.content)
        return TemplatesResponse(templates=templates)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"保存模板失败: {e}", exc_info=True)
        detail = f"保存模板失败: {e}" if settings.DEBUG else "保存模板失败"
        raise HTTPException(status_code=500, detail=detail)


@router.delete("/templates/{key}", response_model=TemplatesResponse, dependencies=[Depends(require_admin)])
async def delete_template_endpoint(key: str):
    """删除一个模板（仅管理员）"""
    try:
        templates = await asyncio.to_thread(delete_template, key)
        return TemplatesResponse(templates=templates)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"删除模板失败: {e}", exc_info=True)
        detail = f"删除模板失败: {e}" if settings.DEBUG else "删除模板失败"
        raise HTTPException(status_code=500, detail=detail)