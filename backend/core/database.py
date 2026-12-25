"""
数据库连接和会话管理
"""
import re
import urllib.parse
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

from .config import settings

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    future=True,
    pool_size=10,
    max_overflow=20,
    pool_recycle=1800,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

Base = declarative_base()


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _validate_db_name(name: str) -> None:
    """校验数据库名仅含合法标识符字符，防止拼接到 CREATE DATABASE 时被注入"""
    if not name or not _DB_NAME_RE.fullmatch(name):
        raise ValueError(f"非法数据库名: {name!r}（仅允许字母、数字、下划线）")


async def ensure_database_exists():
    """检查目标数据库是否存在，不存在则自动创建"""
    _validate_db_name(settings.DB_NAME)
    encoded_password = urllib.parse.quote_plus(settings.DB_PASSWORD)
    server_url = (
        f"mysql+aiomysql://{settings.DB_USER}:{encoded_password}"
        f"@{settings.DB_HOST}:{settings.DB_PORT}/"
    )
    server_engine = create_async_engine(server_url, echo=False, poolclass=NullPool)
    try:
        async with server_engine.begin() as conn:
            result = await conn.execute(
                text("SHOW DATABASES LIKE :db_name"),
                {"db_name": settings.DB_NAME},
            )
            if not result.fetchone():
                logger.info(f"目标数据库 {settings.DB_NAME} 不存在，正在自动创建...")
                await conn.execute(text(
                    f"CREATE DATABASE `{settings.DB_NAME}` "
                    f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                ))
                logger.info(f"目标数据库 {settings.DB_NAME} 创建成功")
            else:
                logger.info(f"目标数据库 {settings.DB_NAME} 已存在")
    finally:
        await server_engine.dispose()


async def init_db():
    """初始化数据库结构（自动建表）+ seed 默认管理员"""
    await ensure_database_exists()

    # 必须先 import 所有 model，Base.metadata 才能 create_all 出全部表
    from backend.models import (  # noqa: F401
        system_settings, meeting, user, audit_log, task_queue, error_log,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # 兼容老库：Base.metadata.create_all 不会 ALTER 已存在的表补列，
    # 统一走 information_schema 判断后 ADD COLUMN（MySQL 8 不支持 ADD COLUMN IF NOT EXISTS）

    # 兼容老库：meetings / task_queues 加错误追踪编号列
    await _upgrade_error_code_columns()

    # 兼容老库：meetings 的长文本列从 TEXT(65535 字节) 升级为 LONGTEXT
    await _upgrade_meeting_text_columns()

    # 兼容老库：OA 登录引入的 users 表新列
    await _upgrade_user_oa_columns()

    # 兼容老库：meetings 表加归属账号列（数据隔离用）
    await _upgrade_meeting_owner_column()

    # 兼容老库：task_queues 加活跃任务幂等锁列 + 唯一索引（防重复入队）
    await _upgrade_task_active_lock_key()

    # seed 默认管理员
    await _seed_default_admin()


async def _upgrade_error_code_columns():
    """给已存在的 meetings / task_queues 表补上 error_code 列（幂等）"""
    try:
        async with engine.begin() as conn:
            for table in ("meetings", "task_queues"):
                existing = {
                    r[0] for r in (
                        await conn.execute(
                            text(
                                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table"
                            ),
                            {"table": table},
                        )
                    ).all()
                }
                if "error_code" in existing:
                    continue
                await conn.execute(text(
                    f"ALTER TABLE `{table}` ADD COLUMN `error_code` "
                    "VARCHAR(32) NULL COMMENT '最后一次失败的错误追踪编号'"
                ))
                logger.info(f"{table}.error_code 已添加")
    except Exception as e:
        # 升级失败不阻断启动（错误编号暂不可用，但主流程仍可用）
        logger.warning(f"升级 error_code 列失败: {e}")


# 后续版本给 users 表追加的列：{列名: 完整列定义}
_USER_EXTRA_COLUMNS = {
    "auth_source": "VARCHAR(20) NOT NULL DEFAULT 'local' COMMENT '账号来源：local/oa'",
    "job_title": "VARCHAR(64) NULL COMMENT '岗位'",
    "is_active": "TINYINT(1) NOT NULL DEFAULT 1 COMMENT '是否启用（禁用后无法登录）'",
    "last_login_at": "DATETIME NULL COMMENT '最后登录时间'",
}


async def _upgrade_user_oa_columns():
    """给已存在的 users 表补上后续版本新增的列（幂等）

    注意：MySQL 8 不支持 `ADD COLUMN IF NOT EXISTS`，必须查 information_schema
    后再执行普通 ADD COLUMN，否则语句 1064 报错、老库会一直缺列。
    """
    try:
        async with engine.begin() as conn:
            existing = {
                r[0] for r in (
                    await conn.execute(text(
                        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'"
                    ))
                ).all()
            }
            for column, ddl in _USER_EXTRA_COLUMNS.items():
                if column in existing:
                    continue
                await conn.execute(text(f"ALTER TABLE `users` ADD COLUMN `{column}` {ddl}"))
                logger.info(f"users.{column} 已添加")
    except Exception as e:
        # 升级失败不阻断启动（OA 登录会不可用，但本地账号仍可用）
        logger.warning(f"升级 users 表新增列失败: {e}")


async def _upgrade_meeting_owner_column():
    """给已存在的 meetings 表补上 owner_loginid 列，并把历史数据回填给默认管理员

    背景：会议数据按创建人隔离（普通用户只看自己的，管理员看全部）。
    老库里已有会议没有归属信息，若留空则谁都看不到（孤儿数据），
    因此统一回填给 .env 里配置的默认管理员账号 —— 管理员仍可访问，
    普通用户不会误看到他人历史数据。

    幂等：列已存在则跳过 ADD；回填只处理 owner_loginid 为 NULL 的行。
    """
    try:
        async with engine.begin() as conn:
            existing = {
                r[0] for r in (
                    await conn.execute(text(
                        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'meetings'"
                    ))
                ).all()
            }
            if "owner_loginid" not in existing:
                await conn.execute(text(
                    "ALTER TABLE `meetings` ADD COLUMN `owner_loginid` "
                    "VARCHAR(50) NULL COMMENT '归属账号 loginid'"
                ))
                logger.info("meetings.owner_loginid 已添加")

            # 索引单独判断（列已存在但索引缺失的情况也要补上）
            indexes = {
                r[0] for r in (
                    await conn.execute(text(
                        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'meetings'"
                    ))
                ).all()
            }
            if "ix_meetings_owner_loginid" not in indexes:
                await conn.execute(text(
                    "ALTER TABLE `meetings` ADD INDEX `ix_meetings_owner_loginid` "
                    "(`owner_loginid`)"
                ))
                logger.info("meetings.owner_loginid 索引已添加")

            # 历史数据回填给默认管理员（只处理 NULL 的行，重复执行不会误改）
            result = await conn.execute(
                text("UPDATE `meetings` SET `owner_loginid` = :admin "
                     "WHERE `owner_loginid` IS NULL OR `owner_loginid` = ''"),
                {"admin": settings.DEFAULT_ADMIN_USER},
            )
            if result.rowcount:
                logger.info(
                    f"已把 {result.rowcount} 条历史会议的归属回填给 {settings.DEFAULT_ADMIN_USER}"
                )
    except Exception as e:
        # 归属列/回填是关键升级步骤，失败必须暴露出来，不能假装启动成功
        logger.error(f"升级 meetings.owner_loginid 失败: {e}", exc_info=True)
        raise


async def _upgrade_task_active_lock_key():
    """给老库的 task_queues 补上 active_lock_key 列、回填存量活跃任务并建唯一索引（幂等）

    说明：SQLAlchemy Enum(TaskType) 默认把枚举成员名（TRANSCRIBE /
    GENERATE_MINUTES）写入 MySQL enum，而服务层入队锁 key 使用 type.value
    （transcribe / minutes），这里用 CASE 对齐成同一套 key，避免回填值与
    新入队值不一致导致唯一索引失效。
    """
    try:
        async with engine.begin() as conn:
            existing = {
                r[0] for r in (
                    await conn.execute(text(
                        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'task_queues'"
                    ))
                ).all()
            }
            if "active_lock_key" not in existing:
                await conn.execute(text(
                    "ALTER TABLE `task_queues` ADD COLUMN `active_lock_key` "
                    "VARCHAR(64) NULL COMMENT '活跃任务幂等锁：{meeting_id}:{type}，终态置 NULL'"
                ))
                logger.info("task_queues.active_lock_key 已添加")

            # 清理历史重复活跃行：同一 (meeting_id, type) 只保留最新一条，其余置 FAILED
            await conn.execute(text(
                "UPDATE `task_queues` t "
                "JOIN ("
                "  SELECT meeting_id, type, MAX(id) AS keep_id "
                "  FROM `task_queues` "
                "  WHERE status IN ('PENDING', 'RUNNING', 'RETRY') "
                "  GROUP BY meeting_id, type "
                "  HAVING COUNT(*) > 1"
                ") d ON t.meeting_id = d.meeting_id AND t.type = d.type AND t.id <> d.keep_id "
                "SET t.status = 'FAILED', t.active_lock_key = NULL, "
                "    t.error_message = '检测到重复活跃任务，已自动终止', "
                "    t.progress_text = '失败（重复活跃任务）' "
                "WHERE t.status IN ('PENDING', 'RUNNING', 'RETRY')"
            ))

            # 回填活跃任务锁 key
            await conn.execute(text(
                "UPDATE `task_queues` SET `active_lock_key` = CONCAT("
                "  `meeting_id`, ':', "
                "  CASE `type` WHEN 'GENERATE_MINUTES' THEN 'minutes' ELSE LOWER(`type`) END"
                ") WHERE `status` IN ('PENDING', 'RUNNING', 'RETRY') "
                "AND `active_lock_key` IS NULL"
            ))

            # 只要 active_lock_key 上已有任意唯一索引（新库可能叫 active_lock_key，
            # 老库叫 uq_task_queues_active_lock），就不重复创建第二个等价唯一索引
            existing_unique = (await conn.execute(text(
                "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'task_queues' "
                "AND COLUMN_NAME = 'active_lock_key' AND NON_UNIQUE = 0"
            ))).all()
            if not existing_unique:
                await conn.execute(text(
                    "ALTER TABLE `task_queues` ADD UNIQUE INDEX "
                    "`uq_task_queues_active_lock` (`active_lock_key`)"
                ))
                logger.info("task_queues.uq_task_queues_active_lock 唯一索引已添加")
    except Exception as e:
        logger.error(f"升级 task_queues.active_lock_key 失败: {e}", exc_info=True)
        raise


# 需要升级为 LONGTEXT 的列：{列名: 完整列定义}
# 注意 MODIFY COLUMN 不写全属性会重置 NULL/NOT NULL 与列注释，这里写全。
_LONGTEXT_COLUMNS = {
    "transcript_markdown": "LONGTEXT NULL COMMENT '转写 Markdown 全文'",
    "meeting_minutes": "LONGTEXT NULL COMMENT '会议纪要（LLM 生成）'",
}


async def _upgrade_meeting_text_columns():
    """把 meetings 的长文本列升级为 LONGTEXT（幂等，可重复执行）

    MySQL 的 TEXT 上限 65,535 字节，长会议转写会报 DataError(1406)。
    先查 information_schema 判断当前类型，只在需要时 ALTER 一次，
    避免每次启动都触发一次表重建。
    """
    try:
        async with engine.begin() as conn:
            rows = (await conn.execute(text(
                "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'meetings' "
                "AND COLUMN_NAME IN ('transcript_markdown', 'meeting_minutes')"
            ))).all()
            for column_name, data_type in rows:
                if (data_type or "").lower() == "longtext":
                    continue  # 已是 LONGTEXT，跳过
                ddl = _LONGTEXT_COLUMNS.get(column_name)
                if not ddl:
                    continue
                await conn.execute(text(
                    f"ALTER TABLE `meetings` MODIFY COLUMN `{column_name}` {ddl}"
                ))
                logger.info(f"meetings.{column_name} 已由 TEXT 升级为 LONGTEXT")
    except Exception as e:
        # 升级失败不阻断启动（只是长文本仍受 TEXT 64KB 限制）
        logger.warning(f"升级 meetings 长文本列为 LONGTEXT 失败: {e}")


async def _seed_default_admin():
    """默认管理员账号的初始化与同步

    管理员的登录信息以 .env（DEFAULT_ADMIN_USER / DEFAULT_ADMIN_PASSWORD / DEFAULT_ADMIN_NAME）
    为唯一来源，每次启动都会对齐：

    1. users 表为空 → 创建管理员
    2. 管理员账号已存在 → 密码与 .env 不一致时，按 .env 重置密码
       （运维改 .env 后重启即生效）
       is_admin 不动，避免覆盖运维手动做的降权操作
    """
    from backend.core.config import settings
    from backend.core.security import hash_password, verify_password
    from backend.models.user import User
    from sqlalchemy import select

    async with AsyncSessionLocal() as session:
        result = await session.execute(select(User).limit(1))
        existing = result.scalar_one_or_none()

        if existing is None:
            # —— 首次启动：建管理员 ——
            salt_hex, hash_hex = hash_password(settings.DEFAULT_ADMIN_PASSWORD)
            admin = User(
                loginid=settings.DEFAULT_ADMIN_USER,
                password_hash=hash_hex,
                salt=salt_hex,
                name=settings.DEFAULT_ADMIN_NAME,
                department="系统管理",
                job_title="管理员",
                auth_source="local",
                is_admin=True,
            )
            session.add(admin)
            await session.commit()
            logger.info(
                f"已创建默认管理员账号: {settings.DEFAULT_ADMIN_USER}"
            )
            return

        # —— 已有账号：对齐 .env 里的管理员凭据 ——
        admin = (await session.execute(
            select(User).where(User.loginid == settings.DEFAULT_ADMIN_USER)
        )).scalar_one_or_none()
        if admin is None:
            logger.info(
                f"users 表非空但不存在管理员账号 {settings.DEFAULT_ADMIN_USER}，跳过同步"
            )
            return

        if (admin.auth_source or "local") != "local":
            logger.warning(
                f"账号 {settings.DEFAULT_ADMIN_USER} 的 auth_source="
                f"{admin.auth_source}，不是本地账号，跳过密码同步"
            )
            return

        # 用 verify 判断「库里的密码是否已经等于 .env 里的密码」
        if admin.salt and verify_password(
            settings.DEFAULT_ADMIN_PASSWORD, admin.salt, admin.password_hash
        ):
            # 密码一致，只同步展示名
            if admin.name != settings.DEFAULT_ADMIN_NAME:
                admin.name = settings.DEFAULT_ADMIN_NAME
                await session.commit()
                logger.info(f"管理员 {admin.loginid} 的显示名已同步为 {settings.DEFAULT_ADMIN_NAME}")
            return

        # 密码不一致 → 按 .env 重置
        salt_hex, hash_hex = hash_password(settings.DEFAULT_ADMIN_PASSWORD)
        admin.salt = salt_hex
        admin.password_hash = hash_hex
        admin.name = settings.DEFAULT_ADMIN_NAME
        await session.commit()
        logger.warning(
            f"管理员账号 {admin.loginid} 的密码与 .env 中 DEFAULT_ADMIN_PASSWORD 不一致，"
            f"已按 .env 重置"
        )