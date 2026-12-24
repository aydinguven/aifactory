"""Corporate database standard: t_ tables, x_ indexes, references in code."""

import asyncio
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import Enum, delete, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import migrations
from app import database as database_module
from app.database import Base, load_models
from app.installer.backup import run_database_sql
from app.installer.engine import InstallerEngine
from app.installer.models import (
    ControllerRuntime,
    DatabaseMode,
    DeploymentRole,
    InstallConfig,
)
from app.installer.platform import CommandRunner, InstallerError
from app.models import (
    K8sApplication,
    K8sProject,
    MlflowDeployment,
    MlflowDeploymentEvent,
    MlflowImageRelease,
    MlflowImageReleaseEvent,
    MlflowModelBuild,
    MlflowSettings,
    Node,
    User,
    Workspace,
    WorkspaceImage,
    WorkspaceShare,
)
from app.references import ReferenceViolation, all_references, orphans
from app.schema_names import ENUM_TYPES, RENAMED_TABLES, drop_script, revert_script

load_models()


def test_models_follow_the_naming_standard():
    names = []
    for table in Base.metadata.sorted_tables:
        assert table.name.startswith("t_")
        assert not table.foreign_keys, table.name
        names += [index.name for index in table.indexes]
        names += [item.name for item in table.constraints if item.name]
        names.append(table.primary_key.name)
    assert all(name.startswith("x_") and len(name) <= 63 for name in names)
    assert {f"t_{name}" for name in RENAMED_TABLES} - {migrations.MIGRATIONS_TABLE} <= set(
        Base.metadata.tables
    )


def test_restore_drops_every_enum_type():
    types = {
        column.type.name
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, Enum) and column.type.native_enum
    }
    assert types == set(ENUM_TYPES)


def test_every_reference_is_declared():
    rules = {}
    for ref in all_references():
        rules.setdefault(ref.on_delete, set()).add(str(ref))
        assert ref.column.type.compile() == ref.parent.c.id.type.compile()
    assert {rule: len(refs) for rule, refs in rules.items()} == {
        "CASCADE": 12,
        "RESTRICT": 4,
        "SET NULL": 4,
    }


# -- behaviour, on SQLite and PostgreSQL ------------------------------------


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def standard_engine(request, tmp_path, monkeypatch):
    """An empty database that app.migrations and app.database point to."""
    schema = "test_database_standard"
    if request.param == "sqlite":
        engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'standard.db').as_posix()}")
    else:
        url = os.environ.get("TEST_POSTGRESQL_URL")
        if not url:
            pytest.skip("TEST_POSTGRESQL_URL is not configured")
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await admin.dispose()
        engine = create_async_engine(
            url, connect_args={"server_settings": {"search_path": schema}}
        )
    monkeypatch.setattr(migrations, "engine", engine)
    monkeypatch.setattr(database_module, "engine", engine)
    yield engine
    if request.param == "postgresql":
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
    await engine.dispose()


@pytest_asyncio.fixture
async def sessions(standard_engine):
    await migrations.upgrade()
    factory = async_sessionmaker(
        standard_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        user = User(id=1, username="ayse", email="ayse@test", hashed_password="x")
        db.add_all([user, Node(id="node", name="node"), _image("image"), K8sProject(
            id="project", rfs_code="mbnllmd", name="Proje", namespace="mbnllmd"
        )])
        await db.commit()
    return factory


def _image(image_id, **values):
    return WorkspaceImage(
        id=image_id, template_id="t", display_name="i", image_ref="r", source_type="s",
        sha256="0" * 64, filename=f"{image_id}.tar", size=1, **values,
    )


def _workspace(workspace_id="workspace", **values):
    defaults = dict(
        id=workspace_id, name=workspace_id, name_key=workspace_id, user_id=1, node_id="node",
        template_id="t", flavor_id="f", container_name=workspace_id, host_port=1,
        storage_path="/w", image_id="image",
    )
    return Workspace(**{**defaults, **values})


async def _count(db, model):
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


@pytest.mark.asyncio
async def test_new_reference_must_exist(sessions):
    async with sessions() as db:
        db.add(_workspace(node_id="missing"))
        with pytest.raises(IntegrityError, match="t_workspaces.node_id -> t_nodes"):
            await db.commit()
        await db.rollback()
        assert await _count(db, Workspace) == 0
        # The failed flush leaves nothing behind for the next one.
        db.add(_workspace())
        await db.commit()
        workspace = await db.get(Workspace, "workspace")
        workspace.image_id = "missing"
        with pytest.raises(ReferenceViolation):
            await db.commit()


@pytest.mark.asyncio
async def test_parent_and_child_in_one_flush(sessions):
    async with sessions() as db:
        db.add_all([
            WorkspaceShare(id="share", workspace_id="workspace", port=80),
            _workspace(image_id="new"),
            _image("new"),
        ])
        await db.commit()
        assert await _count(db, WorkspaceShare) == 1


@pytest.mark.asyncio
async def test_rows_in_use_cannot_be_deleted(sessions):
    async with sessions() as db:
        db.add_all([
            _workspace(),
            K8sApplication(id="app", project_id="project", app_name="mbnllmdml-a", mlflow_model_name="m"),
        ])
        await db.commit()
        for model, row_id in ((WorkspaceImage, "image"), (K8sProject, "project")):
            await db.delete(await db.get(model, row_id))
            with pytest.raises(IntegrityError, match="still in use"):
                await db.commit()
            await db.rollback()
            assert await _count(db, model) == 1
        # Both in one transaction is fine.
        await db.delete(await db.get(WorkspaceImage, "image"))
        await db.delete(await db.get(Workspace, "workspace"))
        await db.commit()


async def _add_everything(db):
    db.add_all([
        _workspace(),
        WorkspaceShare(id="share", workspace_id="workspace", port=80),
        MlflowModelBuild(
            id="build", user_id=1, model_name="m", model_version="1", model_uri="u",
            workspace_image_id="image",
        ),
        MlflowDeployment(
            id="deployment", user_id=1, build_id="build", workspace_id="workspace", name="d",
            model_name="m", model_version="1", flavor_id="f", access_token_hash="h",
        ),
        MlflowDeploymentEvent(deployment_id="deployment", sequence=1, message="e"),
        K8sApplication(id="app", project_id="project", app_name="mbnllmdml-a", mlflow_model_name="m"),
        MlflowImageRelease(
            id="release", user_id=1, application_id="app", build_id="build",
            model_name="m", model_version="1", version="1.0.0",
        ),
        MlflowImageReleaseEvent(release_id="release", sequence=1, message="e"),
        MlflowSettings(user_id=1),
    ])
    await db.commit()


@pytest.mark.asyncio
async def test_deletes_cascade_and_clear_references(sessions):
    async with sessions() as db:
        await _add_everything(db)
        updated_at = (await db.get(MlflowDeployment, "deployment")).updated_at
        await db.delete(await db.get(Workspace, "workspace"))
        await db.commit()
        assert await _count(db, WorkspaceShare) == 0
        await db.delete(await db.get(MlflowModelBuild, "build"))
        await db.commit()
    async with sessions() as db:
        deployment = await db.get(MlflowDeployment, "deployment")
        assert (deployment.workspace_id, deployment.build_id) == (None, None)
        assert deployment.updated_at.replace(tzinfo=None) == updated_at.replace(tzinfo=None)
        assert (await db.get(MlflowImageRelease, "release")).build_id is None
        for model, row_id, events in (
            (MlflowDeployment, "deployment", MlflowDeploymentEvent),
            (MlflowImageRelease, "release", MlflowImageReleaseEvent),
        ):
            assert await _count(db, events) == 1
            await db.delete(await db.get(model, row_id))
            await db.commit()
            assert await _count(db, events) == 0


@pytest.mark.asyncio
async def test_deleting_a_user_removes_everything_they_own(sessions):
    async with sessions() as db:
        db.add(_image("own", owner_user_id=1))
        await _add_everything(db)
        await db.delete(await db.get(User, 1))
        await db.commit()
        for model in (
            Workspace, WorkspaceShare, MlflowModelBuild, MlflowDeployment, MlflowDeploymentEvent,
            MlflowImageRelease, MlflowImageReleaseEvent, MlflowSettings,
        ):
            assert await _count(db, model) == 0, model.__name__
        assert (await db.execute(select(WorkspaceImage.id))).scalars().all() == ["image"]
        assert await (await db.connection()).run_sync(orphans) == {}


@pytest.mark.asyncio
async def test_bulk_delete_of_referenced_rows_is_refused(sessions):
    async with sessions() as db:
        with pytest.raises(RuntimeError, match="session.delete"):
            await db.execute(delete(Workspace))
        await db.execute(delete(MlflowDeploymentEvent))


@pytest.mark.asyncio
async def test_orphans_from_manual_sql_are_reported(sessions):
    async with sessions() as db:
        db.add(_workspace())
        await db.commit()
        await db.execute(text("DELETE FROM t_nodes"))
        assert await (await db.connection()).run_sync(orphans) == {
            "t_workspaces.node_id -> t_nodes": 1
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_first", [True, False])
async def test_concurrent_delete_and_use_cannot_both_win(sessions, standard_engine, delete_first):
    if standard_engine.dialect.name != "postgresql":
        pytest.skip("SQLite has a single writer")

    async def remove(db):
        await db.delete(await db.get(WorkspaceImage, "image"))
        await db.flush()

    async def use(db):
        db.add(_workspace())
        await db.flush()

    first, second = (remove, use) if delete_first else (use, remove)
    async with sessions() as one, sessions() as two:
        await first(one)
        waiting = asyncio.create_task(second(two))
        await asyncio.sleep(0.3)
        assert not waiting.done(), "the second request must wait for the first"
        await one.commit()
        with pytest.raises(IntegrityError):
            await asyncio.wait_for(waiting, 5)
        await two.rollback()
    async with standard_engine.connect() as conn:
        assert await conn.run_sync(orphans) == {}


# -- upgrade from 3.59.1 -----------------------------------------------------


async def _create_unprefixed_database(engine, *, version=43):
    """A 3.59.1 database: old names, a foreign key and one row per side."""
    legacy = migrations._legacy_metadata()
    async with engine.begin() as conn:
        await conn.run_sync(legacy.create_all)
        applied = await migrations._applied_versions(conn)
        assert applied == set()
        for number in range(1, version + 1):
            await migrations._record_version(conn, number, "x")
        now = "2026-01-01 00:00:00"
        await conn.execute(text(
            "INSERT INTO users (id, username, email, hashed_password, full_name, team, directorate,"
            " organization_unit, managed_unit, directory_groups, role, auth_source, is_active,"
            " cpu_quota, memory_mb_quota, disk_mb_quota, gpu_quota, created_at, updated_at)"
            " VALUES (7, 'ayse', 'a', 'x', 'Ayşe', '', '', '', '', '', 'ADMIN', 'internal', true,"
            f" 1, 1, 1, 0, '{now}', '{now}')"
        ))
        if engine.dialect.name == "postgresql":
            await conn.execute(text("SELECT setval('users_id_seq', 7)"))
            await conn.execute(text(
                "ALTER TABLE workspaces ADD CONSTRAINT workspaces_user_id_fkey "
                "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
            ))
        else:
            await conn.execute(text(
                "CREATE TRIGGER fk_workspace_images_delete_restrict BEFORE DELETE ON "
                "workspace_images BEGIN SELECT RAISE(ABORT, 'pinned'); END"
            ))


async def _describe(engine):
    def read(sync_conn):
        inspector = inspect(sync_conn)
        result = {}
        for table in inspector.get_table_names():
            indexes = [
                item["name"]
                for item in inspector.get_indexes(table)
                if not item.get("duplicates_constraint")
            ]
            indexes += [item["name"] for item in inspector.get_unique_constraints(table)]
            indexes.append(inspector.get_pk_constraint(table)["name"])
            result[table] = (sorted(indexes), len(inspector.get_foreign_keys(table)))
        return result

    async with engine.connect() as conn:
        return await conn.run_sync(read)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [43, 20])
async def test_upgrade_renames_tables_and_keeps_data(standard_engine, version):
    await _create_unprefixed_database(standard_engine, version=version)
    await migrations.upgrade()
    await migrations.upgrade()
    await migrations.require_current()
    upgraded = await _describe(standard_engine)
    assert set(upgraded) == {f"t_{name}" for name in RENAMED_TABLES}
    for table, (indexes, foreign_keys) in upgraded.items():
        assert foreign_keys == 0
        assert all(name.startswith("x_") for name in indexes), (table, indexes)
        if table in Base.metadata.tables:
            model = Base.metadata.tables[table]
            expected = [item.name for item in model.indexes]
            expected += [item.name for item in model.constraints if item.name]
            assert indexes == sorted(expected), table
    factory = async_sessionmaker(standard_engine, class_=AsyncSession)
    async with factory() as db:
        assert (await db.get(User, 7)).full_name == "Ayşe"
        # The renamed sequence continues where it was.
        db.add(User(username="ali", email="b", hashed_password="x"))
        await db.commit()
        assert (await db.execute(select(func.max(User.id)))).scalar_one() == 8
        db.add(_image("image"))
        await db.commit()
        await db.delete(await db.get(WorkspaceImage, "image"))
        await db.commit()


@pytest.mark.asyncio
async def test_previous_release_can_take_the_database_back(standard_engine):
    await _create_unprefixed_database(standard_engine)
    await migrations.upgrade()

    async def run(script):
        async with standard_engine.connect() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            if standard_engine.dialect.name == "postgresql":
                await raw.execute(script)
            else:
                await raw.executescript(script)

    await run(revert_script())
    assert set(await _describe(standard_engine)) == set(RENAMED_TABLES)
    async with standard_engine.begin() as conn:
        assert max(await migrations._applied_versions(conn)) == 43
        # 3.59.1 adds this index back when it starts.
        await conn.execute(text("CREATE INDEX ix_workspaces_node_id ON workspaces (node_id)"))
    await migrations.upgrade()
    upgraded = await _describe(standard_engine)
    assert set(upgraded) == {f"t_{name}" for name in RENAMED_TABLES}
    assert upgraded["t_workspaces"][0].count("x_workspaces_node_id") == 1
    assert "ix_workspaces_node_id" not in upgraded["t_workspaces"][0]
    if standard_engine.dialect.name == "postgresql":
        await run(drop_script())
        assert await _describe(standard_engine) == {}


@pytest.mark.asyncio
async def test_empty_tables_of_an_older_release_are_ignored(standard_engine, caplog):
    await migrations.upgrade()
    async with standard_engine.begin() as conn:
        await conn.execute(text("CREATE TABLE users (id INTEGER)"))
    await migrations.upgrade()
    await migrations.require_current()
    assert "Ignoring tables left by an older release: users" in caplog.text


# -- installer ---------------------------------------------------------------


class _FakeDatabaseRunner(CommandRunner):
    def __init__(self, tables, fail_on=None):
        super().__init__()
        self.tables, self.fail_on, self.scripts = tables, fail_on, []

    def run(self, command, **_kwargs):
        self.commands.append(command)
        if "psql" not in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        script = command[-1]
        self.scripts.append(script)
        if self.fail_on and self.fail_on in script:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        return subprocess.CompletedProcess(command, 0, "\n".join(self.tables), "")


def _container_engine(tmp_path, runner, *, previous_is_current_generation=False):
    previous = tmp_path / "previous"
    (previous / "app").mkdir(parents=True)
    if previous_is_current_generation:
        (previous / "app" / "schema_names.py").touch()
    engine = InstallerEngine(
        project_root=Path(__file__).resolve().parents[1], filesystem_root=tmp_path, runner=runner
    )
    engine.previous_release = previous
    engine.controller_restarted = True
    config = InstallConfig(
        role=DeploymentRole.CONTROLLER,
        controller_runtime=ControllerRuntime.CONTAINER,
        database_mode=DatabaseMode.BUNDLED_POSTGRESQL,
    )
    return engine, config


def test_failed_update_gives_the_old_release_its_table_names(tmp_path):
    runner = _FakeDatabaseRunner(["t_users", migrations.MIGRATIONS_TABLE])
    engine, config = _container_engine(tmp_path, runner)
    engine._restore_previous_schema(config)
    assert runner.scripts[-1] == revert_script()
    assert runner.commands[0] == ["systemctl", "stop", "aifactory-controller.service"]
    assert runner.commands[-1][:3] == ["podman", "exec", "aifactory-postgresql"]


def test_schema_is_left_alone_when_nothing_was_renamed(tmp_path):
    runner = _FakeDatabaseRunner(["users", "aifactory_schema_migrations"])
    engine, config = _container_engine(tmp_path, runner)
    engine._restore_previous_schema(config)
    assert revert_script() not in runner.scripts

    runner = _FakeDatabaseRunner([migrations.MIGRATIONS_TABLE])
    engine, config = _container_engine(
        tmp_path / "next", runner, previous_is_current_generation=True
    )
    engine._restore_previous_schema(config)
    assert runner.commands == []


def test_schema_is_not_touched_before_the_new_controller_started(tmp_path):
    runner = _FakeDatabaseRunner([migrations.MIGRATIONS_TABLE])
    engine, config = _container_engine(tmp_path, runner)
    engine.controller_restarted = False
    engine._restore_previous_schema(config)
    assert runner.commands == []


def test_finished_layout_move_keeps_the_new_schema(tmp_path):
    runner = _FakeDatabaseRunner([migrations.MIGRATIONS_TABLE])
    engine, config = _container_engine(tmp_path, runner)
    undone = []
    migration = SimpleNamespace(
        journal=SimpleNamespace(data={"state": "committed"}), undo=lambda: undone.append(1)
    )
    engine._undo_migration(config, migration)
    assert (runner.commands, undone) == ([], [1])
    migration.journal.data["state"] = "running"
    engine._undo_migration(config, migration)
    assert runner.scripts[-1] == revert_script()


def test_old_release_is_not_started_when_the_names_cannot_be_restored(tmp_path, monkeypatch):
    runner = _FakeDatabaseRunner([migrations.MIGRATIONS_TABLE], fail_on="ALTER TABLE")
    engine, config = _container_engine(tmp_path, runner)
    monkeypatch.setattr(engine, "_rollback_release", lambda _config: None)
    monkeypatch.setattr(InstallerEngine, "__init__", lambda self, **_kwargs: None)
    monkeypatch.setattr(InstallerEngine, "_install_services", lambda *_args: None)
    monkeypatch.setattr(InstallerEngine, "_install_ingress", lambda *_args, **_kwargs: None)
    with pytest.raises(InstallerError, match="previous release was not started"):
        engine._rollback_update(config)
    assert ["systemctl", "restart", "aifactory-controller.service"] not in runner.commands


def test_database_sql_helper_supports_sqlite(tmp_path):
    path = tmp_path / "var/lib/aifactory/database/aifactory.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE t_users (id INTEGER)")
    config = SimpleNamespace(
        database_mode=DatabaseMode.SQLITE,
        effective_database_url=lambda: "sqlite+aiosqlite:////var/lib/aifactory/database/aifactory.db",
    )

    def run(script):
        return run_database_sql(
            script, config=config, runner=None,
            host_path=lambda value: tmp_path / str(value).lstrip("/"),
        )

    listing = "SELECT name FROM sqlite_master WHERE type = 'table'"
    assert run(listing) == "t_users"
    run("ALTER TABLE t_users RENAME TO users;")
    assert run(listing) == "users"
