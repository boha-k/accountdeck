/* AccountDeck 2 — what the card, the rows and the detail share about one account: its name, which opens the detail, the
 * words beside its limits, the chip of its limit resets, its one button and its ⋯ menu.
 * A button that opens somebody else's sheet runs a command by its name (AD.app.run). */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail } = AD.dom;
  const { t } = AD;

  // WORDS FOR THE COPY DECK: what copy.js has no text for yet, by the section they belong in. Used by the files of the
  // cards, the list and Needs you. They move to copy.js; then this object goes.
  const WORDS = {
    hero: { locked: 'locked by Claude' },
    row: {
      soon: 'in {countdown}', today: 'today', locked: 'locked', lockedBy: 'Locked by Claude', off: 'not available', amount: 'left',
      noLimitHelpCodex: 'OpenAI gives this account no 5-hour limit. Only its weekly limit applies.',
      importing: 'Open Claude Desktop once on this Mac to finish importing this account.',
      incomplete: 'Its sign-in is incomplete', missing: 'Its saved sign-in is missing',
      onPC: 'Still on the PC', moved: 'Moved to Mac',
      resetsOn: '{resets} on {label}',
      terminals: 'terminals', terminalsOn: '{mac}’s terminals', appOn: '{app} on {mac}',
    },
    detail: {
      times: '{title} ×{n}', refills: 'Refills {what}.', never: 'It doesn’t expire.',
      spent: '{used} of {limit} this month', spentOpen: '{used} this month', extraOn: 'On',
      extraHelp: 'Past a limit, Claude keeps working at API prices and charges this account.',
    },
    card: { onHold: '{label} · on hold' },
    // The tab's title, the browser's notifications, and VoiceOver.
    tab: { out: '{n} out', incident: 'Incident', more: '{message} (+{n} more)' },
    heard: {
      soon: '{label}’s {window} limit resets in {countdown}', resetting: '{label}’s {window} limit is resetting',
      refilled: '{label}’s {window} limit refilled',
    },
    needs: {
      at: 'at {clock}', and: '{names} and {last}', more: '{names} and {n} more',
      allOutOne: 'That’s in {countdown}. {resets} has a limit reset.',
      stoppedOneWait: '{name} needs you to type continue once a limit refills.',
      importOne: '1 account came from your PC', importOneDetail: '1 needs a look before it can be used.',
      removedTitle: 'This Mac was removed from the link',
      copiedTitle: 'This AccountDeck was copied from {mac}',
      copiedDetail: 'A sign-in works on one Mac at a time, so the ones from {mac} are off here. If {mac} still runs AccountDeck, link this Mac in Settings › Macs. If it’s gone, use them here.',
      useHere: 'Use Them Here…',
      relayDeletedThere: 'This link was deleted at the relay. Set linking up again on {main}, then unlink this Mac and link it again. Every account stays where it is.',
      claimedTitle: '{mac} says it has {names}',
      claimedOne: '{main} put its own sign-in for it away for 7 days. If that’s wrong, remove {mac} in Settings › Macs, and it comes back.',
      claimedMany: '{main} put its own sign-ins for them away for 7 days. If that’s wrong, remove {mac} in Settings › Macs, and they come back.',
    },
  };

  const NEAR = 6 * 3600;                       // a reset this near is a countdown, a later one a clock time
  const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const LENT = new Set(['other', 'moving', 'unknown']);  // places (accounts[].place) that leave this Mac without the sign-in

  // ---- Words ------------------------------------------------------------------------------------------

  const label = (account) => maskEmail(account.label);

  /** When something comes, in a few words: "in 40m" when it is near, else "Thu 09:00". Empty when it isn't known or over. */
  function when(at, ctx) {
    const left = at === null || at === undefined ? 0 : ctx.until(at);
    return left <= 0 ? '' : left <= NEAR ? t(WORDS.row.soon, { countdown: AD.countdown(left) }) : AD.clock(at);
  }

  /** The day something ends: "Tue", and "today" on the day itself. */
  function day(at, ctx) {
    const then = new Date(at * 1000);
    return then.toDateString() === new Date(ctx.now).toDateString() ? WORDS.row.today : DAYS[then.getDay()];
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
      locked: () => (inRow ? WORDS.row.locked : WORDS.hero.locked),
      none: () => R.noLimit,
      off: () => WORDS.row.off,
    }[limit.state];
    if (said) return said();
    const soon = when(limit.reset, ctx);
    if (!soon) return '';
    if (inRow) return soon;
    if (place === 'card') return t(limit.state === 'out' ? H.back : H.resets, { when: soon });
    const clock = AD.clock(limit.reset);
    return t(D.resetWhen, { when: soon === clock ? clock : `${clock} (${soon})` });
  }

  /** What a limit's bar is called and reads out: "5-hour limit", "62% left, resets in 40m". */
  function spoken(limit, ctx, place) {
    const unit = ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left;
    const number = limit.left === null ? '' : `${AD.model.shown(limit.left, ctx)}% ${unit}`;
    return { label: t(AD.copy.windows.gauge, { window: limit.name }), text: [number, timing(limit, ctx, place)].filter(Boolean).join(', ') };
  }

  /** What a switch changes, for VoiceOver: "terminals", "Mac Studio’s terminals", "Codex on Mac Studio". */
  function target(account, ctx) {
    const W = WORDS.row;
    const app = AD.copy.app[account.provider];
    if (account.provider === 'claude_cli') return ctx.linked ? t(W.terminalsOn, { mac: ctx.mac.name }) : W.terminals;
    return ctx.linked ? t(W.appOn, { app, mac: ctx.mac.name }) : app;
  }

  // ---- Where it can be done ---------------------------------------------------------------------------

  /** A Linked Mac's own view of an app whose accounts are the Main Mac's: what the deck's owner does isn't done here. */
  const borrowed = (account, ctx) => ctx.own && AD.model.SHARED.has(account.provider);

  /** Off, and why, for what is made in an app on the Mac you look at: "Do this on Mac Studio.". Null when it can be done. */
  const onlyThere = (provider, ctx) => (ctx.away && !AD.model.SHARED.has(provider) ? t(AD.copy.picker.doThere, { mac: ctx.mac.name }) : null);

  /** Why this Mac has no Switch for an account, when neither its place, its sign-in nor a hold says it already:
   * {text, signIn: signing in again mends it}, or null. */
  function obstacle(account, ctx) {
    const W = WORDS.row;
    if (account.active || account.saved === false || account.switchable || account.health === 'on_hold' || AD.model.signedOut(account, ctx)) return null;
    if (borrowed(account, ctx)) return account.lend_block ? { text: account.lend_block } : null;
    if (account.owner === 'on_pc') return { text: W.onPC };
    if (LENT.has(account.place)) return null;                         // place_text says it
    if (account.owner === 'moved') return { text: W.moved };
    if (importing(account, ctx)) return { text: W.importing };
    return { text: account.provider === 'antigravity' ? W.missing : W.incomplete, signIn: true };
  }

  // Claude Desktop turns the PC's sign-ins into its own when it is opened; until then there is nothing to do with one.
  function importing(account, ctx) {
    const waiting = ((ctx.state.move_import || {}).deferred || {}).count || 0;
    return waiting > 0 && account.provider === 'claude' && account.imported_from === 'pc' && account.saved !== false && !account.switchable && !account.active;
  }

  // ---- The detail: one account's at a time --------------------------------------------------------------

  let opened = null;                           // {id, view}: the account whose detail is open, and where

  // Another app, another Mac: its detail is closed there.
  const viewOf = (ctx) => `${ctx.mac.ref} ${ctx.app}`;
  const isOpen = (account, ctx) => !!opened && opened.id === account.id && opened.view === viewOf(ctx);

  function toggle(account, ctx) {
    opened = isOpen(account, ctx) ? null : { id: account.id, view: viewOf(ctx) };
    AD.app.draw();
  }

  /** The account's name: a click opens and closes its detail. The same button on the card and in a row, so it keeps the
   * focus when the account moves from one to the other. */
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
      type: 'button', class: 'chip num', title: resets, 'aria-label': t(WORDS.row.resetsOn, { resets, label: label(account) }), disabled: ctx.off,
      on: { click: () => (usable ? AD.app.run('use-reset', { provider, ids: [id] }) : toggle(account, ctx)) },
    }, icon('reset', { small: true }), String(count));
  }

  const switchTo = (account, ctx) => AD.app.run(AD.model.way(account, ctx), { provider: account.provider, id: account.id });
  const signIn = (account) => AD.app.run('renew', { provider: account.provider, ids: [account.id] });
  const save = (account) => AD.app.run('save', { provider: account.provider, id: account.id });

  // Switching here needs the Main Mac's sign-in.
  const cut = (account, ctx) => ctx.off || (borrowed(account, ctx) && ctx.linkDown);

  /** A row's one button, the next sensible step: Save, Sign In… or Switch; null when there is none. */
  function act(account, ctx) {
    const R = AD.copy.row;
    const name = label(account);
    if (ctx.readOnly) return null;
    if (account.saved === false) return button(R.save, () => save(account), { disabled: ctx.off });
    const signedOut = AD.model.signedOut(account, ctx);
    if (signedOut || (obstacle(account, ctx) || {}).signIn) {
      if (borrowed(account, ctx)) return null;                        // renewed where the deck is kept: the picker marks that Mac
      const there = onlyThere(account.provider, ctx);
      return button(R.signIn, () => signIn(account), { disabled: ctx.off || !!there, title: there, label: t(R.signInSay, { label: name }) });
    }
    if (!AD.model.way(account, ctx)) return null;
    return button(R.switch, () => switchTo(account, ctx), { disabled: cut(account, ctx), label: t(R.switchSay, { what: target(account, ctx), label: name }) });
  }

  const copyEmail = (account) => navigator.clipboard.writeText(account.email)
    .then(() => AD.toast(t(AD.copy.toast.copied, { what: maskEmail(account.email) }), 'good'));

  /** What the menu and the detail both offer, as menu lines: Rename…, Leave Out of Auto-Switch, Remove…; null for what this
   * account doesn't have. */
  function deckActions(account, ctx) {
    const M = AD.copy.menu;
    const { provider, id } = account;
    return {
      rename: { text: M.rename, disabled: ctx.off, run: () => AD.app.run('rename', { provider, id }) },
      leaveOut: provider !== 'claude_cli' ? null
        : { text: account.excluded ? M.letUse : M.leaveOut, disabled: ctx.off, run: () => ctx.action('cli-exclude', { id, excluded: !account.excluded }) },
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
      groups.push([change, ...here], [email, ...deck]);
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

  AD.accounts = { WORDS, label, when, day, timing, spoken, borrowed, onlyThere, obstacle, importing, isOpen, nameButton, resetsOf, chip, act, save, deckActions, linkEntries, more };
})();
