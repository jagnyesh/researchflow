"""#439 against a real Postgres: a refresh through MaterializedViewService moves batch_anchor_ts.

HybridRunner.get_batch_anchor_ts_for_views reads sqlonfhir.mv_refresh_metadata, so
the service's refresh must write there, not only to its own last_refreshed_at.
Runs on a throwaway cluster it starts itself (initdb + pg_ctl in a temp dir, a
free local port), so it never touches the live :5433 HAPI database. Skips when
the Postgres server binaries aren't installed.
"""

import glob
import os
import shutil
import socket
import subprocess
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients.hapi_db_client import HAPIDBClient
from app.database.models import MaterializedViewMetadata
from app.services.materialized_view_service import MaterializedViewService
from app.sql_on_fhir.runner.hybrid_runner import HybridRunner
from scripts.materialize_views import ViewMaterializer


def _pg_bin(name):
    found = shutil.which(name)
    if found:
        return found
    for pattern in (
        f"/opt/homebrew/opt/postgresql*/bin/{name}",
        f"/usr/lib/postgresql/*/bin/{name}",
    ):
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    return None


@pytest.fixture(scope="module")
def pg_url(tmp_path_factory):
    initdb, pg_ctl = _pg_bin("initdb"), _pg_bin("pg_ctl")
    if not (initdb and pg_ctl) or os.geteuid() == 0:
        pytest.skip("Postgres server binaries unavailable (or running as root)")
    data = str(tmp_path_factory.mktemp("pgdata"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "LC_ALL": "C"}
    subprocess.run(
        [initdb, "-D", data, "-A", "trust", "-U", "t", "--locale=C"],
        check=True,
        capture_output=True,
        env=env,
    )
    subprocess.run(
        [
            pg_ctl,
            "-D",
            data,
            "-o",
            f"-p {port} -c unix_socket_directories= -c listen_addresses=127.0.0.1",
            "-w",
            "start",
        ],
        # DEVNULL, not capture_output: the server inherits the pipe and run() would wait on it.
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        yield f"postgresql://t@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([pg_ctl, "-D", data, "-m", "immediate", "stop"], capture_output=True)


@pytest_asyncio.fixture
async def service(pg_url):
    client = HAPIDBClient(pg_url, min_pool_size=1, max_pool_size=2)
    await client.connect()
    await client.execute_query("CREATE SCHEMA IF NOT EXISTS sqlonfhir")
    # The real DDL from the script that owns the table, not a copy of it.
    conn = await asyncpg.connect(pg_url)
    try:
        await ViewMaterializer(pg_url).create_metadata_table(conn)
    finally:
        await conn.close()
    engine = create_async_engine(pg_url.replace("postgresql://", "postgresql+asyncpg://"))
    async with engine.begin() as conn:
        await conn.run_sync(MaterializedViewMetadata.__table__.create, checkfirst=True)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    svc = MaterializedViewService(client, session)
    yield svc
    await session.close()
    await engine.dispose()
    await client.close()


async def _anchor(service, view_names):
    runner = HybridRunner.__new__(HybridRunner)
    runner.db_client = service.db_client
    return await runner.get_batch_anchor_ts_for_views(view_names)


async def _seed_old_anchor(service, view_name, age=timedelta(days=1)):
    old = datetime.now(timezone.utc) - age
    await service.db_client.execute_query(
        "INSERT INTO sqlonfhir.mv_refresh_metadata (view_name, refreshed_at, row_count) "
        "VALUES ($1, $2, 1)",
        [view_name, old],
    )
    return old


@pytest.mark.asyncio
async def test_service_refresh_moves_batch_anchor_ts(service):
    await service.db_client.execute_query(
        "CREATE MATERIALIZED VIEW sqlonfhir.anchor_view AS SELECT 1 AS id"
    )
    await service.db_client.execute_query(
        "CREATE UNIQUE INDEX anchor_view_id ON sqlonfhir.anchor_view (id)"
    )
    old = await _seed_old_anchor(service, "anchor_view")
    assert await _anchor(service, ["anchor_view"]) == old

    before = datetime.now(timezone.utc)
    assert (await service.refresh_view("anchor_view"))["success"] is True

    moved = await _anchor(service, ["anchor_view"])
    assert moved > old
    assert moved >= before - timedelta(seconds=5)


@pytest.mark.asyncio
async def test_failed_refresh_leaves_batch_anchor_ts(service):
    # No unique index, so REFRESH ... CONCURRENTLY fails inside Postgres.
    await service.db_client.execute_query(
        "CREATE MATERIALIZED VIEW sqlonfhir.no_index_view AS SELECT 1 AS id"
    )
    old = await _seed_old_anchor(service, "no_index_view")

    assert (await service.refresh_view("no_index_view"))["success"] is False

    assert await _anchor(service, ["no_index_view"]) == old


@pytest.mark.asyncio
async def test_unrecordable_anchor_does_not_fail_a_committed_refresh(service):
    await service.db_client.execute_query(
        "CREATE MATERIALIZED VIEW sqlonfhir.unrecorded_view AS SELECT 1 AS id"
    )
    await service.db_client.execute_query(
        "CREATE UNIQUE INDEX unrecorded_view_id ON sqlonfhir.unrecorded_view (id)"
    )
    await service.db_client.execute_query(
        "ALTER TABLE sqlonfhir.mv_refresh_metadata RENAME TO mv_refresh_metadata_away"
    )
    try:
        assert (await service.refresh_view("unrecorded_view"))["success"] is True
    finally:
        await service.db_client.execute_query(
            "ALTER TABLE sqlonfhir.mv_refresh_metadata_away RENAME TO mv_refresh_metadata"
        )
