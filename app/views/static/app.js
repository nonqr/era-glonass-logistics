/* BAS AeroLogistics MVP — frontend logic.
   Итоговые сроки и цифры приходят из API (вычисляются планировщиком), не прошиты в UI. */
"use strict";

const S = { branch: "closure_0810", clock: "08:05", plan: null, mapData: null, state: null, map: null };

function el(id) { return document.getElementById(id); }
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function hhmm(iso) { return iso ? iso.slice(11, 16) : "—"; }
// Ответы 401/403 — не данные, а отказ в доступе: превращаем их в понятную ошибку,
// иначе тело {"detail": ...} принимается за состояние демо (S.clock === undefined).
async function api(path, opts) {
  const r = await fetch(path, opts);
  if (r.status === 401 || r.status === 403) {
    const detail = (await r.json().catch(() => ({}))).detail;
    throw new Error(r.status === 401
      ? "Требуется вход (HTTP 401). Обновите страницу и введите логин и пароль: диспетчер — /dispatcher, поставщик — /supplier."
      : `${detail || "Доступ запрещён"} (HTTP 403). Этот логин не открывает панель диспетчера: кабинет поставщика — /supplier.`);
  }
  return r.json();
}
function fail(error) { const f = el("feedback"); f.textContent = error.message; f.classList.add("is-error"); }

// ---------- оболочка: роль, навигация, статус системы ----------
const IS_SUPPLIER = location.pathname === "/supplier";
document.body.classList.toggle("role-supplier", IS_SUPPLIER);
document.querySelectorAll(".rail-link").forEach(a => {
  if (IS_SUPPLIER && a.dataset.role === "dispatcher") a.hidden = true;   // поставщик не видит служебные разделы
  a.classList.toggle("active", a.dataset.path === (location.pathname === "/" ? "/dispatcher" : location.pathname));
});
if (IS_SUPPLIER) {
  el("pageTitle").textContent = "Кабинет поставщика";
  el("pageSub").textContent = "Заявки, сроки и статус доставки";
  el("rolePill").textContent = "Роль: поставщик";
}
function setSystemStatus(ok) {
  const p = el("sysStatus");
  p.textContent = ok ? "Система: онлайн" : "Система: нет связи";
  p.className = "pill " + (ok ? "ok" : "bad");
}
async function post(path, body) {
  return api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
}

// ---------- tabs ----------
document.querySelectorAll(".tab").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach(x => x.classList.remove("active"));
  document.querySelectorAll(".tab-page").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  el(b.dataset.tab).classList.add("active");
}));

// ---------- status chips ----------
function chip(status) {
  const map = {
    "submitted": ["chip-dim", "создана"], "proposed": ["chip-warn", "предложен срок"],
    "accepted": ["chip-ok", "срок зафиксирован"], "at_risk": ["chip-bad", "под риском"],
    "rescheduled": ["chip-warn", "перенос"], "conflict": ["chip-bad", "конфликт"],
    "cancelled": ["chip-dim", "отменена"],
  };
  const [cls, label] = map[status] || ["chip-dim", status];
  return `<span class="status-chip ${cls}">${esc(label)}</span>`;
}

// ---------- refresh ----------
async function refreshAll() {
  if (IS_SUPPLIER) {
    document.querySelector('[data-tab="supplier"]')?.click();
    el("order").hidden = false;
    document.querySelector(".controls").hidden = true;
    document.querySelector("nav").hidden = true;
    el("map").hidden = true;
    return renderSupplier();
  }
  const [state, mapData, slots] = await Promise.all([
    api("/api/demo/state"), api("/api/map/data"), api("/api/slots").catch(() => null)]);
  if (!state.clock || !state.branch) throw new Error(state.detail || "Некорректный ответ /api/demo/state");
  S.state = state; S.mapData = mapData; S.slots = slots && slots.slots ? slots.slots : [];
  S.branch = state.branch; S.clock = state.clock;
  el("branch").value = S.branch;
  el("clock").value = S.clock.slice(11, 16);
  const plan = await post("/api/plan");
  S.plan = plan;
  el("feedback").classList.remove("is-error");
  setSystemStatus(true);
  renderQueue(); renderSupplier(); renderLayers(); renderMap();
  renderKpis(); renderAnalytics(); renderSlots();
}

// ---------- ключевые показатели (только то, что даёт API) ----------
const BRANCH_KEY = b => (b === "baseline_only" ? "baseline" : "closure");
const rub = n => Number(n || 0).toLocaleString("ru-RU") + " ₽";
function minutes(a, b) { return Math.round((new Date(a) - new Date(b)) / 60000); }

function renderKpis() {
  const reqs = (S.state.requests || []).filter(r => r.status !== "cancelled");
  const accepted = reqs.filter(r => r.status === "accepted").length;
  const slots = S.slots || [];
  const crafts = [...new Set(slots.map(s => s.craft_id))];
  const freeCrafts = [...new Set(slots.filter(s => s.available).map(s => s.craft_id))];
  const metrics = (S.plan.strategies || {})[BRANCH_KEY(S.state.branch)]?.ours;
  const booked = new Set((S.state.bookings || []).filter(b => b.status === "confirmed").map(b => b.option?.slot_id));
  const active = BRANCH_KEY(S.state.branch) === "closure" ? S.plan.closure : S.plan.baseline;
  const sectors = (S.mapData.features || []).filter(f => f.properties.layer === "weather_sector");
  const closedNow = sectors.filter(f => f.properties.confirmed_closure === true).length;
  const conflicts = (active.proposals || []).filter(p => !p.feasible || p.conflict_reason).length + (active.conflict ? 1 : 0);
  const risks = closedNow + conflicts;
  const kpi = (cls, label, value, sub) =>
    `<div class="kpi ${cls}"><div class="kpi-label" title="${esc(label)}">${esc(label)}</div><div class="kpi-value">${value}</div><div class="kpi-sub" title="${esc(sub)}">${esc(sub)}</div></div>`;
  const met = metrics ? `${metrics.requested_met}<small> / ${metrics.requests}</small>` : "—";
  el("kpis").innerHTML = [
    kpi("", "Активные заявки", reqs.length, `приняты: ${accepted} · ждут: ${reqs.length - accepted}`),
    kpi(freeCrafts.length ? "ok" : "bad", "Доступные БАС", `${freeCrafts.length}<small> / ${crafts.length}</small>`,
        slots.length ? `рейсов: ${slots.filter(s => s.available).length} из ${slots.length}` : "нет данных о рейсах"),
    kpi(metrics && metrics.requested_met < metrics.requests ? "warn" : "ok", "Сроки соблюдены", met,
        metrics ? `задержка: ${metrics.delay_min} мин` : "нет расчёта"),
    kpi("", "Загрузка рейсов", `${booked.size}<small> / ${slots.length}</small>`, "рейсов с бронью"),
    kpi(risks ? "bad" : "ok", "Критические риски", risks,
        `секторов закрыто: ${closedNow} · конфликтов: ${conflicts}`),
    kpi("neutral", "Стоимость резерва", metrics ? rub(metrics.reserve_cost_rub) : "—", "воздушный резерв"),
  ].join("");
}

// ---------- правая аналитическая панель: рекомендация и её обоснование ----------
function renderAnalytics() {
  const key = BRANCH_KEY(S.state.branch);
  const active = S.plan[key], other = S.plan[key === "closure" ? "baseline" : "closure"];
  const sectors = (S.mapData.features || []).filter(f => f.properties.layer === "weather_sector").map(f => f.properties);
  const label = r => (S.state.requests.find(x => x.id === r) || {}).label || r;
  const mass = r => { const q = S.state.requests.find(x => x.id === r); return q ? ` · ${(q.mass_g / 1000).toFixed(1)} кг` : ""; };
  const parts = [`<div class="card"><div class="card-title">Активный сценарий</div>
      <div class="rec-title">${esc(S.state.branch_label)}</div>
      <div class="ctx-row">Оценка на ${hhmm(S.plan.evaluated_at_utc)}Z · ревизия <span class="mono">${esc(S.plan.revision)}</span></div></div>`];
  for (const p of active.proposals || []) {
    const o = p.option, alt = (other.proposals || []).find(x => x.request_id === p.request_id);
    const delta = o ? minutes(p.requested_by_utc, o.delivery_ready) : null;
    const reasons = (active.notes || []).filter(n => n.includes(p.request_id) && !n.startsWith("Ветка"));
    parts.push(`<div class="card"><div class="card-title"><span>Рекомендуемый маршрут</span>${o ? (delta >= 0 ? '<span class="status-chip chip-ok">в срок</span>' : '<span class="status-chip chip-warn">перенос срока</span>') : '<span class="status-chip chip-bad">нет рейса</span>'}</div>
      <div class="rec-head"><div class="rec-title">${esc(p.request_id)} · ${esc(label(p.request_id))}</div></div>
      <div class="ctx-row">${esc(mass(p.request_id).replace(" · ", ""))}</div>
      ${o ? `<div class="rec-time">
          <div><span>Вылет</span><b>${hhmm(o.departure)}Z</b></div>
          <div class="${delta >= 0 ? "good" : "late"}"><span>Выдача</span><b>${hhmm(o.delivery_ready)}Z</b></div>
          <div><span>Запрошено</span><b>${hhmm(p.requested_by_utc)}Z</b></div></div>
        <div class="kv"><span class="k">Тип рейса</span><span>${o.kind === "reserve" ? "воздушный резерв" : "штатный рейс"} · ${esc(o.slot_id)}</span>
          <span class="k">Маршрут / борт</span><span>${esc(o.route_id)} · ${esc(o.craft_id)}</span>
          <span class="k">${delta >= 0 ? "Запас по сроку" : "Опоздание"}</span><span>${Math.abs(delta)} мин</span>
          <span class="k">Стоимость резерва</span><span>${o.reserve_cost_rub ? rub(o.reserve_cost_rub) : "резерв не расходуется"}</span></div>
        <div class="explain"><b>Почему выбран:</b> ${esc(o.explain)}${p.conflict_reason ? `<br>${esc(p.conflict_reason)}` : ""}</div>`
        : `<div class="badbox">Подтверждённого варианта нет. ${esc(p.conflict_reason || "")}</div>`}
      ${reasons.length ? reasons.map(n => `<div class="warnbox">${esc(n)}</div>`).join("") : ""}
      ${alt ? `<div class="card-title" style="margin-top:12px"><span>Альтернатива: ${key === "closure" ? "штатный план" : "при закрытии сектора"}</span></div>
        <div class="alt"><span>${alt.option ? `${alt.option.kind === "reserve" ? "резерв" : "штатный"} ${esc(alt.option.slot_id)}` : "нет рейса"}</span>
        <span class="mono">${alt.option ? "выдача " + hhmm(alt.option.delivery_ready) + "Z" : "—"}</span></div>` : ""}
    </div>`);
  }
  const risk = (active.weather_basis || []).map(w => {
    const cls = w.risk >= 3 ? "chip-bad" : w.risk === 2 ? "chip-warn" : "chip-ok";
    return `<div class="factor"><span class="status-chip ${cls}">риск ${w.risk}/3</span><span><b>${esc(w.sector)}</b> — ${esc(w.basis)}</span></div>`;
  }).join("");
  const closed = sectors.map(s => {
    const confirmed = s.confirmed_closure === true, predicted = s.predicted_closure === true;
    const cls = confirmed ? "chip-bad" : predicted ? "chip-warn" : "chip-ok";
    const txt = confirmed ? "закрытие подтверждено" : predicted ? "прогноз закрытия — нужна сверка" : "ограничений нет";
    return `<div class="factor"><span class="status-chip ${cls}">${txt}</span><span><b>${esc(s.id)}</b> · затронуты рейсы: ${esc((s.affected_routes || []).join(", ") || "—")}</span></div>`;
  }).join("");
  parts.push(`<div class="card"><div class="card-title">Факторы риска</div>${risk}${closed}
    ${active.conflict ? '<div class="factor"><span class="status-chip chip-bad">конфликт</span><span>принятый срок под риском — требуется перенос</span></div>' : ""}
    ${(S.plan.joint_feasibility || []).map(n => `<div class="factor"><span class="status-chip chip-dim">резерв</span><span>${esc(n)}</span></div>`).join("")}</div>`);
  parts.push(`<div class="card"><div class="card-title">Энергозатраты и резерв заряда</div>
    <div class="muted">Для кейса Т1 не рассчитываются в плане. Расчёт энергии, резерва и погоды по маршруту — на <a href="/rfmap">карте РФ</a>.</div></div>`);
  el("analytics").innerHTML = parts.join("");
}

// ---------- временные окна и брони ----------
function renderSlots() {
  const slots = S.slots || [];
  const books = S.state.bookings || [];
  const rows = slots.map(s => `<tr><td class="mono">${esc(s.id)}</td><td>${esc(s.route_id)} · ${esc(s.craft_id)}</td>
    <td>${hhmm(s.departure)}Z → ${hhmm(s.delivery_ready)}Z</td><td>${(s.capacity_g / 1000).toFixed(1)} кг</td>
    <td>${s.role === "reserve" ? "резерв" : "штатный"}</td>
    <td>${s.available ? '<span class="status-chip chip-ok">доступен</span>' : '<span class="status-chip chip-bad">недоступен</span>'}</td>
    <td>${esc((s.reasons || []).join("; ") || "—")}</td></tr>`).join("");
  const bk = books.map(b => `<tr><td class="mono">${esc(b.id)}</td><td>${esc(b.request_id)}</td><td>${esc(b.option?.slot_id || "—")}</td>
    <td>${hhmm(b.accepted_deadline_utc)}Z</td><td>${b.status === "confirmed" ? '<span class="status-chip chip-ok">подтверждена</span>' : esc(b.status)}</td></tr>`).join("");
  el("slots").innerHTML = `<div class="card"><div class="card-title">Временные окна рейсов</div>
      <table><thead><tr><th>Рейс</th><th>Маршрут · борт</th><th>Вылет → выдача</th><th>Груз</th><th>Тип</th><th>Статус</th><th>Ограничения</th></tr></thead><tbody>${rows || '<tr><td colspan="7">Нет данных</td></tr>'}</tbody></table></div>
    <div class="card"><div class="card-title">Бронирования</div>
      <table><thead><tr><th>Бронь</th><th>Заявка</th><th>Рейс</th><th>Срок</th><th>Статус</th></tr></thead><tbody>${bk || '<tr><td colspan="5">Броней нет</td></tr>'}</tbody></table></div>`;
}

// ---------- dispatcher queue ----------
function proposalCard(p, ev) {
  const opt = p.option;
  const onTime = opt && opt.delivery_ready <= p.requested_by_utc;
  let box = "";
  if (!opt) {
    box = `<div class="badbox">Подтверждённого варианта выдачи сейчас нет.<br>Причина: ${esc(p.conflict_reason || "—")}</div>`;
  } else if (onTime) {
    box = `<div class="explain">План: ${esc(opt.kind === "reserve" ? "воздушный резерв" : "штатный рейс")} ${esc(opt.slot_id)} · вылет ${hhmm(opt.departure)}Z · выдача ${hhmm(opt.delivery_ready)}Z${opt.reserve_cost_rub ? ` · резерв ${opt.reserve_cost_rub} ₽` : ""}</div>`;
  } else {
    box = `<div class="warnbox">Запрошенный срок ${hhmm(p.requested_by_utc)}Z недостижим. Ближайший выполнимый: ${hhmm(opt.delivery_ready)}Z (${esc(opt.slot_id)}).<br>Причина: ${esc(p.conflict_reason || "закрытие сектора")}</div>`;
  }
  const actions = opt ? `<div class="row">
      <button class="btn-acc" onclick="acceptProposal('${esc(p.request_id)}')">Зафиксировать срок</button>
    </div>` : "";
  return `<div class="card">
    <h3>${esc(p.request_id)} → ${hhmm(p.proposed_by_utc)}Z ${onTime ? '<span class="status-chip chip-ok">в срок</span>' : '<span class="status-chip chip-warn">перенос</span>'}</h3>
    <div class="kv">
      <span class="k">Запрос поставщика</span><span>выдача до ${hhmm(p.requested_by_utc)}Z (исходный, сохранён)</span>
    </div>
    ${box}${actions}
  </div>`;
}

async function acceptProposal(rid) {
  try {
    const res = await post(`/api/book/${rid}`, {});
    if (!res.ok) {
      alert("Фиксация отклонена (HTTP " + res.http_status + "): " + (res.reason || ""));
    } else if (res.replay) {
      console.info("Повтор запроса вернул прежний результат:", res.booking_id);
    }
  } catch (error) { return fail(error); }
  refreshAll().catch(fail);
}

function renderQueue() {
  const q = el("queue");
  if (!S.plan) { q.innerHTML = "<p>Нет расчёта.</p>"; return; }
  const sim = `<div class="card"><small>Операторские события, брони и эффект в демо — <b>симуляция</b>. Ревизия <span class="mono">${esc(S.plan.revision)}</span>, оценка на ${hhmm(S.plan.evaluated_at_utc)}Z, правила ${esc(S.plan.rules_version)}.</small></div>`;
  const branchNote = `<div class="card"><h3>Ветка: ${esc(S.state.branch_label)}</h3></div>`;
  const jf = (S.plan.joint_feasibility || []).map(n => `<div class="explain">Совместимость веток: ${esc(n)}</div>`).join("");
  const cl = (S.plan.closure.proposals || []).map(p => proposalCard(p, S.plan.closure)).join("");
  const notes = (S.plan.closure.notes || []).slice(1).map(n => `<div class="explain">${esc(n)}</div>`).join("");
  const strategies = S.plan.strategies ? Object.entries(S.plan.strategies).map(([branch, c]) => {
    const row = (label, m) => `<tr><td>${label}</td><td>${m.requested_met}/${m.requests}</td><td>${m.accepted_met}</td><td>${m.delay_min} мин</td><td>${m.reserve_cost_rub} ₽</td><td>${m.unserved.join(", ") || "—"}</td></tr>`;
    return `<div class="card"><h3>Сравнение стратегий: ${esc(branch === "baseline" ? "штатная" : "закрытие")}</h3>
      <table class="mono"><tr><th>Стратегия</th><th>Исходные</th><th>Принятые</th><th>Задержка</th><th>Резерв</th><th>Без рейса</th></tr>
      ${row("Планировщик", c.ours)}${row("Ближайший дедлайн → ранний рейс", c.reference)}</table></div>`;
  }).join("") : "";
  const extra = `<div class="card"><h3>Что даст дополнительное воздушное окно?</h3>
    <div class="row"><input id="extraTime" type="time" value="08:58">
    <button id="extraRun">Рассчитать на копии</button></div>
    <div id="extraResult"></div></div>`;
  q.innerHTML = branchNote + sim + cl + jf + notes + strategies;
  el("queue").insertAdjacentHTML("beforeend", extra);
  el("extraRun").onclick = () => runExtraWindow(el("extraTime").value);
}

async function runExtraWindow(departure) {
  const out = el("extraResult");
  out.textContent = "Расчёт…";
  try {
    const r = await post("/api/plan/extra-window/" + encodeURIComponent(departure));
    if (!r.ok) throw new Error(r.reason || "Расчёт недоступен");
    const rows = Object.entries(r.after).map(([rid, at]) =>
      `<li>${esc(rid)}: ${hhmm(r.before[rid])}Z → ${hhmm(at)}Z${r.winning_requests.includes(rid) ? " (выигрыш)" : ""}</li>`).join("");
    out.innerHTML = `<div class="explain">Вылет ${hhmm(r.trial_departure)}Z · выдача ${hhmm(r.delivery_ready)}Z · подтвердить до ${hhmm(r.confirm_before_utc)}Z</div>
      <div class="kv"><span class="k">Исходных сроков сохранено</span><span>${r.after_metrics.requested_kept}</span>
      <span class="k">Принятых сроков сохранено</span><span>${r.after_metrics.accepted_kept}</span>
      <span class="k">Стоимость резерва</span><span>${r.after_metrics.reserve_cost_rub} ₽</span></div>
      <ul class="mono">${rows}</ul>
      <small>Пробный расчёт не изменяет записи демо.</small>`;
  } catch (error) { out.textContent = error.message; }
}

// ---------- supplier cabinet ----------
async function renderSupplier() {
  const sp = el("supplier");
  const st = await api("/api/requests");
  if (!st.ok) throw new Error(st.detail || "Кабинет недоступен");
  S.clock = st.clock;
  const reqs = st.requests || [];
  if (!reqs.length) { sp.innerHTML = "<p>Нет заявок поставщика.</p>"; return; }
  const cards = [];
  for (const r of reqs) {
    const det = await api(`/api/requests/${r.id}`);
    const evs = det.cabinet_events || [];
    const hist = (r.history || []).map(h => `<li>${hhmm(h.at)}Z — ${esc(h.what)}</li>`).join("");
    const evHtml = evs.map(e => `<li>${hhmm(e.at_utc)}Z — ${esc(e.message)}</li>`).join("");
    const proposed = (S.plan && S.plan.closure.proposals || []).find(p => p.request_id === r.id);
    const edit = location.pathname === "/supplier" && !det.accepted_deadline_utc
      ? `<button type="button" class="req-edit" data-edit="${esc(r.id)}">Изменить параметры</button>` : "";
    const reached = { submitted: 1, proposed: 2, accepted: 3, rescheduled: 3, at_risk: 3, conflict: 3 }[r.status] || 1;
    const stepCls = i => (i < reached ? "done" : i === reached ? (["at_risk", "conflict"].includes(r.status) ? "warn" : "done") : "");
    const stepper = `<div class="stepper" aria-label="Ход выполнения заявки">
      <span class="step ${stepCls(1)}"><span class="dot">${stepCls(1) ? "✓" : "1"}</span>Заявка создана</span><span class="bar"></span>
      <span class="step ${stepCls(2)}"><span class="dot">${stepCls(2) ? "✓" : "2"}</span>Срок предложен</span><span class="bar"></span>
      <span class="step ${stepCls(3)}"><span class="dot">${stepCls(3) === "warn" ? "!" : stepCls(3) ? "✓" : "3"}</span>Срок зафиксирован</span></div>`;
    cards.push(`<div class="card">${edit}
      <h3>${esc(r.label || r.id)} (${(r.mass_g / 1000).toFixed(1)} кг) ${chip(r.status)}</h3>
      ${stepper}
      <div class="kv">
        <span class="k">Исходный запрос</span><span>выдача до ${hhmm(r.requested_by_utc)}Z</span>
        <span class="k">Готовность груза</span><span>${hhmm(r.ready_at_utc)}Z</span>
        <span class="k">Предложенный срок</span><span>${proposed ? hhmm(proposed.proposed_by_utc) + "Z" : "—"}</span>
        <span class="k">Принятый срок</span><span>${det.accepted_deadline_utc ? hhmm(det.accepted_deadline_utc) + "Z" : (proposed && proposed.option ? "ожидает фиксации" : "—")}</span>
      </div>
      ${proposed && proposed.option ? `<div class="explain">${esc(proposed.option.explain)}${proposed.conflict_reason ? `<br>Причина: ${esc(proposed.conflict_reason)}` : ""}</div>` : ""}
      ${hist ? `<small>История:</small><ul class="timeline mono">${hist}</ul>` : ""}
      ${evHtml ? `<small>События кабинета:</small><ul class="timeline mono">${evHtml}</ul>` : ""}
    </div>`);
  }
  sp.innerHTML = (IS_SUPPLIER ? `<div class="section-title">Мои заявки и отслеживание доставки</div>` : "") +
    `<div class="card"><small>Кабинет поставщика (локальная тестовая роль). Права проверяются на сервере: доступны только его заявки.</small></div>` + cards.join("");
}

// ---------- layers ----------
function renderLayers() {
  const sp = el("layers");
  const md = S.mapData;
  const src = (md.sources || []).map(s => `<div class="card"><h3>${esc(s.title)}</h3>
    <div class="kv"><span class="k">Тип</span><span>${esc(s.kind)}</span>
    <span class="k">Происхождение</span><span>${esc(s.origin)}</span>
    ${s.coverage_note ? `<span class="k">Покрытие</span><span>${esc(s.coverage_note)}</span>` : ""}</div></div>`).join("");
  const kp = md.kp && md.kp.latest ? `<div class="card"><h3>Геомагнитная обстановка (Kp, NOAA)</h3>
    <div class="kv"><span class="k">Последний Kp</span><span>${md.kp.latest.kp} (${esc(md.kp.latest.time_tag)})${md.kp.stale ? " · снимок устарел, только контекст" : ""}</span></div>
    <div class="explain">Индекс Kp — контекст среды (слои можно подключать отдельно). Навигационное состояние определяется отдельными операторскими данными.</div></div>` : "";
  const elev = md.elevation_profiles ? Object.entries(md.elevation_profiles.profiles).map(([k, pts]) =>
    `<div class="card"><h3>Рельеф: ${esc(k)}</h3><div class="mono">${pts.map(p => p.elev_m).join(", ")} м</div>
     <small>${esc(md.elevation_profiles.source)}</small></div>`).join("") : "";
  const missing = [];
  if (!md.kp?.latest) missing.push("Kp");
  if (!md.features.some(f => f.properties.layer === "metar")) missing.push("METAR");
  if (!md.elevation_profiles) missing.push("профиль рельефа");
  const gaps = missing.length ? '<p role="status">Нет данных: ' + missing.join(", ") + '</p>' : "";
  sp.innerHTML = gaps + kp + elev + `<h3 style="margin-left:2px">Источники данных</h3>` + src;
}

// ---------- map ----------
function renderMap() {
  const md = S.mapData;
  if (!S.map) initMap();
  const map = S.map;
  const fc = { type: "FeatureCollection", features: md.features };
  if (map.getSource("demo")) map.getSource("demo").setData(fc); else map.once("load", () => map.getSource("demo").setData(fc));
  if (!map._layerHooksInstalled) {
    map.on("click", "sectorFill", e => showSectorPopup(e.features[0].properties, e.lngLat));
    map.on("click", "routeLines", e => showRoutePopup(e.features[0].properties, e.lngLat));
    map.on("click", "metarPts", e => showMetarPopup(e.features[0].properties, e.lngLat));
    map.on("mouseenter", "routeLines", () => map.getCanvas().style.cursor = "pointer");
    map.on("mouseleave", "routeLines", () => map.getCanvas().style.cursor = "");
    map._layerHooksInstalled = true;
  }
  // цвет маршрутов по состоянию
  if (map.getLayer("routeLines")) map.setPaintProperty("routeLines", "line-color",
    ["case", ["get", "blocked"], "#c3283a", "#138a52"]);
}

function initMap() {
  const map = new maplibregl.Map({
    container: "map",
    style: { version: 8, sources: {},
      glyphs: location.origin + "/static/fonts/{fontstack}/{range}.pbf",  // локальные глифы Noto Sans (кириллица)
      layers: [{ id: "bg", type: "background", paint: { "background-color": "#dfe8f4" } }]},
    center: [37.72, 55.46], zoom: 10.2,
  });
  S.map = map;
  const FONT = ["KlokanTech Noto Sans Regular"];
  map.on("load", () => {
    map.addSource("demo", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    map.addLayer({ id: "sectorFill", type: "fill", source: "demo",
      filter: ["==", ["get", "layer"], "weather_sector"],
      paint: { "fill-color": ["case", ["get", "confirmed_closure"], "#c3283a", ["get", "predicted_closure"], "#e0a100", "#1c5df0"],
               "fill-opacity": 0.2 } });
    map.addLayer({ id: "sectorLine", type: "line", source: "demo",
      filter: ["==", ["get", "layer"], "weather_sector"],
      paint: { "line-color": ["case", ["get", "confirmed_closure"], "#c3283a", ["get", "predicted_closure"], "#a96300", "#1c5df0"],
               "line-width": 2, "line-dasharray": [2, 2] } });
    map.addLayer({ id: "routeCasing", type: "line", source: "demo",
      filter: ["==", ["get", "layer"], "route"],
      paint: { "line-color": "#ffffff", "line-width": 8, "line-opacity": 0.9 } });
    map.addLayer({ id: "routeLines", type: "line", source: "demo",
      filter: ["==", ["get", "layer"], "route"],
      paint: { "line-color": ["case", ["get", "blocked"], "#c3283a", "#138a52"], "line-width": 4 } });
    map.addLayer({ id: "routeBlockedStripe", type: "line", source: "demo",
      filter: ["all", ["==", ["get", "layer"], "route"], ["==", ["get", "blocked"], true]],
      paint: { "line-color": "#ffffff", "line-width": 2, "line-dasharray": [2, 2] } });
    map.addLayer({ id: "routeLabels", type: "symbol", source: "demo",
      filter: ["==", ["get", "layer"], "route"],
      layout: { "symbol-placement": "line-center", "text-field": ["get", "id"], "text-font": FONT, "text-size": 12 },
      paint: { "text-color": "#0a1f44", "text-halo-color": "#ffffff", "text-halo-width": 2 } });
    map.addLayer({ id: "sectorLabels", type: "symbol", source: "demo",
      filter: ["==", ["get", "layer"], "weather_sector"],
      layout: { "text-field": ["concat", "сектор ", ["get", "id"]], "text-font": FONT, "text-size": 13 },
      paint: { "text-color": "#46567a", "text-halo-color": "#ffffff", "text-halo-width": 2 } });
    map.addLayer({ id: "windPts", type: "symbol", source: "demo",
      filter: ["==", ["get", "layer"], "wind"],
      layout: { "text-field": ["concat", "→ ", ["get", "ms"], " м/с"],
                "text-font": FONT,
                "text-size": 13, "text-allow-overlap": true },
      paint: { "text-color": "#0a1f44", "text-halo-color": "#ffffff", "text-halo-width": 2 } });
    map.addLayer({ id: "metarPts", type: "circle", source: "demo",
      filter: ["==", ["get", "layer"], "metar"],
      paint: { "circle-radius": 7, "circle-color": "#1c5df0", "circle-stroke-color": "#fff", "circle-stroke-width": 2 } });
    const lg = document.createElement("div");
    lg.className = "legend";
    lg.innerHTML = `<b>Слои карты</b><br>
      <span style="color:#1c5df0">■</span> сектор в норме · <span style="color:#a96300">■</span> прогноз закрытия · <span style="color:#c3283a">■</span> закрытие подтверждено<br>
      <span style="color:#138a52">━</span> маршрут доступен · <span style="color:#c3283a">╍</span> маршрут закрыт (пунктир)<br>
      <span style="color:#1c5df0">●</span> METAR (открытые данные) · → ветер, м/с`;
    map.getContainer().appendChild(lg);
  });
}

function showSectorPopup(p, lngLat) {
  const html = `<b>${esc(p.name)}</b><br>
    Статус: ${p.confirmed_closure === true || p.confirmed_closure === "true" ? "подтверждённое закрытие (операторское решение)" :
      (p.predicted_closure === true || p.predicted_closure === "true" ? "прогноз закрытия — нужна сверка" : "нет ограничений")}<br>
    Затронутые рейсы: ${esc(String(p.affected_routes))}<br>
    Заявки: ${esc(String(p.affected_requests))}<br>
    <small>Источник: ${esc(p.source)}</small>`;
  new maplibregl.Popup().setLngLat(lngLat).setHTML(html).addTo(S.map);
}

function showRoutePopup(p, lngLat) {
  const html = `<b>${esc(p.name)}</b><br>
    ${esc(p.craft_id)} · ${esc(p.distance_km)} км · ${esc(p.duration_min)} мин<br>
    Окно вылета: ${esc(p.window)}<br>
    Секторы: ${esc(String(p.sectors))}<br>
    ${p.blocked === true || p.blocked === "true" ? '<span style="color:#e05656">Закрыт: подтверждённое закрытие сектора</span>' : '<span style="color:#37b26c">Доступен</span>'}<br>
    <small>Источник: ${esc(p.source)}</small>`;
  new maplibregl.Popup().setLngLat(lngLat).setHTML(html).addTo(S.map);
}

function showMetarPopup(p, lngLat) {
  const html = `<b>METAR ${esc(p.station)}</b> (${esc(p.name)})<br>
    Время наблюдения: ${esc(p.obs_time_utc)}<br>
    Ветер: ${esc(p.wind)} · видимость ${esc(String(p.visibility_m))} м · ${esc(p.wx || "—")}<br>
    Качество: ${esc(p.quality)} · пропуски: ${esc(p.gaps || "нет")}<br>
    <span class="mono">${esc(p.raw)}</span><br>
    <small>Источник: ${esc(p.source)}</small>`;
  new maplibregl.Popup().setLngLat(lngLat).setHTML(html).addTo(S.map);
}

// ---------- controls ----------
el("branch").addEventListener("change", async e => {
  try { await post(`/api/demo/branch/${e.target.value}`); } catch (error) { return fail(error); }
  refreshAll().catch(fail);
});
el("setClock").addEventListener("click", async () => {
  try { await post(`/api/demo/clock/${el("clock").value}`); } catch (error) { return fail(error); }
  refreshAll().catch(fail);
});
el("reset").addEventListener("click", async () => {
  try { await post(`/api/demo/reset?branch=${el("branch").value}`); } catch (error) { return fail(error); }
  refreshAll().catch(fail);
});

el("supplier").addEventListener("click", async event => {
  const id = event.target.closest("[data-edit]")?.dataset.edit;
  if (!id) return;
  const detail = await api("/api/requests/" + encodeURIComponent(id));
  if (!detail.ok) { el("feedback").textContent = detail.detail; return; }
  const form = el("order");
  const req = detail.request;
  for (const key of ["label", "mass_g", "pickup_site_id", "drop_site_id"]) form.elements[key].value = req[key];
  form.elements.ready.value = hhmm(req.ready_at_utc);
  form.elements.due.value = hhmm(req.requested_by_utc);
  form.dataset.edit = id;
  form.querySelector("button").textContent = "Сохранить и пересчитать";
  form.elements.label.focus();
});
el("order").onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button");
  button.disabled = true;
  el("feedback").classList.remove("is-error");
  el("feedback").textContent = "Сохранение…";
  try {
    const {ready, due, ...data} = Object.fromEntries(new FormData(form));
    const day = S.clock.slice(0, 10) + "T";
    const payload = {...data, mass_g: Number(data.mass_g),
      ready_at_utc: day + ready + ":00Z", requested_by_utc: day + due + ":00Z"};
    const id = form.dataset.edit;
    const result = id ? await api("/api/requests/" + encodeURIComponent(id), {
      method: "PATCH", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)
    }) : await post("/api/requests", payload);
    if (!result.ok) throw new Error(result.detail || "Ошибка создания заявки");
    await renderSupplier();
    delete form.dataset.edit;
    button.textContent = "Создать заявку";
    form.reset();
    el("feedback").textContent = id ? "Срок после перерасчёта при закрытии сектора: " +
      (result.proposals.closure?.option ? hhmm(result.proposals.closure.proposed_by_utc) + " UTC" : "нет доступного рейса")
      : "Создана заявка " + result.request.id;
  } catch (error) { fail(error); }
  finally { button.disabled = false; }
};
refreshAll().catch(fail);
