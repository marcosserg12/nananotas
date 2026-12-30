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


def test_video_da_ajuda_abre_e_deixa_avancar(authed_client):
    url = "/ajuda/maquininha.mp4"
    assert url in authed_client.get("/ajuda").text
    inteiro = authed_client.get(url)
    assert (inteiro.status_code, inteiro.headers["content-type"]) == (200, "video/mp4")

    total = len(inteiro.content)
    for pedido, esperado in {
        "bytes=100-199": (206, inteiro.content[100:200]),
        "bytes=0-": (206, inteiro.content),
        "bytes=-50": (206, inteiro.content[-50:]),
        f"bytes={total}-": (416, b""),
    }.items():
        pedaco = authed_client.get(url, headers={"Range": pedido})
        assert (pedaco.status_code, pedaco.content) == esperado, pedido
