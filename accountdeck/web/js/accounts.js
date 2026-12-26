/* AccountDeck 2 — what the overview, the rows and the detail share about one account: its name, which opens the detail, a
 * limit as a bar with its words, the chip of its limit resets, its one button and its ⋯ menu.
 * A button that opens somebody else's sheet runs a command by its name (AD.app.run). */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, meter, maskEmail } = AD.dom;
  const { t } = AD;

  const NEAR = 6 * 3600;                       // a reset this near is a countdown, a later one a clock time
  const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const LENT = new Set(['other', 'moving', 'unknown']);  // places (accounts[].place) that leave this Mac without the sign-in

  // ---- Words ------------------------------------------------------------------------------------------

  const label = (account) => maskEmail(account.label);

  /** When something comes, in a few words: "in 40m" when it is near, else "Thu 09:00". Empty when it isn't known or over. */
  function when(at, ctx) {
    const left = at === null || at === undefined ? 0 : ctx.until(at);
    return left <= 0 ? '' : left <= NEAR ? t(AD.copy.row.soon, { countdown: AD.countdown(left) }) : AD.clock(at);
  }

  /** The day something ends: "Tue", and "today" on the day itself. */
  function day(at, ctx) {
    const then = new Date(at * 1000);
    return then.toDateString() === new Date(ctx.now).toDateString() ? AD.copy.row.today : DAYS[then.getDay()];
  }

  /** What stands beside a limit's number: when it resets, or why there is none. `place`: 'row' has room for two or three
   * words, the 'card' and the 'detail' for a few more. */
  function timing(limit, ctx, place) {
    const [H, R, D] = [AD.copy.hero, AD.copy.row, AD.copy.detail];
    const inRow = place === 'row';
    const said = {
      not_started: () => (inRow ? R.notStarted : H.notStarted),
      resetting: () => R.resetting,
      expected: () => R.refillExpected,
      refilled: () => t(inRow ? R.refilled : H.refilled, { clock: AD.clock(limit.at) }),
      unknown: () => (place === 'card' ? H.noReading : R.noReading),
      locked: () => (inRow ? R.locked : H.locked),
      none: () => R.noLimit,
      off: () => R.off,
    }[limit.state];
    if (said) return said();
    const soon = when(limit.reset, ctx);
    if (!soon) return '';
    if (inRow) return soon;
    if (place === 'card') return t(limit.state === 'out' && !limit.restricted ? H.back : H.resets, { when: soon });
    const clock = AD.clock(limit.reset);
    return t(D.resetWhen, { when: soon === clock ? clock : `${clock} (${soon})` });
  }

  /** What a limit's bar is called and reads out: "5-hour limit", "62% left, resets in 40m". */
  function spoken(limit, ctx, place) {
    const unit = ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left;
    const number = limit.left === null ? '' : `${AD.model.shown(limit.left, ctx)}% ${unit}`;
    return { label: t(AD.copy.windows.gauge, { window: limit.name }), text: [number, timing(limit, ctx, place)].filter(Boolean).join(', ') };
  }

  // ---- One limit, as a bar ----------------------------------------------------------------------------

  const GATING = new Set(['session', 'weekly', 'model']);      // the limits auto-switch watches: their bars show its notch
  const unitOf = (ctx) => (ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left);

  /** A limit's value in words: "60% used" or "40% left", "Not started", "Locked by Claude", a count, or "—". */
  function valueOf(limit, ctx) {
    const W = AD.copy.windows;
    if (limit.state === 'locked' || limit.elsewhere) return AD.copy.row.lockedBy;
    if (limit.state === 'not_started') return limit.span ? t(W.value, { n: AD.model.shown(100, ctx), unit: unitOf(ctx) }) : W.notStarted;
    if (limit.state === 'amount') return t(W.amountLeft, { amount: limit.amount.toLocaleString('en-US') });
    if (limit.state === 'off') return W.notAvailable;
    if (ctx.loading || limit.left === null) return '—';
    return t(W.value, { n: AD.model.shown(limit.left, ctx), unit: unitOf(ctx) });
  }

  /** The line about a limit's reset: {text, tone, icon, title}, or null when there is nothing to say. `held`: no reset
   * brings the account back, so none is named. */
  function noteOf(limit, ctx, held) {
    const W = AD.copy.windows;
    if (ctx.loading || held) return null;
    if (limit.state === 'not_started') return limit.span ? { text: W.resetSince, title: t(W.resetSinceTip, { clock: AD.clock(limit.reset) }) } : { text: W.startsNext };
    if (limit.state === 'expected') return { text: W.expected };
    if (limit.state === 'resetting') return { text: W.resetting, icon: 'refresh', title: t(W.resettingTip, { clock: AD.clock(limit.reset) }) };
    if (limit.state === 'refilled') return { text: t(W.refilled, { clock: AD.clock(limit.at) }), tone: 'good', icon: 'spark' };
    if (limit.state === 'unknown') return { text: W.notReported };
    const left = limit.reset === null ? 0 : ctx.until(limit.reset);
    if (left <= 0 || !/^(live|out)$/.test(limit.state)) return null;
    const out = limit.state === 'out' && !limit.restricted;
    return { text: t(out ? W.backIn : W.resetsIn, { countdown: AD.countdown(left) }), tone: out ? 'bad' : left <= 3600 ? 'soon' : null, title: t(W.resetsAt, { clock: AD.clock(limit.reset) }) };
  }

  /** One limit of an account, the same wherever it stands: its name, its value in words, its bar, and the line about its
   * reset. Options: compact (the overview: the line stands beside the name), extra (one beyond the columns of its table: it
   * keeps its name under a column header), name (in place of its label). */
  function limit(item, account, ctx, { compact = false, extra = false, name = item.label } = {}) {
    const W = AD.copy.windows;
    const label = el('span', 'limit__label', item.fable ? el('span', { class: 'fable-mark', 'aria-hidden': 'true' }) : null, name);
    const classes = ['limit', compact && 'limit--compact', extra && 'limit--extra'];
    if (item.state === 'none') {                        // the provider gives this account no such limit
      const help = account.provider === 'codex' ? AD.copy.row.noLimitHelpCodex : AD.copy.row.noLimitHelp;
      return el('div', { class: [...classes, 'limit--placeholder'], key: item.id }, el('div', 'limit__head', label, el('span', { class: 'limit__note', title: help }, W.noSession)));
    }
    const known = !ctx.loading && item.left !== null;
    const out = known && (item.state === 'out' || item.state === 'locked');
    const tone = !known ? 'unknown' : out ? 'bad' : AD.model.tone(item.left);
    const said = noteOf(item, ctx, AD.model.held(account));
    const note = said ? el(compact ? 'span' : 'p', { class: 'limit__note', title: said.title, dataset: { tone: said.tone } }, said.icon ? icon(said.icon, { small: true }) : null, said.text) : null;
    const watches = account.provider === 'claude_cli' ? GATING.has(item.kind)
      : account.provider === 'codex' && !ctx.own && !ctx.away && ['session', 'weekly'].includes(item.kind) && !codexExcluded(account, ctx);
    const auto = watches ? ((ctx.state.providers || {})[account.provider] || {}).autoswitch : null;
    const notch = auto && auto.enabled && typeof auto.threshold === 'number' ? (ctx.display === 'used' ? auto.threshold : 100 - auto.threshold) : null;
    const aside = item.elsewhere ? el('p', { class: 'limit__aside', title: W.elsewhereTip }, icon('lock', { small: true }), W.elsewhere)
      : item.kind === 'session' && account.temporary_limit ? el('p', { class: 'limit__aside', title: W.temporaryTip }, icon('info', { small: true }), W.temporary) : null;
    return el('div', { class: classes, key: item.id, dataset: { tone: tone || null, state: item.state } },
      el('div', 'limit__head', compact ? el('span', 'limit__lead', label, note) : label, el('span', 'limit__value', valueOf(item, ctx))),
      meter(known ? AD.model.shown(item.left, ctx) : 0, { tone, out, resetting: /^(resetting|expected)$/.test(item.state), mark: notch, ...spoken({ ...item, name: item.name || name }, ctx, 'card') }),
      compact ? null : note, aside);
  }

  /** What a switch changes, for VoiceOver: "terminals", "Mac Studio’s terminals", "Codex on Mac Studio". */
  function target(account, ctx) {
    const R = AD.copy.row;
    const app = AD.copy.app[account.provider];
    if (account.provider === 'claude_cli') return ctx.linked ? t(R.terminalsOn, { mac: ctx.mac.name }) : R.terminals;
    return ctx.linked ? t(R.appOn, { app, mac: ctx.mac.name }) : app;
  }

  // ---- Where it can be done ---------------------------------------------------------------------------

  /** A Linked Mac's own view of an app whose accounts are the Main Mac's: what the deck's owner does isn't done here. */
  const borrowed = (account, ctx) => ctx.own && AD.model.SHARED.has(account.provider);

  /** Off, and why, for what is made in an app on the Mac you look at: "Do this on Mac Studio.". Null when it can be done. */
  const onlyThere = (provider, ctx) => (ctx.away && !AD.model.SHARED.has(provider) ? t(AD.copy.picker.doThere, { mac: ctx.mac.name }) : null);

  /** Why this Mac has no Switch for an account, when neither its place, its sign-in, a hold nor the list's header says it
   * already: {text, signIn: signing in again mends it}, or null. */
  function obstacle(account, ctx) {
    const R = AD.copy.row;
    if (toAccept(account, ctx)) return { text: addedOn(account, ctx) };                  // E4 (A18)
    if (account.active || account.saved === false || account.switchable || account.health === 'on_hold' || AD.model.signedOut(account, ctx)) return null;
    const covers = covering(ctx, account.provider);
    if (borrowed(account, ctx)) return account.lend_block && !ctx.linkDown && !(covers && covers.rows(account)) ? { text: account.lend_block } : null;
    if (account.place_text && !account.place) return covers && covers.rows(account) ? null : { text: account.place_text };       // it came here with a copied Mac
    if (account.owner === 'on_pc') return { text: R.onPC };
    if (LENT.has(account.place)) return null;                         // place_text says it
    if (account.owner === 'moved') return { text: R.moved };
    if (importing(account, ctx)) return { text: R.importing };
    return { text: account.provider === 'antigravity' ? R.missing : R.incomplete, signIn: true };
  }

  /** The reason that holds for every account of the list it can hold for: said once, over the list, and on no row (DESIGN
   * §0 point 28). On a Linked Mac's own view, what stops the whole app here: the server's `link.lend[app].why`, which every
   * account's `lend_block` then repeats (its sign-ins didn't work on this Mac; this Mac's accounts are to be reviewed
   * first). While the Main Mac can't be reached or a Mac must update, the line over the list says that (rows.js `notes`).
   * On a Mac whose data was copied: the accounts that came with the copy. {text, rows(account): it is that account's
   * reason}, or null when it covers no row besides the one in use. A row keeps a note only for what sets it apart. The
   * menu finds it the same way (menubar.py `_covering`). */
  function covering(ctx, app) {
    const all = AD.model.accounts(app, ctx.state);
    let found;
    if (ctx.own && AD.model.SHARED.has(app)) {
      const lend = ((ctx.mine.link || {}).lend || {})[app] || {};
      const blocked = all.filter((one) => one.lend_block);
      if (lend.pick || !lend.why || !blocked.length || blocked.some((one) => one.lend_block !== lend.why)) return null;
      found = { text: lend.why, rows: (account) => account.lend_block === lend.why };
    } else {
      const copied = [].concat((ctx.mine.link || {}).notice || []).find((one) => one && one.kind === 'copied');
      const mac = copied && copied.args && copied.args.mac;
      found = { text: mac ? t(AD.copy.list.copiedOff, { mac }) : AD.copy.list.copiedOffSome, rows: (account) => !!account.place_text && !account.place };
    }
    return all.some((one) => !one.active && found.rows(one)) ? found : null;
  }

  // E4: an account another Mac added waits for the owner at the Main Mac (SPEC §0A A18 point 1); the Mac that brought it
  // borrows it as any other.
  const toAccept = (account, ctx) => AD.model.waits(account) && !account.active && !borrowed(account, ctx);
  function addedOn(account, ctx) {
    const mac = ((ctx.mine.link || {}).macs || []).find((one) => one.ref === account.brought.mac);
    return mac ? t(AD.copy.row.addedOn, { mac: mac.name }) : AD.copy.row.addedOnSome;
  }

  // Claude Desktop turns the PC's sign-ins into its own when it is opened; until then there is nothing to do with one.
  function importing(account, ctx) {
    const waiting = ((ctx.state.move_import || {}).deferred || {}).count || 0;
    return waiting > 0 && account.provider === 'claude' && account.imported_from === 'pc' && account.saved !== false && !account.switchable && !account.active;
  }

  // ---- The detail: one account's at a time --------------------------------------------------------------

  let opened = null;                           // {id, view}: the account whose detail is open, and where

  // Another Mac: its detail is closed there. An id belongs to one app.
  const viewOf = (account, ctx) => `${ctx.mac.ref} ${account.provider}`;
  const isOpen = (account, ctx) => !!opened && opened.id === account.id && opened.view === viewOf(account, ctx);

  function toggle(account, ctx) {
    opened = isOpen(account, ctx) ? null : { id: account.id, view: viewOf(account, ctx) };
    AD.app.draw();
  }

  /** Open an account's detail, if it isn't; the page is drawn again. */
  function open(account, ctx) {
    if (!isOpen(account, ctx)) toggle(account, ctx);
  }

  /** The account's name: a click opens and closes its detail under its row. */
  function nameButton(account, ctx, className) {
    const open = isOpen(account, ctx);
    const name = label(account);
    return el('button', {
      type: 'button', class: className, 'aria-expanded': String(open), 'aria-controls': open ? 'detail' : null,
      'aria-label': `${name}, ${t(AD.copy.row.details, { label: name })}`, dataset: { keep: `name ${account.id}` },
      // Safari gives a clicked button no focus; the arrow keys go on from here.
      on: { click: (event) => { event.currentTarget.focus(); toggle(account, ctx); } },
    }, el('span', { class: 'name', title: name }, name), icon('chevron', { small: true, className: 'name__chevron' }));
  }

  // ---- What can be done with it --------------------------------------------------------------------------

  /** Its limit resets: {count, usable: one can be used now, doubt: one may have been used and the count isn't sure}. */
  function resetsOf(account, ctx) {
    const { available = 0, can_use: able = false, doubt = null } = account.resets || {};
    return { count: borrowed(account, ctx) || AD.model.signedOut(account, ctx) ? 0 : available || 0, usable: able && !doubt, doubt };
  }

  /** ↻ 2: the limit resets it holds. Opens the sheet to use one; when none can be used, the detail, which says why. */
  function chip(account, ctx) {
    const R = AD.copy.row;
    const { count, usable, doubt } = resetsOf(account, ctx);
    if (!count || doubt) return null;
    const resets = t(count === 1 ? R.resets : R.resetsMany, { n: count });
    const { provider, id } = account;
    return el('button', {
      type: 'button', class: 'chip num', title: resets, 'aria-label': t(AD.copy.row.resetsOn, { resets, label: label(account) }), disabled: ctx.off,
      on: { click: () => (usable ? AD.app.run('use-reset', { provider, ids: [id] }) : toggle(account, ctx)) },
    }, icon('reset', { small: true }), String(count));
  }

  const switchTo = (account, ctx) => AD.app.run(AD.model.way(account, ctx), { provider: account.provider, id: account.id });
  const signIn = (account) => AD.app.run('renew', { provider: account.provider, ids: [account.id] });
  const save = (account) => AD.app.run('save', { provider: account.provider, id: account.id });

  // Switching here needs the Main Mac's sign-in; a switch on the Mac you look at waits for the job that runs there.
  const cut = (account, ctx) => ctx.off || (borrowed(account, ctx) && ctx.linkDown) || (!!ctx.running && AD.model.way(account, ctx) === 'switch');

  /** A row's one button, the next sensible step: Save, Sign In… or Switch; null when there is none. `primary`: its Switch
   * is the blue one, for the account that would be picked next. */
  function act(account, ctx, { primary = false } = {}) {
    const R = AD.copy.row;
    const name = label(account);
    if (ctx.readOnly) return null;
    if (account.saved === false) return button(R.save, () => save(account), { disabled: ctx.off });
    if (account.active && account.provider === 'codex' && ctx.state.providers.codex.new_login === account.id) {
      return button(R.useNewLogin, () => AD.app.run('switch', { provider: 'codex', id: account.id }),
        { kind: 'primary', disabled: ctx.off || !!ctx.running });
    }
    const signedOut = AD.model.signedOut(account, ctx);
    if (signedOut || (obstacle(account, ctx) || {}).signIn) {
      // The Main Mac's sign-in is renewed where the deck is kept, and the picker marks that Mac; one that is this Mac's own
      // is signed in again here (SPEC §6.5: the new sign-in replaces the record here; DESIGN §0 point 28).
      if (borrowed(account, ctx) && account.place !== 'here') return null;
      const there = onlyThere(account.provider, ctx);
      return button(R.signIn, () => signIn(account), { disabled: ctx.off || !!there, title: there, label: t(R.signInSay, { label: name }) });
    }
    if (toAccept(account, ctx)) {                                      // E4: in place of Switch, never blue (A18)
      const there = ctx.away ? t(AD.copy.picker.doThere, { mac: ctx.mac.name }) : null;
      return button(AD.copy.needs.useItHere, () => ctx.action('link-accept', { provider: account.provider, ids: [account.id] }),
        { disabled: ctx.off || !!there, title: there, label: t(R.useItHereSay, { label: name }) });
    }
    const say = t(R.switchSay, { what: target(account, ctx), label: name });
    if (!AD.model.way(account, ctx)) return heldBack(account, ctx) ? button(R.switch, () => {}, { disabled: true, label: say }) : null;
    return button(R.switch, () => switchTo(account, ctx), { kind: primary && !cut(account, ctx) ? 'primary' : '', disabled: cut(account, ctx), label: say });
  }

  /** The line over the list says why this row can't move, and nothing of the row's own does (it isn't in use on another
   * Mac, nor signed out): the row keeps its Switch, off, and the list its width (DESIGN §0 point 28, F3; mock 60). */
  function heldBack(account, ctx) {
    if (account.active || account.in_use_on || LENT.has(account.place) || AD.model.signedOut(account, ctx)) return false;
    if (borrowed(account, ctx) && ctx.linkDown) return true;
    const covers = covering(ctx, account.provider);
    return !!covers && covers.rows(account);
  }

  const copyEmail = (account) => navigator.clipboard.writeText(account.email)
    .then(() => AD.toast(t(AD.copy.toast.copied, { what: maskEmail(account.email) }), 'good'));

  const codexExcluded = (account, ctx) => !ctx.away && !ctx.own && (ctx.mine.settings.codex_excluded || []).includes(account.id);

  function includeCodex(id, include) {
    const ids = new Set(AD.app.context.mine.settings.codex_excluded || []);
    if (include) ids.delete(id);
    else ids.add(id);
    return AD.api.settings({ codex_excluded: [...ids] });
  }

  /** What the menu and the detail both offer, as menu lines: Rename…, Leave Out of Auto-Switch, Remove…; null for what this
   * account doesn't have. */
  function deckActions(account, ctx) {
    const M = AD.copy.menu;
    const { provider, id } = account;
    return {
      rename: { text: M.rename, disabled: ctx.off, run: () => AD.app.run('rename', { provider, id }) },
      leaveOut: provider === 'codex' && !ctx.away && !ctx.own
        ? { text: codexExcluded(account, ctx) ? M.letUse : M.leaveOut, disabled: ctx.off, run: () => includeCodex(id, codexExcluded(account, ctx)) }
        : provider === 'claude_cli' ? { text: account.excluded ? M.letUse : M.leaveOut, disabled: ctx.off, run: () => ctx.action('cli-exclude', { id, excluded: !account.excluded }) } : null,
      remove: {
        text: account.active ? M.removeInUse : account.place === 'other' ? M.removeLent : M.remove, destructive: true,
        disabled: ctx.off || !!account.active || LENT.has(account.place), run: () => AD.app.run('remove', { provider, id }),
      },
    };
  }

  /** What the link adds to an account, E4's menu lines: [what is done with it here, what is about the deck it is in]. A '-'
   * in the list stands between the two. */
  function linkEntries(account, ctx) {
    const all = AD.macs ? AD.macs.entries(account, ctx) : [];
    const cut = all.includes('-') ? all.indexOf('-') : all.length;
    return [all.slice(0, cut), all.slice(cut + 1)];
  }

  function menu(anchor, account, ctx) {
    const M = AD.copy.menu;
    const { provider, id } = account;
    const details = { text: isOpen(account, ctx) ? M.hideDetails : M.showDetails, run: () => toggle(account, ctx) };
    const email = account.email ? { text: M.copyEmail, run: () => copyEmail(account) } : null;
    const [here, deck] = linkEntries(account, ctx);
    const change = AD.model.way(account, ctx) ? { text: M.switch, disabled: cut(account, ctx), run: () => switchTo(account, ctx) } : null;
    const groups = [[details]];
    if (account.saved === false) {
      groups.push([{ text: AD.copy.row.save, disabled: ctx.off, run: () => save(account) }], [email]);
    } else if (borrowed(account, ctx) || importing(account, ctx)) {
      // A borrowed account that is here is signed in again here, as its row's own button does once it is signed out: this
      // Mac may not know yet that the provider ended the sign-in (two-Macs re-check R2).
      const again = borrowed(account, ctx) && account.place === 'here' ? { text: M.signIn, disabled: ctx.off, run: () => signIn(account) } : null;
      groups.push([change, ...here, again], [email, ...deck]);
    } else {
      const { rename, leaveOut, remove } = deckActions(account, ctx);
      const { count, usable } = resetsOf(account, ctx);
      const there = onlyThere(provider, ctx);
      groups.push([
        change, ...here, leaveOut,
        count ? { text: M.useReset, disabled: ctx.off || !usable, run: () => AD.app.run('use-reset', { provider, ids: [id] }) } : null,
        LENT.has(account.place) ? null : { text: M.signIn, disabled: ctx.off || !!there, hint: there, run: () => signIn(account) },
      ], [rename, email, ...deck], [remove]);
    }
    const lines = groups.map((group) => group.filter(Boolean)).filter((group) => group.length);
    AD.menu.show(anchor, lines.flatMap((group, i) => (i ? ['-', ...group] : group)), { label: t(AD.copy.row.moreFor, { label: label(account) }) });
  }

  /** ⋯: everything that can be done with an account. */
  function more(account, ctx) {
    return button('', (event) => menu(event.currentTarget, account, ctx),
      { kind: 'icon', icon: 'ellipsis', haspopup: 'menu', label: t(AD.copy.row.moreFor, { label: label(account) }) });
  }

  AD.accounts = {
    label, when, day, timing, spoken, limit, valueOf, noteOf, unitOf, borrowed, onlyThere, obstacle, covering, importing,
    isOpen, open, nameButton, resetsOf, chip, act, save, deckActions, linkEntries, more, codexExcluded, includeCodex,
  };
})();
