from fastapi.testclient import TestClient

from app.main import app


def test_health_endpoint_returns_ok():
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_favicon_abre_sem_login(client):
    for caminho in ("/favicon.ico", "/static/favicon.svg", "/static/apple-touch-icon.png"):
        assert client.get(caminho).status_code == 200
    assert "/static/favicon.svg" in client.get("/login").text
