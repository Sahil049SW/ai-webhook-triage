import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app as fastapi_app
from tests.helpers import GITHUB_SECRET, SECRET


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def app_env(monkeypatch, db_path):
    # Set everything explicitly so a developer's local .env can't change test results.
    env = {
        "WEBHOOK_SECRET": SECRET,
        "EVENTS_READ_KEY": "",
        "GITHUB_WEBHOOK_SECRET": GITHUB_SECRET,
        "MOCK_MODE": "true",
        "DATABASE_PATH": db_path,
        "ALERT_WEBHOOK_URL": "",
        "LLM_BASE_URL": "https://llm.example/v1",
        "LLM_API_KEY": "sk-test",
        "LLM_MODEL": "test-model",
        "LLM_TIMEOUT_SECONDS": "5",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def client(app_env):
    with TestClient(fastapi_app) as c:  # context manager runs the lifespan (DB init, worker)
        yield c


@pytest.fixture
def fake_llm(monkeypatch):
    """Route the classifier's httpx.Client through a handler; returns the list of requests seen.

    Only the network is faked: request building, status handling and parsing are real.
    """
    def install(handler):
        seen = []

        def recording(request):
            seen.append(request)
            return handler(request)

        real_client = httpx.Client
        monkeypatch.setattr(httpx, "Client",
                            lambda **kw: real_client(transport=httpx.MockTransport(recording), **kw))
        return seen

    return install
