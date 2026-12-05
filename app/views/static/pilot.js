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
    { label: "Напрямую", departure: 14 * 60 + 30, flight: 28 },
    { label: "В обход", departure: 13 * 60 + 40, flight: 31 },
  ];
  const deadline = 14 * 60 + 20;
  const handover = 6;
  const clock = value => Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0");
  let destination = 0;
  let variant = 1;

  host.innerHTML = `<header class="atlas-title"><div><h1>Якутск <span>→</span> Нижний Бестях</h1></div></header>
  <div class="atlas-layout">
    <section class="atlas-map" aria-label="Схема сети доставки">
      <div class="atlas-map-head">
        <h2>Карта рейса</h2>
        <div class="route-options" role="group" aria-label="Вариант рейса">${options.map((o,i)=>`<button type="button" data-route="${i}">${o.label}</button>`).join("")}</div>
        <a href="/rfmap">Погода <span aria-hidden="true">↗</span></a>
      </div>
    <div class="terrain"><span class="map-key">1 центр · 4 ПВЗ</span>
    <svg class="flight-lines" viewBox="0 0 1000 500" preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <pattern id="blocks" width="42" height="28" patternUnits="userSpaceOnUse" patternTransform="rotate(-19)">
          <rect x="3" y="4" width="23" height="8" rx="1" fill="#d6e0e0"/><rect x="29" y="4" width="9" height="16" fill="#dbe5e4"/>
          <path d="M0 0H42 M0 0V28" stroke="#f6fbfb" stroke-width="2"/>
        </pattern>
      </defs>
      <g fill="none" stroke="#becdca" stroke-width="1">
      ${Array.from({length:24},(_,i)=>`<path transform="translate(${i*17-215} 0)" d="M87 -40 C235 35 11 117 123 211 S254 332 66 520"/>`).join("")}
      </g>
      <path d="M610 45 Q760 14 898 101 L969 292 832 462 691 437 612 319 653 193Z M70 219 L213 183 297 280 213 356 69 324Z" fill="url(#blocks)"/>
      <path class="river" d="M422 -20 C630 75 332 171 460 255 S571 377 360 530 L505 530 C725 368 555 289 545 232 S703 68 542 -20Z" fill="#c3dfee" stroke="#9cc3d6" stroke-width="3"/>
      <path d="M501 122 Q429 189 477 225 Q462 192 501 122Z" fill="#e0e9e3"/>
      <path d="M625 35 Q683 146 750 220 T820 344 L684 432" fill="none" stroke="#a2b9bc" stroke-width="4"/>
      <path class="flight-guide"></path><path class="flight-trace" pathLength="1"></path>
    </svg><span class="river-name">Лена</span><span class="map-town">Нижний Бестях</span>
    <span class="base-pin"><i>ЛЦ</i><b>Якутск</b></span>
    <span class="aircraft" aria-hidden="true"><svg viewBox="0 0 44 44"><path d="m11 11 22 22m0-22L11 33" stroke="currentColor" stroke-width="4"/><rect x="17" y="14" width="10" height="16" rx="4" fill="currentColor"/>${[[10,10],[34,10],[10,34],[34,34]].map(([x,y])=>`<circle cx="${x}" cy="${y}" r="6" fill="none" stroke="currentColor" stroke-width="2"/>`).join("")}</svg></span>
    ${points.map((p,i)=>`<button type="button" class="pvz-pin" data-point="${i}" aria-label="ПВЗ ${i+1}, ${p.address}" style="left:${p.x}%;top:${p.y}%">${String(i+1).padStart(2,"0")}</button>`).join("")}
    </div>
    </section>
    <section class="playback" aria-label="Ход рейса">
      <div class="flight-readout"><strong id="phase" role="status"></strong><span id="flight-clock"></span></div>
      <progress id="elapsed" max="1" value="0" aria-label="Ход рейса"></progress>
      <ol class="legs" aria-label="Этапы маршрута">
        <li><b>Вылет</b><time id="ticket-start"></time></li>
        <li><b>Над Леной</b><time id="ticket-crossing"></time></li>
        <li><b>Посадка</b><time id="ticket-arrival"></time></li>
        <li><b>Передача груза</b><time id="ticket-end"></time></li>
      </ol>
    </section>
    <section class="waybill" aria-labelledby="point-address">
      <p class="waybill-kicker">Пункт выдачи <b id="ticket-id"></b></p>
      <h2 id="point-address"></h2>
      <div class="ticket-result"><strong id="ticket-margin"></strong><p>Выдать до <b>${clock(deadline)}</b></p></div>
      <p class="destination" id="route-note"></p>
      <p class="ticket-note">Демонстрационный рейс. Участие ПВЗ уточняется у РВБ.</p>
    </section>
  </div>`;
  const guide = host.querySelector(".flight-guide");
  const trace = host.querySelector(".flight-trace");
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const referenceLengths = points[0].paths.map(path => {
    trace.setAttribute("d", path);
    return trace.getTotalLength();
  });
  const drone = host.querySelector(".aircraft");
  const progress = host.querySelector("#elapsed");
  const time = host.querySelector("#flight-clock");
  const phase = host.querySelector("#phase");
  let length, flight, elapsed = 0, started = 0, frame = 0, running = false;
  const previewDuration = 2100;

  let crossing = 0;
  const legs = host.querySelector(".legs");
  function render() {
    const total = flight + handover;
    const fraction = Math.min(1, elapsed / flight);
    const pos = trace.getPointAtLength(length * fraction);
    drone.style.left = pos.x / 10 + "%";
    drone.style.top = pos.y / 5 + "%";
    trace.style.strokeDashoffset = 1 - fraction;
    progress.value = elapsed / total;
    time.textContent = clock(options[variant].departure + Math.floor(elapsed));
    const step = elapsed >= total ? 3 : elapsed >= flight ? 2 : fraction >= crossing ? 1 : 0;
    for (let i = 0; i < legs.children.length; i++) {
      legs.children[i].classList.toggle("reached", elapsed > 0 && i <= step);
    }
    const status = elapsed >= total ? "Груз передан" : elapsed >= flight ? "Передача в ПВЗ" :
      elapsed === 0 ? "Выберите ПВЗ или маршрут" : step === 0 ? "Вылет из Якутска" :
      fraction < crossing + .15 ? "Пересечение Лены" : "Подход к ПВЗ";
    if (phase.textContent !== status) phase.textContent = status;
    drone.classList.toggle("flying", running && elapsed < flight);
    drone.classList.toggle("parked", elapsed === 0 || elapsed >= flight);
  }
  function tick(now) {
    const total = flight + handover;
    elapsed = Math.max(0, Math.min(1, (now - started) / previewDuration)) * total;
    running = elapsed < total;
    render();
    if (running) frame = requestAnimationFrame(tick);
  }
  function update(preview = false) {
    cancelAnimationFrame(frame);
    running = false;
    elapsed = 0;
    const route=options[variant], point=points[destination];
    const path = point.paths[variant];
    guide.setAttribute("d", path);
    trace.setAttribute("d", path);
    length = trace.getTotalLength();
    if (!motion.matches) guide.animate([{opacity:0},{opacity:1}],{duration:450});
    flight = Math.round(route.flight * length / referenceLengths[variant]);
    // Ищем середину переправы на выбранной геометрии схемы.
    const shore = guide.ownerSVGElement.querySelector(".river");
    let first = -1, last = -1;
    for (let i = 0; i <= 100; i++) {
      if (shore.isPointInFill(trace.getPointAtLength(length * i / 100))) {
        if (first < 0) first = i;
        last = i;
      }
    }
    crossing = first < 0 ? .5 : (first + last) / 200;
    const arrival = route.departure + flight + handover;
    const margin=deadline-arrival;
    host.querySelector("#point-address").textContent=point.address;
    host.querySelector("#ticket-id").textContent="ПВЗ " + String(destination+1).padStart(2,"0");
    host.querySelector("#route-note").textContent=flight + " мин в полёте · " + handover + " мин на передачу";
    host.querySelector("#ticket-start").textContent=clock(route.departure);
    host.querySelector("#ticket-crossing").textContent = clock(route.departure + Math.round(flight * crossing));
    host.querySelector("#ticket-arrival").textContent = clock(arrival - handover);
    host.querySelector("#ticket-end").textContent=clock(arrival);
    const result=host.querySelector("#ticket-margin");
    result.textContent=margin >= 0 ? "Запас " + margin + " мин" : "Опоздание на " + (-margin) + " мин";
    result.parentElement.classList.toggle("late", margin < 0);
    host.querySelectorAll("[data-point]").forEach((b,i)=>b.setAttribute("aria-pressed",String(i===destination)));
    host.querySelectorAll("[data-route]").forEach((b,i)=>b.setAttribute("aria-pressed",String(i===variant)));
    if (preview && motion.matches) {
      elapsed = flight + handover;
    } else if (preview) {
      started = performance.now();
      running = true;
      frame = requestAnimationFrame(tick);
    }
    render();
  }
  host.addEventListener("click", e => {
    const button = e.target.closest("button[data-point], button[data-route]");
    if (!button) return;
    if (button.hasAttribute("data-point")) destination = Number(button.dataset.point);
    else variant = Number(button.dataset.route);
    update(true);
  });

  update();
})();
