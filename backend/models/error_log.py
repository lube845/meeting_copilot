"""
错误追踪日志数据模型

记录同步 HTTP 异常与异步任务失败，给用户返回脱敏后的错误追踪编号
（ERR-YYYYMMDD-XXXXXX），管理员可凭编号查询完整技术上下文。
"""
from sqlalchemy import (
    Column, BigInteger, Integer, String, DateTime, Boolean, JSON,
)

from backend.core.database import Base
from backend.core.datetime_utils import get_current_time
from backend.models.meeting import MYSQL_LONGTEXT


class ErrorLog(Base):
    """错误追踪记录表"""
    __tablename__ = "error_logs"

    id = Column(BigInteger, primary_key=True, autoincrement=True, comment="自增ID")

    error_code = Column(
        String(32), unique=True, index=True, nullable=False,
        comment="错误追踪编号 ERR-YYYYMMDD-XXXXXX",
    )
    created_at = Column(
        DateTime, default=get_current_time, nullable=False, index=True,
        comment="发生时间",
    )

    actor_loginid = Column(
        String(64), nullable=True, index=True, comment="操作用户 loginid（未登录为空）"
    )
    source = Column(
        String(200), nullable=False, index=True,
        comment="来源，如 POST /api/v1/meetings/5/upload 或 task.transcribe",
    )
    category = Column(
        String(16), nullable=False, index=True, comment="错误类别：http / task"
    )
    status_code = Column(Integer, nullable=True, comment="HTTP 状态码（仅 http）")

    meeting_id = Column(Integer, nullable=True, index=True, comment="关联会议 ID")
    task_id = Column(BigInteger, nullable=True, index=True, comment="关联任务 ID")

    exception_type = Column(String(120), nullable=True, comment="异常类型")
    exception_message = Column(
        MYSQL_LONGTEXT, nullable=True, comment="原始技术异常信息（仅管理员可见）"
    )
    user_message = Column(
        String(300), nullable=True, comment="面向用户的脱敏人话原因"
    )
    stack_trace = Column(
        MYSQL_LONGTEXT, nullable=True, comment="完整堆栈（仅管理员可见）"
    )
    request_summary = Column(
        JSON, nullable=True, comment="脱敏后的请求/任务参数摘要"
    )
    is_final = Column(
        Boolean, default=True, nullable=False,
        comment="是否最终失败（异步重试中间失败为 False）",
    )
