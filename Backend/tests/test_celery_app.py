from codesense.celery_app import celery_app
from codesense.tasks import worker_ping
from codesense import vector_store


def test_celery_uses_json_and_redis_defaults():
    assert celery_app.conf.broker_url == "redis://127.0.0.1:6379/0"
    assert celery_app.conf.result_backend == "redis://127.0.0.1:6379/1"
    assert celery_app.conf.task_serializer == "json"
    assert celery_app.conf.result_serializer == "json"
    assert celery_app.conf.accept_content == ["json"]
    assert celery_app.conf.task_default_queue == "codesense"


def test_worker_ping_task_runs_without_a_broker():
    assert worker_ping.run() == "pong"


def test_qdrant_client_uses_remote_service_when_configured(monkeypatch):
    created = {}

    class FakeQdrantClient:
        def __init__(self, **kwargs):
            created.update(kwargs)

    monkeypatch.setattr(vector_store, "QdrantClient", FakeQdrantClient)
    monkeypatch.setenv("QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("QDRANT_API_KEY", "test-api-key")

    client = vector_store._create_qdrant_client()

    assert isinstance(client, FakeQdrantClient)
    assert created == {
        "url": "http://localhost:6333",
        "api_key": "test-api-key",
    }
    assert vector_store.qdrant_storage_description() == {"mode": "remote"}


def test_qdrant_client_keeps_embedded_mode_without_url(monkeypatch, tmp_path):
    created = {}

    class FakeQdrantClient:
        def __init__(self, **kwargs):
            created.update(kwargs)

    monkeypatch.setattr(vector_store, "QdrantClient", FakeQdrantClient)
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    explicit_path = str(tmp_path / "qdrant")

    client = vector_store._create_qdrant_client(path=explicit_path)

    assert isinstance(client, FakeQdrantClient)
    assert created == {"path": explicit_path}
