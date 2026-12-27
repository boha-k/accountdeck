/* AccountDeck 2 — the accounts: one table for each app that has any, every account a row with its limits as long bars.
 * A Claude Code row always has its three: 5-hour, weekly and Fable 5.1 weekly. The account in use stands first, marked.
 * Under the tables, one quiet line adds an account of an app that has none yet; with no account at all, the first-run
 * page. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, avatar, badge, mark, maskEmail } = AD.dom;
  const { t } = AD;

  const TERMINALS = 'claude_cli';
  const AGY = 'antigravity';
  const MANY = 12;                             // above this many rows a table gets a filter
  const HOUR = 3600;
  const SPOTLIGHT_MS = 1400;

  // ---- The order, the owner's choice on this Mac, the same for every table -----------------------------------------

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

  // The orders a table can stand in: Fable 5.1's only for Claude Code, the 5-hour one only where that limit shows.
  const sortsOf = (app, session) => AD.model.SORTS.filter((choice) => (choice !== 'fable' || app === TERMINALS) && (choice !== 'session' || session));

  function sortButton(app, choices, now) {
    const L = AD.copy.list;
    const name = (choice) => L.sorts[AD.model.SORTS.indexOf(choice)];
    const open = (event) => AD.menu.show(event.currentTarget, choices.map((choice) => (
      { text: name(choice), radio: true, checked: choice === now, run: () => sortBy(choice) })), { label: L.sort });
    return [el('span', { class: 'section-actions__label', 'aria-hidden': 'true' }, AD.copy.section.sortBy),
      button(name(now), open, { popup: true, haspopup: 'menu', label: `${L.sort}: ${name(now)}`, attrs: { id: `sort-${app}` } })];
  }

  // ---- The filter ---------------------------------------------------------------------------------------------------

  let filter = { view: null, text: '' };       // what is typed, and the table and Mac it is about: elsewhere the field is empty

  const viewOf = (app, ctx) => `${ctx.mac.ref} ${app}`;
  const typed = (app, ctx) => (filter.view === viewOf(app, ctx) ? filter.text : '');

  function search(app, count, ctx) {
    const text = t(AD.copy.list.filter, { n: count });
    const change = (event) => {
      filter = { view: viewOf(app, ctx), text: event.currentTarget.value };
      AD.app.draw();
    };
    return el('label', { class: 'search', key: `filter ${viewOf(app, ctx)}` }, icon('search', { small: true }),
      el('input', { class: 'field field--search', type: 'search', value: typed(app, ctx), placeholder: text, 'aria-label': text, autocomplete: 'off', spellcheck: 'false', on: { input: change, search: change } }));
  }

  const matches = (account, text) => `${account.label} ${account.email || ''} ${account.workspace || ''}`.toLowerCase().includes(text.trim().toLowerCase());

  // ---- What stands over a table ---------------------------------------------------------------------------------------

  /** Why Switch is off while a job runs on the Mac you look at: "Switching waits for the Claude Desktop switch to finish."
   * The menu says the same (menubar.py `_busy`). */
  function waits(job) {
    const L = AD.copy.list;
    return job.kind === 'switch' && AD.copy.app[job.provider] ? t(L.waitsSwitch, { app: AD.copy.app[job.provider] }) : L.waitsAction;
  }

  const readThere = (account, ctx) => AD.accounts.borrowed(account, ctx) && account.place !== 'here';

  /** How old the newest reading of the Main Mac's accounts of this app is, in words ("2 h"), when it is over an hour;
   * else null. */
  function mainAge(app, ctx) {
    const now = ctx.now / 1000;
    const newest = Math.max(0, ...AD.model.accounts(app, ctx.state).filter((one) => readThere(one, ctx)).map((one) => one.last_good_at || 0));
    return newest && now - newest > HOUR ? AD.age(now - newest) : null;
  }

  // One sentence about the whole table, when there is one: a reason that covers every row stands here once, and on no
  // row (DESIGN §0 point 28).
  function note(app, ctx, others) {
    const L = AD.copy.list;
    const warn = (text) => ({ text, level: 'warn', icon: 'warning' });
    const info = (text) => ({ text, level: 'info', icon: 'info' });
    if (!others.length) return null;
    const covers = AD.accounts.covering(ctx, app);
    if (ctx.own && AD.model.SHARED.has(app)) {
      if (!ctx.linkDown) return covers ? warn(covers.text) : null;
      if (ctx.behind) return warn(t(L.updateFirst, { mac: ctx.behind.name }));
      const age = mainAge(app, ctx);                 // all of the Main Mac's readings are old: said here, not on each row
      return warn(age ? t(L.noSwitchingOld, { main: ctx.main, age }) : t(L.noSwitching, { main: ctx.main }));
    }
    if (covers) return warn(covers.text);
    if (ctx.running && !ctx.off) return info(waits(ctx.running));
    if (ctx.old) return ctx.heard ? info(t(L.asOf, { clock: AD.clock(ctx.heard) })) : null;
    return null;
  }

  // Antigravity is read only when the owner asks: the button that reads it again.
  function refreshUsage(ctx) {
    const H = AD.copy.hero;
    const { refresh = {} } = ctx.state.providers[AGY];
    const wait = refresh.next_allowed ? ctx.until(refresh.next_allowed) : 0;
    return button(wait > 0 ? t(H.againIn, { countdown: AD.countdown(wait) }) : H.refreshUsage, () => ctx.action('refresh', { provider: AGY }),
      { key: 'refresh-usage', icon: 'refresh', title: H.agyHow, busy: refresh.busy, disabled: ctx.off || wait > 0 });
  }

  function addButton(app, ctx, kind = '') {
    const S = AD.copy.section;
    const there = AD.accounts.onlyThere(app, ctx);
    const off = AD.app.off('add');
    const cut = ctx.off || !!there || !!off || (ctx.linkDown && AD.model.SHARED.has(app));
    return button(S.add, () => AD.app.run('add', { provider: app }),
      { kind, icon: 'plus', key: `add-${app}`, disabled: cut, title: there || (typeof off === 'string' ? off : null), label: t(S.addSay, { app: AD.copy.app[app] }) });
  }

  // ---- A row --------------------------------------------------------------------------------------------------------------

  // How old its reading is, when it is over an hour old and older than the others that came from the same Mac (DESIGN §0
  // point 28). In a Linked Mac's own view the Main Mac's accounts were read there, the one it has here, here. When all of
  // them are old, the banner says it once; when all of the Main Mac's are, the line over the table.
  function staleness(account, ctx) {
    const now = ctx.now / 1000;
    const read = account.last_good_at;
    if (!read || account.provider === AGY) return null;
    const there = readThere(account, ctx);
    const newest = Math.max(...AD.model.accounts(account.provider, ctx.state).filter((one) => readThere(one, ctx) === there).map((one) => one.last_good_at || 0));
    return now - read > HOUR && newest - read > HOUR && !AD.model.signedOut(account, ctx) ? t(AD.copy.row.stale, { age: AD.age(now - read) }) : null;
  }

  // Under the name: at most two facts in words, the most important first; nothing when there is nothing to say.
  function status(account, ctx, binding) {
    const [R, S] = [AD.copy.row, AD.copy.section];
    const own = AD.accounts.borrowed(account, ctx);
    const signedOut = AD.model.signedOut(account, ctx);
    const parts = [];
    const add = (text, tone, sign, help) => parts.push({ text: maskEmail(text), tone, sign, help });       // the server's sentences name accounts
    if (account.place === 'unknown') add(account.place_text, 'warn', 'clock');
    else if (account.place === 'moving') add(account.place_text, 'quiet', 'clock');
    else if (account.place_text && (account.place === 'other' || account.in_use_on)) add(account.place_text, 'quiet', 'laptop');
    else {
      const why = AD.accounts.obstacle(account, ctx);
      if (why) add(why.text, 'quiet');
    }
    if (signedOut) add(S.signInNeeded, 'warn', 'key');
    if (account.health === 'on_hold') add(R.onHold, 'bad', 'pause', maskEmail((account.error || {}).message) || null);
    if (!own && !signedOut && account.provider === TERMINALS) {
      const due = ((ctx.state.providers[TERMINALS] || {}).signin_due || []).find((row) => row.id === account.id && row.state === 'soon' && row.ends_at);
      if (due) add(t(S.loginEnds, { clock: AD.clock(due.ends_at) }), ctx.until(due.ends_at) <= 86400 ? 'warn' : 'quiet', 'clock', S.loginTip);
    }
    if (!signedOut && account.restriction) add(account.restriction, 'warn', 'alert', account.restriction);
    else if (!signedOut && account.health !== 'on_hold' && binding) {
      const said = (account.headline || {}).kind === 'out' ? account.headline.text : null;
      if (binding.state === 'locked') add(R.lockedBy, 'bad', 'lock');
      else if (binding.left <= AD.model.OUT) add(said || AD.copy.card.out, 'bad', 'alert');
    }
    const age = staleness(account, ctx);
    if (age) add(age, 'quiet', 'clock');
    return parts.filter((part) => part.text).slice(0, 2);
  }

  function badges(account, ctx, marks) {
    const S = AD.copy.section;
    const credit = /^claude/.test(account.provider) ? AD.details.credit(account) : null;
    return [
      account.active ? badge('good', S.inUse, { dot: true }) : null,
      account.id === marks.next ? badge('accent', S.next, { icon: 'bolt' }) : null,
      account.id === marks.best ? badge('accent', S.best) : null,
      account.id === marks.leader ? badge('fable', S.fable, { icon: 'crown' }) : null,
      account.saved === false ? badge('warn', S.notSaved) : null,
      (account.excluded || (account.provider === 'codex' && AD.accounts.codexExcluded(account, ctx))) && !AD.accounts.borrowed(account, ctx) ? badge('', S.leftOut) : null,
      credit && credit.enabled ? badge('', S.credits, { icon: 'card', title: AD.copy.overview.creditsTip }) : null,
    ];
  }

  // Antigravity: each group of models under its own name, its 5-hour and its weekly limit side by side.
  function groups(account, ctx, found) {
    const S = AD.copy.section;
    if (!found.groups.length) return el('div', 'row__limits row__limits--message', account.active ? S.agyNone : S.agyNoneOther);
    return el('div', 'row__limits', el('div', 'agy', found.groups.map((group) => el('div', { class: 'agy__group', key: group.name },
      el('p', { class: 'agy__name', title: group.name }, group.name),
      el('div', 'agy__limits', group.limits.map((limit) => AD.accounts.limit(limit, account, ctx, { name: limit.span || limit.label })))))));
  }

  /** The limits of a row, as bars side by side. `session`: the table shows the 5-hour limit; `fable`: it shows Fable's,
   * with an empty place where an account reports none. Answers the node and the ids of the limits it shows. */
  function cells(account, ctx, found, { session, fable }) {
    if (!ctx.loading && AD.model.signedOut(account, ctx)) return { node: el('div', 'row__limits row__limits--message row__limits--quiet', AD.copy.section.usageSignedOut), shown: [] };
    if (account.provider === AGY) return { node: groups(account, ctx, found), shown: found.every.map((limit) => limit.id) };
    const [five, week] = found.columns;
    const main = [session ? five : null, week, fable ? found.fable || AD.model.noFable() : null].filter(Boolean);
    return {
      node: el('div', 'row__limits', main.map((limit) => AD.accounts.limit(limit, account, ctx)), found.extras.map((limit) => AD.accounts.limit(limit, account, ctx, { extra: true }))),
      shown: [...main, ...found.extras].map((limit) => limit.id),
    };
  }

  function row(account, ctx, marks) {
    const found = AD.model.limits(account, ctx);
    const { binding } = found;
    const signedOut = AD.model.signedOut(account, ctx);
    // Greyed: an account nothing can switch to right now. Never the one in use: it matters most when it is out.
    const blocked = !ctx.loading && !account.active && (signedOut || account.health === 'on_hold' || AD.model.frozen(account) || (!!binding && binding.left <= AD.model.OUT));
    const under = ctx.loading ? [] : status(account, ctx, binding);
    const plan = account.plan ? account.plan[0].toUpperCase() + account.plan.slice(1) : null;
    const read = account.provider === AGY && (account.usage || {}).at ? t(AD.copy.section.agyRead, { age: AD.age(ctx.now / 1000 - account.usage.at) }) : null;
    const sub = [account.workspace ? maskEmail(account.workspace) : null, plan, account.email ? maskEmail(account.email) : null].filter(Boolean).join(' · ');
    const { node, shown } = cells(account, ctx, found, marks);
    // A borrowed account that is in use here goes back by its row too: for Codex the row is the one place.
    const back = ctx.own && account.active && (account.link_actions || []).includes('give_back')
      ? button(AD.copy.hero.giveBack, () => AD.app.run('give-back', { provider: account.provider, id: account.id }), { key: 'give-back', disabled: ctx.off || !!AD.app.off('give-back') }) : null;
    return [
      el('li', { class: ['row', account.active && 'row--current', blocked && 'row--blocked', account.stale && 'is-stale'], id: `row-${account.id}`, key: account.id },
        el('div', 'row__id', avatar(account.label, { active: account.active, muted: blocked }),
          el('div', 'row__text',
            el('div', 'row__title', AD.accounts.nameButton(account, ctx, 'row__name'), badges(account, ctx, marks), AD.accounts.chip(account, ctx)),
            under.map(({ text, tone, sign, help }) => el('p', { class: 'row__status', title: help, dataset: { tone } }, sign ? icon(sign, { small: true }) : null, el('span', null, text))),
            sub ? el('p', { class: 'row__sub', title: sub }, sub) : null,
            read ? el('p', 'row__sub', read) : null)),
        node,
        el('div', 'row__actions', AD.accounts.act(account, ctx, { primary: account.id === (marks.next || marks.best) }), back, AD.accounts.more(account, ctx))),
      AD.details.draw(account, ctx, shown),
    ];
  }

  // ---- A table --------------------------------------------------------------------------------------------------------------

  function head(session, fable, app, all) {
    const [S, W] = [AD.copy.section, AD.copy.windows];
    const name = (text, mark) => el('span', null, mark ? el('span', { class: 'fable-mark' }) : null, text);
    // A 15-minute primary window and a daily secondary window are both valid in Codex.
    const heading = (kind, fallback, mixed) => {
      if (app !== 'codex') return fallback;
      const labels = new Set(all.flatMap((a) => (a.windows || []).filter((w) => w.kind === kind && !w.model).map((w) => w.label)));
      return labels.size === 1 ? [...labels][0] : mixed;
    };
    return el('div', { class: 'table__head', 'aria-hidden': 'true' }, el('span', null, S.account),
      el('div', 'table__limits', session ? name(heading('session', W.five, W.primary)) : null,
        name(heading('weekly', W.week, W.secondary)), fable ? name(W.model, true) : null), el('span'));
  }

  function section(app, ctx) {
    const [S, L] = [AD.copy.section, AD.copy.list];
    const all = AD.model.accounts(app, ctx.state);
    const inUse = all.find((account) => account.active) || null;
    const others = all.filter((account) => account !== inUse);
    const session = app !== AGY && all.some((account) => AD.model.limits(account, ctx).columns[0].state !== 'none');
    // Fable's limit has its column in Claude Code's table always, in another app's once an account reports it.
    const fable = app === TERMINALS || (app !== AGY && all.some((account) => !!AD.model.limits(account, ctx).fable));
    const choices = sortsOf(app, session);
    const order = choices.includes(sort) ? sort : 'room';
    const many = all.length > MANY;
    const text = many ? typed(app, ctx) : '';
    const fits = all.filter((account) => matches(account, text));
    // The account in use stands first, except in the owner's own order.
    const ranked = AD.model.ranked(fits, order, ctx);
    const rows = order === 'manual' ? ranked : [...ranked.filter((account) => account.active), ...ranked.filter((account) => !account.active)];
    const auto = app === TERMINALS && !ctx.own && !ctx.loading ? (ctx.state.providers[TERMINALS] || {}).autoswitch : null;
    const codex = app === 'codex' && !ctx.own && !ctx.away && !ctx.loading ? ctx.state.providers.codex.autoswitch : null;
    const next = codex && codex.enabled ? codex.next_up
      : auto && auto.enabled ? ((auto.next_up || []).find((one) => !one.skip && !(inUse && one.id === inUse.id)) || {}).id || null : null;
    const best = auto && !auto.enabled ? ((AD.overview.bestPick(ctx) || {}).account || {}).id || null : null;
    const leader = app === TERMINALS && !ctx.loading ? AD.model.fableLeader(AD.model.fableBoard(ctx)) : null;
    const marks = { next, best, leader, session, fable };
    const said = ctx.loading ? null : note(app, ctx, others);
    const own = ctx.own && AD.model.SHARED.has(app);
    const sub = [all.length === 1 ? S.countOne : t(S.count, { n: all.length }), own && ctx.main ? AD.macs.after(t(S.fromMain, { main: ctx.main }), ctx) : S.sub[app]].join(' · ');
    const columns = app === AGY ? 1 : (session ? 1 : 0) + 1 + (fable ? 1 : 0);
    const titled = `title-${app}`;
    return el('section', { class: ['accounts', app !== AGY && 'accounts--columns'], id: `section-${app}`, key: app, 'aria-labelledby': titled },
      el('div', 'section-head',
        el('div', null, el('h2', { class: 'section-title', id: titled, tabindex: '-1', title: `⌘${AD.app.APPS.indexOf(app) + 1}` }, S.title[app]), el('p', 'section-sub', sub)),
        el('div', 'section-actions', many ? search(app, all.length, ctx) : null, app === AGY ? refreshUsage(ctx) : null,
          all.length > 1 ? sortButton(app, choices, order) : null, ctx.readOnly ? null : addButton(app, ctx))),
      said ? el('div', 'group-notes', AD.frame.need({ key: 'note', level: said.level, icon: said.icon, title: said.text })) : null,
      el('div', { class: 'table', style: { '--limit-columns': String(columns) } },
        app === AGY ? null : head(session, fable, app, all),
        rows.length ? el('ul', { class: 'rows', role: 'list', 'aria-labelledby': titled }, rows.map((account) => row(account, ctx, marks)))
          : el('p', 'empty-line', t(L.noMatch, { text: text.trim() }))),
      app === AGY ? el('div', 'foot-notes', el('p', 'foot-note', icon('info', { small: true }), el('span', null, S.agyHow))) : null);
  }

  // The apps with no account yet on this Mac: one quiet line, a button each.
  function moreApps(ctx) {
    const missing = AD.app.APPS.filter((app) => !ctx.apps.includes(app));
    if (!missing.length || ctx.readOnly) return null;
    return el('div', { class: 'apps-more', key: 'more-apps' }, el('p', null, AD.copy.section.moreApps),
      el('div', 'apps-more__apps', missing.map((app) => {
        const there = AD.accounts.onlyThere(app, ctx);
        const off = AD.app.off('add');
        return button(AD.copy.app[app], () => AD.app.run('add', { provider: app }),
          { icon: 'plus', key: `add-${app}`, disabled: ctx.off || !!there || !!off || (ctx.linkDown && AD.model.SHARED.has(app)), title: there, label: t(AD.copy.section.addSay, { app: AD.copy.app[app] }) });
      })));
  }

  function draw(ctx) {
    return [ctx.apps.map((app) => section(app, ctx)), moreApps(ctx)];
  }

  /** Bring an account's row into view and mark it for a moment: where a name in the overview leads. */
  function spotlight(id) {
    const node = document.getElementById(`row-${id}`);
    if (!node) return false;
    node.scrollIntoView({ block: 'center', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
    node.classList.remove('is-spotlit');
    window.requestAnimationFrame(() => node.classList.add('is-spotlit'));
    window.setTimeout(() => node.classList.remove('is-spotlit'), SPOTLIGHT_MS);
    const name = node.querySelector('.row__name');
    if (name) name.focus({ preventScroll: true });
    return true;
  }

  // ---- First run ----------------------------------------------------------------------------------------------------------

  function welcome(ctx) {
    const [W, S] = [AD.copy.welcome, AD.copy.sheet];
    const what = { claude_cli: S.addClaudeCode, codex: S.addCodex, claude: S.addDesktop, antigravity: S.addAgy };
    return el('section', 'welcome', AD.needs.draw(ctx), mark(),
      el('h2', 'welcome__title', W.title), el('p', 'welcome__lead', W.lead),
      el('div', 'apps', AD.app.APPS.map((app) => el('button', { type: 'button', class: 'app-choice', key: app, disabled: ctx.off, on: { click: () => AD.app.run('add', { provider: app }) } },
        el('span', 'app-choice__mark', icon(AD.app.SIGNS[app])), el('span', 'app-choice__name', AD.copy.app[app]), el('span', 'app-choice__what', what[app])))),
      el('p', 'tone-muted', W.second, ' ', button(W.join, () => AD.app.run('link-join'), { kind: 'plain', disabled: ctx.off })));
  }

  AD.app.view('accounts', { name: 'the accounts', draw });
  AD.app.view('page', { name: 'the first-run page', when: (ctx) => !ctx.loading && !ctx.linked && !ctx.apps.length, draw: welcome });

  AD.rows = { spotlight, cells };
})();
