/* AccountDeck 2 — a Linked Mac seen from the Main Mac: what it has from this deck, how much of it is left, Ask for It Back,
 * and Remove. The readings are the Main Mac's own rows; which of them that Mac has is in link.macs[].holds.
 * And the page that stands in place of the Main Mac's accounts while the two Macs run versions that can't talk. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail: mask } = AD.dom;
  const { account } = AD.parts;
  const { t } = AD;

  const APPS = ['claude_cli', 'codex'];        // what a Linked Mac can have from the deck, one account of each

  function heldIn(app, ctx) {
    const all = (ctx.device.holds || []).filter((one) => one.provider === app);
    const held = all.find((one) => one.in_use) || all[0];
    return held ? account(app, held.account, ctx.state) : null;
  }

  // While the two Macs run versions that can't talk, nothing moves between them: an ask for the account back can't reach
  // that Mac until the one that must update is updated (DESIGN §0 point 27). The state has no word for it on the account
  // (its `link_actions` still offer the ask), so it is read from the Mac's: `update_needed`.
  const apart = (ctx) => ctx.mac.state === 'update_needed';

  // ---- What it has: a row for each app -----------------------------------------------------------------

  // When the account goes back, or why it doesn't.
  function goesBack(one, ctx) {
    const H = AD.copy.hero;
    if (/^(moving|unknown)$/.test(one.place)) return mask(one.place_text);
    if (apart(ctx)) return t(H.updateFirst, { mac: (ctx.behind || ctx.mac).name });
    if (one.recalled) return t(H.recalled, { main: ctx.main });
    return one.kept ? t(H.heldKept, { mac: ctx.mac.name }) : AD.macs.after(H.heldBack, ctx);
  }

  function row(app, ctx) {
    const H = AD.copy.hero;
    const one = heldIn(app, ctx);
    const sign = el('span', { class: ['avatar', !one && 'avatar--muted'], 'aria-hidden': 'true' }, icon(AD.app.SIGNS[app]));
    if (!one) {
      return el('li', { class: 'row row--blocked', key: app },
        el('div', 'row__id', sign, el('div', 'row__text', el('div', 'row__title', el('span', 'row__name', AD.copy.app[app])),
          el('p', 'row__sub', t(H.heldNone, { main: ctx.main })))),
        el('div', 'row__limits row__limits--message', t(H.heldNoneLead, { mac: ctx.mac.name })), el('div', 'row__actions'));
    }
    const found = AD.model.limits(one, ctx);
    const can = new Set(one.link_actions);
    const asked = can.has('never_mind');
    // The button that can move nothing is off, with the reason beside it (DESIGN §0 point 24).
    const act = asked || can.has('ask_back')
      ? button(asked ? AD.copy.menu.neverMind : H.askBack, () => ctx.action('link-recall', { account: one.id, on: !asked }), { key: 'recall', disabled: ctx.off || apart(ctx) }) : null;
    const name = mask(one.label);
    const session = found.columns[0].state !== 'none';
    return el('li', { class: 'row', key: app, id: `row-${one.id}` },
      el('div', 'row__id', sign, el('div', 'row__text',
        el('div', 'row__title', el('span', { class: 'row__name name', title: name }, name)),
        el('p', { class: 'row__status', dataset: { tone: 'quiet' } }, icon('clock', { small: true }), el('span', null, goesBack(one, ctx))),
        el('p', 'row__sub', AD.copy.app[app]))),
      AD.rows.cells(one, ctx, found, { session, fable: !!found.fable }).node,
      el('div', 'row__actions', act));
  }

  function held(ctx) {
    const D = AD.copy.device;
    const words = { mac: ctx.mac.name, main: ctx.main };
    return el('section', { class: 'accounts', key: 'held', 'aria-labelledby': 'title-held' },
      el('div', 'section-head', el('div', null, el('h2', { class: 'section-title', id: 'title-held', tabindex: '-1' }, t(D.title, words)), el('p', 'section-sub', t(D.sub, words)))),
      el('div', { class: 'table', style: { '--limit-columns': '3' } }, el('ul', { class: 'rows', role: 'list', 'aria-labelledby': 'title-held' }, APPS.map((app) => row(app, ctx)))));
  }

  // ---- Under it: the Mac itself ---------------------------------------------------------------------------

  function about(ctx) {
    const D = AD.copy.device;
    const { mac } = ctx;
    const line = (key, ...sides) => el('div', { class: 'about__row', key }, sides);
    // Whose version it is stands in the row: beside "Update needed" a bare number could be read as this Mac's.
    return el('section', { class: 'card about', key: 'about', 'aria-label': t(D.about, { mac: mac.name }) },
      mac.version ? line('version', el('p', null, t(D.version, { mac: mac.name })), el('p', 'num tone-muted', mac.version)) : null,
      line('remove', el('p', 'tone-muted', t(D.limits, { mac: mac.name })),
        button(t(D.remove, { mac: mac.name }), () => AD.app.run('remove-mac', { mac: mac.ref }), { kind: 'destructive', disabled: ctx.off || !(mac.actions || []).includes('remove') })));
  }

  // ---- Two versions that can't talk ---------------------------------------------------------------------------

  // The item of what needs you is the whole page, in one sentence. It has its button only when the Mac you sit at is the
  // older one.
  const gapOf = (ctx) => ctx.needs.items.find((item) => item.kind === 'link_version');

  function gap(ctx) {
    const item = gapOf(ctx);
    return AD.frame.blocked({
      ...AD.needs.words(item, ctx),
      actions: (item.actions || []).filter(({ id }) => id === 'update')
        .map(({ id }) => button(AD.copy.needs.update, () => AD.needs.press(item.key, id), { kind: 'primary', large: true, disabled: ctx.connection !== 'ok' })),
    });
  }

  AD.app.view('accounts', { name: 'the summary of a Linked Mac', when: (ctx) => !!ctx.device, draw: (ctx) => [held(ctx), about(ctx)] });
  AD.app.view('page', { name: 'the page for two versions', when: (ctx) => ctx.gap && !!ctx.state && !!gapOf(ctx), draw: gap });
})();
