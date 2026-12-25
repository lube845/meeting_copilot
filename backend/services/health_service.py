"""
健康检查与依赖探活服务

设计要点：
- 进程级 boot_id / started_at 在启动时生成，便于区分进程重启
- 所有依赖探活并发执行，每项严格超时上限 <= 2.5s，整体 <= 3s
- 探活失败只返回简洁中文原因，绝不泄露密码 / DSN / 内网地址细节
- /health 只要应用进程存活就返回 200，降级信息通过 status=degraded 表达，
  避免容器健康检查因外部依赖抖动触发误重启
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from urllib.parse import urlparse

import httpx
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.config import settings
from backend.core.database import AsyncSessionLocal
from backend.core.datetime_utils import get_current_time
from backend.core.url_safety import assert_safe_http_url_async
from backend.services.config_service import config_service
from backend.services.oss_service import oss_service


BOOT_ID = uuid.uuid4().hex[:12]
STARTED_AT = get_current_time().isoformat()

HEALTH_TIMEOUT = 2.5
DEPENDENCY_KEYS = ("mysql", "minio", "asr", "llm")


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _app_info() -> dict:
    return {
        "status": "ok",
        "boot_id": BOOT_ID,
        "started_at": STARTED_AT,
        "version": settings.APP_VERSION,
    }


async def _check_mysql() -> dict:
    """MySQL: SELECT 1（超时 2.5s）"""
    started = time.monotonic()
    try:
        async def _ping():
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))

        await asyncio.wait_for(_ping(), timeout=HEALTH_TIMEOUT)
        return {
            "status": "ok",
            "latency_ms": _elapsed_ms(started),
            "detail": "连接正常",
        }
    except asyncio.TimeoutError:
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "MySQL 连接超时",
        }
    except Exception as e:
        logger.warning(f"health mysql 探活失败: {e}")
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "MySQL 连接失败",
        }


async def _check_minio() -> dict:
    """MinIO: bucket_exists（线程池执行，超时 2.5s）；桶不存在也算 error"""
    started = time.monotonic()
    bucket = oss_service.bucket
    try:
        exists = await asyncio.wait_for(
            asyncio.to_thread(oss_service.client.bucket_exists, bucket),
            timeout=HEALTH_TIMEOUT,
        )
    except asyncio.TimeoutError:
        return {
            "status": "error",
            "bucket": bucket,
            "bucket_exists": False,
            "latency_ms": _elapsed_ms(started),
            "detail": "MinIO 探活超时",
        }
    except Exception as e:
        logger.warning(f"health minio 探活失败: {e}")
        return {
            "status": "error",
            "bucket": bucket,
            "bucket_exists": False,
            "latency_ms": _elapsed_ms(started),
            "detail": "MinIO 服务不可达",
        }

    if not exists:
        return {
            "status": "error",
            "bucket": bucket,
            "bucket_exists": False,
            "latency_ms": _elapsed_ms(started),
            "detail": "MinIO 存储桶不存在",
        }
    return {
        "status": "ok",
        "bucket": bucket,
        "bucket_exists": True,
        "latency_ms": _elapsed_ms(started),
        "detail": "连接正常",
    }


async def _check_asr() -> dict:
    """ASR: GET {api_url}/health（轻量请求，绝不触发转写）"""
    started = time.monotonic()
    try:
        cfg = await config_service.get_asr_config()
        api_url = ((cfg or {}).get("api_url") or "").strip()
        api_key = ((cfg or {}).get("api_key") or "").strip()
    except Exception as e:
        logger.warning(f"health asr 读取配置失败: {e}")
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "读取 ASR 配置失败",
        }

    if not api_url:
        return {
            "status": "unconfigured",
            "latency_ms": 0,
            "detail": "未配置 ASR 服务地址",
        }

    try:
        await assert_safe_http_url_async(
            api_url, allow_private=settings.ALLOW_INTERNAL_SERVICE_URLS
        )
    except Exception:
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "ASR 服务地址不安全",
        }

    health_url = f"{api_url.rstrip('/')}/health"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
            resp = await client.get(health_url, headers=headers)
        if 200 <= resp.status_code < 300:
            return {
                "status": "ok",
                "latency_ms": _elapsed_ms(started),
                "detail": "ASR 健康检查正常",
            }
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": f"ASR 健康检查返回 HTTP {resp.status_code}",
        }
    except httpx.TimeoutException:
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "ASR 服务超时",
        }
    except Exception as e:
        logger.warning(f"health asr 探活失败: {e}")
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "ASR 服务不可达",
        }


async def _check_llm() -> dict:
    """LLM: 仅 TCP 连通性探测，绝不发 chat completion 消耗生成额度"""
    started = time.monotonic()
    try:
        cfg = await config_service.get_llm_config()
        endpoint = ((cfg or {}).get("api_endpoint") or "").strip()
    except Exception as e:
        logger.warning(f"health llm 读取配置失败: {e}")
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "读取 LLM 配置失败",
        }

    if not endpoint:
        return {
            "status": "unconfigured",
            "latency_ms": 0,
            "detail": "未配置 LLM 服务地址",
        }

    try:
        await assert_safe_http_url_async(
            endpoint, allow_private=settings.ALLOW_INTERNAL_SERVICE_URLS
        )
    except Exception:
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "LLM 服务地址不安全",
        }

    parsed = urlparse(endpoint)
    host = parsed.hostname
    if not host:
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "LLM 服务地址无效",
        }
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=HEALTH_TIMEOUT
        )
        return {
            "status": "ok",
            "latency_ms": _elapsed_ms(started),
            "detail": "TCP 连通正常",
        }
    except asyncio.TimeoutError:
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "LLM 服务超时",
        }
    except Exception as e:
        logger.warning(f"health llm 探活失败: {e}")
        return {
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": "LLM 服务不可达",
        }
    finally:
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def _run_probe(name: str, coro, timeout_detail: str, fallback: dict | None = None) -> dict:
    """统一兜底：单依赖探活超时 / 意外异常都不拖垮整个 /health"""
    started = time.monotonic()
    try:
        return await asyncio.wait_for(coro, timeout=HEALTH_TIMEOUT)
    except asyncio.TimeoutError:
        result = dict(fallback or {})
        result.update({
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": timeout_detail,
        })
        return result
    except Exception as e:
        logger.warning(f"health {name} 探活异常: {e}")
        result = dict(fallback or {})
        result.update({
            "status": "error",
            "latency_ms": _elapsed_ms(started),
            "detail": timeout_detail.replace("超时", "失败"),
        })
        return result


async def get_health_report() -> dict:
    """并发探活全部依赖，返回结构化健康报告（永不抛出）"""
    app_info = _app_info()
    mysql_info, minio_info, asr_info, llm_info = await asyncio.gather(
        _run_probe("mysql", _check_mysql(), "MySQL 连接超时"),
        _run_probe(
            "minio", _check_minio(), "MinIO 探活超时",
            fallback={"bucket": oss_service.bucket, "bucket_exists": False},
        ),
        _run_probe("asr", _check_asr(), "ASR 服务超时"),
        _run_probe("llm", _check_llm(), "LLM 服务超时"),
        return_exceptions=True,
    )

    # gather(return_exceptions=True) 万一收到异常对象，转成结构化 error
    def _normalize(value, name, detail, fallback=None):
        if isinstance(value, BaseException):
            logger.warning(f"health {name} 探活异常: {value}")
            result = dict(fallback or {})
            result.update({"status": "error", "latency_ms": 0, "detail": detail})
            return result
        return value

    mysql_info = _normalize(mysql_info, "mysql", "MySQL 连接失败")
    minio_info = _normalize(
        minio_info, "minio", "MinIO 服务不可达",
        {"bucket": oss_service.bucket, "bucket_exists": False},
    )
    asr_info = _normalize(asr_info, "asr", "ASR 服务不可达")
    llm_info = _normalize(llm_info, "llm", "LLM 服务不可达")

    dependencies = {
        "mysql": mysql_info,
        "minio": minio_info,
        "asr": asr_info,
        "llm": llm_info,
    }
    degraded = [
        key for key in DEPENDENCY_KEYS
        if (dependencies[key] or {}).get("status") == "error"
    ]
    status = "degraded" if degraded else "ok"

    components = {"app": app_info, **dependencies}
    return {
        "status": status,
        "boot_id": BOOT_ID,
        "started_at": STARTED_AT,
        "version": settings.APP_VERSION,
        "degraded_components": degraded,
        "components": components,
        # 平铺字段便于直接按 name.status 读取
        "app": app_info,
        **dependencies,
    }
