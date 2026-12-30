import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models.usuario import Usuario
from app.models.venda import StatusVenda
from app.services import certificado_service, dashboard_service, maquininha_service, vendas_service
from app.templating import templates

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def painel(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(get_current_user)):
    vendas = dashboard_service.vendas_do_dia(db)
    total = dashboard_service.total_vendido_no_dia(db)
    for venda in vendas:
        venda.hora_local = dashboard_service.formatar_hora_local(venda.data_venda)

    semana = dashboard_service.vendas_por_dia_semana(db)
    meses = dashboard_service.vendas_por_mes(db)

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "usuario": usuario,
            "certificado": certificado_service.info_certificado_atual(),
            "vendas": vendas,
            "vendas_sem_nota": sum(v.status == StatusVenda.PAGO for v in vendas_service.listar_orcamentos(db)),
            "notas_para_conferir": dashboard_service.notas_para_conferir(db),
            "vendas_para_conferir": len(maquininha_service.listar_para_conferir(db)),
            "total": total,
            "grafico_semana_json": json.dumps(semana),
            "grafico_meses_json": json.dumps(meses),
        },
    )
