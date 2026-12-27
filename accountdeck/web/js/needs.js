/* AccountDeck 2 — what needs you: the server's list (accountdeck/needs.py), in words, as banners over the accounts.
 * The server gathers, merges, orders and counts; nothing is added, sorted or counted here. This file knows what each kind
 * says, what its buttons are called and what they do. A value that isn't known takes its sentence with it, and a kind
 * this page doesn't know speaks in the server's own words. Two things stand elsewhere on the page, never twice: a demo
 * and safe mode in the strip over it (frame.js), the Claude Code sign-ins that are due in their card (overview.js). */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail } = AD.dom;
  const { t } = AD;

  const N = AD.copy.needs;
  const NOTE = AD.copy.notify;
  const DAY = 86400;
  const AGAIN_MS = 60000;                      // VoiceOver hears about the same item at most once a minute

  // ---- Sentences --------------------------------------------------------------------------------------------

  /** A text with its values filled in, or null when one of them isn't known. */
  function say(text, values) {
    const known = (name) => values[name] !== null && values[name] !== undefined && values[name] !== '';
    return (text.match(/\{\w+\}/g) || []).every((name) => known(name.slice(1, -1))) ? t(text, values) : null;
  }

  /** As much of a text as can be said: the sentences whose values are all known. */
  const tell = (text, values) => (text.match(/[^.]+\.?/g) || []).map((sentence) => say(sentence.trim(), values)).filter(Boolean).join(' ');

  /** A text of the server's as [title, detail]: its first sentence, without the full stop, and the rest. */
  function split(text) {
    const [, first, rest] = /^(.*?[.!?…])\s+(\p{Lu}.*)$/su.exec(text || '') || [null, text || '', null];
    return [first.replace(/\.$/, ''), rest];
  }

  /** "Alpha", "Alpha and Theta", "Alpha, Beta and Theta"; of a long list the first three, and how many more. */
  function together(names) {
    const all = (names || []).filter(Boolean);
    if (all.length < 2) return all[0] || null;
    return all.length > 4 ? t(N.more, { names: all.slice(0, 3).join(', '), n: all.length - 3 }) : t(N.and, { names: all.slice(0, -1).join(', '), last: all[all.length - 1] });
  }

  const labels = (accounts) => together((accounts || []).map((account) => account.label));
  const plural = (n, one, many) => (n === 1 ? one : many);
  // The deck's sentences about Claude Desktop, or about the terminals, said of another app.
  const about = (text, app) => text.replace(/Claude (Desktop|Code)/, app);
  // "at 14:20" in a sentence that also takes "Thu 09:00".
  const back = (at, ctx) => (!at ? null : Math.abs(at - ctx.now / 1000) <= DAY ? t(N.at, { clock: AD.clock(at) }) : AD.clock(at));
  const clock = (at) => (at ? AD.clock(at) : null);
  const ago = (at, ctx) => (at ? AD.age(ctx.now / 1000 - at) : null);
  const countdown = (at, ctx) => (at && ctx.until(at) > 0 ? AD.countdown(ctx.until(at)) : null);
  /** The time of a forecast, which is no appointment: to the half hour. */
  const around = (at) => (at ? AD.clock(Math.round(at / 1800) * 1800) : null);

  // ---- What each kind says: [title, detail] -------------------------------------------------------------------

  const app = (item) => AD.copy.app[item.provider] || null;

  /** Whether the Mac you sit at added this account: its row's `brought.mac` is a Mac's ref, set against this Mac's own,
   * never a name. */
  function broughtHere(provider, id, ctx) {
    const row = ctx.state && AD.model.accounts(provider, ctx.state).find((one) => one.id === id);
    return !!(row && row.brought && ctx.me.ref && row.brought.mac === ctx.me.ref);
  }

  // One incident can be about both Claude apps.
  function hit({ args, provider }) {
    const apps = args.providers && args.providers.length ? args.providers : [provider];
    return apps.length > 1 ? AD.copy.app.bothClaude : AD.copy.app[apps[0]];
  }

  const SAYS = {
    keychain: () => [N.keychainTitle, N.keychainDetail],
    copied: ({ args }) => {
      // What couldn't be signed out there may still be in use on the other Mac too.
      const still = (args.signed_in || []).map((name) => say(N.stillSignedIn, { app: AD.copy.app[name] }));
      return [say(N.copiedTitle, args), [tell(N.copiedDetail, args), ...still].filter(Boolean).join(' ')];
    },
    recover: (item) => {
      const { from, to, title, text, reason } = item.args;
      // Only agy's sign-in is the owner's choice; the other apps get back the one they had.
      const detail = say(item.provider === 'antigravity' ? about(N.recoverDetail, app(item)) : N.recoverOne, { app: app(item), from, to });
      return [(detail ? null : title) || N.recoverTitle, [detail || text, reason].filter(Boolean).join(' ')];
    },
    all_out: ({ args }, ctx) => {
      const resets = args.resets || [];
      const title = say(N.allOutTitle, { label: args.label, when: back(args.at, ctx) });
      if (!title) return [AD.copy.toolbar.allOut, null];
      return [title, tell(plural(resets.length, N.allOutOne, N.allOutDetail), { countdown: countdown(args.at, ctx), resets: labels(resets) })];
    },
    switch_failed: (item) => {
      const { label, in_use: before, reason } = item.args;
      return [say(NOTE.switchFailed[0], { app: app(item), label }), before && reason ? t(NOTE.switchFailed[1], { reason, before }) : reason];
    },
    self_protect: () => [N.selfProtectTitle, N.selfProtectDetail],
    stuck: () => [N.stuckTitle, N.stuckDetail],
    damaged: ({ args }) => [N.damagedTitle, args.has_backup ? N.damagedDetail : null],
    health: ({ args }) => { const [check = {}] = args.checks || []; return [N.healthTitle, [check.text, check.action].filter(Boolean).join(' ')]; },

    link_down: ({ args }, ctx) => [say(N.linkDownTitle, args), tell(N.linkDownDetail, { ...args, clock: clock(args.heard_at), age: ago(args.heard_at, ctx) })],
    // On a Linked Mac that looks at its Main Mac, the other one of the two is the Mac you look at: it shows here again
    // after the update. In this Mac's own list (DESIGN §0 point 25) it says why, as the Main Mac's list does.
    link_version: ({ args }, ctx) => [say(N.versionTitle, args), tell(ctx.me.role === 'linked' && ctx.away && [args.mac, args.other].includes(ctx.me.name) ? N.versionDetail : N.versionDetailMain, args)],
    signed_out: (item) => {
      const { n, accounts = [] } = item.args;
      const terminals = item.provider === 'claude_cli';
      const values = { n, app: app(item), names: labels(accounts), label: (accounts[0] || {}).label };
      return n === 1 ? [say(N.signedOutTitle, values), say(terminals ? N.signedOutDetail : N.signedOutApp, values)]
        : [say(N.signedOutMany, values), say(terminals ? N.signedOutManyDetail : N.signedOutManyApp, values)];
    },
    signins_end: ({ args }, ctx) => {
      const ends = (args.accounts || []).map(({ label, ends_at: at }) => (at ? `${label} ${AD.accounts.day(at, ctx)}` : label));
      const [first = {}] = args.accounts || [];
      if (args.n === 1) return [say(N.endsTitle, { label: first.label, when: first.ends_at ? AD.accounts.day(first.ends_at, ctx) : null }), N.endsDetail];
      return [say(N.batchTitle, args), say(N.batchDetail, { names: ends.length > 5 ? t(N.more, { names: ends.slice(0, 4).join(', '), n: ends.length - 4 }) : ends.join(', ') })];
    },
    reconfirm: ({ args }) => [say(N.reconfirmTitle, args), args.text],
    runway: ({ args }) => {
      const reset = args.reset_at ? [AD.clock(args.reset_at), args.reset_label ? `(${args.reset_label})` : null].filter(Boolean).join(' ') : null;
      return [N.runwayTitle, tell(N.runwayDetail, { when: around(args.runs_out_at), reset })];
    },
    stopped: ({ args }) => {
      const names = [...new Set((args.sessions || []).map(({ name, project }) => project || name))];
      if (args.n === 1) return [N.stoppedOne, say(args.wait ? N.stoppedOneWait : N.stoppedOneDetail, { name: names[0] })];
      return [say(N.stoppedTitle, args), say(args.wait ? N.stoppedWait : N.stoppedDetail, { names: together(names) })];
    },
    outage: (item) => [say(N.outageTitle, { app: hit(item) }), N.outageDetail],
    stale: ({ args, provider }, ctx) => [say(N.staleTitle, { age: ago(args.at, ctx) }), provider === 'codex' ? N.staleDetail.replace('Anthropic', 'OpenAI') : N.staleDetail],
    agy_missing: ({ args }) => [say(N.agyMissingTitle, args), N.agyMissingDetail],
    agy_store: () => [N.agyStoreTitle, N.agyStoreDetail],
    link_keys: ({ args }) => [say(N.keysTitle, args), tell(N.keysDetail, args)],
    relay_lost: ({ args }) => [N.relayLostTitle,
      args.deleted ? (args.main ? t(N.relayDeletedThere, args) : N.relayDeleted) : args.main ? t(N.relayLostThere, args) : N.relayLostDetail],
    // Read on the Mac it names (its key holds that Mac's ref), it can't tell the owner to remove the Mac they sit at.
    // Made in a goodbye (`left`), it stands after that Mac has gone: no Mac to remove is named (§0A A36 point 2). Where
    // the Main Mac had no sign-in of its own to put away (`away: false`, keyed `claimed:unlent:`), it says there is no
    // record of lending it, never that one was put away (§0A A38 point 4), as its alert does.
    claimed: ({ args, key }, ctx) => {
      const values = { ...args, main: args.main || ctx.main, names: together(args.labels), label: (args.labels || [])[0] };
      const n = (args.labels || []).length;
      if (args.left) {
        const gone = args.away === false ? plural(n, N.claimedNoneLeft, N.claimedNoneLeftMany) : plural(n, N.claimedLeft, N.claimedLeftMany);
        return [say(N.claimedTitle, values), tell(gone, values)];
      }
      const here = !!ctx.me.ref && String(key || '').split(':').includes(ctx.me.ref);
      const detail = args.away === false ? (here ? plural(n, N.claimedNoneHere, N.claimedNoneHereMany) : plural(n, N.claimedNone, N.claimedNoneMany))
        : here ? plural(n, N.claimedHere, N.claimedHereMany) : plural(n, N.claimedOne, N.claimedMany);
      return [say(N.claimedTitle, values), tell(detail, values), here];
    },
    // Whose account it is, by the e-mail its proof showed: never by its label alone, which the other Mac chose. Read on
    // the Mac that added it, the detail is only what the Add sheet said there (DESIGN §0 point 22): its buttons are off.
    added: ({ args, provider, account }, ctx) => [t(N.addedTitle, { mac: args.mac || N.someMac, email: args.email || N.someAccount }),
      broughtHere(provider, account, ctx) ? t(AD.copy.signin.addedWaits, { main: ctx.main }) : tell(N.addedDetail, args),
      broughtHere(provider, account, ctx)],
    unusable: (item) => {
      const { from: main, to: mac, label } = item.args;
      return [say(N.unusableTitle, { app: app(item), main, mac }), tell(N.unusableDetail, { label, main })];
    },
    keeping: (item) => {
      // A borrowed account that has to be left, and nothing takes its place: why that is, then what goes on here.
      const { label, main, reachable, why, leave, pays } = item.args;
      const [title, detail] = pays ? [N.keepingPaysTitle, N.keepingPaysDetail]
        : leave === 'out' ? [N.keepingOutTitle, N.keepingNoneDetail]
          : leave === 'login' ? [N.keepingLoginTitle, N.keepingNoneDetail] : [N.keepingTitle, N.keepingDetail];
      const then = say(about(detail.replace('{why} ', ''), app(item) || AD.copy.app.claude_cli), { label });
      return [say(title, { label }), [reachable ? why : say(N.keepingAway, { main }), then].filter(Boolean).join(' ')];
    },
    move_unknown: ({ args }) => [say(N.unknownTitle, args), tell(N.unknownDetail, { ...args, clock: clock(args.heard_at) })],
    mac_quiet: ({ args }, ctx) => [say(N.quietTitle, { mac: args.mac, n: args.heard_at ? Math.floor((ctx.now / 1000 - args.heard_at) / DAY) : null }), tell(N.quietDetail, { mac: args.mac, names: together(args.names) })],
    job_failed: ({ args }) => split(args.text),

    switching: (item) => {
      const { label, phase, sessions = [], text } = item.args;
      if (item.provider === 'claude' && phase === 'waiting_idle') return [say(N.waitingTitle, { label }), say(N.waitingDetail, { session: (sessions[0] || {}).name })];
      if (item.provider === 'codex' && phase === 'waiting_idle' && sessions.length) {
        return [say(N.codexWaiting, { label }), [text, together(sessions.map((one) => one.name))].join(' ')];
      }
      const step = item.provider === 'claude' ? N.runningSteps[phase] : null;
      return [say(N.runningTitle, { app: app(item), label }), (step && say(step, { label })) || text];
    },
    adding: (item, ctx) => {
      const left = countdown(item.args.expires_at, ctx);
      return [say(N.addingTitle, { app: app(item) }), t(left ? N.addingDetail : N.addingDetail.replace(' within {countdown}', ''), { countdown: left })];
    },
    job: ({ args }) => split(args.text),
    request: ({ args }) => [say(N.requestTitle, args), args.late ? say(N.requestLate, args) : say(N.requestDetail, { what: args.what, clock: clock(args.since) })],
    delivery: ({ args }) => [say(N.deliveryTitle, args), tell(N.deliveryDetail, args)],

    use_it: ({ args }, ctx) => [say(N.useItTitle, { ...args, countdown: countdown(args.at, ctx) }), N.useItDetail],
    suggest_switch: ({ args }) => [say(N.suggestTitle, args), tell(N.suggestDetail, args)],
    paused: ({ args }) => [N.pausedTitle, tell(N.pausedDetail, { clock: clock(args.at) })],
    degraded: (item) => [say(N.degradedTitle, { app: hit(item) }), N.degradedDetail],
    pc_import: ({ args }) => [args.n ? say(plural(args.n, N.importOne, N.importTitle), args) : args.text, args.m ? say(plural(args.m, N.importOneDetail, N.importDetail), args) : null],
    link_review: ({ args, actions }) => (actions.length ? [say(N.mergeTitle, args), N.mergeDetail] : [say(N.mergeTitleThere, args), N.mergeDetailThere]),
    recall: ({ args }) => [say(N.recallTitle, args), N.recallDetail],
    by_hand: ({ args }) => [say(N.byHandTitle, args), args.have === true ? say(N.byHandHave, args) : args.have === false ? say(N.byHandNew, args) : null],
    swap: ({ args }) => [say(NOTE.swapped[0], args), say(NOTE.swapped[1], args)],
    restored: ({ args }) => {
      const [label, ...more] = args.labels || [];
      const asks = (args.signin || []).filter(Boolean);                 // what asks for a sign-in: the copy's was out of date
      if (!label && !asks.length && args.text) return split(args.text); // "those old sign-ins" says nothing without them
      // What was put away first, then what asks; a list that is empty says nothing.
      // One account with no Mac known for it reads as the alert does: "which has moved since" (DESIGN §0 point 27).
      const away = !label ? null : more.length ? tell(N.restoredSeveral, { names: together(args.labels) })
        : say(args.other ? N.restoredDetail : N.restoredMoved, { label, other: args.other });
      const signin = asks.length > 1 ? say(N.restoredSigninSeveral, { names: together(asks) }) : asks.length ? say(N.restoredSignin, { label: asks[0] }) : null;
      return [say(N.restoredTitle, args), [away, signin].filter(Boolean).join(' ') || null];
    },
    removed: ({ args }) => [args.main ? t(N.removedTitle, args) : N.removedHere, N.removedDetail],
    slowed: ({ args }) => [say(args.main ? N.slowedTitle : N.slowedOthers, { main: args.main, clock: clock(args.until) }), N.slowedDetail],
    demo: () => [N.demoTitle, N.demoDetail],
    safe_mode: () => [N.safeTitle, N.safeDetail],

    switched: (item) => [say(N.switchedTitle, { app: app(item), label: item.args.label }), item.args.text],
    linked: () => split(AD.copy.link.done),
  };

  const ICONS = {
    signed_out: 'key', link_keys: 'key', by_hand: 'key',
    signins_end: 'clock', runway: 'clock', stale: 'clock', move_unknown: 'clock', delivery: 'clock', slowed: 'clock',
    link_down: 'unlink', relay_lost: 'unlink', mac_quiet: 'unlink', removed: 'unlink', link_version: 'down',
  };
  const BY_LEVEL = { bad: 'alert', warn: 'warning', info: 'info', good: 'check' };

  /** What an item says: {icon, waits, title, detail}; null when there is nothing to say. Used for the line, for the card
   * of the app it is about, and for VoiceOver. */
  function words(item, ctx) {
    const own = AD.frame.own(item);            // what the page knows by itself, and read-only
    if (own) return own;
    const given = { ...item, args: item.args || {}, actions: item.actions || [] };
    const { title: theirs, text } = given.args;
    const said = SAYS[item.kind] ? SAYS[item.kind](given, ctx) : [];
    const [title, detail, where] = said[0] ? said : theirs ? [theirs, text] : split(text);
    if (!title) return null;
    return {
      icon: ICONS[item.kind] || BY_LEVEL[item.level] || 'info', waits: item.level === 'wait' && !ICONS[item.kind],
      title: maskEmail(title), detail: maskEmail(detail) || null, where: !!where,       // `where`: its words say where to act
    };
  }

  // ---- Buttons -------------------------------------------------------------------------------------------------

  const BUTTONS = {
    sign_in: 'signInAgain', renew: 'renew', cancel: 'cancel', finish: 'finish', switch: 'switch', switch_now: 'switchNow', undo: 'undo',
    use_reset: 'useReset', recover: 'recover', check_again: 'checkAgain', resume: 'resume', status_page: 'statusPage', try_again: 'tryAgain',
    dismiss: 'dismiss', hide: 'hide', diagnostics: 'diagnostics', update: 'update', review: 'review', forget: 'forget',
    open_settings: 'openMacs', relay_again: 'relayAgain', use_here: 'useHere', accept: 'useItHere',
  };

  function named({ id }, item) {
    if (id === 'renew') return item.args.n === 1 ? N.renewOne : t(N.renew, { n: item.args.n });
    if (id === 'give_back') return AD.copy.hero.giveBack;
    if (id === 'stop') return AD.copy.settings.stop;
    if (id === 'join') return AD.copy.settings.joinDo;
    if (id === 'remove') return AD.copy.menu.remove;
    return N[BUTTONS[id]] || null;
  }

  // Why a button is off: false, true, or the reason. `where` says who can press it: anybody, only someone at the Mac the
  // list is about ('there'), or you, because it acts on the Mac you sit at ('here').
  function off({ where }, ctx) {
    if (ctx.connection !== 'ok' || ctx.readOnly) return true;
    if (where === 'there' && ctx.away) return t(AD.copy.picker.doThere, { mac: ctx.mac.name });
    return where === 'here' ? false : ctx.off;
  }

  function press({ type, name, args, where }, ctx) {
    const here = ctx.away && where === 'here';
    if (name === 'link-give-back') return AD.app.run('give-back', args);      // E4: it may ask first (58, 59)
    if (type === 'action') return ctx.action(name, args, here ? { here } : undefined);
    if (type === 'settings') return AD.api.settings(args);
    return type === 'pane' ? AD.app.run('settings', name) : AD.app.run(name, here ? { ...args, here } : args);
  }

  function act(action, item, ctx, where) {
    const text = named(action, item);
    if (!text) return null;
    if (action.type === 'url') {
      return el('a', { class: 'btn', key: action.id, href: action.args.url, target: '_blank', rel: 'noopener noreferrer' }, icon('external', { small: true }), text);
    }
    const why = off(action, ctx);
    const reason = typeof why === 'string' ? why : null;
    const bare = action.id === 'dismiss';
    // A ✕ that can't be pressed here isn't drawn: greyed, it has no words to say where it works, and the item's line says
    // it (DESIGN §0 point 25). A button with words stays, drawn off.
    if (bare && why) return null;
    // Nor is one that works only on the other Mac when the item's words say where to go (DESIGN §0 point 28).
    if (where && reason) return null;
    return button(bare ? '' : text, () => press(action, ctx), {
      key: action.id, kind: bare ? 'icon' : action.primary && !reason ? 'primary' : '', icon: bare ? 'x' : null,
      label: bare ? text : null, title: reason || (bare ? text : null), disabled: !!why,
    });
  }

  /** Press the button `id` of the item `key`, as a click on it would: for what opens the window to do just that. False
   * when the item has gone, or its button is off. */
  function pressNow(key, id) {
    const ctx = AD.app.context;
    const item = ctx && ctx.needs.items.find((one) => one.key === key);
    const action = item && (item.actions || []).find((one) => one.id === id);
    return action && !off(action, ctx) ? press(action, ctx) : false;
  }

  // ---- The list --------------------------------------------------------------------------------------------------

  // A sign-in that is open in its own sheet is said there.
  const inSheet = (item) => item.kind === 'adding' && AD.sheet.view === `add ${item.provider}`;
  // Said elsewhere on the page: in the strip over it, or by the Sign-ins due card.
  const elsewhere = (item, ctx) => AD.frame.inStrip(item) || (!!AD.overview && AD.overview.takes(item, ctx));

  /** The buttons of an item, as its banner has them. */
  function buttons(item, ctx) {
    const said = words(item, ctx) || {};
    return (item.actions || []).map((action) => act(action, item, ctx, said.where));
  }

  function draw(ctx) {
    const lines = ctx.needs.items.filter((item) => !inSheet(item) && !elsewhere(item, ctx)).map((item) => {
      const said = words(item, ctx);
      if (!said) return null;
      // A button that works only on the other Mac says so in a line of its own, never only as a tooltip (review M6).
      const there = said.where ? null : (item.actions || []).map((action) => off(action, ctx)).find((why) => typeof why === 'string') || null;
      return AD.frame.need({ key: item.key, level: item.level, ...said, there, actions: (item.actions || []).map((action) => act(action, item, ctx, said.where)) });
    }).filter(Boolean);
    return lines.length ? el('section', { class: 'stack banners', 'aria-label': N.region }, lines) : null;
  }

  AD.app.view('needs', { name: 'Needs you', draw });

  // The one thing that is worth the line under the Mac's name in words of its own.
  AD.app.view('line', {
    name: 'the line for all accounts out', when: (ctx) => ctx.needs.items.some((item) => item.kind === 'all_out'),
    draw: () => ({ text: AD.copy.toolbar.allOut, tone: 'bad', icon: 'alert' }),
  });

  // What is new in the list is said aloud, politely; a bad item says itself (role="alert").
  let heard = null;                            // {mac, known: the items on the page}
  const saidAt = new Map();                    // item → when VoiceOver last heard about it
  AD.app.watch('saying what is new', (ctx) => {
    if (!ctx.state || ctx.device) return;
    const now = new Map(ctx.needs.items.map((item) => [`${item.kind} ${item.key}`, item]));
    if (heard && heard.mac === ctx.mac.ref) {
      for (const [id, item] of now) {
        if (item.level === 'bad' || heard.known.has(id) || inSheet(item) || ctx.now - (saidAt.get(id) || -Infinity) < AGAIN_MS) continue;
        saidAt.set(id, ctx.now);
        AD.dom.announce((words(item, ctx) || {}).title);
      }
    }
    heard = { mac: ctx.mac.ref, known: new Set(now.keys()) };
  });

  AD.needs = { draw, words, buttons, around, press: pressNow };
})();
