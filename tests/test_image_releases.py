"""Kubernetes image releases: never overwrite a deploy tag, and keep builds alive while publishing."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import app.routes.image_release_routes as release_routes
from app.models.bamboo_settings import BambooSettings
from app.models.deploy_registry_settings import DeployRegistrySettings
from app.models.kubernetes import (
    BambooTriggerStatus,
    ImageReleaseStatus,
    K8sApplication,
    K8sProject,
    MlflowImageRelease,
    MlflowImageReleaseEvent,
)
from app.models.mlflow_deployment import MlflowModelBuild, MlflowModelBuildStatus
from app.models.model_container_registry_settings import ModelContainerRegistrySettings
from app.models.user import User
from app.orchestrator import image_release_service as service
from app.orchestrator import mlflow_deployment_service as deployment_service
from app.security.secrets import encrypt_secret
from tests.conftest import TestingSessionLocal

MODEL = "PayguardAnomalyUnified"
DEPLOY_REF = "btgvalmbxp1:8525/mbnllmd/mbnllmdml-swiftanomaly:1.0.0"


class FakeMlflowClient:
    def __init__(self):
        self.tags: list[tuple[str, str, str, str]] = []

    async def get_model_version(self, name, version):
        return {"model_version": {"name": name, "version": version, "run_id": "run-3", "source": "s3://m/3"}}

    async def set_model_version_tag(self, name, version, key, value):
        self.tags.append((name, version, key, value))


async def _seed(db, *, auth_source="active_directory") -> tuple[User, K8sApplication]:
    user = User(
        username="k015570",
        email="k015570@test.com",
        hashed_password="x",
        auth_source=auth_source,
    )
    db.add_all(
        [
            user,
            ModelContainerRegistrySettings(
                id=1, enabled=True, registry_url="registry.internal:5000"
            ),
            DeployRegistrySettings(
                id=1,
                enabled=True,
                registry_url="btgvalmbxp1:8525",
                username="aimldeployer",
                encrypted_password=encrypt_secret("nexus-secret"),
                tls_verify=False,
            ),
        ]
    )
    project = K8sProject(rfs_code="mbnllmd", name="Payguard", namespace="mbnllmd")
    db.add(project)
    await db.flush()
    application = K8sApplication(
        project_id=project.id, app_name="mbnllmdml-swiftanomaly", mlflow_model_name=MODEL
    )
    db.add(application)
    await db.commit()
    return user, application


def _ready_build(user: User) -> MlflowModelBuild:
    return MlflowModelBuild(
        user_id=user.id,
        model_name=MODEL,
        model_version="3",
        model_uri=f"models:/{MODEL}/3",
        status=MlflowModelBuildStatus.READY,
        completed_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def fake_registry(monkeypatch):
    """Deploy registry contents keyed by reference, plus every copy made."""
    state = {"tags": {}, "copies": []}

    def digest(*, image_ref, username="", password="", tls_verify=True):
        return state["tags"].get(image_ref)

    def copy(**kwargs):
        state["copies"].append(kwargs)
        state["tags"][kwargs["destination_ref"]] = "sha256:published"

    monkeypatch.setattr(service, "AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr(service, "registry_tag_digest", digest)
    monkeypatch.setattr(service, "copy_registry_image", copy)
    return state


@pytest.mark.asyncio
async def test_publish_copies_ready_build_and_records_digest(db_session, monkeypatch, fake_registry):
    user, application = await _seed(db_session)
    build = _ready_build(user)
    release = MlflowImageRelease(
        user_id=user.id, application_id=application.id, model_name=MODEL, model_version="3", version="1.0.0"
    )
    db_session.add_all([build, release])
    await db_session.commit()
    client = FakeMlflowClient()

    async def fake_client(db, user_id):
        return client

    monkeypatch.setattr(service, "_mlflow_client_for_user", fake_client)

    await service.process_image_release(release.id)

    await db_session.refresh(release)
    assert release.status == ImageReleaseStatus.PUBLISHED, release.error_message
    assert release.image_ref == DEPLOY_REF
    assert release.digest == "sha256:published"
    [copy] = fake_registry["copies"]
    # The ready build is reused: its intermediate tag is the copy source.
    assert copy["source_ref"] == deployment_service._image_tag(build, "registry.internal:5000")
    assert copy["destination_ref"] == DEPLOY_REF
    assert copy["destination_password"] == "nexus-secret"
    assert copy["destination_tls_verify"] is False
    assert release.mlflow_tagged is True
    assert (MODEL, "3", "aifactory.image", DEPLOY_REF) in client.tags


@pytest.mark.asyncio
async def test_publish_refuses_a_tag_that_already_exists(db_session, monkeypatch, fake_registry):
    user, application = await _seed(db_session)
    fake_registry["tags"][DEPLOY_REF] = "sha256:someone-else"
    release = MlflowImageRelease(
        user_id=user.id, application_id=application.id, model_name=MODEL, model_version="3", version="1.0.0"
    )
    db_session.add(release)
    await db_session.commit()

    async def fake_client(db, user_id):
        return FakeMlflowClient()

    monkeypatch.setattr(service, "_mlflow_client_for_user", fake_client)

    await service.process_image_release(release.id)

    await db_session.refresh(release)
    assert release.status == ImageReleaseStatus.FAILED
    assert "zaten var" in release.error_message
    assert fake_registry["copies"] == []
    # It failed before building anything.
    assert release.build_id is None


@pytest.mark.asyncio
async def test_build_is_kept_while_a_release_publishes_it(db_session):
    user, application = await _seed(db_session)
    build = _ready_build(user)
    db_session.add(build)
    await db_session.flush()
    release = MlflowImageRelease(
        user_id=user.id,
        application_id=application.id,
        build_id=build.id,
        model_name=MODEL,
        model_version="3",
        version="1.0.0",
        status=ImageReleaseStatus.PUBLISHING,
    )
    db_session.add(release)
    await db_session.commit()

    assert await deployment_service.enroll_orphaned_model_builds(db_session) == 0
    assert not await deployment_service.garbage_collect_model_build(db_session, build.id)

    # A recent failure keeps the build so a retry does not rebuild it.
    release.status = ImageReleaseStatus.FAILED
    release.completed_at = datetime.now(timezone.utc)
    await db_session.commit()
    assert await deployment_service.enroll_orphaned_model_builds(db_session) == 0

    release.status = ImageReleaseStatus.PUBLISHED
    await db_session.commit()
    assert await deployment_service.enroll_orphaned_model_builds(db_session) == 1


@pytest.mark.asyncio
async def test_failure_after_the_copy_records_the_pushed_tag(db_session, monkeypatch, fake_registry):
    """A pushed tag must never end up as a failed release that blocks its own retry."""
    user, application = await _seed(db_session)
    release = MlflowImageRelease(
        user_id=user.id, application_id=application.id, model_name=MODEL, model_version="3", version="1.0.0"
    )
    db_session.add_all([_ready_build(user), release])
    await db_session.commit()
    client = FakeMlflowClient()

    async def fake_client(db, user_id):
        return client

    monkeypatch.setattr(service, "_mlflow_client_for_user", fake_client)
    digest = service.registry_tag_digest
    reads_after_copy = []

    def flaky_digest(**kwargs):
        if fake_registry["copies"] and not reads_after_copy:
            reads_after_copy.append(kwargs["image_ref"])
            raise RuntimeError("registry timeout")
        return digest(**kwargs)

    monkeypatch.setattr(service, "registry_tag_digest", flaky_digest)

    await service.process_image_release(release.id)

    await db_session.refresh(release)
    assert reads_after_copy == [DEPLOY_REF]
    assert release.status == ImageReleaseStatus.PUBLISHED, release.error_message
    assert release.digest == "sha256:published"
    assert release.mlflow_tagged is True


@pytest.mark.asyncio
async def test_interrupted_publish_adopts_the_tag_it_pushed(db_session, fake_registry):
    user, application = await _seed(db_session)
    release = MlflowImageRelease(
        user_id=user.id,
        application_id=application.id,
        model_name=MODEL,
        model_version="3",
        version="1.0.0",
        image_ref=DEPLOY_REF,
        status=ImageReleaseStatus.PUBLISHING,
        lease_owner="old-controller:1",
        lease_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    db_session.add(release)
    await db_session.commit()
    fake_registry["tags"][DEPLOY_REF] = "sha256:pushed-before-restart"

    await service.recover_interrupted_image_releases()

    await db_session.refresh(release)
    assert release.status == ImageReleaseStatus.PUBLISHED
    assert release.digest == "sha256:pushed-before-restart"


async def _headers(client, username: str) -> tuple[dict[str, str], int]:
    response = await client.post(
        "/api/auth/register",
        json={"username": username, "email": f"{username}@test.com", "password": "Password123!"},
    )
    body = response.json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]["id"]


def _payload(application: K8sApplication, **changes) -> dict:
    return {
        "project_id": application.project_id,
        "app_name": application.app_name,
        "model_name": MODEL,
        "model_version": "3",
        "version": "1.0.0",
        "target": "RC",
        **changes,
    }


@pytest.mark.asyncio
async def test_publish_api_requires_ad_user_and_a_free_version(client, db_session, monkeypatch):
    _, application = await _seed(db_session, auth_source="internal")
    headers, user_id = await _headers(client, "publisher")

    async def fake_client(db, user_id):
        return FakeMlflowClient()

    monkeypatch.setattr(release_routes, "get_mlflow_client", fake_client)
    payload = _payload(application)

    response = await client.post("/api/mlflow/image-releases", json=payload, headers=headers)
    assert response.status_code == 403

    user = await db_session.get(User, user_id)
    user.auth_source = "active_directory"
    await db_session.commit()
    response = await client.post("/api/mlflow/image-releases", json=payload, headers=headers)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == ImageReleaseStatus.QUEUED

    response = await client.post("/api/mlflow/image-releases", json=payload, headers=headers)
    assert response.status_code == 409

    releases = (await db_session.execute(select(MlflowImageRelease))).scalars().all()
    assert [item.version for item in releases] == ["1.0.0"]


@pytest.mark.asyncio
async def test_first_release_creates_the_application_bound_to_its_model(client, db_session, monkeypatch):
    _, existing = await _seed(db_session)
    headers, user_id = await _headers(client, "publisher")
    user = await db_session.get(User, user_id)
    user.auth_source = "active_directory"
    await db_session.commit()

    async def fake_client(db, user_id):
        return FakeMlflowClient()

    monkeypatch.setattr(release_routes, "get_mlflow_client", fake_client)
    other = "CashflowForecast"

    response = await client.post(
        "/api/mlflow/image-releases",
        json=_payload(existing, app_name="mbnllmdml-cashflowai", model_name=other),
        headers=headers,
    )
    assert response.status_code == 202, response.text
    created = (
        await db_session.execute(
            select(K8sApplication).where(K8sApplication.app_name == "mbnllmdml-cashflowai")
        )
    ).scalar_one()
    assert created.project_id == existing.project_id
    assert created.mlflow_model_name == other

    # An existing application only publishes the model it is bound to.
    response = await client.post(
        "/api/mlflow/image-releases",
        json=_payload(existing, model_name=other, version="2.0.0"),
        headers=headers,
    )
    assert response.status_code == 400
    # A new application must start with the project's RFS code.
    response = await client.post(
        "/api/mlflow/image-releases",
        json=_payload(existing, app_name="cashflowai", model_name=other),
        headers=headers,
    )
    assert response.status_code == 400
    applications = (await db_session.execute(select(K8sApplication.app_name))).scalars().all()
    assert sorted(applications) == ["mbnllmdml-cashflowai", "mbnllmdml-swiftanomaly"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["RC", "RL", ""])
async def test_bamboo_receives_the_release_target(db_session, monkeypatch, fake_registry, target):
    user, application = await _seed(db_session)
    release = MlflowImageRelease(
        user_id=user.id,
        application_id=application.id,
        model_name=MODEL,
        model_version="3",
        version="1.0.0",
        target=target,
        status=ImageReleaseStatus.PUBLISHED,
        bamboo_status=BambooTriggerStatus.PENDING,
    )
    db_session.add_all(
        [
            release,
            BambooSettings(
                id=1,
                enabled=True,
                base_url="https://bamboo.internal",
                plan_key="AIMLOPS-RETAG",
                encrypted_token=encrypt_secret("token"),
            ),
        ]
    )
    await db_session.commit()
    sent = []

    async def fake_queue(config, variables):
        sent.append(variables)
        return "AIMLOPS-RETAG-1", ""

    monkeypatch.setattr(service, "queue_retag_build", fake_queue)

    await service.trigger_bamboo_build(release.id)

    expected = {
        "bamboo.variable.pkg.groupid": "MBNLLMD",
        "bamboo.variable.pkg.name": "MBNLLMDML-SWIFTANOMALY",
        "bamboo.variable.pkg.vers": "1.0.0",
        "bamboo.variable.pkg.img.name": "mbnllmd/mbnllmdml-swiftanomaly:1.0.0",
    }
    if target:  # releases from before the choice existed send no target
        expected["bamboo.variable.pkg.target"] = target
    assert sent == [expected]


@pytest.mark.asyncio
async def test_publish_api_stores_a_valid_target(client, db_session, monkeypatch):
    _, application = await _seed(db_session)
    headers, user_id = await _headers(client, "publisher")
    user = await db_session.get(User, user_id)
    user.auth_source = "active_directory"
    await db_session.commit()

    async def fake_client(db, user_id):
        return FakeMlflowClient()

    monkeypatch.setattr(release_routes, "get_mlflow_client", fake_client)

    missing = _payload(application)
    del missing["target"]
    for payload in (missing, _payload(application, target="PROD")):
        response = await client.post("/api/mlflow/image-releases", json=payload, headers=headers)
        assert response.status_code == 422

    response = await client.post(
        "/api/mlflow/image-releases", json=_payload(application, target="RL"), headers=headers
    )
    assert response.status_code == 202, response.text
    assert response.json()["target"] == "RL"
    release = (await db_session.execute(select(MlflowImageRelease))).scalar_one()
    assert release.target == "RL"


@pytest.mark.asyncio
async def test_promote_sends_the_tested_image_to_production_once(
    client, db_session, monkeypatch, fake_registry
):
    _, application = await _seed(db_session)
    headers, user_id = await _headers(client, "publisher")
    user = await db_session.get(User, user_id)
    user.auth_source = "active_directory"
    release = MlflowImageRelease(
        user_id=user_id,
        application_id=application.id,
        model_name=MODEL,
        model_version="3",
        version="1.0.0",
        target="RC",
        image_ref=DEPLOY_REF,
        digest="sha256:tested",
        status=ImageReleaseStatus.PUBLISHED,
        bamboo_status=BambooTriggerStatus.FAILED,
    )
    bamboo = BambooSettings(
        id=1,
        enabled=True,
        base_url="https://bamboo.internal",
        plan_key="AIMLOPS-RETAG",
        encrypted_token=encrypt_secret("token"),
    )
    db_session.add_all([release, bamboo])
    await db_session.commit()
    monkeypatch.setattr(release_routes, "registry_tag_digest", service.registry_tag_digest)
    sent = []

    async def fake_queue(config, variables):
        sent.append(variables)
        return "AIMLOPS-RETAG-2", ""

    monkeypatch.setattr(service, "queue_retag_build", fake_queue)
    url = f"/api/mlflow/image-releases/{release.id}/promote"

    async def promote() -> int:
        return (await client.post(url, headers=headers)).status_code

    # The test plan never reached Bamboo.
    fake_registry["tags"][DEPLOY_REF] = "sha256:tested"
    assert await promote() == 409
    release.bamboo_status = BambooTriggerStatus.QUEUED
    release.bamboo_result_key = "AIMLOPS-RETAG-1"
    await db_session.commit()
    # The tag is gone, or holds something else than the tested image.
    fake_registry["tags"].clear()
    assert await promote() == 409
    fake_registry["tags"][DEPLOY_REF] = "sha256:other"
    assert await promote() == 409
    fake_registry["tags"][DEPLOY_REF] = "sha256:tested"
    application.enabled = False
    await db_session.commit()
    assert await promote() == 409
    application.enabled = True
    bamboo.enabled = False
    await db_session.commit()
    assert await promote() == 503
    bamboo.enabled = True
    await db_session.commit()
    await db_session.refresh(release)
    assert release.target == "RC"

    # Someone else's release cannot be promoted.
    other_headers, _ = await _headers(client, "stranger")
    assert (await client.post(url, headers=other_headers)).status_code == 403

    response = await client.post(url, headers=headers)
    assert response.status_code == 202, response.text
    assert response.json()["target"] == "RL"
    assert response.json()["bamboo_status"] == BambooTriggerStatus.PENDING
    assert await promote() == 409

    await service.trigger_pending_bamboo_builds()
    assert await promote() == 409
    [variables] = sent
    assert variables["bamboo.variable.pkg.target"] == "RL"
    assert variables["bamboo.variable.pkg.vers"] == "1.0.0"
    assert fake_registry["copies"] == []
    await db_session.refresh(release)
    assert release.bamboo_result_key == "AIMLOPS-RETAG-2"
    messages = (await db_session.execute(select(MlflowImageReleaseEvent.message))).scalars().all()
    assert any("publisher" in message and "sha256:tested" in message for message in messages)
