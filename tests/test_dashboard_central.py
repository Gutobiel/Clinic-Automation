from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from core.api.app import create_app
from core.config.settings import AppSettings
from core.domain.models import GuideJob, GuideJobStatus


def _make_client(tmp_path: Path, **extra: object) -> TestClient:
    settings = AppSettings(
        tenant_slug="nova-gesta",
        automation_mode="SHADOW",
        db_path=str(tmp_path / "dash.db"),
        downloads_dir=str(tmp_path / "dl"),
        screenshots_dir=str(tmp_path / "shots"),
        **extra,  # type: ignore[arg-type]
    )
    app = create_app(settings=settings)
    return TestClient(app)


def test_dashboard_html_assets_and_milvus_theme(tmp_path: Path):
    client = _make_client(tmp_path)

    r_html = client.get("/dashboard")
    assert r_html.status_code == 200
    assert "Central de Operações" in r_html.text
    assert "chart.js" in r_html.text
    assert "no-cache" in r_html.headers.get("cache-control", "")

    r_css = client.get("/dashboard/assets/css/styles.css")
    assert r_css.status_code == 200
    assert "--green: #10b981" in r_css.text
    assert "--red: #dc2626" in r_css.text

    r_js = client.get("/dashboard/assets/js/app.js")
    assert r_js.status_code == 200

    r_theme = client.get("/api/v1/dashboard/theme")
    assert r_theme.status_code == 200
    body = r_theme.json()
    assert body["theme"]["preset"] == "milvus-executive"
    assert body["theme"]["primary"] == "#2563eb"
    assert body["medical_order_issuer"]["auto_issue"] is True


def test_dashboard_overview_alerts_resolve_publications_and_cron_runs(tmp_path: Path):
    client = _make_client(tmp_path)
    orch = client.app.state.orchestrator

    # Popula um job bloqueado por carteirinha fake + um portal fora do ar com print
    shots_dir = Path(orch.settings.screenshots_dir)
    shots_dir.mkdir(parents=True, exist_ok=True)
    shot = shots_dir / "portal_down_test.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")

    job = GuideJob(
        id="job-dash-1",
        tenant_slug="nova-gesta",
        igut_appointment_id="7701",
        status=GuideJobStatus.BLOCKED_MISSING_DOCS,
        patient_name="Paciente Sem Carteirinha",
        insurance_name="Amil",
        portal_key="amil",
        card_number="123456",
        appointment_date="2026-12-20",
    )
    orch.store.upsert_job(job)
    alert = orch.store.create_alert(
        "nova-gesta",
        category="FAKE_OR_MISSING_CARD",
        title="Carteirinha falsa detectada",
        message="Recepção informou 123456.",
        job_id=job.id,
        portal_key="amil",
        patient_name=job.patient_name,
        insurance_name="Amil",
        screenshot_path=str(shot),
    )

    # Overview deve retornar KPIs, gráficos, filtros de período, portais (apenas gdf_saude e saude_caixa ativos)
    r_ov = client.get("/api/v1/dashboard/overview?period=all")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert ov["period"]["key"] == "all"
    assert ov["kpis"]["open_alerts"] == 1
    assert ov["kpis"]["attention_needed"] >= 1
    assert ov["kpis"]["portals_active"] == 2
    assert ov["kpis"]["portals_coming_soon"] == 7
    assert "timeline" in ov["charts"]
    assert "status_breakdown" in ov["charts"]
    assert len(ov["charts"]["by_portal"]) == 2

    # Testa filtros de período (day, week, month)
    for p in ("day", "week", "month"):
        rp = client.get(f"/api/v1/dashboard/overview?period={p}")
        assert rp.status_code == 200
        assert rp.json()["period"]["key"] == p

    active_keys = {p["portal_key"] for p in ov["portals"] if p["is_active"]}
    assert active_keys == {"gdf_saude", "saude_caixa"}
    coming_soon = [p for p in ov["portals"] if not p["is_active"]]
    assert all(p["status"] == "COMING_SOON" for p in coming_soon)
    assert len(ov["insights"]) >= 1
    assert ov["open_alerts"][0]["screenshot_url"] == "/api/v1/dashboard/artifacts/screenshot/portal_down_test.png"

    # Artefato de print acessível com segurança
    r_img = client.get(ov["open_alerts"][0]["screenshot_url"])
    assert r_img.status_code == 200

    # Resolver alerta manualmente
    r_res = client.post(
        f"/api/v1/dashboard/alerts/{alert['id']}/resolve",
        json={"status": "RESOLVED_MANUAL", "resolution_note": "Corrigida no iGUT", "resolved_by": "recepcao"},
    )
    assert r_res.status_code == 200
    assert r_res.json()["alert"]["status"] == "RESOLVED_MANUAL"

    # Testa botão rápido de atualizar carteirinha: rejeita fake (123456) e aceita real
    r_bad_card = client.post(
        f"/api/v1/dashboard/jobs/{job.id}/update-card-and-retry",
        json={"card_number": "123456", "run_now": False},
    )
    assert r_bad_card.status_code == 400

    r_good_card = client.post(
        f"/api/v1/dashboard/jobs/{job.id}/update-card-and-retry",
        json={"card_number": "024100083749001", "card_validity": "12/2028", "run_now": True},
    )
    assert r_good_card.status_code == 200
    assert r_good_card.json()["job"]["card_number"] == "024100083749001"
    assert r_good_card.json()["job"]["status"] == GuideJobStatus.READY_FOR_PORTAL.value

    # Testa unificação: job histórico em erro SEM alerta formal deve aparecer junto na contagem e na lista!
    job_legacy = GuideJob(
        id="job-legacy-err",
        tenant_slug="nova-gesta",
        igut_appointment_id="7702",
        status=GuideJobStatus.DENIED,
        patient_name="Paciente Glosa",
        insurance_name="Saúde Caixa",
        portal_key="saude_caixa",
        card_number="024100083749001",
        denial_reason="Plano não cobre todos os procedimentos solicitados",
        appointment_date="2026-12-20",
    )
    orch.store.upsert_job(job_legacy)
    r_unified = client.get("/api/v1/dashboard/alerts?status=OPEN")
    assert r_unified.status_code == 200
    unified_ids = {a["job_id"] for a in r_unified.json()["alerts"]}
    assert "job-legacy-err" in unified_ids
    glosa_item = next(a for a in r_unified.json()["alerts"] if a["job_id"] == "job-legacy-err")
    assert glosa_item["category"] == "GLOSA_DENIED"
    assert "Possíveis causas analisadas pela IA" in glosa_item["message"]

    # Publicação no Hub Hermes + Cron Run
    r_pub = client.post(
        "/api/v1/dashboard/publications",
        json={
            "module_key": "briefing-diario",
            "module_name": "Briefing Diário",
            "title": "Resumo da Operação — Manhã",
            "summary": "14 guias autorizadas, 1 carteirinha pendente.",
            "duration_seconds": 3.4,
            "model_used": "gpt-4o",
            "tokens_estimated": 950,
            "cost_usd": 0.0042,
        },
    )
    assert r_pub.status_code == 200
    r_list_pub = client.get("/api/v1/dashboard/publications?q=Briefing")
    assert r_list_pub.status_code == 200
    assert r_list_pub.json()["count"] == 1

    r_cron = client.post(
        "/api/v1/dashboard/cron-runs",
        json={"job_name": "portal_breaker_auto_retry", "status": "OK", "summary": "Todos os portais saudáveis", "duration_ms": 420},
    )
    assert r_cron.status_code == 200
    assert client.get("/api/v1/dashboard/cron-runs").json()["count"] == 1


def test_dashboard_optional_basic_auth(tmp_path: Path):
    client = _make_client(
        tmp_path,
        dashboard_basic_auth_user="novagesta",
        dashboard_basic_auth_pass="Segredo123!",
    )
    assert client.get("/dashboard").status_code == 401
    assert client.get("/api/v1/dashboard/overview").status_code == 401

    token = base64.b64encode(b"novagesta:Segredo123!").decode("ascii")
    r_ok = client.get("/api/v1/dashboard/overview", headers={"Authorization": f"Basic {token}"})
    assert r_ok.status_code == 200
