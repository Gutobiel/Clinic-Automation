(() => {
  'use strict';

  const state = {
    view: 'overview',
    period: 'all', // day | week | month | all
    dateFilter: '',
    overview: null,
    alerts: [],
    publications: [],
    charts: {
      timeline: null,
      donut: null,
      portalBar: null,
    },
    refreshTimer: null,
  };

  const COLORS = {
    green: '#10b981',
    blue: '#2563eb',
    amber: '#f59e0b',
    purple: '#7c3aed',
    red: '#dc2626',
    slate: '#cbd5e1',
  };

  const STATUS_META = {
    DISCOVERED: { label: 'Na Fila', cls: 'pill-warn' },
    DOCS_COLLECTING: { label: 'Coletando Docs', cls: 'pill-info' },
    ANTI_GLOSA_AUDIT: { label: 'Auditando', cls: 'pill-info' },
    READY_FOR_PORTAL: { label: 'Pronto p/ Portal', cls: 'pill-warn' },
    PORTAL_RUNNING: { label: 'IA Operando', cls: 'pill-info' },
    IN_ANALYSIS: { label: 'Em Análise', cls: 'pill-purple' },
    AUTHORIZED: { label: 'Autorizada', cls: 'pill-ok' },
    IGUT_CLOSING: { label: 'Fechando iGUT', cls: 'pill-info' },
    COMPLETED: { label: 'Concluída', cls: 'pill-ok' },
    BLOCKED_MISSING_DOCS: { label: 'Bloqueado (Docs/Cart.)', cls: 'pill-danger' },
    PORTAL_UNSTABLE_DEFERRED: { label: 'Portal Fora do Ar', cls: 'pill-danger' },
    DENIED: { label: 'Negada / Glosa', cls: 'pill-danger' },
    AWAITING_HUMAN_2FA: { label: 'Aguardando 2FA', cls: 'pill-danger' },
    CREDENTIAL_LOCKED: { label: 'Credencial Bloqueada', cls: 'pill-danger' },
    IGUT_CLOSE_FAILED: { label: 'Erro / Ação Humana', cls: 'pill-danger' },
  };

  const CATEGORY_META = {
    FAKE_OR_MISSING_CARD: { label: 'Carteirinha Ausente / Falsa', cls: 'pill-warn' },
    PORTAL_DOWN: { label: 'Portal Fora do Ar', cls: 'pill-danger' },
    GLOSA_DENIED: { label: 'Glosa / Negativa', cls: 'pill-danger' },
    HUMAN_2FA_REQUIRED: { label: '2FA / CAPTCHA', cls: 'pill-danger' },
    IGUT_SESSION_EXPIRED: { label: 'Sessão iGUT Expirada', cls: 'pill-danger' },
    MEDICAL_ORDER_ERROR: { label: 'Pedido Médico', cls: 'pill-warn' },
    ANTI_GLOSA_BLOCK: { label: 'Auditoria Anti-Glosa', cls: 'pill-warn' },
    EXECUTION_ERROR: { label: 'Erro Técnico', cls: 'pill-danger' },
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatDateTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' });
  }

  function showToast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add('hidden'), 3800);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  function applyBranding(theme, issuer) {
    if (theme) {
      if (theme.brand_name) $('brandName').textContent = theme.brand_name;
      if (theme.central_title) {
        $('centralTitle').textContent = theme.central_title;
        document.title = theme.central_title;
      }
      if (theme.subtitle) $('centralSubtitle').textContent = theme.subtitle;
    }
    if (issuer && issuer.doctor_name) {
      const shortDoc = issuer.doctor_name.split(' ').slice(0, 2).join(' ');
      $('issuerMeta').textContent = `Dr. ${shortDoc} • Validade ≤ ${issuer.validity_days || 30} dias (${issuer.auto_issue ? '100% Auto' : 'Manual'})`;
    }
  }

  function renderCharts(chartsData, kpis) {
    if (typeof window.Chart === 'undefined') return;
    const timeline = (chartsData && chartsData.timeline) || [];
    const breakdown = (chartsData && chartsData.status_breakdown) || {};
    const byPortal = (chartsData && chartsData.by_portal) || [];

    // 1. Gráfico de Evolução (Barras empilhadas por dia)
    const tlCanvas = $('timelineChart');
    if (tlCanvas) {
      const labels = timeline.length ? timeline.map((d) => d.label) : ['Sem dados no período'];
      const ds = [
        { label: 'Autorizadas', data: timeline.length ? timeline.map((d) => d.authorized) : [0], backgroundColor: COLORS.green, borderRadius: 5 },
        { label: 'Em Execução', data: timeline.length ? timeline.map((d) => d.running) : [0], backgroundColor: COLORS.blue, borderRadius: 5 },
        { label: 'Na Fila', data: timeline.length ? timeline.map((d) => d.pending) : [0], backgroundColor: COLORS.amber, borderRadius: 5 },
        { label: 'Em Análise', data: timeline.length ? timeline.map((d) => d.in_analysis) : [0], backgroundColor: COLORS.purple, borderRadius: 5 },
        { label: 'Atenção / Erro', data: timeline.length ? timeline.map((d) => d.attention) : [0], backgroundColor: COLORS.red, borderRadius: 5 },
      ];

      if (state.charts.timeline) {
        state.charts.timeline.data.labels = labels;
        state.charts.timeline.data.datasets = ds;
        state.charts.timeline.update('none');
      } else {
        state.charts.timeline = new window.Chart(tlCanvas, {
          type: 'bar',
          data: { labels, datasets: ds },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
              legend: { position: 'bottom', labels: { usePointStyle: true, boxWidth: 8, padding: 14 } },
            },
            scales: {
              x: { stacked: true, grid: { display: false } },
              y: { stacked: true, beginAtZero: true, ticks: { precision: 0 }, grid: { color: '#e2e8f0' } },
            },
          },
        });
      }
    }

    // 2. Gráfico Donut (Distribuição por Status)
    const donutCanvas = $('statusDonutChart');
    if (donutCanvas) {
      const vals = [
        breakdown.authorized || 0,
        breakdown.running || 0,
        breakdown.pending || 0,
        breakdown.in_analysis || 0,
        breakdown.attention || 0,
      ];
      const hasData = vals.some((v) => v > 0);
      $('donutCenterPct').textContent = `${kpis.success_rate_pct ?? 0}%`;

      const donutData = {
        labels: hasData
          ? ['Autorizadas', 'Em Execução', 'Na Fila', 'Em Análise', 'Atenção / Erro']
          : ['Sem movimentação'],
        datasets: [
          {
            data: hasData ? vals : [1],
            backgroundColor: hasData
              ? [COLORS.green, COLORS.blue, COLORS.amber, COLORS.purple, COLORS.red]
              : [COLORS.slate],
            borderWidth: 2,
            borderColor: '#ffffff',
          },
        ],
      };

      if (state.charts.donut) {
        state.charts.donut.data = donutData;
        state.charts.donut.update('none');
      } else {
        state.charts.donut = new window.Chart(donutCanvas, {
          type: 'doughnut',
          data: donutData,
          options: {
            responsive: true,
            maintainAspectRatio: false,
            cutout: '68%',
            plugins: {
              legend: { position: 'bottom', labels: { usePointStyle: true, boxWidth: 8, padding: 10, font: { size: 11 } } },
            },
          },
        });
      }
    }

    // 3. Gráfico de Barras Horizontais por Convênio Ativo
    const portalCanvas = $('portalBarChart');
    if (portalCanvas) {
      const pLabels = byPortal.map((p) => p.label);
      const pDatasets = [
        { label: 'Autorizadas', data: byPortal.map((p) => p.authorized), backgroundColor: COLORS.green, borderRadius: 5 },
        { label: 'Em Análise', data: byPortal.map((p) => p.in_analysis), backgroundColor: COLORS.purple, borderRadius: 5 },
        { label: 'Fila / Execução', data: byPortal.map((p) => p.pending), backgroundColor: COLORS.blue, borderRadius: 5 },
        { label: 'Atenção / Bloqueio', data: byPortal.map((p) => p.attention), backgroundColor: COLORS.red, borderRadius: 5 },
      ];

      if (state.charts.portalBar) {
        state.charts.portalBar.data.labels = pLabels;
        state.charts.portalBar.data.datasets = pDatasets;
        state.charts.portalBar.update('none');
      } else {
        state.charts.portalBar = new window.Chart(portalCanvas, {
          type: 'bar',
          data: { labels: pLabels, datasets: pDatasets },
          options: {
            indexAxis: 'y',
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
              legend: { position: 'bottom', labels: { usePointStyle: true, boxWidth: 8, padding: 14 } },
            },
            scales: {
              x: { stacked: true, beginAtZero: true, ticks: { precision: 0 }, grid: { color: '#e2e8f0' } },
              y: { stacked: true, grid: { display: false } },
            },
          },
        });
      }
    }
  }

  function renderInsights(insights) {
    const list = insights || [];
    $('insightsCountPill').textContent = `${list.length} destaque${list.length === 1 ? '' : 's'}`;
    if (list.length > 0) {
      $('insightsPreview').textContent = list[0].title;
      $('insightsUpdatedAt').textContent = `Atualizado ${formatDateTime(list[0].created_at)}`;
    } else {
      $('insightsPreview').textContent = 'Nenhum insight disponível ainda.';
      $('insightsUpdatedAt').textContent = '—';
    }

    const grid = $('insightsGrid');
    if (!list.length) {
      grid.innerHTML = '<div class="empty-state">Clique em Recalcular Insights para gerar uma análise.</div>';
      return;
    }

    const levelLabels = {
      critical: 'Crítico',
      warning: 'Atenção',
      opportunity: 'Em Acompanhamento',
      positive: 'Destaque Positivo',
      info: 'Informativo',
    };

    grid.innerHTML = list
      .map((ins) => {
        const lvl = ins.level || 'info';
        const pillCls =
          lvl === 'critical'
            ? 'pill-danger'
            : lvl === 'warning'
              ? 'pill-warn'
              : lvl === 'positive'
                ? 'pill-ok'
                : lvl === 'opportunity'
                  ? 'pill-purple'
                  : 'pill-info';
        return `
          <article class="insight-card level-${esc(lvl)}">
            <div><span class="status-pill ${pillCls}">${esc(levelLabels[lvl] || lvl)}</span></div>
            <div class="insight-card-title">${esc(ins.title)}</div>
            <div class="insight-card-summary">${esc(ins.summary)}</div>
            ${ins.recommended_action ? `<div class="insight-card-action"><strong>Ação recomendada:</strong> ${esc(ins.recommended_action)}</div>` : ''}
          </article>
        `;
      })
      .join('');
  }

  function renderPortalCards(containerEl, portals, showResetControls = false) {
    if (!portals || !portals.length) {
      containerEl.innerHTML = '<div class="empty-state">Nenhum portal configurado no tenant.</div>';
      return;
    }

    containerEl.innerHTML = portals
      .map((p) => {
        const c = p.counts || {};
        if (p.is_active === false || p.status === 'COMING_SOON') {
          return `
            <article class="portal-card portal-coming-soon" aria-disabled="true">
              <div class="portal-top">
                <div>
                  <div class="portal-name">${esc(p.display_name)}</div>
                  <div class="portal-motor">Integração em desenvolvimento</div>
                </div>
                <span class="status-pill pill-muted">🔒 Em breve</span>
              </div>
              <div class="portal-coming-note">
                Automação deste convênio ainda não habilitada. Nesta etapa, a emissão automática opera exclusivamente para <strong>INAS — GDF Saúde</strong> e <strong>Saúde Caixa</strong>.
              </div>
              <div class="portal-actions">
                <span class="muted-text">Inacessível • Próxima etapa</span>
              </div>
            </article>
          `;
        }

        const isDown = p.status === 'DOWN';
        const isRunning = p.status === 'RUNNING';
        const pillCls = isDown ? 'pill-danger' : isRunning ? 'pill-info' : 'pill-ok';
        const pillText = isDown ? 'FORA DO AR' : isRunning ? 'IA OPERANDO' : 'ONLINE';
        const pct = c.total > 0 ? Math.round(((c.done || 0) / c.total) * 100) : 0;
        const brk = p.breaker;

        return `
          <article class="portal-card ${isDown ? 'portal-down' : ''}">
            <div class="portal-top">
              <div>
                <div class="portal-name">${esc(p.display_name)}</div>
                <div class="portal-motor">${esc(p.motor)} • ${c.total || 0} no período</div>
              </div>
              <span class="status-pill ${pillCls}">${pillText}</span>
            </div>

            <div class="portal-metrics">
              <div class="portal-metric"><strong>${c.running || 0}</strong><span>Agora</span></div>
              <div class="portal-metric"><strong>${(c.pending || 0) + (c.deferred || 0)}</strong><span>Fila</span></div>
              <div class="portal-metric"><strong>${c.in_analysis || 0}</strong><span>Análise</span></div>
              <div class="portal-metric"><strong>${c.done || 0}</strong><span>Autoriz.</span></div>
            </div>

            <div class="progress-bar" title="${pct}% autorizadas">
              <div class="progress-fill" style="width:${pct}%"></div>
            </div>

            ${
              isDown && brk
                ? `
                <div class="portal-down-banner">
                  <strong>Pausado automaticamente:</strong> ${esc(brk.reason || 'Instabilidade detectada')}<br/>
                  <span>Retorno automático após: <strong>${esc(formatDateTime(brk.cooldown_until))}</strong></span>
                  ${brk.screenshot_url ? `<div style="margin-top:6px;"><button class="btn-link" data-lightbox="${esc(brk.screenshot_url)}" data-caption="Print de erro — ${esc(p.display_name)}">🖼 Ver print do erro</button></div>` : ''}
                </div>
              `
                : ''
            }

            <div class="portal-actions">
              <button class="btn-link" data-filter-portal="${esc(p.portal_key)}">Ver fila (${c.total || 0}) →</button>
              ${
                showResetControls && isDown
                  ? `<button class="btn btn-sm btn-danger-outline" data-reset-breaker="${esc(p.portal_key)}">Forçar Reteste</button>`
                  : `<span class="muted-text">${c.blocked ? `${c.blocked} com atenção` : 'Sem bloqueios'}</span>`
              }
            </div>
          </article>
        `;
      })
      .join('');
  }

  function renderOverview(data) {
    const k = data.kpis || {};
    const periodInfo = data.period || {};

    $('kpiDone').textContent = k.completed_or_authorized ?? 0;
    $('kpiSuccessRate').textContent = `${k.success_rate_pct ?? 0}% de autorização`;
    $('kpiRunning').textContent = k.running_now ?? 0;
    $('kpiPending').textContent = k.pending_queue ?? 0;
    $('kpiInAnalysis').textContent = k.in_analysis ?? 0;

    const attentionCount = k.attention_needed ?? k.open_alerts ?? 0;
    $('kpiAlerts').textContent = attentionCount;
    $('kpiAlertsSub').textContent =
      attentionCount > 0
        ? `${k.open_alerts || 0} aviso(s) • ${k.attention_jobs || 0} guia(s) c/ erro`
        : 'Nenhuma pendência manual';
    $('kpiRedCard').classList.toggle('has-alerts', attentionCount > 0);

    $('kpiTotalPeriod').textContent = k.total_jobs ?? 0;
    $('kpiAutoOrders').textContent = k.auto_issued_orders ?? 0;

    if (periodInfo.label) {
      $('activePeriodBadge').textContent = periodInfo.label;
      $('chartPeriodTag').textContent = periodInfo.label;
    }

    $('modeBadge').textContent = `Modo: ${data.automation_mode || 'ASSISTED'}`;
    const sch = data.scheduler || {};
    $('schedulerBadge').textContent = sch.running
      ? `Agendador 24/7 ativo (${sch.portal_retry_interval_minutes}m)`
      : 'Agendador em espera (local/VPS)';

    const badge = $('navAlertsBadge');
    if (attentionCount > 0) {
      badge.textContent = attentionCount;
      badge.classList.remove('hidden');
    } else {
      badge.classList.add('hidden');
    }

    const healthPill = $('portalsHealthPill');
    const activeTotal = k.portals_active ?? ((k.portals_online || 0) + (k.portals_down || 0));
    const comingSoon = k.portals_coming_soon || 0;
    healthPill.textContent = `${k.portals_online || 0}/${activeTotal} ativos online${comingSoon ? ` • ${comingSoon} em breve` : ''}`;
    healthPill.className = `status-pill ${(k.portals_down || 0) > 0 ? 'pill-danger' : 'pill-ok'}`;

    renderCharts(data.charts, k);
    renderPortalCards($('overviewPortalsGrid'), data.portals, false);
    renderPortalCards($('portalsHealthGrid'), data.portals, true);

    // Avisos prioritários (vermelho) na home — mostra alertas abertos e também jobs com erro/bloqueio se não houver alerta explícito
    const alertsEl = $('overviewAlertsList');
    const openAlerts = data.open_alerts || [];
    const attentionJobs = (data.recent_jobs || []).filter((j) =>
      ['BLOCKED_MISSING_DOCS', 'DENIED', 'AWAITING_HUMAN_2FA', 'CREDENTIAL_LOCKED', 'IGUT_CLOSE_FAILED'].includes(j.status)
    );

    if (openAlerts.length) {
      alertsEl.innerHTML = openAlerts
        .slice(0, 5)
        .map((a) => {
          const cat = CATEGORY_META[a.category] || { label: a.category, cls: 'pill-danger' };
          return `
            <div class="compact-item" data-jump="alerts">
              <div>
                <div class="compact-title">${esc(a.title)}</div>
                <div class="compact-sub">${esc(a.message.slice(0, 120))}</div>
              </div>
              <span class="status-pill ${cat.cls}">${esc(cat.label)}</span>
            </div>
          `;
        })
        .join('');
    } else if (attentionJobs.length) {
      alertsEl.innerHTML = attentionJobs
        .slice(0, 5)
        .map((j) => {
          const st = STATUS_META[j.status] || { label: j.status, cls: 'pill-danger' };
          return `
            <div class="compact-item" data-open-job="${esc(j.id)}">
              <div>
                <div class="compact-title">${esc(j.patient_name)} • ${esc(j.insurance_name)}</div>
                <div class="compact-sub">${esc((j.denial_reason || 'Requer conferência manual').slice(0, 120))}</div>
              </div>
              <span class="status-pill ${st.cls}">${esc(st.label)}</span>
            </div>
          `;
        })
        .join('');
    } else {
      alertsEl.innerHTML = '<div class="empty-state">Nenhum aviso ou erro pendente neste período!</div>';
    }

    // Últimas atividades
    const jobsEl = $('overviewRecentJobs');
    const recentJobs = data.recent_jobs || [];
    if (!recentJobs.length) {
      jobsEl.innerHTML = '<div class="empty-state">Nenhuma guia registrada para este período.</div>';
    } else {
      jobsEl.innerHTML = recentJobs
        .slice(0, 6)
        .map((j) => {
          const st = STATUS_META[j.status] || { label: j.status, cls: 'pill-info' };
          return `
            <div class="compact-item" data-open-job="${esc(j.id)}">
              <div>
                <div class="compact-title">${esc(j.patient_name)} • ${esc(j.insurance_name)}</div>
                <div class="compact-sub">${esc(j.appointment_date || '—')} ${esc(j.appointment_time || '')} • ${esc(j.appointment_type)}</div>
              </div>
              <span class="status-pill ${st.cls}">${esc(st.label)}</span>
            </div>
          `;
        })
        .join('');
    }

    // Popular filtro de portais na aba Guias (apenas ativos selecionáveis)
    const portalSel = $('jobPortalFilter');
    const currentPortalVal = portalSel.value;
    portalSel.innerHTML =
      '<option value="">Todos os convênios ativos</option>' +
      (data.portals || [])
        .map((p) =>
          p.is_active
            ? `<option value="${esc(p.portal_key)}">${esc(p.display_name)}</option>`
            : `<option value="${esc(p.portal_key)}" disabled>${esc(p.display_name)} (Em breve)</option>`
        )
        .join('');
    portalSel.value = currentPortalVal;

    renderCronRuns(data.recent_cron_runs || []);
    renderJobsTable();
  }

  function renderOrderBadge(job) {
    const resolved = (job.metadata || {}).medical_order_resolved;
    if (resolved && resolved.issued_automatically) {
      return '<span class="status-pill pill-purple" title="Emitido automaticamente via Dr. Marcondes">Emitido Auto (Dr. Marcondes)</span>';
    }
    if (resolved && resolved.found) {
      return `<span class="status-pill pill-ok" title="Encontrado na aba ${esc(resolved.tab)}">iGUT (${esc(resolved.age_days ?? 0)}d)</span>`;
    }
    if (job.metadata && job.metadata.medical_order_local_path) {
      return '<span class="status-pill pill-ok">Anexado</span>';
    }
    return '<span class="muted-text">—</span>';
  }

  function renderJobsTable() {
    const jobs = (state.overview && state.overview.recent_jobs) || [];
    const q = ($('jobSearchInput').value || '').trim().toLowerCase();
    const portalFilter = $('jobPortalFilter').value;
    const statusFilter = $('jobStatusFilter').value;

    const filtered = jobs.filter((j) => {
      if (portalFilter && j.portal_key !== portalFilter) return false;
      if (statusFilter && j.status !== statusFilter) return false;
      if (q) {
        const hay = `${j.patient_name} ${j.patient_cpf} ${j.insurance_name} ${j.guide_number || ''} ${j.appointment_type}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const tbody = $('jobsTableBody');
    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; padding:28px; color:var(--muted);">Nenhuma guia encontrada para os filtros aplicados.</td></tr>';
      return;
    }

    tbody.innerHTML = filtered
      .map((j) => {
        const st = STATUS_META[j.status] || { label: j.status, cls: 'pill-info' };
        return `
          <tr>
            <td>
              <strong>${esc(j.appointment_date || '—')}</strong><br/>
              <span class="muted-text">${esc(j.appointment_time || '')}</span>
            </td>
            <td>
              <strong>${esc(j.patient_name)}</strong><br/>
              <span class="muted-text">${esc(j.card_number || 'Sem carteirinha')}</span>
            </td>
            <td>
              <strong>${esc(j.insurance_name)}</strong><br/>
              <span class="muted-text">${esc(j.portal_key || '—')}</span>
            </td>
            <td>
              ${esc(j.appointment_type)}<br/>
              <span class="muted-text">${esc(j.specialty || j.doctor_name || '')}</span>
            </td>
            <td>${renderOrderBadge(j)}</td>
            <td><span class="status-pill ${st.cls}">${esc(st.label)}</span></td>
            <td>
              ${j.guide_number ? `<strong>${esc(j.guide_number)}</strong>` : '<span class="muted-text">—</span>'}
              ${j.auth_password ? `<br/><span class="muted-text">Senha: ${esc(j.auth_password)}</span>` : ''}
            </td>
            <td>
              <button class="btn btn-sm btn-secondary" data-open-job="${esc(j.id)}">Detalhes</button>
            </td>
          </tr>
        `;
      })
      .join('');
  }

  function renderCronRuns(runs) {
    const tbody = $('cronRunsBody');
    if (!runs.length) {
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center; padding:24px; color:var(--muted);">Nenhuma execução de rotina registrada ainda.</td></tr>';
      return;
    }
    tbody.innerHTML = runs
      .map((r) => {
        const cls = r.status === 'OK' ? 'pill-ok' : 'pill-danger';
        return `
          <tr>
            <td><strong>${esc(r.job_name)}</strong></td>
            <td><span class="status-pill ${cls}">${esc(r.status)}</span></td>
            <td>${esc(r.summary || '—')}</td>
            <td>${r.duration_ms ? `${(r.duration_ms / 1000).toFixed(1)}s` : '—'}</td>
            <td>${esc(formatDateTime(r.finished_at))}</td>
          </tr>
        `;
      })
      .join('');
  }

  async function loadAlerts() {
    const st = $('alertStatusFilter').value;
    const cat = $('alertCategoryFilter').value;
    const params = new URLSearchParams({ status: st });
    if (cat) params.set('category', cat);
    const data = await api(`/api/v1/dashboard/alerts?${params.toString()}`);
    state.alerts = data.alerts || [];
    renderAlertsList();
  }

  let activeModalHandler = null;

  function openActionModal({ title, desc, fieldsHtml, submitLabel, onSubmit }) {
    $('actionModalTitle').textContent = title;
    $('actionModalDesc').textContent = desc || '';
    $('actionModalFields').innerHTML = fieldsHtml;
    $('submitActionModalBtn').textContent = submitLabel || 'Confirmar';
    activeModalHandler = onSubmit;
    $('actionModalBackdrop').classList.remove('hidden');
    const firstInput = $('actionModalFields').querySelector('input, textarea');
    if (firstInput) firstInput.focus();
  }

  function closeActionModal() {
    $('actionModalBackdrop').classList.add('hidden');
    activeModalHandler = null;
  }

  function openUpdateCardModal(jobId, patientName, currentCard) {
    openActionModal({
      title: 'Informar Carteirinha Real',
      desc: `Paciente: ${patientName || 'Atendimento'}. Ao salvar, o sistema valida o número, fecha o aviso e já reprocessa a fila.`,
      submitLabel: 'Salvar & Reprocessar',
      fieldsHtml: `
        <div class="form-field">
          <label for="modalCardNumber">Número da Carteirinha (real)</label>
          <input id="modalCardNumber" name="card_number" type="text" required placeholder="Ex.: 024100083749001" value="" />
          ${currentCard ? `<span class="muted-text">Valor anterior recusado: ${esc(currentCard)}</span>` : ''}
        </div>
        <div class="form-field">
          <label for="modalCardValidity">Validade (opcional — MM/AAAA ou DD/MM/AAAA)</label>
          <input id="modalCardValidity" name="card_validity" type="text" placeholder="Ex.: 12/2028" />
        </div>
      `,
      onSubmit: async (formData) => {
        const cardNumber = (formData.get('card_number') || '').trim();
        const cardValidity = (formData.get('card_validity') || '').trim();
        const res = await api(`/api/v1/dashboard/jobs/${encodeURIComponent(jobId)}/update-card-and-retry`, {
          method: 'POST',
          body: JSON.stringify({
            card_number: cardNumber,
            card_validity: cardValidity,
            run_now: true,
            updated_by: 'equipe',
          }),
        });
        showToast(`Carteirinha atualizada! Novo status: ${(res.job && res.job.status) || 'atualizado'}`);
        closeActionModal();
        await loadAll();
        if (state.view === 'alerts') await loadAlerts();
      },
    });
  }

  function openResolveModal({ mode, id, title }) {
    openActionModal({
      title: title || 'Marcar como Resolvido Manualmente',
      desc: 'Registre rapidamente o que foi feito para manter a trilha de auditoria limpa.',
      submitLabel: 'Confirmar Resolução',
      fieldsHtml: `
        <div class="form-field">
          <label for="modalResolveNote">Observação da resolução</label>
          <textarea id="modalResolveNote" name="note" rows="3" required>Resolvido manualmente pela equipe</textarea>
        </div>
      `,
      onSubmit: async (formData) => {
        const note = (formData.get('note') || 'Resolvido manualmente pela equipe').trim();
        if (mode === 'alert') {
          await api(`/api/v1/dashboard/alerts/${encodeURIComponent(id)}/resolve`, {
            method: 'POST',
            body: JSON.stringify({ status: 'RESOLVED_MANUAL', resolution_note: note, resolved_by: 'equipe' }),
          });
        } else {
          await api(`/api/v1/dashboard/jobs/${encodeURIComponent(id)}/resolve-manual`, {
            method: 'POST',
            body: JSON.stringify({ note, resolved_by: 'equipe', mark_completed: true }),
          });
          $('drawerBackdrop').classList.add('hidden');
        }
        showToast('Resolução registrada com sucesso!');
        closeActionModal();
        await loadAll();
        if (state.view === 'alerts') await loadAlerts();
      },
    });
  }

  function renderAlertQuickActions(a) {
    const isOpen = a.status === 'OPEN';
    const buttons = [];

    if (isOpen) {
      if (a.category === 'FAKE_OR_MISSING_CARD' && a.job_id) {
        buttons.push(
          `<button class="btn btn-sm btn-amber" data-update-card="${esc(a.job_id)}" data-patient="${esc(a.patient_name)}" data-card="${esc((a.metadata && a.metadata.card_number_found) || '')}">💳 Informar Carteirinha</button>`
        );
      } else if (a.category === 'PORTAL_DOWN' && a.portal_key) {
        if (a.screenshot_url) {
          buttons.push(
            `<button class="btn btn-sm btn-secondary" data-lightbox="${esc(a.screenshot_url)}" data-caption="Print de erro — ${esc(a.title)}">🖼 Ver Print</button>`
          );
        }
        buttons.push(
          `<button class="btn btn-sm btn-danger-outline" data-reset-breaker="${esc(a.portal_key)}">⚡ Forçar Reteste</button>`
        );
      } else if (a.category === 'IGUT_SESSION_EXPIRED') {
        const isDoctor = /marcondes|médico|medico|doctor/i.test(`${a.title} ${a.message}`);
        buttons.push(
          `<button class="btn btn-sm btn-primary" data-renew-igut="${isDoctor ? 'doctor' : 'admin'}">🔐 Renovar Sessão iGUT</button>`
        );
      } else if (a.category === 'MEDICAL_ORDER_ERROR' && a.job_id) {
        buttons.push(
          `<button class="btn btn-sm btn-primary" data-retry-job="${esc(a.job_id)}">🩺 Reemitir Pedido (Dr. Marcondes)</button>`
        );
      } else if (a.category === 'HUMAN_2FA_REQUIRED' && a.job_id) {
        buttons.push(
          `<button class="btn btn-sm btn-primary" data-retry-job="${esc(a.job_id)}">🔓 2FA Concluído — Retomar</button>`
        );
      } else if (a.job_id) {
        buttons.push(
          `<button class="btn btn-sm btn-ghost" data-retry-job="${esc(a.job_id)}">↻ Tentar Novamente</button>`
        );
      }

      buttons.push(
        `<button class="btn btn-sm btn-success" data-resolve-alert="${esc(a.id)}">✓ Resolvido</button>`
      );
    }

    if (a.job_id) {
      buttons.push(`<button class="btn btn-sm btn-secondary" data-open-job="${esc(a.job_id)}">Detalhes</button>`);
    }

    return buttons.join('');
  }

  function renderAlertsList() {
    const q = ($('alertSearchInput').value || '').trim().toLowerCase();
    const list = (state.alerts || []).filter((a) => {
      if (!q) return true;
      const hay = `${a.title} ${a.message} ${a.patient_name} ${a.insurance_name} ${a.category}`.toLowerCase();
      return hay.includes(q);
    });

    const container = $('alertsList');
    if (!list.length) {
      container.innerHTML = '<div class="empty-state">Nenhum aviso encontrado neste filtro.</div>';
      return;
    }

    container.innerHTML = list
      .map((a) => {
        const cat = CATEGORY_META[a.category] || { label: a.category, cls: 'pill-warn' };
        const isOpen = a.status === 'OPEN';
        return `
          <article class="alert-card sev-${esc(a.severity)} status-${esc(a.status)}">
            <div>
              <div class="alert-meta-row">
                <span class="status-pill ${cat.cls}">${esc(cat.label)}</span>
                <span class="status-pill ${isOpen ? 'pill-danger' : 'pill-ok'}">${esc(a.status)}</span>
                ${a.insurance_name ? `<span class="muted-text">• ${esc(a.insurance_name)}</span>` : ''}
                <span class="muted-text">• ${esc(formatDateTime(a.created_at))}</span>
              </div>
              <div class="alert-title">${esc(a.title)}</div>
              <div class="alert-message">${esc(a.message)}</div>
              ${a.recommended_action ? `<div class="alert-action-box"><strong>O que fazer:</strong> ${esc(a.recommended_action)}</div>` : ''}
              ${a.resolution_note ? `<div class="muted-text" style="margin-top:8px;">✓ ${esc(a.resolution_note)} (${esc(a.resolved_by || 'equipe')})</div>` : ''}
            </div>

            <div class="alert-right">
              ${
                a.screenshot_url
                  ? `<img class="thumb-shot" src="${esc(a.screenshot_url)}" alt="Print do aviso" data-lightbox="${esc(a.screenshot_url)}" data-caption="${esc(a.title)}" />`
                  : ''
              }
              <div style="display:flex; flex-wrap:wrap; gap:6px; justify-content:flex-end;">
                ${renderAlertQuickActions(a)}
              </div>
            </div>
          </article>
        `;
      })
      .join('');
  }

  async function loadPublications() {
    const q = ($('hubSearchInput').value || '').trim();
    const mod = $('hubModuleFilter').value;
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (mod) params.set('module_key', mod);
    const data = await api(`/api/v1/dashboard/publications?${params.toString()}`);
    state.publications = data.publications || [];

    const modSel = $('hubModuleFilter');
    const cur = modSel.value;
    const uniqueMods = new Map();
    state.publications.forEach((p) => uniqueMods.set(p.module_key, p.module_name));
    if (uniqueMods.size > 0) {
      modSel.innerHTML =
        '<option value="">Todos os módulos</option>' +
        [...uniqueMods.entries()].map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join('');
      modSel.value = cur;
    }

    const grid = $('hubGrid');
    if (!state.publications.length) {
      grid.innerHTML = `
        <div class="empty-state" style="grid-column: 1 / -1;">
          <strong>Central Hermes pronta para novos módulos da clínica!</strong><br/>
          Briefings diários, resumos de WhatsApp, relatórios financeiros e novas automações publicadas pelo Hermes via
          <code>POST /api/v1/dashboard/publications</code> aparecerão aqui automaticamente com miniaturas e metadados.
        </div>
      `;
      return;
    }

    grid.innerHTML = state.publications
      .map((p) => `
        <article class="hub-card">
          ${p.thumbnail_url ? `<img class="hub-thumb" src="${esc(p.thumbnail_url)}" alt="${esc(p.title)}" data-lightbox="${esc(p.thumbnail_url)}" data-caption="${esc(p.title)}" />` : ''}
          <div class="hub-card-body">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
              <span class="status-pill pill-info">${esc(p.module_name)}</span>
              <span class="muted-text">${esc(formatDateTime(p.created_at))}</span>
            </div>
            <h3 style="font-size:0.96rem; color:var(--text);">${esc(p.title)}</h3>
            <p class="muted-text">${esc(p.summary || 'Sem resumo')}</p>
            <div class="hub-meta-strip">
              ${p.duration_seconds ? `<span>⏱ ${Number(p.duration_seconds).toFixed(1)}s</span>` : ''}
              ${p.model_used ? `<span>🤖 ${esc(p.model_used)}</span>` : ''}
              ${p.tokens_estimated ? `<span>∑ ${p.tokens_estimated} tok</span>` : ''}
              ${p.cost_usd ? `<span>$${Number(p.cost_usd).toFixed(4)}</span>` : ''}
            </div>
          </div>
        </article>
      `)
      .join('');
  }

  async function openJobDrawer(jobId) {
    try {
      const data = await api(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
      const j = data.job;
      const events = data.events || [];
      const st = STATUS_META[j.status] || { label: j.status, cls: 'pill-info' };
      const meta = j.metadata || {};
      const shotUrl = meta.screenshot_path
        ? `/api/v1/dashboard/artifacts/screenshot/${encodeURIComponent(meta.screenshot_path.split(/[\\/]/).pop())}`
        : '';
      const pdfUrl = meta.pdf_local_path
        ? `/api/v1/dashboard/artifacts/download/${encodeURIComponent(meta.pdf_local_path.split(/[\\/]/).pop())}`
        : '';
      const orderPdfUrl = meta.medical_order_local_path
        ? `/api/v1/dashboard/artifacts/download/${encodeURIComponent(meta.medical_order_local_path.split(/[\\/]/).pop())}`
        : '';

      $('drawerTitle').textContent = j.patient_name;
      $('drawerSub').textContent = `${j.insurance_name} • Agenda ${j.appointment_date || '—'} ${j.appointment_time || ''}`;
      $('drawerBody').innerHTML = `
        <div style="display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap;">
          <span class="status-pill ${st.cls}">${esc(st.label)}</span>
          <div style="display:flex; gap:8px; flex-wrap:wrap;">
            <button class="btn btn-sm btn-secondary" data-retry-job="${esc(j.id)}">↻ Reprocessar Agora</button>
            <button class="btn btn-sm btn-primary" data-resolve-job="${esc(j.id)}">✓ Marcar Resolvido Manual</button>
          </div>
        </div>

        <div class="kv-grid">
          <div class="kv-box"><label>CPF</label><span>${esc(j.patient_cpf || '—')}</span></div>
          <div class="kv-box"><label>Carteirinha</label><span>${esc(j.card_number || 'Ausente')}</span></div>
          <div class="kv-box"><label>Médico / Especialidade</label><span>${esc(j.doctor_name || '—')} (${esc(j.specialty || '—')})</span></div>
          <div class="kv-box"><label>Procedimento / TUSS</label><span>${esc(j.appointment_type)} (${esc((j.procedure_codes || []).join(', ') || '—')})</span></div>
          <div class="kv-box"><label>Nº Guia Operadora</label><span>${esc(j.guide_number || '—')}</span></div>
          <div class="kv-box"><label>Senha / Validade</label><span>${esc(j.auth_password || '—')} / ${esc(j.validity_date || '—')}</span></div>
        </div>

        ${j.denial_reason ? `<div class="portal-down-banner"><strong>Motivo / Pendência:</strong><br/>${esc(j.denial_reason)}</div>` : ''}

        ${
          pdfUrl || orderPdfUrl || shotUrl
            ? `
            <div style="display:flex; gap:10px; flex-wrap:wrap;">
              ${pdfUrl ? `<a class="btn btn-sm btn-secondary" href="${esc(pdfUrl)}" target="_blank" rel="noopener">📄 PDF Guia Autorizada</a>` : ''}
              ${orderPdfUrl ? `<a class="btn btn-sm btn-secondary" href="${esc(orderPdfUrl)}" target="_blank" rel="noopener">🩺 PDF Pedido Médico</a>` : ''}
              ${shotUrl ? `<button class="btn btn-sm btn-ghost" data-lightbox="${esc(shotUrl)}" data-caption="Print — ${esc(j.patient_name)}">🖼 Ver Print</button>` : ''}
            </div>
          `
            : ''
        }

        <div>
          <h4 style="font-size:0.86rem; color:var(--text); margin-bottom:10px;">Linha do Tempo da Automação</h4>
          <div class="timeline">
            ${events
              .slice()
              .reverse()
              .map(
                (ev) => `
                <div class="timeline-item">
                  <div class="timeline-type">${esc(ev.event_type)}</div>
                  <div class="timeline-msg">${esc(ev.message)}</div>
                  <div class="timeline-date">${esc(formatDateTime(ev.created_at))}</div>
                </div>
              `
              )
              .join('') || '<div class="muted-text">Sem eventos registrados.</div>'}
          </div>
        </div>
      `;
      $('drawerBackdrop').classList.remove('hidden');
    } catch (err) {
      showToast(`Erro ao carregar guia: ${err.message}`);
    }
  }

  async function loadAll() {
    try {
      const params = new URLSearchParams({ period: state.period });
      if (state.dateFilter) params.set('appointment_date', state.dateFilter);
      const data = await api(`/api/v1/dashboard/overview?${params.toString()}`);
      state.overview = data;
      applyBranding(data.theme, data.medical_order_issuer);
      renderInsights(data.insights);
      renderOverview(data);

      if (state.view === 'alerts') await loadAlerts();
      if (state.view === 'hub') await loadPublications();
    } catch (err) {
      showToast(`Falha ao atualizar painel: ${err.message}`);
    }
  }

  function switchView(viewName) {
    state.view = viewName;
    document.querySelectorAll('.nav-item').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.view === viewName);
    });
    document.querySelectorAll('.view').forEach((sec) => {
      sec.classList.toggle('active', sec.id === `view-${viewName}`);
    });
    $('sidebar').classList.remove('open');
    if (viewName === 'alerts') loadAlerts();
    if (viewName === 'hub') loadPublications();
  }

  function setPeriod(periodKey) {
    state.period = periodKey;
    state.dateFilter = '';
    $('dateFilter').value = '';
    document.querySelectorAll('.period-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.period === periodKey);
    });
    loadAll();
  }

  function openLightbox(url, caption) {
    $('lightboxImg').src = url;
    $('lightboxCaption').textContent = caption || 'Evidência capturada';
    $('lightboxBackdrop').classList.remove('hidden');
  }

  function bindEvents() {
    document.querySelectorAll('.nav-item').forEach((btn) => {
      btn.addEventListener('click', () => switchView(btn.dataset.view));
    });

    document.querySelectorAll('.period-btn').forEach((btn) => {
      btn.addEventListener('click', () => setPeriod(btn.dataset.period));
    });

    $('dateFilter').addEventListener('change', (e) => {
      state.dateFilter = e.target.value;
      if (state.dateFilter) {
        document.querySelectorAll('.period-btn').forEach((b) => b.classList.remove('active'));
      } else {
        setPeriod('all');
        return;
      }
      loadAll();
    });

    $('openSidebarBtn').addEventListener('click', () => $('sidebar').classList.add('open'));
    $('closeSidebarBtn').addEventListener('click', () => $('sidebar').classList.remove('open'));

    $('insightsToggle').addEventListener('click', () => {
      const acc = $('insightsAccordion');
      const body = $('insightsBody');
      const isOpen = acc.classList.toggle('open');
      body.classList.toggle('hidden', !isOpen);
      $('insightsToggle').setAttribute('aria-expanded', String(isOpen));
    });

    $('refreshInsightsBtn').addEventListener('click', async () => {
      try {
        const res = await api('/api/v1/dashboard/insights/refresh', { method: 'POST' });
        renderInsights(res.insights);
        showToast('Insights de IA recalculados!');
      } catch (err) {
        showToast(`Erro: ${err.message}`);
      }
    });

    $('refreshBtn').addEventListener('click', () => {
      loadAll();
      showToast('Painel atualizado.');
    });

    $('runQueueBtn').addEventListener('click', async () => {
      try {
        showToast('Processando fila de guias...');
        const res = await api('/api/v1/dashboard/queue/run', { method: 'POST', body: JSON.stringify({ limit: 50 }) });
        showToast(`Fila concluída: ${res.processed} processado(s), ${res.skipped_blocked_docs} pulado(s).`);
        await loadAll();
      } catch (err) {
        showToast(`Erro na fila: ${err.message}`);
      }
    });

    $('recheckAnalysisBtn').addEventListener('click', async () => {
      try {
        const res = await api('/api/v1/jobs/recheck-analysis', { method: 'POST' });
        showToast(`Reconsulta concluída: ${res.checked} guia(s) verificada(s).`);
        await loadAll();
      } catch (err) {
        showToast(`Erro: ${err.message}`);
      }
    });

    $('retryDeferredBtn').addEventListener('click', async () => {
      try {
        const res = await api('/api/v1/jobs/retry-deferred', {
          method: 'POST',
          body: JSON.stringify({ force_reset_breaker: false }),
        });
        showToast(`Reteste concluído: ${res.retried}/${res.total_deferred} retestado(s).`);
        await loadAll();
      } catch (err) {
        showToast(`Erro: ${err.message}`);
      }
    });

    $('scanIgutBtn').addEventListener('click', async () => {
      try {
        const today = new Date();
        const end = new Date(today.getTime() + 2 * 86400000);
        const fmt = (d) => d.toISOString().slice(0, 10);
        const res = await api('/api/v1/jobs/scan-igut', {
          method: 'POST',
          body: JSON.stringify({ date_start: fmt(today), date_end: fmt(end) }),
        });
        showToast(`Agenda iGUT varrida: ${res.created || 0} novo(s) atendimento(s) na fila.`);
        await loadAll();
      } catch (err) {
        showToast(`Falha na varredura iGUT: ${err.message}`);
      }
    });

    $('alertStatusFilter').addEventListener('change', loadAlerts);
    $('alertCategoryFilter').addEventListener('change', loadAlerts);
    $('alertSearchInput').addEventListener('input', renderAlertsList);
    $('jobSearchInput').addEventListener('input', renderJobsTable);
    $('jobPortalFilter').addEventListener('change', renderJobsTable);
    $('jobStatusFilter').addEventListener('change', renderJobsTable);
    $('hubSearchInput').addEventListener('input', loadPublications);
    $('hubModuleFilter').addEventListener('change', loadPublications);

    $('closeDrawerBtn').addEventListener('click', () => $('drawerBackdrop').classList.add('hidden'));
    $('drawerBackdrop').addEventListener('click', (e) => {
      if (e.target === $('drawerBackdrop')) $('drawerBackdrop').classList.add('hidden');
    });

    $('closeLightboxBtn').addEventListener('click', () => $('lightboxBackdrop').classList.add('hidden'));
    $('lightboxBackdrop').addEventListener('click', (e) => {
      if (e.target === $('lightboxBackdrop')) $('lightboxBackdrop').classList.add('hidden');
    });

    $('closeActionModalBtn').addEventListener('click', closeActionModal);
    $('cancelActionModalBtn').addEventListener('click', closeActionModal);
    $('actionModalBackdrop').addEventListener('click', (e) => {
      if (e.target === $('actionModalBackdrop')) closeActionModal();
    });
    $('actionModalForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!activeModalHandler) return;
      try {
        await activeModalHandler(new FormData(e.target));
      } catch (err) {
        showToast(`Erro: ${err.message}`);
      }
    });

    document.body.addEventListener('click', async (e) => {
      const target = e.target.closest('[data-jump], [data-kpi-jump], [data-filter-portal], [data-open-job], [data-lightbox], [data-update-card], [data-renew-igut], [data-resolve-alert], [data-retry-job], [data-resolve-job], [data-reset-breaker]');
      if (!target) return;

      if (target.dataset.renewIgut) {
        try {
          const role = target.dataset.renewIgut;
          const res = await api('/api/v1/dashboard/igut/renew-session', {
            method: 'POST',
            body: JSON.stringify({ role }),
          });
          showToast(res.message || 'Procedimento de renovação iniciado!');
          if (res.url) {
            window.open(res.url, '_blank', 'noopener');
          }
        } catch (err) {
          showToast(`Erro ao iniciar renovação: ${err.message}`);
        }
        return;
      }

      if (target.dataset.kpiJump) {
        $('jobStatusFilter').value = target.dataset.kpiJump;
        switchView('guides');
        renderJobsTable();
        return;
      }

      if (target.dataset.jump) {
        switchView(target.dataset.jump);
        return;
      }

      if (target.dataset.filterPortal) {
        $('jobPortalFilter').value = target.dataset.filterPortal;
        switchView('guides');
        renderJobsTable();
        return;
      }

      if (target.dataset.openJob) {
        openJobDrawer(target.dataset.openJob);
        return;
      }

      if (target.dataset.lightbox) {
        openLightbox(target.dataset.lightbox, target.dataset.caption);
        return;
      }

      if (target.dataset.updateCard) {
        openUpdateCardModal(
          target.dataset.updateCard,
          target.dataset.patient || '',
          target.dataset.card || ''
        );
        return;
      }

      if (target.dataset.resolveAlert) {
        openResolveModal({
          mode: 'alert',
          id: target.dataset.resolveAlert,
          title: 'Resolver Aviso Manualmente',
        });
        return;
      }

      if (target.dataset.retryJob) {
        try {
          showToast('Reprocessando guia...');
          const res = await api(`/api/v1/jobs/${encodeURIComponent(target.dataset.retryJob)}/run`, { method: 'POST', body: '{}' });
          showToast(`Status atualizado: ${res.job.status}`);
          await loadAll();
          if (state.view === 'alerts') await loadAlerts();
        } catch (err) {
          showToast(`Erro ao reprocessar: ${err.message}`);
        }
        return;
      }

      if (target.dataset.resolveJob) {
        openResolveModal({
          mode: 'job',
          id: target.dataset.resolveJob,
          title: 'Marcar Atendimento como Resolvido',
        });
        return;
      }

      if (target.dataset.resetBreaker) {
        try {
          const pk = target.dataset.resetBreaker;
          await api('/api/v1/jobs/retry-deferred', {
            method: 'POST',
            body: JSON.stringify({ portal_key: pk, force_reset_breaker: true }),
          });
          showToast(`Portal ${pk} resetado e fila retestada!`);
          await loadAll();
        } catch (err) {
          showToast(`Erro ao resetar portal: ${err.message}`);
        }
      }
    });
  }

  bindEvents();
  loadAll();
  state.refreshTimer = setInterval(loadAll, 15000);
})();
