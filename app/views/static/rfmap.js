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
  pointUnderReview: null,
  metar: null,
  weatherGrid: null,
  weatherNodes: [],
  weatherStale: false,
};

// Опорные точки погоды для двух населённых пунктов, не координаты объектов.
const ZONE_BOUNDS = [[129.55, 61.86], [130.08, 62.12]];
const RF_GRID = [
  {id:'yakutsk', label:'Якутск', lat:62.03, lng:129.73},
  {id:'bestyakh', label:'Нижний Бестях', lat:61.96, lng:129.91},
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
    center: [129.81, 61.99], zoom: 11, renderWorldCopies: false,
    maxBounds: ZONE_BOUNDS,
  });
  S.map = map;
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

    const [[west, south], [east, north]] = ZONE_BOUNDS;
    map.addSource('weather-field-src', {
      type: 'image',
      url: document.createElement('canvas').toDataURL(),
      coordinates: [[west, north], [east, north], [east, south], [west, south]],
    });
    map.addLayer({id:'weather-field', type:'raster', source:'weather-field-src',
      paint:{'raster-fade-duration':0, 'raster-opacity':0.5}});

    // Слои
    map.addLayer({id:'route-line', type:'line', source:'route-src',
      filter:['==',['get','type'],'route'],
      paint:{'line-color':'#1c5df0','line-width':3,'line-dasharray':[1,0]}});
    map.addLayer({id:'route-line-alt', type:'line', source:'route-src',
      filter:['==',['get','type'],'route-alt'],
      paint:{'line-color':'#c2410c','line-width':2,'line-dasharray':[4,3]}});

    map.addLayer({id:'grid-circles', type:'circle', source:'grid-src',
      paint:{
        'circle-radius': 6,
        'circle-color': ['get','color'],
        'circle-opacity': 1,
        'circle-stroke-color': '#fff',
        'circle-stroke-width': 1.5,
      }});
    map.addLayer({id:'grid-labels', type:'symbol', source:'grid-src',
      layout:{'text-field':['get','weather_line'],'text-font':FONT,'text-size':11,'text-offset':[0,-1.3],'text-allow-overlap':true},
      paint:{'text-color':'#0a1f44','text-halo-color':'#ffffff','text-halo-width':2}});
    // Названия городов-ориентиров (русские) — под кругом оценки; показываем всегда,
    // иначе их вытесняют подписи METAR (они выше по порядку слоёв и размещаются первыми)
    map.addLayer({id:'grid-names', type:'symbol', source:'grid-src',
      layout:{'text-field':['get','label'],'text-font':FONT,'text-size':12,
              'text-anchor':'top','text-offset':[0,1.15],'text-allow-overlap':true},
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
    updateLayers();
    el('weatherMetric').addEventListener('change', renderWeatherField);
    await Promise.all([loadMETAR(), loadWeatherGrid()]);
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
  showUasTemperature();
}

function showUasTemperature() {
  const range = S.uas.find(u => u.id === el('uasSelect').value)?.temp_range_c;
  const signed = value => value < 0 ? '−' + Math.abs(value) : '+' + value;
  el('uasTemperature').textContent = range
    ? `Диапазон в демомодели: ${signed(range[0])}…${signed(range[1])} °C`
    : '';
}

function flightInputs() {
  return {uas_id: el('uasSelect').value || undefined, payload_kg: Number(el('payloadKg').value)};
}

async function loadMETAR() {
  try {
    const r = await API.get('/api/rf/metar');
    if (!r.ok) throw new Error('METAR недоступен');
    S.metar = r;
    renderMETAR(r.observations || []);
    const stale = r.cache === 'stale' ? ' (кеш устарел)' : '';
    el('dataSources').textContent = `Источники: METAR — ${r.source}${stale}`;
  } catch(e) {
    el('dataSources').textContent = 'METAR недоступен';
  }
}

let weatherRevision = 0;
async function loadWeatherGrid() {
  const revision = ++weatherRevision;
  el('rfStatus').textContent = 'загрузка погоды…';
  const params = flightInputs();
  const batch = await API.post('/api/rf/weather-grid', params).catch(() => null);
  const local = !batch?.ok;
  // Используем прежний кэш опорных точек, когда прогноз всей зоны недоступен.
  const cities = await Promise.all(RF_GRID.map(async pt => {
    if (!local) {
      const node = batch.nodes.find(n => n.lat === pt.lat && n.lng === pt.lng);
      return {...pt, assess: node, weather: {current: node?.current, cache: batch.cache, source: batch.source}};
    }
    const weather = await API.get(`/api/rf/weather?lat=${pt.lat}&lng=${pt.lng}`).catch(() => null);
    const assess = weather?.ok
      ? await API.post('/api/rf/assess', {...params, lat: pt.lat, lng: pt.lng}).catch(() => null)
      : null;
    return {...pt, assess, weather};
  }));
  if (revision !== weatherRevision) return;
  S.weatherGrid = cities;
  S.weatherNodes = local
    ? cities.map(pt => ({...pt, current: pt.weather?.current, level: pt.assess?.level}))
    : batch.nodes;
  S.weatherStale = batch?.cache === 'stale' || cities.some(pt => pt.weather?.cache === 'stale');
  renderWeatherField();
}

const WEATHER_SCALES = {
  risk: {
    stops: ['green', 'yellow', 'orange', 'red'].map((level, i) => [i, LEVEL_COLOR[level], LEVEL_RU[level]]),
    value: node => ['green', 'yellow', 'orange', 'red'].indexOf(node.level),
  },
  wind: {
    colors: ['#016e75','#74d5ba','#ffd149','#ac3434'], unit: 'м/с', label: 'Ветер',
    value: node => node.current?.wind_speed_10m,
  },
  temperature: {
    colors: ['#44329c','#307cc4','#42c1cc','#fff0a1'], unit: '°C', label: 'Температура',
    value: node => node.current?.temperature_2m,
  },
};

function numericStops(scale, samples) {
  if (!samples.length) return [];
  const values = samples.map(node => node.value);
  const min = Math.min(...values), max = Math.max(...values);
  const label = value => value.toLocaleString('ru', {maximumFractionDigits: 2}) + ' ' + scale.unit;
  if (max === min) return [[min, scale.colors[1], label(min)]];
  return scale.colors.map((color, i) => {
    const value = min + (max - min) * i / (scale.colors.length - 1);
    return [value, color, label(value)];
  });
}

let fieldRevision = 0;
function updateFieldImage(url) {
  const revision = ++fieldRevision;
  const source = S.map.getSource('weather-field-src');
  const upload = () => {
    if (revision !== fieldRevision) return;
    if (source.loaded()) source.updateImage({url});
    else source.once('data', () => requestAnimationFrame(upload));
  };
  upload();
}

function renderWeatherField() {
  const metric = el('weatherMetric').value;
  const scale = WEATHER_SCALES[metric];
  const samples = S.weatherNodes.map(node => ({...node, value: scale.value(node)})).filter(node =>
    Number.isFinite(node.value) && (metric !== 'risk' || node.value >= 0));
  const legend = scale.stops || numericStops(scale, samples);
  const stops = legend.map(([value, hex]) => ({
    value, rgb: hex.slice(1).match(/../g).map(channel => parseInt(channel, 16)),
  }));
  el('weatherLegend').innerHTML = metric === 'risk'
    ? legend.map(([, color, label]) => `<span><i class="sq" style="background:${color}"></i>${label}</span>`).join('')
    : legend.length ? `<b>${scale.label}</b><div class="weather-ramp"><span>${legend[0][2]}</span>
        <i style="background:${legend.length === 1 ? legend[0][1] : 'linear-gradient(90deg,' + legend.map(stop => stop[1]).join(',') + ')'}"></i>
        <span>${legend.length === 1 ? 'одинаково по зоне' : legend.at(-1)[2]}</span></div>` : '';
  // Цвет и подпись маркера относятся к показателю, выбранному для заливки.
  const entries = S.weatherGrid || [];
  const expr = ['interpolate', ['linear'], ['get','metric']];
  for (const [value, color] of legend) expr.push(value, color);
  const pointColor = metric === 'risk' ? ['get','color'] : legend.length < 2 ? legend[0]?.[1] || LEVEL_COLOR.gray : expr;
  S.map.setPaintProperty('grid-circles','circle-color', ['case',['has','metric'], pointColor, LEVEL_COLOR.gray]);
  S.map.setPaintProperty('grid-circles','circle-stroke-color','#fff');
  renderWeatherGrid(entries, metric);
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 128;
  const ctx = canvas.getContext('2d');
  if (samples.length >= 2) {
    const [[west, south], [east, north]] = ZONE_BOUNDS;
    const longitudeScale = Math.cos((south + north) / 2 * Math.PI / 180);
    const image = ctx.createImageData(canvas.width, canvas.height);
    for (let y = 0; y < canvas.height; y++) {
      const lat = north - (north - south) * (y + .5) / canvas.height;
      for (let x = 0; x < canvas.width; x++) {
        const lng = west + (east - west) * (x + .5) / canvas.width;
        let weightSum = 0;
        let valueSum = 0;
        for (const sample of samples) {
          const squared = (lat - sample.lat) ** 2 + ((lng - sample.lng) * longitudeScale) ** 2;
          const weight = 1 / Math.max(squared, 1e-8);
          weightSum += weight;
          valueSum += weight * sample.value;
        }
        const value = Math.max(stops[0].value, Math.min(stops.at(-1).value, valueSum / weightSum));
        const hi = stops.length === 1 ? 0 : stops.findIndex((stop, i) => i > 0 && value <= stop.value);
        const low = stops[Math.max(0, hi - 1)], high = stops[hi];
        const mix = high === low ? 0 : (value - low.value) / (high.value - low.value);
        const offset = (y * canvas.width + x) * 4;
        for (let channel = 0; channel < 3; channel++) {
          image.data[offset + channel] = low.rgb[channel] + (high.rgb[channel] - low.rgb[channel]) * mix;
        }
        image.data[offset + 3] = 255;
      }
    }
    ctx.putImageData(image, 0, 0);
  }
  updateFieldImage(canvas.toDataURL());
  const covered = samples.length >= 2;
  el('weatherCoverage').textContent = covered
    ? `Оценка между узлами прогноза · узлов с данными: ${samples.length} из ${S.weatherNodes.length}${S.weatherStale ? ' · устаревший кэш' : ''}`
    : 'Для заливки недостаточно данных';
  if (covered && metric === 'risk' && samples.every(node => node.level === samples[0].level)) {
    el('weatherCoverage').textContent += ` · Во всех узлах: ${LEVEL_RU[samples[0].level].toLowerCase()}`;
  }
  el('rfStatus').textContent = covered ? 'Погода загружена' : 'Неполные данные о погоде';
}

// =========================================================================
// Рендеринг слоёв
// =========================================================================
function renderMETAR(obs) {
  const features = obs.filter(o => o.lng >= ZONE_BOUNDS[0][0] && o.lng <= ZONE_BOUNDS[1][0] && o.lat >= ZONE_BOUNDS[0][1] && o.lat <= ZONE_BOUNDS[1][1]).map(o => ({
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

function renderWeatherGrid(pts, metric) {
  const features = pts.map(pt => {
    const level = pt.assess?.level || 'gray';
    const color = LEVEL_COLOR[level] || LEVEL_COLOR.gray;
    const scale = WEATHER_SCALES[metric];
    const value = scale.value({level, current: pt.weather?.current});
    return {
      type: 'Feature',
      geometry: {type: 'Point', coordinates: [pt.lng, pt.lat]},
      properties: {
        id: pt.id, label: pt.label, color,
        level, level_ru: LEVEL_RU[level] || level,
        ...(Number.isFinite(value) && (metric !== 'risk' || value >= 0) ? {metric: value} : {}),
        weather_line: metric === 'risk' ? weatherLine(pt.weather) :
          Number.isFinite(value) ? value.toLocaleString('ru', {maximumFractionDigits: 1}) + ' ' + scale.unit : 'Нет данных',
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
  show(['weather-field','grid-circles','grid-labels'], el('lyrWeather').checked);
  el('weatherMetric').disabled = !el('lyrWeather').checked;
  el('zoneLegend').hidden = !el('lyrWeather').checked;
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

let pointRevision = 0;
async function assessPoint(lat, lng, label) {
  const revision = ++pointRevision;
  S.pointUnderReview = [lat, lng, label];
  el('pointResult').textContent = `Оценка ${label} (${lat.toFixed(3)}, ${lng.toFixed(3)})…`;
  try {
    const r = await API.post('/api/rf/assess', {lat, lng, ...flightInputs()});
    if (revision !== pointRevision) return;
    if (!r.ok) throw new Error(r.detail || 'Оценка недоступна');
    const color = LEVEL_COLOR[r.level] || '#74839f';
    const blocks = (r.hard_blocks || []).map(x => `<div class="badbox">⛔ ${esc(x)}</div>`).join('');
    const warns = (r.warnings || []).map(x => `<div class="warnbox">⚠ ${esc(x)}</div>`).join('');
    const factors = (r.factors || []).map(f =>
      `<div class="kv"><span class="k">${esc(f.name)}</span><span>${esc(f.value)}</span></div>`).join('');
    el('pointResult').innerHTML =
      `<div class="card-result">
         <b>Точка ${esc(label)}:</b> <span class="level-${r.level}">${esc(LEVEL_RU[r.level] || r.level)}</span>
         <div class="src-note">${esc(r.uas)} · ${lat.toFixed(3)}, ${lng.toFixed(3)}</div>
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
    if (revision === pointRevision) el('pointResult').textContent = err.message;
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
  routeRevision++;
  el('calcRoute').disabled = false;
  el('routeResult').textContent = '';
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
let routeRevision = 0;
async function calculateRoute() {
  const revision = ++routeRevision;
  if (!S.ptA || !S.ptB) {
    el('routeResult').innerHTML = '<div class="warnbox">Выберите точки А и Б на карте</div>';
    return;
  }
  el('routeResult').innerHTML = 'Расчёт…';
  el('calcRoute').disabled = true;
  try {
    const r = await API.post('/api/rf/route-energy', {
      from_lat: S.ptA[1], from_lng: S.ptA[0],
      to_lat: S.ptB[1], to_lng: S.ptB[0],
      ...flightInputs(),
    });
    if (revision !== routeRevision) return;
    if (!r.ok) throw new Error(r.detail || 'Расчёт недоступен');
    const cls = r.can_complete ? 'okbox' : 'badbox';
    const warns = (r.warnings || []).map(x => `<div class="warnbox">⚠ ${esc(x)}</div>`).join('');
    el('routeResult').innerHTML = `<div class="card-result">
      <div class="${cls}">${r.can_complete ? '✓ Заряда достаточно' : '⛔ Недостаточно заряда'}</div>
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
    if (revision === routeRevision) el('routeResult').innerHTML = `<div class="badbox">${esc(err.message)}</div>`;
  } finally {
    if (revision === routeRevision) el('calcRoute').disabled = false;
  }
}
el('calcRoute').onclick = calculateRoute;

// =========================================================================
// Переключение слоёв
// =========================================================================
['lyrMetar','lyrWeather','lyrCities','lyrZones'].forEach(id => {
  el(id)?.addEventListener('change', updateLayers);
});

function refreshFlightAssessment() {
  showUasTemperature();
  loadWeatherGrid();
  if (S.pointUnderReview) assessPoint(...S.pointUnderReview);
  if (S.ptA && S.ptB && el('routeResult').textContent) calculateRoute();
}
el('uasSelect').addEventListener('change', refreshFlightAssessment);
el('payloadKg').addEventListener('change', refreshFlightAssessment);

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
