"""SQLAlchemy 模型与会话管理。SQLite 文件路径由环境变量 DATABASE_URL 控制。"""

from __future__ import annotations

import os

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/prompter.db")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False}
    if DATABASE_URL.startswith("sqlite")
    else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Script(Base):
    __tablename__ = "scripts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    # 两次听记之间最多能漏几句
    max_gap: Mapped[int] = mapped_column(Integer, nullable=False, default=2)

    lines: Mapped[list["ScriptLine"]] = relationship(
        back_populates="script",
        cascade="all, delete-orphan",
        order_by="ScriptLine.line_no",
    )
    heard_records: Mapped[list["HeardRecord"]] = relationship(
        back_populates="script",
        cascade="all, delete-orphan",
        order_by="HeardRecord.seq",
    )

    __table_args__ = (CheckConstraint("max_gap >= 0", name="ck_max_gap_nonneg"),)


class ScriptLine(Base):
    __tablename__ = "script_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    script_id: Mapped[str] = mapped_column(
        ForeignKey("scripts.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(128), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)

    script: Mapped[Script] = relationship(back_populates="lines")

    __table_args__ = (
        UniqueConstraint("script_id", "line_no", name="uq_script_line_no"),
        CheckConstraint("line_no >= 1", name="ck_line_no_positive"),
    )


class HeardRecord(Base):
    __tablename__ = "heard_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    script_id: Mapped[str] = mapped_column(
        ForeignKey("scripts.id", ondelete="CASCADE"), index=True
    )
    # 听记在整串中的顺序（从 1 开始）
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(128), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # 回听确认对应的台本编号；NULL 表示尚未确认
    pinned_line_no: Mapped[int | None] = mapped_column(Integer, nullable=True)

    script: Mapped[Script] = relationship(back_populates="heard_records")

    __table_args__ = (
        UniqueConstraint("script_id", "seq", name="uq_script_seq"),
        CheckConstraint("seq >= 1", name="ck_seq_positive"),
    )


def init_db() -> None:
    os.makedirs(os.path.dirname(DATABASE_URL.replace("sqlite:///", "")) or ".",
                exist_ok=True)
    Base.metadata.create_all(engine)
