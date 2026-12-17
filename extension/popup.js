/* ytclip popup — talks to the local engine on 127.0.0.1 */

const API = 'http://127.0.0.1:8791';
const POLL_MS = 1000;
const POLL_DOWN_MS = 3000;
const PREFS_KEY = 'ytclip-prefs';
const DISMISS_KEY = 'ytclip-dismissed';
const SNAPSHOT_KEY = 'ytclip-last-jobs';
const TRANSCRIPT_KEY = 'ytclip-transcript';
const MAX_DISMISSED = 60;

const $ = (id) => document.getElementById(id);

let pollTimer = null;
let polling = false;
let failures = 0;
let sawLive = false;
let engineUp = true;
// Capabilities the running engine advertised. Pause/resume only appear when
// the engine says it understands them, so an older engine never shows a
// control that would just fail.
let features = new Set();
let lastJobs = [];
let dismissed = new Set();
let lastSnapshotJson = '';
const rows = new Map(); // job id -> { el, refs... }

// Size estimates are computed by the engine (one extraction per video, cached
// on disk) and remembered here for as long as the popup lives.
const ESTIMATE_DEBOUNCE_MS = 400;
const ESTIMATE_CACHE_MS = 10 * 60 * 1000;
const estimates = new Map(); // key -> { at, data }
let estimateTimer = null;
let estimateAbort = null;
let estimateSeq = 0;

/* ------------------------------------------------------------------ util */

function toClock(totalSeconds) {
  const total = Math.max(0, Math.round(totalSeconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  const pad = (value) => String(value).padStart(2, '0');
  return hours
    ? `${hours}:${pad(minutes)}:${pad(seconds)}`
    : `${minutes}:${pad(seconds)}`;
}

// Explorer's convention (1024-based, labelled MB) so the estimate and the file
// it becomes look like the same number.
function formatSize(bytes) {
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = Math.max(0, Number(bytes) || 0);
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit === 0 || value >= 100 ? 0 : 1;
  return `${value.toFixed(digits)} ${units[unit]}`;
}

function formatSpan(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) return `${total}s`;
  return toClock(total);
}

async function request(path, { method = 'GET', body, timeout = 10000, signal } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const relay = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', relay, { once: true });
  }
  try {
    const response = await fetch(API + path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.error || `Engine returned ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return data;
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', relay);
  }
}

// chrome.storage can wedge (rare, but it has been seen). Never let that keep
// the popup from drawing: everything local gets a deadline.
function within(promise, ms, fallback) {
  return Promise.race([
    Promise.resolve(promise).catch(() => fallback),
    new Promise((resolve) => setTimeout(() => resolve(fallback), ms)),
  ]);
}

/* --------------------------------------------------------- engine status */

function setEngine(up, label) {
  engineUp = up;
  const engine = $('engine');
  engine.classList.toggle('is-up', up);
  engine.classList.toggle('is-down', !up);
  $('engineText').textContent = label || (up ? 'engine ready' : 'offline');
  $('offline').classList.toggle('hidden', up);
}

function setEnginePending() {
  $('engineText').textContent = 'connecting';
  $('offline').classList.add('hidden');
}

async function checkEngine() {
  try {
    const info = await request('/api/health', { timeout: 4000 });
    features = new Set(Array.isArray(info.features) ? info.features : []);
    // An engine that cannot do transcripts must not show a button for them.
    $('transcriptBtn').classList.toggle('hidden', !features.has('transcript'));
    setEngine(true, info.deno ? 'engine ready' : 'engine ready · no JS runtime');
    return info;
  } catch {
    setEngine(false);
    return null;
  }
}

/* -------------------------------------------------------------- the page */

function timeFromUrl(raw) {
  if (!raw) return null;
  if (/^\d+$/.test(raw)) return Number(raw);
  let seconds = 0;
  let found = false;
  for (const match of raw.matchAll(/(\d+)([hms])/g)) {
    found = true;
    const amount = Number(match[1]);
    seconds += match[2] === 'h' ? amount * 3600 : match[2] === 'm' ? amount * 60 : amount;
  }
  return found ? seconds : null;
}

async function prefill() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.url) return;
    if (!/(^|\.)youtube\.com\/|^https?:\/\/youtu\.be\//.test(tab.url)) return;

    $('url').value = tab.url;

    const parsed = new URL(tab.url);
    const start = timeFromUrl(parsed.searchParams.get('t') || parsed.searchParams.get('start'));
    if (start) $('start').value = toClock(start);
  } catch {
    /* no tab access; the user can paste instead */
  }
}

async function loadPrefs() {
  const stored = await within(chrome.storage.local.get(PREFS_KEY), 1500, {});
  const prefs = stored && stored[PREFS_KEY];
  if (!prefs) return;
  if (prefs.quality) $('quality').value = prefs.quality;
  $('audioOnly').checked = Boolean(prefs.audioOnly);
  $('forceKeyframes').checked = Boolean(prefs.forceKeyframes);
}

function savePrefs() {
  const prefs = {
    quality: $('quality').value,
    audioOnly: $('audioOnly').checked,
    forceKeyframes: $('forceKeyframes').checked,
  };
  chrome.storage.local.set({ [PREFS_KEY]: prefs }).catch(() => {});
}

async function loadDismissed() {
  const stored = await within(chrome.storage.local.get(DISMISS_KEY), 1500, {});
  const list = stored && stored[DISMISS_KEY];
  if (Array.isArray(list)) dismissed = new Set(list);
}

function rememberDismissed() {
  const list = [...dismissed].slice(-MAX_DISMISSED);
  dismissed = new Set(list);
  chrome.storage.local.set({ [DISMISS_KEY]: list }).catch(() => {});
}

// The last list the engine sent, so the popup shows something the instant it
// opens instead of a blank panel while the engine goes quiet under load.
async function loadSnapshot() {
  const stored = await within(chrome.storage.local.get(SNAPSHOT_KEY), 1500, {});
  const jobs = stored && stored[SNAPSHOT_KEY];
  // A live answer always wins; the snapshot is only there to fill the first
  // moments after the popup opens.
  if (sawLive || !Array.isArray(jobs) || !jobs.length) return;
  renderJobs(jobs);
}

// Only the fields a first paint needs. Dropping percent/speed/eta keeps the
// snapshot stable so it is written when something actually changes rather than
// on every polling tick.
function saveSnapshot(jobs) {
  // An empty list is never worth remembering: on the next open the snapshot is
  // only used when it has something to show.
  if (!jobs.length) return;
  const slim = jobs.map(({ log, percent, speed, eta, ...rest }) => rest);
  const json = JSON.stringify(slim);
  if (json === lastSnapshotJson) return;
  lastSnapshotJson = json;
  chrome.storage.local.set({ [SNAPSHOT_KEY]: slim }).catch(() => {});
}

/* ------------------------------------------------------- trim timeline */

// The timeline is driven by the same estimate response as the size readout:
// its `duration` gives the full bar, and dragging writes the same clock text
// the From/To fields take, so either one can be edited afterwards.
let timelineTotal = 0;
let timelineUrl = '';
let timelineDrag = null;

// Mirrors the engine's parse_time: 240, 4:00 or 1:02:03. Returns null when
// the text is not a time (so half-typed input does not move the handles).
function parseTimeValue(raw) {
  const value = String(raw || '').trim();
  if (!value) return null;
  if (/^\d+(\.\d+)?$/.test(value)) return Math.round(Number(value));
  let match = /^(\d+):([0-5]?\d)$/.exec(value);
  if (match) return Number(match[1]) * 60 + Number(match[2]);
  match = /^(\d+):([0-5]?\d):([0-5]?\d)$/.exec(value);
  if (match) return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
  return null;
}

function clampTime(seconds) {
  return Math.max(0, Math.min(timelineTotal, seconds));
}

function typedStart() {
  const value = parseTimeValue($('start').value);
  return value === null ? 0 : clampTime(value);
}

function typedEnd() {
  const value = parseTimeValue($('end').value);
  return value === null ? timelineTotal : clampTime(value);
}

function resetTimeline() {
  timelineTotal = 0;
  timelineUrl = '';
  timelineDrag = null;
  $('timeline').classList.add('hidden');
  $('timelineTrack').classList.remove('is-dragging');
  $('trimStart').classList.remove('is-dragging');
  $('trimEnd').classList.remove('is-dragging');
}

function syncTimeline() {
  if (!timelineTotal) return;
  $('timeline').classList.remove('hidden');

  const start = typedStart();
  const end = typedEnd();
  const explicitEnd = parseTimeValue($('end').value) !== null;
  const startPct = (start / timelineTotal) * 100;
  const endPct = (end / timelineTotal) * 100;

  $('trimStart').style.left = `${startPct}%`;
  $('trimEnd').style.left = `${endPct}%`;
  $('timelineSelection').style.left = `${startPct}%`;
  $('timelineSelection').style.width = `${Math.max(0, endPct - startPct)}%`;

  const startHandle = $('trimStart');
  startHandle.setAttribute('aria-valuemin', '0');
  startHandle.setAttribute('aria-valuemax', String(timelineTotal));
  startHandle.setAttribute('aria-valuenow', String(start));
  startHandle.setAttribute('aria-valuetext', toClock(start));

  const endHandle = $('trimEnd');
  endHandle.setAttribute('aria-valuemin', '0');
  endHandle.setAttribute('aria-valuemax', String(timelineTotal));
  endHandle.setAttribute('aria-valuenow', String(end));
  endHandle.setAttribute('aria-valuetext', explicitEnd ? toClock(end) : `end, ${toClock(timelineTotal)}`);

  $('timelineReadout').textContent = `${toClock(start)} → ${explicitEnd ? toClock(end) : toClock(timelineTotal)}`;
  $('timelineMid').textContent = toClock(Math.round(timelineTotal / 2));
  $('timelineEnd').textContent = toClock(timelineTotal);
}

function adoptTimeline(url, data) {
  const duration = Number(data && data.duration);
  if (!url || !Number.isFinite(duration) || duration < 1) {
    resetTimeline();
    return;
  }
  timelineTotal = Math.max(1, Math.floor(duration));
  timelineUrl = url;
  syncTimeline();
}

function timeAtClientX(clientX) {
  const rect = $('timelineTrack').getBoundingClientRect();
  if (!rect.width) return 0;
  const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
  return Math.round(ratio * timelineTotal);
}

function moveTimelineHandle(which, seconds) {
  if (!timelineTotal) return;
  if (which === 'start') {
    // Stay at least one second before the end so the slice is never empty.
    const maxStart = Math.max(0, Math.min(timelineTotal - 1, typedEnd() - 1));
    $('start').value = toClock(Math.max(0, Math.min(maxStart, Math.round(seconds))));
  } else {
    const minEnd = Math.min(timelineTotal, typedStart() + 1);
    const value = Math.min(timelineTotal, Math.max(minEnd, Math.round(seconds)));
    // At the far right "to the end" is the same as leaving To blank.
    $('end').value = value >= timelineTotal ? '' : toClock(value);
  }
  syncTimeline();
}

function beginTimelineDrag(event) {
  if (!timelineTotal || event.button !== 0 || event.isPrimary === false) return;
  // A debounced estimate from before the drag must not read the half-dragged
  // fields; the release will ask for the final range instead.
  if (estimateTimer) {
    clearTimeout(estimateTimer);
    estimateTimer = null;
  }
  let which = null;
  const handle = event.target.closest ? event.target.closest('.timeline-handle') : null;
  if (handle) which = handle.id === 'trimStart' ? 'start' : 'end';

  const time = timeAtClientX(event.clientX);
  if (!which) {
    // Clicking the bar sends the nearer handle to that spot.
    which = Math.abs(time - typedStart()) <= Math.abs(time - typedEnd()) ? 'start' : 'end';
  }

  event.preventDefault();
  timelineDrag = { which, pointerId: event.pointerId };
  const track = $('timelineTrack');
  const active = which === 'start' ? $('trimStart') : $('trimEnd');
  track.classList.add('is-dragging');
  active.classList.add('is-dragging');
  active.focus({ preventScroll: true });
  try { track.setPointerCapture(event.pointerId); } catch { /* older browser */ }
  moveTimelineHandle(which, time);
}

function onTimelinePointerMove(event) {
  if (!timelineDrag || event.pointerId !== timelineDrag.pointerId) return;
  event.preventDefault();
  moveTimelineHandle(timelineDrag.which, timeAtClientX(event.clientX));
}

function endTimelineDrag(event) {
  if (!timelineDrag || (event && event.pointerId !== timelineDrag.pointerId)) return;
  const track = $('timelineTrack');
  if (event && track.hasPointerCapture && track.hasPointerCapture(event.pointerId)) {
    try { track.releasePointerCapture(event.pointerId); } catch { /* already gone */ }
  }
  timelineDrag = null;
  track.classList.remove('is-dragging');
  $('trimStart').classList.remove('is-dragging');
  $('trimEnd').classList.remove('is-dragging');
  scheduleEstimate();
}

function onTimelineKey(event) {
  if (!timelineTotal) return;
  const which = event.currentTarget.id === 'trimStart' ? 'start' : 'end';
  const step = event.shiftKey ? 10 : 1;
  const page = Math.max(1, Math.round(timelineTotal / 10));
  let value = which === 'start' ? typedStart() : typedEnd();
  switch (event.key) {
    case 'ArrowLeft':
    case 'ArrowDown': value -= step; break;
    case 'ArrowRight':
    case 'ArrowUp': value += step; break;
    case 'PageDown': value -= page; break;
    case 'PageUp': value += page; break;
    case 'Home': value = 0; break;
    case 'End': value = timelineTotal; break;
    default: return;
  }
  event.preventDefault();
  moveTimelineHandle(which, value);
  scheduleEstimate();
}

function onUrlInput() {
  if (timelineUrl && $('url').value.trim() !== timelineUrl) resetTimeline();
  scheduleEstimate();
}

/* ------------------------------------------------------- size before download */

function clearEstimate() {
  const el = $('estimate');
  el.classList.add('hidden');
  el.classList.remove('is-busy', 'is-unknown');
  $('estimateSize').textContent = '';
  $('estimateMeta').textContent = '';
}

function showEstimateBusy() {
  const el = $('estimate');
  el.classList.remove('hidden', 'is-unknown');
  el.classList.add('is-busy');
  $('estimateSize').textContent = 'Checking size…';
  $('estimateMeta').textContent = 'reading the video once';
}

function showEstimateUnknown(reason) {
  const el = $('estimate');
  el.classList.remove('hidden', 'is-busy');
  el.classList.add('is-unknown');
  $('estimateSize').textContent = 'Size unknown';
  $('estimateMeta').textContent = reason || 'the engine could not size this one';
}

function showEstimate(data) {
  const est = data && data.estimate;
  if (!est || !est.bytes) {
    showEstimateUnknown(data && data.note);
    return;
  }
  const el = $('estimate');
  el.classList.remove('hidden', 'is-busy', 'is-unknown');
  $('estimateSize').textContent = `≈ ${formatSize(est.bytes)}`;
  const bits = [est.quality];
  if (est.span) bits.push(formatSpan(est.span));
  bits.push(est.basis === 'measured' ? 'from your last clip' : 'estimated');
  $('estimateMeta').textContent = bits.join(' · ');
}

function estimatePayload() {
  const url = $('url').value.trim();
  if (!/^https?:\/\//i.test(url)) return null;
  return {
    url,
    start: $('start').value.trim() || '0:00',
    end: $('end').value.trim() || null,
    maxHeight: Number($('quality').value),
    audioOnly: $('audioOnly').checked,
  };
}

function estimateKey(spec) {
  return [spec.url, spec.start, spec.end || '', spec.maxHeight, spec.audioOnly ? 'a' : 'v'].join('|');
}

async function runEstimate() {
  estimateTimer = null;
  if (timelineDrag) return;
  const spec = estimatePayload();
  if (!spec) {
    clearEstimate();
    resetTimeline();
    return;
  }

  const key = estimateKey(spec);
  const cached = estimates.get(key);
  if (cached && Date.now() - cached.at < ESTIMATE_CACHE_MS) {
    adoptTimeline(spec.url, cached.data);
    showEstimate(cached.data);
    return;
  }

  // Only one question in flight. Typing over a pending estimate abandons it
  // instead of letting two slow extractions fight for the same answer.
  if (estimateAbort) estimateAbort.abort();
  const controller = new AbortController();
  estimateAbort = controller;
  const seq = ++estimateSeq;
  showEstimateBusy();

  try {
    const data = await request('/api/estimate', {
      method: 'POST',
      body: spec,
      timeout: 60000,
      signal: controller.signal,
    });
    estimates.set(key, { at: Date.now(), data });
    if (seq === estimateSeq) {
      adoptTimeline(spec.url, data);
      showEstimate(data);
    }
  } catch (error) {
    if (seq !== estimateSeq || controller.signal.aborted) return;
    const message = String((error && error.message) || '');
    // A network failure is not "unknown size": the offline banner covers it.
    if (/failed to fetch|network/i.test(message)) {
      clearEstimate();
      resetTimeline();
      return;
    }
    if (/abort/i.test(message)) {
      clearEstimate();
      return;
    }
    if (/could not read that video/i.test(message)) resetTimeline();
    showEstimateUnknown(message.slice(0, 80));
  } finally {
    if (estimateAbort === controller) estimateAbort = null;
  }
}

function scheduleEstimate() {
  clearTimeout(estimateTimer);
  estimateTimer = setTimeout(runEstimate, ESTIMATE_DEBOUNCE_MS);
}

/* ------------------------------------------------------------ transcript */

// One transcript is on screen at a time. It is read from the captions the
// site publishes, and only transcribed locally when there are none and the
// user asks for that. The engine owns the task; this only polls and draws it.
let transcript = null;
let transcriptBusy = false;
let transcriptSaved = '';
let copyTimer = null;

// Auto-caption lists can run to 150+ languages; the ones people reach for
// most sit at the top of the list instead of strictly alphabetical.
const COMMON_LANGS = [
  'en', 'en-US', 'en-GB', 'es', 'fr', 'de', 'it', 'pt', 'pt-BR', 'ru', 'ar',
  'hi', 'ja', 'ko', 'zh', 'zh-Hans', 'zh-Hant', 'id', 'tr', 'nl', 'pl', 'uk',
  'vi', 'th',
];
let displayNames = null;

function languageName(code) {
  try {
    displayNames = displayNames || new Intl.DisplayNames(['en'], { type: 'language' });
    return displayNames.of(code) || code;
  } catch {
    return code;
  }
}

function languageOrder(a, b) {
  const rank = (code) => {
    const index = COMMON_LANGS.indexOf(code);
    return index === -1 ? COMMON_LANGS.length : index;
  };
  return rank(a.code) - rank(b.code) || a.code.localeCompare(b.code);
}

function rangeText(start, end) {
  const begin = Number(start) || 0;
  if (begin === 0 && end === null) return 'whole video';
  return `${toClock(begin)} → ${end === null || end === undefined ? 'end' : toClock(end)}`;
}

function transcriptStageLabel(stage) {
  switch (stage) {
    case 'reading': return 'Reading what this site offers…';
    case 'downloading': return 'Fetching the caption track…';
    case 'audio': return 'Downloading the audio…';
    case 'converting': return 'Preparing the audio…';
    case 'transcribing': return 'Transcribing on this computer…';
    default: return 'Working…';
  }
}

function saveTranscriptRef(id) {
  const ref = id ? { id, at: Date.now() } : null;
  chrome.storage.local.set({ [TRANSCRIPT_KEY]: ref }).catch(() => {});
}

function fillLanguages(task, select) {
  const list = Array.isArray(task.languages) ? task.languages : [];
  select.innerHTML = '';
  if (list.length <= 1) {
    select.classList.add('hidden');
    return;
  }
  const addGroup = (label, entries) => {
    if (!entries.length) return;
    const group = document.createElement('optgroup');
    group.label = label;
    for (const entry of entries) {
      const option = document.createElement('option');
      option.value = entry.code;
      option.textContent = `${languageName(entry.code)} · ${entry.code}`;
      group.appendChild(option);
    }
    select.appendChild(group);
  };
  const manual = list.filter((entry) => !entry.auto).sort(languageOrder);
  const auto = list.filter((entry) => entry.auto).sort(languageOrder);
  addGroup('Published captions', manual);
  addGroup('Auto-generated captions', auto);
  if ([...select.options].some((option) => option.value === task.language)) {
    select.value = task.language;
  }
  select.classList.remove('hidden');
}

function renderTranscriptResult(task) {
  const select = $('trLang');
  fillLanguages(task, select);
  const pickerShown = !select.classList.contains('hidden');

  const words = task.words ? `${task.words} words` : '';
  let kind = 'published captions';
  if (task.source === 'whisper') kind = 'transcribed locally';
  else if (task.auto) kind = 'auto-generated captions';
  // The picker already names the language; say it once.
  $('trBadge').textContent = [
    pickerShown ? '' : task.language, kind, words,
  ].filter(Boolean).join(' · ');

  const text = $('trText');
  text.textContent = task.text || '';
  text.scrollTop = 0;

  $('trCopy').textContent = 'Copy text';
  $('trSave').disabled = false;
  $('trSave').textContent = 'Save .txt';
  $('trSave').classList.remove('hidden');
  $('trSaved').textContent = '';
  $('trReveal').classList.add('hidden');
  transcriptSaved = '';
}

function renderTranscript(task) {
  transcript = task;

  const panel = $('transcript');
  panel.classList.remove('hidden');
  panel.closest('.app').classList.add('has-transcript');
  panel.dataset.status = task.status;
  $('trMeta').textContent = rangeText(task.start, task.end);
  $('trTitle').textContent = task.title || shortSource(task);
  $('trTitle').title = task.title || '';

  const running = task.status === 'running';
  const done = task.status === 'done';
  const empty = task.status === 'empty';
  const failed = task.status === 'error' || task.status === 'cancelled';

  $('trProgress').classList.toggle('hidden', !running);
  $('trResult').classList.toggle('hidden', !done);
  $('trOffer').classList.toggle('hidden', !empty);
  $('trError').classList.toggle('hidden', !failed);

  if (running) {
    const percent = Math.max(0, Math.min(100, Number(task.percent) || 0));
    $('trStage').textContent = transcriptStageLabel(task.stage);
    $('trPct').textContent = percent >= 1 ? `${percent.toFixed(0)}%` : '';
    $('trFill').style.width = `${percent}%`;
    $('trCancel').disabled = false;
    return;
  }

  if (done) {
    renderTranscriptResult(task);
    return;
  }

  if (empty) {
    $('trOfferMsg').textContent = task.error || 'This site publishes no captions for this video.';
    const can = Boolean(task.canTranscribe);
    $('trTranscribe').classList.toggle('hidden', !can);
    $('trOfferNote').textContent = can
      ? 'Speech to text runs on this computer, so the audio never leaves it. '
        + 'A long video can take a few minutes.'
      : 'Speech to text is not installed here. Run pip install faster-whisper '
        + 'and start the engine again to enable it.';
    return;
  }

  if (task.status === 'cancelled') {
    $('trError').textContent = 'Cancelled.';
    $('trError').classList.add('is-muted');
    return;
  }
  $('trError').textContent = task.error || 'Could not get a transcript for that one.';
  $('trError').classList.remove('is-muted');
}

async function startTranscript(options = {}) {
  const url = String(options.url || $('url').value).trim();
  if (!url) {
    formMessage('Paste a video URL first.');
    return;
  }
  if (!/^https?:\/\//i.test(url)) {
    formMessage('That does not look like a URL.');
    return;
  }

  // Only one transcript is followed at a time, so an older run is not left
  // grinding in the background where its result could never be seen.
  if (transcript && transcript.status === 'running') {
    request(`/api/transcripts/${transcript.id}/cancel`, { method: 'POST', timeout: 5000 })
      .catch(() => {});
  }

  formMessage('');
  const payload = {
    url,
    start: options.start ?? ($('start').value.trim() || '0:00'),
    end: options.end !== undefined ? options.end : ($('end').value.trim() || null),
    lang: options.lang ?? null,
    transcribe: Boolean(options.transcribe),
  };

  transcriptBusy = true;
  $('transcriptBtn').disabled = true;
  try {
    const task = await request('/api/transcripts', { method: 'POST', body: payload, timeout: 30000 });
    renderTranscript(task);
    saveTranscriptRef(task.id);
    $('transcript').scrollIntoView({ block: 'nearest' });
  } catch (error) {
    const offline = error.name === 'AbortError' || /failed to fetch|network/i.test(String(error));
    if (offline) setEngine(false);
    formMessage(offline ? 'Engine is not running. Start it with start-engine.cmd (Windows) or ./start-engine (macOS/Linux).' : error.message);
  } finally {
    transcriptBusy = false;
    $('transcriptBtn').disabled = false;
  }
}

function retryTranscript(changes = {}) {
  if (!transcript) return;
  const task = transcript;
  startTranscript({
    url: task.url,
    start: task.start,
    end: task.end,
    lang: changes.lang !== undefined ? changes.lang : null,
    transcribe: Boolean(changes.transcribe),
  });
}

async function pollTranscript() {
  if (!transcript || transcript.status !== 'running' || transcriptBusy) return;
  const id = transcript.id;
  try {
    const task = await request(`/api/transcripts/${id}`, { timeout: 6000 });
    if (!transcript || transcript.id !== id) return;
    renderTranscript(task);
  } catch (error) {
    if (!transcript || transcript.id !== id) return;
    if (error.status === 404) {
      saveTranscriptRef(null);
      renderTranscript({
        ...transcript,
        status: 'error',
        stage: 'error',
        error: 'The engine restarted, so that transcript is gone. Try again.',
      });
    }
    // Anything else is a hiccup: the next tick asks again.
  }
}

async function cancelTranscript() {
  if (!transcript || transcript.status !== 'running') return;
  const id = transcript.id;
  $('trCancel').disabled = true;
  try {
    const task = await request(`/api/transcripts/${id}/cancel`, { method: 'POST', timeout: 5000 });
    if (transcript && transcript.id === id) renderTranscript(task);
  } catch (error) {
    formMessage(error.message || 'Could not cancel that transcript.');
    $('trCancel').disabled = false;
  }
}

function closeTranscript() {
  if (transcript && transcript.status === 'running') {
    request(`/api/transcripts/${transcript.id}/cancel`, { method: 'POST', timeout: 5000 })
      .catch(() => {});
  }
  transcript = null;
  saveTranscriptRef(null);
  const panel = $('transcript');
  panel.classList.add('hidden');
  panel.closest('.app').classList.remove('has-transcript');
}

async function copyTranscript() {
  const text = transcript && transcript.text;
  if (!text) return;
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    try {
      const helper = document.createElement('textarea');
      helper.value = text;
      helper.setAttribute('readonly', '');
      helper.style.position = 'fixed';
      helper.style.opacity = '0';
      document.body.appendChild(helper);
      helper.select();
      ok = document.execCommand('copy');
      helper.remove();
    } catch {
      ok = false;
    }
  }
  $('trCopy').textContent = ok ? 'Copied' : 'Copy failed';
  clearTimeout(copyTimer);
  copyTimer = setTimeout(() => { $('trCopy').textContent = 'Copy text'; }, 1600);
}

async function saveTranscript() {
  if (!transcript || transcript.status !== 'done') return;
  const button = $('trSave');
  button.disabled = true;
  try {
    const result = await request(`/api/transcripts/${transcript.id}/save`, {
      method: 'POST',
      timeout: 15000,
    });
    transcriptSaved = result.file || '';
    const name = transcriptSaved.split(/[\\/]/).pop();
    $('trSaved').textContent = `Saved ${name}`;
    $('trReveal').classList.toggle('hidden', !transcriptSaved);
    // Saved once is enough: the line says where it went, so the button goes.
    button.classList.add('hidden');
    button.disabled = false;
  } catch (error) {
    formMessage(error.message || 'Could not save the transcript.');
    button.disabled = false;
  }
}

async function loadTranscript() {
  const stored = await within(chrome.storage.local.get(TRANSCRIPT_KEY), 1500, {});
  const ref = stored && stored[TRANSCRIPT_KEY];
  if (!ref || !ref.id) return;
  try {
    const task = await request(`/api/transcripts/${ref.id}`, { timeout: 8000 });
    renderTranscript(task);
  } catch (error) {
    if (error.status === 404) saveTranscriptRef(null);
  }
}

/* ---------------------------------------------------------------- the list */

function stageLabel(job) {
  if (job.status === 'done') return 'Saved to Downloads';
  if (job.status === 'paused') return 'Paused';
  if (job.status === 'cancelled') return 'Cancelled';
  if (job.status === 'error') return 'Failed';
  switch (job.stage) {
    case 'queued': return 'Waiting for a free slot';
    case 'probing': return 'Checking video length';
    case 'downloading': return 'Downloading';
    case 'finishing': return 'Cutting and merging';
    default: return 'Starting';
  }
}

function shortSource(job) {
  try {
    return new URL(job.url).hostname.replace(/^www\./, '');
  } catch {
    return 'New download';
  }
}

function createRow(id) {
  const el = document.createElement('article');
  el.className = 'job';
  el.dataset.id = id;
  el.innerHTML = `
    <div class="job-head">
      <span class="job-title"></span>
      <span class="job-pct"></span>
    </div>
    <div class="job-meta"></div>
    <div class="track"><div class="fill"></div></div>
    <p class="job-note hidden"></p>
    <div class="job-actions">
      <button class="ghost sm js-pause" type="button" title="Stop this download for now and keep it in the list">Pause</button>
      <button class="ghost sm js-resume" type="button" title="Start this slice again">Resume</button>
      <button class="ghost sm js-cancel" type="button">Cancel</button>
      <button class="ghost sm js-reveal" type="button">Show in folder</button>
      <button class="ghost sm js-dismiss" type="button" title="Remove from this list">✕</button>
    </div>`;

  return {
    el,
    title: el.querySelector('.job-title'),
    percent: el.querySelector('.job-pct'),
    meta: el.querySelector('.job-meta'),
    fill: el.querySelector('.fill'),
    note: el.querySelector('.job-note'),
    pause: el.querySelector('.js-pause'),
    resume: el.querySelector('.js-resume'),
    cancel: el.querySelector('.js-cancel'),
    reveal: el.querySelector('.js-reveal'),
  };
}

function updateRow(row, job) {
  const running = job.status === 'running';
  const paused = job.status === 'paused';
  row.el.className = [
    'job',
    running ? 'is-active' : '',
    paused ? 'is-paused' : '',
    job.status === 'done' ? 'is-done' : '',
    job.status === 'error' ? 'is-error' : '',
    job.status === 'cancelled' ? 'is-cancelled' : '',
  ].filter(Boolean).join(' ');

  row.title.textContent = job.title || shortSource(job);
  row.title.title = job.title || '';

  const percent = Math.max(0, Math.min(100, Number(job.percent) || 0));
  let badge = '';
  if (job.status === 'done') badge = 'done';
  else if (paused) badge = 'paused';
  else if (job.status === 'cancelled') badge = 'stopped';
  else if (job.status === 'error') badge = 'failed';
  else if (job.stage === 'downloading') badge = `${percent.toFixed(0)}%`;
  else if (job.stage === 'finishing') badge = 'cutting';
  else if (job.stage === 'probing') badge = 'checking';
  else if (job.stage === 'queued') badge = 'queued';
  row.percent.textContent = badge;

  let width = percent;
  if (job.status === 'done' || job.stage === 'finishing') width = 100;
  else if (job.stage === 'probing') width = 5;
  else if (job.stage === 'queued' && !paused) width = 0;
  row.fill.style.width = `${width}%`;

  const bits = [];
  if (job.label) bits.push(job.label.replace('-', ' → '));
  if (job.quality) bits.push(job.quality);
  if (job.status === 'done' && job.bytes) bits.push(formatSize(job.bytes));
  else if (job.estimate && job.estimate.bytes) bits.push(`≈ ${formatSize(job.estimate.bytes)}`);
  if (paused) {
    // The percentage stays where it stopped, so say what resuming costs.
    bits.push(percent >= 1 ? `${percent.toFixed(0)}% done` : 'nothing downloaded yet');
    bits.push('resuming starts over');
  } else if (running) {
    const extra = [];
    if (job.speed) extra.push(job.speed);
    if (job.eta) extra.push(`ETA ${job.eta}`);
    // Queued and probing jobs have no numbers yet, so say what they are doing.
    if (extra.length) bits.push(...extra);
    else bits.push(stageLabel(job));
  }
  if (!bits.length) bits.push(stageLabel(job));
  row.meta.textContent = bits.join(' · ');

  // A cancelled job is not a failure, so it keeps a quiet row: the badge
  // already says "stopped" and the error text would only be "Cancelled.".
  const note = job.status === 'cancelled' ? job.note || '' : job.error || job.note || '';
  row.note.textContent = note;
  row.note.classList.toggle('hidden', !note);
  row.note.classList.toggle('is-error', Boolean(job.error) && job.status !== 'cancelled');

  // Pause needs an engine that knows how; an older one must not show a button
  // that cannot work.
  row.pause.classList.toggle('hidden', !running || !features.has('pause'));
  row.resume.classList.toggle('hidden', !paused);
  row.cancel.classList.toggle('hidden', !(running || paused));
  row.reveal.classList.toggle('hidden', !(job.status === 'done' && job.file));
}

function renderJobs(jobs) {
  lastJobs = jobs;
  saveSnapshot(jobs);
  const visible = jobs.filter((job) => !dismissed.has(job.id));
  const seen = new Set();

  for (const job of visible) {
    seen.add(job.id);
    let row = rows.get(job.id);
    if (!row) {
      row = createRow(job.id);
      rows.set(job.id, row);
    }
    updateRow(row, job);
    // appending in server order leaves the newest job at the top
    $('jobs').appendChild(row.el);
  }

  for (const [id, row] of [...rows]) {
    if (!seen.has(id)) {
      row.el.remove();
      rows.delete(id);
    }
  }

  $('empty').classList.toggle('hidden', visible.length > 0);

  const running = visible.filter((job) => job.status === 'running');
  const paused = visible.filter((job) => job.status === 'paused').length;
  const downloading = running.filter(
    (job) => job.stage === 'downloading' || job.stage === 'finishing',
  ).length;
  const queued = running.length - downloading;

  const parts = [];
  if (downloading) parts.push(`${downloading} downloading`);
  if (queued) parts.push(`${queued} queued`);
  if (paused) parts.push(`${paused} paused`);
  const finished = visible.filter(
    (job) => job.status !== 'running' && job.status !== 'paused',
  ).length;
  if (finished && !running.length && !paused) parts.push(`${finished} finished`);
  $('queueCount').textContent = parts.join(' · ');

  $('clearDone').classList.toggle(
    'hidden',
    !visible.some((job) => job.status !== 'running' && job.status !== 'paused'),
  );
}

async function poll() {
  // One request at a time. The old setInterval kept firing while a slow
  // request was still open, so a busy engine piled up connections and the
  // popup stopped reacting until the engine was restarted.
  if (polling) return;
  polling = true;
  try {
    const data = await request('/api/jobs', { timeout: 6000 });
    failures = 0;
    sawLive = true;
    setEngine(true);
    renderJobs(data.jobs || []);
  } catch {
    // A single hiccup is not an outage; only say "offline" when it repeats.
    failures += 1;
    if (failures >= 2) setEngine(false);
  } finally {
    polling = false;
    // The transcript task has its own endpoint and its own clock, so a slow
    // job list never holds it up.
    pollTranscript();
  }
}

function scheduleNext(delay) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    pollTimer = null;
    if (document.hidden) {
      // Chrome closed the popup already; stop making requests until it is
      // opened again. The visibility listener wakes us back up.
      return;
    }
    await poll();
    scheduleNext(engineUp ? POLL_MS : POLL_DOWN_MS);
  }, delay);
}

function startPolling() {
  if (pollTimer) return;
  scheduleNext(POLL_MS);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      poll().then(() => scheduleNext(engineUp ? POLL_MS : POLL_DOWN_MS));
    }
  });
}

/* ----------------------------------------------------------------- events */

function formMessage(text, ok = false) {
  $('formError').classList.toggle('hidden', ok || !text);
  $('formOk').classList.toggle('hidden', !ok || !text);
  if (ok) $('formOk').textContent = text;
  else $('formError').textContent = text;
}

async function submit(event) {
  event.preventDefault();
  formMessage('');

  const url = $('url').value.trim();
  if (!url) return formMessage('Paste a video URL first.');
  if (!/^https?:\/\//i.test(url)) return formMessage('That does not look like a URL.');

  const payload = {
    url,
    start: $('start').value.trim() || '0:00',
    end: $('end').value.trim() || null,
    maxHeight: Number($('quality').value),
    audioOnly: $('audioOnly').checked,
    forceKeyframes: $('forceKeyframes').checked,
  };

  $('submit').disabled = true;
  try {
    await request('/api/jobs', { method: 'POST', body: payload });
    savePrefs();
    formMessage('Added to the queue.', true);
    await poll();
  } catch (error) {
    const offline = error.name === 'AbortError' || /failed to fetch|network/i.test(String(error));
    if (offline) setEngine(false);
    formMessage(offline ? 'Engine is not running. Start it with start-engine.cmd (Windows) or ./start-engine (macOS/Linux).' : error.message);
  } finally {
    $('submit').disabled = false;
  }
  return undefined;
}

async function cancelJob(id) {
  const row = rows.get(id);
  if (row) row.cancel.disabled = true;
  try {
    await request(`/api/jobs/${id}/cancel`, { method: 'POST', timeout: 5000 });
  } catch {
    /* the next poll shows the truth */
  }
  await poll();
}

// Pause stops the transfer but leaves the row in place, so a big slice can be
// put aside without losing the URL, range and quality it was set up with.
async function pauseJob(id) {
  const row = rows.get(id);
  if (row) row.pause.disabled = true;
  try {
    await request(`/api/jobs/${id}/pause`, { method: 'POST', timeout: 5000 });
  } catch (error) {
    formMessage(error.message || 'Could not pause that download.');
  }
  await poll();
}

async function resumeJob(id) {
  const row = rows.get(id);
  if (row) row.resume.disabled = true;
  try {
    await request(`/api/jobs/${id}/resume`, { method: 'POST', timeout: 5000 });
  } catch (error) {
    formMessage(error.message || 'Could not resume that download.');
  }
  await poll();
}

async function reveal(file) {
  if (!file) return;
  try {
    await request('/api/reveal', { method: 'POST', body: { file } });
  } catch (error) {
    formMessage(error.message);
  }
}

function forget(ids) {
  for (const id of ids) {
    dismissed.add(id);
    const row = rows.get(id);
    if (row) {
      row.el.remove();
      rows.delete(id);
    }
  }
  rememberDismissed();
  renderJobs(lastJobs);
}

function clearFinished() {
  // Paused rows are still live work, so "Clear finished" must not sweep them
  // away along with the done/failed ones.
  forget(
    lastJobs
      .filter((job) => job.status !== 'running' && job.status !== 'paused')
      .map((job) => job.id),
  );
}

function bind() {
  $('jobForm').addEventListener('submit', submit);
  $('recheck').addEventListener('click', checkEngine);
  $('clearDone').addEventListener('click', clearFinished);

  $('transcriptBtn').addEventListener('click', () => startTranscript());
  $('trCancel').addEventListener('click', cancelTranscript);
  $('trClose').addEventListener('click', closeTranscript);
  $('trTranscribe').addEventListener('click', () => retryTranscript({ transcribe: true }));
  $('trLang').addEventListener('change', () => retryTranscript({ lang: $('trLang').value }));
  $('trCopy').addEventListener('click', copyTranscript);
  $('trSave').addEventListener('click', saveTranscript);
  $('trReveal').addEventListener('click', () => reveal(transcriptSaved));

  $('url').addEventListener('input', onUrlInput);
  for (const id of ['start', 'end']) {
    $(id).addEventListener('input', () => {
      syncTimeline();
      scheduleEstimate();
    });
  }
  $('quality').addEventListener('change', scheduleEstimate);
  $('audioOnly').addEventListener('change', scheduleEstimate);

  const timelineTrack = $('timelineTrack');
  timelineTrack.addEventListener('pointerdown', beginTimelineDrag);
  timelineTrack.addEventListener('pointermove', onTimelinePointerMove);
  timelineTrack.addEventListener('pointerup', endTimelineDrag);
  timelineTrack.addEventListener('pointercancel', endTimelineDrag);
  timelineTrack.addEventListener('lostpointercapture', endTimelineDrag);
  $('trimStart').addEventListener('keydown', onTimelineKey);
  $('trimEnd').addEventListener('keydown', onTimelineKey);

  $('jobs').addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    const row = button.closest('.job');
    if (!row) return;
    const id = row.dataset.id;
    const job = lastJobs.find((item) => item.id === id);

    if (button.classList.contains('js-pause')) pauseJob(id);
    else if (button.classList.contains('js-resume')) resumeJob(id);
    else if (button.classList.contains('js-cancel')) cancelJob(id);
    else if (button.classList.contains('js-reveal')) reveal(job ? job.file : null);
    else if (button.classList.contains('js-dismiss')) forget([id]);
  });
}

async function boot() {
  // Paint and start talking to the engine before touching chrome.storage:
  // a slow or wedged storage call must never make the popup look dead.
  bind();
  setEnginePending();
  renderJobs([]);
  startPolling();
  poll();

  checkEngine();
  // The tab's URL and saved quality both feed the size estimate, so wait for
  // them before asking rather than estimating the defaults first.
  Promise.all([prefill(), loadPrefs()]).then(scheduleEstimate).catch(() => {});
  loadDismissed().then(loadSnapshot);
  loadTranscript();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => boot().catch(() => {}), { once: true });
} else {
  boot().catch(() => {});
}
