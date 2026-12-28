"use strict";
// Painel de guias: tudo o que aparece vem do servidor (/painel/api); nada é inventado na tela.

const $ = (id) => document.getElementById(id);
const estado = { eu: null, dia: "", ultimo: 0, dados: null, aba: "lista", timer: null, igut: null, mes: null, voltas: 0 };

const esc = (t) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const hora = (iso) => (iso ? new Date(iso).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "");
const dataHora = (iso) => (iso ? new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—");
const NOMES_ESTADO = { parada: "Parada", rodando: "Rodando", pausando: "Pausando…", pausada: "Pausada", parando: "Parando…" };

async function api(caminho, corpo) {
  const opcoes = corpo === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(corpo) };
  const r = await fetch(`/painel/api/${caminho}`, { credentials: "same-origin", ...opcoes });
  const dados = await r.json().catch(() => ({}));
  if (r.status === 401 && caminho !== "entrar") mostrarEntrada();  // a sessão acabou
  if (!r.ok) throw new Error(dados.detail || `Erro ${r.status}`);
  return dados;
}

function aviso(texto, erro = false) {
  const a = $("aviso");
  a.textContent = texto;
  a.classList.toggle("erro-aviso", erro);
  a.hidden = !texto;
  clearTimeout(aviso.t);
  if (texto) aviso.t = setTimeout(() => (a.hidden = true), erro ? 12000 : 6000);
}

async function acao(botao, fazer, sucesso) {
  botao.disabled = true;
  try {
    const r = await fazer();
    if (sucesso) aviso(typeof sucesso === "function" ? sucesso(r) : sucesso);
  } catch (e) {
    aviso(e.message, true);
  } finally {
    await atualizar();
    desenharCalendario();
  }
}

// ------------------------------------------------------------------ entrada

function mostrarEntrada() {
  clearInterval(estado.timer);
  $("app").hidden = true;
  $("entrada").hidden = false;
}

$("perfil").addEventListener("change", () => ($("campo-nome").hidden = $("perfil").value === "medico"));

$("form-entrada").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("erro-entrada").textContent = "";
  try {
    estado.eu = await api("entrar", { perfil: $("perfil").value, nome: $("nome").value, senha: $("senha").value });
    $("senha").value = "";
    abrir();
  } catch (e) {
    $("erro-entrada").textContent = e.message;
  }
});

$("sair").addEventListener("click", async () => { await api("sair", {}).catch(() => {}); mostrarEntrada(); });

function amanha() {
  const d = new Date(); d.setDate(d.getDate() + 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function abrir() {
  $("entrada").hidden = true;
  $("app").hidden = false;
  $("quem").textContent = `${estado.eu.nome} · ${estado.eu.perfil === "medico" ? "Médico" : "Equipe"}`;
  $("aprovar").hidden = estado.eu.perfil !== "medico";
  if (!estado.dia) { estado.dia = amanha(); $("dia").value = estado.dia; }
  $("hoje").textContent = maiuscula(new Date().toLocaleDateString("pt-BR", { weekday: "long", day: "numeric", month: "long" }));
  estado.mes = null; desenharCalendario();
  estado.ultimo = 0; $("registro").innerHTML = "";
  clearInterval(estado.timer);
  estado.timer = setInterval(atualizar, 2000);
  atualizar();
  verIgut();
}

// ------------------------------------------------------------------ atualização

async function atualizar() {
  if ($("app").hidden) return;
  let d;
  try { d = await api(`situacao?dia=${estado.dia}&desde=${estado.ultimo}`); } catch { return; }
  // O painel trabalha só com os convênios que o sistema já faz; os outros só aparecem se a pessoa pedir.
  d.todos = d.itens;
  d.itens = d.todos.filter((i) => i.automatizado);
  estado.dados = d;
  desenharEstado(d);
  desenharIndicadores(d.indicadores);
  desenharRosca(d.indicadores);
  desenharLista(d);
  desenharProblemas(d.problemas);
  desenharRegistro(d.log);
  desenharGuias(d.guias_no_sistema || {});
  desenharRoscaGuias(d.guias_no_sistema || {});
  if (estado.aba === "historico") desenharHistorico();
  if (++estado.voltas % 15 === 0) desenharCalendario();  // a cada 30 s
}

function desenharEstado(d) {
  const s = $("estado");
  s.textContent = NOMES_ESTADO[d.estado] || d.estado;
  s.className = `selo ${d.estado}`;
  const tem = d.itens.length > 0, livre = d.estado === "parada" && !d.ocupado;
  const pend = d.indicadores.pendentes;
  $("carregar").disabled = !livre;
  $("carregar").textContent = d.ocupado === "carregando" ? "Carregando…" : "Carregar lista";
  $("conferir").disabled = !livre || !tem;
  $("conferir").textContent = d.ocupado === "conferindo" ? "Conferindo…" : "Conferir sem gravar";
  $("iniciar").disabled = !livre || !tem || pend === 0;
  $("pausar").disabled = d.estado !== "rodando";
  $("retomar").disabled = !(["pausada", "pausando"].includes(d.estado) || (livre && pend > 0 && d.indicadores.feitos > 0));
  $("parar").disabled = !["rodando", "pausada", "pausando"].includes(d.estado);
  // Só pedido NOVO precisa da aprovação: o que já tem guia ou pedido não. Quem diz é a conferência.
  const pedidos = d.itens.filter((i) => i.decisao === "PREPARAR" && !i.removido && i.etapa === "na_lista");
  const semConferir = pedidos.filter((i) => i.precisa_pedido === -1).length;
  const novos = pedidos.filter((i) => i.precisa_pedido === 1);
  const jaAprovados = new Set(d.aprovacao ? d.aprovacao.chaves : []);
  const faltam = novos.filter((i) => !jaAprovados.has(i.chave));
  $("aprovar").disabled = !livre || semConferir > 0 || faltam.length === 0;
  $("aprovar").textContent = semConferir ? "Confira antes de aprovar" : faltam.length ? `Aprovar ${faltam.length} pedido(s) novo(s)` : (jaAprovados.size ? "Pedidos aprovados" : "Nenhum pedido novo");
  $("aprovacao").textContent = d.aprovacao ? `Aprovado por ${d.aprovacao.por} em ${dataHora(d.aprovacao.em)} (${d.aprovacao.chaves.length} pedido(s))`
    : semConferir ? "" : faltam.length ? `${faltam.length} pedido(s) novo(s) aguardando a aprovação do médico` : "";
  desenharPassos(d, { semConferir, faltam: faltam.length, livre });
  desenharCarregando(d.ocupado);
  const a = d.atual || {};
  $("agora").textContent = d.estado === "parada" ? (d.ocupado ? (d.ocupado === "carregando" ? "Lendo a agenda no iGUT…" : "Conferindo, sem gravar…") : "Parada.")
    : a.paciente ? `${NOMES_ESTADO[d.estado]}: ${a.horario} ${a.paciente} — ${a.tipo}` : NOMES_ESTADO[d.estado];
}

// Enquanto lê a agenda ou confere: rodinha, o que está fazendo e há quanto tempo.
function desenharCarregando(ocupado) {
  const caixa = $("carregando");
  if (!ocupado) { estado.desde = 0; caixa.hidden = true; document.body.classList.remove("ocupado"); return; }
  if (!estado.desde) estado.desde = Date.now();
  const s = Math.round((Date.now() - estado.desde) / 1000);
  $("carregando-texto").textContent = ocupado === "carregando" ? "Lendo a agenda do dia no iGUT…" : "Conferindo no iGUT quem já tem guia, sem gravar nada…";
  $("carregando-tempo").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  caixa.hidden = false; document.body.classList.add("ocupado");
}

function desenharPassos(d, { semConferir, faltam, livre }) {
  const tem = d.todos.length > 0, i = d.indicadores, igutOk = estado.igut && estado.igut.logado;
  const fim = tem && i.pendentes === 0;
  const feito = { 1: tem, 2: tem && semConferir === 0, 3: tem && semConferir === 0 && faltam === 0, 4: igutOk, 5: fim };
  const passo = d.estado !== "parada" ? 5 : [1, 2, 3, 4, 5].find((n) => !feito[n]) || 0;
  document.querySelectorAll("#passos li").forEach((li) => {
    const n = Number(li.dataset.passo);
    li.classList.toggle("feito", feito[n] && n !== passo);
    li.classList.toggle("agora", n === passo);
  });
  const medico = estado.eu && estado.eu.perfil === "medico";
  const texto = {
    1: "Escolha o dia no calendário e clique em Carregar lista. O painel lê a agenda no iGUT e já confere quem tem guia, sem gravar nada (leva alguns minutos).",
    2: "Clique em Conferir sem gravar. Cada linha vai mostrar o que o sistema faria. Nada é salvo nem enviado.",
    3: medico ? `Confira a lista e clique em "Aprovar ${faltam} pedido(s) novo(s)". O sistema vai assiná-los com o seu certificado.`
      : `Há ${faltam} pedido(s) novo(s). O médico precisa entrar no painel (botão Sair > perfil Médico) e clicar em Aprovar.`,
    4: "Clique no selo iGUT, lá em cima. Se o Chrome do iGUT estiver fechado, o painel abre; entre nele com o login do médico e clique no selo de novo.",
    5: d.estado === "rodando" ? "Trabalhando. Acompanhe à direita. Pausar e Parar esperam a paciente atual terminar."
      : d.estado === "pausada" ? "Pausado. Clique em Retomar para continuar de onde parou."
      : d.estado !== "parada" ? "Terminando a paciente atual…"
      : "Tudo pronto. Clique em Iniciar. O sistema faz uma paciente por vez e mostra tudo à direita.",
    0: i.problemas ? `Lista concluída. Há ${i.problemas} problema(s) para alguém ver, na aba Problemas.` : "Lista concluída. Nada pendente.",
  }[passo];
  $("proximo").textContent = `Próximo passo: ${texto}`;
  const botao = { 1: "carregar", 2: "conferir", 3: medico ? "aprovar" : "sair", 4: "ver-igut", 5: d.estado === "pausada" ? "retomar" : "iniciar" }[passo];
  for (const id of ["carregar", "conferir", "aprovar", "sair", "ver-igut", "iniciar", "retomar"]) $(id).classList.toggle("destaque", id === botao && livre !== false);
}

function desenharIndicadores(i) {
  $("i-total").textContent = i.total; $("i-autorizadas").textContent = i.autorizadas;
  $("i-analise").textContent = i.em_analise; $("i-negadas").textContent = i.negadas;
  $("i-pendentes").textContent = i.pendentes; $("i-problemas").textContent = i.problemas;
  $("barra").style.width = `${i.progresso}%`;
  $("i-progresso").textContent = `${i.feitos} de ${i.total} feitos (${i.progresso}%)`;
  $("i-equipe").textContent = i.ja_tinham_guia ? `${i.ja_tinham_guia} pela equipe` : "";
  $("n-problemas").textContent = i.problemas;
}

function classe(situacao) {
  if (["Autorizada", "Autorizada (equipe)"].includes(situacao)) return "ok";
  if (situacao === "Em análise") return "analise";
  if (["Negada", "Precisa de alguém"].includes(situacao)) return "ruim";
  if (situacao === "Em andamento") return "andamento";
  if (["Aguardando", "Convênio sem portal"].includes(situacao)) return "";
  return "atencao";
}

function oQueFaz(i) {
  if (i.decisao === "PREPARAR") return `Pedido médico + guia<span class="msg">${esc(i.resumo)}</span>`;
  if (i.decisao === "PULAR") return "Só a guia";
  return "Uma pessoa confere";
}

function desenharLista(d) {
  const busca = $("busca").value.trim().toLowerCase(), filtro = $("filtro").value;
  const atual = d.atual && d.atual.paciente;
  const corpo = $("tabela").querySelector("tbody");
  const outros = d.todos.length - d.itens.length;
  $("todos-texto").textContent = `Mostrar também os convênios que o sistema ainda não faz (${outros})`;
  const base = $("todos").checked ? d.todos : d.itens;
  opcoes("f-especialidade", base.map((i) => i.especialidade), "Todas as especialidades");
  opcoes("f-profissional", base.filter((i) => !$("f-especialidade").value || i.especialidade === $("f-especialidade").value).map((i) => i.profissional), "Todos os profissionais");
  const esp = $("f-especialidade").value, prof = $("f-profissional").value;
  const linhas = base.filter((i) => {
    if (esp && i.especialidade !== esp) return false;
    if (prof && i.profissional !== prof) return false;
    if (busca && !`${i.paciente} ${i.convenio} ${i.tipo}`.toLowerCase().includes(busca)) return false;
    if (filtro === "removido") return i.removido;
    if (filtro === "problema") return ["ruim", "atencao"].includes(classe(i.situacao));
    if (filtro === "Autorizada") return i.situacao.startsWith("Autorizada");
    return !filtro || i.situacao === filtro;
  });
  const livre = d.estado === "parada" && !d.ocupado;
  corpo.innerHTML = linhas.map((i) => {
    const podeTirar = livre && i.etapa === "na_lista";
    if (!i.automatizado) {
      return `<tr data-chave="${esc(i.chave)}" class="manual"><td>${esc(i.horario)}</td><td><b>${esc(i.paciente)}</b></td><td>${esc(i.tipo)}</td>
        <td>${esc(i.convenio)}</td><td>—</td><td><span class="etiqueta">Com a equipe</span><span class="msg">Convênio ainda não automatizado: a equipe autoriza como sempre.</span></td><td></td><td></td></tr>`;
    }
    return `<tr data-chave="${esc(i.chave)}" class="${i.removido ? "removido" : ""} ${i.etapa === "processando" ? "atual" : ""}">
      <td>${esc(i.horario)}</td>
      <td><b>${esc(i.paciente)}</b><span class="msg">${esc(i.profissional)}</span></td>
      <td>${esc(i.tipo)}</td>
      <td>${esc(i.convenio)}</td>
      <td>${oQueFaz(i)}</td>
      <td><span class="etiqueta ${classe(i.situacao)}">${esc(i.removido ? "Tirado da lista" : i.situacao)}</span>${i.mensagem ? `<span class="msg">${esc(i.mensagem)}</span>` : ""}</td>
      <td>${esc(i.guia)}</td>
      <td><div class="acoes-linha">
        <button class="botao pequeno" data-acao="ver">Ver</button>
        ${podeTirar ? `<button class="botao pequeno" data-acao="${i.removido ? "devolver" : "remover"}">${i.removido ? "Devolver" : "Tirar"}</button>` : ""}
        ${livre && i.situacao === "Guia vencida" ? `<button class="botao pequeno" data-acao="nova-guia" title="A equipe confirma que precisa de guia nova">Pedir guia nova</button>` : ""}
      </div></td></tr>`;
  }).join("");
  $("vazio").hidden = base.length > 0;
  $("vazio").textContent = base.length ? "" : d.todos.length ? "Nenhum atendimento de convênio que o sistema já faz neste dia."
    : "Nenhuma lista carregada para este dia. Escolha o dia e clique em Carregar lista.";
}

// Preenche um filtro com os valores da lista do dia, mantendo o que a pessoa escolheu.
function opcoes(id, valores, todos) {
  const sel = $(id), atual = sel.value;
  const lista = [...new Set(valores.filter(Boolean))].sort((a, b) => a.localeCompare(b, "pt-BR"));
  const chave = lista.join("|");
  if (sel.dataset.chave === chave) return;
  sel.dataset.chave = chave;
  sel.innerHTML = `<option value="">${todos}</option>` + lista.map((v) => `<option value="${esc(v)}">${esc(v)}</option>`).join("");
  sel.value = lista.includes(atual) ? atual : "";
}

function tom(texto) {
  if (/GUIA AUTORIZADA|Salvo e assinado|Execução concluída|PDF no Drive/.test(texto)) return "bom";
  if (/PRECISA DE ALGUÉM|NEGADA|erro|não abriu|Não consegui/i.test(texto)) return "erro";
  if (/ATENÇÃO|Não pedi|Pausa|Parada|EM ANÁLISE/.test(texto)) return "alerta";
  return "";
}

function desenharRegistro(log) {
  if (!log.length) return;
  const lista = $("registro");
  const fundo = lista.scrollTop + lista.clientHeight >= lista.scrollHeight - 30;
  for (const l of log) {
    const li = document.createElement("li");
    li.className = l.nivel === "erro" ? "erro" : tom(l.texto);
    li.innerHTML = `<time>${hora(l.momento)}</time>${esc(l.texto)}`;
    lista.appendChild(li);
    estado.ultimo = Math.max(estado.ultimo, l.id);
  }
  while (lista.children.length > 400) lista.removeChild(lista.firstChild);
  if (fundo) lista.scrollTop = lista.scrollHeight;
}

function desenharProblemas(problemas) {
  $("sem-problemas").hidden = problemas.length > 0;
  $("lista-problemas").innerHTML = problemas.map((p) => `
    <li class="${p.resolvido_em ? "resolvido" : ""}">
      <div><b>${esc(p.horario || "")} ${esc(p.paciente || p.chave)}</b> · ${esc(p.tipo || "")} · ${esc(p.convenio || "")}
        <small>${esc(p.mensagem)}</small>
        <small>Aberto em ${dataHora(p.criado_em)}${p.resolvido_em ? ` · Resolvido por ${esc(p.resolvido_por)} em ${dataHora(p.resolvido_em)}${p.nota ? `: ${esc(p.nota)}` : ""}` : ""}</small>
      </div>
      ${p.resolvido_em ? "" : `<button class="botao pequeno" data-problema="${p.id}">Marcar como resolvido</button>`}
    </li>`).join("");
}

function desenharGuias(contagem) {
  const nomes = { AUTHORIZED: "Autorizadas", COMPLETED: "Concluídas", IN_ANALYSIS: "Em análise", DENIED: "Negadas", AWAITING_HUMAN_2FA: "Precisam de alguém",
    BLOCKED_MISSING_DOCS: "Bloqueadas por documento", PENDING: "Na fila", FAILED: "Falharam", PORTAL_UNSTABLE_DEFERRED: "Portal pausado" };
  const itens = Object.entries(contagem);
  $("guias-sistema").innerHTML = itens.length ? itens.map(([k, v]) => `<span class="etiqueta">${esc(nomes[k] || k)}: ${v}</span>`).join("") : '<p class="vazio">Nenhuma guia deste dia no sistema.</p>';
}

async function desenharHistorico() {
  let h;
  try { h = await api("historico"); } catch { return; }
  const nomes = { concluida: "Concluída", parada: "Parada", erro: "Erro", rodando: "Rodando", pausada: "Pausada", interrompida: "Interrompida" };
  $("sem-historico").hidden = h.execucoes.length > 0;
  $("tabela-historico").querySelector("tbody").innerHTML = h.execucoes.map((e) => `<tr>
    <td>${e.id}</td><td>${esc(e.dia.split("-").reverse().join("/"))}</td><td>${esc(e.iniciado_por)}</td>
    <td>${dataHora(e.iniciado_em)}</td><td>${dataHora(e.terminado_em)}</td><td>${esc(nomes[e.estado] || e.estado)}</td>
    <td>${e.resumo.autorizadas ?? "—"}</td><td>${e.resumo.problemas ?? "—"}</td></tr>`).join("");
}

// ------------------------------------------------------------------ ações

function mudarDia(dia) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(dia || "")) return;
  estado.dia = dia; $("dia").value = dia; estado.ultimo = 0; $("registro").innerHTML = "";
  estado.mes = null; desenharCalendario(); atualizar();
}
$("dia").addEventListener("change", () => mudarDia($("dia").value));
$("busca").addEventListener("input", () => estado.dados && desenharLista(estado.dados));
$("filtro").addEventListener("change", () => estado.dados && desenharLista(estado.dados));
$("todos").addEventListener("change", () => estado.dados && desenharLista(estado.dados));
$("f-especialidade").addEventListener("change", () => { $("f-profissional").value = ""; estado.dados && desenharLista(estado.dados); });
$("f-profissional").addEventListener("change", () => estado.dados && desenharLista(estado.dados));

// Carregar já confere em seguida (só lendo): assim quem já tem guia aparece como autorizado na hora.
$("carregar").addEventListener("click", (e) => acao(e.target, async () => {
  const r = await api("lista/carregar", { dia: estado.dia });
  await atualizar();
  try { r.conferidos = (await api("lista/conferir", { dia: estado.dia })).conferidos; } catch (err) { r.erroConferir = err.message; }
  return r;
}, (r) => `Lista carregada: ${r.automatizados} atendimento(s) de convênios que o sistema faz` + (r.atendimentos > r.automatizados ? ` (e ${r.atendimentos - r.automatizados} de outros convênios, que ficam com a equipe).` : ".")
  + (r.erroConferir ? ` Não consegui conferir agora (${r.erroConferir}); clique em Conferir sem gravar.` : " Já conferida no iGUT, sem gravar nada.")));
$("conferir").addEventListener("click", (e) => acao(e.target, () => api("lista/conferir", { dia: estado.dia }), (r) => `Conferido sem gravar: ${r.conferidos} atendimento(s). Veja a previsão em cada linha.`));
$("aprovar").addEventListener("click", (e) => {
  const jaAprovados = new Set(estado.dados.aprovacao ? estado.dados.aprovacao.chaves : []);
  const n = estado.dados.itens.filter((i) => i.decisao === "PREPARAR" && !i.removido && i.etapa === "na_lista" && i.precisa_pedido === 1 && !jaAprovados.has(i.chave)).length;
  if (!confirm(`Aprovar ${n} pedido(s) médico(s) novo(s)? O programa vai salvar cada um no iGUT com a sua assinatura digital e finalizar.`)) return;
  acao(e.target, () => api("lista/aprovar", { dia: estado.dia }), (r) => `${r.aprovados} pedido(s) aprovados.`);
});
$("iniciar").addEventListener("click", (e) => {
  if (!confirm("Iniciar a automação para a lista deste dia? Ela faz os pedidos aprovados e pede as guias aos convênios, uma paciente por vez.")) return;
  acao(e.target, () => api("execucao/iniciar", { dia: estado.dia }), "Automação iniciada.");
});
$("pausar").addEventListener("click", (e) => acao(e.target, () => api("execucao/pausar", {}), "Pausa pedida: termina a paciente atual e espera."));
$("retomar").addEventListener("click", (e) => acao(e.target, () => api("execucao/retomar", { dia: estado.dia }), "Retomado: continua de onde parou."));
$("parar").addEventListener("click", (e) => {
  if (!confirm("Parar a automação? Ela termina a paciente atual e para. Nada fica pela metade.")) return;
  acao(e.target, () => api("execucao/parar", {}), "Parada pedida.");
});

$("tabela").addEventListener("click", (ev) => {
  const botao = ev.target.closest("button[data-acao]");
  if (!botao) return;
  const chave = botao.closest("tr").dataset.chave;
  const item = estado.dados.itens.find((i) => i.chave === chave);
  if (botao.dataset.acao === "ver") return detalhe(item);
  if (botao.dataset.acao === "nova-guia" && !confirm("Confirma que este atendimento precisa de uma guia nova? A antiga venceu.")) return;
  acao(botao, () => api(`lista/${botao.dataset.acao}`, { dia: estado.dia, chave }), {
    remover: "Tirado da lista: não será feito.", devolver: "Devolvido para a lista.", "nova-guia": "Marcado: na próxima execução, pede guia nova.",
  }[botao.dataset.acao]);
});

async function detalhe(item) {
  $("d-titulo").textContent = `${item.horario} ${item.paciente}`;
  const campos = [["Atendimento", `${item.tipo} (nº ${item.atendimento})`], ["Convênio", item.convenio], ["Profissional", item.profissional],
    ["O que faz", item.decisao === "PREPARAR" ? `Pedido médico: ${item.resumo}` : item.decisao === "PULAR" ? "Só a guia" : "Uma pessoa confere"],
    ["Situação", item.removido ? `Tirado da lista por ${item.removido_por}` : item.situacao], ["Mensagem", item.mensagem || "—"], ["Guia", item.guia || "—"]];
  $("d-dados").innerHTML = campos.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  $("d-registro").innerHTML = "<li>Carregando…</li>";
  $("detalhe").showModal();
  try {
    const r = await api(`registro?dia=${estado.dia}&chave=${encodeURIComponent(item.chave)}`);
    $("d-registro").innerHTML = r.log.length ? r.log.map((l) => `<li class="${l.nivel === "erro" ? "erro" : tom(l.texto)}"><time>${hora(l.momento)}</time>${esc(l.texto)}</li>`).join("") : "<li>Ainda não foi processado.</li>";
  } catch (e) { $("d-registro").innerHTML = `<li class="erro">${esc(e.message)}</li>`; }
}

$("lista-problemas").addEventListener("click", (ev) => {
  const botao = ev.target.closest("button[data-problema]");
  if (!botao) return;
  const p = estado.dados.problemas.find((x) => String(x.id) === botao.dataset.problema);
  $("r-texto").textContent = `${p.paciente || p.chave}: ${p.mensagem}`;
  $("r-nota").value = "";
  $("resolver").dataset.id = p.id;
  $("resolver").showModal();
});
$("form-resolver").addEventListener("submit", (ev) => {
  const ok = ev.submitter && ev.submitter.value === "ok";
  if (!ok) return;
  const id = $("resolver").dataset.id;
  acao(ev.submitter, () => api(`problemas/${id}/resolver`, { nota: $("r-nota").value }), "Problema marcado como resolvido.");
});

document.querySelectorAll(".aba").forEach((aba) => aba.addEventListener("click", () => {
  document.querySelectorAll(".aba").forEach((a) => a.classList.toggle("ativa", a === aba));
  estado.aba = aba.dataset.aba;
  for (const nome of ["lista", "problemas", "historico", "guias"]) $(`aba-${nome}`).hidden = nome !== estado.aba;
  if (estado.aba === "historico") desenharHistorico();
}));

async function verIgut() {
  const b = $("ver-igut");
  b.textContent = "iGUT: …";
  try {
    const r = await api("igut");
    estado.igut = r;
    b.textContent = r.logado ? "iGUT: pronto" : r.aberto ? "iGUT: entrar" : "iGUT: fechado";
    b.className = `selo selo-igut ${r.logado ? "ok" : "ruim"}`;
    b.title = r.mensagem;
    return r;
  } catch (e) { b.textContent = "iGUT: ?"; b.title = e.message; }
}
$("ver-igut").addEventListener("click", async () => {
  const r = await verIgut();
  if (r && !r.aberto && confirm("O Chrome do iGUT está fechado. Abrir agora? Depois entre com o login do médico.")) {
    await api("igut/abrir", {}).catch((e) => aviso(e.message, true));
    setTimeout(verIgut, 3000);
  } else if (r && !r.logado) {
    aviso("Entre no iGUT com o login do médico, na janela do Chrome que o programa abriu, e clique de novo em iGUT.");
  }
});

// ------------------------------------------------------------------ calendário e gráficos

const doisDig = (n) => String(n).padStart(2, "0");
const isoDia = (d) => `${d.getFullYear()}-${doisDig(d.getMonth() + 1)}-${doisDig(d.getDate())}`;
const maiuscula = (t) => t.charAt(0).toUpperCase() + t.slice(1);
const deIso = (s) => { const [a, m, d] = s.split("-").map(Number); return new Date(a, m - 1, d); };

async function desenharCalendario() {
  if (!estado.dia) return;
  if (!estado.mes) { const d = deIso(estado.dia); estado.mes = new Date(d.getFullYear(), d.getMonth(), 1); }
  const primeiro = estado.mes, inicio = new Date(primeiro.getFullYear(), primeiro.getMonth(), 1 - primeiro.getDay());
  const fim = new Date(inicio.getFullYear(), inicio.getMonth(), inicio.getDate() + 41);
  $("cal-mes").textContent = maiuscula(primeiro.toLocaleDateString("pt-BR", { month: "long" })) + " " + primeiro.getFullYear();
  let pontos = {};
  try { pontos = (await api(`dias?de=${isoDia(inicio)}&ate=${isoDia(fim)}`)).dias || {}; } catch { /* sem pontos */ }
  if (primeiro !== estado.mes) return;  // a pessoa já mudou de mês
  const hoje = isoDia(new Date());
  let html = ["D", "S", "T", "Q", "Q", "S", "S"].map((s) => `<span class="sem">${s}</span>`).join("");
  for (let n = 0; n < 42; n++) {
    const d = new Date(inicio.getFullYear(), inicio.getMonth(), inicio.getDate() + n), dia = isoDia(d), p = pontos[dia];
    const classes = [d.getMonth() !== primeiro.getMonth() && "fora", dia === hoje && "hoje", dia === estado.dia && "escolhido"].filter(Boolean).join(" ");
    const titulo = p ? `${p.total} atendimento(s) na lista, ${p.feitos} feito(s)` : "Sem lista carregada";
    html += `<button type="button" data-dia="${dia}" class="${classes}" title="${titulo}">${d.getDate()}${p ? `<span class="ponto ${p.feitos >= p.total ? "cheio" : ""}"></span>` : ""}</button>`;
  }
  $("calendario").innerHTML = html;
}
$("calendario").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-dia]"); if (b) mudarDia(b.dataset.dia); });
$("cal-ant").addEventListener("click", () => { estado.mes = new Date(estado.mes.getFullYear(), estado.mes.getMonth() - 1, 1); desenharCalendario(); });
$("cal-prox").addEventListener("click", () => { estado.mes = new Date(estado.mes.getFullYear(), estado.mes.getMonth() + 1, 1); desenharCalendario(); });

// Rosca em vidro: cada fatia com degradê e ponta arredondada, número grande no centro e legenda com a porcentagem.
// Cores conferidas para daltonismo (verde, azul, vermelho); laranja e cinza vêm sempre com o nome e o número ao lado.
const CORES = {
  autorizadas: ["#4f8f00", "#b8f000"], em_analise: ["#2f6fd6", "#86b6ff"], negadas: ["#d23a2a", "#ff9384"],
  alguem: ["#e08a00", "#ffc75a"], pendentes: ["#aab6af", "#e4eae6"],
};

function desenharRoscaEm(alvo, fatias, centro, sub, rotulo) {
  const total = fatias.reduce((t, f) => t + f[1], 0), ativas = fatias.filter((f) => f[1]).length;
  const r = 50, sw = 15, volta = 2 * Math.PI * r;
  let defs = "", arcos = "", feito = 0;
  fatias.forEach(([nome, v, [cor, clara]], n) => {
    if (!v) return;
    const tam = (v / total) * volta, folga = ativas > 1 ? sw + 4 : 0;
    defs += `<linearGradient id="${alvo}-g${n}" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${clara}"/><stop offset="1" stop-color="${cor}"/></linearGradient>`;
    arcos += `<circle class="fatia" cx="70" cy="70" r="${r}" fill="none" stroke="url(#${alvo}-g${n})" stroke-width="${sw}" stroke-linecap="round"
      stroke-dasharray="${Math.max(0.01, tam - folga).toFixed(2)} ${volta.toFixed(2)}" stroke-dashoffset="${(-(feito + folga / 2)).toFixed(2)}" transform="rotate(-90 70 70)"><title>${nome}: ${v}</title></circle>`;
    feito += tam;
  });
  defs += `<radialGradient id="${alvo}-c" cx=".35" cy=".3" r=".8"><stop offset="0" stop-color="#fff"/><stop offset="1" stop-color="#fff" stop-opacity=".45"/></radialGradient>`;
  $(alvo).innerHTML = `<div class="rosca-desenho"><svg viewBox="0 0 140 140" role="img" aria-label="${rotulo}: ${fatias.map(([n, v]) => `${n} ${v}`).join(", ")}">
      <defs>${defs}</defs>
      <circle cx="70" cy="70" r="${r}" fill="none" class="trilho" stroke-width="${sw + 6}"/>${arcos}
      <circle cx="70" cy="70" r="${r - sw / 2 - 6}" fill="url(#${alvo}-c)" class="miolo"/>
      <text x="70" y="72" text-anchor="middle" class="centro">${centro}</text>
      <text x="70" y="88" text-anchor="middle" class="centro-sub">${sub}</text></svg></div>
    <ul class="legenda">${fatias.map(([n, v, [cor, clara]]) => `<li class="${v ? "" : "zero"}"><i style="background:linear-gradient(135deg, ${clara}, ${cor})"></i><span>${n}</span>
      <b>${v}</b><small>${total ? Math.round((v / total) * 100) : 0}%</small></li>`).join("")}</ul>`;
}

function desenharRosca(i) {
  const outras = Math.max(0, i.total - i.autorizadas - i.em_analise - i.negadas - i.pendentes);
  const fatias = [["Autorizadas", i.autorizadas, CORES.autorizadas], ["Em análise", i.em_analise, CORES.em_analise], ["Negadas", i.negadas, CORES.negadas],
    ["Precisam de alguém", outras, CORES.alguem], ["Pendentes", i.pendentes, CORES.pendentes]];
  const pct = i.total ? `${Math.round((i.autorizadas / i.total) * 100)}%` : "—";
  desenharRoscaEm("rosca", fatias, pct, i.total ? "autorizadas" : "sem lista", "Situação da lista");
}

function desenharRoscaGuias(conta) {
  const soma = (...k) => k.reduce((t, s) => t + (conta[s] || 0), 0);
  const conhecidos = ["AUTHORIZED", "COMPLETED", "IN_ANALYSIS", "DENIED", "AWAITING_HUMAN_2FA", "BLOCKED_MISSING_DOCS", "FAILED", "PORTAL_UNSTABLE_DEFERRED"];
  const fila = Object.entries(conta).filter(([k]) => !conhecidos.includes(k)).reduce((t, [, v]) => t + v, 0);
  const fatias = [["Autorizadas", soma("AUTHORIZED", "COMPLETED"), CORES.autorizadas], ["Em análise", soma("IN_ANALYSIS"), CORES.em_analise],
    ["Negadas", soma("DENIED"), CORES.negadas], ["Precisam de alguém", soma("AWAITING_HUMAN_2FA", "BLOCKED_MISSING_DOCS", "FAILED", "PORTAL_UNSTABLE_DEFERRED"), CORES.alguem],
    ["Na fila", fila, CORES.pendentes]];
  const total = fatias.reduce((t, f) => t + f[1], 0);
  desenharRoscaEm("rosca-guias", fatias, total || "—", total ? "guias no dia" : "nenhuma guia", "Guias da automação neste dia");
}

$("sobre-abrir").addEventListener("click", () => $("sobre").showModal());

// Luz que acompanha o mouse nos cartões de vidro (só no cartão sob o mouse, uma vez por quadro).
let luzPendente = null;
document.addEventListener("pointermove", (ev) => {
  if (document.body.classList.contains("leve")) return;
  if (luzPendente) { luzPendente = ev; return; }
  luzPendente = ev;
  requestAnimationFrame(() => {
    const e = luzPendente; luzPendente = null;
    const cartao = e.target.closest && e.target.closest(".vidro");
    if (!cartao) return;
    const r = cartao.getBoundingClientRect();
    cartao.style.setProperty("--mx", `${e.clientX - r.left}px`);
    cartao.style.setProperty("--my", `${e.clientY - r.top}px`);
  });
}, { passive: true });
document.addEventListener("pointerout", (ev) => {
  const c = ev.target.closest && ev.target.closest(".vidro");
  if (c && !c.contains(ev.relatedTarget)) { c.style.removeProperty("--mx"); c.style.removeProperty("--my"); }
});

// ------------------------------------------------------------------ partículas (seta da Vossi)
// Leve de propósito: no máximo ~30 quadros por segundo, poucas partículas em computador fraco,
// para quando a aba fica escondida e fica parada para quem pediu menos movimento no Windows.

const Particulas = (() => {
  const fraco = (navigator.hardwareConcurrency || 4) <= 2 || (navigator.deviceMemory || 4) <= 2;
  if (fraco) document.body.classList.add("leve");
  const parado = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const N = fraco ? 70 : 150, PASSO = fraco ? 50 : 33;
  const aleatorio = (a, b) => a + Math.random() * (b - a);

  function seta() {
    const c = document.createElement("canvas"), g = c.getContext("2d");
    c.width = c.height = 120;
    const p = new Path2D("M57 32 Q54 30 56 34 Q66 47 66 60 Q66 73 56 86 Q54 90 57 88 L93 62 Q96 60 93 58 Z");
    const pts = [];
    for (let y = 28; y <= 92; y += 1.3) for (let x = 52; x <= 98; x += 1.3) if (g.isPointInPath(p, x, y)) pts.push([(x - 75) / 30, (y - 60) / 30]);
    return Array.from({ length: N }, () => pts[Math.floor(Math.random() * pts.length)]);
  }
  const formas = [
    seta(),
    Array.from({ length: N }, () => { const a = aleatorio(0, 7), r = Math.sqrt(Math.random()) * 1.25; return [Math.cos(a) * r, Math.sin(a) * r]; }),
    Array.from({ length: N }, (_, n) => { const a = (n / N) * Math.PI * 2, r = 0.95 + aleatorio(-0.05, 0.05); return [Math.cos(a) * r, Math.sin(a) * r]; }),
  ];
  const ordem = [0, 1, 0, 2];
  const pontos = Array.from({ length: N }, (_, n) => ({
    x: formas[0][n][0], y: formas[0][n][1], de: formas[0][n], semente: aleatorio(0, 6.28), atraso: aleatorio(0, 0.35),
    tam: Math.random() < 0.15 ? 3.2 : aleatorio(1.4, 2.4), cor: `rgba(212,255,0,${aleatorio(0.45, 1).toFixed(2)})`,
  }));
  const telas = [...document.querySelectorAll("canvas.particulas")];
  let fase = 0, inicioFase = performance.now(), ultimo = 0;
  const DURA = 1600, FICA = 3200;

  function ajustar(c) {
    const r = c.getBoundingClientRect(), dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    const w = Math.round(r.width * dpr), h = Math.round(r.height * dpr);
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
    return dpr;
  }

  function quadro(agora) {
    requestAnimationFrame(quadro);
    if (agora - ultimo < PASSO) return;
    ultimo = agora;
    const visiveis = telas.filter((c) => c.offsetParent !== null);
    if (!visiveis.length) return;
    if (!parado && agora - inicioFase > DURA + FICA) {
      for (const p of pontos) p.de = [p.x, p.y];
      fase = (fase + 1) % ordem.length; inicioFase = agora;
    }
    const alvo = formas[ordem[fase]], t = (agora - inicioFase) / DURA;
    pontos.forEach((p, n) => {
      const k = parado ? 1 : Math.min(1, Math.max(0, (t - p.atraso) / (1 - 0.35)));
      const e = k < 0.5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2;
      const balanco = parado ? 0 : 0.018;
      p.x = p.de[0] + (alvo[n][0] - p.de[0]) * e + Math.sin(agora / 900 + p.semente) * balanco;
      p.y = p.de[1] + (alvo[n][1] - p.de[1]) * e + Math.cos(agora / 1100 + p.semente) * balanco;
    });
    for (const c of visiveis) {
      const dpr = ajustar(c), g = c.getContext("2d"), esc = Math.min(c.width, c.height) * 0.4, cx = c.width / 2, cy = c.height / 2;
      g.clearRect(0, 0, c.width, c.height);
      for (const p of pontos) { g.fillStyle = p.cor; const s = p.tam * dpr; g.fillRect(cx + p.x * esc - s / 2, cy + p.y * esc - s / 2, s, s); }
    }
  }
  if (telas.length) requestAnimationFrame(quadro);
  return { telas };
})();

// Começo: já entrou antes? (o cookie dura 12 horas)
api("eu").then((eu) => { estado.eu = eu; abrir(); }).catch(() => mostrarEntrada());
