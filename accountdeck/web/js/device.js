/* AccountDeck 2 — a Linked Mac seen from the Main Mac: what it has from this deck, how much of it is left, Ask for It Back,
 * and Remove. The readings are the Main Mac's own rows; which of them that Mac has is in link.macs[].holds.
 * And the page that stands in place of the Main Mac's deck while the two Macs run versions that can't talk. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, ring, maskEmail: mask } = AD.dom;
  const { account } = AD.parts;
  const { t } = AD;

  const APPS = ['claude_cli', 'codex'];        // what a Linked Mac can have from the deck, one account of each

  let opened = null;                           // {mac, app}: the small card that was clicked, to be the big one

  function heldIn(app, ctx) {
    const all = (ctx.device.holds || []).filter((one) => one.provider === app);
    const held = all.find((one) => one.in_use) || all[0];
    return held ? account(app, held.account, ctx.state) : null;
  }

  // Not live: that Mac can't be heard, or it can't talk to this one.
  const drained = (ctx) => ctx.old || ctx.mac.state !== 'ok';

  // ---- The cards --------------------------------------------------------------------------------------

  // While the two Macs run versions that can't talk, nothing moves between them: an ask for the account back can't reach
  // that Mac until the one that must update is updated (DESIGN §0 point 27). The state has no word for it on the account
  // (its `link_actions` still offer the ask), so it is read from the Mac's: `update_needed`.
  const apart = (ctx) => ctx.mac.state === 'update_needed';

  function foot(one, ctx) {
    const H = AD.copy.hero;
    const can = new Set(one.link_actions);
    const asked = can.has('never_mind');
    const moving = /^(moving|unknown)$/.test(one.place);
    // The button that can move nothing is off, with the reason beside it, as the line over the accounts says it (point 24).
    const text = moving ? mask(one.place_text) : apart(ctx) ? t(H.updateFirst, { mac: (ctx.behind || ctx.mac).name })
      : one.recalled ? t(H.recalled, { main: ctx.main }) : one.kept ? t(H.heldKept, { mac: ctx.mac.name }) : AD.macs.after(H.heldBack, ctx);
    const act = asked || can.has('ask_back')
      ? button(asked ? AD.copy.menu.neverMind : H.askBack, () => ctx.action('link-recall', { account: one.id, on: !asked }), { kind: 'hero', key: 'recall', disabled: ctx.off || apart(ctx) }) : null;
    return el('div', { class: ['hero__foot', act && 'hero__foot--tall'] }, el('span', 'hero__next', text), act ? el('span', 'hero__actions', act) : null);
  }

  function big(app, ctx) {
    const H = AD.copy.hero;
    const one = heldIn(app, ctx);
    if (!one) {
      return el('section', { class: 'hero hero--empty', 'aria-labelledby': 'open-app', key: `${app} empty` }, AD.deck.top(app),
        el('div', 'hero__none', el('p', 'hero__title', t(H.heldNone, { main: ctx.main })), el('p', 'hero__lead', t(H.heldNoneLead, { mac: ctx.mac.name }))));
    }
    const { binding } = AD.model.limits(one, ctx);
    const name = mask(one.label);
    return el('section', { class: ['hero', (drained(ctx) || (binding && binding.left <= AD.model.OUT)) && 'hero--drained'], 'aria-labelledby': 'open-app', key: `${app} ${one.id}` },
      AD.deck.top(app),
      el('div', 'hero__main', el('p', 'hero__name', el('span', { class: 'name', title: name }, name)), AD.deck.number(binding, ctx)),
      AD.deck.bars(one, ctx), foot(one, ctx));
  }

  function small(app, ctx) {
    const one = heldIn(app, ctx);
    const C = AD.copy.card;
    const sign = AD.app.SIGNS[app];
    const who = (text) => el('span', 'app__who', el('span', 'app__name', AD.copy.app[app]), el('span', { class: 'app__account', title: text }, text));
    if (!one) return el('div', { class: 'app app--empty app--still', key: app }, ring(0, { size: 44, width: 4, tone: 'unknown', icon: sign }), who(t(C.notHeld, { main: ctx.main })));
    const { binding } = AD.model.limits(one, ctx);
    const value = binding ? AD.model.shown(binding.left, ctx) : 0;
    const tone = AD.model.tone(binding ? binding.left : null);
    const unit = ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left;
    return el('button', {
      type: 'button', class: 'app', key: app, 'aria-label': [AD.copy.app[app], mask(one.label), binding ? `${value}% ${unit}` : null, binding ? binding.label : null].filter(Boolean).join(', '),
      on: { click: () => { opened = { mac: ctx.mac.ref, app }; AD.app.draw(); document.getElementById('open-app').focus(); } },
    }, ring(value, { size: 44, width: 4, tone, icon: sign }), who(mask(one.label)),
    binding ? el('span', 'app__left num', el('span', { class: ['app__number', tone && `tone-${tone}`] }, String(value), el('span', 'app__percent', '%')), el('span', 'app__limit', binding.label)) : null);
  }

  function cards(ctx) {
    const picked = opened && opened.mac === ctx.mac.ref && heldIn(opened.app, ctx) ? opened.app : null;
    const app = picked || APPS.find((one) => heldIn(one, ctx)) || APPS[0];
    return el('div', { class: 'deck', role: 'group', 'aria-label': AD.copy.card.region }, big(app, ctx), APPS.filter((one) => one !== app).map((one) => small(one, ctx)));
  }

  // ---- Beside them: the Mac itself ------------------------------------------------------------------------

  function about(ctx) {
    const D = AD.copy.device;
    const { mac } = ctx;
    const line = (key, ...sides) => el('div', { class: 'about__row', key }, sides);
    // Whose version it is stands in the row: beside "Update needed" a bare number could be read as this Mac's.
    return el('section', { class: 'panel about', 'aria-label': mac.name },
      mac.version ? line('version', el('p', null, t(D.version, { mac: mac.name })), el('p', 'num tone-muted', mac.version)) : null,
      line('remove', el('p', 'tone-muted', t(D.limits, { mac: mac.name })),
        button(t(D.remove, { mac: mac.name }), () => AD.app.run('remove-mac', { mac: mac.ref }), { kind: 'destructive', disabled: ctx.off || !(mac.actions || []).includes('remove') })));
  }

  // ---- Two versions that can't talk ---------------------------------------------------------------------------

  // The item of Needs you is the whole page, in one sentence. It has its button only when the Mac you sit at is the older one.
  const gapOf = (ctx) => ctx.needs.items.find((item) => item.kind === 'link_version');

  function gap(ctx) {
    const item = gapOf(ctx);
    return AD.frame.blocked({
      ...AD.needs.words(item, ctx),
      actions: (item.actions || []).filter(({ id }) => id === 'update')
        .map(({ id }) => button(AD.copy.needs.update, () => AD.needs.press(item.key, id), { kind: 'primary', large: true, disabled: ctx.connection !== 'ok' })),
    });
  }

  AD.app.view('deck', { name: 'the cards of a Linked Mac', when: (ctx) => !!ctx.device, draw: cards });
  AD.app.view('list', { name: 'the summary of a Linked Mac', when: (ctx) => !!ctx.device, draw: about });
  AD.app.view('page', { name: 'the page for two versions', when: (ctx) => ctx.gap && !!ctx.state && !!gapOf(ctx), draw: gap });
})();
