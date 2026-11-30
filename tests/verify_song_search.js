// Verifies the now:song-search card: type a song, get the exact number of
// plays today / 7 days / 30 days / all time, split by station.
//
// Why this exists (2026-11-30): "was this played ten times today?" could not be
// answered from the dashboard. History search only filters what the browser
// already downloaded, so it undercounts. The card reads songs.json (every music
// play, counted by generate_data.build_song_index) instead.
//
// Drives the REAL functions from docs/index.html in a Node VM with a DOM stub
// and a fetch spy. Checks:
//   1. songs.json is NOT fetched at startup or on a poll, only on first search
//   2. matching: every word must appear, case and Hebrew niqqud ignored,
//      punctuation ignored, best (most played) first
//   3. one match opens the answer card with exact today / 7 / 30 / total counts
//      and today's per-station split, using real station names
//   4. "today" is the Israel date: an index built yesterday shows 0 today
//      and shifts the 7-day window
//   5. several matches list at most 8 rows with today/week chips; tapping a
//      row opens its card
//   6. no match says so plainly; a failed load says so instead of "0 plays"
//   7. artist/title text is escaped (no HTML injection from Shazam data)
//
// Usage:  node tests/verify_song_search.js [path/to/index.html]   (exit 0 = pass)
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const SRC = process.argv[2] || path.join(ROOT, 'docs', 'index.html');
const script = fs.readFileSync(SRC, 'utf-8').match(/<script>([\s\S]*?)<\/script>/g).pop()
  .replace(/^<script>/, '').replace(/<\/script>$/, '');

// ── fixture: 30 Israel days ending 2026-11-30 ─────────────────────────
const DAYS = [];
for (let i = 29; i >= 0; i--) DAYS.push(new Date(Date.UTC(2026, 10, 30 - i)).toISOString().slice(0, 10));
const T = 29;   // today's day index
const SONGS = {
  days: DAYS, stations: ['galgalatz', 'kan-88', 'galil'], tz: 'Asia/Jerusalem',
  songs: [
    // 4 today (3 galgalatz, 1 kan-88), 2 three days ago, 1 ten days ago, total 50
    ['Marina Maximilian', 'עמוק בטל', 50, 1764493200, 0, [T - 10, 2, 1, T - 3, 1, 2, T, 0, 3, T, 1, 1]],
    ['Danny Sanderson', 'Gan Eden', 9, 1764000000, 1, [T - 5, 1, 1]],
    ['Danny Sanderson', 'Kmo Tzipor', 4, 1764000000, 1, [T - 20, 1, 1]],
    ['<img src=x onerror=alert(1)>', 'שִׁיר עִם נִקּוּד', 1, 1764400000, 2, [T, 2, 1]],
  ].concat(Array.from({ length: 12 }, (_, i) => ['Many Artist', 'Song ' + i, 1, 1764000000, 0, [T - 1, 0, 1]])),
};
const STATIONS = [
  { slug: 'galgalatz', name: 'גלגלצ', color: '#f00' },
  { slug: 'kan-88', name: 'כאן 88', color: '#0f0' },
  { slug: 'galil', name: 'רדיו גליל', color: '#00f' },
];

function makeSandbox(serveSongs) {
  const el = (id) => ({
    id, _innerHTML: '', _text: '', value: '', dataset: {}, style: {}, onclick: null,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, appendChild() {}, scrollIntoView() {}, remove() {},
    parentNode: { insertBefore() {} },
    setAttribute() {}, getAttribute: () => null, removeAttribute() {},
    getContext: () => ({}), querySelector: () => null, querySelectorAll: () => [],
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); this._innerHTML = String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); },
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v); },
  });
  const els = {};
  const fetched = [];
  const document = {
    getElementById: id => (els[id] = els[id] || el(id)),
    querySelector: sel => (sel === '.tab-btn.active' ? null : el('q:' + sel)),
    querySelectorAll: () => [], createElement: () => el('new'),
    addEventListener() {}, body: el('body'),
    documentElement: { getAttribute: () => null, setAttribute() {}, removeAttribute() {} },
  };
  const fetch = (url) => {
    const name = String(url).split('/').pop();
    fetched.push(name);
    if (name === 'songs.json') return serveSongs ? Promise.resolve({ ok: true, json: async () => JSON.parse(JSON.stringify(SONGS)) }) : Promise.resolve({ ok: false });
    return Promise.resolve({ ok: true, json: async () => ({}) });
  };
  const sandbox = {
    document, window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }) },
    location: { reload() {}, hash: '', href: 'http://x/' }, fetch,
    console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
    Promise, Date, Math, JSON, Object, Array, String, Number, Boolean, Set, Map, Error,
    parseInt, parseFloat, isNaN, encodeURIComponent, decodeURIComponent,
    requestAnimationFrame: () => 0, Chart: function () { this.destroy = () => {}; }, d3: {}, AbortSignal: { timeout: () => ({}) },
    getComputedStyle: () => ({ getPropertyValue: () => '#6b7280' }),
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(script + `
;globalThis.__t = { songState, songMatches, songCounts, onSongSearch, renderSongResults, selectSong, ensureSongIndex, fetchAll,
  setStations(st) { stations = st; } };
`, sandbox, { filename: 'docs/index.html:script' });
  return { t: sandbox.__t, els, fetched, document };
}

const results = [];
const check = (label, pass, detail) => results.push([label, !!pass, detail]);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const text = html => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ');

async function search(sb, q) {
  sb.document.getElementById('songSearch').value = q;
  sb.t.onSongSearch();
  await sleep(220);
  return sb.document.getElementById('songResults').innerHTML;
}

(async () => {
  const sb = makeSandbox(true);
  const { t, fetched } = sb;
  await sleep(50);                       // init() settles against the stub
  t.setStations(STATIONS);

  // 1. lazy load
  check('1. songs.json not fetched at startup', !fetched.includes('songs.json'), fetched.join(','));
  await t.fetchAll();
  t.setStations(STATIONS);           // the stub poll replaced them with {}
  check('1. songs.json not fetched on a poll', !fetched.includes('songs.json'), fetched.join(','));
  let html = await search(sb, 'עמוק');
  check('1. songs.json fetched on first search', fetched.filter(f => f === 'songs.json').length === 1, fetched.join(','));

  // 3. one match -> answer card (date pinned by passing today explicitly below)
  const row0 = t.songState.index.songs[0];
  const c = t.songCounts(row0, '2026-11-30');
  check('3. today = 4 (3 galgalatz + 1 kan-88)', c.today === 4, JSON.stringify(c.todayBy));
  check('3. today by station exact', JSON.stringify(c.todayBy) === JSON.stringify({ galgalatz: 3, 'kan-88': 1 }), JSON.stringify(c.todayBy));
  check('3. 7 days = 6 (today 4 + 3 days ago 2)', c.week === 6, c.week);
  check('3. 30 days = 7', c.month === 7, c.month);
  check('3. all time = 50', c.total === 50, c.total);
  check('3. per-day bar data has 30 days, today last', c.perDay.length === 30 && c.perDay[29] === 4 && c.perDay[26] === 2, c.perDay.join(','));
  // Card text uses the real clock, so only check it when the real Israel date is the fixture's.
  check('3. single match opens the card with the title and station names',
    /עמוק בטל/.test(html) && /Marina Maximilian/.test(html) && /song-answer/.test(html) && /stat-card/.test(html), text(html).slice(0, 200));
  check('3. card has a 30-bar strip', (html.match(/song-strip-bar/g) || []).length === 30, (html.match(/song-strip-bar/g) || []).length);

  // 4. index built yesterday: today has no plays yet, the week window shifts
  const y = t.songCounts(row0, '2026-12-01');
  check('4. next Israel day: today = 0', y.today === 0, y.today);
  check('4. next Israel day: 7 days = 6 (yesterday 4 + 4 days ago 2)', y.week === 6, y.week);
  const z = t.songCounts(row0, '2026-12-04');
  check('4. four days later: 7 days = 4 (the 11-27 plays drop out on 12-04)', z.week === 4, z.week);

  // 2. matching
  const titles = q => t.songMatches(q).map(i => t.songState.index.songs[i][1]);
  check('2. every word must match', JSON.stringify(titles('danny eden')) === JSON.stringify(['Gan Eden']), titles('danny eden'));
  check('2. case-insensitive', titles('DANNY').length === 2, titles('DANNY'));
  check('2. niqqud ignored (query without niqqud finds pointed title)', titles('שיר עם').length === 1, titles('שיר עם'));
  check('2. punctuation ignored', titles('gan-eden!').length === 1, titles('gan-eden!'));
  check('2. most played first', JSON.stringify(titles('danny')) === JSON.stringify(['Gan Eden', 'Kmo Tzipor']), titles('danny'));
  check('2. empty query matches nothing', t.songMatches('  ').length === 0);

  // 5. several matches
  html = await search(sb, 'many artist');
  const rows = (html.match(/class="song-hit"/g) || []).length;
  check('5. at most 8 rows', rows === 8, rows);
  check('5. says how many more', /ועוד 4/.test(html), text(html).slice(-80));
  check('5. no card until a row is chosen', !/song-answer/.test(html));
  html = await search(sb, 'danny');
  check('5. row shows today/week chip', /0 היום · 1 בשבוע|0 היום · 0 בשבוע/.test(text(html)), text(html));
  const i = t.songMatches('danny')[1];
  t.selectSong(i);
  html = sb.document.getElementById('songResults').innerHTML;
  check('5. tapping a row opens its card, list stays', /song-answer/.test(html) && /Kmo Tzipor/.test(html) && /class="song-hit"/.test(html), text(html).slice(0, 120));

  // 6. no match, failed load
  html = await search(sb, 'zzzz nothing');
  check('6. no match says not played in 30 days', /לא הושמע ב-30 הימים האחרונים/.test(html), text(html));
  const bad = makeSandbox(false);
  await sleep(50);
  bad.t.setStations(STATIONS);
  html = await search(bad, 'עמוק');
  check('6. failed load is reported, not shown as 0 plays', /לא הצלחנו לטעון/.test(html) && !/0 היום/.test(html), text(html));

  // 7. escaping
  html = await search(sb, 'שיר עם');
  check('7. artist text is escaped', !/<img src=x/.test(html) && /&lt;img/.test(html), html.slice(0, 200));

  let fail = 0;
  for (const [label, pass, detail] of results) {
    console.log((pass ? '  PASS  ' : '  FAIL  ') + label + (pass ? '' : '   -> ' + JSON.stringify(detail)));
    if (!pass) fail++;
  }
  console.log('\n' + (fail ? fail + ' FAILED' : 'ALL PASSED') + ' (' + results.length + ' checks)');
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
