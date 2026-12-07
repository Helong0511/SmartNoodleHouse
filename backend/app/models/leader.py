"""数据库持久化 Leader fencing epoch。"""
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin


class LeaderFencingState(Base, TimestampMixin):
    __tablename__ = "leader_fencing_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    owner_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
