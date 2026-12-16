r"""
Gera a Proposta Comercial Executiva em PDF (1 pagina A4) — AEGIS Tecnologia x Clinica Nova Gesta.
Reutiliza o Chromium do Playwright ja instalado no ambiente virtual.

Uso:
    .\.venv\Scripts\python.exe scripts\gerar_proposta_comercial_pdf.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT_HTML = ROOT / "docs" / "Proposta_Comercial_AEGIS_Clinica_Nova_Gesta.html"
OUT_PDF = ROOT / "docs" / "Proposta_Comercial_AEGIS_Clinica_Nova_Gesta.pdf"


HTML_CONTENT = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8" />
<title>Proposta Comercial — AEGIS Tecnologia × Clínica Nova Gesta</title>
<style>
  @page {
    size: A4;
    margin: 8mm 11mm 8mm 11mm;
  }
  * {
    box-sizing: border-box;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
  }
  body {
    margin: 0;
    font-family: 'Segoe UI', Inter, -apple-system, BlinkMacSystemFont, sans-serif;
    color: #0f172a;
    font-size: 8.7pt;
    line-height: 1.34;
    background: #ffffff;
  }
  .hero {
    background: linear-gradient(135deg, #0b2545 0%, #0f4c75 60%, #0e7490 100%);
    color: #ffffff;
    border-radius: 11px;
    padding: 13px 18px;
    margin-bottom: 9px;
  }
  .hero-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 4px;
  }
  .badge {
    display: inline-block;
    background: rgba(255,255,255,0.16);
    border: 1px solid rgba(255,255,255,0.28);
    color: #e0f2fe;
    font-size: 7.4pt;
    font-weight: 700;
    letter-spacing: 0.8px;
    text-transform: uppercase;
    padding: 2.5px 8px;
    border-radius: 999px;
  }
  .date-tag {
    font-size: 7.8pt;
    color: #bae6fd;
  }
  .hero h1 {
    margin: 0 0 4px 0;
    font-size: 14.5pt;
    line-height: 1.15;
    font-weight: 800;
    letter-spacing: -0.2px;
  }
  .hero p {
    margin: 0;
    font-size: 8.5pt;
    color: #dbeafe;
  }

  h2 {
    font-size: 10pt;
    color: #0b2545;
    margin: 8px 0 5px 0;
    padding-bottom: 3px;
    border-bottom: 1.8px solid #0ea5e9;
  }

  .scope-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 7px;
    margin-bottom: 7px;
  }
  .card {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-left: 3.5px solid #0284c7;
    border-radius: 8px;
    padding: 7px 10px;
  }
  .card.emerald { border-left-color: #10b981; background: #f0fdf4; border-color: #bbf7d0; }
  .card.indigo { border-left-color: #4f46e5; background: #eef2ff; border-color: #c7d2fe; }
  .card.amber { border-left-color: #f59e0b; background: #fffbeb; border-color: #fde68a; }
  .card-title {
    font-weight: 800;
    font-size: 8.8pt;
    color: #0f172a;
    margin-bottom: 2px;
  }
  .card ul {
    margin: 1px 0 0 0;
    padding-left: 14px;
  }
  .card li {
    font-size: 8pt;
    color: #334155;
    margin-bottom: 1.5px;
  }

  .pricing-box {
    display: grid;
    grid-template-columns: 1.12fr 0.88fr;
    gap: 8px;
    margin: 6px 0 7px 0;
  }
  .price-main {
    background: linear-gradient(135deg, #0b2545 0%, #163a63 100%);
    color: #ffffff;
    border-radius: 10px;
    padding: 10px 14px;
  }
  .price-label {
    font-size: 7.5pt;
    text-transform: uppercase;
    letter-spacing: 0.7px;
    color: #93c5fd;
    font-weight: 700;
  }
  .price-value {
    font-size: 19pt;
    font-weight: 800;
    color: #ffffff;
    margin: 2px 0;
    line-height: 1.08;
  }
  .price-value span {
    font-size: 9.5pt;
    font-weight: 500;
    color: #cbd5e1;
  }
  .setup-pill {
    display: inline-block;
    margin-top: 4px;
    background: rgba(16, 185, 129, 0.22);
    border: 1px solid rgba(52, 211, 153, 0.5);
    color: #a7f3d0;
    font-size: 7.8pt;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
  }
  .price-sub {
    margin: 5px 0 0 0;
    font-size: 7.8pt;
    color: #dbeafe;
    line-height: 1.32;
  }

  .price-infra {
    background: #f8fafc;
    border: 1px solid #cbd5e1;
    border-radius: 10px;
    padding: 10px 13px;
  }
  .price-infra .infra-title {
    font-size: 7.6pt;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: #475569;
    font-weight: 800;
  }
  .price-infra .infra-val {
    font-size: 14pt;
    font-weight: 800;
    color: #0b2545;
    margin: 2px 0 3px 0;
  }
  .price-infra .infra-val span {
    font-size: 8pt;
    font-weight: 500;
    color: #64748b;
  }
  .price-infra p {
    margin: 0;
    font-size: 7.8pt;
    color: #334155;
    line-height: 1.32;
  }

  table {
    width: 100%;
    border-collapse: collapse;
    margin: 4px 0 7px 0;
    font-size: 8pt;
  }
  th {
    background: #0b2545;
    color: #ffffff;
    text-align: left;
    padding: 4.5px 7px;
    font-weight: 700;
  }
  td {
    padding: 4.5px 7px;
    border-bottom: 1px solid #e2e8f0;
  }
  tr:nth-child(even) td { background: #f8fafc; }

  .terms-box {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    padding: 7px 11px;
    font-size: 7.9pt;
    color: #334155;
  }
  .terms-box ul {
    margin: 2px 0 0 0;
    padding-left: 15px;
  }
  .terms-box li {
    margin-bottom: 1.5px;
  }

  .sign-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 24px;
    margin-top: 14px;
    padding-top: 4px;
  }
  .sign-line {
    border-top: 1px solid #94a3b8;
    padding-top: 4px;
    text-align: center;
    font-size: 7.8pt;
    color: #475569;
  }
  .sign-line strong {
    display: block;
    color: #0f172a;
    font-size: 8.2pt;
  }

  .footer {
    margin-top: 9px;
    padding-top: 5px;
    border-top: 1px solid #cbd5e1;
    display: flex;
    justify-content: space-between;
    font-size: 7.4pt;
    color: #64748b;
  }
</style>
</head>
<body>

  <div class="hero">
    <div class="hero-top">
      <div class="badge">AEGIS Tecnologia • Proposta Comercial Executiva</div>
      <div class="date-tag">Brasília/DF • Novembro de 2026</div>
    </div>
    <h1>Ecossistema Completo AEGIS CRM + Automação Autônoma de Guias</h1>
    <p>
      Proposta elaborada especialmente para a <strong>Clínica Nova Gesta (Dr. Marcondes)</strong> — atendimento inteligente
      24/7 no WhatsApp, integração iGUT + Google Drive (LGPD) e emissão/monitoramento automático de guias de convênios.
    </p>
  </div>

  <h2>1. Escopo Completo Incluso na Plataforma</h2>
  <div class="scope-grid">
    <div class="card">
      <div class="card-title">💬 AGS CRM + IA de Atendimento WhatsApp 24/7</div>
      <ul>
        <li>Atendimento automatizado com IA, triagem e confirmação de consultas.</li>
        <li>Integração em tempo real com a agenda do <strong>iGUT Clínicas</strong>.</li>
        <li>OCR/Vision automático de carteirinhas, RG, pedidos médicos e comprovantes.</li>
      </ul>
    </div>

    <div class="card emerald">
      <div class="card-title">📂 Google Drive da Clínica (100% LGPD)</div>
      <ul>
        <li>Criação automática de pastas por paciente (<code>Documentos pacientes/</code>).</li>
        <li>Subpastas organizadas (<code>01..06</code>) + ficha JSON estruturada.</li>
        <li><strong>Zero retenção de arquivos</strong> no servidor SaaS — posse total da clínica.</li>
      </ul>
    </div>

    <div class="card indigo">
      <div class="card-title">🤖 Automação de Guias + Hermes (9 Portais)</div>
      <ul>
        <li>Servidor dedicado exclusivo da clínica operando 100% por eventos.</li>
        <li>Auditor Anti-Glosa + emissão real em AMHPTISS, Benner, GDF, Caixa, etc.</li>
        <li>Monitoramento contínuo de guias <em>Em Análise</em> + devolução do PDF no Drive.</li>
      </ul>
    </div>

    <div class="card amber">
      <div class="card-title">🔔 Notificações Proativas + Suporte Contínuo</div>
      <ul>
        <li>Aviso imediato pelo Hermes (WhatsApp/E-mail) assim que a guia autoriza.</li>
        <li>Alertas instantâneos de pendência Anti-Glosa ou CAPTCHA/2FA.</li>
        <li>Manutenção contínua dos robôs caso portais de convênios mudem layout.</li>
      </ul>
    </div>
  </div>

  <h2>2. Investimento e Condição Especial — Clínica Piloto</h2>
  <div class="pricing-box">
    <div class="price-main">
      <div class="price-label">Mensalidade Plataforma AEGIS</div>
      <div class="price-value">R$ 2.900<span>/mês</span></div>
      <div class="setup-pill">✓ Implantação / Setup: ISENTO (R$ 0)</div>
      <p class="price-sub">
        Inclui licença completa do AGS CRM, IA de WhatsApp, ponte Google Drive, Hub de Webhooks,
        automação de guias nos portais da clínica, atualizações e suporte técnico contínuo.
      </p>
    </div>

    <div class="price-infra">
      <div class="infra-title">Custos Diretos de IA &amp; Servidor (Por conta da clínica)</div>
      <div class="infra-val">~R$ 2.000<span>/mês (estimado)</span></div>
      <p>
        Pagos diretamente nos provedores pela própria clínica, com total transparência:
        <strong>APIs de IA</strong> (atendimento WhatsApp + OCR + emissão de guias em alto volume, 100+ guias/dia)
        e <strong>VPS dedicada exclusiva</strong> para o servidor Hermes da clínica.
        <em>(Valor variável conforme volume real, podendo ser reduzido com otimizações.)</em>
      </p>
    </div>
  </div>

  <h2>3. Retorno sobre Investimento (ROI) para Operação de 100+ Guias/Dia</h2>
  <table>
    <thead>
      <tr>
        <th style="width:28%;">Frente de Impacto</th>
        <th style="width:36%;">Cenário Manual Atual</th>
        <th style="width:36%;">Com Ecossistema AEGIS</th>
      </tr>
    </thead>
    <tbody>
      <tr>
        <td><strong>Emissão &amp; Conferência (100+ guias/dia)</strong></td>
        <td>6h a 8h/dia de trabalho manual repetitivo (equivale a 1–2 funcionárias dedicadas: R$ 7.000–9.000/mês).</td>
        <td>Execução automática orientada a eventos 24/7, liberando a equipe para acolhimento e casos complexos.</td>
      </tr>
      <tr>
        <td><strong>Prevenção de Glosas</strong></td>
        <td>Carteirinha vencida ou pedido sem CRM descobertos só no faturamento.</td>
        <td>Auditoria Anti-Glosa instantânea antes da consulta — 2% de glosas evitadas já superam o investimento.</td>
      </tr>
      <tr>
        <td><strong>Atendimento WhatsApp</strong></td>
        <td>Fila de espera em horários de pico e perda de agendamentos fora do expediente.</td>
        <td>Resposta imediata 24/7 com agendamento direto no iGUT e coleta automática de documentos.</td>
      </tr>
    </tbody>
  </table>

  <h2>4. Condições Comerciais Gerais</h2>
  <div class="terms-box">
    <ul>
      <li><strong>Isenção de Implantação:</strong> taxa de setup (avaliada em R$ 5.000) <strong>100% isenta</strong> na condição de Clínica Piloto, mediante compromisso mínimo de permanência de <strong>6 (seis) meses</strong>.</li>
      <li><strong>Propriedade e Privacidade (LGPD):</strong> todos os documentos de pacientes permanecem exclusivamente no Google Drive da Clínica Nova Gesta e a automação roda em VPS dedicada isolada.</li>
      <li><strong>Validade desta Proposta:</strong> 15 (quinze) dias corridos a partir da emissão. Início imediato da implantação após aprovação.</li>
    </ul>
  </div>

  <div class="sign-row">
    <div class="sign-line">
      <strong>AEGIS Tecnologia</strong>
      Augusto Gabriel dos Santos — Engenharia &amp; IA
    </div>
    <div class="sign-line">
      <strong>Clínica Nova Gesta</strong>
      Dr. Marcondes Carneiro Leite Junior — Aprovação
    </div>
  </div>

  <div class="footer">
    <div><strong>AEGIS Tecnologia</strong> • Atendimento IA, CRM Clínico &amp; Faturamento Autônomo</div>
    <div>Proposta Comercial • Clínica Nova Gesta</div>
  </div>

</body>
</html>
"""


async def main() -> None:
    OUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    OUT_HTML.write_text(HTML_CONTENT, encoding="utf-8")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.goto(OUT_HTML.as_uri(), wait_until="networkidle")
        await page.pdf(
            path=str(OUT_PDF),
            format="A4",
            print_background=True,
            margin={"top": "10mm", "right": "11mm", "bottom": "10mm", "left": "11mm"},
        )
        await browser.close()

    print(f"PDF_GENERATED={OUT_PDF}")
    print(f"PDF_SIZE_KB={round(OUT_PDF.stat().st_size / 1024, 1)}")


if __name__ == "__main__":
    asyncio.run(main())
