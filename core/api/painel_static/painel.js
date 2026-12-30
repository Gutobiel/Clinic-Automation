"use strict";
// Painel de guias: tudo o que aparece vem do servidor (/painel/api); nada é inventado na tela.

const $ = (id) => document.getElementById(id);
const estado = { eu: null, dia: "", dias: [], sel: { ini: "", fim: "", aberta: false }, ultimo: 0, dados: null, aba: "lista", timer: null, igut: null, mes: null, voltas: 0 };
const MAX_DIAS = 31;  // o mesmo limite do servidor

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

// Botão: gira enquanto trabalha, pisca verde quando dá certo e treme quando dá erro.
function marcar(botao, classe, ms) {
  botao.classList.add(classe);
  setTimeout(() => botao.classList.remove(classe), ms);
}

async function acao(botao, fazer, sucesso) {
  botao.disabled = true;
  botao.classList.add("girando");
  try {
    const r = await fazer();
    if (sucesso) aviso(typeof sucesso === "function" ? sucesso(r) : sucesso);
    marcar(botao, "deu-certo", 1200);
  } catch (e) {
    aviso(e.message, true);
    marcar(botao, "tremer", 600);
  } finally {
    botao.classList.remove("girando");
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
  $("aprovar").hidden = $("aprovar-geral").hidden = estado.eu.perfil !== "medico";
  $("modo-demo").hidden = estado.eu.modo !== "SHADOW";  // computador de demonstração: não faz pedidos nem envia guias
  if (!estado.dia) escolher(amanha(), amanha(), false);  // amanhã já vem escolhido; o primeiro clique começa outra escolha
  $("hoje").textContent = maiuscula(new Date().toLocaleDateString("pt-BR", { weekday: "long", day: "numeric", month: "long" }));
  estado.mes = null; desenharCalendario();
  estado.ultimo = 0; $("registro").innerHTML = "";
  clearInterval(estado.timer);
  estado.timer = setInterval(atualizar, 2000);
  atualizar();
  verIgut();
  carregarPerguntas();
  clearInterval(estado.timerPerguntas);
  estado.timerPerguntas = setInterval(carregarPerguntas, 60000);
  lerAgenda();
  clearInterval(estado.timerAgenda);
  estado.timerAgenda = setInterval(() => lerAgenda(), 10 * 60 * 1000);  // o servidor também guarda por 10 min
}

// ------------------------------------------------------------------ atualização

async function atualizar() {
  if ($("app").hidden) return;
  let d;
  const pedidos = estado.dias.join(",");
  try { d = await api(`situacao?dias=${pedidos}&desde=${estado.ultimo}`); } catch { return; }
  if (pedidos !== estado.dias.join(",")) return;  // a pessoa mudou os dias enquanto chegava a resposta
  // O painel trabalha só com os convênios que o sistema já faz; os outros só aparecem se a pessoa pedir.
  d.todos = d.itens;
  d.itens = d.todos.filter((i) => i.automatizado);
  estado.dados = d;
  desenharEstado(d);
  desenharIndicadores(d.indicadores);
  desenharTempo(d);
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
  const varios = estado.dias.length > 1;
  $("carregar").textContent = d.ocupado === "carregando" ? "Carregando…" : varios ? `Carregar ${estado.dias.length} dias` : "Carregar lista";
  $("conferir").disabled = !livre || !tem;
  $("conferir").textContent = d.ocupado === "conferindo" ? "Conferindo…" : "Conferir sem gravar";
  $("iniciar").disabled = !livre || !tem || pend === 0;
  $("pausar").disabled = d.estado !== "rodando";
  // Retomar: depois de uma pausa, ou quando o próprio sistema já começou a lista e parou no meio
  // (o que a equipe autorizou antes não conta como começado).
  const comecou = d.itens.some((i) => !i.removido && ["concluido", "interrompido"].includes(i.etapa));
  $("retomar").disabled = !(["pausada", "pausando"].includes(d.estado) || (livre && pend > 0 && comecou));
  $("parar").disabled = !["rodando", "pausada", "pausando"].includes(d.estado);
  // A aprovação cobre TODOS os pedidos da tela: os novos e os que devem usar um pedido já assinado (se ele não servir, é
  // preciso um novo). Quem conta o que está aprovado e o que falta, com o motivo, é o servidor.
  const pedidos = d.itens.filter((i) => i.decisao === "PREPARAR" && !i.removido && i.etapa === "na_lista");
  const semConferir = pedidos.filter((i) => i.precisa_pedido === -1).length;
  const cob = d.cobertura || { aprovados: 0, total: 0, faltam: [], fora: [] };
  const faltam = cob.faltam.length;
  $("aprovar").disabled = !livre || semConferir > 0 || faltam === 0;
  $("aprovar").textContent = semConferir ? "Confira antes de aprovar" : faltam ? `Aprovar ${faltam} pedido(s)` : (cob.total ? "Pedidos aprovados" : "Nenhum pedido para aprovar");
  const geral = d.aprovacao_geral;  // o médico aprovou de uma vez os pedidos dos próximos 30 dias
  $("aprovar-geral").textContent = geral ? "Encerrar aprovação geral" : "Aprovar tudo por 30 dias";
  $("aprovacao").textContent = geral ? `Todos os pedidos aprovados até ${curta(geral.ate)} · ${geral.por}, ${dataHora(geral.em)}`
    : semConferir || !cob.total ? "" : `${cob.aprovados} de ${cob.total} pedidos aprovados`
    + (d.aprovacao ? ` · ${d.aprovacao.por}, ${dataHora(d.aprovacao.em)}` : "");
  desenharCobertura(semConferir ? null : cob);
  desenharPassos(d, { semConferir, faltam, livre });
  desenharCarregando(d);
  explicarBotoes(d, { tem, livre, pend, semConferir, faltam, total: cob.total });
  const a = d.atual || {};
  $("agora").textContent = d.aviso_igut ? `Esperando o iGUT. ${d.aviso_igut} Quando ele voltar, continuo sozinho.`
    : d.estado === "parada" ? (d.ocupado ? (d.ocupado === "carregando" ? "Lendo a agenda no iGUT…" : "Conferindo, sem gravar…") : "Parada.")
    : a.paciente ? `${NOMES_ESTADO[d.estado]}: ${a.horario} ${a.paciente} — ${a.tipo}` : NOMES_ESTADO[d.estado];
}

// Quantos pedidos estão aprovados e, dos que não estão, quais são e por quê (e os que não entram na aprovação).
function desenharCobertura(cob) {
  const caixa = $("cobertura");
  caixa.hidden = !cob || !cob.total;
  if (caixa.hidden) return;
  const linha = (f) => `<li>${esc(curta(f.dia))} ${esc(f.horario)} <b>${esc(f.paciente)}</b>: ${esc(f.motivo)}</li>`;
  $("cobertura-titulo").textContent = `${cob.aprovados} de ${cob.total} pedidos aprovados` + (cob.faltam.length ? `. Faltam ${cob.faltam.length}: veja quais e por quê` : "")
    + (cob.fora.length ? ` · ${cob.fora.length} atendimento(s) fora da aprovação` : "");
  caixa.classList.toggle("ok", !cob.faltam.length);
  const html = (cob.faltam.length ? `<li class="titulo">Faltam aprovar</li>${cob.faltam.map(linha).join("")}` : "")
    + (cob.fora.length ? `<li class="titulo">Não entram na aprovação (uma pessoa resolve antes)</li>${cob.fora.map(linha).join("")}` : "");
  if (caixa.dataset.html !== html) { caixa.dataset.html = html; $("cobertura-lista").innerHTML = html; }
}

// Enquanto lê a agenda ou confere: rodinha, o que está fazendo e há quanto tempo.
function desenharCarregando(d) {
  const caixa = $("carregando"), ocupado = d.ocupado;
  if (!ocupado) { estado.desde = 0; caixa.hidden = true; document.body.classList.remove("ocupado"); return; }
  if (!estado.desde) estado.desde = Date.now();
  const s = Math.round((Date.now() - estado.desde) / 1000);
  const conta = d.ocupado_conta || { prontos: 0, total: 0 };
  const qual = d.ocupado_dia ? ` de ${curta(d.ocupado_dia)}` : "";
  const parte = conta.total > 1 ? ` (dia ${conta.prontos + 1} de ${conta.total})` : "";
  $("carregando-texto").textContent = (ocupado === "carregando" ? `Lendo a agenda${qual} no iGUT…` : `Conferindo${qual} no iGUT quem já tem guia, sem gravar nada…`) + parte;
  // Quanto falta: os dias que ainda faltam vezes o tempo que um dia costuma levar aqui.
  const porDia = (d.estimativa && d.estimativa.carregar_dia) || 240;
  const falta = conta.total > 1 ? Math.max(0, (conta.total - conta.prontos) * porDia - s) : 0;
  $("carregando-tempo").textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}` + (falta > 60 ? ` · faltam ${duracao(falta)}` : "");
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
    1: "Escolha o dia (ou vários) no calendário e clique em Carregar lista. O painel lê a agenda no iGUT e já confere quem tem guia, sem gravar nada (leva alguns minutos por dia).",
    2: "Clique em Conferir sem gravar. Cada linha vai mostrar o que o sistema faria. Nada é salvo nem enviado.",
    3: medico ? `Confira a lista e clique em "Aprovar ${faltam} pedido(s)". O sistema assina com o seu certificado os que precisarem de pedido novo.`
      : `Faltam ${faltam} pedido(s) para aprovar. O médico precisa entrar no painel (botão Sair > perfil Médico) e clicar em Aprovar (ou em "Aprovar tudo por 30 dias", que vale para as próximas listas).`,
    4: "Clique no selo iGUT, lá em cima. Se o Chrome do iGUT estiver fechado, o painel abre; entre nele com o login do médico e clique no selo de novo.",
    5: d.estado === "rodando" ? "Trabalhando. Acompanhe à direita. Pausar e Parar esperam a paciente atual terminar."
      : d.aviso_igut ? `${d.aviso_igut} A fila está esperando e continua sozinha quando o iGUT voltar.`
      : d.estado === "pausada" ? "Pausado. Clique em Retomar para continuar de onde parou."
      : d.estado !== "parada" ? "Terminando a paciente atual…"
      : estado.eu && estado.eu.modo === "SHADOW" ? "Modo demonstração: este computador não faz pedidos nem envia guias. Para trabalhar de verdade, use CONFIGURAR_ACESSOS.bat."
      : "Tudo pronto. Clique em Iniciar. O sistema faz uma paciente por vez e mostra tudo à direita.",
    0: i.problemas ? `Lista concluída. Há ${i.problemas} problema(s) para alguém ver, na aba Problemas.` : "Lista concluída. Nada pendente.",
  }[passo];
  $("proximo").textContent = `Próximo passo: ${texto}`;
  const botao = { 1: "carregar", 2: "conferir", 3: medico ? "aprovar" : "sair", 4: "ver-igut", 5: d.estado === "pausada" ? "retomar" : "iniciar" }[passo];
  for (const id of ["carregar", "conferir", "aprovar", "sair", "ver-igut", "iniciar", "retomar"]) $(id).classList.toggle("destaque", id === botao && livre !== false);
}

// Coluna Atendimento: o que vai ser feito (combo, exames, sessão...) e, embaixo, o tipo como está na agenda do iGUT.
function atendimento(i) {
  return i.procedimento ? `<b>${esc(i.procedimento)}</b><span class="msg">${esc(i.tipo)}</span>` : esc(i.tipo);
}

function desenharIndicadores(i) {
  // número que mudou dá um pulinho
  for (const [id, v] of [["i-total", i.total], ["i-autorizadas", i.autorizadas], ["i-analise", i.em_analise], ["i-negadas", i.negadas], ["i-pendentes", i.pendentes], ["i-problemas", i.problemas]]) {
    if ($(id).textContent !== String(v) && $(id).textContent !== "") marcar($(id).closest(".ind"), "mudou", 700);
  }
  $("i-total").textContent = i.total; $("i-autorizadas").textContent = i.autorizadas;
  $("i-analise").textContent = i.em_analise; $("i-negadas").textContent = i.negadas;
  $("ver-analise").hidden = !i.em_analise || (estado.dados || {}).estado !== "parada";
  $("i-pendentes").textContent = i.pendentes; $("i-problemas").textContent = i.problemas;
  $("barra").style.width = `${i.progresso}%`;
  $("i-progresso").textContent = `${i.feitos} de ${i.total} feitos (${i.progresso}%)`;
  $("i-equipe").textContent = i.ja_tinham_guia ? `${i.ja_tinham_guia} pela equipe` : "";
  $("n-problemas").textContent = i.problemas;
}

function classe(situacao) {
  if (["Autorizada", "Autorizada (equipe)", "Na guia do mês", "Não pede guia", "Fora da automação"].includes(situacao)) return "ok";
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
  opcoes("f-convenio", base.map((i) => i.convenio), "Todos os convênios");
  const conv = $("f-convenio").value, doConvenio = base.filter((i) => !conv || i.convenio === conv);
  opcoes("f-especialidade", doConvenio.map((i) => i.especialidade), "Todas as especialidades");
  opcoes("f-profissional", doConvenio.filter((i) => !$("f-especialidade").value || i.especialidade === $("f-especialidade").value).map((i) => i.profissional), "Todos os profissionais");
  const esp = $("f-especialidade").value, prof = $("f-profissional").value;
  const linhas = base.filter((i) => {
    if (conv && i.convenio !== conv) return false;
    if (esp && i.especialidade !== esp) return false;
    if (prof && i.profissional !== prof) return false;
    if (busca && !`${i.paciente} ${i.convenio} ${i.tipo} ${i.procedimento || ""}`.toLowerCase().includes(busca)) return false;
    if (filtro === "removido") return i.removido;
    if (filtro === "problema") return ["ruim", "atencao"].includes(classe(i.situacao));
    if (filtro === "Autorizada") return i.situacao.startsWith("Autorizada");
    return !filtro || i.situacao === filtro;
  });
  const livre = d.estado === "parada" && !d.ocupado;
  corpo.innerHTML = linhas.map((i) => {
    const podeTirar = livre && i.etapa === "na_lista";
    const quando = estado.dias.length > 1 ? `<small class="dia-linha">${esc(curta(i.dia))}</small>${esc(i.horario)}` : esc(i.horario);
    if (!i.automatizado) {
      return `<tr data-chave="${esc(i.chave)}" data-dia="${esc(i.dia)}" class="manual"><td>${quando}</td><td><b>${esc(i.paciente)}</b></td><td>${atendimento(i)}</td>
        <td>${esc(i.convenio)}</td><td>—</td><td><span class="etiqueta">Com a equipe</span><span class="msg">Convênio ainda não automatizado: a equipe autoriza como sempre.</span></td><td></td><td></td></tr>`;
    }
    return `<tr data-chave="${esc(i.chave)}" data-dia="${esc(i.dia)}" class="${i.removido ? "removido" : ""} ${i.etapa === "processando" ? "atual" : ""}">
      <td>${quando}</td>
      <td><b>${esc(i.paciente)}</b><span class="msg">${esc(i.profissional)}</span></td>
      <td>${atendimento(i)}</td>
      <td>${esc(i.convenio)}</td>
      <td>${oQueFaz(i)}</td>
      <td><span class="etiqueta ${classe(i.situacao)}">${esc(i.removido ? "Tirado da lista" : i.situacao)}</span>${i.mensagem ? `<span class="msg">${esc(i.mensagem)}</span>` : ""}</td>
      <td>${esc(i.guia)}</td>
      <td><div class="acoes-linha">
        <button class="botao pequeno" data-acao="ver" data-dica="${esc(DICAS_LINHA.ver)}">Ver</button>
        ${podeTirar ? `<button class="botao pequeno" data-acao="${i.removido ? "devolver" : "remover"}" data-dica="${esc(i.removido ? DICAS_LINHA.devolver : DICAS_LINHA.remover)}">${i.removido ? "Devolver" : "Tirar"}</button>` : ""}
        ${livre && i.situacao === "Guia vencida" ? `<button class="botao pequeno" data-acao="nova-guia" data-dica="${esc(DICAS_LINHA.novaGuia)}">Pedir guia nova</button>` : ""}
      </div></td></tr>`;
  }).join("");
  $("vazio").hidden = base.length > 0;
  $("vazio").textContent = base.length ? "" : d.todos.length ? "Nenhum atendimento de convênio que o sistema já faz neste dia."
    : estado.dias.length > 1 ? "Nenhuma lista carregada para estes dias. Clique em Carregar lista." : "Nenhuma lista carregada para este dia. Escolha o dia e clique em Carregar lista.";
}

// Preenche um filtro com os valores da lista do dia, mantendo o que a pessoa escolheu.
function opcoes(id, valores, todos) {
  const sel = $(id), atual = sel.value;
  const lista = [...new Set(valores.filter(Boolean))].sort((a, b) => a.localeCompare(b, "pt-BR"));
  const chave = lista.join("|");
  if (sel.dataset.chave === chave) return;
  sel.dataset.chave = chave;
  sel.innerHTML = `<option value="">${todos} (${lista.length})</option>` + lista.map((v) => `<option value="${esc(v)}">${esc(v)}</option>`).join("");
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

const quemE = (p, comDia) => `<b>${comDia ? `${esc(curta(p.dia))} · ` : ""}${esc(p.horario || "")} ${esc(p.paciente || p.chave)}</b> · ${esc(p.tipo || "")} · ${esc(p.convenio || "")}${p.profissional ? ` · ${esc(p.profissional)}` : ""} · ${p.telefone ? `Tel. ${esc(p.telefone)}` : "sem telefone no iGUT"}`;
const umProblema = (p, comDia) => `
    <li class="${p.resolvido_em ? "resolvido" : ""}">
      <div>${quemE(p, comDia)}
        <small>${esc(p.mensagem)}</small>
        <small>Aberto em ${dataHora(p.criado_em)}${p.resolvido_em ? ` · Resolvido por ${esc(p.resolvido_por)} em ${dataHora(p.resolvido_em)}${p.nota ? `: ${esc(p.nota)}` : ""}` : ""}</small>
      </div>
      ${p.resolvido_em ? "" : `<button class="botao pequeno" data-problema="${p.id}">Marcar como resolvido</button>`}
    </li>`;
// Um aviso só por profissional: os atendimentos dele ficam dentro do mesmo aviso.
function porMensagem(lista) {
  const juntos = new Map();
  for (const p of lista) juntos.set(p.mensagem, [...(juntos.get(p.mensagem) || []), p]);
  return [...juntos].map(([texto, ps]) => `<li><div><b>${esc(texto.replace(/^[^:]+: /, ""))}</b>
    <small>${ps.length} atendimento(s): ${ps.map((p) => `${esc(curta(p.dia))} ${esc(p.horario || "")}`).join(", ")}</small></div></li>`).join("");
}

function desenharProblemas(problemas) {
  $("sem-problemas").hidden = problemas.length > 0;
  const comDia = estado.dias.length > 1;
  const abertos = problemas.filter((p) => !p.resolvido_em);
  const de = (grupo) => abertos.filter((p) => (p.grupo || "resolver") === grupo);
  const parte = (titulo, nota, lista, desenho) => (lista.length
    ? `<h3 class="grupo-problemas">${titulo} <span class="etiqueta">${lista.length}</span></h3>${nota ? `<p class="nota">${nota}</p>` : ""}<ul class="problemas">${desenho(lista)}</ul>` : "");
  const todos = (lista) => lista.map((p) => umProblema(p, comDia)).join("");
  const resolvidos = problemas.filter((p) => p.resolvido_em);
  $("lista-problemas").innerHTML =
    parte("Para resolver", "", de("resolver"), todos)
    + parte("Carteirinhas", "Sem o número ou vencida, a guia não é pedida. Peça a nova e digite no cadastro do iGUT. O sistema ainda não avisa a paciente.", de("carteirinha"), todos)
    + parte("Falta o CBO do profissional", "Um aviso por profissional. Informe uma vez e vale para todos os atendimentos dele.", de("cbo"), porMensagem)
    + parte("Já passaram (ginecologia e laboratório)", "Ainda podem ter guia no dia ou depois.", de("passou"), todos)
    + (resolvidos.length ? `<details class="resolvidos"><summary>Resolvidos (${resolvidos.length})</summary><ul class="problemas">${todos(resolvidos)}</ul></details>` : "");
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
  const parte = (titulo, linhas) => (linhas.length ? `<h3 class="grupo-problemas">${titulo} <span class="etiqueta">${linhas.length}</span></h3><ul class="problemas">${linhas.join("")}</ul>` : "");
  const linha = (p) => `<li class="${p.resolvido_em ? "resolvido" : ""}"><div>${quemE(p, true)}<small>${esc(p.mensagem)}</small></div></li>`;
  $("historico-passados").innerHTML =
    parte("Já passaram e ainda podem ter guia (ginecologia e laboratório)", (h.podem_ter_guia || []).map(linha))
    + parte("Consultas antigas finalizadas pelo sistema", (h.consultas_finalizadas || []).map((c) => `<li class="resolvido"><div>${esc(c.texto)}<small>${dataHora(c.momento)}</small></div></li>`))
    + parte("Problemas de atendimentos que já passaram", (h.guardados || []).map(linha));
}

// ------------------------------------------------------------------ ações

// Os dias escolhidos: sempre um intervalo seguido, do primeiro ao último.
function listaDias(ini, fim) {
  const out = [];
  for (let d = deIso(ini); isoDia(d) <= fim; d.setDate(d.getDate() + 1)) out.push(isoDia(d));
  return out;
}
const curta = (dia) => (dia ? dia.split("-").reverse().slice(0, 2).join("/") : "");

function escolher(ini, fim, aberta) {
  estado.sel = { ini, fim, aberta };
  estado.dias = listaDias(ini, fim);
  estado.dia = ini; $("dia").value = ini; estado.ultimo = 0; $("registro").innerHTML = "";
  const semana = (dia) => deIso(dia).toLocaleDateString("pt-BR", { weekday: "short" }).replace(".", "");
  $("cal-escolha").innerHTML = estado.dias.length === 1 ? `Escolhido: <b>${semana(ini)}, ${curta(ini)}</b>`
    : `Escolhidos: <b>${curta(ini)} a ${curta(fim)}</b> · ${estado.dias.length} dias`;
}

// Como hotel e passagem: clique num dia; depois, num dia à frente, e o intervalo vai até ele (dá para ir
// clicando um por um: 15, 16, 17). Um clique num dia anterior (ou dentro do intervalo) recomeça a escolha.
function clicarDia(dia) {
  const s = estado.sel;
  if (s.aberta && dia > s.fim) {
    if (listaDias(s.ini, dia).length > MAX_DIAS) return aviso(`Escolha até ${MAX_DIAS} dias de uma vez.`, true);
    escolher(s.ini, dia, true);
  } else {
    escolher(dia, dia, true);
  }
  desenharCalendario(); atualizar();
}

function mudarDia(dia) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(dia || "")) return;
  escolher(dia, dia, false);  // digitou uma data: um dia só; o próximo clique começa outra escolha
  estado.mes = null; desenharCalendario(); atualizar();
}
$("dia").addEventListener("change", () => mudarDia($("dia").value));
$("busca").addEventListener("input", () => estado.dados && desenharLista(estado.dados));
$("filtro").addEventListener("change", () => estado.dados && desenharLista(estado.dados));
$("todos").addEventListener("change", () => estado.dados && desenharLista(estado.dados));
$("f-convenio").addEventListener("change", () => { $("f-especialidade").value = ""; $("f-profissional").value = ""; estado.dados && desenharLista(estado.dados); });
$("f-especialidade").addEventListener("change", () => { $("f-profissional").value = ""; estado.dados && desenharLista(estado.dados); });
$("f-profissional").addEventListener("change", () => estado.dados && desenharLista(estado.dados));

// Carregar já confere em seguida (só lendo): assim quem já tem guia aparece como autorizado na hora.
$("carregar").addEventListener("click", (e) => acao(e.target, async () => {
  const dias = [...estado.dias];
  const r = await api("lista/carregar", { dias });
  await atualizar();
  try { r.conferidos = (await api("lista/conferir", { dias })).conferidos; } catch (err) { r.erroConferir = err.message; }
  r.dias = dias.length;
  return r;
}, (r) => `Lista carregada${r.dias > 1 ? ` (${r.dias} dias)` : ""}: ${r.automatizados} atendimento(s) de convênios que o sistema faz` + (r.atendimentos > r.automatizados ? ` (e ${r.atendimentos - r.automatizados} de outros convênios, que ficam com a equipe).` : ".")
  + (r.erroConferir ? ` Não consegui conferir agora (${r.erroConferir}); clique em Conferir sem gravar.` : " Já conferida no iGUT, sem gravar nada.")));
$("conferir").addEventListener("click", (e) => acao(e.target, () => api("lista/conferir", { dias: estado.dias }), (r) => `Conferido sem gravar: ${r.conferidos} atendimento(s). Veja a previsão em cada linha.`));
$("aprovar").addEventListener("click", (e) => {
  const cob = estado.dados.cobertura;
  const chaves = new Set(cob.faltam.map((f) => `${f.dia}|${f.chave}`));
  const novos = estado.dados.itens.filter((i) => chaves.has(`${i.dia}|${i.chave}`) && i.precisa_pedido === 1).length, outros = cob.faltam.length - novos;
  const quando = estado.dias.length > 1 ? ` de ${curta(estado.dias[0])} a ${curta(estado.dias[estado.dias.length - 1])}` : "";
  if (!confirm(`Aprovar ${cob.faltam.length} pedido(s) médico(s)${quando}?\n\n`
    + `${novos} vão ser feitos agora: o programa salva cada um no iGUT com a sua assinatura digital e finaliza.`
    + (outros ? `\n${outros} devem usar um pedido que já está assinado no iGUT. Se ele não servir, o programa faz um novo, também com a sua assinatura.` : ""))) return;
  acao(e.target, () => api("lista/aprovar", { dias: estado.dias }), (r) => `${r.total - r.faltam.length} de ${r.total} pedidos aprovados.`
    + (r.faltam.length ? ` Faltam ${r.faltam.length}: veja quais em cima da lista.` : ""));
});
$("aprovar-geral").addEventListener("click", (e) => {
  const ligar = !(estado.dados && estado.dados.aprovacao_geral);
  if (!confirm(ligar
    ? "Aprovar todos os pedidos médicos dos próximos 30 dias?\n\nO programa vai salvar cada um no iGUT com a sua assinatura digital, sem perguntar de novo. "
      + "Só entram os pedidos que o programa sabe fazer; os que têm dúvida continuam indo para uma pessoa.\n\nVocê pode encerrar quando quiser, neste mesmo botão."
    : "Encerrar a aprovação geral? Os próximos pedidos voltam a esperar a sua aprovação.")) return;
  acao(e.target, () => api("aprovacao-geral", { ligar }), (r) => r.ate ? `Aprovado até ${curta(r.ate)}.` : "Aprovação geral encerrada.");
});
$("iniciar").addEventListener("click", (e) => {
  const est = estado.dados && estado.dados.estimativa;
  const dias = estado.dias.length > 1 ? `os ${estado.dias.length} dias escolhidos (um dia depois do outro)` : "a lista deste dia";
  const tempo = est && est.pacientes ? ` Tempo estimado: ${duracao(est.segundos)}.` : "";
  if (!confirm(`Iniciar a automação para ${dias}? Ela faz os pedidos aprovados e pede as guias aos convênios, uma paciente por vez.${tempo}\n\n`
    + "ATENÇÃO: só um computador por vez pode rodar a automação. Confirme que ninguém está rodando o painel em outro computador agora "
    + "(cada computador tem a sua lista e não vê o que o outro está fazendo; os dois juntos podem pedir a mesma guia duas vezes).")) return;
  acao(e.target, () => api("execucao/iniciar", { dias: estado.dias }), "Automação iniciada.");
});
$("ver-analise").addEventListener("click", (e) => acao(e.target, () => api("execucao/acompanhar", {}), "Vendo as guias em análise no portal. Nenhuma guia nova é pedida."));
$("pausar").addEventListener("click", (e) => acao(e.target, () => api("execucao/pausar", {}), "Pausa pedida: termina a paciente atual e espera."));
$("retomar").addEventListener("click", (e) => acao(e.target, () => api("execucao/retomar", { dias: estado.dias }), "Retomado: continua de onde parou."));
$("parar").addEventListener("click", (e) => {
  if (!confirm("Parar a automação? Ela termina a paciente atual e para. Nada fica pela metade.")) return;
  acao(e.target, () => api("execucao/parar", {}), "Parada pedida.");
});

$("tabela").addEventListener("click", (ev) => {
  const botao = ev.target.closest("button[data-acao]");
  if (!botao) return;
  const { chave, dia } = botao.closest("tr").dataset;
  const item = estado.dados.todos.find((i) => i.chave === chave && i.dia === dia);
  if (botao.dataset.acao === "ver") return detalhe(item);
  if (botao.dataset.acao === "nova-guia" && !confirm("Confirma que este atendimento precisa de uma guia nova? A antiga venceu.")) return;
  esconderDica();
  acao(botao, () => api(`lista/${botao.dataset.acao}`, { dia, chave }), {
    remover: "Tirado da lista: não será feito.", devolver: "Devolvido para a lista.", "nova-guia": "Marcado: na próxima execução, pede guia nova.",
  }[botao.dataset.acao]);
});

async function detalhe(item) {
  $("d-titulo").textContent = `${estado.dias.length > 1 ? `${curta(item.dia)} ` : ""}${item.horario} ${item.paciente}`;
  const campos = [["Atendimento", `${item.tipo} (nº ${item.atendimento})`], ["Dia e hora", `${curta(item.dia)} ${item.horario}`], ["Telefone", item.telefone || "não está no cadastro do iGUT"], ["O que vai ser feito", item.procedimento || "—"], ["Convênio", item.convenio], ["Profissional", item.profissional],
    ["O que faz", item.decisao === "PREPARAR" ? `Pedido médico: ${item.resumo}` : item.decisao === "PULAR" ? "Só a guia" : "Uma pessoa confere"],
    ["Situação", item.removido ? `Tirado da lista por ${item.removido_por}` : item.situacao], ["Mensagem", item.mensagem || "—"], ["Guia", item.guia || "—"]];
  $("d-dados").innerHTML = campos.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  $("d-registro").innerHTML = "<li>Carregando…</li>";
  $("detalhe").showModal();
  try {
    const r = await api(`registro?dia=${item.dia}&chave=${encodeURIComponent(item.chave)}`);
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
  for (const nome of ["lista", "problemas", "historico", "guias", "perguntas"]) $(`aba-${nome}`).hidden = nome !== estado.aba;
  if (estado.aba === "historico") desenharHistorico();
  if (estado.aba === "perguntas") carregarPerguntas();
  menu(false);
}));

// ------------------------------------------------------------------ menu escondido
// Fica fora da tela; aparece ao chegar com o mouse na borda esquerda, ao clicar no botão do topo ou com o teclado.
const lado = $("lado");
function menu(abrir) {
  if (!abrir && lado.contains(document.activeElement)) document.activeElement.blur();  // senão o foco o mantém aberto
  document.body.classList.toggle("menu-aberto", abrir);
  $("menu-abrir").setAttribute("aria-expanded", String(abrir));
}
$("menu-abrir").addEventListener("click", (ev) => { ev.stopPropagation(); menu(!document.body.classList.contains("menu-aberto")); });
document.querySelector(".lado-gatilho").addEventListener("mouseenter", () => menu(true));
lado.addEventListener("mouseleave", () => { if (!lado.matches(":focus-within")) menu(false); });
lado.addEventListener("focusin", () => menu(true));
document.addEventListener("click", (ev) => { if (document.body.classList.contains("menu-aberto") && !lado.contains(ev.target)) menu(false); });
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") menu(false); });

// ------------------------------------------------------------------ perguntas para a equipe

async function carregarPerguntas() {
  if ($("app").hidden) return;
  try { estado.perguntas = await api("perguntas"); } catch { return; }
  desenharPerguntas();
}

function desenharPerguntas() {
  const d = estado.perguntas;
  if (!d) return;
  const lista = d.perguntas, respondidas = lista.filter((p) => p.respostas.length && p.id !== "outro").length;
  $("n-perguntas").textContent = d.abertas;
  $("n-perguntas").hidden = !d.abertas;
  $("q-abertas").textContent = d.abertas;
  $("q-respondidas").textContent = respondidas;
  const filtro = estado.filtroPerguntas || "abertas";
  const vistas = lista.filter((p) => filtro === "todas" || p.id === "outro" || (filtro === "abertas" ? !p.respostas.length : p.respostas.length));
  // não apaga o que a pessoa está escrevendo
  const rascunhos = Object.fromEntries([...document.querySelectorAll("#lista-perguntas textarea")].map((t) => [t.closest("[data-id]").dataset.id, t.value]));
  $("lista-perguntas").innerHTML = vistas.map((p) => `
    <article class="pergunta vidro ${p.respostas.length ? "respondida" : ""}" data-id="${esc(p.id)}">
      <header><span class="tema">${esc(p.tema)}</span>
        ${p.id === "outro" ? "" : p.respostas.length ? '<span class="etiqueta ok">Respondida</span>' : '<span class="etiqueta atencao">Esperando resposta</span>'}</header>
      <h3>${esc(p.pergunta)}</h3>
      <p class="porque"><b>Por que importa:</b> ${esc(p.por_que)}</p>
      ${p.exemplos && p.exemplos.length ? `<details><summary>Onde vimos isso na agenda</summary><ul>${p.exemplos.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></details>` : ""}
      ${p.respostas.map((r) => `<blockquote><p>${esc(r.texto)}</p><footer>${esc(r.por)} · ${dataHora(r.em)}</footer></blockquote>`).join("")}
      <form class="responder">
        <textarea rows="2" maxlength="4000" placeholder="${p.respostas.length ? "Acrescentar ou corrigir a resposta…" : "Escreva a resposta da equipe…"}" aria-label="Resposta">${esc(rascunhos[p.id] || "")}</textarea>
        <button class="botao primario pequeno" type="submit">Enviar resposta</button>
      </form>
    </article>`).join("");
  $("sem-perguntas").hidden = vistas.length > 0;
}

document.querySelectorAll(".filtros-perguntas .chip").forEach((chip) => chip.addEventListener("click", () => {
  document.querySelectorAll(".filtros-perguntas .chip").forEach((c) => c.classList.toggle("ativo", c === chip));
  estado.filtroPerguntas = chip.dataset.filtro;
  desenharPerguntas();
}));

$("lista-perguntas").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target, id = form.closest("[data-id]").dataset.id, campo = form.querySelector("textarea"), botao = form.querySelector("button");
  if (!campo.value.trim()) { campo.focus(); marcar(campo, "tremer", 600); return; }
  botao.disabled = true; botao.classList.add("girando");
  try {
    await api("perguntas/responder", { pergunta: id, texto: campo.value });
    campo.value = "";
    aviso("Resposta guardada. Obrigado!");
    await carregarPerguntas();
  } catch (e) {
    aviso(e.message, true);
    marcar(botao, "tremer", 600);
  } finally {
    botao.disabled = false; botao.classList.remove("girando");
  }
});

// ------------------------------------------------------------------ microinterações
// Onda que nasce de onde a pessoa clicou (botões, abas, dias do calendário).
document.addEventListener("pointerdown", (ev) => {
  const alvo = ev.target.closest(".botao, .aba, .chip, .cal-seta, .calendario button, .menu-botao, .ng-redondo");
  if (!alvo || alvo.disabled || document.body.classList.contains("leve")) return;
  const r = alvo.getBoundingClientRect(), onda = document.createElement("span"), d = Math.max(r.width, r.height) * 2;
  onda.className = "onda";
  Object.assign(onda.style, { width: `${d}px`, height: `${d}px`, left: `${ev.clientX - r.left - d / 2}px`, top: `${ev.clientY - r.top - d / 2}px` });
  alvo.appendChild(onda);
  setTimeout(() => onda.remove(), 650);
});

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
    const { ini, fim } = estado.sel, dentro = dia >= ini && dia <= fim, varios = ini !== fim;
    const classes = [d.getMonth() !== primeiro.getMonth() && "fora", dia === hoje && "hoje", (dia === ini || dia === fim) && "escolhido",
      dentro && varios && "no-intervalo", varios && dia === ini && "ini", varios && dia === fim && "fim"].filter(Boolean).join(" ");
    const ag = estado.agenda && estado.agenda.dias.find((x) => x.dia === dia), falta = ag ? ag.faltam + ag.avisos : 0;
    const titulo = (p ? `${p.total} atendimento(s) na lista, ${p.feitos} feito(s)` : "Sem lista carregada")
      + (ag ? ` · agenda: ${ag.agendadas} do ${nomePortais()}, ${ag.autorizadas} autorizado(s), ${falta} falta(m)` : "");
    html += `<button type="button" data-dia="${dia}" class="${classes}" title="${titulo}">${d.getDate()}${p ? `<span class="ponto ${p.feitos >= p.total ? "cheio" : ""}"></span>` : ""}`
      + `${falta ? `<span class="falta">${falta}</span>` : ""}</button>`;
  }
  $("calendario").innerHTML = html;
}
$("calendario").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-dia]"); if (b) clicarDia(b.dataset.dia); });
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

// ------------------------------------------------------------------ partículas: o símbolo da Vossi
// O desenho é o do site da Vossi (a seta e as 30 estrelas). Os milhares de pontinhos são desenhados UMA vez e
// guardados como imagem; a cada quadro (até ~30 por segundo) só se desenha essa imagem, as estrelas girando
// devagar e alguns pontos piscando. Na entrada as partículas voam e montam o símbolo. Em computador fraco ou
// para quem pediu menos movimento, o símbolo fica parado. Com a aba escondida, nada é desenhado.

const Particulas = (() => {
  const fraco = (navigator.hardwareConcurrency || 4) <= 2 || (navigator.deviceMemory || 4) <= 2;
  if (fraco) document.body.classList.add("leve");
  const parado = fraco || matchMedia("(prefers-reduced-motion: reduce)").matches;
  const telas = [...document.querySelectorAll("canvas.particulas")].map((c) => ({ c, w: 0, h: 0, visivel: false, inicio: 0 }));
  let simbolo = null, mouseX = 0, mouseY = 0, ultimo = 0;
  const aleatorio = (a, b) => a + Math.random() * (b - a);

  function caixa(d) {
    const n = (d.match(/-?\d+(\.\d+)?/g) || []).map(Number);
    const xs = n.filter((_, i) => i % 2 === 0), ys = n.filter((_, i) => i % 2 === 1);
    return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
  }

  // Pontos em coordenadas do símbolo: [x, y, brilho 0..1]. A borda da seta fica mais densa e mais clara.
  function amostrar(s) {
    const g = document.createElement("canvas").getContext("2d");
    const seta = new Path2D(s.seta), [x0, y0, x1, y1] = caixa(s.seta);
    const alvoSeta = fraco ? 2600 : 6500, e = (y1 - y0) * 0.012;
    const pontos = [], bordas = [];
    for (let tent = 0; pontos.length < alvoSeta && tent < alvoSeta * 12; tent++) {
      const x = aleatorio(x0, x1), y = aleatorio(y0, y1);
      if (!g.isPointInPath(seta, x, y)) continue;
      const borda = [[e, 0], [-e, 0], [0, e], [0, -e], [e, e], [-e, -e], [e, -e], [-e, e]].some(([dx, dy]) => !g.isPointInPath(seta, x + dx, y + dy));
      if (!borda && Math.random() > 0.42) continue;
      const p = [x, y, borda ? aleatorio(0.85, 1) : aleatorio(0.28, 0.7)];
      pontos.push(p);
      if (borda) bordas.push(p);
    }
    // cada estrela é o mesmo desenho (de -1 a 1), posto em x, y com raio r, como no site
    const estrela = new Path2D(s.estrela), estrelas = [];
    for (const { x: cx, y: cy, r } of s.estrelas) {
      for (let n = 0, tent = 0; n < (fraco ? 70 : 170) && tent < 5000; tent++) {
        const u = aleatorio(-1, 1), v = aleatorio(-1, 1);
        if (!g.isPointInPath(estrela, u, v)) continue;
        estrelas.push([cx + u * r, cy + v * r, Math.min(1, 0.45 + (1 - Math.hypot(u, v)) * 0.9)]);
        n++;
      }
    }
    return { box: s.box, centro: [(x0 + x1) / 2, (y0 + y1) / 2], pontos, bordas, estrelas };
  }

  function pintar(ctx, lista, k, ox, oy, tam) {
    for (const [x, y, b] of lista) {
      ctx.globalAlpha = b;
      const t = tam * (0.75 + b * 0.55);
      ctx.fillRect(ox + x * k - t / 2, oy + y * k - t / 2, t, t);
    }
    ctx.globalAlpha = 1;
  }

  // Uma camada com brilho: os pontos desfocados por baixo e os pontos nítidos por cima (feito uma vez).
  function camada(w, h, desenhar) {
    const nitido = document.createElement("canvas"), final = document.createElement("canvas");
    nitido.width = final.width = w; nitido.height = final.height = h;
    const a = nitido.getContext("2d"), b = final.getContext("2d");
    desenhar(a);
    b.filter = `blur(${Math.max(3, Math.round(w / 140))}px)`;
    b.globalAlpha = 0.7;
    b.drawImage(nitido, 0, 0);
    b.filter = "none";
    b.globalAlpha = 1;
    b.drawImage(nitido, 0, 0);
    return final;
  }

  function ajustar(t) {
    const r = t.c.getBoundingClientRect(), dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    const w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
    if (t.w === w && t.h === h && t.seta) return;
    t.c.width = t.w = w; t.c.height = t.h = h;
    if (!simbolo) return;
    const [, , bw, bh] = simbolo.box, k = Math.min(w / bw, h / bh) * 0.92;
    const [bx, by] = simbolo.box, ox = (w - bw * k) / 2 - bx * k, oy = (h - bh * k) / 2 - by * k;
    const tam = Math.max(1, Math.min(2.4, k * 4.2)) * dpr;
    Object.assign(t, { k, ox, oy, tam, dpr });
    t.seta = camada(w, h, (ctx) => { ctx.fillStyle = "#d4ff00"; pintar(ctx, simbolo.pontos, k, ox, oy, tam); });
    t.estrelas = camada(w, h, (ctx) => { ctx.fillStyle = "#e4ff5a"; pintar(ctx, simbolo.estrelas, k, ox, oy, Math.max(1, tam * 0.7)); });
    t.centro = [ox + simbolo.centro[0] * k, oy + simbolo.centro[1] * k];
    const todos = [...simbolo.pontos.filter(() => Math.random() < 0.18), ...simbolo.estrelas.filter(() => Math.random() < 0.5)];
    t.voo = parado ? [] : todos.slice(0, 900).map(([x, y]) => {
      const a = aleatorio(0, Math.PI * 2), d = aleatorio(0.5, 1.1) * Math.max(w, h);
      return { x0: w / 2 + Math.cos(a) * d, y0: h / 2 + Math.sin(a) * d, x1: ox + x * k, y1: oy + y * k, atraso: aleatorio(0, 0.45) };
    });
    t.piscam = [...simbolo.bordas].sort(() => Math.random() - 0.5).slice(0, fraco ? 0 : 120)
      .map(([x, y]) => ({ x: ox + x * k, y: oy + y * k, fase: aleatorio(0, 6.28), vel: aleatorio(1.2, 3) }));
  }

  function desenhar(t, agora) {
    const ctx = t.c.getContext("2d");
    ctx.clearRect(0, 0, t.w, t.h);
    if (!t.seta) return;
    const s = (agora - t.inicio) / 1000;
    const surgir = parado ? 1 : Math.min(1, Math.max(0, (s - 1.0) / 0.9));
    const px = mouseX * 8 * t.dpr, py = mouseY * 8 * t.dpr;
    if (surgir > 0) {
      // estrelas girando devagar em volta da seta (uma volta a cada 3 minutos), com leve paralaxe
      ctx.save();
      ctx.globalAlpha = surgir;
      ctx.translate(t.centro[0] + px * 1.6, t.centro[1] + py * 1.6);
      ctx.rotate(parado ? 0 : (s * Math.PI * 2) / 180);
      ctx.translate(-t.centro[0], -t.centro[1]);
      ctx.drawImage(t.estrelas, 0, 0);
      ctx.restore();
      ctx.globalAlpha = surgir * (parado ? 1 : 0.92 + 0.08 * Math.sin(s * 1.4));
      ctx.drawImage(t.seta, px, py);
      ctx.globalAlpha = 1;
    }
    if (!parado && s < 2.3) {
      // a montagem: os pontos voam até o lugar e somem quando a imagem aparece
      ctx.fillStyle = "#d4ff00";
      const some = Math.min(1, Math.max(0, (s - 1.6) / 0.7));
      for (const p of t.voo) {
        const k = Math.min(1, Math.max(0, (s - p.atraso) / 1.25)), e = 1 - Math.pow(1 - k, 3);
        ctx.globalAlpha = (1 - some) * (0.35 + 0.65 * k);
        ctx.fillRect(p.x0 + (p.x1 - p.x0) * e, p.y0 + (p.y1 - p.y0) * e, t.tam, t.tam);
      }
      ctx.globalAlpha = 1;
    }
    if (!parado && surgir > 0) {
      ctx.fillStyle = "#f4ffc2";
      for (const p of t.piscam) {
        const a = Math.max(0, Math.sin(s * p.vel + p.fase));
        if (a < 0.55) continue;
        ctx.globalAlpha = (a - 0.55) * 2.2 * surgir;
        ctx.fillRect(p.x + px - t.tam, p.y + py - t.tam, t.tam * 2, t.tam * 2);
      }
      ctx.globalAlpha = 1;
    }
  }

  function quadro(agora) {
    requestAnimationFrame(quadro);
    if (agora - ultimo < (parado ? 500 : 33)) return;
    ultimo = agora;
    for (const t of telas) {
      const visivel = t.c.offsetParent !== null;
      if (visivel && !t.visivel) { t.inicio = agora; t.w = 0; }  // apareceu: monta de novo
      t.visivel = visivel;
      if (!visivel) continue;
      ajustar(t);
      desenhar(t, agora);
    }
  }

  fetch("/painel/vossi-simbolo.json").then((r) => r.json()).then((s) => {
    simbolo = amostrar(s);
    const agora = performance.now();
    telas.forEach((t) => { t.w = 0; t.inicio = agora; });
  }).catch(() => {});
  window.addEventListener("pointermove", (e) => { mouseX = e.clientX / innerWidth - 0.5; mouseY = e.clientY / innerHeight - 0.5; }, { passive: true });
  window.addEventListener("resize", () => telas.forEach((t) => (t.w = 0)));
  if (telas.length) requestAnimationFrame(quadro);
  return { reiniciar: () => telas.forEach((t) => (t.visivel = false)) };
})();

// Abertura: o logo da Vossi aparece e se desfaz (uma vez por sessão); depois a seta se monta em partículas.
(function abertura() {
  const h = document.documentElement;
  if (h.classList.contains("sem-abertura")) return;
  sessionStorage.setItem("vossi-abertura", "1");
  setTimeout(() => { h.classList.add("abertura-sai"); Particulas.reiniciar(); }, document.body.classList.contains("leve") ? 500 : 1100);
  setTimeout(() => h.classList.add("sem-abertura"), 2000);
})();

// ------------------------------------------------------------------ agenda no iGUT, sem carregar a lista
// Conta direto da agenda do iGUT (uns 20 s para 14 dias). O servidor guarda por 10 minutos; o botão lê de novo.

const NOMES_PORTAIS = { gdf_saude: "GDF", saude_caixa: "Saúde Caixa" };
const nomePortais = () => ((estado.agenda && estado.agenda.portais) || ["gdf_saude"]).map((p) => NOMES_PORTAIS[p] || p).join(", ");

async function lerAgenda(forcar = false) {
  if ($("app").hidden || estado.lendoAgenda) return;
  const n = $("ar-periodo").value, botao = $("ar-atualizar");
  estado.lendoAgenda = true;
  botao.disabled = true; botao.classList.add("girando");
  if (!estado.agenda || forcar || estado.agenda.dias_pedidos !== n) $("ar-quando").textContent = "Lendo a agenda no iGUT… (uns 20 segundos)";
  try {
    const r = await api(`agenda-resumo?dias=${n}${forcar ? "&forcar=true" : ""}`);
    if (n !== $("ar-periodo").value) return;  // a pessoa trocou o período enquanto lia
    estado.agenda = { ...r, dias_pedidos: n };
    desenharAgenda();
    desenharCalendario();
    if (forcar) marcar(botao, "deu-certo", 1200);
  } catch (e) {
    $("ar-quando").textContent = e.message;
    if (forcar) marcar(botao, "tremer", 600);
  } finally {
    estado.lendoAgenda = false;
    botao.disabled = false; botao.classList.remove("girando");
  }
}

function desenharAgenda() {
  const a = estado.agenda, t = a.total;
  const lido = new Date(a.lido_em).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
  $("ar-quando").textContent = `${curta(a.de)} a ${curta(a.ate)} · só ${nomePortais()} · lido às ${lido} · atualiza sozinho a cada 10 min`;
  const fatias = [["Autorizadas", t.autorizadas, CORES.autorizadas], ["Faltam autorizar", t.faltam, CORES.pendentes],
    ["Precisam de alguém", t.avisos, CORES.alguem]];
  desenharRoscaEm("ar-rosca", fatias, t.agendadas ? t.faltam + t.avisos : "—", t.agendadas ? "faltam" : "nada agendado",
    `Agenda do ${nomePortais()}: ${t.agendadas} atendimento(s)`);
  const legenda = $("ar-rosca").querySelector(".legenda");
  if (legenda) legenda.insertAdjacentHTML("afterbegin", `<li class="ar-total"><span>Agendados</span><b>${t.agendadas}</b><small>atendimentos</small></li>`);
  const semana = (dia) => deIso(dia).toLocaleDateString("pt-BR", { weekday: "short" }).replace(".", "");
  $("ar-dias").innerHTML = a.dias.length ? a.dias.map((d) => {
    const falta = d.faltam + d.avisos, pct = d.agendadas ? Math.round((100 * d.autorizadas) / d.agendadas) : 0;
    return `<li><button type="button" data-dia="${d.dia}" class="${falta ? "" : "completo"}" title="Ver este dia no calendário">
      <b>${semana(d.dia)} ${curta(d.dia)}</b><span>${d.agendadas} agendado(s)</span>
      <i class="ar-linha" aria-hidden="true"><i style="width:${pct}%"></i></i>
      <small>${falta ? `${d.faltam} falta(m)${d.avisos ? ` · ${d.avisos} com aviso` : ""}` : "tudo autorizado"}</small></button></li>`;
  }).join("") : `<li class="vazio">Nada do ${nomePortais()} agendado neste período.</li>`;
}
$("ar-atualizar").addEventListener("click", () => { esconderDica(); lerAgenda(true); });
$("ar-periodo").addEventListener("change", () => lerAgenda());
$("ar-dias").addEventListener("click", (ev) => { const b = ev.target.closest("button[data-dia]"); if (b) mudarDia(b.dataset.dia); });

// ------------------------------------------------------------------ tempo estimado

// 75 s -> "1 min"; 3900 s -> "1 h 5 min"
function duracao(seg) {
  const min = Math.max(1, Math.round(seg / 60));
  if (min < 60) return `${min} min`;
  return `${Math.floor(min / 60)} h${min % 60 ? ` ${min % 60} min` : ""}`;
}

function desenharTempo(d) {
  const e = d.estimativa;
  if (!e || !e.pacientes) {
    $("i-tempo").textContent = "—";
    $("i-tempo-det").textContent = d.todos.length ? "nada pendente" : "carregue a lista";
    return;
  }
  $("i-tempo").textContent = `~${duracao(e.segundos)}`;
  const partes = [e.com_pedido && `${e.com_pedido} com pedido novo`, e.so_guia && `${e.so_guia} só guia`].filter(Boolean).join(", ");
  const fim = new Date(Date.now() + e.segundos * 1000).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
  $("i-tempo-det").textContent = `${e.pacientes} paciente(s): ${partes}` + (d.estado === "rodando" ? ` · termina por volta de ${fim}` : "");
  $("tempo-caixa").dataset.dica = `Tempo estimado|Quanto falta para fazer os pendentes: cada paciente vezes o tempo que uma paciente leva neste computador. `
    + `Com pedido novo: ${duracao(e.por_paciente.pedido)} por paciente; só a guia: ${duracao(e.por_paciente.guia)}. `
    + (e.medidas ? `Conta feita com as últimas ${e.medidas} paciente(s) feitas aqui.` : "Ainda é a estimativa inicial (2 a 4 min por paciente); fica mais certa a cada paciente feita.")
    + " O portal do convênio lento ou fora do ar aumenta o tempo.";
}

// ------------------------------------------------------------------ explicações ao passar o mouse
// Cada explicação é "Título|texto". Quando o botão está desligado, aparece também o porquê.

const DICAS = {
  carregar: "Carregar lista|Lê no iGUT a agenda dos dias escolhidos no calendário e monta a lista dos atendimentos de convênio. Logo em seguida confere sozinho quem já tem guia ou pedido. Só lê: nada é gravado no iGUT nem enviado ao convênio.",
  conferir: "Conferir sem gravar|Olha, para cada atendimento da lista, se o iGUT ou o portal já têm guia ou pedido médico, e escreve na linha o que o sistema faria: fazer o pedido, só pedir a guia ou deixar para uma pessoa. Não grava nem envia nada. Use depois de mexer na agenda ou de tirar alguém da lista.",
  aprovar: "Aprovar pedidos (só o médico)|Autoriza o sistema a salvar no iGUT, com o certificado digital do médico, todos os pedidos médicos da lista, de todos os dias escolhidos: os novos e os que devem usar um pedido já assinado (se ele não servir, o sistema faz um novo). Mudar o horário ou o texto da agenda não derruba a aprovação. Mudar a paciente, o exame, o código, a quantidade ou o CID, sim: a tela diz o que mudou. Vale 30 dias.",
  "aprovar-geral": "Aprovar tudo por 30 dias (só o médico)|O médico aprova de uma vez todos os pedidos que o sistema sabe fazer, por 30 dias, sem precisar aprovar cada lista. Fica registrado quem aprovou e quando. Pedido com dúvida continua indo para uma pessoa. O mesmo botão encerra.",
  iniciar: "Iniciar|Começa a fazer a lista: uma paciente por vez, do começo ao fim (pedido assinado, PDF no Drive, guia no convênio, PDF da guia no Drive e no iGUT). Com vários dias, faz um dia depois do outro. Quem já tem guia é pulado.",
  pausar: "Pausar|Termina a paciente atual e espera. Nunca para no meio de um salvamento no iGUT nem de um envio ao convênio.",
  retomar: "Retomar|Continua de onde parou, sem refazer quem já foi feito.",
  parar: "Parar|Termina a paciente atual e encerra. Nada fica pela metade: o que faltou continua como Aguardando para a próxima vez.",
  "ver-igut": "iGUT|Mostra se o Chrome do iGUT está aberto e com o login do médico. O sistema trabalha nessa janela. Clique para conferir; se estiver fechado, o painel abre o Chrome para você entrar.",
  sair: "Sair|Sai do painel. Para aprovar pedidos, saia e entre de novo com o perfil Médico.",
  estado: "Situação da automação|Parada, Rodando, Pausada... É o que o sistema está fazendo agora.",
  busca: "Procurar|Escreva parte do nome da paciente, do convênio ou do tipo de atendimento.",
  filtro: "Situação|Mostra só os atendimentos numa situação: aguardando, autorizados, com problema, tirados da lista...",
  "f-convenio": "Convênio|Mostra só os atendimentos deste convênio. Aparecem só os convênios com atendimento na lista carregada (para ver os que o sistema ainda não faz, marque Mostrar também os convênios que o sistema ainda não faz).",
  "f-especialidade": "Especialidade|Mostra só os atendimentos dos profissionais desta especialidade. Aparecem só as especialidades com atendimento na lista carregada.",
  "f-profissional": "Profissional|Mostra só os atendimentos deste profissional. Aparecem só os profissionais que têm atendimento na lista carregada, do convênio que o sistema já faz (hoje, o GDF). Para ver os de todos os convênios, marque Mostrar também os convênios que o sistema ainda não faz.",
  "ar-titulo": "Agenda no iGUT|Conta, direto da agenda do iGUT e sem carregar a lista, os atendimentos de hoje em diante dos convênios que o sistema faz (hoje, o GDF). Autorizadas: as que estão como Autorizado na agenda. Precisam de alguém: Retorno, Em análise ou Carteirinha vencida. Faltam: o resto. Guia em análise no portal ainda conta como falta.",
  "ar-atualizar": "Atualizar|Lê a agenda de novo no iGUT agora (uns 20 segundos). Sozinho, o quadro se atualiza a cada 10 minutos.",
  "ar-periodo": "Período|De hoje até 7, 14 ou 30 dias à frente.",
  "um-computador": "Só um computador por vez|Cada computador guarda a própria lista, aprovação e histórico, e não vê o que o outro está fazendo. O que o sistema grava no iGUT (guia autorizada) aparece para todos, e ele não pede de novo. Mas, com dois computadores rodando ao mesmo tempo, os dois podem pegar a mesma paciente antes de a guia chegar ao iGUT e pedir duas vezes. Por isso: um computador aperta Iniciar; os outros só carregam e acompanham.",
  calendario: "Calendário|Clique num dia para escolhê-lo. Para vários dias, clique depois no último (ou vá clicando um por um). Um clique num dia anterior recomeça. Bolinha: o dia já tem lista; bolinha cheia: tudo feito.",
};
const DICAS_IND = {
  "i-total": "Na lista|Atendimentos de convênio dos dias escolhidos que o sistema já sabe fazer (hoje, o GDF). Não conta os tirados da lista.",
  "i-autorizadas": "Autorizadas|Guias autorizadas pelo sistema mais as que a equipe já tinha autorizado (embaixo aparece quantas foram da equipe).",
  "i-analise": "Em análise|O convênio ainda está analisando. O sistema só acompanha pelo número; nunca pede outra guia.",
  "i-negadas": "Negadas|O convênio negou. Cada uma vai para a aba Problemas, com o motivo.",
  "i-pendentes": "Pendentes|Ainda não foram feitos. Entram quando você clicar em Iniciar.",
  "i-problemas": "Problemas abertos|Precisam de uma pessoa. Ficam abertos até alguém clicar em Marcar como resolvido, na aba Problemas.",
  "i-progresso": "Progresso|Quantos atendimentos da lista já foram feitos (pelo sistema ou pela equipe).",
};
const DICAS_LINHA = {
  ver: "Ver|Mostra o atendimento e o passo a passo do que o sistema fez com ele.",
  remover: "Tirar da lista|O sistema não faz este atendimento. Dá para devolver depois.",
  devolver: "Devolver|Volta para a lista: o sistema faz na próxima execução.",
  novaGuia: "Pedir guia nova|A guia que o iGUT tem venceu. Use só quando a equipe confirmar que precisa de outra.",
};
const DICAS_PASSO = {
  1: "1. Carregar a lista|Escolha os dias no calendário e clique em Carregar lista.",
  2: "2. Conferir|O sistema olha quem já tem guia ou pedido, sem gravar nada.",
  3: "3. Aprovar|O médico entra no painel e aprova todos os pedidos da tela. Os novos são assinados com o certificado dele.",
  4: "4. iGUT pronto|O Chrome do iGUT aberto e com o login do médico (selo verde lá em cima).",
  5: "5. Iniciar|O sistema faz uma paciente por vez e mostra tudo no registro.",
};

function prepararDicas() {
  for (const [id, texto] of Object.entries(DICAS)) if ($(id)) { $(id).dataset.dica = texto; $(id).removeAttribute("title"); }
  for (const [id, texto] of Object.entries(DICAS_IND)) { const c = $(id) && $(id).closest(".ind"); if (c) c.dataset.dica = texto; }
  document.querySelectorAll("#passos li").forEach((li) => (li.dataset.dica = DICAS_PASSO[li.dataset.passo] || ""));
  const todos = $("todos").closest("label");
  if (todos) todos.dataset.dica = "Outros convênios|Mostra também os atendimentos de convênios que o sistema ainda não faz. Esses ficam com a equipe, como sempre.";
}

// O porquê de cada botão desligado, para ninguém ficar sem saber o que fazer.
function explicarBotoes(d, { tem, livre, pend, semConferir, faltam, total }) {
  const ocupado = d.ocupado ? "Espere terminar: o painel está " + (d.ocupado === "carregando" ? "carregando a lista." : "conferindo.") : "";
  const rodando = d.estado !== "parada" ? "A automação está rodando. Pause ou pare antes." : "";
  const semLista = !tem ? "Carregue a lista antes." : "";
  const est = d.estimativa || {};
  const porque = {
    carregar: rodando || ocupado,
    conferir: rodando || ocupado || semLista,
    aprovar: rodando || ocupado || semLista || (semConferir ? "Clique em Conferir sem gravar antes: o médico aprova o que a conferência mostra." : "")
      || (!faltam ? (total ? "Todos os pedidos destes dias já foram aprovados." : "Não há pedido para aprovar: os atendimentos já têm guia ou vão para uma pessoa.") : ""),
    iniciar: rodando || ocupado || semLista || (pend === 0 ? "Nada pendente: tudo já foi feito ou está com a equipe." : ""),
    pausar: d.estado !== "rodando" ? "Só dá para pausar enquanto a automação está rodando." : "",
    retomar: "Só depois de uma pausa, ou para continuar uma lista que o sistema já começou e parou no meio. Para começar, use Iniciar.",
    parar: ["rodando", "pausada", "pausando"].includes(d.estado) ? "" : "A automação já está parada.",
  };
  const extra = {
    carregar: `Leva cerca de ${duracao((est.carregar_dia || 240) * estado.dias.length)} para ${estado.dias.length > 1 ? `os ${estado.dias.length} dias` : "o dia"}.`,
    iniciar: est.pacientes ? `Tempo estimado: ${duracao(est.segundos)} para ${est.pacientes} paciente(s).` : "",
  };
  for (const [id, texto] of Object.entries(porque)) {
    const b = $(id);
    if (!b) continue;
    b.dataset.porque = b.disabled ? texto : "";
    b.dataset.extra = extra[id] || "";
  }
}

const dica = $("dica");
let dicaAlvo = null, dicaTimer = 0;
function esconderDica() {
  clearTimeout(dicaTimer);
  dicaAlvo = null;
  dica.classList.remove("visivel");
  dica.hidden = true;
}
function mostrarDica(alvo) {
  const [titulo, texto] = (alvo.dataset.dica || "").split("|");
  if (!titulo) return;
  const porque = alvo.dataset.porque, extra = alvo.dataset.extra;
  dica.innerHTML = `<b>${esc(texto ? titulo : "")}</b>${esc(texto || titulo)}${extra ? `<span class="dica-extra">${esc(extra)}</span>` : ""}`
    + (porque ? `<span class="dica-porque">Agora está desligado: ${esc(porque)}</span>` : "");
  dica.hidden = false;
  // Embaixo do elemento; em cima, se não couber. Nunca sai da tela.
  const r = alvo.getBoundingClientRect(), w = dica.offsetWidth, h = dica.offsetHeight;
  const left = Math.min(Math.max(8, r.left + r.width / 2 - w / 2), innerWidth - w - 8);
  const top = r.bottom + 10 + h < innerHeight ? r.bottom + 10 : Math.max(8, r.top - h - 10);
  dica.style.left = `${left}px`; dica.style.top = `${top}px`;
  requestAnimationFrame(() => dica.classList.add("visivel"));
}
// Eventos de ponteiro chegam também nos botões desligados (os de mouse, não), então dá para explicar o porquê.
document.addEventListener("pointerover", (ev) => {
  const alvo = ev.target.closest && ev.target.closest("[data-dica]");
  if (alvo === dicaAlvo) return;
  esconderDica();
  if (!alvo || ev.pointerType === "touch") return;
  dicaAlvo = alvo;
  dicaTimer = setTimeout(() => dicaAlvo === alvo && mostrarDica(alvo), 350);
});
document.addEventListener("pointerout", (ev) => {
  if (dicaAlvo && !dicaAlvo.contains(ev.relatedTarget)) esconderDica();
});
document.addEventListener("focusin", (ev) => {
  const alvo = ev.target.closest && ev.target.closest("[data-dica]");
  if (alvo && ev.target.matches(":focus-visible")) { esconderDica(); dicaAlvo = alvo; mostrarDica(alvo); }
});
document.addEventListener("focusout", () => esconderDica());
for (const tipo of ["scroll", "pointerdown", "keydown"]) document.addEventListener(tipo, () => dicaAlvo && esconderDica(), { passive: true, capture: true });
prepararDicas();

// Começo: já entrou antes? (o cookie dura 12 horas)
api("eu").then((eu) => { estado.eu = eu; abrir(); }).catch(() => mostrarEntrada());
