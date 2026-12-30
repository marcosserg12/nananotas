import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app import models  # noqa: F401 -- registers all models on Base.metadata
from app.database import Base, get_db
from app.main import app


@pytest.fixture(autouse=True)
def certificado_de_teste(monkeypatch):
    """Nenhum teste pode depender do certificado real do `.env`: além do risco
    de mexer nele, a suíte passava a falhar sozinha no dia em que ele vencia."""
    monkeypatch.setattr(settings, "sefaz_certificado_path", "tests/fixtures/certificado_teste.pfx")
    monkeypatch.setattr(settings, "sefaz_certificado_senha", "senha-teste")


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    testing_session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = testing_session_local()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


from app.auth import hash_senha
from app.models.usuario import Usuario


@pytest.fixture()
def authed_client(client, db_session):
    db_session.add(Usuario(username="admin", senha_hash=hash_senha("senha123"), ativo=True))
    db_session.commit()
    client.post("/login", data={"username": "admin", "senha": "senha123"})
    return client
