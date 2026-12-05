/* BAS AeroLogistics MVP — frontend logic.
   Итоговые сроки и цифры приходят из API (вычисляются планировщиком), не прошиты в UI. */
"use strict";

const S = { branch: "closure_0810", clock: "08:05", plan: null, mapData: null, state: null, map: null };
let planView = "closure";

function el(id) { return document.getElementById(id); }
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function hhmm(iso) { return iso ? iso.slice(11, 16) : "—"; }
async function api(path, opts) { const r = await fetch(path, opts); return r.json(); }
async function post(path, body) {
  return api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
}

// ---------- tabs ----------
document.querySelectorAll(".tab").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach(x => {
    x.classList.toggle("active", x === b);
    x.setAttribute("aria-pressed", String(x === b));
  });
  document.querySelectorAll(".tab-page").forEach(x => x.classList.remove("active"));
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
    el("pageTitle").textContent = "Кабинет поставщика";
    el("dispatcherTools").hidden = true;
    document.querySelector("nav").hidden = true;
    el("mapPanel").hidden = true;
    return renderSupplier();
  }
  const [state, mapData] = await Promise.all([api("/api/demo/state"), api("/api/map/data")]);
  S.state = state; S.mapData = mapData;
  S.branch = state.branch; S.clock = state.clock;
  el("branch").value = S.branch;
  el("clock").value = S.clock.slice(11, 16);
  const plan = await post("/api/plan");
  S.plan = plan;
  el("scenarioTime").textContent = hhmm(plan.evaluated_at_utc);
  renderPlan(); renderLayers(); renderMap();
  await renderSupplier();
}

function renderPlan() {
  const metrics = S.plan.strategies[planView].ours;
  el("total").textContent = metrics.requests;
  el("onTime").textContent = metrics.requested_met + " / " + metrics.requests;
  el("delay").innerHTML = esc(metrics.delay_min) + "<small>мин</small>";
  el("cost").innerHTML = esc(metrics.reserve_cost_rub.toLocaleString("ru-RU")) + "<small>₽</small>";
  document.querySelectorAll("[data-plan]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.plan === planView));
  });
  renderQueue();
}

// ---------- dispatcher queue ----------
function proposalCard(p) {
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
  const actions = opt && planView === "closure" ? `<div class="row">
      <button class="btn-acc" data-book="${esc(p.request_id)}">Зафиксировать срок</button>
    </div>` : "";
  return `<div class="card">
    <h3>${esc(p.request_id)} · ${opt ? hhmm(p.proposed_by_utc) + " UTC" : "без рейса"} ${opt ? (onTime ? '<span class="status-chip chip-ok">в срок</span>' : '<span class="status-chip chip-warn">перенос</span>') : '<span class="status-chip chip-bad">конфликт</span>'}</h3>
    <div class="kv">
      <span class="k">Запрос поставщика</span><span>выдача до ${hhmm(p.requested_by_utc)}Z (исходный, сохранён)</span>
    </div>
    ${box}${actions}
  </div>`;
}

async function acceptProposal(rid) {
  const proposal = S.plan.closure.proposals.find(item => item.request_id === rid);
  const res = await post("/api/book/" + encodeURIComponent(rid), {proposal, revision: S.plan.closure.revision});
  if (!res.ok) {
    alert("Фиксация отклонена (HTTP " + res.http_status + "): " + (res.reason || ""));
  } else if (res.replay) {
    console.info("Повтор запроса вернул прежний результат:", res.booking_id);
  }
  await refreshAll();
}

function renderQueue() {
  const q = el("queue");
  if (!S.plan) { q.innerHTML = "<p>Нет расчёта.</p>"; return; }
  const sim = `<details><summary>Параметры расчёта</summary>Симуляция · ${esc(S.state.branch_label)}<br>Ревизия ${esc(S.plan.revision)} · правила ${esc(S.plan.rules_version)}</details>`;
  const jf = (S.plan.joint_feasibility || []).map(n => `<div class="explain">Совместимость веток: ${esc(n)}</div>`).join("");
  const selected = S.plan[planView];
  const cl = selected.proposals.map(proposalCard).join("") || "<p>Нет новых предложений.</p>";
  const notes = (selected.notes || []).slice(1).map(n => `<div class="explain">${esc(n)}</div>`).join("");
  const strategies = S.plan.strategies ? Object.entries(S.plan.strategies).map(([branch, c]) => {
    const row = (label, m) => `<tr><td>${label}</td><td>${m.requested_met}/${m.requests}</td><td>${m.accepted_met}</td><td>${m.delay_min} мин</td><td>${m.reserve_cost_rub} ₽</td><td>${m.unserved.join(", ") || "—"}</td></tr>`;
    return `<div class="card"><h3>Сравнение стратегий: ${esc(branch === "baseline" ? "штатная" : "закрытие")}</h3>
      <div class="table-scroll"><table><tr><th>Стратегия</th><th>Исходные</th><th>Принятые</th><th>Задержка</th><th>Резерв</th><th>Без рейса</th></tr>
      ${row("Планировщик", c.ours)}${row("Ближайший дедлайн → ранний рейс", c.reference)}</table></div></div>`;
  }).join("") : "";
  const extra = `<div class="card"><h3>Что даст дополнительное воздушное окно?</h3>
    <div class="row"><input id="extraTime" aria-label="Вылет дополнительного рейса, UTC" type="time" value="08:58">
    <button id="extraRun">Рассчитать на копии</button></div>
    <div id="extraResult"></div></div>`;
  q.innerHTML = "<h2>План выдачи</h2>" + cl + jf + notes + sim + strategies;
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
  el("scenarioTime").textContent = hhmm(st.clock);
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
  sp.innerHTML = `<h2>${location.pathname === "/supplier" ? "Мои заявки" : "Заявки поставщиков"}</h2>` + cards.join("");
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
  el("sectorStatus").textContent = md.features.filter(f => f.properties.layer === "weather_sector")
    .map(({properties: p}) => p.id + " · " + (p.confirmed_closure ? "закрыт" : p.predicted_closure ? "прогноз закрытия" : "открыт")).join(", ") || "Погодный сектор";
  if (!S.map) {
    try { initMap(); }
    catch {
      const routes = md.features.filter(f => f.properties.layer === "route");
      el("map").innerHTML = '<div class="map-fallback"><b>Карта недоступна в этом браузере</b><ul>' +
        routes.map(({properties: p}) => `<li>${esc(p.name)} · ${p.blocked ? "закрыт" : "доступен"}</li>`).join("") + '</ul></div>';
      return;
    }
  }
  const map = S.map;
  // MapLibre expects closed GeoJSON rings. Some snapshots omit the repeated vertex.
  const features = md.features.map(feature => {
    const geometry = feature.geometry;
    if (geometry.type !== "Polygon") return feature;
    const coordinates = geometry.coordinates.map(ring => {
      if (!ring.length || ring[0].join(",") === ring[ring.length - 1].join(",")) return ring;
      return [...ring, ring[0]];
    });
    return {...feature, geometry: {...geometry, coordinates}};
  });
  const fc = { type: "FeatureCollection", features };
  if (map.getSource("demo")) map.getSource("demo").setData(fc); else map.once("load", () => map.getSource("demo").setData(fc));
  if (!map._layerHooksInstalled) {
    map.on("click", "sectorFill", e => showSectorPopup(e.features[0].properties, e.lngLat));
    map.on("click", "routeLines", e => showRoutePopup(e.features[0].properties, e.lngLat));
    map.on("click", "metarPts", e => showMetarPopup(e.features[0].properties, e.lngLat));
    map.on("mouseenter", "routeLines", () => map.getCanvas().style.cursor = "pointer");
    map.on("mouseleave", "routeLines", () => map.getCanvas().style.cursor = "");
    map._layerHooksInstalled = true;
  }
  for (const marker of S.labels || []) marker.remove();
  S.labels = [];
  const locations = new Map();
  for (const {properties, geometry} of md.features) {
    if (properties.layer === "route") {
      const coordinates = geometry.coordinates;
      locations.set(coordinates[0].join(","), {at: coordinates[0], label: "Отправление"});
      const end = coordinates[coordinates.length - 1];
      locations.set(end.join(","), {at: end, label: "Выдача"});
    } else if (properties.layer === "wind") {
      locations.set("wind-" + properties.sector, {at: geometry.coordinates, label: properties.sector + " · " + properties.deg + "° · " + properties.ms + " м/с"});
    }
  }
  for (const {at, label} of locations.values()) {
    const tag = document.createElement("span");
    tag.className = "map-label";
    tag.textContent = label;
    S.labels.push(new maplibregl.Marker({element: tag, anchor: "bottom", offset: [0, -5]}).setLngLat(at).addTo(map));
  }
}

function initMap() {
  const map = new maplibregl.Map({
    container: "map",
    style: { version: 8, sources: {}, layers: [
      { id: "bg", type: "background", paint: { "background-color": "#112a40" } }]},
    center: [37.72, 55.46], zoom: 9,
  });
  S.map = map;
  map.addControl(new maplibregl.NavigationControl({showCompass: false}));
  const bounds = new maplibregl.LngLatBounds();
  for (const feature of S.mapData.features) {
    if (feature.properties.layer === "route") feature.geometry.coordinates.forEach(point => bounds.extend(point));
  }
  if (!bounds.isEmpty()) map.fitBounds(bounds, {padding: 55, duration: 0, maxZoom: 12});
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
      paint: { "line-color": ["case", ["get", "blocked"], "#ff7780", "#55dec0"], "line-width": 4 } });
    map.addLayer({ id: "metarPts", type: "circle", source: "demo",
      filter: ["==", ["get", "layer"], "metar"],
      paint: { "circle-radius": 6, "circle-color": "#4f9cf9", "circle-stroke-color": "#fff", "circle-stroke-width": 1.5 } });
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
document.querySelector(".plan-switch").addEventListener("click", event => {
  const button = event.target.closest("[data-plan]");
  if (!button || !S.plan) return;
  planView = button.dataset.plan;
  renderPlan();
  document.querySelector('[data-tab="queue"]').click();
});
el("queue").addEventListener("click", async event => {
  const button = event.target.closest("[data-book]");
  if (!button) return;
  button.disabled = true;
  try { await acceptProposal(button.dataset.book); }
  catch (error) { el("feedback").textContent = error.message; }
  finally { button.disabled = false; }
});
el("branch").addEventListener("change", async e => {
  await post(`/api/demo/branch/${e.target.value}`);
  refreshAll();
});
el("setClock").addEventListener("click", async () => {
  if (!el("clock").reportValidity()) return;
  await post(`/api/demo/clock/${el("clock").value}`);
  refreshAll();
});
el("reset").addEventListener("click", async () => {
  await post(`/api/demo/reset?branch=${el("branch").value}`);
  refreshAll();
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
  el("formTitle").textContent = "Изменение заявки";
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
    el("formTitle").textContent = "Новая заявка";
    button.textContent = "Создать заявку";
    form.reset();
    el("feedback").textContent = id ? "Срок после перерасчёта при закрытии сектора: " +
      (result.proposals.closure?.option ? hhmm(result.proposals.closure.proposed_by_utc) + " UTC" : "нет доступного рейса")
      : "Создана заявка " + result.request.id;
  } catch (error) { el("feedback").textContent = error.message; }
  finally { button.disabled = false; }
};
refreshAll().catch(error => { el("feedback").textContent = error.message; });
