/* AccountDeck 2 — the list: every other account of the app you picked, one row each, under a header that stands over the
 * columns. The account in use is the card, never a row. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, ring, maskEmail } = AD.dom;
  const { t } = AD;

  const TERMINALS = 'claude_cli';
  const AGY = 'antigravity';
  const MANY = 12;                             // above this many rows: closer together, with a filter
  const HOUR = 3600;

  // ---- The order, the owner's choice on this Mac, the same for every app ------------------------------------------

  const SORT_KEY = 'ad2.terminalSort';
  let sort = storedSort();

  function storedSort() {
    try {
      const stored = window.localStorage.getItem(SORT_KEY);
      return AD.model.SORTS.includes(stored) ? stored : 'room';
    } catch (err) {
      return 'room';
    }
  }

  function sortBy(choice) {
    sort = choice;
    try {
      window.localStorage.setItem(SORT_KEY, choice);
    } catch (err) {
      // Storage can be blocked; the order then lasts for this page only.
    }
    AD.app.draw();
  }

  function sortButton() {
    const L = AD.copy.list;
    const name = `${L.sort}: ${L.sorts[AD.model.SORTS.indexOf(sort)]}`;
    const open = (event) => AD.menu.show(event.currentTarget, AD.model.SORTS.map((choice, i) => (
      { text: L.sorts[i], radio: true, checked: choice === sort, run: () => sortBy(choice) })), { label: L.sort });
    return button('', open, { kind: 'round', icon: 'updown', haspopup: 'menu', label: name, title: name, attrs: { id: 'sort' } });
  }

  // ---- The filter ---------------------------------------------------------------------------------------------------

  let filter = { view: null, text: '' };       // what is typed, and the app and Mac it is about: elsewhere the field is empty

  const viewOf = (ctx) => `${ctx.mac.ref} ${ctx.app}`;
  const typed = (ctx) => (filter.view === viewOf(ctx) ? filter.text : '');

  function search(count, ctx) {
    const text = t(AD.copy.list.filter, { n: count });
    const change = (event) => {
      filter = { view: viewOf(ctx), text: event.currentTarget.value };
      AD.app.draw();
    };
    return el('label', { class: 'search', key: `filter ${viewOf(ctx)}` }, icon('search', { small: true }),
      el('input', { class: 'field field--search', type: 'search', value: typed(ctx), placeholder: text, 'aria-label': text, autocomplete: 'off', spellcheck: 'false', on: { input: change, search: change } }));
  }

  const matches = (account, text) => `${account.label} ${account.email || ''}`.toLowerCase().includes(text.trim().toLowerCase());

  // ---- The header ------------------------------------------------------------------------------------------------------

  // What is left across the accounts auto-switch may use, as the server adds it up; only where a total makes sense.
  function poolOf(ctx) {
    const pool = ctx.app === TERMINALS && !ctx.own && !ctx.loading ? (ctx.state.providers[TERMINALS] || {}).pool : null;
    return pool && pool.counted > 1 ? pool : null;
  }

  /** Why Switch is off while a job runs on the Mac you look at: "Switching waits for the Claude Desktop switch to finish."
   * The menu says the same (menubar.py `_busy`). */
  function waits(job) {
    const L = AD.copy.list;
    return job.kind === 'switch' && AD.copy.app[job.provider] ? t(L.waitsSwitch, { app: AD.copy.app[job.provider] }) : L.waitsAction;
  }

  // The line under the title: what the other accounts mean for you, in one sentence.
  function note(ctx, inUse, others, pool) {
    const L = AD.copy.list;
    const label = inUse ? AD.accounts.label(inUse) : '';
    if (!others.length) return inUse && !ctx.readOnly ? { text: t(L.noMoreLead, { label }) } : null;      // read-only adds none
    // A reason that covers the list stands here once, and on no row (DESIGN §0 point 28).
    const covers = AD.accounts.covering(ctx);
    if (ctx.own && AD.model.SHARED.has(ctx.app)) {
      if (!ctx.linkDown) return covers ? { text: covers.text, tone: 'warn' } : null;
      if (ctx.behind) return { text: t(L.updateFirst, { mac: ctx.behind.name }), tone: 'warn' };
      const age = mainAge(ctx);                      // all of the Main Mac's readings are old: said here, not on each row
      return { text: age ? t(L.noSwitchingOld, { main: ctx.main, age }) : t(L.noSwitching, { main: ctx.main }), tone: 'warn' };
    }
    if (covers) return { text: covers.text, tone: 'warn' };
    if (ctx.running && !ctx.off) return { text: waits(ctx.running) };
    if (ctx.old) return ctx.heard ? { text: t(L.asOf, { clock: AD.clock(ctx.heard) }) } : null;
    if (!pool) return null;
    const { runway } = ctx.state.providers[TERMINALS];
    const ends = ctx.needs.items.find((item) => item.kind === 'runway');
    if (ends) return { text: t(inUse ? L.withOut : L.togetherOut, { label, when: AD.needs.around(ends.args.runs_out_at) }), tone: 'warn' };
    // They last only when the forecast is sure of it: after an idle night it isn't.
    const sure = runway && runway.confidence === 'ok' && !ctx.needs.items.some((item) => item.kind === 'all_out');
    return { text: sure ? t(inUse ? L.with : L.together, { label }) : t(inUse ? L.withOnly : L.togetherOnly, { label }) };
  }

  function total(name, left, pool, ctx) {
    const known = pool && typeof left === 'number';
    return el('div', { class: ['total', !pool && 'total--label'], title: pool ? t(AD.copy.list.totalHelp, { n: pool.counted }) : null },
      el('span', 'total__label', name),
      pool ? el('span', { class: ['total__number', 'num', known && `tone-${AD.model.tone(left)}`] }, known ? `${AD.model.shown(left, ctx)}%` : '–') : null);
  }

  function head(ctx, inUse, others) {
    const [L, W] = [AD.copy.list, AD.copy.windows];
    const n = others.length;
    const pool = n ? poolOf(ctx) : null;
    const said = note(ctx, inUse, others, pool);
    const title = !inUse ? (n === 1 ? L.one : t(L.many, { n })) : n === 0 ? L.noMore : n === 1 ? L.moreOne : t(L.more, { n });
    const name = (window) => t(ctx.display === 'used' ? L.colUsed : L.colLeft, { window });
    const [first, second] = ctx.app === AGY ? [W.gemini, W.other] : [W.five, W.week];
    const there = AD.accounts.onlyThere(ctx.app, ctx);
    const cut = ctx.off || !!there || (ctx.linkDown && AD.model.SHARED.has(ctx.app));
    return el('div', { class: ['list__head', !pool && 'list__head--plain'] },
      el('div', 'list__about', el('h2', { class: 'list__title', id: 'list-title' }, title), said ? el('p', { class: ['list__note', said.tone && `tone-${said.tone}`] }, said.text) : null),
      n ? [total(name(first), pool && pool.five_left, pool, ctx), total(name(second), pool && pool.week_left, pool, ctx)] : null,
      el('div', 'list__tools', n > 1 ? sortButton() : null,
        button('', () => AD.app.run('add'), { kind: 'round', icon: 'plus', label: L.add, title: there || `${L.add} (⌘N)`, disabled: cut, key: 'add' })));
  }

  // ---- A row --------------------------------------------------------------------------------------------------------------

  // Under the name: at most two facts, the most important first; nothing when there is nothing to say.
  function notes(account, ctx, binding, next) {
    const R = AD.copy.row;
    const own = AD.accounts.borrowed(account, ctx);
    const signedOut = AD.model.signedOut(account, ctx);
    const parts = [];
    const add = (text, tone, sign, help) => parts.push({ text: maskEmail(text), tone, sign, help });       // the server's sentences name accounts
    if (account.place === 'unknown') add(account.place_text, 'warn', 'clock');
    else if (account.place === 'moving') add(account.place_text, 'muted', 'clock');
    else if (account.place_text && (account.place === 'other' || account.in_use_on)) add(account.place_text, 'muted');
    else {
      const why = AD.accounts.obstacle(account, ctx);
      if (why) add(why.text, 'muted');
    }
    if (signedOut) add(R.signedOut, 'warn', 'key');
    if (account.health === 'on_hold') add(R.onHold, 'muted', null, maskEmail((account.error || {}).message) || null);
    if (account.saved === false) add(R.notSaved, 'warn');
    if (!own && !signedOut) {
      const due = account.provider === TERMINALS ? ((ctx.state.providers[TERMINALS] || {}).signin_due || []).find((row) => row.id === account.id && row.state === 'soon' && row.ends_at) : null;
      if (due) add(t(R.ends, { when: AD.accounts.day(due.ends_at, ctx) }), 'warn', 'clock');
    }
    // Of the two that aren't numbers in a column: a lock, and the limit that binds without having one.
    if (binding && binding.state === 'locked') add(R.lockedBy, 'bad');
    else if (binding && binding.alone) add(t(AD.copy.hero.other, { window: binding.name, value: AD.model.shown(binding.left, ctx) }), AD.model.tone(binding.left) || 'muted');
    if (account.id === next) add(R.next, 'accent');
    if (account.excluded && !own) add(R.leftOut, 'muted');
    const age = staleness(account, ctx);
    if (age) add(age, 'muted', account.provider === AGY ? null : 'clock');
    return parts.filter((part) => part.text).slice(0, 2);
  }

  // How old its reading is: always for Antigravity, which is read only on request; for the others when it is over an hour
  // old and older than the others that came from the same Mac (DESIGN §0 point 28). In a Linked Mac's own view the Main
  // Mac's accounts were read there, the one it has here, here. When all of them are old, the item in Needs you says it
  // once; when all of the Main Mac's are, the line over the list.
  function staleness(account, ctx) {
    const now = ctx.now / 1000;
    const read = account.provider === AGY ? (account.usage || {}).at : account.last_good_at;
    if (!read) return null;
    if (account.provider === AGY) return t(AD.copy.row.read, { age: `${AD.age(now - read)} ago` });
    const there = readThere(account, ctx);
    const newest = Math.max(...AD.model.accounts(account.provider, ctx.state).filter((one) => readThere(one, ctx) === there).map((one) => one.last_good_at || 0));
    return now - read > HOUR && newest - read > HOUR && !AD.model.signedOut(account, ctx) ? t(AD.copy.row.stale, { age: AD.age(now - read) }) : null;
  }

  const readThere = (account, ctx) => AD.accounts.borrowed(account, ctx) && account.place !== 'here';

  /** How old the newest reading of the Main Mac's accounts of this app is, in words ("2 h"), when it is over an hour;
   * else null. */
  function mainAge(ctx) {
    const now = ctx.now / 1000;
    const newest = Math.max(0, ...AD.model.accounts(ctx.app, ctx.state).filter((one) => readThere(one, ctx)).map((one) => one.last_good_at || 0));
    return newest && now - newest > HOUR ? AD.age(now - newest) : null;
  }

  function cell(limit, binds, silent, ctx) {
    const R = AD.copy.row;
    if (ctx.loading) return el('div', 'cell', el('span', 'soon'));
    const unit = ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left;
    const help = limit.state !== 'none' ? null : ctx.app === 'codex' ? R.noLimitHelpCodex : R.noLimitHelp;
    const under = silent ? null : AD.accounts.timing(limit, ctx, 'row');
    if (limit.left === null) {
      // Of an account that is signed out there is nothing to read out.
      return el('div', { class: 'cell', 'aria-hidden': silent ? 'true' : null }, el('span', { class: ['cell__number', limit.state === 'amount' && 'num'] }, el('span', 'visually-hidden', `${limit.label} `), limit.state === 'amount' ? limit.amount.toLocaleString('en-US') : '–'),
        under || limit.state === 'amount' ? el('span', { class: 'cell__when', title: help }, under || R.amount) : null);
    }
    const tone = AD.model.tone(limit.left);
    return el('div', { class: ['cell', 'num', binds && 'cell--binds'] },
      el('span', { class: ['cell__number', tone && `tone-${tone}`] },
        el('span', 'visually-hidden', `${limit.label} `), `${AD.model.shown(limit.left, ctx)}%`, el('span', 'visually-hidden', ` ${unit}, `)),
      el('span', 'cell__when', under));
  }

  function row(account, ctx, next) {
    const { columns, others, binding } = AD.model.limits(account, ctx);
    const signedOut = AD.model.signedOut(account, ctx);
    const alone = binding && others.includes(binding);
    const under = notes(account, ctx, binding && { ...binding, alone }, next);
    return el('li', { class: 'row', key: account.id },
      ring(binding ? AD.model.shown(binding.left, ctx) : 0, { tone: binding ? AD.model.tone(binding.left) : 'unknown' }),
      el('div', 'row__who',
        el('div', 'row__title', AD.accounts.nameButton(account, ctx, 'row__name'), AD.accounts.chip(account, ctx)),
        under.length ? el('p', 'row__note', under.map(({ text, tone, sign, help }) => el('span', { class: ['status', `tone-${tone}`], title: help }, sign ? icon(sign, { small: true }) : null, text))) : null),
      columns.map((limit) => cell(signedOut ? { ...limit, left: null } : limit, limit === binding, signedOut, ctx)),
      el('div', 'row__actions', AD.accounts.act(account, ctx), AD.accounts.more(account, ctx)));
  }

  function draw(ctx) {
    const all = AD.model.accounts(ctx.app, ctx.state);
    const inUse = all.find((account) => account.active) || null;
    const others = all.filter((account) => account !== inUse);
    const many = others.length > MANY;
    const text = many ? typed(ctx) : '';
    const rows = AD.model.ranked(others.filter((account) => matches(account, text)), sort, ctx);
    const auto = ctx.app === TERMINALS && !ctx.own ? (ctx.state.providers[TERMINALS] || {}).autoswitch : null;
    const next = auto && auto.enabled ? ((auto.next_up || []).find((one) => !one.skip) || {}).id : null;
    return el('section', { class: ['panel', 'list', ctx.app === AGY && 'list--wide', many && 'list--dense'], 'aria-labelledby': 'list-title' },
      el('div', 'rows', head(ctx, inUse, others), many ? search(others.length, ctx) : null,
        rows.length ? el('ul', { class: 'rows__list', role: 'list', 'aria-labelledby': 'list-title' }, rows.map((account) => [row(account, ctx, next), AD.details.draw(account, ctx)])) : null,
        others.length && !rows.length ? el('p', 'search tone-muted', t(AD.copy.list.noMatch, { text: text.trim() })) : null));
  }

  AD.app.view('list', { name: 'the list', when: (ctx) => !!ctx.app, draw });
})();
