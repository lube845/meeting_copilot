"""
ASR 路由 - 通过 HTTP 调用独立 ASR 服务（需登录）
"""
import logging
import os
import tempfile

from fastapi import APIRouter, UploadFile, File, HTTPException, Depends

from backend.core.config import settings
from backend.schemas.meeting import MAX_UPLOAD_BYTES
from backend.services.asr_service import asr_service
from backend.api.auth import get_current_user

router = APIRouter(prefix="/asr", tags=["asr"], dependencies=[Depends(get_current_user)])
logger = logging.getLogger(__name__)

STREAM_CHUNK_BYTES = 4 * 1024 * 1024  # 4MB


async def _save_upload_to_temp(upload_file: UploadFile) -> str:
    """分块读取上传文件到临时文件，并校验总大小不超过 MAX_UPLOAD_BYTES"""
    fd, tmp_path = tempfile.mkstemp(prefix="asr_upload_")
    total = 0
    try:
        with os.fdopen(fd, "wb") as f:
            while True:
                chunk = await upload_file.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"文件过大（>{MAX_UPLOAD_BYTES // (1024 * 1024)} MB），"
                            "已拒绝"
                        ),
                    )
                f.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="上传文件为空")
        return tmp_path
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


@router.get("/health")
async def health():
    """健康检查接口（代理 ASR 服务）"""
    return await asr_service.health()


@router.post("/transcribe-upload")
async def transcribe_upload(upload_file: UploadFile = File(...)):
    """上传音频文件，返回 Markdown 转写 + segments + 说话人数量（代理 ASR 服务）"""
    if not upload_file.filename:
        raise HTTPException(status_code=400, detail="未提供文件名")

    tmp_path = None
    try:
        tmp_path = await _save_upload_to_temp(upload_file)
        result = await asr_service.transcribe_file(upload_file.filename, tmp_path)
        return {
            "status": "success",
            "speaker_cnt": result["speaker_cnt"],
            "markdown": result["markdown"],
            "segments": result["segments"],
        }
    except HTTPException:
        raise
    except RuntimeError as e:
        # ASR 客户端抛出的错误（未配置/超时/HTTP 错误）
        logger.error(f"ASR 服务调用失败: {e}", exc_info=True)
        detail = f"ASR 服务调用失败: {e}" if settings.DEBUG else "ASR 服务调用失败"
        raise HTTPException(status_code=502, detail=detail)
    except Exception as e:
        logger.error(f"转写失败: {e}", exc_info=True)
        detail = f"转写失败: {e}" if settings.DEBUG else "转写失败"
        raise HTTPException(status_code=500, detail=detail)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as cleanup_err:
                logger.warning(f"清理 ASR 上传临时文件失败 {tmp_path}: {cleanup_err}")
