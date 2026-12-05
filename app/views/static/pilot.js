/* Схема из материалов защиты. Позиции обозначают топологию, а не геокоординаты. */
(() => {
  const host = document.getElementById("pilot");
  if (!host || location.pathname === "/supplier") return;

  const points = [
    { address: "ул. Ленина, 36, корп. 2", x: 71, y: 30 },
    { address: "ул. Ленина, 51", x: 78, y: 46 },
    { address: "ул. Ленина, 70А", x: 82, y: 62 },
    { address: "квартал Магистральный, 1", x: 67, y: 77 },
  ];
  const options = [
    { label: "Прямая трасса", note: "Ожидание погодного окна до 14:30", departure: 14 * 60 + 30, flight: 28 },
    { label: "Обход", note: "Свободен один рейс по обходной трассе", departure: 13 * 60 + 40, flight: 31 },
  ];
  const deadline = 14 * 60 + 20;
  const handover = 6;
  const clock = value => Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0");
  let destination = 0;
  let variant = 1;

  host.innerHTML = `<header class="atlas-title"><div><p>Диспетчерская / Якутия</p><h1>Якутск <span>→</span> Нижний Бестях</h1></div><a href="#panel">Открыть очередь</a></header>
  <div class="atlas-layout"><section class="atlas-map" aria-label="Схема сети доставки">
    <div class="atlas-map-head"><b>Сеть доставки</b><span>1 логистический центр · 4 ПВЗ</span></div>
    <div class="terrain"><canvas aria-hidden="true"></canvas><span class="river-name">Лена</span>
    <span class="base-pin"><i>ЛЦ</i>Якутск</span>
    ${points.map((p,i)=>`<button type="button" class="pvz-pin" data-point="${i}" aria-label="ПВЗ ${i+1}, ${p.address}" style="left:${p.x}%;top:${p.y}%">${String(i+1).padStart(2,"0")}</button>`).join("")}
    </div><div class="atlas-caption">Условная схема расположения пунктов</div>
  </section>
  <section class="waybill" aria-live="polite"><p class="waybill-kicker">Маршрутный лист <b id="ticket-id"></b></p>
    <h2 id="point-address"></h2><p class="destination">Нижний Бестях · пункт выдачи</p>
    <div class="route-options" aria-label="Вариант рейса">${options.map((o,i)=>`<button type="button" data-route="${i}">${o.label}</button>`).join("")}</div>
    <p class="destination" id="route-note"></p><dl class="ticket-times"><div><dt>Вылет</dt><dd id="ticket-start"></dd></div><div><dt>Передача</dt><dd id="ticket-end"></dd></div></dl>
    <div class="ticket-result"><span>Срок выдачи <b>14:20</b></span><strong id="ticket-margin"></strong></div>
    <p class="ticket-note">Время и рейсы — сценарий защиты. Участие ПВЗ в пилоте требует подтверждения РВБ.</p>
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
    const px=n=>w*n/100, py=n=>h*n/100;
    const corridor = (point, selected) => {
      c.beginPath(); c.moveTo(px(18),py(56));
      if (selected && variant===1) { c.lineTo(px(34),py(32)); c.lineTo(px(52),py(32)); }
      c.lineTo(px(61),py(51)); c.lineTo(px(point.x),py(point.y));
      c.strokeStyle = selected ? "#00699c" : "#829fac";
      c.lineWidth = selected ? 3 : 1.4; c.setLineDash(selected ? [] : [4,5]); c.stroke();
    };
    points.forEach(p=>corridor(p,false));
    corridor(points[destination],true);
  }
  function update() {
    const route=options[variant], point=points[destination];
    const arrival=route.departure + route.flight + handover;
    const margin=deadline-arrival;
    host.querySelector("#point-address").textContent=point.address;
    host.querySelector("#ticket-id").textContent="ПВЗ " + String(destination+1).padStart(2,"0");
    host.querySelector("#route-note").textContent=route.note;
    host.querySelector("#ticket-start").textContent=clock(route.departure);
    host.querySelector("#ticket-end").textContent=clock(arrival);
    const result=host.querySelector("#ticket-margin");
    result.textContent=margin>=0 ? "Запас " + margin + " мин" : "Опоздание " + (-margin) + " мин";
    result.classList.toggle("late",margin<0);
    host.querySelectorAll("[data-point]").forEach((b,i)=>b.setAttribute("aria-pressed",String(i===destination)));
    host.querySelectorAll("[data-route]").forEach((b,i)=>b.setAttribute("aria-pressed",String(i===variant)));
    draw();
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
