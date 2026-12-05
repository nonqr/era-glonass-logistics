const labels = {
  as_scheduled: ["Вылет по плану", "Исходный слот отправления"],
  delay: ["Перенос", "Через час, повтор через два часа от исходного слота"],
  reserve: ["Наземный резерв", "Поездка с ожиданием машины"],
};
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat("ru-RU", { style: "percent", maximumFractionDigits: 1 });
const datetime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Asia/Yakutsk",
});
const element = id => document.getElementById(id);
const set = (id, value) => { element(id).textContent = value; };
const format = (value, unit) => `${number.format(value)} ${unit}`;
const riskValue = value => {
  if (value > .999) return "> 99,9 %";
  if (value < .001) return "< 0,1 %";
  return percent.format(value);
};
let requestId = 0;

async function load(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`Сервер вернул HTTP ${response.status}.`);
  return response.json();
}

function showScore(result) {
  const direction = result.headwind_ms >= 0 ? "встречный" : "попутный";
  set("temperature", format(result.temperature_c, "°C"));
  set("gust", format(result.gust_ms, "м/с"));
  set("headwind", `${format(Math.abs(result.headwind_ms), "м/с")} · ${direction}`);
  set("payload", format(result.payload_kg, "кг"));
  set("forecast-source", `Архив IFS · выпуск ${datetime.format(new Date(result.forecast_issue_utc))} · вылет ${datetime.format(new Date(result.planned_departure_utc))} по Якутску`);
  element("weather").hidden = false;

  const cards = result.options.map(option => {
    const card = element("option-template").content.firstElementChild.cloneNode(true);
    const [title, description] = labels[option.action];
    const probability = option.late_probability;
    card.dataset.risk = probability >= .7 ? "high" : probability >= .3 ? "medium" : "low";
    card.querySelector("h3").textContent = title;
    card.querySelector(".option-description").textContent = description;
    card.querySelector(".risk-value").textContent = riskValue(probability);
    card.querySelector("meter").value = probability;
    card.querySelector(".duration").textContent = format(option.duration_min_if_completed, "мин");
    card.querySelector(".energy").textContent = option.energy_wh_if_flown === null
      ? "—" : format(option.energy_wh_if_flown, "Вт·ч");
    return card;
  });
  element("comparison").replaceChildren(...cards);
}

async function refresh(useEditedDeadline = false) {
  const id = ++requestId;
  const status = element("status");
  status.dataset.error = "false";
  status.textContent = "Расчёт…";
  element("calculate").disabled = true;
  const suffix = useEditedDeadline ? `?deadline_min=${encodeURIComponent(element("deadline").value)}` : "";
  try {
    const result = await load(`/arcticrisk/cases/${encodeURIComponent(element("episode").value)}${suffix}`);
    if (id !== requestId) return;
    if (!useEditedDeadline) element("deadline").value = result.original_deadline_min.toFixed(1);
    showScore(result);
    status.textContent = `Расчёт готов. До дедлайна ${format(result.time_to_deadline_min, "мин")}.`;
    element("deadline").disabled = false;
  } catch (error) {
    if (id !== requestId) return;
    status.dataset.error = "true";
    status.textContent = `Не удалось получить прогноз. ${error.message}`;
    element("comparison").replaceChildren();
  } finally {
    if (id === requestId) element("calculate").disabled = false;
  }
}

async function start() {
  try {
    const { route, cases } = await load("/arcticrisk/data");
    set("geodesic", format(route.geodesic_distance_km, "км"));
    set("flight-distance", format(route.route_distance_km, "км"));
    set("road-distance", format(route.reserve_road_distance_km, "км"));
    const select = element("episode");
    select.replaceChildren(...cases.map(item => new Option(item.label, item.id)));
    select.disabled = false;
    select.addEventListener("change", () => refresh());
    element("scenario").addEventListener("submit", event => {
      event.preventDefault();
      refresh(true);
    });
    await refresh();
  } catch (error) {
    element("status").dataset.error = "true";
    set("status", `Не удалось загрузить демо. ${error.message}`);
  }
}

start();
