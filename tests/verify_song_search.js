// Verifies the song stats: the insights:song-search card (type a song) and the
// song:card popup (tap any song name), both showing the exact number of plays
// today / 7 days / 30 days / all time, split by station.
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
//   8. the search card lives in Insights; the Now tab stays search-free
//      (Bar, 2026-11-30: "the Now tab needs to be as simple as possible")
//   9. tapping a song name (Now current + previous, history) opens the popup
//      with that song's counts; unknown, jingle and not-yet-loaded songs say
//      so; ✕, the backdrop and Escape close it
//  10. a top-songs row opens the popup, and its "history" button runs the old
//      drill-down (filter + time window) and closes the popup
//  11. same station first (Bar, 2026-12-01): a song tapped on a station's Now
//      card or a history row opens filtered to THAT station (counts, all-time
//      total, last play, today's play times, bar strip); station chips switch
//      to all stations and back; top songs and search follow the top pills
//
// Usage:  node tests/verify_song_search.js [path/to/index.html]   (exit 0 = pass)
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const SRC = process.argv[2] || path.join(ROOT, 'docs', 'index.html');
const script = fs.readFileSync(SRC, 'utf-8').match(/<script>([\s\S]*?)<\/script>/g).pop()
  .replace(/^<script>/, '').replace(/<\/script>$/, '');

// ── fixture: 30 Israel days ending on the REAL Israel today, so cards
// rendered with the page's own clock are deterministic on any day ─────
const TODAY = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Jerusalem' });
const addDays = (ymd, n) => { const [y, m, d] = ymd.split('-').map(Number); return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10); };
const DAYS = [];
for (let i = 29; i >= 0; i--) DAYS.push(addDays(TODAY, -i));
const T = 29;   // today's day index
// Israel 08:12, 11:40, 15:03 today (Israel is UTC+2 in winter, +3 in summer;
// derive the offset instead of assuming it).
const ilUnix = (hh, mm) => {
  const [y, m, d] = TODAY.split('-').map(Number);
  const guess = Date.UTC(y, m - 1, d, hh, mm) / 1000;
  const shown = new Date(guess * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Jerusalem' });
  const [sh, sm] = shown.split(':').map(Number);
  return guess - ((sh * 60 + sm) - (hh * 60 + mm)) * 60;
};
const T1 = ilUnix(8, 12), T2 = ilUnix(11, 40), T3 = ilUnix(15, 3), T4 = ilUnix(16, 45);
const SONGS = {
  days: DAYS, stations: ['galgalatz', 'kan-88', 'galil'], tz: 'Asia/Jerusalem',
  songs: [
    // 4 today (3 galgalatz, 1 kan-88), 2 three days ago, 1 ten days ago, total 50
    // per station all time: galgalatz 30 (last T4), kan-88 15 (last T2), galil 5
    // today's times: galgalatz 08:12, 15:03, 16:45; kan-88 11:40
    ['Marina Maximilian', 'עמוק בטל', 50, T4, 0, [T - 10, 2, 1, T - 3, 1, 2, T, 0, 3, T, 1, 1],
      [0, 30, T4, 1, 15, T2, 2, 5, 1763000000], [0, T1, 1, T2, 0, T3, 0, T4]],
    ['Danny Sanderson', 'Gan Eden', 9, 1764000000, 1, [T - 5, 1, 1], [1, 9, 1764000000], []],
    ['Danny Sanderson', 'Kmo Tzipor', 4, 1764000000, 1, [T - 20, 1, 1], [1, 4, 1764000000], []],
    ['<img src=x onerror=alert(1)>', 'שִׁיר עִם נִקּוּד', 1, 1764400000, 2, [T, 2, 1], [2, 1, 1764400000], [2, T1]],
  ].concat(Array.from({ length: 12 }, (_, i) => ['Many Artist', 'Song ' + i, 1, 1764000000, 0, [T - 1, 0, 1], [0, 1, 1764000000], []])),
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
  const docListeners = {};
  const document = {
    getElementById: id => (els[id] = els[id] || el(id)),
    querySelector: sel => (sel === '.tab-btn.active' ? null : el('q:' + sel)),
    querySelectorAll: () => [], createElement: () => el('new'),
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); }, body: el('body'),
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
;globalThis.__t = { setActiveStation(v) { activeStation = v; }, clearHistoryFilter, songState, songMatches, songCounts, onSongSearch, renderSongResults, selectSong, ensureSongIndex, fetchAll,
  songLink, openSongStats, closeSongModal, renderNowPlaying, renderHistory, onTopSongClick,
  get filter() { return activeHistoryFilter; },
  setStations(st) { stations = st; }, setD(d) { Object.assign(D, d); } };
`, sandbox, { filename: 'docs/index.html:script' });
  return { t: sandbox.__t, els, fetched, document, docListeners };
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
  const c = t.songCounts(row0, TODAY);
  check('3. today = 4 (3 galgalatz + 1 kan-88)', c.today === 4, JSON.stringify(c.todayBy));
  check('3. today by station exact', JSON.stringify(c.todayBy) === JSON.stringify({ galgalatz: 3, 'kan-88': 1 }), JSON.stringify(c.todayBy));
  check('3. 7 days = 6 (today 4 + 3 days ago 2)', c.week === 6, c.week);
  check('3. 30 days = 7', c.month === 7, c.month);
  check('3. all time = 50', c.total === 50, c.total);
  check('3. per-day bar data has 30 days, today last', c.perDay.length === 30 && c.perDay[29] === 4 && c.perDay[26] === 2, c.perDay.join(','));
  // Card text uses the real clock, so only check it when the real Israel date is the fixture's.
  check('3. search lists the match with its today/week chip (no inline card)',
    (html.match(/class="song-hit"/g) || []).length === 1 && /4 היום · 6 בשבוע/.test(text(html)) && !/song-answer/.test(html), text(html).slice(0, 200));
  t.selectSong(t.songMatches('עמוק')[0]);
  await sleep(20);
  const mb0 = sb.document.getElementById('songModalBody').innerHTML;
  check('3. tapping the hit opens the popup with the card', sb.document.getElementById('songModal').hidden === false && /stat-card/.test(mb0) && /עמוק בטל/.test(mb0), text(mb0).slice(0, 200));
  check('3. card has a 30-bar strip', (mb0.match(/song-strip-bar/g) || []).length === 30, (mb0.match(/song-strip-bar/g) || []).length);
  t.closeSongModal();

  // 4. index built yesterday: today has no plays yet, the week window shifts
  const y = t.songCounts(row0, addDays(TODAY, 1));
  check('4. next Israel day: today = 0', y.today === 0, y.today);
  check('4. next Israel day: 7 days = 6 (yesterday 4 + 4 days ago 2)', y.week === 6, y.week);
  const z = t.songCounts(row0, addDays(TODAY, 4));
  check('4. four days later: 7 days = 4 (the plays 3 days before today drop out)', z.week === 4, z.week);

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
  await sleep(20);
  check('5. tapping a row opens its popup', /Kmo Tzipor/.test(sb.document.getElementById('songModalBody').innerHTML));
  check('5. the list stays under the popup', /class="song-hit"/.test(sb.document.getElementById('songResults').innerHTML));
  t.closeSongModal();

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

  // 8. placement
  const page = fs.readFileSync(SRC, 'utf-8');
  const npStart = page.indexOf('id="tab-np"'), insStart = page.indexOf('id="tab-insights"'), deepStart = page.indexOf('id="tab-deep"');
  const at = page.indexOf('id="songSearch"');
  check('8. search card is in the Insights tab', at > insStart && at < deepStart, { at, insStart, deepStart });
  check('8. Now tab has no search box', !page.slice(npStart, insStart).includes('songSearch'));
  check('8. search card is the first card in Insights', page.indexOf('<div class="card">', insStart) < at &&
    page.indexOf('<div class="card">', page.indexOf('<div class="card">', insStart) + 1) > at);

  // 9. tappable names -> popup
  const fire = (type, ev) => (sb.docListeners[type] || []).forEach(fn => fn(ev));
  const tap = node => fire('click', { target: { closest: sel => node(sel) }, preventDefault() {} });
  const link = t.songLink('A & B', 'T "x"', 'inner');
  check('9. songLink keeps raw artist/title in data-* (escaped for the attribute)', /data-sa="A &amp; B"/.test(link) && /data-st="T &quot;x&quot;"/.test(link) && /class="song-link"/.test(link), link);
  t.setD({ current: [{ station_slug: 'galgalatz', artist: 'Marina Maximilian', title: 'עמוק בטל', recognized_at: '2026-11-30T09:00:00Z' }],
           history: { history: [{ id: 2, station_slug: 'galgalatz', artist: 'Marina Maximilian', title: 'עמוק בטל', recognized_at: '2026-11-30T09:00:00Z' },
                                { id: 1, station_slug: 'galgalatz', artist: 'Danny Sanderson', title: 'Gan Eden', recognized_at: '2026-11-30T08:55:00Z' }] } });
  t.renderNowPlaying();
  const np = sb.document.getElementById('npGrid').innerHTML;
  check('9. Now card: current song is a song-link', /class="song-link" data-sa="Marina Maximilian" data-st="עמוק בטל"/.test(np), np.slice(0, 300));
  check('9. Now card: previous song is a song-link', /class="song-link" data-sa="Danny Sanderson" data-st="Gan Eden"/.test(np));
  const modal = sb.document.getElementById('songModal'), mbody = sb.document.getElementById('songModalBody');
  modal.hidden = true;
  tap(sel => sel === '.song-link' ? { dataset: { sa: 'Marina Maximilian', st: 'עמוק בטל' } } : null);
  await sleep(20);
  check('9. tapping a song name opens the popup', modal.hidden === false);
  check('9. popup shows that song with its section tag and counts', /data-sec="song:card"/.test(mbody.innerHTML) && /song-answer/.test(mbody.innerHTML) && /עמוק בטל/.test(mbody.innerHTML), text(mbody.innerHTML).slice(0, 160));
  check('9. lookup ignores case (song_key)', (await t.openSongStats('MARINA MAXIMILIAN', 'עמוק בטל'), /stat-card/.test(mbody.innerHTML)));
  fire('keydown', { key: 'Escape' });
  check('9. Escape closes', modal.hidden === true);
  await t.openSongStats('Nobody', 'Never Played');
  check('9. unknown song: says no plays in 30 days', /אין השמעות שלו ב-30 הימים האחרונים/.test(mbody.innerHTML) && !/stat-card/.test(mbody.innerHTML), text(mbody.innerHTML));
  tap(sel => sel === '[data-song-close]' ? {} : null);
  check('9. ✕ / backdrop closes', modal.hidden === true);
  t.setD({ jingles: { tracks: [{ artist: 'Galgalatz', title: 'Jingle', kind: 'jingle' }] } });
  await t.openSongStats('Galgalatz', 'Jingle');
  check('9. jingle: says it is not counted', /לא נספר/.test(mbody.innerHTML), text(mbody.innerHTML));
  t.closeSongModal();
  const cold = makeSandbox(false);
  await sleep(50);
  await cold.t.openSongStats('Marina Maximilian', 'עמוק בטל');
  const cb = cold.document.getElementById('songModalBody').innerHTML;
  check('9. index unavailable: says so, never a fake 0', /לא הצלחנו לטעון/.test(cb) && !/stat-card/.test(cb), text(cb));

  // 10. top songs row -> popup -> history drill-down
  const row = { dataset: { title: 'עמוק בטל', artist: 'Marina Maximilian', count: '4', stations: '{"galgalatz":3}', window: '24h' } };
  t.onTopSongClick({ target: { closest: sel => (sel === '.top-row' ? row : null) } });
  await sleep(20);
  check('10. top-songs row opens the popup', modal.hidden === false && /song-answer/.test(mbody.innerHTML));
  check('10. popup offers the history drill-down', /data-song-drill/.test(mbody.innerHTML));
  tap(sel => sel === '[data-song-drill]' ? {} : null);
  const f = t.filter;
  check('10. history button runs the drill-down with the row window', f && f.title === 'עמוק בטל' && f.timeWindow === '24h' && f.count === 4, f);
  check('10. and closes the popup', modal.hidden === true);

  // 11. same station first
  const g = t.songCounts(row0, TODAY, 'galgalatz');
  check('11. counts for one station: today 3, week 3, 30 days 3', g.today === 3 && g.week === 3 && g.month === 3, g);
  check('11. all-time total and last play are that station\'s', g.total === 30 && g.last === T4 && g.lastSlug === 'galgalatz', g);
  check('11. today\'s times are that station\'s, oldest first', JSON.stringify(g.times.map(x => x.unix)) === JSON.stringify([T1, T3, T4]), g.times);
  check('11. strip is that station\'s', g.perDay[T] === 3 && g.perDay[T - 3] === 0, g.perDay.slice(-4));
  const k = t.songCounts(row0, TODAY, 'kan-88');
  check('11. other station: kan-88 today 1, week 3, total 15', k.today === 1 && k.week === 3 && k.total === 15 && k.times.length === 1, k);
  check('11. all stations unchanged: today 4, total 50, 4 times', t.songCounts(row0, TODAY).today === 4 && t.songCounts(row0, TODAY).total === 50 && t.songCounts(row0, TODAY).times.length === 4);
  check('11. next day: no play times listed', t.songCounts(row0, addDays(TODAY, 1), 'galgalatz').times.length === 0);

  t.renderNowPlaying();
  const np2 = sb.document.getElementById('npGrid').innerHTML;
  check('11. Now card link carries its station', /data-st="עמוק בטל" data-ss="galgalatz"/.test(np2), np2.slice(0, 400));
  tap(sel => sel === '.song-link' ? { dataset: { sa: 'Marina Maximilian', st: 'עמוק בטל', ss: 'galgalatz' } } : null);
  await sleep(20);
  let mb = mbody.innerHTML;
  check('11. popup opens on the tapped station', t.songState.modal.station === 'galgalatz' && /היום בגלגלצ/.test(text(mb)), text(mb).slice(0, 200));
  check('11. its chip is active, "all stations" is offered', /class="pill active" data-song-station="galgalatz"/.test(mb) && /data-song-station=""/.test(mb), mb.match(/data-song-station="[^"]*"/g));
  const statVals = [...mb.matchAll(/stat-card-value">(\d+)</g)].map(m => +m[1]);
  check('11. stat cards: 3 today, 3 week, 3 month, 30 total', JSON.stringify(statVals) === '[3,3,3,30]', statVals);
  const timeChips = (mb.match(/<div class="song-times">[\s\S]*?<\/div>/) || [''])[0];
  check('11. lists today\'s 3 play times on that station', ['08:12', '15:03', '16:45'].every(x => timeChips.includes(x)) && !timeChips.includes('11:40'), text(timeChips));
  check('11. last play says "on this station"', /הושמע לאחרונה בתחנה הזו/.test(mb));
  tap(sel => sel === '[data-song-station]' ? { dataset: { songStation: '' } } : null);
  mb = mbody.innerHTML;
  check('11. "all stations" chip switches to all: 4 today, 50 total, 4 times',
    t.songState.modal.station === null && JSON.stringify([...mb.matchAll(/stat-card-value">(\d+)</g)].map(m => +m[1])) === '[4,6,7,50]' && /11:40/.test(mb), text(mb).slice(0, 200));
  tap(sel => sel === '[data-song-station]' ? { dataset: { songStation: 'kan-88' } } : null);
  check('11. a station chip switches to it', t.songState.modal.station === 'kan-88' && /היום בכאן 88/.test(text(mbody.innerHTML)));
  t.closeSongModal();

  t.clearHistoryFilter();            // section 10 left its drill-down filter on
  sb.document.getElementById("histSearch").value = "";
  t.renderHistory();
  const hl = sb.document.getElementById('historyList').innerHTML;
  check('11. history row link carries its station', /class="song-link hist-info" data-sa="Danny Sanderson" data-st="Gan Eden" data-ss="galgalatz"/.test(hl), hl.slice(0, 300));
  await t.openSongStats('Danny Sanderson', 'Gan Eden', null, 'galgalatz');
  mb = mbody.innerHTML;
  check('11. never on this station: says so, chip still offered, total 0', /לא הושמע בתחנה הזו/.test(mb) && /data-song-station="galgalatz"/.test(mb) &&
    JSON.stringify([...mb.matchAll(/stat-card-value">(\d+)</g)].map(m => +m[1])) === '[0,0,0,0]', text(mb).slice(0, 200));
  t.closeSongModal();
  t.setActiveStation('kan-88');
  t.onTopSongClick({ target: { closest: sel => (sel === '.top-row' ? row : null) } });
  await sleep(20);
  check('11. top-songs row follows the top station pill', t.songState.modal.station === 'kan-88');
  t.closeSongModal();
  t.selectSong(t.songMatches('עמוק')[0]);
  await sleep(20);
  check('11. a search hit follows the top station pill', t.songState.modal.station === 'kan-88');
  t.closeSongModal();
  t.setActiveStation(null);

  let fail = 0;
  for (const [label, pass, detail] of results) {
    console.log((pass ? '  PASS  ' : '  FAIL  ') + label + (pass ? '' : '   -> ' + JSON.stringify(detail)));
    if (!pass) fail++;
  }
  console.log('\n' + (fail ? fail + ' FAILED' : 'ALL PASSED') + ' (' + results.length + ' checks)');
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
