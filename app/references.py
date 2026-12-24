"""References between tables, enforced in code instead of by foreign keys.

The corporate standard allows no foreign keys, functions or triggers in the
database. A model column that points to another table's ``id`` declares it::

    node_id = mapped_column(String(36), info=references("t_nodes", "RESTRICT"))

Every session flush then does, in the same transaction, what PostgreSQL did
for a foreign key:

* a new or changed reference must point to an existing row, which stays locked
  (``FOR KEY SHARE``) until the transaction ends, so it cannot be deleted by
  another request in the meantime;
* deleting a row deletes (``CASCADE``) or clears (``SET NULL``) what refers to
  it, or fails while something still does (``RESTRICT``).

Violations raise ``ReferenceViolation``, an ``IntegrityError`` like the one the
database raised. Only ORM objects are covered: delete referenced rows with
``session.delete()``. A bulk ``delete()`` on such a table is refused, and raw
SQL is not checked at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import Column, Table, event, func, inspect, select
from sqlalchemy import delete as sql_delete
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapper, Session, object_session
from sqlalchemy.orm.base import NO_VALUE

CASCADE = "CASCADE"
SET_NULL = "SET NULL"
RESTRICT = "RESTRICT"

_INFO_KEY = "references"
_PENDING_KEY = "aifactory_pending_references"
# Bound parameters per statement; SQLite allows at least 999.
_CHUNK = 500


class ReferenceViolation(IntegrityError):
    """A reference to a missing row, or a delete of a row still in use."""

    def __init__(self, message: str):
        super().__init__(message, None, ValueError(message))


@dataclass(frozen=True)
class Reference:
    column: Column
    parent: Table
    on_delete: str

    @property
    def child(self) -> Table:
        return self.column.table

    def __str__(self) -> str:
        return f"{self.child.name}.{self.column.name} -> {self.parent.name}"


def references(table: str, on_delete: str) -> dict:
    """``info`` for a column that holds the ``id`` of a row in ``table``."""
    if on_delete not in {CASCADE, SET_NULL, RESTRICT}:
        raise ValueError(f"Unknown on_delete rule: {on_delete}")
    return {_INFO_KEY: (table, on_delete)}


@lru_cache(maxsize=1)
def all_references() -> tuple[Reference, ...]:
    from app.database import Base, load_models

    load_models()
    return tuple(
        Reference(column, Base.metadata.tables[column.info[_INFO_KEY][0]], column.info[_INFO_KEY][1])
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if _INFO_KEY in column.info
    )


@lru_cache(maxsize=None)
def _references_from(table: Table) -> tuple[Reference, ...]:
    return tuple(ref for ref in all_references() if ref.child is table)


@lru_cache(maxsize=None)
def _references_to(table: Table) -> tuple[Reference, ...]:
    return tuple(ref for ref in all_references() if ref.parent is table)


def _chunks(values):
    ordered = sorted(values)
    for start in range(0, len(ordered), _CHUNK):
        yield ordered[start:start + _CHUNK]


def _require_parents(connection, wanted: dict[Reference, set]) -> None:
    by_parent: dict[Table, set] = {}
    for ref, values in wanted.items():
        by_parent.setdefault(ref.parent, set()).update(values)
    missing: dict[Table, set] = {}
    # One fixed order of tables and ids, so two requests cannot deadlock here.
    for parent in sorted(by_parent, key=lambda table: table.name):
        found = set()
        for chunk in _chunks(by_parent[parent]):
            found.update(
                connection.execute(
                    select(parent.c.id)
                    .where(parent.c.id.in_(chunk))
                    .order_by(parent.c.id)
                    .with_for_update(read=True, key_share=True)
                ).scalars()
            )
        missing[parent] = by_parent[parent] - found
    for ref, values in wanted.items():
        if values & missing[ref.parent]:
            raise ReferenceViolation(f"reference violation: {ref} row does not exist")


def _apply_deletes(connection, deleted: dict[Table, set]) -> None:
    """Follow the deleted rows; they are locked by their own DELETE already."""
    all_deleted = {table: set(ids) for table, ids in deleted.items()}
    queue = [(table, set(ids)) for table, ids in deleted.items()]
    while queue:
        table, ids = queue.pop()
        for ref in _references_to(table):
            if ref.on_delete == RESTRICT:
                continue
            for chunk in _chunks(ids):
                matches = ref.column.in_(chunk)
                if ref.on_delete == SET_NULL:
                    # The database never touched other columns: keep onupdate
                    # timestamps as they are.
                    values = {
                        column: column for column in ref.child.columns if column.onupdate
                    }
                    connection.execute(
                        sql_update(ref.child).where(matches).values({**values, ref.column: None})
                    )
                    continue
                if _references_to(ref.child):
                    children = set(
                        connection.execute(
                            select(ref.child.c.id).where(matches).with_for_update()
                        ).scalars()
                    ) - all_deleted.get(ref.child, set())
                    if children:
                        all_deleted.setdefault(ref.child, set()).update(children)
                        queue.append((ref.child, children))
                connection.execute(sql_delete(ref.child).where(matches))
    # Last, so rows that went in the same transaction no longer count.
    for table, ids in all_deleted.items():
        for ref in _references_to(table):
            if ref.on_delete != RESTRICT:
                continue
            for chunk in _chunks(ids):
                if connection.execute(
                    select(ref.column).where(ref.column.in_(chunk)).limit(1)
                ).first():
                    raise ReferenceViolation(f"reference violation: {ref} row is still in use")


def orphans(connection) -> dict[str, int]:
    """Rows per reference that point to a missing row (hand-written SQL)."""
    result = {}
    for ref in all_references():
        parent = ref.parent.alias("parent")
        count = connection.execute(
            select(func.count())
            .select_from(ref.child.outerjoin(parent, parent.c.id == ref.column))
            .where(ref.column.is_not(None), parent.c.id.is_(None))
        ).scalar_one()
        if count:
            result[str(ref)] = count
    return result


def _pending(session: Session) -> dict:
    return session.info.setdefault(_PENDING_KEY, {"wanted": {}, "deleted": {}})


def _record_references(mapper, target, *, only_changed: bool) -> None:
    refs = _references_from(mapper.local_table)
    session = object_session(target)
    if not refs or session is None:
        return
    attributes = inspect(target).attrs
    for ref in refs:
        attribute = attributes[mapper.get_property_by_column(ref.column).key]
        if only_changed and not attribute.history.has_changes():
            continue
        value = attribute.loaded_value
        if value is not None and value is not NO_VALUE:
            _pending(session)["wanted"].setdefault(ref, set()).add(value)


@event.listens_for(Mapper, "after_insert")
def _after_insert(mapper, _connection, target) -> None:
    _record_references(mapper, target, only_changed=False)


@event.listens_for(Mapper, "after_update")
def _after_update(mapper, _connection, target) -> None:
    _record_references(mapper, target, only_changed=True)


@event.listens_for(Mapper, "after_delete")
def _after_delete(mapper, _connection, target) -> None:
    table = mapper.local_table
    session = object_session(target)
    if session is not None and _references_to(table):
        row_id = mapper.primary_key_from_instance(target)[0]
        _pending(session)["deleted"].setdefault(table, set()).add(row_id)


@event.listens_for(Session, "before_flush")
def _before_flush(session, _context, _instances) -> None:
    # Leftovers of a flush that failed half way.
    session.info.pop(_PENDING_KEY, None)


@event.listens_for(Session, "after_flush")
def _after_flush(session, _context) -> None:
    """Runs once all rows of the flush are written, whatever their order."""
    pending = session.info.pop(_PENDING_KEY, None)
    if not pending:
        return
    connection = session.connection()
    if pending["deleted"]:
        _apply_deletes(connection, pending["deleted"])
    if pending["wanted"]:
        _require_parents(connection, pending["wanted"])


@event.listens_for(Session, "do_orm_execute")
def _refuse_bulk_deletes(state) -> None:
    if not state.is_delete:
        return
    table = getattr(state.statement, "table", None)
    if isinstance(table, Table) and _references_to(table):
        raise RuntimeError(
            f"Rows of {table.name} are referenced by other tables; load them and use "
            "session.delete() so app.references can follow the references."
        )
