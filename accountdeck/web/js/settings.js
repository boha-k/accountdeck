/* AccountDeck 2 — Settings: a window with a list of panes, and in each pane rows: what it is, a line about it, its control.
 * It is about the Mac you sit at, whatever the picker shows. With Macs linked a pane has two groups: this Mac's own
 * settings (config.LOCAL_SETTINGS), and those every linked Mac shares. The app passes the shared ones on to the Main Mac
 * (SPEC §3.2), so they are off while that can't be reached. Appearance, Hide email addresses and the browser's
 * notifications are kept in this browser.
 * A refused change is said at the top of the pane, and its control goes back to what the state says. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail: mask } = AD.dom;
  const { row, group, toggle, segments, popup, more, aloud } = AD.parts;
  const t = (...args) => AD.t(...args);

  const TERMINALS = 'claude_cli';
  const IN_TAB = !navigator.userAgent.includes('AccountDeck2App');         // how platform/dashboard_window.py names its window

  const S = () => AD.copy.settings;
  const set = (patch) => AD.api.settings(patch);

  // ---- Rows and groups --------------------------------------------------------------------------------

  /** One of the app's settings that is on or off. */
  function onOff(ctx, key, label, hint, { shared } = {}) {
    return row(label, hint, toggle(label, ctx.mine.settings[key], (on) => set({ [key]: on }), { disabled: shared && ctx.linkDown }));
  }

  const ours = (ctx) => (ctx.linked ? t(S().onThisMac, { me: ctx.me.name }) : null);

  /** What every linked Mac shares; on one Mac alone a group without a title. */
  function shared(ctx, rows) {
    return group(ctx.linked ? t(S().onMain, { main: ctx.main }) : null, rows, { key: 'shared', note: ctx.linkDown ? t(S().mainAway, { main: ctx.main }) : null });
  }

  function scoped(ctx, own, all, { note, rest } = {}) {
    if (!ctx.linked) return group(null, [own, all], { rest });
    return [group(ours(ctx), own, { key: 'own', note, rest }), shared(ctx, all)];
  }

  // ---- General ----------------------------------------------------------------------------------------

  function general(ctx) {
    const { features } = ctx.mine.platform;
    return scoped(ctx, [
      row(S().appearance, null, segments(S().appearance, 'appearance', [['system', S().auto], ['light', S().light], ['dark', S().dark]], AD.theme.get(), AD.theme.set)),
      row(S().numbers, null, segments(S().numbers, 'numbers', [['left', S().left], ['used', S().used]], ctx.display, (display) => set({ usage_display: display }))),
      row(S().hideEmails, S().hideEmailsHint, toggle(S().hideEmails, AD.dom.hideEmails(), AD.dom.setHideEmails)),
      features.menu_bar ? onOff(ctx, 'tray', S().menuBar, S().menuBarHint) : null,
      features.menu_bar && ctx.mine.settings.tray ? row(S().menuBarSource, S().menuBarSourceHint,
        segments(S().menuBarSource, 'ring', [['auto', S().auto], ['claude_cli', AD.copy.app.claude_cli], ['codex', AD.copy.app.codex]],
          ctx.mine.settings.menu_bar_source || 'auto', (source) => set({ menu_bar_source: source }))) : null,
      features.start_on_login ? onOff(ctx, 'start_on_login', S().login, S().loginHint) : null,
    ], onOff(ctx, 'confirm_when_idle', S().confirmIdle, S().confirmIdleHint, { shared: true }));
  }

  // ---- Auto-Switch ------------------------------------------------------------------------------------

  let theirs = null;                           // {ref, state, stop}: the Main Mac's state, followed while it is needed here

  /** The state of the Mac whose accounts auto-switch goes through: on a Linked Mac the Main Mac's, because only that one
   * has them all. Null until it is here. */
  function deck(ctx) {
    const main = ctx.me.role === 'linked' ? ctx.macs.find((mac) => mac.role === 'main') : null;
    if (!main) return ctx.mine;
    if (ctx.mac.ref === main.ref) return ctx.state;
    if (!theirs) {
      const one = theirs = { ref: main.ref, state: null, stop: null };
      one.stop = AD.api.follow(main.ref, (state) => {
        // An app that doesn't know `mac` yet answers about itself.
        if (((state.link || {}).view || {}).ref !== one.ref) return;
        one.state = state;
        AD.sheet.redraw();
      }, () => {});
    }
    return theirs.state;
  }

  function leaveDeck() {
    if (theirs) theirs.stop();
    theirs = null;
  }

  let autoApp = null;

  function autoswitch(ctx) {
    const selected = autoApp || (!AD.model.accounts(TERMINALS, ctx.mine).length && AD.model.accounts('codex', ctx.mine).length ? 'codex' : TERMINALS);
    const pick = (id) => {
      leave();
      autoApp = id;
      AD.sheet.say(null);
      AD.sheet.redraw();
    };
    return [
      el('div', null, segments(S().autoApp, 'auto-app', [[TERMINALS, AD.copy.app.claude_cli], ['codex', AD.copy.app.codex]], selected, pick)),
      selected === 'codex' ? codexSettings(ctx) : terminalSettings(ctx),
    ];
  }

  function codexSettings(ctx) {
    if (ctx.me.role === 'linked') return el('p', 'form__note', S().codexLinked);
    const prefs = ctx.mine.settings;
    const auto = ctx.mine.providers.codex.autoswitch || {};
    const accounts = AD.model.accounts('codex', ctx.mine).filter((one) => one.saved && !one.remote);
    const options = ORDERS.map((id, i) => [id, S().orders[i]]);
    const ids = accounts.map((one) => one.id);
    const initial = [...new Set([...(auto.ready || []).filter((id) => ids.includes(id)), ...ids])];
    const choose = (next) => set({ codex_order: next,
      ...(next === 'manual' && !prefs.codex_manual_order.length ? { codex_manual_order: initial } : null) });
    const status = (one) => (auto.skipped || {})[one.id] || (one.active ? S().codexCurrent
      : one.id === auto.next_up ? S().codexNext : S().codexReady);
    const ownOrder = prefs.codex_order === 'manual';
    const choices = ownOrder ? list(ctx, ctx.mine, accounts.map((one) => ({ id: one.id, skip: status(one) })), 'codex')
      : accounts.map((one) => row(one.label, status(one), includeCodex(one, prefs), { key: one.id }));
    return [
      group(ours(ctx), [
        onOff(ctx, 'codex_autoswitch', S().codexOn, S().codexHint),
        switchPoint(ctx, ctx.mine, 'codex_threshold'),
        row(S().codexOrder, null, popup(S().codexOrder, options, prefs.codex_order, choose)),
      ], { key: 'codex-settings', note: auto.enabled && auto.hold ? auto.hold : null }),
      group(S().codexPool, accounts.length ? choices : row(AD.copy.overview.codexAlone, null, null),
        { key: 'codex-accounts', note: S().codexPoolHint }),
    ];
  }

  function includeCodex(one, prefs) {
    const label = t(S().codexInclude, { label: mask(one.label) });
    return toggle(label, !prefs.codex_excluded.includes(one.id), (on) => AD.accounts.includeCodex(one.id, on));
  }

  function terminalSettings(ctx) {
    const prefs = ctx.mine.settings;
    const state = deck(ctx);
    const app = (state && state.providers[TERMINALS]) || {};
    const resets = app.auto_reset || {};
    const missing = prefs.auto_reset && !(prefs.cli_autoswitch && prefs.claude_resets);
    return [
      shared(ctx, [
        row(S().autoOn, [S().autoOnHint, app.watch && !app.watch.running ? el('div', 'tone-warn', S().watchOff) : null],
          toggle(S().autoOn, prefs.cli_autoswitch, (on) => set({ cli_autoswitch: on }), { disabled: ctx.linkDown })),
        switchPoint(ctx, state),
        onOff(ctx, 'cli_early_switch', S().early, S().earlyHint, { shared: true }),
        // The server's words when it has stopped by itself; else what it does, and what it needs.
        onOff(ctx, 'auto_reset', S().autoReset, resets.stopped || [S().autoResetHint,
          prefs.cli_threshold > 97 ? t(S().autoResetPoint, { value: inWords(prefs.cli_threshold, ctx) }) : null,
          missing ? S().autoResetNeeds : null].filter(Boolean).join(' '), { shared: true }),
      ]),
      order(ctx, state, app),
    ];
  }

  // The point where terminals move on is stored as what is used, 50 to 99%, and shown as Show usage as says: 5% left is
  // 95% used. Clicks on its arrows are sent together, once they stop.
  const STEPS_MS = 450;
  const points = {};                          // the values chosen but not sent yet, by app
  const timers = {};

  const other = (number, ctx) => (ctx.display === 'used' ? number : 100 - number);       // used ↔ what stands here, both ways
  const inWords = (used, ctx) => t(ctx.display === 'used' ? S().thresholdUsedValue : S().thresholdValue, { at: other(used, ctx) });

  function switchPoint(ctx, state, key = 'cli_threshold') {
    const codex = key === 'codex_threshold';
    const label = codex ? S().codexPoint : ctx.display === 'used' ? S().thresholdUsed : S().threshold;
    const used = points[key] ?? ctx.mine.settings[key];
    const disabled = !codex && ctx.linkDown;
    const five = !codex && state && AD.model.accounts(TERMINALS, state).some((account) => {
      const [session] = AD.model.limits(account, ctx).columns;
      return !/^(none|unknown)$/.test(session.state);
    });
    const choose = (number) => { points[key] = Math.max(50, Math.min(99, other(number, ctx))); };
    const step = (by) => {
      choose(other(points[key] ?? used, ctx) + by);
      window.clearTimeout(timers[key]);
      timers[key] = window.setTimeout(() => AD.dom.busy(document.getElementById('switch-point'), sendPoint(key)), STEPS_MS);
      AD.sheet.redraw();
    };
    const type = (event) => {
      const number = /\d+/.exec(event.target.value);
      if (number) choose(Number(number[0]));
      event.target.value = inWords(points[key] ?? used, ctx);
      return sendPoint(key);
    };
    const keys = (event) => {
      const by = { ArrowUp: 1, ArrowDown: -1 }[event.key];
      if (!by && event.key !== 'Enter') return null;
      event.preventDefault();
      return by ? step(by) : type(event);
    };
    return row(label, codex ? S().codexPointHint : five ? S().thresholdHint : S().thresholdHintWeekly, el('div', 'stepper',
      el('input', { class: 'stepper__value', id: 'switch-point', value: inWords(used, ctx), disabled, 'aria-label': label, autocomplete: 'off', inputmode: 'numeric', on: { change: type, keydown: keys } }),
      el('div', 'stepper__buttons',
        button('', () => step(-1), { kind: 'icon', icon: 'chevron-down', label: S().less, disabled }),
        button('', () => step(1), { kind: 'icon', icon: 'chevron-up', label: S().more, disabled }))), { key });
  }

  function sendPoint(key) {
    window.clearTimeout(timers[key]);
    const chosen = points[key];
    delete points[key];
    if (chosen === undefined || chosen === AD.app.context.mine.settings[key]) {
      return Promise.resolve();
    }
    return set({ [key]: chosen });
  }

  const ORDERS = ['most_room', 'soonest_reset', 'manual'];

  function order(ctx, state, app) {
    const { cli_order: mode, cli_manual_order: saved } = ctx.mine.settings;
    const previews = (app.autoswitch || {}).previews || {};
    const automatic = (previews.soonest_reset || []).map((item) => item.id);
    // My Own Order starts as the order it was in.
    const choose = (next) => set({ cli_order: next, ...(next === 'manual' && !saved.length ? { cli_manual_order: automatic } : null) });
    return group(S().orderTitle, [
      row(S().order, null, popup(S().order, ORDERS.map((id, i) => [id, S().orders[i]]), mode, choose, { disabled: ctx.linkDown })),
      state ? list(ctx, state, previews[mode] || previews.soonest_reset || []) : null,
    ], {
      key: 'order',
      after: mode === 'manual' && automatic.length ? button(S().orderReset, () => set({ cli_manual_order: automatic }), { disabled: ctx.linkDown }) : null,
    });
  }

  /** The order as it is now, and what puts each account there or keeps auto-switch from it. My Own Order is changed here:
   * its rows are dragged, or moved with their arrows. */
  function list(ctx, state, items, provider = TERMINALS) {
    if (!items.length) return row(S().orderEmpty, null, null);
    const codex = provider === 'codex';
    const orderKey = codex ? 'codex_order' : 'cli_order';
    const idsKey = codex ? 'codex_manual_order' : 'cli_manual_order';
    const { [orderKey]: mode, [idsKey]: saved } = ctx.mine.settings;
    const own = mode === 'manual' && (codex || !ctx.linkDown);
    const accounts = new Map(AD.model.accounts(provider, state).map((account) => [account.id, account]));
    const byId = new Map(items.map((item) => [item.id, item]));
    const known = (ids) => [...ids.filter((id) => byId.has(id)), ...items.map((item) => item.id).filter((id) => !ids.includes(id))];
    const ids = known(held ? held.ids : mode === 'manual' ? saved : []);
    const labelOf = (id) => mask((accounts.get(id) || byId.get(id)).label);
    const keep = async (next, id) => {
      await set({ [idsKey]: next, [orderKey]: 'manual' });
      aloud(t(S().orderMoved, { label: labelOf(id), n: next.indexOf(id) + 1 }));
    };
    return el('ol', { class: ['order', own && 'order--own'], role: 'list', dataset: { held: held ? '' : null }, on: own ? grips(ids, keep) : {} }, ids.map((id, i) => {
      const label = labelOf(id);
      const to = (by, sign, words) => button('', () => (ids[i + by] ? keep(moved(ids, i, i + by), id) : null),
        { kind: 'icon', icon: sign, label: t(words, { label }), attrs: { 'aria-disabled': ids[i + by] ? null : 'true' } });
      return el('li', { class: 'order__row', key: id, dataset: { held: held && held.id === id ? '' : null } },
        el('span', 'order__rank', i + 1), el('span', 'name', label),
        el('div', 'stepper', el('span', 'order__why num', reason(byId.get(id), accounts.get(id), mode, ctx)),
          own ? el('div', 'stepper__buttons', to(-1, 'chevron-up', S().moveUp), to(1, 'chevron-down', S().moveDown)) : null,
          codex ? includeCodex(accounts.get(id), ctx.mine.settings) : null));
    }));
  }

  function moved(ids, from, to) {
    const next = [...ids];
    next.splice(to, 0, ...next.splice(from, 1));
    return next;
  }

  function reason(item, account, mode, ctx) {
    if (account && account.active) return S().orderInUse;
    if (account && AD.model.signedOut(account, ctx)) return AD.copy.row.signedOut;
    if (item.skip) return mask(item.skip[0].toUpperCase() + item.skip.slice(1));
    if (mode === 'soonest_reset' && item.weekly_reset) return t(S().orderResets, { when: AD.clock(item.weekly_reset) });
    const { binding } = account ? AD.model.limits(account, ctx) : {};
    return binding ? inWords(100 - binding.left, ctx) : AD.copy.row.noReading;
  }

  let held = null;                             // {id, start, ids}: the row being dragged, the order before, and the one it makes

  // The list keeps the pointer, not the row: a row that changes its place would lose it.
  function grips(ids, keep) {
    const drop = (event) => {
      if (!held) return null;
      const { id, start, ids: next } = held;
      held = null;
      if (event.type === 'pointercancel' || String(next) === String(start)) {
        AD.sheet.redraw();
        return null;
      }
      return keep(next, id);
    };
    return {
      pointerdown: (event) => {
        const grabbed = event.button === 0 && !event.target.closest('button, input') && event.target.closest('.order__row');
        if (!grabbed || event.currentTarget.hasAttribute('aria-busy')) return;        // the last move is still on its way
        event.currentTarget.setPointerCapture(event.pointerId);
        held = { id: grabbed.dataset.key, start: ids, ids };
        AD.sheet.redraw();
      },
      pointermove: (event) => {
        if (!held) return;
        const rows = Array.from(event.currentTarget.children);
        const below = rows.findIndex((node) => event.clientY < node.getBoundingClientRect().bottom);
        const from = held.ids.indexOf(held.id);
        const to = below < 0 ? rows.length - 1 : below;
        if (to === from) return;
        held.ids = moved(held.ids, from, to);
        AD.sheet.redraw();
        event.currentTarget.children[to].scrollIntoView({ block: 'nearest' });
      },
      pointerup: drop,
      pointercancel: drop,
    };
  }

  // ---- Notifications ----------------------------------------------------------------------------------

  let quiet = [22, 8];                         // the quiet hours as they were last, for when they are turned on again

  function notifications(ctx) {
    const { quiet_hours: hours } = ctx.mine.settings;
    if (hours) quiet = hours;
    const all = Array.from({ length: 24 }, (_, hour) => [hour, AD.hour(hour)]);
    const time = (label, i) => popup(label, all, quiet[i], (hour) => set({ quiet_hours: i ? [quiet[0], hour] : [hour, quiet[1]] }), { taken: quiet[1 - i] });
    return scoped(ctx, [
      macNotes(ctx),
      IN_TAB ? browserNotes() : null,
      row(S().quiet, S().quietHint, el('div', 'stepper', hours ? [time(S().quietFrom, 0), '–', time(S().quietTo, 1)] : null,
        toggle(S().quiet, !!hours, (on) => set({ quiet_hours: on ? quiet : null })))),
    ], onOff(ctx, 'alerts_enabled', S().alerts, S().alertsHint, { shared: true }),
    // E4: a Linked Mac always shows its own critical alerts (SPEC §0A A14 point 9).
    { note: ctx.me.role === 'linked' ? `${S().notesWhere} ${t(S().notesHere, { me: ctx.me.name })}` : S().notesWhere });
  }

  // macOS decides whether they may be shown, and the menu bar item is what sends them.
  function macNotes(ctx) {
    const { settings, platform: { notifications: { state, settings_url: page } } } = ctx.mine;
    const line = (words, hint, control) => row(S().macNotes, hint, el('div', 'stepper', el('span', 'tone-muted', words), control));
    if (!settings.notifications) return line(S().macNotesOff, null, button(S().turnOn, () => set({ notifications: true })));
    if (/^(authorized|provisional)$/.test(state)) return line(S().macNotesOn, null, button(S().test, test));
    if (/^(pending|not_determined)$/.test(state)) return line(S().macNotesAsking, S().macNotesAsk);
    if (state === 'denied') return line(S().macNotesOff, S().macNotesDenied, button(S().openSettings, () => window.location.assign(page)));
    return line(S().macNotesOff, state === 'rejected' ? S().macNotesRejected : settings.tray ? S().macNotesNone : S().macNotesNoItem);
  }

  async function test() {
    await AD.app.context.action('test-notification', {}, { here: true });
    AD.toast(S().testSent, 'good');
  }

  function browserNotes() {
    const { enabled, permission } = AD.alerts.preferences();
    const off = { denied: S().browserBlocked, unsupported: S().browserNone }[permission];
    const on = enabled && permission === 'granted';
    return row(S().browser, off || (permission === 'default' ? S().browserAsk : S().browserHint),
      toggle(S().browser, on, (wanted) => (wanted ? AD.alerts.requestPermission() : Promise.resolve(AD.alerts.setPreferences({ enabled: false }))), { disabled: !!off }));
  }

  // ---- Advanced and About -----------------------------------------------------------------------------

  const LEVELS = ['warning', 'info', 'debug'];

  function advanced(ctx) {
    const { settings, providers: { antigravity: agy } } = ctx.mine;
    const cannot = AD.app.off('import');
    return scoped(ctx, [
      agy && (agy.installed || agy.accounts.length) ? onOff(ctx, 'agy_usage_on_open', S().agyOnOpen, S().agyOnOpenHint) : null,
      row(S().diagnostics, S().diagnosticsHint, button(S().show, () => AD.app.run('diagnostics'), { label: `${S().diagnostics}: ${S().show}` })),
    ], [
      onOff(ctx, 'refresh_paused', S().pause, S().pauseHint, { shared: true }),
      onOff(ctx, 'claude_resets', S().readResets, S().readResetsHint, { shared: true }),
      row(S().importPC, typeof cannot === 'string' ? cannot : S().importPCHint, button(S().choose, () => AD.app.run('import'), { disabled: !!cannot, label: `${S().importPC}: ${S().choose}` })),
    ], {
      rest: more(S().more, group(null, [
        onOff(ctx, 'cookie_route', S().webUsage, S().webUsageHint),
        row(S().logDetail, S().logDetailHint, popup(S().logDetail, LEVELS.map((id, i) => [id, S().logLevels[i]]), settings.log_level, (level) => set({ log_level: level }))),
      ])),
    });
  }

  function about(ctx) {
    const { version, build } = ctx.mine;
    const { text, hint, busy, off } = AD.update.status(ctx);
    const offer = AD.update.offered(ctx);
    return [
      el('div', 'about-app', AD.dom.mark(), el('div', null, el('div', 'about-app__name', AD.copy.app.name), el('div', 'tone-muted num selectable', t(S().version, { version })),
        build ? el('div', 'tone-muted num selectable', t(build.dirty ? S().buildChanged : S().build, { commit: build.commit, date: AD.date(build.installed_at) })) : null)),
      group(ours(ctx), [
        row(text, hint, el('div', 'stepper', offer ? button(t(AD.copy.toolbar.update, { version: offer.latest }), () => AD.app.run('update'), { kind: 'tint', key: 'update' }) : null,
          button(S().checkNow, AD.update.check, { busy, disabled: off })), { key: 'update' }),
        onOff(ctx, 'update_check', S().checkAuto, S().checkAutoHint),
      ], { note: S().signOut }),
      el('div', null, button(S().quit, () => AD.app.run('quit'))),
    ];
  }

  // ---- The window -------------------------------------------------------------------------------------

  const PANES = { general, autoswitch, notifications, macs: (ctx) => AD.macs.pane(ctx), advanced, about };
  const SIGNS = { general: 'gear', autoswitch: 'swap', notifications: 'bell', macs: 'laptop', advanced: 'sliders', about: 'info' };
  const panes = () => Object.keys(PANES).filter((id) => id !== 'macs' || (AD.macs && AD.macs.pane));

  let pane = 'general';                        // the one opened last

  function tab(id) {
    return el('button', {
      type: 'button', role: 'tab', class: 'settings__tab', key: id, 'aria-selected': String(id === pane), tabindex: id === pane ? '0' : '-1',
      'data-focus': id === pane, on: { click: () => turn(id), keydown: onKey },
    }, icon(SIGNS[id]), S().tabs[id]);
  }

  function onKey(event) {
    const all = panes();
    const at = all.indexOf(pane);
    const next = { ArrowDown: (at + 1) % all.length, ArrowUp: (at - 1 + all.length) % all.length, Home: 0, End: all.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    turn(all[next]);
    document.querySelector('.settings__tab[aria-selected="true"]').focus();
  }

  function turn(id) {
    if (id === pane) return;
    leave();
    pane = id;
    AD.sheet.say(null);
    AD.sheet.redraw();
  }

  // What a pane has under way when it is left: a switch point not sent yet, a row held, the Main Mac's state.
  function leave() {
    for (const key of Object.keys(points)) AD.dom.busy(null, sendPoint(key));
    held = null;
    leaveDeck();
  }

  /** Open Settings, at one of its panes, or at the one it was left at. */
  function open(id = pane) {
    if (id === 'codex' || id === 'autoswitch') {
      autoApp = id === 'codex' ? 'codex' : TERMINALS;
      id = 'autoswitch';
    }
    pane = panes().includes(id) ? id : 'general';
    AD.sheet.open((ctx, said) => ({
      view: 'settings', here: true, className: 'settings', label: S().title, onClose: leave,
      bare: [
        el('nav', 'settings__nav',
          el('div', 'settings__nav-title', S().title, ctx.linked ? el('span', 'settings__nav-mac', ctx.me.name) : null),
          el('div', { class: 'settings__tabs', role: 'tablist', 'aria-orientation': 'vertical', 'aria-label': S().title }, panes().map(tab))),
        el('section', { class: 'settings__pane', key: pane, role: 'tabpanel', 'aria-label': S().tabs[pane] },
          el('div', 'settings__head', el('h2', 'settings__title', S().tabs[pane]), button('', () => AD.sheet.close(), { kind: 'icon', icon: 'x', label: AD.copy.sheet.close })),
          el('div', { class: 'settings__body', tabindex: '-1' }, el('div', 'form', said(), PANES[pane](ctx)))),
      ],
    }));
  }

  AD.app.command('settings', { run: open });
})();
