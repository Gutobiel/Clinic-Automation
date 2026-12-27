"use strict";
// Painel de guias: tudo o que aparece vem do servidor (/painel/api); nada é inventado na tela.

const $ = (id) => document.getElementById(id);
const estado = { eu: null, dia: "", ultimo: 0, dados: null, aba: "lista", timer: null };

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
  estado.dados = d;
  desenharEstado(d);
  desenharIndicadores(d.indicadores);
  desenharLista(d);
  desenharProblemas(d.problemas);
  desenharRegistro(d.log);
  desenharGuias(d.guias_no_sistema || {});
  if (estado.aba === "historico") desenharHistorico();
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
  const aprovaveis = d.itens.filter((i) => i.decisao === "PREPARAR" && !i.removido && i.etapa === "na_lista");
  const jaAprovados = new Set(d.aprovacao ? d.aprovacao.chaves : []);
  const faltam = aprovaveis.filter((i) => !jaAprovados.has(i.chave));
  $("aprovar").disabled = !livre || faltam.length === 0;
  $("aprovar").textContent = faltam.length ? `Aprovar ${aprovaveis.length} pedido(s)` : (jaAprovados.size ? "Pedidos aprovados" : "Aprovar pedidos");
  $("aprovacao").textContent = d.aprovacao ? `Aprovado por ${d.aprovacao.por} em ${dataHora(d.aprovacao.em)} (${d.aprovacao.chaves.length} pedido(s))` : (aprovaveis.length ? "Pedidos médicos aguardando a aprovação do médico" : "");
  const a = d.atual || {};
  $("agora").textContent = d.estado === "parada" ? (d.ocupado ? (d.ocupado === "carregando" ? "Lendo a agenda no iGUT…" : "Conferindo, sem gravar…") : "Parada.")
    : a.paciente ? `${NOMES_ESTADO[d.estado]}: ${a.horario} ${a.paciente} — ${a.tipo}` : NOMES_ESTADO[d.estado];
}

function desenharIndicadores(i) {
  $("i-total").textContent = i.total; $("i-autorizadas").textContent = i.autorizadas;
  $("i-analise").textContent = i.em_analise; $("i-negadas").textContent = i.negadas;
  $("i-pendentes").textContent = i.pendentes; $("i-problemas").textContent = i.problemas;
  $("barra").style.width = `${i.progresso}%`;
  $("i-progresso").textContent = `${i.feitos} de ${i.total} feitos (${i.progresso}%)` + (i.ja_tinham_guia ? ` · ${i.ja_tinham_guia} já tinham guia` : "");
  $("n-problemas").textContent = i.problemas;
}

function classe(situacao) {
  if (["Autorizada", "Já tinha guia"].includes(situacao)) return "ok";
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
  const linhas = d.itens.filter((i) => {
    if (busca && !`${i.paciente} ${i.convenio} ${i.tipo}`.toLowerCase().includes(busca)) return false;
    if (filtro === "removido") return i.removido;
    if (filtro === "problema") return ["ruim", "atencao"].includes(classe(i.situacao));
    return !filtro || i.situacao === filtro;
  });
  const livre = d.estado === "parada" && !d.ocupado;
  corpo.innerHTML = linhas.map((i) => {
    const podeTirar = livre && i.etapa === "na_lista";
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
  $("vazio").hidden = d.itens.length > 0;
  $("vazio").textContent = d.itens.length ? "" : (atual ? "" : "Nenhuma lista carregada para este dia. Escolha o dia e clique em Carregar lista.");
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

$("dia").addEventListener("change", () => { estado.dia = $("dia").value; estado.ultimo = 0; $("registro").innerHTML = ""; atualizar(); });
$("busca").addEventListener("input", () => estado.dados && desenharLista(estado.dados));
$("filtro").addEventListener("change", () => estado.dados && desenharLista(estado.dados));

$("carregar").addEventListener("click", (e) => acao(e.target, () => api("lista/carregar", { dia: estado.dia }), (r) => `Lista carregada: ${r.atendimentos} atendimento(s).`));
$("conferir").addEventListener("click", (e) => acao(e.target, () => api("lista/conferir", { dia: estado.dia }), (r) => `Conferido sem gravar: ${r.conferidos} atendimento(s). Veja a previsão em cada linha.`));
$("aprovar").addEventListener("click", (e) => {
  const n = estado.dados.itens.filter((i) => i.decisao === "PREPARAR" && !i.removido && i.etapa === "na_lista").length;
  if (!confirm(`Aprovar ${n} pedido(s) médico(s)? O programa vai salvar cada um no iGUT com a sua assinatura digital e finalizar.`)) return;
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

// Começo: já entrou antes? (o cookie dura 12 horas)
api("eu").then((eu) => { estado.eu = eu; abrir(); }).catch(() => mostrarEntrada());
