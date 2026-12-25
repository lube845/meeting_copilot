"""
智能会议助手 - 主入口
"""
import asyncio
import os
import re
import time
import traceback
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.core.auth_token import verify as verify_auth_token
from backend.core.config import settings
from backend.core.database import init_db
from backend.services.oss_service import oss_service
from backend.services import health_service, task_queue_service
from backend.services.audit_service import _sanitize
from backend.services.error_service import (
    cleanup_expired_error_logs,
    humanize_error,
    record_error,
)
from backend.models.task_queue import TaskType
from backend.middleware.audit_middleware import audit_middleware
from backend.api import (
    asr_router,
    meeting_router,
    audio_router,
    transcript_router,
    settings_router,
    storage_router,
    users_router,
)
from backend.api.audit_log import router as audit_log_router
from backend.api.auth import require_admin, router as auth_router
from backend.api.error_log import router as error_log_router


_MEETING_ID_PATH_RE = re.compile(r"/meetings/(\d+)(?:/|$)")


def _request_actor_loginid(request) -> str | None:
    """从请求头解出会话令牌中的 loginid；无效/缺失返回 None"""
    try:
        token = request.headers.get("x-user-info")
        payload = verify_auth_token(token) if token else None
        if not payload:
            return None
        scope = payload.get("scope")
        if scope is not None and scope != "session":
            return None
        loginid = payload.get("loginid")
        return str(loginid)[:64] if loginid else None
    except Exception:
        return None


def _request_meeting_id(request) -> int | None:
    """从请求路径提取会议 ID（/meetings/{id}/...）"""
    try:
        match = _MEETING_ID_PATH_RE.search(request.url.path or "")
        return int(match.group(1)) if match else None
    except Exception:
        return None


def _request_summary(request) -> dict:
    """构建脱敏后的请求摘要（绝不包含明文 token/password 等）"""
    try:
        query_params = dict(request.query_params)
    except Exception:
        query_params = {}
    summary = {
        "method": getattr(request, "method", None),
        "path": getattr(request.url, "path", None),
        "query_params": _sanitize(query_params),
    }
    return _sanitize(summary)


async def _cleanup_error_logs_loop(shutdown_event: asyncio.Event) -> None:
    """启动后立即清理一次，此后每 24 小时清理过期错误日志"""
    interval = 24 * 60 * 60
    while not shutdown_event.is_set():
        try:
            await cleanup_expired_error_logs(90)
        except Exception as e:
            logger.warning(f"过期错误日志清理失败: {e}")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 让 TZ 环境变量对 datetime.now() 真正生效（Unix only）
    tz = os.environ.get("TZ")
    if tz:
        try:
            time.tzset()
            logger.info(f"TZ={tz} 已生效")
        except Exception as e:
            logger.warning(f"time.tzset() 不可用，TZ={tz} 未生效: {e}")

    logger.info(f"正在启动 {settings.APP_NAME}...")
    try:
        await init_db()
        logger.info("数据库初始化完成")
    except Exception as e:
        logger.error(f"数据库初始化失败: {e}", exc_info=True)
        # 启动失败要快速暴露，不能吞异常让 /health 假绿
        raise

    try:
        await oss_service.init_buckets()
        logger.info("MinIO存储桶初始化完成")
    except Exception as e:
        logger.warning(f"MinIO存储桶初始化失败（桶可能已存在）: {e}")

    # 回收上次进程遗留的 RUNNING 任务（避免进度永远卡住）
    try:
        await task_queue_service.recover_running_tasks()
    except Exception as e:
        logger.warning(f"回收遗留任务失败（worker 仍会正常启动）: {e}")

    # 启动 task_queue 后台 worker（转写与纪要分开，避免长 LLM 任务堵住转写）
    shutdown_event = asyncio.Event()
    task_queue_service.install_shutdown_event(shutdown_event)
    workers = [
        asyncio.create_task(
            task_queue_service.worker_loop((TaskType.TRANSCRIBE,), "transcribe")
        ),
        asyncio.create_task(
            task_queue_service.worker_loop((TaskType.GENERATE_MINUTES,), "minutes")
        ),
    ]
    cleanup_task = asyncio.create_task(_cleanup_error_logs_loop(shutdown_event))

    try:
        yield
    finally:
        logger.info("正在关闭应用...")
        shutdown_event.set()
        cleanup_task.cancel()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(cleanup_task, *workers, return_exceptions=True)
        logger.info("task_queue_worker 已停止")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="上传会议录音 → 智能转写 → 生成会议纪要 → 导出 Word",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Error-Code", "Content-Disposition"],
)


_CORS_EXPOSE_HEADERS = "X-Error-Code, Content-Disposition"


def _cors_headers_for(request) -> dict:
    """按 CORS_ORIGINS 规则为 500 响应补回 CORS 头

    Starlette 的 ServerErrorMiddleware 位于 CORSMiddleware 外层，未捕获异常
    走 global_exception_handler 时不会经过 CORSMiddleware，因此需手动补齐。
    """
    headers = getattr(request, "headers", None)
    origin = headers.get("origin") if headers else None
    if not origin:
        return {}
    allowed = settings.cors_origins_list
    if "*" in allowed or origin in allowed:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Expose-Headers": _CORS_EXPOSE_HEADERS,
        }
    return {}


@app.middleware("http")
async def log_requests(request, call_next):
    start_time = time.time()
    response = await call_next(request)
    process_time = time.time() - start_time
    # 慢请求阈值：> 5s 打 WARNING，> 30s 打 ERROR
    if process_time > 30:
        logger.error(f"{request.method} {request.url.path} - {response.status_code} - {process_time:.3f}s (SLOW)")
    elif process_time > 5:
        logger.warning(f"{request.method} {request.url.path} - {response.status_code} - {process_time:.3f}s (slow)")
    else:
        logger.info(f"{request.method} {request.url.path} - {response.status_code} - {process_time:.3f}s")
    return response


# 审计中间件（自动埋点）
app.middleware("http")(audit_middleware)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    """HTTP 异常统一记录错误追踪编号；5xx 对外只返回人话提示"""
    status_code = int(getattr(exc, "status_code", 500) or 500)
    source = f"{getattr(request, 'method', '')} {getattr(request.url, 'path', '')}".strip()
    raw_detail = getattr(exc, "detail", "")
    raw_text = raw_detail if isinstance(raw_detail, str) else str(raw_detail)

    if status_code >= 500:
        safe_detail = humanize_error(raw_text, source=source)
    else:
        safe_detail = raw_detail

    user_message = safe_detail if isinstance(safe_detail, str) else str(safe_detail)
    code = await record_error(
        source=source,
        category="http",
        actor_loginid=_request_actor_loginid(request),
        status_code=status_code,
        meeting_id=_request_meeting_id(request),
        exception_type=type(exc).__name__,
        exception_message=raw_text,
        user_message=user_message[:300],
        request_summary=_request_summary(request),
        is_final=True,
    )
    headers = dict(getattr(exc, "headers", None) or {})
    headers["X-Error-Code"] = code
    return JSONResponse(
        status_code=status_code,
        content={"detail": safe_detail, "error_code": code},
        headers=headers,
    )


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logger.error(f"全局异常: {exc}", exc_info=True)
    source = f"{getattr(request, 'method', '')} {getattr(request.url, 'path', '')}".strip()
    raw_message = f"{type(exc).__name__}: {exc}"
    stack = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    if "Traceback" not in stack:
        stack = "Traceback (most recent call last):\n" + stack
    code = await record_error(
        source=source,
        category="http",
        actor_loginid=_request_actor_loginid(request),
        status_code=500,
        meeting_id=_request_meeting_id(request),
        exception_type=type(exc).__name__,
        exception_message=raw_message,
        user_message="服务器内部错误",
        stack_trace=stack,
        request_summary=_request_summary(request),
        is_final=True,
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "服务器内部错误",
            "message": "服务器内部错误",
            "error_code": code,
        },
        headers={"X-Error-Code": code, **_cors_headers_for(request)},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    """把 Pydantic 验证错误转成中文友好提示，并记录错误追踪编号"""
    field_names = {
        "meeting_time": "会议时间",
        "meeting_topic": "会议主题",
        "meeting_agenda": "会议议题",
        "meeting_address": "会议地址",
        "speaker_names": "参会人员姓名",
        "speaker_titles": "参会人员职称",
        "template_key": "模板",
        "file_md5": "文件 MD5",
        "file_name": "文件名",
    }
    errors = []
    for err in exc.errors():
        loc = err.get("loc")
        if loc and len(loc) > 1:
            field_key = str(loc[1])
            field_label = field_names.get(field_key, field_key)
            errors.append(f"{field_label}：{err.get('msg', '验证失败')}")
        else:
            errors.append(err.get("msg", '验证失败'))

    message = "；".join(errors) if errors else "验证失败"
    source = f"{getattr(request, 'method', '')} {getattr(request.url, 'path', '')}".strip()
    code = await record_error(
        source=source,
        category="http",
        actor_loginid=_request_actor_loginid(request),
        status_code=422,
        meeting_id=_request_meeting_id(request),
        exception_type=type(exc).__name__,
        exception_message=message,
        user_message=message[:300],
        request_summary=_request_summary(request),
        is_final=True,
    )
    return JSONResponse(
        status_code=422,
        content={"detail": message, "error_code": code},
        headers={"X-Error-Code": code},
    )


@app.get("/health")
async def health_check():
    """结构化健康报告：进程活着就返回 HTTP 200，依赖降级用 status=degraded 表达"""
    try:
        return await health_service.get_health_report()
    except Exception as e:
        # 理论上 get_health_report 不会抛；这里再兜一层，避免 /health 500 触发容器误重启
        logger.error(f"/health 探活异常: {e}", exc_info=True)
        return {
            "status": "degraded",
            "boot_id": health_service.BOOT_ID,
            "started_at": health_service.STARTED_AT,
            "version": settings.APP_VERSION,
            "degraded_components": list(health_service.DEPENDENCY_KEYS),
            "components": {},
        }


@app.get("/api/v1/admin/health", dependencies=[Depends(require_admin)])
async def admin_health_check():
    """管理员后台首页展示的完整依赖状态"""
    return await health_service.get_health_report()


@app.get("/")
async def root():
    return {
        "name": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "docs": "/docs",
    }


# 注册路由
app.include_router(auth_router, prefix="/api/v1")
app.include_router(asr_router, prefix="/api/v1")
app.include_router(meeting_router, prefix="/api/v1")
app.include_router(audio_router, prefix="/api/v1")
app.include_router(transcript_router, prefix="/api/v1")
app.include_router(settings_router, prefix="/api/v1")
app.include_router(storage_router, prefix="/api/v1")
app.include_router(users_router, prefix="/api/v1")
app.include_router(audit_log_router, prefix="/api/v1")
app.include_router(error_log_router, prefix="/api/v1")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "backend.main:app",
        host="0.0.0.0",
        port=8000,
    )
