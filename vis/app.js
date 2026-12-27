'use strict';
/*
 * The SwitchBoard control panel. No framework and no build step.
 *
 * Names, models, labels and errors come from callers and providers, so they are never turned
 * into HTML: h() builds nodes and text nodes, and nothing in this file uses innerHTML.
 * nginx proxies /admin, /v1 and /health, so every call is same-origin.
 */

// ---------------------------------------------------------------- DOM

const $ = id => document.getElementById(id);
const SVG = new Set(['svg', 'path', 'line', 'rect', 'text']);

/** h('td', {class: 'num', onclick: fn}, 'text', node, [more]) */
function h(tag, props, ...kids) {
  const el = SVG.has(tag) ? document.createElementNS('http://www.w3.org/2000/svg', tag) : document.createElement(tag);
  for (const [name, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (name.startsWith('on')) el[name] = value;
    else el.setAttribute(name, value === true ? '' : value);
  }
  el.append(...kids.flat(Infinity).filter(kid => kid != null && kid !== false));
  return el;
}

const HANDLERS = ['onclick', 'onchange', 'onkeydown', 'onblur', 'onpointermove', 'onpointerleave'];

/**
 * Make el's children look like `kids`, reusing the nodes already there, so a refresh does not
 * flicker, close an open <details>, or lose focus and scroll position. Rows that can move or
 * be inserted need a data-key.
 */
function patch(el, kids) {
  const keyOf = node => node?.dataset?.key;
  const wanted = new Set(kids.map(keyOf));
  const keyed = new Map();
  for (const child of [...el.children]) {
    if (!keyOf(child)) continue;
    if (wanted.has(keyOf(child))) keyed.set(keyOf(child), child);
    else child.remove();
  }
  let at = el.firstChild;
  for (const kid of kids) {
    const match = keyOf(kid) ? keyed.get(keyOf(kid)) : at && !keyOf(at) ? at : null;
    if (!match) { el.insertBefore(kid, at); continue; }
    if (match === at) at = at.nextSibling;
    else el.insertBefore(match, at);
    sync(match, kid);
  }
  while (at) { const next = at.nextSibling; at.remove(); at = next; }
}

function sync(old, next) {
  if (old.nodeName !== next.nodeName) return old.replaceWith(next);
  if (old.nodeType === Node.TEXT_NODE) { if (old.data !== next.data) old.data = next.data; return; }
  if (old.classList.contains('cursor')) return; // the pointer owns it
  for (const { name } of [...old.attributes]) if (!next.hasAttribute(name) && name !== 'open') old.removeAttribute(name);
  for (const { name, value } of next.attributes) if (old.getAttribute(name) !== value) old.setAttribute(name, value);
  for (const name of HANDLERS) old[name] = next[name];
  if (old.type === 'checkbox') old.checked = next.checked;
  patch(old, [...next.childNodes]);
}

function toast(message, kind = '') {
  const el = h('div', { class: kind }, message);
  $('toasts').append(el);
  setTimeout(() => el.remove(), 6000);
}

async function copy(text, button) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // The Clipboard API needs HTTPS or localhost, and this page is often opened over plain HTTP.
    const area = h('textarea', { 'aria-hidden': 'true' });
    area.value = text;
    (document.querySelector('dialog[open]') || document.body).append(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    button.focus();
    if (!ok) { toast('Could not copy. Select the text and copy it yourself.', 'bad'); return; }
  }
  const label = button.dataset.label ||= button.textContent;
  button.textContent = 'Copied';
  setTimeout(() => { button.textContent = label; }, 1500);
}

// ---------------------------------------------------------------- Formatting

const UNKNOWN = 'unknown';
const num = n => n == null ? UNKNOWN : Number(n).toLocaleString();
const short = n => n == null ? UNKNOWN
  : n < 100000 ? num(n) : Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 }).format(n);

/** A missing cost means "no price known", which must never read as free. */
function usd(n) {
  if (n == null) return UNKNOWN;
  if (n > 0 && n < 0.000001) return '<$0.000001';
  const digits = n === 0 || n >= 1 ? 2 : n >= 0.01 ? 4 : 6;
  return '$' + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: digits });
}
const ms = n => n == null ? UNKNOWN : n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(2)} s`;

function percent(part, whole) {
  if (!whole) return UNKNOWN;
  const value = 100 * part / whole;
  // 99.97% must not be rounded up to a perfect score.
  return (value > 99 ? Math.floor(value * 100) / 100 : Math.round(value * 10) / 10) + '%';
}

function parseTime(text) {
  if (!text) return null;
  let iso = String(text).replace(' ', 'T');
  if (/T\d\d$/.test(iso)) iso += ':00';
  if (iso.includes('T') && !/(Z|[+-]\d\d:?\d\d)$/.test(iso)) iso += 'Z'; // the gateway stores UTC
  const date = new Date(iso);
  return isNaN(date) ? null : date;
}

function when(text, missing = 'never') {
  if (!text) return missing;
  const date = parseTime(text);
  if (!date) return String(text);
  const year = date.getFullYear() === new Date().getFullYear() ? undefined : 'numeric';
  return h('time', { datetime: date.toISOString(), title: date.toISOString() },
    date.toLocaleString(undefined, { year, month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' }));
}

// ---------------------------------------------------------------- Gateway calls

const TOKEN_KEY = 'switchboard_admin_token'; // shared with the gateway's /docs page
const getToken = () => localStorage.getItem(TOKEN_KEY) || '';

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

/** The message in an error body: {detail: text | validation list} or {error: {message}}. */
function errorText(status, body) {
  try {
    const { detail, error } = JSON.parse(body);
    if (Array.isArray(detail)) return detail.map(d => `${(d.loc || []).slice(1).join('.')}: ${d.msg}`).join('. ');
    const text = detail || error?.message;
    if (text) return typeof text === 'string' ? text : JSON.stringify(text);
  } catch { /* not JSON, for example an nginx error page */ }
  return `The gateway answered with HTTP ${status}.`;
}

const authorized = () => ({ Authorization: `Bearer ${getToken()}`, 'Content-Type': 'application/json' });

async function api(method, path, body) {
  let res, text;
  try {
    res = await fetch(path, {
      method, headers: authorized(), body: body && JSON.stringify(body), signal: AbortSignal.timeout(20000),
    });
    text = await res.text();
  } catch {
    throw new ApiError(0, 'Could not reach the gateway.');
  }
  if (res.ok) {
    try { return text ? JSON.parse(text) : null; } catch { throw new ApiError(404, 'The answer was not JSON.'); }
  }
  if (res.status === 401) lock('That token was not accepted. Enter a current one.');
  // The token lost its admin rights while the page was open.
  if (res.status === 403 && path.startsWith('/admin/') && role === 'admin') start();
  throw new ApiError(res.status, errorText(res.status, text));
}

/** Hides everything, because what is on the page was loaded with the rejected token. */
function lock(message) {
  localStorage.removeItem(TOKEN_KEY);
  if ($('dialog').open) $('dialog').close();
  $('app').hidden = true;
  $('gate').hidden = false;
  $('gate-msg').textContent = message;
  $('gate-token').focus();
}

// ---------------------------------------------------------------- Sections that load data

const note = (text, retry, kind = 'bad') => h('div', { class: `note ${kind}`, role: 'alert' }, text,
  retry && h('button', { class: 'btn small', type: 'button', onclick: retry }, 'Try again'));
const empty = (...kids) => h('p', { class: 'empty' }, ...kids);
const clock = () => new Date().toLocaleTimeString();

/**
 * Load data and show it in el. The newest call wins. After a failed refresh the last good data
 * stays, under a note saying how old it is.
 */
async function fill(el, load, view, what) {
  const run = el.run = {};
  const again = () => fill(el, load, view, what);
  if (!el.shown) patch(el, [h('p', { class: 'empty' }, 'Loading...')]);
  el.busy = true;
  try {
    const data = await load();
    if (el.run !== run) return;
    el.shown = { view: () => [view(data)].flat(), at: clock() };
    patch(el, el.shown.view());
  } catch (error) {
    if (el.run !== run) return;
    if (!(error instanceof ApiError)) console.error(error);
    if (error.status === 404) {
      patch(el, [empty(`This gateway does not offer ${what}. Update the gateway to use it.`)]);
    } else if (el.shown) {
      patch(el, [note(`Could not refresh. ${error.message} Showing data from ${el.shown.at}.`, again), ...el.shown.view()]);
    } else {
      patch(el, [note(`Could not load ${what}. ${error.message}`, again)]);
    }
  } finally {
    if (el.run === run) el.busy = false;
  }
}

function table(columns, rows, props = {}) {
  return h('div', { class: 'table' }, h('table', props,
    h('thead', null, h('tr', null, columns.map(c => typeof c === 'string' ? h('th', { scope: 'col' }, c) : c))),
    h('tbody', null, rows)));
}
const th = (text, cls) => h('th', { scope: 'col', class: cls }, text);
const td = (label, cls, ...kids) => h('td', { class: cls, 'data-label': label }, ...kids);
const facts = pairs => pairs.filter(Boolean).map(([name, value]) => h('div', null, h('dt', null, name), h('dd', null, value)));
const badge = text => h('span', { class: 'badge' }, text || 'none');
const button = (text, onclick, label, cls = '') =>
  h('button', { class: `btn small ${cls}`, type: 'button', 'aria-label': label, onclick }, text);

// ---------------------------------------------------------------- Dialogs

function openDialog(title, ...content) {
  const dialog = $('dialog');
  dialog.oncancel = null;
  dialog.replaceChildren(h('h2', { id: 'dialog-title' }, title), ...content);
  if (!dialog.open) dialog.showModal();
}
const closeDialog = () => $('dialog').close();
$('dialog').onclose = () => $('dialog').replaceChildren(); // it may have shown a token

/** Run a form's request with its button disabled, and show a failure in the form. */
async function submitting(event, work) {
  event.preventDefault();
  const form = event.target;
  const submit = form.querySelector('[type=submit]');
  const problem = form.querySelector('.form-error');
  problem.textContent = '';
  submit.disabled = true;
  try {
    await work();
  } catch (error) {
    if (!(error instanceof ApiError)) console.error(error);
    problem.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
}

function formDialog(title, submitLabel, fields, save) {
  openDialog(title, h('form', { onsubmit: event => submitting(event, () => save(event.target.elements)) },
    fields,
    h('p', { class: 'form-error', role: 'alert' }),
    h('div', { class: 'actions' },
      h('button', { class: 'btn', type: 'button', onclick: closeDialog }, 'Cancel'),
      h('button', { class: 'btn primary', type: 'submit' }, submitLabel))));
}

function confirmDialog(title, text, action, work) {
  openDialog(title, h('p', null, text), h('form', { onsubmit: event => submitting(event, async () => {
    await work();
    closeDialog();
    $(`panel-${current.tab}`).focus(); // the button that opened this may be gone
  }) },
    h('p', { class: 'form-error', role: 'alert' }),
    h('div', { class: 'actions' },
      h('button', { class: 'btn', type: 'button', autofocus: true, onclick: closeDialog }, 'Cancel'),
      h('button', { class: 'btn danger', type: 'submit' }, action))));
}

let fieldId = 0;
function field(label, props, hint, tag = 'input', ...kids) {
  const id = `field-${++fieldId}`;
  const { wide, value, ...rest } = props;
  const control = h(tag, { id, 'aria-describedby': hint && `${id}-hint`, ...rest }, ...kids);
  if (value != null) control.value = value;
  return h('div', { class: wide && 'wide' }, h('label', { for: id }, label), control, hint && h('small', { id: `${id}-hint` }, hint));
}
const optionalNumber = input => input.value === '' ? null : Number(input.value);

// ---------------------------------------------------------------- Overview

const RANGES = { 1: 'last hour', 24: 'last 24 hours', 168: 'last 7 days', 720: 'last 30 days' };
const HEALTH = { closed: ['good', 'Healthy'], half_open: ['warn', 'Testing recovery'], open: ['bad', 'Paused'] };

function loadOverview() {
  const hours = RANGES[current.params.get('hours')] ? current.params.get('hours') : '24';
  document.querySelector(`#range [value="${hours}"]`).checked = true;
  return Promise.all([
    fill($('overview-main'), async () => ({ ...await api('GET', `/admin/analytics?hours=${hours}`), at: clock() }), overviewView, 'usage analytics'),
    fill($('overview-health'), () => api('GET', '/admin/health'), healthView, 'provider health'),
    fill($('overview-cache'), () => api('GET', '/admin/cache'), cacheView, 'cache details'),
  ]);
}

let analytics = null;

function overviewView(data) {
  analytics = data;
  const { totals, series = [], hours } = data;
  const { requests = 0, errors = 0, rejected = 0, unpriced_requests: unpriced = 0 } = totals;
  // With no priced request at all, a sum of 0 means nobody knows.
  const money = n => unpriced > 0 && !n ? null : n;
  const dials = [
    ['Requests', short(requests), RANGES[hours] || `last ${hours} hours`],
    ['Success rate', percent(requests - errors - rejected, requests), `${num(errors)} failed, ${num(rejected)} rejected`],
    ['Cache hit rate', percent(totals.cache_hits, requests), `${num(totals.cache_hits)} answered from cache`],
    ['Tokens', short((totals.prompt_tokens || 0) + (totals.completion_tokens || 0)),
      `${short(totals.prompt_tokens)} in, ${short(totals.completion_tokens)} out`
      + (totals.cached_tokens ? `, ${short(totals.cached_tokens)} read from prompt caches` : '')],
    ['Cost', usd(money(totals.cost_usd)), unpriced ? `${num(unpriced)} without a price` : 'every request priced'],
    ['Saved by cache', usd(totals.saved_usd), 'cost of the cached answers'],
    ['Median latency', ms(totals.latency_p50_ms), 'half were faster'],
    ['p95 latency', ms(totals.latency_p95_ms), '95% were faster'],
  ];
  patch($('overview-breakdown'), requests ? [
    breakdown('By model', 'model', data.by_model), breakdown('By provider', 'provider', data.by_provider),
    breakdown('By client', 'client', data.by_client)] : []);
  const width = Math.max(260, chartWidth());
  return [
    unpriced > 0 && h('p', { class: 'note' },
      `${num(unpriced)} ${unpriced === 1 ? 'request has' : 'requests have'} no known price, so the real cost may be higher than shown. `,
      h('a', { href: '#prices' }, 'Set prices')),
    requests > 0 && h('dl', { class: 'dials' }, dials.map(([name, value, sub]) =>
      h('div', null, h('dt', null, name), h('dd', null, value), h('dd', { class: 'sub' }, sub)))),
    requests ? h('div', { class: 'grid two' },
      h('div', { class: 'card' },
        chart(data, 'Requests', 'requests', num, 150, width), chart(data, 'Failed requests', 'errors', num, 80, width)),
      h('div', { class: 'card' }, chart(data, 'Cost in US dollars', 'cost_usd', usd, 260, width, 'm-cost')))
      : empty(`No requests in the ${RANGES[hours] || 'chosen period'}. `, h('a', { href: '#playground' }, 'Send one from the Playground')),
    requests > 0 && h('details', null, h('summary', null, 'Show the chart data as a table'),
      h('div', { class: 'scroll-y', tabindex: 0, role: 'region', 'aria-label': 'Chart data' }, table(
        ['Time', ...['Requests', 'Failed', 'Cache hits', 'Tokens', 'Cost'].map(name => th(name, 'num'))],
        [...series].reverse().map(row => h('tr', null, h('td', { class: 'nowrap' }, bucketName(row, data)),
          [num(row.requests), num(row.errors), num(row.cache_hits), num(row.tokens), bucketCost(row)]
            .map(text => h('td', { class: 'num' }, text))))))),
    h('p', { class: 'updated' }, `Updated ${data.at}. Refreshes every 15 seconds.`),
  ].filter(Boolean);
}

function breakdown(title, filter, rows = []) {
  return h('div', { class: 'card' }, h('h3', null, title), rows.length ? table(
    ['Name', th('Requests', 'num'), th('Failed', 'num'), th('Tokens', 'num opt2'), th('Cost', 'num')],
    rows.map(row => h('tr', { 'data-key': `row ${row.name}` },
      h('td', { class: 'name' }, row.name
        ? h('a', { href: `#requests?${new URLSearchParams({ [filter]: row.name })}` }, row.name) : 'none'),
      h('td', { class: 'num' }, num(row.requests)), h('td', { class: `num ${row.errors ? 'bad' : ''}` }, num(row.errors)),
      h('td', { class: 'num opt2' }, short(row.tokens)), h('td', { class: 'num' }, usd(row.cost_usd))))) : empty('Nothing yet.'));
}

function healthView({ providers }) {
  if (!providers.length) return empty('No provider has been used since the gateway started.');
  return h('ul', { class: 'plain' }, providers.map(p => {
    const [led, text] = HEALTH[p.state] || ['', p.state];
    return h('li', null, h('span', null, h('span', { class: `led ${led}` }), p.provider),
      h('span', { class: 'soft' }, text,
        p.state === 'open' && p.retry_in_seconds != null && `, next try in ${Math.ceil(p.retry_in_seconds)} s`,
        p.consecutive_failures > 0 && `, ${num(p.consecutive_failures)} failed in a row`));
  }));
}

function cacheView(cache) {
  const ok = cache.status === 'ok';
  return [
    h('p', null, h('span', { class: `led ${ok ? 'good' : 'bad'}` }), ok ? 'Working' : 'Redis is not reachable, so no answers are cached.'),
    h('dl', { class: 'facts' }, facts([
      ['Stored answers', num(cache.entries)], ['Kept for', duration(cache.ttl_seconds)],
      ['Similar prompts', cache.semantic_enabled ? `match from ${cache.similarity_threshold}` : 'off, exact matches only'],
    ])),
    h('button', { class: 'btn small danger', type: 'button', disabled: !ok || !cache.entries, onclick: () => confirmDialog(
      'Clear the cache?', `This deletes ${num(cache.entries)} stored answers. The next requests go to the providers and cost money again.`,
      'Clear cache', async () => {
        const { deleted } = await api('DELETE', '/admin/cache');
        toast(`Cleared ${num(deleted)} stored answers.`);
        loadOverview();
      }) }, 'Clear cache'),
  ];
}

function duration(seconds) {
  if (seconds == null) return UNKNOWN;
  for (const [size, unit] of [[86400, 'day'], [3600, 'hour'], [60, 'minute']]) {
    if (seconds >= size) { const n = Math.round(seconds / size * 10) / 10; return `${n} ${unit}${n === 1 ? '' : 's'}`; }
  }
  return `${seconds} seconds`;
}

// ---- Charts: one measure per chart, one shared time axis, one readout ----

const chartWidth = () => {
  const main = $('overview-main').clientWidth;
  const columns = main >= 816 ? 2 : 1; // matches .two in styles.css
  return (main - (columns - 1) * 16) / columns - (innerWidth <= 560 ? 34 : 42);
};

function bucketName(row, { bucket, hours }, brief) {
  const date = parseTime(row.bucket);
  if (!date) return String(row.bucket);
  // A day bucket is a UTC day. In local time it could show the wrong date.
  if (bucket === 'day') return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' }) + (brief ? '' : ' (UTC)');
  const time = date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
  const day = date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  return brief ? (hours > 48 ? day : time) : `${day}, ${time}`;
}

const bucketCost = row => row.requests ? usd(row.cost_usd) : 'none';

function ticks(max, whole) {
  if (!max) return [0, whole ? 1 : 0.01];
  const power = 10 ** Math.floor(Math.log10(max / 3));
  let step = [1, 2, 5, 10].find(m => m * power >= max / 3) * power;
  if (whole) step = Math.max(1, step);
  const count = Math.ceil(max / step - 1e-9);
  return Array.from({ length: count + 1 }, (_, i) => Number((i * step).toPrecision(6)));
}

function chart(data, title, key, format, height, width, cls = `m-${key}`) {
  const rows = data.series || [];
  const left = 58, bottom = 22, top = 8, plot = height - top - bottom;
  const marks = ticks(Math.max(0, ...rows.map(row => row[key] || 0)), key !== 'cost_usd');
  const max = marks.at(-1), slot = (width - left) / rows.length;
  const gap = slot >= 5 ? 2 : slot >= 2.5 ? 1 : 0, bar = Math.min(24, slot - gap);
  const y = value => top + plot * (1 - value / max);
  const bars = rows.map((row, i) => {
    const value = row[key] || 0;
    if (!value) return '';
    const tall = Math.max(2, plot * value / max), r = Math.min(4, bar / 2, tall);
    const x = left + i * slot + (slot - bar) / 2, base = top + plot;
    return `M${x.toFixed(2)} ${base}v${-(tall - r)}q0 ${-r} ${r} ${-r}h${(bar - 2 * r).toFixed(2)}q${r} 0 ${r} ${r}v${tall - r}z`;
  }).join('');
  const every = Math.ceil(rows.length / Math.max(2, Math.floor((width - left) / 80)));
  // Kept on the element, which outlives a refresh.
  const pick = (svg, i, x, y) => { svg.picked = i; showReadout(svg, i, x, y, { data, left, slot, top, plot }); };
  return [
    h('p', { class: 'chart-title' }, title),
    h('svg', {
      class: 'chart', viewBox: `0 0 ${width} ${height}`, height, tabindex: 0, role: 'img',
      'aria-label': `${title}, ${RANGES[data.hours] || `last ${data.hours} hours`}. Use the left and right arrow keys to read values.`,
      onpointermove: event => {
        const svg = event.currentTarget, box = svg.getBoundingClientRect();
        const i = Math.floor(((event.clientX - box.left) * width / box.width - left) / slot);
        if (i >= 0 && i < rows.length) pick(svg, i, event.clientX, event.clientY); else hideReadout(svg);
      },
      onpointerleave: event => hideReadout(event.currentTarget),
      onblur: event => hideReadout(event.currentTarget),
      onkeydown: event => {
        const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
        if (!move || !rows.length) return;
        event.preventDefault();
        const i = Math.min(rows.length - 1, Math.max(0, (event.currentTarget.picked ?? rows.length) + move)), box = event.currentTarget.getBoundingClientRect();
        pick(event.currentTarget, i, box.left + (left + i * slot) * box.width / width, box.top + 20);
      },
    },
      marks.map(value => [
        h('line', { class: 'grid-line', x1: left, x2: width, y1: y(value), y2: y(value) }),
        h('text', { x: left - 8, y: y(value) + 4, 'text-anchor': 'end' },
          key === 'cost_usd' ? (value ? `$${value}` : '$0') : short(value)),
      ]),
      h('path', { class: cls, d: bars }),
      h('rect', { class: 'cursor', width: 0, height: 0 }),
      rows.map((row, i) => i % every === 0 && left + i * slot < width - 40
        && h('text', { x: left + i * slot, y: height - 5 }, bucketName(row, data, true)))),
  ];
}

function showReadout(svg, i, x, y, { data, left, slot, top, plot }) {
  const row = data.series[i], tip = $('tip'), cursor = svg.querySelector('.cursor');
  for (const [name, value] of Object.entries({ x: left + i * slot, y: top, width: slot, height: plot })) cursor.setAttribute(name, value);
  const line = (name, value) => h('div', null, name, h('b', null, value));
  tip.replaceChildren(h('b', null, bucketName(row, data)), line('Requests', num(row.requests)), line('Failed', num(row.errors)),
    line('Cache hits', num(row.cache_hits)), line('Tokens', num(row.tokens)), line('Cost', bucketCost(row)));
  tip.hidden = false;
  tip.style.left = `${Math.max(8, x + 16 + tip.offsetWidth > innerWidth ? x - tip.offsetWidth - 16 : x + 16)}px`;
  tip.style.top = `${Math.min(innerHeight - tip.offsetHeight - 8, y + 12)}px`;
}

function hideReadout(svg) {
  $('tip').hidden = true;
  svg.querySelector('.cursor').setAttribute('width', 0);
}

// ---------------------------------------------------------------- Requests

const PAGE = 50, KEPT = 1000;
const STATUS = { success: ['good', 'Success'], error: ['bad', 'Error'], rejected: ['warn', 'Rejected'], cancelled: ['soft', 'Cancelled'] };
const CACHE = { HIT: 'hit', MISS: 'miss', BYPASS: 'not used' };
const FILTERS = ['status', 'provider', 'model', 'client'];
let log = { filter: null, rows: [], more: false };
const expanded = new Set();

function requestsPath(before) {
  const query = new URLSearchParams({ limit: PAGE });
  if (before) query.set('before_id', before);
  for (const name of FILTERS) if (current.params.get(name)) query.set(name, current.params.get(name));
  return `/admin/requests?${query}`;
}

function loadRequests() {
  const path = requestsPath();
  for (const name of FILTERS) {
    const input = $('filters').elements[name];
    if (input !== document.activeElement) input.value = current.params.get(name) || '';
  }
  if (log.filter !== path) { log = { filter: path, rows: [], more: false }; expanded.clear(); $('requests-list').shown = null; }
  return fill($('requests-list'), () => api('GET', path), page => { addNewest(page); return requestsView(); }, 'the request log');
}

function addNewest(page) {
  const newest = log.rows[0]?.id, top = page.requests[0]?.id;
  // Join onto what is loaded only if no request can be missing in between.
  if (top >= newest && page.requests.some(row => row.id <= newest)) {
    log.rows = [...page.requests.filter(row => row.id > newest), ...log.rows];
    // ponytail: older rows drop off after 1000. "Load older" gets them back.
    if (log.rows.length > KEPT) { log.rows.length = KEPT; log.more = true; }
  } else {
    log.rows = page.requests;
    log.more = page.next_before_id != null;
  }
}

async function loadOlder(event) {
  const btn = event.currentTarget, mine = log;
  btn.disabled = true;
  try {
    const page = await api('GET', requestsPath(mine.rows.at(-1).id));
    if (log !== mine) return;
    const oldest = mine.rows.at(-1).id;
    mine.rows.push(...page.requests.filter(row => row.id < oldest));
    mine.more = page.next_before_id != null;
    patch($('requests-list'), [requestsView()].flat());
  } catch (error) {
    toast(`Could not load older requests. ${error.message}`, 'bad');
  } finally { btn.disabled = false; }
}

function requestsView() {
  if (!log.rows.length) {
    return FILTERS.some(name => current.params.get(name)) ? empty('No requests match these filters.')
      : empty('No requests yet. ', h('a', { href: '#playground' }, 'Send one from the Playground'));
  }
  return [
    table(['Time', 'Status', 'Model', th('Provider', 'opt2'), th('Client', 'opt'), th('Tokens in / out', 'num opt'), th('Cost', 'num opt2'),
      th('Latency', 'num'), th('First token', 'num opt-first'), th('Cache', 'opt-cache')],
      log.rows.flatMap(row => {
        const open = expanded.has(row.id), [cls, text] = STATUS[row.status] || ['', row.status];
        const toggle = event => {
          event.stopPropagation();
          if (!expanded.delete(row.id)) expanded.add(row.id);
          patch($('requests-list'), [requestsView()].flat());
        };
        return [h('tr', { 'data-key': `r${row.id}`, class: 'request', onclick: toggle },
          h('td', null, h('button', { class: 'expand', type: 'button', 'aria-expanded': String(open), onclick: toggle }, when(row.created_at))),
          h('td', { class: `nowrap ${cls}` }, text, row.status !== 'success' && ` ${row.http_status}`),
          h('td', { class: 'name' }, row.model),
          h('td', { class: 'opt2' }, row.provider || 'none'), h('td', { class: 'opt name' }, row.caller_name),
          h('td', { class: 'num opt', title: row.usage_estimated ? 'Estimated' : null },
            `${row.usage_estimated ? '~' : ''}${num(row.prompt_tokens)} / ${num(row.completion_tokens)}`),
          h('td', { class: 'num opt2' }, usd(row.cost_usd)), h('td', { class: 'num' }, ms(row.latency_ms)),
          h('td', { class: 'num opt-first' }, row.ttft_ms == null ? 'n/a' : ms(row.ttft_ms)),
          h('td', { class: 'nowrap opt-cache' }, CACHE[row.cache] || row.cache)),
        open && h('tr', { 'data-key': `d${row.id}`, class: 'detail' }, h('td', { colspan: 10 }, requestDetail(row)))];
      }).filter(Boolean), { class: 'requests' }),
    log.more ? h('button', { class: 'btn more', type: 'button', onclick: loadOlder }, 'Load older')
      : h('p', { class: 'hint more' }, 'That is every matching request.'),
  ];
}

function requestDetail(row) {
  const price = row.cost_usd == null && row.provider && row.provider_model
    && h('a', { href: `#prices?${new URLSearchParams({ provider: row.provider, model: row.provider_model })}` }, 'set a price');
  const guess = text => row.usage_estimated ? `~${text} (estimated)` : text;
  return [
    row.error && h('p', { class: 'form-error' }, row.error),
    h('dl', { class: 'facts' }, facts([
      ['Request ID', row.request_id], ['Time (UTC)', row.created_at], ['Client', row.caller_name], ['Caller ID', row.caller_id],
      ['Endpoint', row.endpoint], ['HTTP status', row.http_status], ['Provider', row.provider || 'none'],
      ['Model used', row.provider_model || 'none'], ['Provider key', row.key_id == null ? 'none' : `#${row.key_id}`],
      ['Provider calls', num(row.attempts)], ['Streamed', row.stream ? 'yes' : 'no'],
      ['First token', row.ttft_ms == null ? 'not measured' : ms(row.ttft_ms)], ['Cache', CACHE[row.cache] || row.cache],
      ['Tokens in', guess(num(row.prompt_tokens))], ['Read from prompt cache', num(row.cached_tokens)],
      ['Written to prompt cache', num(row.cache_write_tokens)], ['Tokens out', guess(num(row.completion_tokens))],
      ['Cost', price ? [UNKNOWN, ', ', price] : row.cost_usd == null ? UNKNOWN : guess(usd(row.cost_usd))], row.cache === 'HIT' && ['Saved by cache', usd(row.saved_usd)],
    ].map(pair => pair && [pair[0], Array.isArray(pair[1]) ? h('span', null, pair[1]) : pair[1]]))),
    !!row.usage_estimated && h('p', { class: 'hint' }, 'The provider did not report the full usage, for example because the stream was cut off, so the gateway estimated it.'),
  ].filter(Boolean);
}

// ---------------------------------------------------------------- Clients

const loadClients = () => fill($('clients-list'), () => api('GET', '/admin/clients'), clientsView, 'client tokens');

function clientsView({ clients }) {
  if (!clients.length) return empty('No clients yet. Create one to give an app its own token.');
  return table(['Client', 'Spend', 'Limits', 'Models', 'Expires', 'Last used', 'Enabled', h('th', null, h('span', { class: 'sr' }, 'Actions'))],
    clients.map(c => {
      const ends = parseTime(c.expires_at), over = c.budget_usd != null && c.spent_usd >= c.budget_usd;
      const period = c.budget_period === 'day' ? 'today' : 'this month';
      return h('tr', { 'data-key': `c${c.id}` },
        h('td', { class: 'name' }, c.name, h('small', null, c.token_prefix, '...')),
        td('Spend', '', c.spent_usd == null ? UNKNOWN : c.budget_usd == null ? `${usd(c.spent_usd)} ${period}` : `${usd(c.spent_usd)} of ${usd(c.budget_usd)} ${period}`,
          over && h('small', { class: 'bad' }, 'Budget used up'),
          c.budget_usd > 0 && h('svg', { class: `budget ${over ? 'over' : ''}`, 'aria-hidden': 'true' },
            h('rect', { height: 6, rx: 3, width: `${Math.min(100, 100 * (c.spent_usd || 0) / c.budget_usd)}%` }))),
        td('Limits', '', c.rpm_limit == null && c.tpm_limit == null ? 'none' : [
          c.rpm_limit != null && h('div', { class: 'nowrap' }, `${num(c.rpm_limit)} requests/min`),
          c.tpm_limit != null && h('div', { class: 'nowrap' }, `${num(c.tpm_limit)} tokens/min`)]),
        td('Models', 'name', c.allowed_models?.length ? c.allowed_models.join(', ') : 'all'),
        td('Expires', '', when(c.expires_at), ends && ends < new Date() && h('small', { class: 'bad' }, 'Expired')),
        td('Last used', '', when(c.last_used_at)),
        td('Enabled', '', toggle(c.is_enabled, `${c.name} enabled`, on => api('PATCH', `/admin/clients/${c.id}`, { is_enabled: on }), loadClients)),
        h('td', null, h('div', { class: 'inline' },
          button('Edit', () => clientDialog(c), `Edit ${c.name}`),
          button('Delete', () => confirmDialog(`Delete ${c.name}?`, 'Its token stops working and cannot be restored. To pause it instead, turn it off.',
            'Delete client', async () => { await api('DELETE', `/admin/clients/${c.id}`); toast(`Deleted ${c.name}.`); loadClients(); }),
          `Delete ${c.name}`, 'danger'))));
    }), { class: 'stack' });
}

/** A switch that shows what the gateway says, also when the change fails. */
function toggle(on, label, change, reload) {
  return h('input', { type: 'checkbox', role: 'switch', class: 'switch', 'aria-label': label, checked: !!on, onchange: async event => {
    const input = event.currentTarget;
    input.disabled = true;
    try { await change(input.checked); } catch (error) { input.checked = !input.checked; toast(`Not changed. ${error.message}`, 'bad'); }
    input.disabled = false;
    input.focus();
    reload();
  } });
}

/** A UTC time as the value of a datetime-local input. */
function localInput(text) {
  const date = parseTime(text);
  return date ? new Date(date - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16) : '';
}

function clientDialog(client) {
  const c = client || { budget_period: 'month' };
  const originalEnd = localInput(c.expires_at);
  formDialog(client ? `Edit ${c.name}` : 'Create a client', client ? 'Save changes' : 'Create client', h('div', { class: 'fields' },
    field('Name', { name: 'name', value: c.name, required: true, maxlength: 100, wide: true }),
    field('Requests per minute', { name: 'rpm', type: 'number', min: 1, step: 1, value: c.rpm_limit, placeholder: 'No limit' }),
    field('Tokens per minute', { name: 'tpm', type: 'number', min: 1, step: 1, value: c.tpm_limit, placeholder: 'No limit' }),
    field('Budget in US dollars', { name: 'budget', type: 'number', min: 0, step: 'any', value: c.budget_usd, placeholder: 'No budget' }, [
      'With a budget, this token can only use models that have a price. ',
      // A new tab, so that what is typed here is not lost.
      h('a', { href: '#prices', target: '_blank', rel: 'noopener' }, 'See prices (new tab)')]),
    field('Budget resets every', { name: 'period', value: c.budget_period }, null, 'select',
      h('option', { value: 'day' }, 'Day (UTC)'), h('option', { value: 'month' }, 'Month (UTC)')),
    field('Allowed models', { name: 'models', rows: 3, value: (c.allowed_models || []).join('\n'), wide: true, spellcheck: 'false' },
      'One per line. Leave empty to allow all of them.', 'textarea'),
    field('Expires', { name: 'expires', type: 'datetime-local', value: originalEnd, wide: true }, 'Your local time. Leave empty for a token that does not expire.')),
  async form => {
    const body = {
      name: form.name.value.trim(), rpm_limit: optionalNumber(form.rpm), tpm_limit: optionalNumber(form.tpm),
      budget_usd: optionalNumber(form.budget), budget_period: form.period.value,
      allowed_models: form.models.value.split(/[\n,]/).map(s => s.trim()).filter(Boolean),
      expires_at: form.expires.value ? new Date(form.expires.value).toISOString() : null,
    };
    if (client) {
      if (form.expires.value === originalEnd) delete body.expires_at; // the input drops the seconds
      await api('PATCH', `/admin/clients/${c.id}`, body);
      closeDialog();
      toast(`Saved ${body.name}.`);
    } else {
      for (const name in body) if (body[name] === null) delete body[name];
      showToken(await api('POST', '/admin/clients', body));
    }
    loadClients();
  });
}

function showToken({ name, token }) {
  const copyButton = h('button', { class: 'btn primary', type: 'button', onclick: event => copy(token, event.currentTarget) }, 'Copy token');
  openDialog(`Token for ${name}`,
    h('p', { class: 'note' }, 'Copy this token now. It is not shown again, and the gateway cannot recover it.'),
    h('pre', { class: 'secret' }, token),
    h('div', { class: 'actions' }, copyButton, h('button', { class: 'btn', type: 'button', onclick: closeDialog }, 'I have saved it')));
  $('dialog').oncancel = event => event.preventDefault(); // Esc must not lose the token
  copyButton.focus();
}

// ---------------------------------------------------------------- Routes

let routes = [];
const loadRoutes = () => fill($('routes-list'), async () => {
  const data = await api('GET', '/admin/routes');
  routes = data.routes;
  return data;
}, routesView, 'routes');

function routesView() {
  if (!routes.length) return empty('No routes yet. Create one to put several models behind a single name.');
  return routes.map(route => {
    const weighted = route.strategy === 'weighted', total = route.targets.reduce((sum, t) => sum + t.weight, 0);
    return h('div', { class: 'item', 'data-key': `route ${route.alias}` },
      h('div', null, h('strong', null, route.alias),
        h('div', { class: 'soft' }, weighted ? 'Shares requests between targets by weight' : 'Uses the first target that works'),
        h('ol', null, route.targets.map(t => h('li', null, badge(t.provider), t.model,
          weighted && h('span', { class: 'soft' }, ` ${percent(t.weight, total)} (weight ${t.weight})`))))),
      h('div', { class: 'inline' }, button('Edit', () => routeDialog(route), `Edit ${route.alias}`),
        button('Delete', () => confirmDialog(`Delete ${route.alias}?`, 'Requests that ask for this name will no longer be routed to its targets.', 'Delete route', async () => {
          await api('DELETE', `/admin/routes/${encodeURIComponent(route.alias)}`);
          toast(`Deleted ${route.alias}.`);
          loadRoutes();
        }), `Delete ${route.alias}`, 'danger')));
  });
}

function routeDialog(route) {
  let id = 0;
  const target = (t = { provider: '', model: '', weight: 1 }) => ({ ...t, id: ++id });
  const targets = route ? route.targets.map(target) : [target()];
  const list = h('ol', { class: 'targets' });
  const strategy = field('Strategy', { name: 'strategy', value: route?.strategy || 'priority', onchange: () => draw() }, null, 'select',
    h('option', { value: 'priority' }, 'In order: use the first that works'), h('option', { value: 'weighted' }, 'By weight: share the requests'));

  function draw() {
    const weighted = strategy.querySelector('select').value === 'weighted';
    list.classList.toggle('weighted', weighted);
    patch(list, targets.map((t, i) => {
      const move = by => event => {
        targets.splice(i + by, 0, ...targets.splice(i, 1));
        const btn = event.currentTarget;
        draw();
        (btn.disabled ? btn.parentNode.querySelector('button:enabled') : btn).focus();
      };
      const input = (label, name, props) => h('div', null, h('label', { for: `t${t.id}-${name}` }, label),
        h('input', { id: `t${t.id}-${name}`, required: true, spellcheck: 'false', value: t[name], onchange: event => { t[name] = event.currentTarget.value; }, ...props }));
      return h('li', { 'data-key': `t${t.id}` },
        input('Provider', 'provider', { list: 'provider-options' }), input('Model', 'model', { list: 'model-options' }),
        // Disabled when unused: a hidden input that failed validation would block saving.
        h('div', { hidden: !weighted }, input('Weight', 'weight', { type: 'number', min: 1, step: 1, disabled: !weighted })),
        h('div', { class: 'inline' },
          h('button', { class: 'btn', type: 'button', disabled: i === 0, 'aria-label': `Move target ${i + 1} up`, onclick: move(-1) }, '↑'),
          h('button', { class: 'btn', type: 'button', disabled: i === targets.length - 1, 'aria-label': `Move target ${i + 1} down`, onclick: move(1) }, '↓'),
          h('button', { class: 'btn danger', type: 'button', disabled: targets.length === 1, 'aria-label': `Remove target ${i + 1}`,
            onclick: () => { targets.splice(i, 1); draw(); list.querySelector('input').focus(); } }, '✕')));
    }));
  }
  draw();

  formDialog(route ? `Edit ${route.alias}` : 'Create a route', route ? 'Save changes' : 'Create route', [
    h('div', { class: 'fields' },
      field('Name callers use', { name: 'alias', value: route?.alias, readonly: !!route, required: true, placeholder: 'fast', spellcheck: 'false' }), strategy),
    h('h3', null, 'Targets'), list,
    h('p', null, h('button', { class: 'btn small', type: 'button', onclick: () => { targets.push(target()); draw(); list.lastChild.querySelector('input').focus(); } }, 'Add target')),
  ], async form => {
    const alias = form.alias.value.trim();
    if (!route && routes.some(r => r.alias === alias)) throw new ApiError(409, `There is already a route called ${alias}. Edit that one instead.`);
    await api('PUT', `/admin/routes/${encodeURIComponent(alias)}`, {
      strategy: form.strategy.value,
      targets: targets.map(t => ({ provider: t.provider.trim(), model: t.model.trim(), weight: Number(t.weight) || 1 })),
    });
    closeDialog();
    toast(`Saved ${alias}.`);
    loadRoutes();
  });
}

// ---------------------------------------------------------------- Provider keys, custom providers, usage per key

// Each base URL is from the vendor's own docs, read on 2026-12-28.
const PRESETS = {
  openai: 'https://api.openai.com/v1',
  openrouter: 'https://openrouter.ai/api/v1',
  mistral: 'https://api.mistral.ai/v1',
  deepseek: 'https://api.deepseek.com',
  xai: 'https://api.grok.com/v1',
  together: 'https://api.together.ai/v1',
  fireworks: 'https://api.fireworks.ai/inference/v1',
  cerebras: 'https://api.cerebras.ai/v1',
  ollama: 'http://localhost:11434/v1',
};
const PROVIDER_NOTES = {
  openai: 'Once this provider exists, the model name openai/gpt-oss-120b means OpenAI and no longer Groq\'s model. For Groq\'s, ask for groq/openai/gpt-oss-120b.',
  ollama: 'For Ollama on your own machine. If the gateway runs in Docker, replace localhost with host.docker.internal. Ollama ignores the API key, but the gateway needs one, so add any text as the key.',
};

let keys = [];
const usageSort = { column: 0, up: true };

function loadKeys() {
  return Promise.all([
    loadProviders().catch(error => patch($('provider-list'), [note(`Could not load the providers. ${error.message}`, loadKeys)])),
    fill($('keys-list'), async () => { keys = (await api('GET', '/admin/keys')).keys || []; }, keysView, 'stored keys'),
    fill($('usage-list'), () => api('GET', '/admin/keys/usage'), usageView, 'usage per key'),
  ]);
}

/** Options for a <select>, keeping what is chosen if it is still there. */
function setOptions(select, options) {
  const chosen = select.value;
  select.replaceChildren(...options);
  if (options.some(option => option.value === chosen)) select.value = chosen;
}

async function loadProviders() {
  const { providers } = await api('GET', '/admin/providers');
  setOptions($('ak-provider'), providers.map(p => new Option(p.provider)));
  $('provider-options').replaceChildren(...providers.map(p => new Option(p.provider)));
  const custom = providers.filter(p => p.base_url);
  patch($('provider-list'), custom.length ? [h('ul', { class: 'plain' }, custom.map(p => h('li', { 'data-key': `p ${p.provider}` },
    h('span', null, badge(p.provider), p.base_url),
    button('Delete', () => confirmDialog(`Delete ${p.provider}?`, `This also deletes its ${num(p.total_keys)} stored key(s). It cannot be undone.`,
      'Delete provider', async () => {
        await api('DELETE', `/admin/providers/${encodeURIComponent(p.provider)}`);
        toast(`Deleted ${p.provider}.`);
        loadKeys();
      }), `Delete ${p.provider}`, 'danger'))))] : []);
}

function keysView() {
  const names = [...new Set(keys.map(k => k.provider))].sort();
  setOptions($('key-filter'), [new Option('All', ''), ...names.map(name => new Option(name))]);
  if (!keys.length) return empty('No keys yet. Add one above so the gateway can reach a provider.');
  const filter = $('key-filter').value;
  const enabled = keys.filter(k => k.is_enabled).length;
  const left = value => value == null ? 'not reported' : num(value);
  return [
    h('p', { class: 'hint' }, `${num(keys.length)} ${keys.length === 1 ? 'key' : 'keys'}, ${num(enabled)} enabled, ${num(names.length)} ${names.length === 1 ? 'provider' : 'providers'}`),
    ...keys.filter(k => !filter || k.provider === filter).map(k => {
      const name = k.label || `key #${k.id}`;
      return h('div', { class: 'item', 'data-key': `k${k.id}` },
        h('details', null,
          h('summary', null, badge(k.provider), k.api_key_masked || '****', k.label && h('span', { class: 'soft' }, ` ${k.label}`)),
          h('dl', { class: 'facts' }, facts([
            ['ID', k.id], ['Tokens left', left(k.rate_limit_remaining_tokens)], ['Requests left', left(k.rate_limit_remaining_requests)],
            ['Tokens reset', k.rate_limit_reset_tokens || 'not reported'], ['Requests reset', k.rate_limit_reset_requests || 'not reported'],
            ['Last used', when(k.last_used_at)], ['Added', when(k.created_at, UNKNOWN)]]))),
        h('div', { class: 'inline' },
          toggle(k.is_enabled, `${name} enabled`, on => api('PATCH', `/admin/keys/${k.id}`, { is_enabled: on }), loadKeys),
          button('Delete', () => confirmDialog(`Delete ${name}?`, 'The gateway stops using this key. It cannot be undone.', 'Delete key', async () => {
            await api('DELETE', `/admin/keys/${k.id}`);
            toast(`Deleted ${name}.`);
            loadKeys();
          }), `Delete ${name}`, 'danger')));
    }),
  ];
}

function usageView(data) {
  const rows = (data.keys || []).map(k => [k.id, k.label || '', k.provider || '', k.last_24h?.request_count || 0, k.last_24h?.total_tokens || 0,
    k.last_1m?.request_count || 0, k.last_1m?.total_tokens || 0]);
  if (!rows.length) return empty('No key has been used in the last 24 hours.');
  const sum = i => rows.reduce((total, row) => total + row[i], 0);
  const { column, up } = usageSort;
  rows.sort((a, b) => (typeof a[column] === 'string' ? a[column].localeCompare(b[column]) : a[column] - b[column]) * (up ? 1 : -1));
  const names = ['ID', 'Label', 'Provider', 'Requests, 24 h', 'Tokens, 24 h', 'Requests, 1 min', 'Tokens, 1 min'];
  return [
    h('dl', { class: 'dials few' }, names.slice(3).map((name, i) => h('div', null, h('dt', null, name), h('dd', null, short(sum(i + 3)))))),
    table(names.map((name, i) => h('th', { scope: 'col', class: i > 2 && 'num', 'aria-sort': i === column && (up ? 'ascending' : 'descending') },
      h('button', { type: 'button', onclick: () => {
        usageSort.up = i === usageSort.column ? !usageSort.up : true;
        usageSort.column = i;
        patch($('usage-list'), usageView(data));
      } }, name, i === column && (up ? ' ▲' : ' ▼')))),
    rows.map(row => h('tr', { 'data-key': `u${row[0]}` }, row.map((value, i) =>
      td(names[i], i > 2 ? 'num' : i === 1 && 'name', i > 2 ? num(value) : value === '' ? 'none' : value)))), { class: 'stack' }),
  ];
}

// ---------------------------------------------------------------- Prices

let prices = [];

async function loadPrices() {
  const { params } = current;
  await fill($('prices-list'), async () => { prices = (await api('GET', '/admin/prices')).prices; }, pricesView, 'prices');
  if (params.get('model') && current.params === params) { // from "set a price" on a request
    history.replaceState(null, '', '#prices');
    current.params = new URLSearchParams();
    priceDialog({ provider: params.get('provider') || '', model: params.get('model') });
  }
}

const cachePrice = value => value == null ? h('span', { class: 'soft' }, 'as input') : usd(value);

function pricesView() {
  if (!prices.length) return empty('No prices yet. Until you add some, costs show as unknown.');
  return table(['Provider', 'Model', ...['Input', 'Cached input', 'Cache write', 'Output'].map(name => th(name, 'num')), h('th', null, h('span', { class: 'sr' }, 'Actions'))],
    prices.map(p => h('tr', { 'data-key': `${p.provider} ${p.model}` },
      td('Provider', '', p.provider), td('Model', 'name', p.model),
      td('Input', 'num', usd(p.input_per_mtok)), td('Cached input', 'num', cachePrice(p.cached_input_per_mtok)),
      td('Cache write', 'num', cachePrice(p.cache_write_per_mtok)), td('Output', 'num', usd(p.output_per_mtok)),
      h('td', null, h('div', { class: 'inline' }, button('Edit', () => priceDialog(p, true), `Edit the price of ${p.model}`),
        button('Delete', () => confirmDialog(`Delete the price of ${p.model}?`, `New requests to ${p.model} on ${p.provider} may show an unknown cost.`, 'Delete price', async () => {
          await api('DELETE', `/admin/prices?${new URLSearchParams({ provider: p.provider, model: p.model })}`);
          toast(`Deleted the price of ${p.model}.`);
          loadPrices();
        }), `Delete the price of ${p.model}`, 'danger'))))), { class: 'stack' });
}

function priceDialog(p = {}, edit = false) {
  const price = (label, name, value, hint = 'US dollars per million tokens', props = { required: true }) =>
    field(label, { name, type: 'number', min: 0, step: 'any', value, ...props }, hint);
  const optional = { placeholder: 'Same as input' };
  formDialog(edit ? `Edit the price of ${p.model}` : 'Add a price', edit ? 'Save changes' : 'Add price', h('div', { class: 'fields' },
    field('Provider', { name: 'provider', value: p.provider, readonly: edit, required: true, list: 'provider-options', spellcheck: 'false' }),
    field('Model', { name: 'model', value: p.model, readonly: edit, required: true, list: 'model-options', spellcheck: 'false' }),
    price('Input', 'input', p.input_per_mtok), price('Output', 'output', p.output_per_mtok),
    price('Cached input (optional)', 'cached', p.cached_input_per_mtok, 'Read from the provider\'s prompt cache', optional),
    price('Cache write (optional)', 'write', p.cache_write_per_mtok, 'Stored in the provider\'s prompt cache', optional)),
  async form => {
    const provider = form.provider.value.trim().toLowerCase(), model = form.model.value.trim();
    // Saving replaces the whole price, so adding it again would drop its cache prices unseen.
    if (!edit && prices.some(p => p.provider === provider && p.model === model)) {
      throw new ApiError(409, `There is already a price for ${model} on ${provider}. Edit that one instead.`);
    }
    // The gateway resets a cache price that is left out, so all four are always sent.
    await api('PUT', '/admin/prices', { provider, model,
      input_per_mtok: Number(form.input.value), output_per_mtok: Number(form.output.value),
      cached_input_per_mtok: optionalNumber(form.cached), cache_write_per_mtok: optionalNumber(form.write) });
    closeDialog();
    toast(`Saved the price of ${model}.`);
    loadPrices();
  });
}

// ---------------------------------------------------------------- Playground

let playing = null; // the AbortController of the request being answered

async function loadModels() {
  const { data } = await api('GET', '/v1/models');
  $('model-options').replaceChildren(...data.map(model => new Option(model.id)));
}

function playRequest() {
  const value = id => $(id).value.trim();
  const body = { model: value('q-model'), messages: [] };
  if (value('q-provider')) body.provider = value('q-provider');
  if (value('q-system')) body.messages.push({ role: 'system', content: $('q-system').value });
  body.messages.push({ role: 'user', content: $('q-user').value });
  // Some models reject a temperature, so it is sent only when set.
  if (value('q-temp')) body.temperature = Number(value('q-temp'));
  if ($('q-stream').checked) body.stream = true;
  return body;
}

/** The JSON events of a chat stream. Returns true if the stream ended with [DONE]. */
async function* events(res) {
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return false;
    const lines = (buffer + value).split('\n');
    buffer = lines.pop();
    for (const line of lines) {
      const data = line.startsWith('data:') && line.slice(5).trim();
      if (data === '[DONE]') return true;
      if (data) yield JSON.parse(data);
    }
  }
}

async function sendPrompt(event) {
  event.preventDefault();
  if (playing) return;
  const control = playing = new AbortController();
  const body = playRequest(), output = $('output'), text = document.createTextNode('');
  if (body.stream) body.stream_options = { include_usage: true };
  const start = performance.now(), elapsed = () => performance.now() - start;
  let first = null, usage = null, headers = null, raw = null;
  const status = message => { $('play-status').textContent = message; };
  const show = () => patch($('play-facts'), facts([
    ['First token', first == null ? 'not measured' : ms(first)], !playing && ['Total time', ms(elapsed())],
    ['Tokens', usage ? `${num(usage.prompt_tokens)} in, ${num(usage.completion_tokens)} out` : UNKNOWN],
    ['Provider', headers?.get('X-Provider') || (headers?.get('X-Cache') === 'HIT' ? 'none, from cache' : UNKNOWN)],
    ['Cache', CACHE[headers?.get('X-Cache')] || headers?.get('X-Cache') || UNKNOWN],
    parseFloat(headers?.get('X-Semantic-Similarity')) > -1 && ['Similarity', headers.get('X-Semantic-Similarity')],
    headers?.get('X-Request-ID') && ['Request ID', headers.get('X-Request-ID')]]));

  output.replaceChildren(text);
  $('play-error').textContent = '';
  $('play-facts').replaceChildren();
  $('raw').hidden = true;
  $('send').disabled = true;
  $('stop').disabled = false;
  status('Waiting for the first token...');
  try {
    const res = await fetch('/v1/chat/completions', {
      method: 'POST', headers: authorized(), body: JSON.stringify(body), signal: control.signal,
    });
    if (!res.ok) {
      const problem = await res.text();
      // A 403 with an `error` is a rule of this client, such as a model it may not use.
      if (res.status === 401 || (res.status === 403 && !problem.includes('"error"'))) lock('That token was not accepted. Enter a current one.');
      throw new Error(errorText(res.status, problem));
    }
    headers = res.headers;
    if (res.headers.get('Content-Type')?.includes('event-stream')) {
      raw = [];
      const stream = events(res);
      for (;;) {
        const { done, value: chunk } = await stream.next();
        if (done) { if (!chunk) throw new Error('The answer was cut off before it finished.'); break; }
        raw.push(chunk);
        if (chunk.error) throw new Error(chunk.error.message || 'The provider failed part-way.');
        if (chunk.usage) usage = chunk.usage;
        const piece = chunk.choices?.[0]?.delta?.content;
        if (!piece) continue;
        if (first == null) { first = elapsed(); status('Answering...'); show(); }
        const atEnd = output.scrollHeight - output.scrollTop - output.clientHeight < 40;
        text.appendData(piece);
        if (atEnd) output.scrollTop = output.scrollHeight;
      }
    } else {
      raw = await res.json();
      usage = raw.usage;
      const content = raw.choices?.[0]?.message?.content;
      text.data = typeof content === 'string' ? content : content ? JSON.stringify(content) : '';
    }
    if (!text.data) text.data = '(The model returned no text.)';
    status('Done');
  } catch (error) {
    if (control.signal.aborted) status('Stopped');
    else {
      status('Failed');
      $('play-error').textContent = error instanceof TypeError ? 'Lost the connection to the gateway.' : error.message;
    }
  }
  playing = null;
  if (headers) show();
  if (raw) { $('raw').hidden = false; $('raw').data = raw; drawRaw(); }
  const hadFocus = document.activeElement === $('stop');
  $('send').disabled = false;
  $('stop').disabled = true;
  if (hadFocus) $('send').focus();
}

function drawRaw() {
  if (!$('raw').open || !$('raw').data) return;
  const json = JSON.stringify($('raw').data, null, 2);
  // Splitting on a capturing group puts the strings, numbers and keywords at the odd places.
  $('raw-json').replaceChildren(...json.split(/("(?:\\.|[^"\\])*"(?:\s*:)?|-?\d[\d.eE+-]*|\btrue\b|\bfalse\b|\bnull\b)/).map((part, i) =>
    i % 2 ? h('span', { class: part.endsWith(':') ? 'k' : part[0] === '"' ? null : /^[-\d]/.test(part) ? 'n' : 'b' }, part) : part));
}

const shell = text => `'${text.replaceAll("'", `'\\''`)}'`;

function snippet() {
  const body = playRequest(), origin = location.origin;
  switch (document.querySelector('[name=snippet]:checked').value) {
    case 'curl':
      return `curl ${body.stream ? '-N ' : ''}${shell(origin + '/v1/chat/completions')} \\\n  -H 'Authorization: Bearer YOUR_TOKEN' \\\n`
        + `  -H 'Content-Type: application/json' \\\n  -d ${shell(JSON.stringify(body, null, 2))}`;
    case 'python': {
      const { model, messages, provider, temperature, stream } = body, py = JSON.stringify; // JSON strings are valid Python
      return [
        '# pip install openai', 'from openai import OpenAI', '', `client = OpenAI(base_url=${py(origin + '/v1')}, api_key="YOUR_TOKEN")`, '',
        `${stream ? 'stream' : 'answer'} = client.chat.completions.create(`, `    model=${py(model)},`, '    messages=[',
        ...messages.map(m => `        {"role": ${py(m.role)}, "content": ${py(m.content)}},`), '    ],',
        temperature != null && `    temperature=${temperature},`, provider && `    extra_body={"provider": ${py(provider)}},`,
        stream && '    stream=True,', ')',
        ...(stream ? ['for chunk in stream:', '    if chunk.choices:', '        print(chunk.choices[0].delta.content or "", end="", flush=True)']
          : ['print(answer.choices[0].message.content)']),
      ].filter(line => line !== false && line !== undefined).join('\n');
    }
    default:
      return [`export ANTHROPIC_BASE_URL=${shell(origin)}`, 'export ANTHROPIC_AUTH_TOKEN=YOUR_TOKEN', `export ANTHROPIC_MODEL=${shell(body.model)}`,
        // Without this one, its background tasks would ask for a Claude Haiku model.
        `export ANTHROPIC_DEFAULT_HAIKU_MODEL=${shell(body.model)}`, 'claude'].join('\n');
  }
}
const drawSnippet = () => { $('snippet').textContent = snippet(); };

// ---------------------------------------------------------------- Tabs, address bar and refreshing

const LOADERS = { overview: loadOverview, requests: loadRequests, clients: loadClients, routes: loadRoutes, keys: loadKeys, prices: loadPrices, playground: drawSnippet };
const TABS = Object.keys(LOADERS);
const tabButtons = [...document.querySelectorAll('[role=tab]')];
let role = null; // 'admin' or 'client'
let current = { tab: 'overview', params: new URLSearchParams() };

function openTab() {
  const [name, query] = location.hash.slice(1).split('?');
  const tab = role === 'client' ? 'playground' : TABS.includes(name) ? name : 'overview';
  if (tab !== current.tab) scrollTo(0, 0);
  current = { tab, params: new URLSearchParams(tab === name ? query : '') };
  for (const btn of tabButtons) {
    const on = btn.dataset.tab === tab;
    btn.setAttribute('aria-selected', String(on));
    btn.tabIndex = on ? 0 : -1;
    $(`panel-${btn.dataset.tab}`).hidden = !on;
    if (on) btn.parentNode.scrollLeft = btn.offsetLeft - 40;
  }
  $('tip').hidden = true;
  document.title = `${tabButtons.find(btn => btn.dataset.tab === tab).textContent} | SwitchBoard`;
  LOADERS[tab]();
}

/** Change the current tab's parameters in the address bar, so the view can be linked to. */
function setParams(changes) {
  for (const [name, value] of Object.entries(changes)) value ? current.params.set(name, value) : current.params.delete(name);
  const query = current.params.toString();
  history.replaceState(null, '', `#${current.tab}${query ? `?${query}` : ''}`);
  LOADERS[current.tab]();
}

async function checkHealth() {
  let health = null;
  try { health = await api('GET', '/health'); } catch { /* shown as offline */ }
  const line = (led, text) => h('div', null, h('span', { class: `led ${led}` }), text);
  const cache = { ok: ['good', 'Cache connected'], unavailable: ['bad', 'Cache unavailable'] }[health?.cache] || ['', 'Cache status unknown'];
  patch($('status'), [line(health ? 'good' : 'bad', health ? `Gateway ${health.version || 'connected'}` : 'Gateway offline'), health && line(...cache),
    role === 'client' && h('div', null, 'Client token: Playground only')].filter(Boolean));
}

let ticks5s = 0;
function tick() {
  if (document.hidden || $('app').hidden) return;
  const every15s = ticks5s++ % 3 === 0;
  if (every15s) checkHealth();
  // Not while the last one is still loading, or a slow gateway would never get to answer.
  if (role !== 'admin') return;
  if (current.tab === 'overview' && every15s && !$('overview-main').busy) loadOverview();
  if (current.tab === 'requests' && $('live').checked && !$('requests-list').busy) loadRequests();
}

/** Find out what the token may do, then show the page. */
async function start() {
  if (!getToken()) return lock('Paste your token to open the control panel.');
  role = null;
  try {
    await api('GET', '/admin/stats');
    role = 'admin';
  } catch (error) {
    if (error.status === 401) return;
    role = 'admin'; // the gateway may only be down, and each section says so itself
    if (error.status === 403) {
      role = 'client';
      try { await api('GET', '/v1/models'); } catch (e) {
        if (e.status === 401) return;
        if (e.status === 403) return lock('That token was not accepted. Enter a current one.');
      }
    }
  }
  $('gate').hidden = true;
  $('app').hidden = false;
  for (const btn of tabButtons) btn.hidden = role === 'client' && btn.dataset.tab !== 'playground';
  document.querySelector('.keys-hint').hidden = role === 'client';
  openTab();
  checkHealth();
  loadModels().catch(() => {}); // only suggestions: any model name can be typed
  if (role === 'admin' && current.tab !== 'keys') loadProviders().catch(() => {});
}

// ---- Wiring, done once ----

$('gate-form').onsubmit = event => {
  event.preventDefault();
  localStorage.setItem(TOKEN_KEY, $('gate-token').value.trim());
  location.reload(); // nothing loaded with the old token may stay
};
$('change-token').onclick = () => { playing?.abort(); lock('Paste the token to use from now on.'); };

for (const btn of tabButtons) {
  btn.onclick = () => { location.hash = btn.dataset.tab; };
  btn.onkeydown = event => {
    const shown = tabButtons.filter(b => !b.hidden), i = shown.indexOf(btn);
    const to = { ArrowDown: i + 1, ArrowRight: i + 1, ArrowUp: i - 1, ArrowLeft: i - 1, Home: 0, End: -1 }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    const next = shown.at(to % shown.length);
    next.focus();
    next.click();
  };
}
document.onkeydown = event => {
  if (event.ctrlKey || event.metaKey || event.altKey || $('app').hidden || $('dialog').open) return;
  if (event.target.closest('input, textarea, select')) return;
  const tab = TABS[Number(event.key) - 1];
  if (tab) location.hash = tab;
};
window.onhashchange = () => { if (!$('app').hidden) openTab(); };
document.onvisibilitychange = () => { ticks5s = 0; tick(); };
setInterval(tick, 5000);

$('range').onchange = event => setParams({ hours: event.target.value });
let resizing;
window.onresize = () => {
  clearTimeout(resizing);
  resizing = setTimeout(() => { if (current.tab === 'overview' && $('overview-main').shown) patch($('overview-main'), overviewView(analytics)); }, 150);
};

let typing;
$('filters').oninput = () => {
  clearTimeout(typing);
  typing = setTimeout(() => {
    if (current.tab === 'requests') setParams(Object.fromEntries(FILTERS.map(name => [name, $('filters').elements[name].value.trim()])));
  }, 300);
};
$('filters').onreset = () => setParams(Object.fromEntries(FILTERS.map(name => [name, ''])));
$('filters').onsubmit = event => event.preventDefault();

$('new-client').onclick = () => clientDialog();
$('new-route').onclick = () => routeDialog();
$('new-price').onclick = () => priceDialog();
$('refresh-keys').onclick = loadKeys;
$('key-filter').onchange = () => patch($('keys-list'), [keysView()].flat());

$('add-key').onsubmit = event => submitting(event, async () => {
  const provider = $('ak-provider').value;
  await api('POST', '/admin/keys', { provider, api_key: $('ak-key').value.trim(), label: $('ak-label').value.trim() });
  $('ak-key').value = $('ak-label').value = '';
  toast(`Added a key for ${provider}.`);
  loadKeys();
});
$('ap-preset').append(...Object.keys(PRESETS).map(name => new Option(name)));
$('ap-preset').onchange = () => {
  const name = $('ap-preset').value;
  $('ap-name').value = name;
  $('ap-url').value = PRESETS[name] || '';
};
$('add-provider').oninput = $('add-provider').onchange = event => {
  if (event.target !== $('ap-preset')) $('ap-preset').value = '';
  showProviderNote();
};
const showProviderNote = () => {
  const name = $('ap-name').value.trim().toLowerCase();
  $('ap-note').textContent = Object.hasOwn(PROVIDER_NOTES, name) ? PROVIDER_NOTES[name] : '';
};
$('add-provider').onsubmit = event => submitting(event, async () => {
  const name = $('ap-name').value.trim().toLowerCase();
  await api('POST', '/admin/providers', { name, base_url: $('ap-url').value.trim() });
  $('add-provider').reset();
  showProviderNote();
  toast(`Added ${name}. Now add a key for it.`);
  await loadProviders();
  $('ak-provider').value = name;
});

$('play').onsubmit = sendPrompt;
$('stop').onclick = () => playing?.abort();
$('play').oninput = $('snippet-kind').onchange = drawSnippet;
$('q-user').onkeydown = event => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) $('play').requestSubmit(); };
$('raw').ontoggle = drawRaw;
$('copy-snippet').onclick = event => copy(snippet(), event.currentTarget);

start();
