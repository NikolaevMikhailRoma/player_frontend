// --- Простые элементы UI ---
const BASE = window.PLAYER_BASE;
const statusEl = document.getElementById('status');
const syncBtn = document.getElementById('syncBtn');
const vid = document.getElementById('vid');
const stemsRoot = document.getElementById('stemsRoot');
const master = document.getElementById('masterVolume');
const masterVal = document.getElementById('masterVal');

function fmt(p) { return Math.round(p) + '%'; }

// --- Web Audio ---
const ctx = new (window.AudioContext || window.webkitAudioContext)();
const masterGain = ctx.createGain();
masterGain.connect(ctx.destination);
masterGain.gain.value = 1.0;

const state = {
  loaded: false,
  playing: false,
  stems: [], // { label, url, buffer, gain, slider }
  session: null, // { startedAtCtx, sources: [AudioBufferSourceNode] }
};

function setVolumes() {
  masterGain.gain.value = parseFloat(master.value) / 100;
  masterVal.textContent = fmt(master.value);
  for (const s of state.stems) {
    if (s.gain) s.gain.gain.value = parseFloat(s.slider.value) / 100;
  }
}

function buildStemRow(stem) {
  const row = document.createElement('div');
  row.className = 'row';
  const lab = document.createElement('div');
  lab.className = 'label';
  lab.textContent = stem.label;

  const slider = document.createElement('input');
  slider.type = 'range'; slider.min = '0'; slider.max = '100'; slider.value = '100';
  const val = document.createElement('div'); val.textContent = '100%';

  slider.addEventListener('input', () => {
    val.textContent = fmt(slider.value);
    setVolumes();
  });

  row.appendChild(lab); row.appendChild(slider); row.appendChild(val);
  stem.slider = slider;
  return row;
}

function clearSession() {
  if (state.session && state.session.sources) {
    for (const src of state.session.sources) {
      try { src.stop(0); } catch (_) {}
    }
  }
  state.session = null;
}

function startSessionFrom(offsetSec) {
  clearSession();
  const sources = [];
  for (const s of state.stems) {
    const src = ctx.createBufferSource();
    src.buffer = s.buffer;
    src.connect(s.gain);
    try { src.start(0, Math.max(0, offsetSec)); } catch (_) {}
    sources.push(src);
  }
  state.session = { startedAtCtx: ctx.currentTime - offsetSec, sources };
}

function currentAudioTime() {
  if (!state.session) return 0;
  return ctx.currentTime - state.session.startedAtCtx;
}

// Мягкая ресинхронизация, если дрейф >120 мс
const DRIFT_HARD = 0.12;
let driftTimer = null;

function scheduleDriftCheck() {
  if (driftTimer) clearInterval(driftTimer);
  driftTimer = setInterval(() => {
    if (!state.playing) return;
    const v = vid.currentTime || 0;
    const a = currentAudioTime() || 0;
    if (Math.abs(v - a) > DRIFT_HARD) {
      startSessionFrom(vid.currentTime || 0);
    }
  }, 1000);
}

async function decodeStem(url) {
  const resp = await fetch(url, { cache: 'no-store' });
  const buf = await resp.arrayBuffer();
  return await new Promise((resolve, reject) => {
    ctx.decodeAudioData(buf, resolve, reject);
  });
}

async function loadAll() {
  statusEl.textContent = 'Загрузка…';
  const r = await fetch('/stems/' + encodeURIComponent(BASE), { cache: 'no-store' });
  if (!r.ok) {
    statusEl.textContent = 'Ошибка: не найдено видео/стемы';
    return;
  }
  const data = await r.json();
  vid.src = data.video.url;
  vid.muted = true;

  // Гарантируем чистый список (сервер уже устранил дубликаты по лейблу)
  state.stems = [];
  stemsRoot.innerHTML = '';

  // Стабильный порядок уже обеспечен сервером, просто рендерим и декодируем
  for (const it of data.stems) {
    const stem = { label: it.label, url: it.url };
    const row = buildStemRow(stem);
    stemsRoot.appendChild(row);

    // Декодируем последовательно (меньше нагрузка на память/CPU)
    stem.buffer = await decodeStem(stem.url);

    // Для каждой дор. создаём Gain и цепляем к мастеру
    stem.gain = ctx.createGain();
    stem.gain.gain.value = 1.0;
    stem.gain.connect(masterGain);

    state.stems.push(stem);
  }

  setVolumes();
  state.loaded = true;
  statusEl.textContent = 'Готово';
  statusEl.classList.add('ok');
}

function wireEvents() {
  syncBtn.title = 'Пересобрать аудио-источники под текущее время видео (если случился дрейф)';

  vid.addEventListener('play', async () => {
    await ctx.resume(); // чтобы звук стартовал по жесту
    if (!state.loaded) {
      statusEl.textContent = 'Подготовка аудио…';
      await loadAll();
    }
    startSessionFrom(vid.currentTime || 0);
    scheduleDriftCheck();
    state.playing = true;
  });

  vid.addEventListener('pause', () => {
    clearSession();
    state.playing = false;
  });

  vid.addEventListener('seeking', () => {
    if (state.playing) startSessionFrom(vid.currentTime || 0);
  });

  vid.addEventListener('ratechange', () => {
    // В Web Audio нет time-stretch без питч-шейпинга — держи скорость видео = 1.0 для идеальной синхры
  });

  vid.addEventListener('ended', () => {
    clearSession();
    state.playing = false;
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && state.playing) {
      startSessionFrom(vid.currentTime || 0);
    }
  });

  syncBtn.addEventListener('click', () => {
    if (!state.loaded) return;
    startSessionFrom(vid.currentTime || 0);
    statusEl.textContent = 'Синхронизировано';
    setTimeout(() => { statusEl.textContent = 'Готово'; }, 800);
  });

  master.addEventListener('input', setVolumes);
}

(function init() {
  wireEvents();
  // Можно лениво грузить (по Play), либо сразу раскомментируй:
  // loadAll();
})();