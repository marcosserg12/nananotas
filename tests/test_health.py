import re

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


def test_cada_assunto_da_ajuda_tem_seu_video(authed_client):
    pagina = authed_client.get("/ajuda").text
    nomes = re.findall(r'src="/ajuda/(\w+)\.mp4"', pagina)

    assert len(nomes) == len(set(nomes)) == 10
    assert re.findall(r'class="atalho" href="#(\w+)"', pagina) == nomes
    for nome in nomes:
        assert f'id="{nome}"' in pagina
        assert authed_client.get(f"/ajuda/{nome}.mp4").status_code == 200
        assert authed_client.get(f"/static/ajuda/{nome}.jpg").status_code == 200
    assert authed_client.get("/ajuda/outro.mp4").status_code == 404
