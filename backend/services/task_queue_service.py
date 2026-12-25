"""
后台任务队列服务

设计：
- DB 表 (task_queues) + asyncio 守护协程 (worker_loop)
- lifespan 启动时 spawn 一个 worker，每秒扫一次 PENDING/RETRY 且 next_run_at<=now 的行
- 用 SELECT ... FOR UPDATE SKIP LOCKED（MySQL 8.0+）原子认领，避免多 worker 抢同一任务
- 执行过程分阶段更新 progress / progress_text，前端轮询可见
- 失败按 attempts/max_attempts 决定 retry（指数退避）或 failed

执行步骤：
1. enqueue(...) 创建任务行，状态 PENDING
2. worker_loop 每秒 claim_next_pending() 一条
3. 根据 task.type 调 _run_transcribe / _run_minutes
4. 业务代码调 update_progress() 更新进度
5. 完成后 mark_success()，失败调 mark_retry_or_failed()
"""
from __future__ import annotations

import asyncio
import os
import socket
import traceback
from datetime import timedelta
from typing import Optional

from loguru import logger
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.core.database import AsyncSessionLocal
from backend.core.datetime_utils import get_current_time
from backend.models.meeting import Meeting, MeetingStatus, TranscriptSegment
from backend.models.task_queue import TaskQueue, TaskStatus, TaskType
from backend.services.asr_service import asr_service
from backend.services.meeting_service import generate_minutes, snapshot_meeting_minutes
from backend.services.oss_service import oss_service
from backend.services.template_service import load_templates
from backend.services.audit_service import record_action
from backend.services.error_service import (
    generate_error_code,
    humanize_error,
    record_error,
)


CANCELLED_BY_USER_MESSAGE = "用户已取消"

_ACTIVE_STATUSES = (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.RETRY)

_DUPLICATE_ACTIVE_MESSAGES = {
    TaskType.TRANSCRIBE: "转写进行中，请勿重复提交",
    TaskType.GENERATE_MINUTES: "会议纪要生成进行中，请勿重复提交",
}


class DuplicateActiveTaskError(Exception):
    """同一会议同一类型已有活跃任务（应用层检查或数据库唯一索引兜底）"""

    def __init__(self, task_type: TaskType, message: Optional[str] = None):
        self.task_type = task_type
        self.message = message or _DUPLICATE_ACTIVE_MESSAGES.get(
            task_type, "任务进行中，请勿重复提交"
        )
        super().__init__(self.message)


def is_mysql_deadlock_error(exc: BaseException) -> bool:
    """判断是否为 MySQL InnoDB 1213 死锁（并发入队时 UPDATE + INSERT 可能触发）"""
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None)
    if args and args[0] == 1213:
        return True
    return "deadlock" in str(exc).lower()


def _resolve_stack_trace(
    exc: Optional[BaseException], stack_trace: Optional[str]
) -> Optional[str]:
    if stack_trace:
        return stack_trace
    if exc is not None:
        return "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        )
    return None


async def _task_was_cancelled(session: AsyncSession, task_id: int) -> bool:
    """重新读取任务状态，判断是否已被用户手动取消"""
    task = await session.get(TaskQueue, task_id)
    return (
        task is not None
        and task.status == TaskStatus.FAILED
        and task.error_message == CANCELLED_BY_USER_MESSAGE
    )


# ——— worker 实例标识（同一进程内按 worker 名区分）———
def _make_instance_id(name: str) -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{name}"


# ——— 生命周期信号（lifespan 控制 worker 退出）——
_shutdown_event: Optional[asyncio.Event] = None


def install_shutdown_event(event: asyncio.Event) -> None:
    """由 lifespan 调用，注册关闭信号"""
    global _shutdown_event
    _shutdown_event = event


# ——— 重试退避 ———
def _backoff_seconds(attempts: int) -> int:
    """指数退避：第 N 次失败后等 N^2 秒（上限 5 分钟）"""
    return min(60 * (2 ** max(attempts - 1, 0)), 300)


# ——— 任务创建（API 层调用）——

async def enqueue(
    db: AsyncSession,
    *,
    type: TaskType,
    meeting_id: int,
    max_attempts: int = 3,
    commit: bool = True,
) -> TaskQueue:
    """创建一条 PENDING 任务，立即返回。worker_loop 会自动认领

    幂等控制：
    - 应用层先查是否已有同会议同类型活跃任务（PENDING/RUNNING/RETRY）或
      同 active_lock_key 任务，有则抛 DuplicateActiveTaskError
    - 数据库层 active_lock_key 唯一索引兜底并发竞态，捕获 IntegrityError
      回滚并转换为 DuplicateActiveTaskError

    commit=False 时只 flush 不提交，便于调用方把业务状态更新与入队放在
    同一个事务里原子提交（由调用方负责 commit/rollback）。
    """
    lock_key = f"{meeting_id}:{type.value}"
    existing = await db.execute(
        select(TaskQueue.id).where(
            or_(
                TaskQueue.active_lock_key == lock_key,
                and_(
                    TaskQueue.meeting_id == meeting_id,
                    TaskQueue.type == type,
                    TaskQueue.status.in_(_ACTIVE_STATUSES),
                ),
            )
        ).limit(1)
    )
    if existing.scalar_one_or_none() is not None:
        raise DuplicateActiveTaskError(type)

    task = TaskQueue(
        type=type,
        meeting_id=meeting_id,
        status=TaskStatus.PENDING,
        attempts=0,
        max_attempts=max_attempts,
        progress=0,
        progress_text="等待执行",
        error_code=None,
        active_lock_key=lock_key,
        next_run_at=get_current_time(),
    )
    db.add(task)
    try:
        if commit:
            await db.commit()
            await db.refresh(task)
        else:
            await db.flush()
    except IntegrityError as exc:
        # 并发竞态穿透应用层校验：由 MySQL 唯一索引拦截
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning(
            f"task_queue enqueue 并发冲突被唯一索引拦截: type={type.value} meeting_id={meeting_id}"
        )
        raise DuplicateActiveTaskError(type) from exc
    except OperationalError as exc:
        if not is_mysql_deadlock_error(exc):
            raise
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning(
            f"task_queue enqueue 并发死锁被拦截: type={type.value} meeting_id={meeting_id}"
        )
        raise DuplicateActiveTaskError(type) from exc
    logger.info(f"task_queue enqueue: id={task.id} type={type.value} meeting_id={meeting_id}")
    return task


async def get_latest_for_meeting(db: AsyncSession, meeting_id: int) -> TaskQueue | None:
    """获取某会议最新一条任务（用于前端轮询）"""
    row = await db.execute(
        select(TaskQueue)
        .where(TaskQueue.meeting_id == meeting_id)
        .order_by(TaskQueue.id.desc())
        .limit(1)
    )
    return row.scalar_one_or_none()


# ——— worker 主循环 ———

async def worker_loop(task_types: tuple[TaskType, ...], name: str = "worker") -> None:
    """按任务类型过滤的常驻 worker：每秒扫一次、认领一条任务执行

    lifespan 会分别启动「转写 worker」和「纪要 worker」，避免长 LLM 任务
    把其他会议的转写全部堵在队列里。

    退出条件：_shutdown_event 被 set（lifespan 退出时设置）
    """
    instance_id = _make_instance_id(name)
    type_names = [t.value for t in task_types]
    logger.info(f"task_queue_worker started: instance={instance_id} types={type_names}")

    assert _shutdown_event is not None, "worker_loop 启动前必须 install_shutdown_event"

    while not _shutdown_event.is_set():
        try:
            claimed = await _try_claim_one(task_types, instance_id)
            if claimed:
                await _dispatch(claimed)
            else:
                # 没有任务可执行，等 1 秒
                try:
                    await asyncio.wait_for(_shutdown_event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            logger.info("task_queue_worker cancelled")
            break
        except Exception as e:
            logger.error(f"task_queue_worker_loop 异常: {e}", exc_info=True)
            try:
                await asyncio.wait_for(_shutdown_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    logger.info("task_queue_worker stopped")


async def _try_claim_one(
    task_types: tuple[TaskType, ...], instance_id: str
) -> TaskQueue | None:
    """原子认领一条 pending 任务（用独立 session，不挂在请求上）"""
    async with AsyncSessionLocal() as session:
        async with session.begin():
            row = await session.execute(
                select(TaskQueue)
                .where(
                    TaskQueue.type.in_(task_types),
                    TaskQueue.status.in_([TaskStatus.PENDING, TaskStatus.RETRY]),
                    TaskQueue.next_run_at <= get_current_time(),
                )
                .order_by(TaskQueue.id.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            task = row.scalar_one_or_none()
            if task is None:
                return None
            task.status = TaskStatus.RUNNING
            task.attempts += 1
            task.locked_by = instance_id
            task.locked_at = get_current_time()
            task.progress_text = "已认领，准备执行"
            return task


async def recover_running_tasks() -> int:
    """启动时回收上次进程遗留的 RUNNING 任务

    进程崩溃 / 被 kill 时，已认领的任务不会走到 success/retry，会永远停在
    RUNNING，前端进度卡死。这里在 worker 启动前统一重置：

    - 未达 max_attempts → 重新排为 RETRY，立即可被认领
    - 已达 max_attempts → 置 FAILED，并把会议标记为失败

    ⚠️ 前提是单实例部署（本项目的 compose 只起一个 backend）。
    若将来横向扩容，需要改成基于 locked_at 心跳的租约回收，否则一个实例
    重启会把其他实例正在跑的任务抢回来。
    """
    recovered = 0
    pending_error_records: list[dict] = []
    async with AsyncSessionLocal() as session:
        async with session.begin():
            rows = (await session.execute(
                select(TaskQueue).where(TaskQueue.status == TaskStatus.RUNNING)
            )).scalars().all()
            for task in rows:
                task.locked_by = None
                task.locked_at = None
                if task.attempts < task.max_attempts:
                    task.status = TaskStatus.RETRY
                    task.next_run_at = get_current_time()
                    task.progress_text = "进程重启，任务已重新排队"
                else:
                    task.status = TaskStatus.FAILED
                    task.active_lock_key = None
                    task.progress_text = "失败（进程重启时已达最大尝试次数）"
                    raw_error = task.error_message or "进程重启导致任务中断"
                    source = f"task.{task.type.value}"
                    human_reason = (
                        raw_error
                        if raw_error == "进程重启导致任务中断"
                        else humanize_error(raw_error, source=source)
                    )
                    error_code = generate_error_code()
                    pending_error_records.append({
                        "source": source,
                        "category": "task",
                        "meeting_id": task.meeting_id,
                        "task_id": task.id,
                        "exception_type": "TaskInterrupted",
                        "exception_message": raw_error,
                        "user_message": human_reason,
                        "request_summary": {
                            "task_type": task.type.value,
                            "attempts": task.attempts,
                            "max_attempts": task.max_attempts,
                            "recovered_on_startup": True,
                        },
                        "is_final": True,
                        "error_code": error_code,
                    })
                    task.error_message = human_reason
                    task.error_code = error_code
                    m = await session.get(Meeting, task.meeting_id)
                    if m is not None and m.status != MeetingStatus.READY:
                        preserve_existing = (
                            task.type == TaskType.GENERATE_MINUTES
                            and (
                                m.status in (MeetingStatus.TRANSCRIBED, MeetingStatus.READY)
                                or bool(m.transcript_markdown)
                            )
                        )
                        if not preserve_existing:
                            m.status = MeetingStatus.FAILED
                            m.error_message = human_reason
                            m.error_code = error_code
                recovered += 1
    # 事务提交后再写错误追踪：不在业务 AsyncSession 上下文内嵌套新 session
    for record in pending_error_records:
        await record_error(**record)
    if recovered:
        logger.warning(f"启动时回收了 {recovered} 个遗留 RUNNING 任务")
    return recovered


async def _dispatch(task: TaskQueue) -> None:
    """根据 type 分派到对应执行函数"""
    logger.info(f"task_queue_worker claimed: id={task.id} type={task.type.value} "
                f"meeting_id={task.meeting_id} attempts={task.attempts}")
    try:
        if task.type == TaskType.TRANSCRIBE:
            await _run_transcribe(task.id)
        elif task.type == TaskType.GENERATE_MINUTES:
            await _run_minutes(task.id)
        else:
            logger.error(f"未知任务类型: {task.type}")
            await _mark_failed_by_id(task.id, f"未知任务类型: {task.type}")
    except asyncio.CancelledError as e:
        # 服务关闭时 worker 被 cancel：不能让任务永远停在 RUNNING
        logger.warning(f"task_id={task.id} 被中断，重新排队")
        try:
            await mark_retry_or_failed(
                task.id,
                task.meeting_id,
                "服务关闭，任务中断",
                exc=e,
                stack_trace=traceback.format_exc(),
            )
        except Exception as e:
            logger.warning(f"中断任务回写失败（启动时会统一回收）: {e}")
        raise
    except Exception as e:
        logger.error(f"_dispatch 顶层异常: {e}", exc_info=True)
        try:
            await mark_retry_or_failed(
                task.id,
                task.meeting_id,
                f"任务执行异常: {e}",
                exc=e,
                stack_trace=traceback.format_exc(),
            )
        except Exception as inner:
            logger.warning(f"异常任务回写失败（启动时会统一回收）: {inner}")


# ——— 进度/状态辅助（独立 session，避免污染业务事务）——

async def update_progress(task_id: int, progress: int, text: str) -> None:
    """更新进度（前端轮询可见）"""
    async with AsyncSessionLocal() as session:
        async with session.begin():
            task = await session.get(TaskQueue, task_id)
            if task is None:
                return
            if (
                task.status == TaskStatus.FAILED
                and task.error_message == CANCELLED_BY_USER_MESSAGE
            ):
                return
            task.progress = progress
            task.progress_text = text


async def mark_success(task_id: int) -> None:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            task = await session.get(TaskQueue, task_id)
            if task is None:
                return
            if (
                task.status == TaskStatus.FAILED
                and task.error_message == CANCELLED_BY_USER_MESSAGE
            ):
                logger.info(f"task_queue_worker task_id={task_id} 已被用户取消，跳过成功写回")
                return
            task.status = TaskStatus.SUCCESS
            task.progress = 100
            task.progress_text = "完成"
            task.error_message = None
            task.error_code = None
            task.locked_by = None
            task.locked_at = None
            task.active_lock_key = None
    logger.info(f"task_queue_worker task_id={task_id} success")


async def _mark_failed_by_id(task_id: int, error: str) -> None:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            task = await session.get(TaskQueue, task_id)
            if task is None:
                return
            task.status = TaskStatus.FAILED
            task.error_message = error
            task.progress_text = "失败"
            task.locked_by = None
            task.locked_at = None
            task.active_lock_key = None
    logger.error(f"task_queue_worker task_id={task_id} failed: {error}")


async def mark_retry_or_failed(
    task_id: int,
    meeting_id: int,
    error: str,
    exc: Optional[BaseException] = None,
    stack_trace: Optional[str] = None,
) -> None:
    """失败后：未超 max_attempts → RETRY + 指数退避；否则 FAILED + 改 meeting.status=FAILED

    注意：GENERATE_MINUTES 耗尽重试时，如果会议已有转写内容（或原状态是
    TRANSCRIBED/READY），不覆盖会议状态，避免把已有转写的会议打成不可恢复的
    FAILED；错误信息保留在任务行本身。
    """
    final_failed = False
    task_type: Optional[TaskType] = None
    error_record: Optional[dict] = None
    async with AsyncSessionLocal() as session:
        async with session.begin():
            task = await session.get(TaskQueue, task_id)
            if task is None:
                return
            if (
                task.status == TaskStatus.FAILED
                and task.error_message == CANCELLED_BY_USER_MESSAGE
            ):
                logger.info(
                    f"task_queue_worker task_id={task_id} 已被用户取消，跳过失败写回"
                )
                return
            task_type = task.type
            source = f"task.{task_type.value}"
            human_reason = humanize_error(error, source=source, exc=exc)
            resolved_stack = _resolve_stack_trace(exc, stack_trace)
            exception_type = type(exc).__name__ if exc is not None else None
            is_final = task.attempts >= task.max_attempts

            error_code = generate_error_code()
            error_record = {
                "source": source,
                "category": "task",
                "meeting_id": meeting_id,
                "task_id": task_id,
                "exception_type": exception_type,
                "exception_message": error,
                "user_message": human_reason,
                "stack_trace": resolved_stack,
                "request_summary": {
                    "task_type": task_type.value,
                    "attempts": task.attempts,
                    "max_attempts": task.max_attempts,
                    "status": task.status.value if task.status else None,
                },
                "is_final": is_final,
                "error_code": error_code,
            }

            if task.attempts < task.max_attempts:
                task.status = TaskStatus.RETRY
                task.next_run_at = get_current_time() + timedelta(
                    seconds=_backoff_seconds(task.attempts)
                )
                task.progress_text = f"失败，{_backoff_seconds(task.attempts)}s 后重试"
                task.error_message = human_reason
                task.error_code = None
                task.locked_by = None
                task.locked_at = None
                logger.warning(
                    f"task_queue_worker task_id={task_id} retry: "
                    f"attempts={task.attempts}/{task.max_attempts} err={error}"
                )
            else:
                task.status = TaskStatus.FAILED
                task.progress_text = "失败（已重试耗尽）"
                task.error_message = human_reason
                task.error_code = error_code
                task.locked_by = None
                task.locked_at = None
                task.active_lock_key = None
                logger.error(
                    f"task_queue_worker task_id={task_id} failed (exhausted): {error}"
                )
                # 仅在没有可保留的转写结果时才把会议置为 FAILED
                m = await session.get(Meeting, meeting_id)
                if m:
                    preserve_existing = (
                        task_type == TaskType.GENERATE_MINUTES
                        and (
                            m.status in (MeetingStatus.TRANSCRIBED, MeetingStatus.READY)
                            or bool(m.transcript_markdown)
                        )
                    )
                    if preserve_existing:
                        logger.warning(
                            f"会议 {meeting_id} 已有转写内容或状态 {m.status.value}，"
                            f"纪要任务耗尽后保留原状态（错误记录在任务 {task_id}）"
                        )
                    else:
                        m.status = MeetingStatus.FAILED
                        m.error_message = human_reason
                        m.error_code = error_code
                final_failed = True

    # 事务提交后再写错误追踪：不在业务 AsyncSession 上下文内嵌套打开新 session
    if error_record is not None:
        await record_error(**error_record)

    # 事务外写审计：不在业务 AsyncSession 上下文内嵌套打开新 session
    if final_failed and task_type is not None:
        action_name = (
            "meeting.transcribe_fail"
            if task_type == TaskType.TRANSCRIBE
            else "meeting.minutes_fail"
        )
        try:
            await record_action(
                actor=None,
                action=action_name,
                target_type="meeting",
                target_id=str(meeting_id),
                result="fail",
                detail={"task_id": task_id, "error": error[:500]},
            )
        except Exception as e:
            logger.warning(f"audit 写入失败: {e}")


# ——— 转写任务 ———

async def _run_transcribe(task_id: int) -> None:
    """执行 ASR 转写：下载 → ASR → 写回。分阶段更新进度。"""
    # 先取出 meeting_id（不挂在 task session 里，避免后续 session 切换）
    async with AsyncSessionLocal() as session:
        task = await session.get(TaskQueue, task_id)
        if task is None:
            return
        meeting_id = task.meeting_id

    tmp_path: Optional[str] = None
    try:
        await update_progress(task_id, 5, "加载会议信息")
        async with AsyncSessionLocal() as session:
            m = await session.get(
                Meeting, meeting_id, options=[selectinload(Meeting.segments)]
            )
            if m is None:
                await _mark_failed_by_id(task_id, "会议不存在")
                return
            if not m.oss_object_key:
                await _mark_failed_by_id(task_id, "OSS 对象键缺失")
                return
            m.status = MeetingStatus.TRANSCRIBING
            await session.commit()

        await update_progress(task_id, 30, "下载音频")
        async with AsyncSessionLocal() as session:
            m = await session.get(Meeting, meeting_id)
            object_key = m.oss_object_key if m else None
        if not object_key:
            await _mark_failed_by_id(task_id, "会议对象键已丢失")
            return
        # 流式下载到临时文件，避免大音频完整进内存；上传给 ASR 时用文件句柄
        tmp_path = await oss_service.download_to_file(object_key)

        await update_progress(task_id, 50, "ASR 转写中（可能数分钟）")
        async with AsyncSessionLocal() as session:
            m = await session.get(Meeting, meeting_id)
            file_name = m.file_name if m else "audio"
        result = await asr_service.transcribe_file(file_name, tmp_path)

        await update_progress(task_id, 95, "写入数据库")
        async with AsyncSessionLocal() as session:
            if await _task_was_cancelled(session, task_id):
                logger.info(
                    f"task_id={task_id} 已被用户取消，放弃写回转写结果 meeting={meeting_id}"
                )
                return
            m = await session.get(
                Meeting, meeting_id, options=[selectinload(Meeting.segments)]
            )
            if m is None:
                await _mark_failed_by_id(task_id, "会议在写入前被删除")
                return
            m.transcript_markdown = result["markdown"]
            m.speaker_cnt = result["speaker_cnt"]
            m.status = MeetingStatus.TRANSCRIBED
            m.error_message = None
            m.error_code = None
            for seg in m.segments:
                await session.delete(seg)
            await session.flush()
            for item in result["segments"]:
                session.add(TranscriptSegment(
                    meeting_id=m.id,
                    speaker=str(item.get("speaker")),
                    start_time=item.get("start"),
                    end_time=item.get("end"),
                    text=item.get("text"),
                ))
            await session.commit()

        await mark_success(task_id)
        logger.info(f"会议 {meeting_id} 转写完成: speaker_cnt={result.get('speaker_cnt')}")
    except Exception as e:
        logger.error(f"会议 {meeting_id} 转写失败: {e}", exc_info=True)
        await mark_retry_or_failed(
            task_id,
            meeting_id,
            str(e),
            exc=e,
            stack_trace=traceback.format_exc(),
        )
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as cleanup_err:
                logger.warning(f"清理转写临时文件失败 {tmp_path}: {cleanup_err}")


# ——— 纪要生成任务 ———

async def _run_minutes(task_id: int) -> None:
    """执行 LLM 纪要生成：读转写 + 元数据 → 模板填充 → LLM → 写回"""
    async with AsyncSessionLocal() as session:
        task = await session.get(TaskQueue, task_id)
        if task is None:
            return
        meeting_id = task.meeting_id

    try:
        await update_progress(task_id, 10, "加载会议与转写")
        async with AsyncSessionLocal() as session:
            m = await session.get(Meeting, meeting_id)
            if m is None:
                await _mark_failed_by_id(task_id, "会议不存在")
                return
            if not m.transcript_markdown:
                await _mark_failed_by_id(task_id, "转写尚未完成")
                return
            meeting_time = m.meeting_time or ""
            meeting_topic = m.meeting_topic or ""
            meeting_agenda = m.meeting_agenda or ""
            meeting_address = m.meeting_address or ""
            speaker_names = m.speaker_names or []
            speaker_titles = m.speaker_titles or []
            speaker_cnt = m.speaker_cnt or 0
            template_key = m.template_key or "标准会议纪要"
            transcript = m.transcript_markdown

        # 模板（文件 I/O 卸载到线程池，避免阻塞 worker 事件循环）
        templates = await asyncio.to_thread(load_templates)
        template_content = (
            templates.get(template_key) or templates.get("标准会议纪要") or ""
        )
        if not template_content:
            await _mark_failed_by_id(task_id, f"模板不存在: {template_key}")
            return

        # 替换说话人
        transcript_processed = _replace_speaker_names(
            transcript, speaker_names, speaker_titles
        )
        speaker_map = _build_speaker_map(speaker_names, speaker_titles, speaker_cnt)
        participants = _format_participants(speaker_names, speaker_titles)

        await update_progress(task_id, 40, "调用 LLM 生成纪要")
        minutes = await generate_minutes(
            meeting_time=meeting_time,
            meeting_topic=meeting_topic,
            meeting_agenda=meeting_agenda,
            meeting_address=meeting_address,
            participants=participants,
            speaker_map=speaker_map,
            template=template_content,
            transcript=transcript_processed,
        )

        await update_progress(task_id, 95, "写入数据库")
        async with AsyncSessionLocal() as session:
            if await _task_was_cancelled(session, task_id):
                logger.info(
                    f"task_id={task_id} 已被用户取消，放弃写回纪要结果 meeting={meeting_id}"
                )
                return
            m = await session.get(Meeting, meeting_id)
            if m is None:
                await _mark_failed_by_id(task_id, "会议在写入前被删除")
                return
            # 覆盖前先快照旧纪要（保留最近 10 个历史版本）
            await snapshot_meeting_minutes(
                session, m, "llm", None, new_content=minutes
            )
            m.meeting_minutes = minutes
            if m.status in (MeetingStatus.TRANSCRIBED, MeetingStatus.FAILED):
                m.status = MeetingStatus.READY
                m.error_message = None
                m.error_code = None
            await session.commit()

        await mark_success(task_id)
        logger.info(f"会议 {meeting_id} 纪要生成完成: length={len(minutes)}")
    except Exception as e:
        logger.error(f"会议 {meeting_id} 纪要生成失败: {e}", exc_info=True)
        await mark_retry_or_failed(
            task_id,
            meeting_id,
            str(e),
            exc=e,
            stack_trace=traceback.format_exc(),
        )


# ——— 内部辅助（和原 api/meeting.py 重复的 helper，复制过来避免循环依赖）——

import re  # noqa: E402


def _replace_speaker_names(content: str, speaker_names: list, speaker_titles: list) -> str:
    """说话人0/1/... → 真实姓名(职称)。用数字边界防说话人10 被说话人1 误伤"""
    for i, name in enumerate(speaker_names):
        name = (name or "").strip()
        title = (
            speaker_titles[i].strip()
            if i < len(speaker_titles) and speaker_titles[i]
            else ""
        )
        if name or title:
            full = name if not title else f"{name}({title})"
            content = re.sub(rf"说话人{i}(?!\d)", full, content)
    return content


def _build_speaker_map(speaker_names: list, speaker_titles: list, cnt: int) -> str:
    """说话人0 -> 张三(CEO)"""
    lines = []
    for i in range(cnt):
        name = (speaker_names[i] if i < len(speaker_names) else "") or ""
        title = (speaker_titles[i] if i < len(speaker_titles) else "") or ""
        name = name.strip()
        title = title.strip()
        if name or title:
            full = name if not title else f"{name}({title})"
            lines.append(f"说话人{i} -> {full}")
        else:
            lines.append(f"说话人{i} -> 说话人{i}")
    return "\n".join(lines)


def _format_participants(speaker_names: list, speaker_titles: list) -> str:
    """'张三(CEO)、李四(CTO)'"""
    parts = []
    for i, name in enumerate(speaker_names):
        name = (name or "").strip()
        title = (
            speaker_titles[i].strip()
            if i < len(speaker_titles) and speaker_titles[i]
            else ""
        )
        if name or title:
            full = name if not title else f"{name}({title})"
            parts.append(full)
    return "、".join(parts) if parts else "未填写"
