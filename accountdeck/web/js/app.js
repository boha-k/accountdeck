/* AccountDeck 2 — the page's one loop: which Mac is on it, its state, and when to draw.
 * Two Macs matter: the one you sit at (its state is always read) and the one you look at, which the picker chooses
 * (SPEC D9). A module registers the part of the page it draws (`view`); whenever something changed, every part is drawn
 * again from one context, and AD.dom changes only what differs. One module's mistake never blanks another's part.
 * The clock is one timer: every second while something on the page ends within 5 minutes, every 30 s within the hour,
 * else on the minute, as always in a hidden page. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const APPS = ['claude_cli', 'codex', 'claude', 'antigravity'];            // always in this order
  const SIGNS = { claude_cli: 'terminal', codex: 'braces', claude: 'window', antigravity: 'float' };     // their icons
  const PATIENCE_MS = 200;                     // an answer quicker than this needs no placeholders
  const REFRESH_LIMIT_MS = 120000;             // a refresh that takes longer is no longer waited for

  let mine = null;                             // the state of the Mac you sit at
  const theirs = new Map();                    // ref → the last state of another Mac
  let wanted;                                  // the ref picked, null for this Mac; undefined until its first state is here
  let shown = null;                            // the ref on the page; follows `wanted` once that Mac's state is here
  let connection = 'ok';                       // 'ok', 'offline', 'signin' or 'closed' (you quit it from here)
  let context = null;                          // what the page was last drawn from

  function step(what, work) {
    try {
      return work();
    } catch (error) {
      console.error(`AccountDeck 2: ${what} failed.`, error);
      return undefined;
    }
  }

  function kept(key) {
    try {
      return JSON.parse(window.localStorage.getItem(key));
    } catch (err) {
      return null;
    }
  }

  function keep(key, value) {
    try {
      window.localStorage.setItem(key, JSON.stringify(value));
    } catch (err) {
      // Storage can be blocked; the choice then lasts for this page only.
    }
  }

  // ---- Which Mac ----------------------------------------------------------------------------------

  const linkOf = (state) => (state && state.link) || {};

  // The Main Mac first, then the Linked Macs, the same on every Mac. Linked Macs can't look at each other.
  function offered() {
    const link = linkOf(mine);
    const all = (link.macs || []).filter((mac) => link.role !== 'linked' || mac.this || mac.role === 'main')
      .map((mac) => ({ ...mac, kind: mac.kind || 'desktop', needs: mac.needs || 0 }));
    return all.length > 1 ? [...all.filter((mac) => mac.role === 'main'), ...all.filter((mac) => mac.role !== 'main')] : [];
  }

  // The ref whose own state the page needs, or null: the Main Mac's summary of a Linked Mac reads the Main Mac's state.
  const needed = () => (linkOf(mine).role === 'linked' ? wanted || null : null);

  let following = null;
  let unfollow = () => {};
  let patience = null;
  let picking = false;                         // the owner picked a Mac; nobody else may take the focus to the picker

  function follow() {
    const ref = needed();
    if (ref === following) return;
    unfollow();
    following = ref;
    unfollow = ref ? AD.api.follow(ref, (state) => onTheirs(ref, state), (error) => onRefused(ref, error)) : () => {};
  }

  /** Look at a Mac of the picker, by its ref. The page changes over when that Mac's state is here, in one go: one Mac's
   * numbers never stand under another's name. The focus ends on the picker. */
  function look(ref) {
    const mac = offered().find((item) => item.ref === ref);
    if (!mac) return false;
    wanted = mac.this ? null : mac.ref;
    picking = true;
    keep('ad2.mac', mac.ref);
    turn();
    return true;
  }

  function turn() {
    follow();
    window.clearTimeout(patience);
    if (!needed() || theirs.has(needed())) arrive();
    else patience = window.setTimeout(arrive, PATIENCE_MS);
  }

  function arrive() {
    window.clearTimeout(patience);
    const moved = shown !== (wanted || null);
    shown = wanted || null;
    AD.api.look(needed());
    draw();
    if (moved) document.getElementById('content').scrollTo({ top: 0, behavior: 'instant' });
    if (!picking) return;
    picking = false;
    // Three Macs are segments, or a pop-up button in a narrow window: whichever is on screen.
    const control = Array.from(document.querySelectorAll('.picker [aria-checked="true"], .picker [aria-haspopup]')).find((node) => node.offsetParent);
    if (control) control.focus();
  }

  // The Main Mac the first time, the last choice after that; this Mac when the one on the page is not offered any more.
  function choose() {
    const macs = offered();
    const find = (test) => { const mac = macs.find(test); return mac && !mac.this ? mac.ref : null; };
    if (wanted === undefined) {
      const last = kept('ad2.mac');
      wanted = macs.some((mac) => mac.ref === last) ? find((mac) => mac.ref === last) : find((mac) => mac.role === 'main');
    } else if (wanted) {
      wanted = find((mac) => mac.ref === wanted);
    }
  }

  function onMine(state) {
    observeClock(state);
    mine = state;
    AD.api.pace(linkOf(state).poll_ms);
    choose();
    if (wanted === shown && context) {
      follow();
      draw();
    } else {
      turn();
    }
  }

  function onTheirs(ref, state) {
    const view = linkOf(state).view;
    if (view && view.ref === ref) theirs.set(ref, state);
    // An app that doesn't know `mac` yet answers about itself: that is not the Mac that was asked for.
    else if (!theirs.has(ref)) wanted = null;
    if (shown === ref && wanted === ref) draw();
    else turn();
  }

  function onRefused(ref, error) {
    theirs.delete(ref);
    wanted = null;
    turn();
    AD.toast(error.message, 'bad');
  }

  // ---- What the page is drawn from ------------------------------------------------------------------

  function appsOf(state) {
    const saved = ((state.providers || {}).antigravity || {}).accounts || [];
    return APPS.filter((app) => (app === 'antigravity' ? saved.length : (state.accounts || []).some((account) => account.provider === app)));
  }

  // While two Macs run versions that can't talk, the one that must update: the older of the Mac you sit at and the one it
  // can't talk to, which `state` marks (it may be either). Null without such a gap; a version that can't be read is newer.
  function behindOf(macs) {
    const other = macs.find((mac) => !mac.this && mac.state === 'update_needed');
    if (!other) return null;
    const me = macs.find((mac) => mac.this);
    const parts = (version) => String(version || '').split('.').map(Number);
    const [mine, theirs] = [parts(me && me.version), parts(other.version)];
    const at = mine.findIndex((part, i) => part !== (theirs[i] || 0));
    return me && at >= 0 && mine[at] < (theirs[at] || 0) ? me : other;
  }

  // Something is under way whose end the owner waits for: read more often.
  function busy(state) {
    return !!state && (!!(state.pending || state.login) || (linkOf(state).requests || []).length > 0
      || Object.values(state.providers || {}).some((app) => app && (
        /^(signing_in|waiting_exit|restoring)$/.test((app.enrollment || {}).phase) || (app.refresh || {}).busy || app.switching)));
  }

  // The server gathers, orders and counts the list (SPEC D10). The page adds only what the server can't say: that the page
  // has lost it. That stands first.
  const LOST = { offline: 'app_down', signin: 'page_out', closed: 'app_quit' };

  function needsOf(state, device) {
    const { count, items } = (!device && state && state.needs) || { count: null, items: [] };
    const kind = LOST[connection];
    return { count, items: kind ? [{ key: kind, kind, level: 'bad', provider: null, account: null, args: {}, actions: [] }, ...items] : items };
  }

  let picks = kept('ad2.apps') || {};          // the last app picked, for each Mac looked at

  /* What every view, watcher and sheet is given:
   *   state       the Mac you look at, as the server says it; null until it is here. For the Main Mac's summary of a Linked
   *               Mac it is the Main Mac's own.
   *   mine        the state of the Mac you sit at: its settings, its update, its link
   *   mac, me     the Mac you look at and the one you sit at: {ref, name, this, role, kind, state, needs, …} (link.macs)
   *   macs        what the picker offers, in order; [] while not linked. `linked`: there is a picker
   *   main        the Main Mac's name, or null
   *   away        you look at another Mac
   *   device      … which is a Linked Mac seen from the Main Mac: its entry, for the summary; else null
   *   own         a Linked Mac looking at itself: its lists show the Main Mac's accounts too
   *   connection  'ok', 'offline' (the app doesn't answer), 'signin' (signed out) or 'closed' (you quit it from here)
   *   linkDown    a Linked Mac that can't ask its Main Mac for anything
   *   gap         … and you look at that Main Mac, because the two run versions that can't talk: one sentence is the page
   *   behind      in such a gap, the Mac that must update (an entry of macs); else null
   *   old         what you see is not live: the card is drained
   *   readOnly    another AccountDeck holds the sign-ins
   *   off         old or readOnly: every button that changes something on that Mac is off
   *   running     the job that runs on the Mac you look at, or null: nothing switches there meanwhile (AD.model.running)
   *   loading     the first readings aren't in: placeholders where the numbers will stand
   *   refreshing  a check of the usage is running
   *   heard       when what you see was last heard, in Unix seconds, or null
   *   apps, app   the apps with an account, in their order, and the one that is open; null when there is none
   *   display     'left' or 'used': what the numbers say
   *   needs       {count, items} of Needs you; the page puts its own item first when it has lost the app. count null: not known
   *   now         the page's clock, in ms
   *   until(at)   the seconds to a point in time (Unix seconds); the page is drawn again in time to count it down
   *   action(name, body, options), read(path, query, options)   ask the Mac this was drawn for (AD.api) */
  function build() {
    const link = linkOf(mine);
    const macs = offered();
    const here = link.this_mac || {};
    const me = macs.find((mac) => mac.this)
      || { ref: here.ref || null, name: here.name || AD.copy.picker.thisMac, this: true, role: link.role || 'standalone', kind: here.kind || 'desktop', state: 'ok', needs: 0 };
    const mac = macs.find((item) => item.ref === shown) || me;
    const remote = !mac.this && link.role === 'linked';
    const device = !mac.this && link.role === 'main' ? mac : null;
    const state = remote ? theirs.get(mac.ref) || null : mine;
    const lost = connection !== 'ok';
    const linkDown = link.role === 'linked' && !link.remote_actions;
    const gap = remote && (link.connection || {}).state === 'update_needed';
    const old = lost || (remote && linkDown);
    const now = clockNow();
    const heard = lost ? AD.api.heard && (AD.api.heard + clockOffset) / 1000 : old ? (link.connection || {}).heard_at : device ? device.heard_at : now / 1000;
    const apps = state && !device ? appsOf(state) : [];
    const target = remote ? mac.ref : null;
    return {
      state, mine, mac, me, macs, device, old, linkDown, gap, connection, apps, now, behind: behindOf(macs),
      main: link.role === 'main' ? me.name : (link.main || {}).name || null,
      linked: macs.length > 0,
      away: !mac.this,
      own: link.role === 'linked' && mac.this,
      readOnly: !!(state && state.read_only),
      off: old || !!(state && state.read_only),
      running: AD.model.running(state),
      loading: !state || !state.ready,
      refreshing: !!refresh || (!!state && (state.accounts || []).some((account) => account.refreshing)),
      heard: heard || null,
      app: apps.includes(picks[target || '']) ? picks[target || ''] : apps[0] || null,
      display: mine && mine.settings && mine.settings.usage_display === 'left' ? 'left' : 'used',
      needs: needsOf(state, device),
      until: (at) => {
        const left = at - now / 1000;
        if (left > 0) soonest = Math.min(soonest, left);
        return left;
      },
      action: (name, body, options) => AD.api.action(name, body, { mac: target, ...options }),
      read: (path, query, options) => AD.api.get(path, query, { mac: target, ...options }),
    };
  }

  /** Open an app's card and list ('claude_cli', 'codex', 'claude', 'antigravity'); remembered for each Mac. */
  function pick(app) {
    if (!context || !context.apps.includes(app)) return false;
    picks = { ...picks, [context.away ? context.mac.ref : '']: app };
    keep('ad2.apps', picks);
    draw();
    const card = document.getElementById('open-app');
    if (card) card.focus();
    return true;
  }

  // ---- Who draws what -------------------------------------------------------------------------------

  const views = {};                            // region → what was registered for it, in order
  const watchers = [];

  /** Draw a part of the page. region: 'needs', 'deck', 'list' (the three places of the page), 'page' (all of it, in place
   * of those three), 'picker', 'line' (the words under the Mac's name) or 'title' (the window's).
   * `draw(ctx)` answers new nodes every time (for 'line' {text, tone, icon}, for 'title' a text), or null for nothing. It
   * is called after every change and at every tick of the clock, never without a state (only the picker and the title are
   * drawn while the Mac you look at hasn't answered yet). `when(ctx)` limits it to some views: the last one registered
   * whose `when` holds draws, else the last one without `when`. */
  function view(region, { name = region, when = null, draw: drawIt }) {
    views[region] = [...(views[region] || []), { name, when, draw: drawIt }];
    later();
  }

  /** What the part's view answers now; undefined when it failed. */
  function part(region, ctx) {
    const all = views[region] || [];
    const last = (test) => all.filter(test).pop();
    const chosen = last((item) => item.when && step(`asking ${item.name}`, () => item.when(ctx))) || last((item) => !item.when);
    return chosen ? step(`drawing ${chosen.name}`, () => chosen.draw(ctx) || null) : null;
  }

  /** Be told after every drawing: for what isn't on the page (the tab's icon, notifications). `tell(ctx)`; ctx.state is a
   * new object only when a new state came, and null until there is one. */
  function watch(name, tell) {
    watchers.push({ name, tell });
    later();
  }

  const commands = new Map();

  /** What a button, a menu or a key can start, by name, so that modules need not know each other: `run(...args)`;
   * `off(ctx)` answers true, or a hint, while it can't be used. The toolbar, the ⋯ menu and the keys use: refresh,
   * settings, add, update, activity, explain, diagnostics, import, shortcuts, quit, demo-clock. */
  function command(name, { run: start, off = () => false }) {
    commands.set(name, { start, off });
    later();
  }

  const ALWAYS = new Set(['refresh', 'shortcuts']);      // also while the app doesn't answer

  /** Why a command can't be used now: false when it can, else true or a hint. */
  function off(name) {
    const entry = commands.get(name);
    if (!entry || !context) return true;
    if (!ALWAYS.has(name) && (connection !== 'ok' || !mine)) return true;
    return entry.off(context) || false;
  }

  /** Start a command; answers false when it is off or nobody has built it yet, else what it answers. */
  function run(name, ...args) {
    return off(name) ? false : commands.get(name).start(...args);
  }

  // ---- Drawing --------------------------------------------------------------------------------------

  let drawing = false;
  let due = null;
  let soonest = Infinity;                      // seconds to the next thing on the page that ends

  /** Draw everything again, now. After a new state the loop does it by itself; call it when something else changed, such
   * as which row is open. */
  function draw() {
    if (drawing) {
      later();
      return;
    }
    window.clearTimeout(due);
    due = null;
    drawing = true;
    soonest = Infinity;
    try {
      context = build();
      AD.api.hurry('the page', !!refresh || busy(mine) || busy(context.state));
      step('drawing the frame', () => AD.frame.draw(context));
      step('drawing the sheet', () => AD.sheet.redraw());
      AD.menu.settle();
      for (const { name, tell } of watchers) step(name, () => tell(context));
    } finally {
      drawing = false;
      tickLater();
    }
  }

  function later() {
    if (context && !due) due = window.setTimeout(draw, 0);
  }

  // ---- The clock ------------------------------------------------------------------------------------

  let tick = null;
  // A demo runs on its own clock, and the page follows it. Its `now` lags by up to one read, so the largest offset seen is
  // the best one. The real app shares this Mac's clock.
  let clockOffset = 0;
  let clockMode = null;
  let demoShift = 0;

  function observeClock(state) {
    const offset = state.mode === 'demo' && state.now ? state.now * 1000 - Date.now() : 0;
    clockOffset = state.mode === clockMode ? Math.max(clockOffset, offset) : offset;
    clockMode = state.mode;
  }

  function clockNow() {
    return Date.now() + clockOffset;
  }

  function tickLater() {
    window.clearTimeout(tick);
    const toMinute = 60000 - (clockNow() % 60000) + 25;
    tick = window.setTimeout(draw, document.hidden || soonest >= 3600 ? toMinute : soonest < 300 ? 1000 : Math.min(30000, toMinute));
  }

  /** The demo's clock, `ms` ahead: its usage and auto-switch follow. */
  async function setDemoShift(ms) {
    if (!mine || mine.mode !== 'demo') return;
    demoShift = ms;
    const reply = await AD.api.action('demo-clock', { seconds: ms / 1000 });
    if (reply && reply.now) clockOffset = reply.now * 1000 - Date.now();
    draw();
  }

  // ---- Refresh and quit -----------------------------------------------------------------------------

  let refresh = null;                          // {asked, checked} while a refresh you asked for runs

  const lastCheck = (state) => Math.max(0, ...((state && state.accounts) || []).map((account) => account.checked || 0));

  command('refresh', {
    run: () => {
      if (connection !== 'ok') return AD.api.poll();
      if (refresh || !context.state) return null;
      refresh = { asked: clockNow(), checked: lastCheck(context.state) };
      draw();
      return context.action('refresh', {}).catch((error) => {
        refresh = null;
        throw error;
      });
    },
  });

  // Over once a reading is newer than the click.
  watch('watching the refresh', (ctx) => {
    if (!refresh || !ctx.state) return;
    const running = (ctx.state.accounts || []).some((account) => account.refreshing);
    const fresh = !running && lastCheck(ctx.state) > refresh.checked;
    if (!fresh && clockNow() - refresh.asked < REFRESH_LIMIT_MS) return;
    refresh = null;
    if (fresh) AD.dom.announce(AD.t(AD.copy.toolbar.updated, { age: 'just now' }));
    later();
  });

  /** Quit AccountDeck on this Mac. Ask first: this does it. */
  async function quit() {
    await AD.api.post('/api/stop', {});
    AD.api.stop();
    connection = 'closed';
    draw();
  }

  // ---- Start ----------------------------------------------------------------------------------------

  // The sign-in token must not stay in the address bar or the history.
  function takeToken() {
    const token = /^#token=([^&]*)/.exec(window.location.hash);
    if (!token) return null;
    window.history.replaceState(null, '', window.location.pathname + window.location.search);
    return token[1];
  }

  async function boot() {
    AD.api.onConnection((status) => {
      connection = status;
      if (status !== 'ok' || context) step('drawing', draw);
    });
    for (const changed of ['ad:settled', 'ad:hide-emails', 'ad:theme']) document.addEventListener(changed, () => { if (context) draw(); });
    document.addEventListener('visibilitychange', () => { if (context) draw(); });
    patience = window.setTimeout(arrive, PATIENCE_MS);
    const token = takeToken();
    if (token) await AD.api.post('/api/session', { token }).catch(() => {});      // without a session the first read says so
    AD.api.follow(null, onMine);
  }

  document.addEventListener('DOMContentLoaded', boot);

  AD.app = {
    APPS, SIGNS, view, part, watch, command, run, off, draw, look, pick, quit, clockNow, setDemoShift,
    demoShift: () => demoShift,
    /** What the page was last drawn from (the argument every view gets); null before the first drawing. */
    get context() { return context; },
    /** The state of the Mac you look at; null until it is here. */
    get state() { return context && context.state; },
  };
})();
