const el = id => document.getElementById(id);
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat("ru-RU", { style: "percent", maximumFractionDigits: 2 });
const utc = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short", timeZone: "UTC" });
const featureLabels = {
  distance_km: "длина маршрута", duration_h: "длительность", latitude_mean: "широта",
  lead_h: "горизонт прогноза", point_count: "число точек",
};
const conditions = [
  ["gust", "gust_max_ms", "wind_gusts_10m", "Максимальный порыв", "м/с", "≥"],
  ["temperature", "temperature_min_c", "temperature_2m", "Минимальная температура", "°C", "≤"],
  ["rain", "precipitation_max_mm", "precipitation", "Максимум осадков за час", "мм", "≥"],
];

function coordinates(text) {
  return text.trim().split(/\r?\n/).filter(line => line.trim()).map(line => {
    const parts = line.split(",").map(part => part.trim());
    const point = parts.map(Number);
    if (parts.length !== 2 || parts.some(part => !part) || !point.every(Number.isFinite)) {
      throw new Error("Укажите в каждой строке широту и долготу через запятую. Дробную часть отделяйте точкой.");
    }
    return point;
  });
}

function showScore(score) {
  el("probability").textContent = score.probability < 0.0001 ? "< 0,01 %" : percent.format(score.probability);
  el("probability-meter").value = score.probability;
  for (const [id, feature, threshold, label, unit, sign] of conditions) {
    el(id).textContent = `${number.format(score.forecast_extremes[feature])} ${unit}`;
    el(`${id}-label`).textContent = `${label} (порог ${sign}${number.format(score.thresholds[threshold])} ${unit})`;
  }
  const outside = score.outside_training_ranges.map(name => featureLabels[name] ?? name);
  el("extrapolation").hidden = outside.length === 0;
  el("extrapolation").textContent = `За диапазоном обучения: ${outside.join(", ")}. Точность оценки на этих условиях требует проверки.`;
  const issue = utc.format(new Date(score.forecast_issue_utc));
  const arrival = utc.format(new Date(score.arrival_utc));
  el("forecast-source").textContent = `Выпуск IFS ${issue} UTC · прилёт ${arrival} UTC · ${number.format(score.distance_km)} км · ${score.sampled_points} точек`;
  el("result").hidden = false;
}

const utcInput = (date) => date.toISOString().slice(0, 16);
el("departure").value = utcInput(new Date(Date.now() + 3600000));
el("example").addEventListener("click", () => {
  el("waypoints").value = "69.683296, 18.918900\n69.055801, 18.540400";
  el("decision").value = "2026-09-14T14:00";
  el("departure").value = "2026-09-14T18:00";
  el("speed").value = "100";
});

el("route-form").addEventListener("submit", async event => {
  event.preventDefault();
  el("calculate").disabled = true;
  el("result").hidden = true;
  const status = el("status");
  status.dataset.error = "false";
  status.textContent = "Получаем прогноз и рассчитываем вероятность…";
  try {
    const decision = el("decision").value;
    const response = await fetch("/arcticrisk/routes/score", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        waypoints: coordinates(el("waypoints").value),
        departure_utc: `${el("departure").value}Z`,
        speed_kmh: el("speed").valueAsNumber,
        decision_utc: decision ? `${decision}Z` : null,
      }),
    });
    const result = await response.json();
    if (!response.ok) {
      throw new Error(typeof result.detail === "string" ? result.detail : "Проверьте точки маршрута, время вылета и скорость.");
    }
    showScore(result);
    status.textContent = "Расчёт готов.";
  } catch (error) {
    status.dataset.error = "true";
    status.textContent = error.message;
  } finally {
    el("calculate").disabled = false;
  }
});
