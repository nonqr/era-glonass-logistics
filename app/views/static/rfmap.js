/* BAS AeroLogistics — RF Map
   Интерактивная карта эксплуатации БАС. Реальные данные Open-Meteo и METAR.
   Оценочные данные помечены явно. Не является официальным разрешением на полёт. */
"use strict";

const API = {
  get: (path) => fetch(path).then(r => r.json()),
  post: (path, body) => fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)}).then(r => r.json()),
};

function el(id) { return document.getElementById(id); }
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function fmt(v, digits=1) { return v == null ? "—" : Number(v).toFixed(digits); }

// --- Состояние ---
const S = {
  map: null, uas: [], clickPhase: 0,
  ptA: null, ptB: null,
  assessMarkers: [],
  metar: null,
  weatherGrid: null,
};

// Опорная сетка городов РФ для погодного слоя
const RF_GRID = [
  {id:'moscow', label:'Москва', lat:55.75, lng:37.62},
  {id:'spb', label:'Санкт-Петербург', lat:59.93, lng:30.31},
  {id:'novosibirsk', label:'Новосибирск', lat:54.99, lng:82.90},
  {id:'yekaterinburg', label:'Екатеринбург', lat:56.85, lng:60.61},
  {id:'vladivostok', label:'Владивосток', lat:43.12, lng:131.89},
  {id:'krasnoyarsk', label:'Красноярск', lat:56.01, lng:92.87},
  {id:'chelyabinsk', label:'Челябинск', lat:55.16, lng:61.40},
  {id:'kazan', label:'Казань', lat:55.78, lng:49.12},
  {id:'sochi', label:'Сочи', lat:43.60, lng:39.73},
  {id:'murmansk', label:'Мурманск', lat:68.97, lng:33.08},
  {id:'khabarovsk', label:'Хабаровск', lat:48.50, lng:135.08},
  {id:'omsk', label:'Омск', lat:54.98, lng:73.37},
  {id:'ufa', label:'Уфа', lat:54.74, lng:55.97},
  {id:'samara', label:'Самара', lat:53.20, lng:50.15},
  {id:'rostov', label:'Ростов-на-Дону', lat:47.23, lng:39.72},
];

const LEVEL_COLOR = {green:'#138a52', yellow:'#e0a100', orange:'#c2410c', red:'#c3283a', gray:'#74839f'};
const LEVEL_RU = {green:'Допустимо', yellow:'Умеренный риск', orange:'Высокий риск', red:'Недопустимо', gray:'Нет данных'};

// Шрифт подписей на карте. Глифы лежат локально (static/fonts/<имя шрифта>/<диапазон>.pbf):
// Noto Sans с кириллицей, работает без внешних серверов шрифтов.
const FONT = ['KlokanTech Noto Sans Regular'];
const GLYPHS_URL = location.origin + '/static/fonts/{fontstack}/{range}.pbf';

// --- WMO-коды (подмножество) ---
const WMO = {0:'ясно',1:'пр. ясно',2:'перем. облачн.',3:'облачно',45:'туман',
  51:'морось',53:'морось',55:'сил. морось',61:'дождь',63:'дождь',65:'сил. дождь',
  71:'снег',73:'снег',75:'сил. снег',95:'гроза',96:'гроза/град',99:'гроза/сил. град'};

// =========================================================================
// Инициализация карты
// =========================================================================
async function initMap() {
  const map = new maplibregl.Map({
    container: 'rfmap',
    style: {
      version: 8,
      glyphs: GLYPHS_URL,
      sources: {
        osm: { type: 'raster', tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
               tileSize: 256, attribution: '© OpenStreetMap contributors' },
      },
      layers: [
        {id:'osm-bg', type:'raster', source:'osm', paint:{'raster-opacity':0.6}},
      ],
    },
    center: [60.0, 60.0], zoom: 3.2,
    maxBounds: [[-30, 35], [200, 85]],
  });
  S.map = map;
  // Панель управления слева перекрывает карту: сдвигаем центр вида вправо, чтобы запад РФ (Москва) был виден
  if (map.setPadding) map.setPadding({left: 360, top: 0, right: 0, bottom: 0});

  // Профили БАС не зависят от карты — грузим сразу, не дожидаясь события 'load'.
  const uasReady = loadUAS();

  // Слои и данные инициализируются ровно один раз, как только загружен стиль.
  // Событие 'load' MapLibre генерирует из цикла отрисовки, и оно может не прийти
  // (карта уже loaded(), а новой отрисовки нет) — поэтому есть запасные триггеры.
  let setupStarted = false;
  const setupMap = async () => {
    if (setupStarted) return;
    setupStarted = true;
    // GeoJSON источники
    ['metar-src','grid-src','route-src','point-src'].forEach(id =>
      map.addSource(id, {type:'geojson', data:{type:'FeatureCollection',features:[]}}));

    // Слои
    map.addLayer({id:'route-line', type:'line', source:'route-src',
      filter:['==',['get','type'],'route'],
      paint:{'line-color':'#1c5df0','line-width':3,'line-dasharray':[1,0]}});
    map.addLayer({id:'route-line-alt', type:'line', source:'route-src',
      filter:['==',['get','type'],'route-alt'],
      paint:{'line-color':'#c2410c','line-width':2,'line-dasharray':[4,3]}});

    map.addLayer({id:'grid-circles', type:'circle', source:'grid-src',
      paint:{
        'circle-radius': 22,
        'circle-color': ['get','color'],
        'circle-opacity': 0.5,
        'circle-stroke-color': ['get','color'],
        'circle-stroke-width': 1.5,
      }});
    map.addLayer({id:'grid-labels', type:'symbol', source:'grid-src',
      layout:{'text-field':['get','weather_line'],'text-font':FONT,'text-size':11,'text-allow-overlap':true},
      paint:{'text-color':'#0a1f44','text-halo-color':'#ffffff','text-halo-width':2}});
    // Названия городов-ориентиров (русские) — под кругом оценки; показываем всегда,
    // иначе их вытесняют подписи METAR (они выше по порядку слоёв и размещаются первыми)
    map.addLayer({id:'grid-names', type:'symbol', source:'grid-src',
      layout:{'text-field':['get','label'],'text-font':FONT,'text-size':12,
              'text-anchor':'top','text-offset':[0,2.0],'text-allow-overlap':true},
      paint:{'text-color':'#0a1f44','text-halo-color':'#ffffff','text-halo-width':2}});

    map.addLayer({id:'metar-circles', type:'circle', source:'metar-src',
      paint:{'circle-radius':7,'circle-color':'#1c5df0','circle-stroke-color':'#fff','circle-stroke-width':1.5}});
    map.addLayer({id:'metar-labels', type:'symbol', source:'metar-src',
      layout:{'text-field':['get','label'],'text-font':FONT,'text-size':10,'text-offset':[0,1.3],'text-allow-overlap':false},
      paint:{'text-color':'#154ccb','text-halo-color':'#ffffff','text-halo-width':2}});

    map.addLayer({id:'point-markers', type:'circle', source:'point-src',
      paint:{'circle-radius':10,'circle-color':['get','color'],'circle-stroke-color':'#fff','circle-stroke-width':2,'circle-opacity':0.85}});
    map.addLayer({id:'point-labels', type:'symbol', source:'point-src',
      layout:{'text-field':['get','label'],'text-font':FONT,'text-size':11,'text-offset':[0,-1.5],'text-allow-overlap':true},
      paint:{'text-color':'#0a1f44','text-halo-color':'#ffffff','text-halo-width':2}});

    // Кликовые хуки
    map.on('click', 'metar-circles', e => showMetarPopup(e.features[0].properties, e.lngLat));
    map.on('click', 'grid-circles', e => showGridPopup(e.features[0].properties, e.lngLat));
    map.on('click', e => handleMapClick(e));
    map.on('mouseenter', 'metar-circles', () => map.getCanvas().style.cursor = 'pointer');
    map.on('mouseleave', 'metar-circles', () => map.getCanvas().style.cursor = '');
    map.on('mouseenter', 'grid-circles', () => map.getCanvas().style.cursor = 'pointer');
    map.on('mouseleave', 'grid-circles', () => map.getCanvas().style.cursor = '');

    // Загружаем данные (погодной сетке нужен выбранный профиль БАС)
    await uasReady;
    await Promise.all([loadMETAR(), loadWeatherGrid()]);
    updateLayers();
    el('rfStatus').textContent = '✓ карта готова';
  };

  map.once('style.load', setupMap);
  map.once('load', setupMap);
  map.once('idle', setupMap);
}

// =========================================================================
// Данные
// =========================================================================
async function loadUAS() {
  const r = await API.get('/api/rf/uas-profiles');
  S.uas = r.profiles || [];
  const sel = el('uasSelect');
  sel.innerHTML = S.uas.map(u => `<option value="${esc(u.id)}">${esc(u.model)}</option>`).join('');
}

async function loadMETAR() {
  el('rfStatus').textContent = 'загрузка METAR…';
  try {
    const r = await API.get('/api/rf/metar');
    S.metar = r;
    renderMETAR(r.observations || []);
    const stale = r.cache === 'stale' ? ' (кеш устарел)' : '';
    el('dataSources').textContent = `Источники: METAR — ${r.source}${stale}`;
  } catch(e) {
    el('rfStatus').textContent = '⚠ METAR недоступен';
  }
}

async function loadWeatherGrid() {
  el('rfStatus').textContent = 'загрузка погоды…';
  const uasId = el('uasSelect').value || 'demo-quadcopter-3kg';
  const payload = parseFloat(el('payloadKg').value) || 0;
  try {
    // Загружаем погоду для всех точек сетки через единственный запрос Open-Meteo
    // (несколько точек через /api/rf/weather потребуют много запросов — используем точку за точкой асинхронно)
    const promises = RF_GRID.map(pt =>
      API.get(`/api/rf/weather?lat=${pt.lat}&lng=${pt.lng}`)
        .then(wr => ({...pt, weather: wr}))
        .catch(() => ({...pt, weather: null}))
    );
    const results = await Promise.all(promises);
    S.weatherGrid = results;
    // Параллельно запрашиваем оценку зон
    const assessPromises = results.map(r => {
      if (!r.weather) return Promise.resolve({...r, assess: null});
      return API.post('/api/rf/assess', {lat: r.lat, lng: r.lng, uas_id: uasId, payload_kg: payload})
        .then(a => ({...r, assess: a}))
        .catch(() => ({...r, assess: null}));
    });
    const assessed = await Promise.all(assessPromises);
    S.weatherGrid = assessed;
    renderWeatherGrid(assessed);
    el('rfStatus').textContent = '✓ погода загружена';
  } catch(e) {
    el('rfStatus').textContent = '⚠ ошибка загрузки погоды';
  }
}

// =========================================================================
// Рендеринг слоёв
// =========================================================================
function renderMETAR(obs) {
  const features = obs.filter(o => o.lat && o.lng).map(o => ({
    type: 'Feature',
    geometry: {type: 'Point', coordinates: [o.lng, o.lat]},
    properties: {
      station: o.station, name: o.name || '',
      temp: o.temp_c, wind_kt: o.wind_kt, wind_dir: o.wind_dir_deg,
      wx: o.wx || '', raw: o.raw || '',
      label: `${o.station}\n${o.wind_kt != null ? o.wind_kt + 'кт' : ''}`,
      obs_time: o.obs_time_utc || '',
    },
  }));
  S.map.getSource('metar-src').setData({type:'FeatureCollection', features});
}

function weatherLine(w) {
  if (!w) return '?';
  const cur = w.current || {};
  const spd = cur.wind_speed_10m != null ? Math.round(cur.wind_speed_10m) + ' м/с' : '';
  const t = cur.temperature_2m != null ? cur.temperature_2m.toFixed(0) + '°' : '';
  const wx = cur.weather_code != null ? (WMO[cur.weather_code] || `${cur.weather_code}`) : '';
  return [t, spd, wx].filter(Boolean).join(' ');
}

function renderWeatherGrid(pts) {
  const features = pts.map(pt => {
    const level = pt.assess?.level || 'gray';
    const color = LEVEL_COLOR[level] || '#74839f';
    return {
      type: 'Feature',
      geometry: {type: 'Point', coordinates: [pt.lng, pt.lat]},
      properties: {
        id: pt.id, label: pt.label, color,
        level, level_ru: LEVEL_RU[level] || level,
        weather_line: weatherLine(pt.weather),
        weather: JSON.stringify(pt.weather?.current || {}),
        hard_blocks: JSON.stringify(pt.assess?.hard_blocks || []),
        warnings: JSON.stringify(pt.assess?.warnings || []),
        factors: JSON.stringify(pt.assess?.factors || []),
        data_quality: pt.assess?.data_quality || 'missing',
        cache: pt.weather?.cache || 'missing',
        source: pt.weather?.source || '',
      },
    };
  });
  S.map.getSource('grid-src').setData({type:'FeatureCollection', features});
}

function updateLayers() {
  const vis = v => v ? 'visible' : 'none';
  const show = (ids, on) => ids.forEach(id => S.map.getLayer(id) && S.map.setLayoutProperty(id, 'visibility', vis(on)));
  show(['metar-circles','metar-labels'], el('lyrMetar').checked);
  show(['grid-circles','grid-labels'], el('lyrWeather').checked);
  show(['grid-names'], el('lyrCities').checked);                  // «Города-ориентиры»
  show(['point-markers','point-labels'], el('lyrZones').checked); // «Зоны оценки (по клику)»
}

// =========================================================================
// Попапы
// =========================================================================
function showMetarPopup(p, lngLat) {
  const html = `<b>METAR ${esc(p.station)}</b>${p.name ? ' — ' + esc(p.name) : ''}<br>
    T=${fmt(p.temp)}°C &nbsp; ветер ${p.wind_dir != null ? p.wind_dir + '°/' : ''}${p.wind_kt != null ? p.wind_kt + 'кт' : '—'}<br>
    ${p.wx ? 'Явления: ' + esc(p.wx) + '<br>' : ''}
    ${p.obs_time ? '<span style="font-size:10px">Наблюдение: ' + esc(p.obs_time) + '</span><br>' : ''}
    <span style="font-size:10px">Источник: aviationweather.gov (открытые данные)</span>`;
  new maplibregl.Popup().setLngLat(lngLat).setHTML(html).addTo(S.map);
}

function showGridPopup(p, lngLat) {
  const cur = JSON.parse(p.weather || '{}');
  const hard = JSON.parse(p.hard_blocks || '[]');
  const warns = JSON.parse(p.warnings || '[]');
  const color = LEVEL_COLOR[p.level] || '#74839f';
  const stale = p.cache === 'stale' ? ' ⚠ кеш устарел' : '';
  const html = `<b>${esc(p.label)}</b> &nbsp; <span style="color:${color}">${esc(p.level_ru)}</span><br>
    T=${fmt(cur.temperature_2m)}°C &nbsp; ветер ${fmt(cur.wind_speed_10m)} м/с (порывы ${fmt(cur.wind_gusts_10m)}) <br>
    видимость ${cur.visibility != null ? (cur.visibility/1000).toFixed(1) + ' км' : '—'} &nbsp;
    влажность ${fmt(cur.relative_humidity_2m, 0)}%<br>
    ${hard.map(x => `<div style="color:#c3283a">⛔ ${esc(x)}</div>`).join('')}
    ${warns.map(x => `<div style="color:#a96300">⚠ ${esc(x)}</div>`).join('')}
    <span style="font-size:10px">Open-Meteo${stale} · оценка, не разрешение</span>`;
  new maplibregl.Popup().setLngLat(lngLat).setHTML(html).addTo(S.map);
}

// =========================================================================
// Клик по карте: выбор точек A/B → оценка → маршрут
// =========================================================================
async function handleMapClick(e) {
  const lngLat = [e.lngLat.lng, e.lngLat.lat];
  if (S.clickPhase === 0) {
    S.ptA = lngLat;
    S.ptB = null;
    S.clickPhase = 1;
    el('ptA').textContent = `${lngLat[1].toFixed(3)}, ${lngLat[0].toFixed(3)}`;
    el('ptB').textContent = 'кликните для точки Б';
    updateRouteMarkers();
    // Оценка точки A
    assessPoint(lngLat[1], lngLat[0], 'A');
  } else if (S.clickPhase === 1) {
    S.ptB = lngLat;
    S.clickPhase = 0;
    el('ptB').textContent = `${lngLat[1].toFixed(3)}, ${lngLat[0].toFixed(3)}`;
    updateRouteMarkers();
    // Оценка точки B
    assessPoint(lngLat[1], lngLat[0], 'B');
  } else {
    // Следующие клики — оценка конкретной точки
    S.ptA = null; S.ptB = null; S.clickPhase = 0;
    el('ptA').textContent = 'не выбрана';
    el('ptB').textContent = 'не выбрана';
    updateRouteMarkers();
    assessPoint(lngLat[1], lngLat[0], '?');
  }
}

async function assessPoint(lat, lng, label) {
  el('pointResult').innerHTML = `Оценка ${label} (${lat.toFixed(3)}, ${lng.toFixed(3)})… `;
  const uasId = el('uasSelect').value || 'demo-quadcopter-3kg';
  const payload = parseFloat(el('payloadKg').value) || 0;
  try {
    const r = await API.post('/api/rf/assess', {lat, lng, uas_id: uasId, payload_kg: payload});
    const color = LEVEL_COLOR[r.level] || '#74839f';
    const blocks = (r.hard_blocks || []).map(x => `<div class="badbox">⛔ ${esc(x)}</div>`).join('');
    const warns = (r.warnings || []).map(x => `<div class="warnbox">⚠ ${esc(x)}</div>`).join('');
    const factors = (r.factors || []).map(f =>
      `<div class="kv"><span class="k">${esc(f.name)}</span><span>${esc(f.value)}</span></div>`).join('');
    el('pointResult').innerHTML =
      `<div class="card-result">
         <b>Точка ${label}:</b> <span class="level-${r.level}">${esc(LEVEL_RU[r.level] || r.level)}</span><br>
         ${blocks}${warns}
         <div class="kv" style="margin-top:4px">${factors}</div>
         <div class="src-note">Качество данных: ${esc(r.data_quality)}
           ${r.data_gaps?.length ? ' · нет: ' + r.data_gaps.join(', ') : ''}
           <br>${esc(r.note || '')}
         </div>
       </div>`;
    // Добавляем маркер
    updateAssessMarker(lat, lng, label, color);
  } catch(err) {
    el('pointResult').textContent = `Ошибка оценки: ${err.message}`;
  }
}

function updateAssessMarker(lat, lng, label, color) {
  const src = S.map.getSource('point-src');
  if (!src) return;
  const existing = src._data?.features || [];
  const updated = existing.filter(f => f.properties.label !== `Т.${label}`);
  updated.push({type:'Feature', geometry:{type:'Point', coordinates:[lng,lat]},
    properties:{label:`Т.${label}`, color}});
  src.setData({type:'FeatureCollection', features: updated});
}

function updateRouteMarkers() {
  const features = [];
  if (S.ptA) features.push({type:'Feature', geometry:{type:'Point', coordinates:S.ptA},
    properties:{label:'А', color:'#1c5df0'}});
  if (S.ptB) features.push({type:'Feature', geometry:{type:'Point', coordinates:S.ptB},
    properties:{label:'Б', color:'#138a52'}});
  const src = S.map.getSource('point-src');
  if (src) src.setData({type:'FeatureCollection', features});
  // Маршрутная линия
  if (S.ptA && S.ptB) {
    S.map.getSource('route-src').setData({type:'FeatureCollection', features:[{
      type:'Feature', geometry:{type:'LineString', coordinates:[S.ptA, S.ptB]},
      properties:{type:'route'},
    }]});
  }
}

// =========================================================================
// Расчёт маршрута
// =========================================================================
el('calcRoute').onclick = async () => {
  if (!S.ptA || !S.ptB) {
    el('routeResult').innerHTML = '<div class="warnbox">Выберите точки А и Б на карте</div>';
    return;
  }
  el('routeResult').innerHTML = 'Расчёт…';
  el('calcRoute').disabled = true;
  try {
    const uasId = el('uasSelect').value || 'demo-quadcopter-3kg';
    const payload = parseFloat(el('payloadKg').value) || 0;
    const r = await API.post('/api/rf/route-energy', {
      from_lat: S.ptA[1], from_lng: S.ptA[0],
      to_lat: S.ptB[1], to_lng: S.ptB[0],
      uas_id: uasId, payload_kg: payload,
    });
    const cls = r.can_complete ? 'okbox' : 'badbox';
    const warns = (r.warnings || []).map(x => `<div class="warnbox">⚠ ${esc(x)}</div>`).join('');
    el('routeResult').innerHTML = `<div class="card-result">
      <div class="${cls}">${r.can_complete ? '✓ Маршрут выполним' : '⛔ Недостаточно заряда'}</div>
      <div class="kv" style="margin-top:6px">
        <span class="k">Дальность</span><span>${(r.distance_m/1000).toFixed(1)} км</span>
        <span class="k">Время полёта</span><span>${r.flight_time_min} мин</span>
        <span class="k">Требуется</span><span>${r.energy_wh} Вт·ч</span>
        <span class="k">Доступно</span><span>${r.usable_wh} Вт·ч (резерв оставлен)</span>
        <span class="k">Остаток по прилёту</span><span>${r.battery_at_arrival_pct}%</span>
        <span class="k">Погода в пути</span><span>${esc(r.weather_source)}</span>
      </div>
      ${warns}
      <div class="src-note">${esc(r.uncertainty_note)}<br>Аппарат: ${esc(r.uas)}</div>
    </div>`;
  } catch(err) {
    el('routeResult').innerHTML = `<div class="badbox">Ошибка: ${esc(err.message)}</div>`;
  } finally {
    el('calcRoute').disabled = false;
  }
};

// =========================================================================
// Переключение слоёв
// =========================================================================
['lyrMetar','lyrWeather','lyrCities','lyrZones'].forEach(id => {
  el(id)?.addEventListener('change', updateLayers);
});

// Перезагрузить сетку при смене БАС
el('uasSelect').addEventListener('change', () => loadWeatherGrid());
el('payloadKg').addEventListener('change', () => loadWeatherGrid());

// Старт
initMap();

// Индикатор сети: карта работает на внешних источниках (OSM, Open-Meteo, METAR)
function updateNet() {
  const on = navigator.onLine;
  el('netWarn').hidden = on;
  el('netPill').textContent = on ? 'Сеть: онлайн' : 'Сеть: нет связи';
  el('netPill').className = 'pill ' + (on ? 'ok' : 'bad');
}
window.addEventListener('online', updateNet);
window.addEventListener('offline', updateNet);
updateNet();
