/* AccountDeck 2 — what the sheets and Settings are made of: who a sheet is about, what it does, a warning, a wait, the two
 * accounts of a switch side by side, what is running, and the rows of a form. Plain functions that answer nodes, like the
 * parts of dom.js. Account names and the server's texts go through the Hide-email mask in here. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, meter, spinner, maskEmail: mask } = AD.dom;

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

  /** Facts in two columns: [[what, text or list of texts]]; those without a text are left out. */
  function facts(rows) {
    const told = rows.filter(([, what]) => what && what.length);
    return told.length ? el('dl', 'facts', told.map(([name, what]) => [el('dt', null, mask(name)), el('dd', null, [].concat(what).map((line) => el('div', null, mask(line))))])) : null;
  }

  /** More about it, closed until asked for: facts, or nodes. */
  function more(title, what) {
    const told = Array.isArray(what) ? facts(what) : what;
    return told && el('details', 'more', el('summary', null, icon('chevron', { small: true }), title), told);
  }

  /** What is running: [{key, name, state, busy, action}]; null when nothing is. */
  function sessions(rows) {
    return rows.length ? el('div', 'form__section', el('h3', 'section-label', AD.copy.sheet.sessionsRunning),
      el('ul', { class: 'sessions', role: 'list' }, rows.map((row) => el('li', { class: 'session', key: row.key }, el('span', null, mask(row.name)),
        row.state ? el('span', { class: ['session__state', row.busy && 'tone-warn'] }, row.state) : null, row.action)))) : null;
  }

  /** From the account in use to the one you picked: each with its name, the limit that binds it, and that limit's bar. */
  function swap(ctx, app, before, after) {
    const S = AD.copy.sheet;
    const side = (label, account, name) => {
      const limit = account ? AD.model.limits({ ...account, provider: app }, ctx).binding : null;
      const value = limit && AD.model.shown(limit.left, ctx);
      const unit = ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left;
      return el('div', { class: ['swap__side', name, !account && 'swap__side--none'], key: label },
        el('div', 'swap__who', el('span', 'swap__label', label), el('span', 'swap__name', account ? mask(account.label) : AD.copy.card.notInUse),
          account && account.workspace ? el('span', 'swap__label swap__workspace', mask(account.workspace)) : null),
        limit ? el('div', 'swap__left num', el('span', 'swap__number', `${value}% ${unit}`), el('span', 'swap__limit', limit.label)) : null,
        account ? meter(value || 0, { tone: limit ? AD.model.tone(limit.left) : 'unknown', className: 'swap__bar', label: limit ? AD.t(AD.copy.windows.gauge, { window: limit.name }) : null }) : null);
    };
    return el('div', 'swap', side(S.now, before), icon('arrow', { className: 'swap__arrow' }), side(S.after, after, 'swap__side--after'));
  }

  // ---- In a form ------------------------------------------------------------------------------------

  const hintId = (key) => `hint-${key.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`;

  /** A field in a sheet: its name over it, a line of explanation under it. The rest of `props` are the input's. */
  function field(label, hint, props) {
    const id = hint ? hintId(label) : null;
    return el('label', { class: 'form__field', key: label }, el('span', null, label),
      el('input', { class: 'field selectable', autocomplete: 'off', spellcheck: 'false', 'aria-describedby': id, ...props }), hint ? el('span', { class: 'form__hint', id }, hint) : null);
  }

  /** One line of a form: what it is, a line of explanation (a text, or nodes), the control on the right. `tag` stands beside
   * the name; `key` says which row it is when its words can change. */
  function row(label, hint, control, { tag, key = label } = {}) {
    const id = hint ? hintId(key) : null;
    const first = [].concat(control).find((node) => node && node.nodeType);
    const field = first && (first.matches('input, button') ? first : first.querySelector('input') || first.querySelector('button'));
    if (id && field && !field.hasAttribute('aria-describedby')) field.setAttribute('aria-describedby', id);
    return el('div', { class: 'form__row', key },
      el('div', 'form__label', el('span', tag ? 'form__name' : null, tag ? [el('span', 'name', mask(label)), el('span', 'tag', tag)] : mask(label)), hint ? el('span', { class: 'form__hint', id }, typeof hint === 'string' ? mask(hint) : hint) : null),
      control);
  }

  /** Lines that belong together, in one card: a title over it, a note under it, a button after it, and what is rarely needed
   * (`rest`, see `more`). */
  function group(title, rows, { note, after, rest, key } = {}) {
    return el('div', { class: 'form__section', key }, title ? el('h3', 'section-label', title) : null, el('div', 'form__group', rows),
      note ? el('p', 'form__note', note) : null, after ? el('div', 'form__after', after) : null, rest);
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

  /** One of many: a pop-up button over [[value, words]]. `taken` is one that can't be chosen. */
  function popup(label, options, value, change, { disabled, taken } = {}) {
    const now = options.find(([id]) => id === value);
    const entries = options.map(([id, words]) => ({ text: words, radio: true, checked: id === value, disabled: id === taken, run: () => change(id) }));
    return button(now ? now[1] : '', (event) => AD.menu.show(event.currentTarget, entries, { label }),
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
        el('span', 'choice__name', mask(option.name)), option.what ? el('span', 'choice__what', typeof option.what === 'string' ? mask(option.what) : option.what) : null),
      option.value === value ? option.more : null)));
  }

  // ---- Saying it aloud ------------------------------------------------------------------------------

  /** Have VoiceOver say what changed in the open sheet. The sheet is modal and hides the rest of the page from it, also the
   * line AD.dom.announce writes to, so the sheet gets a line of its own; it has to be there before its words are. */
  function aloud(text) {
    const sheet = document.querySelector('dialog[open]');
    if (!sheet) return AD.dom.announce(text);
    const line = sheet.querySelector(':scope > [aria-live]') || sheet.appendChild(el('div', { class: 'visually-hidden', 'aria-live': 'polite' }));
    return window.setTimeout(() => line.replaceChildren(el('p', null, text)), 100);
  }

  // ---- About accounts -------------------------------------------------------------------------------

  /** One account of an app, by its id; null when it isn't there. */
  const account = (app, id, state) => AD.model.accounts(app, state).find((one) => one.id === id) || null;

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
    subject, steps, callout, waiting, quiet, facts, more, sessions, swap,
    field, row, group, toggle, segments, popup, check, choices, aloud,
    account, named, list, off, offHere,
  };
})();
