import uuid
from datetime import UTC, datetime
from typing import Optional

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _new_uuid() -> str:
    return str(uuid.uuid4())


class Repository(Base):
    __tablename__ = "repositories"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    is_parsed: Mapped[bool] = mapped_column(default=False)
    total_functions: Mapped[int] = mapped_column(Integer, default=0)
    total_classes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    functions: Mapped[list["Function"]] = relationship(
        "Function",
        back_populates="repository",
        cascade="all, delete-orphan",
    )
    classes: Mapped[list["Class"]] = relationship(
        "Class",
        back_populates="repository",
        cascade="all, delete-orphan",
    )


class Function(Base):
    __tablename__ = "functions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    repository_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("repositories.id"), nullable=False
    )

    function_id: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    class_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    nested: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    code: Mapped[str] = mapped_column(Text, nullable=False)
    docstring: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    module_docstring: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    class_docstring: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)

    parameters: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    decorators: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    return_type: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    calls: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    repository: Mapped["Repository"] = relationship("Repository", back_populates="functions")


class Class(Base):
    __tablename__ = "classes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    repository_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("repositories.id"), nullable=False
    )

    class_id: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)

    code: Mapped[str] = mapped_column(Text, nullable=False)
    docstring: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)

    decorators: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    superclasses: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))

    repository: Mapped["Repository"] = relationship("Repository", back_populates="classes")


class CallEdge(Base):
    """Resolved call edges — one row per (caller, callee) function ID pair.

    Populated during indexing so the DB is queryable as a call graph without
    loading the full snapshot into memory.
    """

    __tablename__ = "call_edges"
    __table_args__ = (Index("ix_call_edges_callee_id", "callee_id"),)

    caller_id: Mapped[str] = mapped_column(String(512), nullable=False, primary_key=True)
    callee_id: Mapped[str] = mapped_column(String(512), nullable=False, primary_key=True)


class CommitMeta(Base):
    """Records which git commit SHA the database was last indexed from."""

    __tablename__ = "commit_meta"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    indexed_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))


class IndexMeta(Base):
    """Key/value facts about how the database was built (e.g. index format).

    Kept as its own table so it can be read from a database written by any
    codiff version: ``create_all`` never alters existing tables.
    """

    __tablename__ = "index_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
