"""数据库引擎、连接池与请求级事务会话入口。"""
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.biz_no import (  # noqa: F401 — 兼容旧 import 路径
    BIZ_CU,
    BIZ_OD,
    BIZ_OT,
    BIZ_PA,
    BIZ_PW,
    BIZ_RA,
    BIZ_RW,
    BIZ_VI,
    TABLE_DELIVERY,
    TABLE_NONE,
    TABLE_TAKEAWAY,
    generate_no,
    payment_biz,
    refund_biz,
    resolve_table_parts,
    store_code,
    table_code,
)
from app.core.config import get_settings

settings = get_settings()

# 连接池按 gunicorn worker 估算：每 worker 约 pool_size+max_overflow；
# 总连接 ≈ workers × (pool_size + max_overflow)，须小于 MySQL max_connections。
_pool_size = max(5, int(getattr(settings, "db_pool_size", 5) or 5))
_max_overflow = max(0, int(getattr(settings, "db_max_overflow", 10) or 10))

# 统一时间基准：MySQL DATETIME 无时区，库内一律存中国本地 naive 时间。
# CURRENT_TIMESTAMP(3) / ON UPDATE CURRENT_TIMESTAMP(3) 按「会话 time_zone」求值，
# 若不固定就会随服务器或容器时区漂移（CI 的 mysql:8.4 容器如不指定 --default-time-zone 默认 UTC，与
# naive_local_now() 写入的 +08:00 相差 8 小时）。显式钉死会话时区后，
# 数据库默认值与 Python 写入值才落在同一时间轴上，统计/对比才有意义。
# SQLite 测试环境没有 time_zone 概念，不能传这个 connect_args。
_connect_args: dict = {}
if settings.database_url.startswith(("mysql+aiomysql", "mysql+pymysql", "mysql+mysqldb")):
    _connect_args["init_command"] = "SET time_zone = '+08:00'"

# 固定可重复读：避免会话落到 READ UNCOMMITTED（脏读）。
# 幻读靠行锁 / 间隙锁（SELECT FOR UPDATE）和唯一约束，不靠快照读判断“是否已存在”。
engine = create_async_engine(
    settings.database_url,
    echo=settings.db_echo,
    pool_pre_ping=True,
    pool_recycle=3600,
    pool_size=_pool_size,
    max_overflow=_max_overflow,
    connect_args=_connect_args,
    isolation_level="REPEATABLE READ",
)

# expire_on_commit=False：commit 后已加载字段可继续读（订单通知等依赖此行为）。
# 注意：server_default / onupdate 时间戳在 flush 后常未加载，sync 序列化前须 await refresh。
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        # 请求级会话只在数据库事务提交成功后，才异步清理推荐缓存失效事件；
        # 不要在 after_commit 回调里提前启动后台任务，否则可能与事务提交产生竞态。
        session.sync_session.info["_reco_cache_async_commit_owner"] = True
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            info = session.sync_session.info
            pending = tuple(info.pop("_reco_cache_invalidation_ids", set()))
            committed = bool(info.pop("_reco_cache_pending_committed", False))
            if pending and committed:
                from app.services.reco_cache import invalidate_customer

                for customer_id in pending:
                    await invalidate_customer(customer_id)
