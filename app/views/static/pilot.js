/* Схема из материалов защиты. Позиции обозначают топологию, а не геокоординаты. */
(() => {
  const host = document.getElementById("pilot");
  if (!host || location.pathname === "/supplier") return;

  const points = [
    { address: "ул. Ленина, 36, корп. 2", x: 71, y: 30, paths: ["M180 280 C305 280 369 247 454 217 S634 177 710 150", "M180 280 C282 276 320 161 410 139 S565 185 627 172 Q686 166 710 150"] },
    { address: "ул. Ленина, 51", x: 78, y: 46, paths: ["M180 280 C294 277 381 287 466 265 S675 251 780 230", "M180 280 C258 267 313 187 398 181 S533 212 599 221 S702 242 780 230"] },
    { address: "ул. Ленина, 70А", x: 82, y: 62, paths: ["M180 280 C295 282 378 314 487 313 S704 294 820 310", "M180 280 C258 298 328 366 406 374 S559 336 636 325 S758 296 820 310"] },
    { address: "квартал Магистральный, 1", x: 67, y: 77, paths: ["M180 280 C288 291 350 321 434 344 S575 373 670 385", "M180 280 C257 310 316 398 401 414 S559 401 670 385"] },
  ];
  const options = [
    { label: "Прямая трасса", departure: 14 * 60 + 30, flight: 28 },
    { label: "Обход", departure: 13 * 60 + 40, flight: 31 },
  ];
  const deadline = 14 * 60 + 20;
  const handover = 6;
  const clock = value => Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0");
  let destination = 0;
  let variant = 1;

  host.innerHTML = `<header class="atlas-title"><div><h1>Якутск <span>→</span> Нижний Бестях</h1></div></header>
  <div class="atlas-layout"><section class="atlas-map" aria-label="Схема сети доставки">
    <div class="atlas-map-head"><b>Сеть доставки</b><span>1 центр · 4 ПВЗ</span></div>
    <div class="terrain"><canvas aria-hidden="true"></canvas>
    <svg class="flight-lines" viewBox="0 0 1000 500" preserveAspectRatio="none" aria-hidden="true">
      <path class="flight-guide"></path><path class="flight-trace" pathLength="1"></path>
    </svg><span class="river-name">Лена</span>
    <span class="base-pin"><i>ЛЦ</i>Якутск</span>
    ${points.map((p,i)=>`<button type="button" class="pvz-pin" data-point="${i}" aria-label="ПВЗ ${i+1}, ${p.address}" style="left:${p.x}%;top:${p.y}%">${String(i+1).padStart(2,"0")}</button>`).join("")}
    </div><div class="atlas-caption">Схема пилота · расположение ПВЗ условное</div>
  </section>
  <section class="waybill" aria-live="polite"><p class="waybill-kicker">Маршрутный лист <b id="ticket-id"></b></p>
    <h2 id="point-address"></h2><p class="destination">Пункт выдачи</p>
    <div class="route-options" aria-label="Вариант рейса">${options.map((o,i)=>`<button type="button" data-route="${i}">${o.label}</button>`).join("")}</div>
    <p class="destination" id="route-note"></p><dl class="ticket-times"><div><dt>Вылет</dt><dd id="ticket-start"></dd></div><div><dt>Передача</dt><dd id="ticket-end"></dd></div></dl>
    <div class="ticket-result"><span>Срок выдачи <b>14:20</b></span><strong id="ticket-margin"></strong></div>
    <p class="ticket-note">Расчёт по модели. Участие ПВЗ уточняется у РВБ.</p>
  </section></div>`;
  const canvas = host.querySelector("canvas");
  function draw() {
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(w * ratio); canvas.height = Math.round(h * ratio);
    const c = canvas.getContext("2d");
    c.scale(ratio, ratio);
    // Река и протоки образуют условный фон между двумя берегами.
    c.save(); c.scale(w / 100, h / 100);
    const river = new Path2D("M42 -5 C63 11 34 34 46 51 S59 76 36 105 L50 105 C72 79 55 58 54 47 S69 13 54 -5 Z");
    c.fillStyle = "#b1deec"; c.fill(river);
    c.strokeStyle = "#91cddd"; c.lineWidth = .2; c.stroke(river);
    c.fillStyle = "#e5f1e9"; c.fill(new Path2D("M49 25 Q43 39 48 44 Q48 37 49 25Z"));
    c.restore();
  }
  const guide = host.querySelector(".flight-guide");
  const trace = host.querySelector(".flight-trace");
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const referenceLengths = points[0].paths.map(path => {
    trace.setAttribute("d", path);
    return trace.getTotalLength();
  });
  let reveal;
  motion.addEventListener("change", () => reveal?.cancel());

  function revealRoute(path) {
    guide.setAttribute("d", path);
    trace.setAttribute("d", path);
    reveal?.cancel();
    if (!motion.matches) {
      reveal = trace.animate([{strokeDashoffset: 1}, {strokeDashoffset: 0}],
        {duration: 1050, easing: "ease-in-out"});
    }
    return trace.getTotalLength();
  }
  function update() {
    const route=options[variant], point=points[destination];
    const length = revealRoute(point.paths[variant]);
    // Масштаб схемы фиксирован. Эталон — времена двух трасс ПВЗ 01 из питча.
    const flight = Math.round(route.flight * length / referenceLengths[variant]);
    const arrival = route.departure + flight + handover;
    const margin=deadline-arrival;
    host.querySelector("#point-address").textContent=point.address;
    host.querySelector("#ticket-id").textContent="ПВЗ " + String(destination+1).padStart(2,"0");
    host.querySelector("#route-note").textContent=flight + " мин в полёте · " + handover + " мин на передачу";
    host.querySelector("#ticket-start").textContent=clock(route.departure);
    host.querySelector("#ticket-end").textContent=clock(arrival);
    const result=host.querySelector("#ticket-margin");
    result.textContent=margin>=0 ? "Запас " + margin + " мин" : "Опоздание " + (-margin) + " мин";
    result.classList.toggle("late",margin<0);
    host.querySelectorAll("[data-point]").forEach((b,i)=>b.setAttribute("aria-pressed",String(i===destination)));
    host.querySelectorAll("[data-route]").forEach((b,i)=>b.setAttribute("aria-pressed",String(i===variant)));
  }
  host.addEventListener("click",e=>{
    const b=e.target.closest("button"); if (!b) return;
    if (b.hasAttribute("data-point")) destination=Number(b.dataset.point);
    if (b.hasAttribute("data-route")) variant=Number(b.dataset.route);
    update();
  });
  new ResizeObserver(draw).observe(canvas);
  update();
})();
