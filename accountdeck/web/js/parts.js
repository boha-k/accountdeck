/* AccountDeck 2 — what the sheets and Settings are made of: who a sheet is about, what it does, a warning, a wait, the two
 * accounts of a switch side by side, what is running, and the rows of a form. Plain functions that answer nodes, like the
 * parts of dom.js; and a few questions about accounts that more than one sheet asks. Account names and the server's texts
 * go through the Hide-email mask in here. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, ring, spinner, maskEmail: mask } = AD.dom;

  // ---- In a sheet -----------------------------------------------------------------------------------

  /** Who the sheet is about, when there is no before and after: a name, a line under it, something on the right. */
  function subject(name, meta, right) {
    return el('div', 'subject', el('div', null, el('div', 'subject__name', mask(name)), meta ? el('div', 'subject__meta', mask(meta)) : null), right);
  }

  /** What happens, one line each: [{text, icon, tone: good|warn|bad}]; empty ones are left out. */
  function steps(items) {
    const lines = items.filter(Boolean);
    return lines.length ? el('ul', 'steps', lines.map((item) => el('li', { dataset: { tone: item.tone } }, icon(item.icon), el('span', null, mask(item.text))))) : null;
  }

  /** A box for what must be read first: amber, or red ('bad'). `text` is a text, or nodes. */
  function callout(text, tone, sign = 'warning') {
    return el('div', { class: ['callout', tone && `callout--${tone}`] }, icon(sign), el('div', null, typeof text === 'string' ? mask(text) : text));
  }

  /** Something is under way whose end the sheet waits for. */
  function waiting(text) {
    return el('p', { class: 'status tone-muted', role: 'status' }, spinner(), mask(text));
  }

  /** A line that only explains. */
  function quiet(text) {
    return text ? el('p', 'tone-muted', mask(text)) : null;
  }

  /** More about it, closed until asked for: [[what, text or list of texts]]. */
  function more(title, rows) {
    const told = rows.filter(([, what]) => what && what.length);
    return told.length ? el('details', 'more', el('summary', null, icon('chevron', { small: true }), title),
      el('dl', 'facts', told.map(([name, what]) => [el('dt', null, name), el('dd', null, [].concat(what).map((line) => el('div', null, mask(line))))]))) : null;
  }

  /** What is running: [{key, name, state, busy, action}]; null when nothing is. */
  function sessions(rows) {
    return rows.length ? el('div', 'form__section', el('h3', 'section-label', AD.copy.sheet.sessionsRunning),
      el('ul', { class: 'sessions', role: 'list' }, rows.map((row) => el('li', { class: 'session', key: row.key }, el('span', null, mask(row.name)),
        row.state ? el('span', { class: ['session__state', row.busy && 'tone-warn'] }, row.state) : null, row.action)))) : null;
  }

  /** From the account in use to the one you picked: each as its ring, its name and what it has left in its tightest limit.
   * `ctx` says what time it is and whether numbers say "left" or "used". */
  function swap(ctx, app, before, after) {
    const S = AD.copy.sheet;
    const side = (label, account, name) => {
      const limit = account ? tightest(app, account, ctx.now) : null;
      const value = limit && Math.round(ctx.display === 'left' ? limit.left : 100 - limit.left);
      return el('div', { class: ['swap__side', name, !account && 'swap__side--none'], key: label },
        ring(value || 0, { size: 36, width: 5, tone: limit ? limit.tone : 'unknown' }),
        el('div', 'swap__who', el('span', 'swap__label', label), el('span', 'swap__name', account ? mask(account.label) : AD.copy.card.notInUse)),
        limit ? el('div', 'swap__left num', el('span', 'swap__number', `${value}%`), el('span', 'swap__limit', limit.label)) : null);
    };
    return el('div', 'swap', side(S.now, before), icon('arrow', { className: 'swap__arrow' }), side(S.after, after, 'swap__side--after'));
  }

  // ---- In a form ------------------------------------------------------------------------------------

  /** One line of a form: what it is, a line of explanation, the control on the right. `tag` stands beside the name; `key`
   * says which row it is when its words can change. */
  function row(label, hint, control, { tag, key = label } = {}) {
    const id = hint ? `hint-${key.toLowerCase().replace(/[^a-z0-9]+/g, '-')}` : null;
    const first = [].concat(control).find((node) => node && node.nodeType);
    const field = first && (first.matches('input, button') ? first : first.querySelector('input, button'));
    if (id && field && !field.hasAttribute('aria-describedby')) field.setAttribute('aria-describedby', id);
    return el('div', { class: 'form__row', key },
      el('div', 'form__label', el('span', tag ? 'form__name' : null, tag ? [el('span', 'name', mask(label)), el('span', 'tag', tag)] : mask(label)), hint ? el('span', { class: 'form__hint', id }, mask(hint)) : null),
      control);
  }

  /** Lines that belong together, in one card: a title over it, a note under it, a button after it. */
  function group(title, rows, { note, after, key } = {}) {
    return el('div', { class: 'form__section', key }, title ? el('h3', 'section-label', title) : null, el('div', 'form__group', rows), note ? el('p', 'form__note', note) : null, after ? el('div', 'form__after', after) : null);
  }

  /** On or off. `change(on)`: its promise keeps the switch busy, and a refusal puts it back. */
  function toggle(label, on, change, { disabled } = {}) {
    return el('input', { type: 'checkbox', role: 'switch', class: 'switch', checked: !!on, disabled, 'aria-label': label, on: { change: (event) => change(event.target.checked) } });
  }

  /** One of a few: [[value, words]]. */
  function segments(label, name, options, value, change, { disabled } = {}) {
    return el('div', { class: 'segmented', role: 'radiogroup', 'aria-label': label, on: { change: (event) => change(event.target.value) } },
      options.map(([id, words]) => el('label', { key: id }, el('input', { type: 'radio', name, value: id, checked: id === value, disabled }), el('span', null, words))));
  }

  /** One of many: a pop-up button over [[value, words]]. */
  function popup(label, options, value, change, { disabled } = {}) {
    const now = options.find(([id]) => id === value);
    return button(now ? now[1] : '', (event) => AD.menu.show(event.currentTarget, options.map(([id, words]) => ({ text: words, radio: true, checked: id === value, run: () => change(id) })), { label }),
      { popup: true, haspopup: 'menu', disabled, label: `${label}: ${now ? now[1] : ''}`, key: label, dataset: { keep: `popup-${label}` } });
  }

  /** A box to tick, in a sheet. */
  function check(label, on, change) {
    return el('label', 'check', el('input', { type: 'checkbox', checked: !!on, on: { change: (event) => change(event.target.checked) } }), label);
  }

  /** Radio buttons with a line of explanation each: [{value, name, what, disabled, more}]; `more` shows while it is picked. */
  function choices(label, name, options, value, change) {
    return el('div', { class: 'choices', role: 'radiogroup', 'aria-label': label }, options.map((option) => el('div', { class: 'choice', key: option.value },
      el('label', 'choice__pick', el('input', { type: 'radio', name, value: option.value, checked: option.value === value, disabled: option.disabled, on: { change: () => change(option.value) } }),
        el('span', 'choice__name', mask(option.name)), option.what ? el('span', 'choice__what', mask(option.what)) : null),
      option.value === value ? option.more : null)));
  }

  // ---- About accounts -------------------------------------------------------------------------------

  /** The accounts of an app in a state. */
  function accounts(state, app) {
    if (!state) return [];
    return app === 'antigravity' ? ((state.providers || {}).antigravity || {}).accounts || [] : (state.accounts || []).filter((one) => one.provider === app);
  }

  const account = (state, app, id) => accounts(state, app).find((one) => one.id === id) || null;
  const inUse = (state, app) => accounts(state, app).find((one) => one.active) || null;

  const known = (value) => typeof value === 'number';

  // Every limit of an account that counts, with what is left of it in percent. Antigravity has model groups, and reads them
  // only when asked: a limit whose reset has passed since is full again.
  function limits(app, one, now) {
    if (app === 'antigravity') {
      const words = AD.copy.windows;
      return ((one.usage || {}).groups || []).flatMap((group) => (group.buckets || []).map((bucket) => {
        const full = known(bucket.resets_at) && bucket.resets_at <= now / 1000;
        if (bucket.disabled || (!full && !known(bucket.remaining))) return null;
        const label = /gemini/i.test(group.name) ? words.gemini : /claude|gpt/i.test(group.name) ? words.other : group.name;
        return { label, left: full ? 100 : Math.max(0, Math.min(100, bucket.remaining * 100)), reset: bucket.resets_at };
      })).filter(Boolean);
    }
    return (one.windows || []).filter((item) => item.primary).map((item) => {
      const left = item.blocked === 'locked' ? 0 : item.state === 'not_started' ? 100 : item.left;
      return known(left) ? { label: item.kind === 'model' ? item.short : item.label, left, reset: item.reset } : null;
    }).filter(Boolean);
  }

  /** The limit that binds an account: {label, left, tone}, or null without a reading. It is the one with the least left; of
   * two that are out the one that resets last, because only then is the account back. */
  function tightest(app, one, now) {
    const all = limits(app, one, now);
    if (!all.length) return null;
    const out = all.filter((limit) => limit.left <= 0.5);
    const later = (limit) => (known(limit.reset) ? limit.reset : Infinity);
    const found = out.length ? out.reduce((a, b) => (later(b) > later(a) ? b : a)) : all.reduce((a, b) => (b.left < a.left ? b : a));
    return { ...found, tone: found.left < 5 ? 'bad' : found.left < 20 ? 'warn' : '' };
  }

  // ---- Words ----------------------------------------------------------------------------------------

  /** The words for one Mac alone, or the ones that name a Mac, while Macs are linked. */
  const named = (ctx, plain, withMac) => (ctx.linked ? withMac : plain);

  /** "A", "A and B", "A, B and C", "A, B and 3 more". */
  function list(names) {
    if (names.length < 2) return names.join('');
    const shown = names.length > 3 ? names.slice(0, 2) : names.slice(0, -1);
    const last = names.length > 3 ? AD.t(AD.copy.sheet.andMore, { n: names.length - 2 }) : names[names.length - 1];
    return AD.t(AD.copy.sheet.and, { some: shown.join(', '), last });
  }

  /** Why nothing can be changed on the Mac on the page: false, or the reason, as a command's `off`. */
  function off(ctx) {
    if (!ctx.off) return false;
    if (ctx.readOnly) return AD.copy.needs.readOnlyTitle;
    return ctx.away && ctx.linkDown ? AD.t(AD.copy.needs.linkDownTitle, { main: ctx.mac.name }) : true;
  }

  /** The same for the Mac you sit at. */
  function offHere(ctx) {
    return ctx.mine && ctx.mine.read_only ? AD.copy.needs.readOnlyTitle : false;
  }

  AD.parts = {
    subject, steps, callout, waiting, quiet, more, sessions, swap,
    row, group, toggle, segments, popup, check, choices,
    accounts, account, inUse, tightest, named, list, off, offHere,
  };
})();
