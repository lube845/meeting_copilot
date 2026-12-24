"""
API路由汇总
"""
from .auth import router as auth_router
from .asr import router as asr_router
from .meeting import router as meeting_router, audio_router
from .transcript import router as transcript_router
from .settings import router as settings_router, storage_router
from .users import router as users_router

__all__ = [
    "auth_router",
    "asr_router",
    "meeting_router",
    "audio_router",
    "transcript_router",
    "settings_router",
    "storage_router",
    "users_router",
]