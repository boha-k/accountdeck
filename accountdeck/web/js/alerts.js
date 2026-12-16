/* AccountDeck 2 — what you notice without looking at the page: the tab's title and icon, the browser's notifications, the
 * server's passing notices, and what VoiceOver hears about resets and refills.
 * The tab and the notifications are about the Mac you sit at, whichever one you look at. AccountDeck's own window has no
 * tab, and there the menu bar app shows the notifications. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { maskEmail } = AD.dom;
  const { t } = AD;

  const TERMINALS = 'claude_cli';
  const IN_TAB = !navigator.userAgent.includes('AccountDeck2App');       // how platform/dashboard_window.py names its window

  // ---- What the terminals have ahead ---------------------------------------------------------------------------

  const SOON = 15 * 60;
  const TOUCHED = 5;                           // the refill of a limit used less than this is no news
  const HOUR = 3600;

  /** The limits of these accounts that reset within 15 minutes and give something back, the next one first. None of an
   * account that is locked or on hold: no reset brings it back. */
  function resetsSoon(accounts, ctx) {
    const rows = accounts.flatMap((account) => {
      const { columns, others, binding } = AD.model.limits(account, ctx);
      if (!binding || binding.state === 'locked' || account.health === 'on_hold') return [];
      const out = binding.left <= AD.model.OUT;
      return [...columns, ...others]
        .filter((limit) => /^(live|out)$/.test(limit.state) && limit.reset !== null && (out || limit.left <= 100 - TOUCHED))
        .map((limit) => ({ account, limit, left: ctx.until(limit.reset) }));
    });
    return rows.filter(({ left }) => left > 0 && left <= SOON).sort((a, b) => a.left - b.left);
  }

  // ---- The tab ---------------------------------------------------------------------------------------------------

  // The ring's colours in tokens.css, by tone; a picture in a tab can't read them from there, and follows the system.
  const COLORS = {
    light: { text: '#16181d', plenty: '#1463d2', warn: '#b86a00', bad: '#c4271f', unknown: '#8a90a0' },
    dark: { text: '#f4f5f7', plenty: '#6fb3ff', warn: '#f5a524', bad: '#ff847c', unknown: '#8a90a0' },
  };

  /** The context of the Mac you sit at. */
  const home = (ctx) => ({ ...ctx, state: ctx.mine, loading: !ctx.mine.ready });

  /** The one thing worth a look from another tab: the next reset within 15 minutes, else how many accounts are out, else an
   * incident; null when there is none. */
  function signal(ctx) {
    const T = AD.copy.tab;
    const own = home(ctx);
    const accounts = AD.model.accounts(TERMINALS, own.state);
    const [next] = resetsSoon(accounts, own);
    // A hidden tab is drawn once a minute, so its title never promises seconds.
    if (next) return document.hidden && next.left < 300 ? `${Math.ceil(next.left / 60)}m` : AD.countdown(next.left);
    const out = accounts.filter((account) => { const { binding } = AD.model.limits(account, own); return binding && binding.left <= AD.model.OUT; }).length;
    if (out) return t(T.out, { n: out });
    return Object.values(own.state.providers || {}).some((app) => app && app.status && /^(outage|degraded)$/.test(app.status.level)) ? T.incident : null;
  }

  const title = (ctx) => `${signal(ctx)} · ${AD.copy.app.name}`;

  // A ring in the colour of the limit that binds the account in use, with its number; grey without a reading of the last
  // hour; a dot when a reset is near.
  function picture(ctx) {
    const own = home(ctx);
    const accounts = AD.model.accounts(TERMINALS, own.state);
    const account = accounts.find((one) => one.active) || (own.state.accounts || []).find((one) => one.active) || null;
    const { binding } = account ? AD.model.limits(account, own) : {};
    const old = !account || ctx.connection !== 'ok' || !!account.error || ctx.now / 1000 - (account.last_good_at || 0) > HOUR;
    const tone = !binding || old ? 'unknown' : AD.model.tone(binding.left) || 'plenty';
    const number = binding ? String(AD.model.shown(binding.left, ctx)) : '';
    const rules = (colors) => `.ring{stroke:${colors[tone]}}.number{fill:${colors.text}}.dot{fill:${colors.plenty}}`;
    return '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">'
      + `<style>${rules(COLORS.light)}@media (prefers-color-scheme:dark){${rules(COLORS.dark)}}</style>`
      + '<circle class="ring" cx="16" cy="16" r="13" fill="none" stroke-width="4"/>'
      + (number ? `<text class="number" x="16" y="16" dominant-baseline="central" text-anchor="middle" font-family="-apple-system,system-ui,sans-serif" font-size="${number.length > 2 ? 10 : 13}" font-weight="700">${number}</text>` : '')
      + (resetsSoon(accounts, own).length ? '<circle class="dot" cx="26" cy="6" r="5"/>' : '')
      + '</svg>';
  }

  let shown = null;

  function icon(ctx) {
    if (!ctx.mine) return;
    const svg = picture(ctx);
    if (svg === shown) return;
    shown = svg;
    document.getElementById('favicon').setAttribute('href', `data:image/svg+xml,${encodeURIComponent(svg)}`);
  }

  // ---- The browser's notifications ---------------------------------------------------------------------------------

  // The owner's choice for this browser. Off until it is turned on in Settings; then these kinds, as the Mac's own.
  const KEY = 'ad2.notify';
  const KINDS = Object.freeze({
    reset_confirmed: true, limit_reached: true, credential_expired: true, switch_result: true, service: true, link: true,
    low: false, use_it: false, reset_soon: false, suggest_switch: false,
  });
  const GAP_MS = 20000;                        // between two of them; what comes meanwhile goes into the next
  const EXPIRE = 300;                          // an alert still waiting after this many seconds is old news
  // Others can see a notification: of an address it says only the part before the @.
  const EMAIL = /([\w.%+'-]+)@[\w-]+(?:\.[\w-]+)+/g;

  let choice = stored();
  let listed = null;                           // the alerts in the last state; null until the first, whose alerts are no news
  let waiting = [];
  let last = -Infinity;

  function stored() {
    const known = { enabled: false, kinds: { ...KINDS } };
    try {
      const { enabled, kinds = {} } = JSON.parse(window.localStorage.getItem(KEY)) || {};
      for (const kind of Object.keys(KINDS)) if (typeof kinds[kind] === 'boolean') known.kinds[kind] = kinds[kind];
      known.enabled = enabled === true;
    } catch (err) {
      // Unreadable or blocked storage: the defaults.
    }
    return known;
  }

  const permission = () => ('Notification' in window ? window.Notification.permission : 'unsupported');

  /** {enabled, kinds: {kind: on}, permission: 'default' | 'granted' | 'denied' | 'unsupported'}, for Settings. */
  const preferences = () => ({ enabled: choice.enabled, kinds: { ...choice.kinds }, permission: permission() });

  /** Change them for this browser: {enabled, kinds: {kind: on}}, or a part of it. */
  function setPreferences({ enabled = choice.enabled, kinds = {} }) {
    choice = { enabled, kinds: { ...choice.kinds, ...kinds } };
    try {
      window.localStorage.setItem(KEY, JSON.stringify(choice));
    } catch (err) {
      // Storage can be blocked; the choice then lasts for this page only.
    }
    return preferences();
  }

  /** Ask the browser, and turn them on when it allows them. Call it from the click itself: browsers ignore it otherwise.
   * Answers the permission; the row in Settings says what it means. */
  async function requestPermission() {
    if (permission() === 'default') await window.Notification.requestPermission();
    setPreferences({ enabled: permission() === 'granted' });
    return permission();
  }

  function quiet(hours, now) {
    const [start, end] = hours || [0, 0];
    const hour = new Date(now).getHours();
    return start <= end ? hour >= start && hour < end : hour >= start || hour < end;
  }

  /** With linked Macs one Mac shows an alert: the one in use when it was raised (as notify.py's Router has it). A Linked Mac
   * shows its critical ones always, for no other Mac does; and all its own without fresh word from the Main Mac, for then it
   * can't know which Mac is in use. */
  function shownHere(alert, { link }) {
    const used = ((link || {}).macs || []).find((mac) => mac.in_use);
    return !used || used.this || (link.role === 'linked' && (alert.level === 'critical' || !link.remote_actions));
  }

  // One notification for all that is due. A critical one leads, else the newest; the others are counted.
  function show(alerts) {
    const urgent = (alert) => Number(alert.level === 'critical');
    const [first, ...more] = [...alerts].sort((a, b) => urgent(b) - urgent(a) || b.at - a.at);
    const plain = (text) => String(text || '').replace(EMAIL, '$1');
    const body = more.length ? t(AD.copy.tab.more, { message: first.message, n: more.length }) : first.message;
    const note = new window.Notification(plain(first.title), { body: plain(body), tag: [first.kind, first.account, first.window].join('|'), icon: '/icon.svg' });
    note.onclick = () => {
      window.focus();
      const { away, me } = AD.app.context;
      if (away) AD.app.look(me.ref);
      note.close();
    };
  }

  function notify(ctx) {
    if (!ctx.mine) return;
    const alerts = ctx.mine.alerts || [];
    const { alerts_enabled: wanted, quiet_hours: hours } = ctx.mine.settings || {};
    const now = ctx.now / 1000;
    const news = listed ? alerts.filter((alert) => !listed.has(alert.id) && shownHere(alert, ctx.mine)) : [];
    listed = new Set(alerts.map((alert) => alert.id));
    const worth = (alert) => listed.has(alert.id) && !alert.dismissed && !(alert.snoozed_until > now) && now - alert.at <= EXPIRE
      && choice.kinds[alert.kind] && (alert.level === 'critical' || !quiet(hours, ctx.now));
    const looking = !document.hidden && document.hasFocus();
    waiting = wanted === false || looking || !choice.enabled || permission() !== 'granted' ? [] : [...waiting, ...news].filter(worth);
    if (!waiting.length || ctx.now - last < GAP_MS) return;
    last = ctx.now;
    const due = waiting;
    waiting = [];
    show(due);
  }

  // ---- The server's passing notices ------------------------------------------------------------------------------------

  // What just happened on the Mac you look at and stands nowhere on the page. Those that stay are under Needs you.
  const TONES = { info: 'info', good: 'good', warning: 'warn', critical: 'bad' };
  let passed = null;                           // {mac, ids}: those already there when the page came are no news

  function notices(ctx) {
    if (!ctx.state) return;
    const passing = (ctx.state.notices || []).filter((notice) => !notice.sticky);
    const before = passed && passed.mac === ctx.mac.ref ? passed.ids : null;
    passed = { mac: ctx.mac.ref, ids: new Set(passing.map((notice) => notice.id)) };
    if (before) passing.filter((notice) => !before.has(notice.id)).forEach((notice) => AD.toast(maskEmail(notice.message), TONES[notice.level]));
  }

  // ---- VoiceOver ---------------------------------------------------------------------------------------------------------

  const AGAIN_MS = 60000;                      // the same thing is said at most once a minute
  let heard = null;                            // {mac, stages: limit → soon, resetting, refilled or null}
  const saidAt = new Map();

  // The Claude Code accounts of the Mac you look at: a reset within 15 minutes, one that is happening, and a refill.
  function say(ctx) {
    if (!ctx.state || ctx.device) return;
    const accounts = AD.model.accounts(TERMINALS, ctx.state);
    const soon = new Map(resetsSoon(accounts, ctx).map(({ account, limit, left }) => [`${account.id} ${limit.id}`, left]));
    const stages = new Map();
    for (const account of accounts) {
      const { columns, others } = AD.model.limits(account, ctx);
      for (const limit of [...columns, ...others]) {
        const id = `${account.id} ${limit.id}`;
        const stage = /^(resetting|refilled)$/.test(limit.state) ? limit.state : soon.has(id) ? 'soon' : null;
        stages.set(id, stage);
        const before = heard && heard.mac === ctx.mac.ref ? heard.stages.get(id) : undefined;
        if (!stage || before === undefined || before === stage || ctx.now - (saidAt.get(`${id} ${stage}`) || -Infinity) < AGAIN_MS) continue;
        saidAt.set(`${id} ${stage}`, ctx.now);
        AD.dom.announce(t(AD.copy.heard[stage], { label: AD.accounts.label(account), window: limit.name, countdown: AD.countdown(soon.get(id)) }));
      }
    }
    heard = { mac: ctx.mac.ref, stages };
  }

  if (IN_TAB) {
    AD.app.view('title', { name: 'the tab’s title', when: (ctx) => ctx.connection === 'ok' && !!signal(ctx), draw: title });
    AD.app.watch('the tab’s icon', icon);
    AD.app.watch('the browser’s notifications', notify);
  }
  AD.app.watch('passing notices', notices);
  AD.app.watch('resets and refills, for VoiceOver', say);

  AD.alerts = { preferences, setPreferences, requestPermission };
})();
