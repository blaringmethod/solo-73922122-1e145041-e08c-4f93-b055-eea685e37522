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
    event,
    inspect,
    text,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/prompter.db")

# 并发写时第二个写事务在 SQLite BUSY 上最多等待 30 秒，
# 配合发号 UPDATE 的原子性把并发新记串行化，避免“撞号少一条”。
_SQLITE_BUSY_TIMEOUT_MS = 30_000

engine = create_engine(
    DATABASE_URL,
    connect_args=(
        {"check_same_thread": False, "timeout": _SQLITE_BUSY_TIMEOUT_MS / 1000}
        if DATABASE_URL.startswith("sqlite")
        else {}
    ),
)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record):  # pragma: no cover - 薄封装
        # busy_timeout 以毫秒计；确保锁等待行为在各 SQLite 版本上一致。
        dbapi_conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        # SQLAlchemy 官方“SQLite 并发事务”配方：
        # 关闭 pysqlite 隐式开启事务的行为，改由 SQLAlchemy 显式控制，
        # 写事务以 BEGIN IMMEDIATE 起步，第一条语句前即持有 RESERVED 锁。
        dbapi_conn.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin_immediate(conn):
        # 每个写事务一开始就取 RESERVED 写锁，并发写在此排队串行化：
        # 后到事务拿到锁后看到的是最新已提交数据，从而可靠识别已被
        # 并发删除的听记，也保证发号 UPDATE 不会被两个事务同时读到旧值。
        # 必须用 exec_driver_sql 走原生驱动；若用 text() 包装，SQLAlchemy
        # 会把它当成受管控语句而重新触发 begin 事件，破坏事务边界。
        conn.exec_driver_sql("BEGIN IMMEDIATE")

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Script(Base):
    __tablename__ = "scripts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    # 两次听记之间最多能漏几句
    max_gap: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    # 持久化发号器：下一条新记将拿到的序号。按入库顺序单调递增，
    # 删除听记不会回退此值，因此已发过（含已删除）的序号永不重用，
    # 计数器随 SQLite 落库，服务重启后依然延续。
    next_heard_seq: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )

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


def ensure_schema() -> None:
    """建表并把旧版 SQLite 库升级到持久化发号器结构。

    升级保留已有听记及其序号：
    * 旧库没有 ``scripts.next_heard_seq`` 列时补列（默认 1）；
    * 用每个台本现有听记的最大序号回填发号器，使此后新记严格接续，
      且任何曾发过的序号（含已删除留下的空洞）都不会再被分配。
    幂等：列已存在时直接返回，可重复执行、跨重启安全。
    """
    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    if "scripts" not in inspector.get_table_names():
        return
    columns = {c["name"] for c in inspector.get_columns("scripts")}
    if "next_heard_seq" in columns:
        return

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE scripts ADD COLUMN next_heard_seq INTEGER NOT NULL DEFAULT 1"))
        # 回填：下一个序号 = 现存最大序号 + 1；没有听记的台本保持 1。
        conn.execute(text(
            """
            UPDATE scripts
               SET next_heard_seq = COALESCE(
                       (SELECT MAX(h.seq) + 1
                          FROM heard_records h
                         WHERE h.script_id = scripts.id),
                       1)
            """
        ))
