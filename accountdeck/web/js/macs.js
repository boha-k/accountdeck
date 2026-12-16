/* AccountDeck 2 — more than one Mac: the picker at the top right, and what the link adds to an account: when it goes back,
 * the buttons that move it from one Mac to the other, and their questions.
 * A sign-in is on one Mac at a time. In a Linked Mac's own view the accounts are the Main Mac's: Switch brings one here,
 * Give Back returns it. Where an account is (`place`) and what can be done with it (`link_actions`) is the server's word. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail: mask } = AD.dom;
  const { swap, steps, callout, waiting, account, offHere } = AD.parts;
  const { t } = AD;

  // ---- The picker -----------------------------------------------------------------------------------

  // What stands after a Mac's name. One that can't be reached has no count: what needs you there can't be done now. In a
  // version gap "Update needed" stands by the Mac that must update, which may be this one (review M4).
  const late = (mac, ctx) => !!ctx.behind && ctx.behind.ref === mac.ref;
  const word = (mac, ctx) => (late(mac, ctx) ? AD.copy.picker.old : mac.this ? AD.copy.picker.thisMac : mac.state === 'offline' ? AD.copy.picker.offline : null);

  /** A Mac's count, as the picker shows it and the line under the name of a Linked Mac seen from the Main Mac. One thing
   * is one number (DESIGN §0 point 27): while another Mac's list is shown and the line under its name counts it, what
   * stands in that list and in this Mac's own (the same key, as `link_version` in a version gap) is not counted again in
   * this Mac's count. The levels counted are the server's (bad and warn, needs.COUNTED). */
  function asks(mac, ctx) {
    if (!mac.this && mac.state !== 'ok') return 0;
    if (!mac.this || ctx.mac.this || ctx.device || !ctx.mine || !(AD.frame.line(ctx) || {}).count) return mac.needs;
    const counted = (item) => item.level === 'bad' || item.level === 'warn';
    const shown = new Set(ctx.needs.items.filter(counted).map((item) => item.key));
    const again = ((ctx.mine.needs || {}).items || []).filter((item) => counted(item) && shown.has(item.key)).length;
    return Math.max(0, mac.needs - again);
  }

  const count = (n) => (n ? el('span', { class: 'count', 'aria-hidden': 'true' }, String(n)) : null);

  function say(mac, ctx) {
    const P = AD.copy.picker;
    const n = asks(mac, ctx);
    // What needs you on this Mac is here, not "there" (DESIGN §0 point 28, F8): the toolbar's words.
    const T = AD.copy.toolbar;
    const needs = n === 1 ? (mac.this ? T.one : P.sayNeedsOne) : t(mac.this ? T.many : P.sayNeeds, { n });
    return [mac.this ? t(P.sayThis, { mac: mac.name }) : mac.name, mac.this && !late(mac, ctx) ? null : word(mac, ctx), n ? needs : null].filter(Boolean).join(', ');
  }

  const marked = (mac, ctx) => (word(mac, ctx) ? el('span', { class: ['picker__word', (!mac.this || late(mac, ctx)) && 'tone-warn'] }, word(mac, ctx)) : null);

  function segment(mac, i, ctx) {
    const on = mac.ref === ctx.mac.ref;
    return el('button', {
      type: 'button', role: 'radio', class: 'picker__mac', key: mac.ref, title: `⌥⌘${i + 1}`, 'aria-checked': String(on), tabindex: on ? '0' : '-1', 'aria-label': say(mac, ctx),
      on: { click: () => AD.app.look(mac.ref), keydown: (event) => step(event, ctx) },
    }, icon(mac.kind), el('span', { class: 'name', title: mac.name }, mac.name), marked(mac, ctx), on ? null : count(asks(mac, ctx)));
  }

  function step(event, ctx) {
    const by = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!by || event.metaKey || event.altKey || event.ctrlKey) return;
    event.preventDefault();
    const at = ctx.macs.findIndex((mac) => mac.ref === ctx.mac.ref);
    AD.app.look(ctx.macs[(at + by + ctx.macs.length) % ctx.macs.length].ref);
  }

  // From four Macs on, for three in a narrow window, and wherever the segments can't show every word whole: one button
  // with a menu. Its word stands whole; its name is the one thing that may end in an ellipsis. Its count is about the
  // other Macs. In its menu every name and word stands whole: a long name wraps there (DESIGN §0 point 26).
  function popup(ctx) {
    const P = AD.copy.picker;
    const { mac, macs } = ctx;
    const elsewhere = macs.filter((one) => one.ref !== mac.ref).reduce((sum, one) => sum + asks(one, ctx), 0);
    const others = !elsewhere ? null : elsewhere === 1 ? P.elsewhereOne : t(P.elsewhere, { n: elsewhere });
    const entries = () => macs.map((one, i) => ({
      text: one.name, word: word(one, ctx), icon: one.kind, radio: true, checked: one.ref === mac.ref, hint: `⌥⌘${i + 1}`,
      count: one.ref === mac.ref ? 0 : asks(one, ctx), say: say(one, ctx), run: () => { AD.app.look(one.ref); },
    }));
    const node = button(el('span', { class: 'name', title: mac.name }, mac.name), (event) => AD.menu.show(event.currentTarget, entries(), { label: P.label, className: 'menu--macs' }),
      { popup: true, haspopup: 'menu', icon: mac.kind, className: 'picker__popup', label: [`${P.label}: ${say(mac, ctx)}`, others].filter(Boolean).join('. '), attrs: { id: 'macs' } });
    if (word(mac, ctx)) node.insertBefore(marked(mac, ctx), node.lastChild);
    if (elsewhere) node.append(count(elsewhere));
    return node;
  }

  function picker(ctx) {
    const { macs } = ctx;
    const narrow = !!squeezed && macs.length <= 3;
    return el('div', { class: ['picker', macs.length === 3 && 'picker--three', narrow && 'picker--narrow'] },
      macs.length > 3 ? null : el('div', { class: 'picker__macs', role: 'radiogroup', 'aria-label': AD.copy.picker.label }, macs.map((mac, i) => segment(mac, i, ctx))),
      macs.length < 3 && !narrow ? null : popup(ctx));
  }

  // No word and no name is ever cut in a segment: nothing in one shrinks (components.css), and as soon as what a segment
  // holds doesn't fit, the picker is the pop-up, as for four Macs (DESIGN §0 point 25; review M5). `squeezed` is
  // {names, width} of when that was so; wider, or with other names and words, the segments are tried again.
  let squeezed = null;

  // What a segment holds runs into its padding. Half a pixel is no overflow: nothing is cut, it only comes closer.
  function crowded(mac) {
    const last = mac.lastElementChild;
    return !!last && last.getBoundingClientRect().right > mac.getBoundingClientRect().right - parseFloat(window.getComputedStyle(mac).paddingRight) + 0.5;
  }

  function fit(ctx) {
    if (!ctx.macs.length || ctx.macs.length > 3) return;
    const names = ctx.macs.map((mac) => [mac.name, word(mac, ctx), asks(mac, ctx), mac.ref === ctx.mac.ref].join('|')).join(' ');
    if (squeezed) {
      if (squeezed.names === names && window.innerWidth <= squeezed.width) return;
      squeezed = null;
      AD.app.draw();
      return;
    }
    const shown = Array.from(document.querySelectorAll('.picker__mac')).filter((mac) => mac.offsetParent);   // not with three Macs in a narrow window
    if (!shown.some(crowded)) return;
    squeezed = { names, width: window.innerWidth };
    AD.app.draw();
  }

  // A window made narrower or wider asks again, once a frame; the page is drawn only when the picker changes.
  let resizing = 0;
  window.addEventListener('resize', () => {
    if (resizing) return;
    resizing = window.requestAnimationFrame(() => { resizing = 0; if (AD.app.context) fit(AD.app.context); });
  });

  AD.app.view('picker', { name: 'the picker', draw: picker });
  AD.app.watch('fitting the picker', fit);

  // ---- Words ----------------------------------------------------------------------------------------

  /** A sentence of the deck with the wait the owner has set. The deck writes the usual one, "30 min" and "30 minutes"
   * (Settings › Macs, link.return_minutes). */
  function after(text, ctx) {
    const minutes = ctx.mine.link.return_minutes;
    const hours = minutes / 60;
    const long = Number.isInteger(hours) ? `${hours} ${hours === 1 ? 'hour' : 'hours'}` : `${minutes} minutes`;
    return text.replace(/\b30 min(utes)?\b/, (_, whole) => (whole ? long : Number.isInteger(hours) ? `${hours} h` : `${minutes} min`));
  }

  // The deck's sentences about a Claude Code session, said of Codex.
  const about = (text, provider) => text.replace('Claude Code', AD.copy.app[provider]);

  // ---- The card's last line, in a Linked Mac's own view -----------------------------------------------

  /** When the account goes back, or why it doesn't. */
  function goesBack(one, ctx) {
    const H = AD.copy.hero;
    const main = { main: ctx.main };
    if (/^(moving|unknown)$/.test(one.place)) return mask(one.place_text);
    if (one.recalled) return t(H.recalled, main);       // it goes, kept or not
    if (one.kept) return H.kept;
    if (!one.returns_text && !(one.link_actions || []).includes('give_back')) return null;       // this Mac's own: it doesn't go back
    if (ctx.linkDown && ctx.behind) return t(H.goesBackUpdate, { mac: ctx.behind.name });        // waiting won't bring it back
    if (ctx.linkDown) return t(H.goesBackLater, main);
    if (!one.returns_at) return after(H.goesBack, ctx);
    const left = ctx.until(one.returns_at);
    return left > 0 ? t(H.goesBackIn, { ...main, countdown: AD.countdown(left) }) : t(AD.copy.row.movingBack, { mac: ctx.main });
  }

  /** What the big card says and offers about the link, for the account in use: nodes; null where the link has no say. With
   * `one` null it is the empty card of a Linked Mac's own view. */
  function foot(one, ctx) {
    if (!ctx.own) return null;
    if (!one) return nothingHere(ctx);
    if (!AD.model.SHARED.has(one.provider)) return null;
    const H = AD.copy.hero;
    const can = new Set(one.link_actions);
    const text = goesBack(one, ctx);
    const actions = [
      can.has('give_back') ? button(H.giveBack, () => giveBack(one), { kind: 'hero', key: 'give-back', disabled: ctx.off }) : null,
      can.has('keep_here') || can.has('stop_keeping')
        ? button(H.keep, () => keep(one, ctx), { kind: 'hero', key: 'keep', icon: one.kept ? 'check' : null, disabled: ctx.off, attrs: { 'aria-pressed': String(!!one.kept) } }) : null,
    ].filter(Boolean);
    if (!text && !actions.length) return [];
    return el('div', { class: ['hero__foot', actions.length && 'hero__foot--tall'] }, el('span', 'hero__next', text), actions.length ? el('span', 'hero__actions', actions) : null);
  }

  // Nothing in use here: the server's pick of an account that can come, or its reason that none can.
  function nothingHere(ctx) {
    const H = AD.copy.hero;
    const { link } = ctx.mine;
    const coming = (link.moves || []).find((move) => move.kind === 'lend' && move.provider === ctx.app && move.state === 'moving');
    if (coming) return waiting(t(AD.copy.card.switching, { label: coming.label }));
    // Two versions that can't talk: the deck's reason would be that the Main Mac can't be reached (review M4). While the
    // list shown has the item about it, the item says it, with its button: the card only says that none is in use here
    // (one reason, in one place: DESIGN §0 point 26).
    if (ctx.behind) {
      return ctx.needs.items.some((item) => item.kind === 'link_version') ? null : el('p', 'hero__lead', t(AD.copy.list.updateFirst, { mac: ctx.behind.name }));
    }
    const given = (link.lend || {})[ctx.app];
    if (!given) return null;
    const best = given.pick && account(ctx.app, given.pick, ctx.state);
    if (!best) return el('p', 'hero__lead', mask(t(H.noneToMove, { why: given.why || '' }).trim()));
    const app = ctx.app === 'claude_cli' ? `the ${AD.copy.row.terminals}` : AD.copy.app[ctx.app];
    return [
      el('p', 'hero__lead', after(t(H.noneLeadHere, { app, main: ctx.main }), ctx)),
      button(t(H.switchTo, { label: mask(best.label) }), () => AD.app.run('borrow', { provider: ctx.app, id: best.id }), { kind: 'primary', large: true, disabled: ctx.off || ctx.linkDown }),
    ];
  }

  // ---- The ⋯ menu --------------------------------------------------------------------------------------

  /** The Mac that has an account, or that it is on its way to. */
  function holder(one, ctx) {
    const { macs = [], moves = [] } = ctx.mine.link;
    const move = moves.find((item) => item.account === one.id);
    return (macs.find((mac) => (mac.holds || []).some((held) => held.account === one.id)) || {}).name || one.in_use_on || (move && move.to) || null;
  }

  /** What the link adds to an account's menu: lines as AD.menu takes them, and a '-' before those that are about the deck. */
  function entries(one, ctx) {
    const M = AD.copy.menu;
    // An account another Mac added: no switch goes to it until it is accepted (DESIGN §0 point 19). Its row has Use It Here.
    const waits = AD.model.waits(one) && !one.active && !ctx.own
      ? [{ text: M.switch, disabled: true, hint: t(M.acceptFirst, { label: mask(one.label), main: ctx.main || ctx.me.name }) }] : [];
    if (!ctx.linked || !AD.model.SHARED.has(one.provider)) return waits;
    const can = new Set(one.link_actions);
    const move = can.has('forget') && (ctx.mine.link.moves || []).find((item) => item.account === one.id && (item.actions || []).includes('forget'));
    const mac = can.has('ask_back') && holder(one, ctx);
    return [
      ...waits,
      can.has('give_back') ? { text: M.giveBack, disabled: ctx.off, run: () => giveBack(one) } : null,
      can.has('keep_here') || can.has('stop_keeping') ? { text: M.keepHere, checked: !!one.kept, disabled: ctx.off, run: () => keep(one, ctx) } : null,
      can.has('ask_back') ? { text: mac ? t(M.askBack, { mac }) : AD.copy.hero.askBack, disabled: ctx.off, run: () => recall(one, true, ctx) } : null,
      can.has('never_mind') ? { text: M.neverMind, disabled: ctx.off, run: () => recall(one, false, ctx) } : null,
      move ? { text: AD.copy.needs.forget, disabled: ctx.off, run: () => AD.app.run('forget-move', { move: move.ref }) } : null,
      ...(ctx.own ? ['-', { text: t(M.showOn, { main: ctx.main }), run: () => { AD.app.look(ctx.macs[0].ref); } }] : []),
    ].filter(Boolean);
  }

  const keep = (one, ctx) => ctx.action('link-keep', { account: one.id, keep: !one.kept });
  const recall = (one, on, ctx) => ctx.action('link-recall', { account: one.id, on });

  // ---- Switch in a Linked Mac's own view: the account comes here -----------------------------------------

  function borrow({ provider, id }) {
    const terminals = provider === 'claude_cli';
    const S = AD.copy.sheet;
    return AD.sheet.open((ctx) => {
      const state = ctx.mine;
      const to = account(provider, id, state);
      if (!to) return null;
      // The one it takes the place of goes back; a sign-in of this Mac's own stays the server's business.
      const old = AD.model.accounts(provider, state).find((one) => one.place === 'here' && (one.link_actions || []).includes('give_back'));
      const words = { mac: ctx.me.name, main: ctx.main, label: mask(to.label), old: old ? mask(old.label) : '' };
      const off = ctx.connection !== 'ok' || offHere(ctx) || ctx.linkDown;
      return {
        view: 'switch', title: t(terminals ? S.switchTerminalsOn : S.switchCodexOn, words),
        body: [
          swap(ctx, provider, AD.model.inUse(provider, state), to),
          steps([
            { text: terminals ? t(S.termHowOn, words) : S.codexHow, icon: terminals ? 'terminal' : 'braces' },
            { text: after(t(S.moveHere, words), ctx), icon: 'key' },
            old ? { text: t(S.moveSwap, words), icon: 'back' } : null,
          ]),
          ctx.linkDown ? callout(t(AD.copy.needs.linkDownTitle, words)) : null,
        ],
        actions: [{ text: S.cancel }, {
          text: t(S.switchOn, words), kind: 'primary', default: true, disabled: !!off,
          run: () => ctx.action('link-borrow', { provider, account: id, ...(old ? { swap_for: old.id } : {}) }),
        }],
      };
    });
  }

  // ---- Give Back -------------------------------------------------------------------------------------------

  /** At once, unless a session uses the account here or the Main Mac is away: then it asks first. */
  function giveBack({ provider, id, account: named }) {
    const ctx = AD.app.context;
    // Needs you hands over the action's body: only the account.
    const one = provider ? account(provider, id, ctx.mine) : (ctx.mine.accounts || []).find((row) => row.id === named && AD.model.SHARED.has(row.provider));
    if (!one) return false;
    id = one.id;
    const S = AD.copy.sheet;
    const words = { label: mask(one.label), main: ctx.main, me: ctx.me.name };
    const busy = about(t(S.giveBackBusy, words), one.provider);

    const ask = (text, ...actions) => AD.sheet.open({ view: 'give-back', size: 'alert', title: t(S.giveBackTitle, words), body: el('p', null, text), actions });
    const away = () => ask(t(S.giveBackOffline, words), { text: S.cancel, default: true },
      { text: S.giveBackAnyway, kind: 'destructive', arm: true, run: () => ctx.action('link-give-back', { account: id, anyway: true }) });

    async function send(told) {
      try {
        const { waiting: waits } = await ctx.action('link-give-back', { account: id });
        if (waits && !told) AD.toast(busy, 'info');
      } catch (error) {
        if (error.code !== 'confirm_required') throw error;
        away();                                  // the Main Mac has gone meanwhile
      }
    }

    if (ctx.linkDown) return away();
    // No time to go back at: a session uses it (or Keep It Here is on, or the Main Mac has asked for it: those are said).
    const inUse = one.active && !one.returns_at && !one.kept && !one.recalled;
    return inUse ? ask(busy, { text: S.cancel }, { text: S.giveBackWhen, kind: 'primary', default: true, run: () => send(true) }) : send(false);
  }

  AD.app.command('borrow', { run: borrow, off: (ctx) => offHere(ctx) || (ctx.linkDown && t(AD.copy.needs.linkDownTitle, { main: ctx.main })) });
  AD.app.command('give-back', { run: giveBack, off: offHere });

  // ---- Opened from the menu bar or a notification ----------------------------------------------------------

  // The address can say what to open on, after the token (menubar.dashboard_url): `mac`, the Mac to look at; `need` and
  // `press`, an item of that Mac's list and the id of its button; `settings`. It is read once, here before app.js takes
  // the token at the start and again when an open window is sent a new one, and then taken out of the address. Only a
  // button that opens a sheet is pressed, and only one that is on: nothing happens before the owner answers there.
  const OPENED_MS = 15000;                    // how long a look waits for its Mac's state
  let wanted = null;

  function fromAddress(started) {
    const params = new URLSearchParams(window.location.hash.replace(/^#/, ''));
    const look = { mac: params.get('mac'), need: params.get('need'), press: params.get('press'), settings: params.get('settings') };
    if (!look.mac && !look.need && !look.settings) return;
    wanted = { ...look, at: Date.now() };
    // At the start app.js takes the token and the whole address with it; later, or without a token, nobody else does.
    if (!started || !params.get('token')) window.history.replaceState(null, '', window.location.pathname + window.location.search);
  }

  function opened(ctx) {
    if (!wanted || !ctx.state) return;
    if (Date.now() - wanted.at > OPENED_MS) {
      wanted = null;
      return;
    }
    const look = wanted;
    if (look.mac && ctx.linked && ctx.mac.ref !== look.mac) {
      if (!ctx.macs.some((one) => one.ref === look.mac)) wanted = null;
      else AD.app.look(look.mac);
      return;
    }
    if (ctx.loading) return;
    wanted = null;
    if (look.settings) {
      AD.app.run('settings');
      return;
    }
    const item = look.need && ctx.needs.items.find((one) => one.key === look.need);
    const action = item && (item.actions || []).find((one) => one.id === look.press);
    if (action && action.type === 'sheet') AD.needs.press(look.need, look.press);
  }

  fromAddress(true);
  window.addEventListener('hashchange', () => {
    fromAddress(false);
    if (AD.app.context) opened(AD.app.context);
  });
  AD.app.watch('opened from the menu bar', opened);

  AD.macs = { ...AD.macs, foot, entries, after, about, asks };
})();
