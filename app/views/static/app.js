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
function fail(error) { el("feedback").textContent = error.message; }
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
  if (location.pathname === "/supplier") {
    document.querySelector('[data-tab="supplier"]')?.click();
    el("order").hidden = false;
    document.querySelector(".controls").hidden = true;
    document.querySelector("nav").hidden = true;
    el("map").hidden = true;
    return renderSupplier();
  }
  const [state, mapData] = await Promise.all([api("/api/demo/state"), api("/api/map/data")]);
  if (!state.clock || !state.branch) throw new Error(state.detail || "Некорректный ответ /api/demo/state");
  S.state = state; S.mapData = mapData;
  S.branch = state.branch; S.clock = state.clock;
  el("branch").value = S.branch;
  el("clock").value = S.clock.slice(11, 16);
  const plan = await post("/api/plan");
  S.plan = plan;
  renderQueue(); renderSupplier(); renderLayers(); renderMap();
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
      ? `<button type="button" data-edit="${esc(r.id)}">Изменить параметры</button>` : "";
    cards.push(`<div class="card">${edit}
      <h3>${esc(r.label || r.id)} (${(r.mass_g / 1000).toFixed(1)} кг) ${chip(r.status)}</h3>
      <div class="kv">
        <span class="k">Исходный запрос</span><span>выдача до ${hhmm(r.requested_by_utc)}Z</span>
        <span class="k">Готовность груза</span><span>${hhmm(r.ready_at_utc)}Z</span>
        <span class="k">Предложенный срок</span><span>${proposed ? hhmm(proposed.proposed_by_utc) + "Z" : "—"}</span>
        <span class="k">Принятый срок</span><span>${det.accepted_deadline_utc ? hhmm(det.accepted_deadline_utc) + "Z" : (proposed && proposed.option ? "ожидает фиксации" : "—")}</span>
      </div>
      ${proposed && proposed.option ? `<div class="explain">${esc(proposed.option.explain)}${proposed.conflict_reason ? `<br>Причина: ${esc(proposed.conflict_reason)}` : ""}</div>` : ""}
      ${hist ? `<small>История:</small><ul class="mono">${hist}</ul>` : ""}
      ${evHtml ? `<small>События кабинета:</small><ul class="mono">${evHtml}</ul>` : ""}
    </div>`);
  }
  sp.innerHTML = `<div class="card"><small>Кабинет поставщика (локальная тестовая роль). Права проверяются на сервере: доступны только его заявки.</small></div>` + cards.join("");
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
    ["case", ["get", "blocked"], "#e05656", "#37b26c"]);
}

function initMap() {
  const map = new maplibregl.Map({
    container: "map",
    style: { version: 8, sources: {},
      glyphs: location.origin + "/static/fonts/{fontstack}/{range}.pbf",  // локальные глифы Noto Sans (кириллица)
      layers: [{ id: "bg", type: "background", paint: { "background-color": "#12202e" } }]},
    center: [37.72, 55.46], zoom: 10.2,
  });
  S.map = map;
  map.on("load", () => {
    map.addSource("demo", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    map.addLayer({ id: "sectorFill", type: "fill", source: "demo",
      filter: ["==", ["get", "layer"], "weather_sector"],
      paint: { "fill-color": ["case", ["get", "confirmed_closure"], "#e05656", ["get", "predicted_closure"], "#e2a33c", "#3a7ca5"],
               "fill-opacity": 0.22 } });
    map.addLayer({ id: "sectorLine", type: "line", source: "demo",
      filter: ["==", ["get", "layer"], "weather_sector"],
      paint: { "line-color": "#7fb3d5", "line-width": 1.5, "line-dasharray": [2, 2] } });
    map.addLayer({ id: "routeLines", type: "line", source: "demo",
      filter: ["==", ["get", "layer"], "route"],
      paint: { "line-color": ["case", ["get", "blocked"], "#e05656", "#37b26c"], "line-width": 3.5 } });
    map.addLayer({ id: "windPts", type: "symbol", source: "demo",
      filter: ["==", ["get", "layer"], "wind"],
      layout: { "text-field": ["concat", "→ ", ["get", "ms"], " м/с"],
                "text-font": ["KlokanTech Noto Sans Regular"],
                "text-size": 12, "text-allow-overlap": true },
      paint: { "text-color": "#b9d7f5" } });
    map.addLayer({ id: "metarPts", type: "circle", source: "demo",
      filter: ["==", ["get", "layer"], "metar"],
      paint: { "circle-radius": 6, "circle-color": "#4f9cf9", "circle-stroke-color": "#fff", "circle-stroke-width": 1.5 } });
    const lg = document.createElement("div");
    lg.className = "legend";
    lg.innerHTML = `<b>Слои</b><br>▲ сектор: синий — норма, янтарный — прогноз, красный — подтверждено<br>▬ маршрут: зелёный — доступен, красный — закрыт<br>● METAR (открытые данные, реальная география/время) · → ветер`;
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
  } catch (error) { el("feedback").textContent = error.message; }
  finally { button.disabled = false; }
};
refreshAll().catch(fail);
