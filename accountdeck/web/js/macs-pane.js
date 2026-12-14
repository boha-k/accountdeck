/* AccountDeck 2 — Settings › Macs: the Mac you sit at first, then the Macs it is linked with, then how they are linked. What it
 * offers goes by what this Mac is: on its own, the Main Mac, a Linked Mac, or a copy of another Mac. settings.js draws the
 * title, the close button and what goes wrong. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, button, maskEmail: mask } = AD.dom;
  const { row, group, toggle, popup, account, list } = AD.parts;
  const { t } = AD;

  const MINUTES = [10, 30, 60, 120, 240];      // in the order of settings.giveBackOptions

  const words = () => AD.copy.settings;
  const act = (text, command, args, more) => button(text, () => AD.app.run(command, args), more);

  // ---- The Macs, one line each ------------------------------------------------------------------------------

  const renameMe = (ctx) => act(AD.copy.menu.rename, 'rename-mac', undefined, { label: t(AD.copy.sheet.rename, { label: ctx.me.name }), key: 'rename' });

  /** How a Mac is doing: "Connected · AccountDeck 2.4.0 · uses Beta". */
  function doing(mac, ctx) {
    const S = words();
    const state = mac.state === 'offline' ? (mac.heard_at ? t(S.lastHeard, { when: `${AD.age(ctx.now / 1000 - mac.heard_at)} ago` }) : AD.copy.picker.offline)
      : ctx.behind && ctx.behind.ref === mac.ref ? AD.copy.picker.old : mac.state === 'update_needed' ? null : S.connected;
    const used = (mac.holds || []).filter((one) => one.in_use).map((one) => (account(one.provider, one.account, ctx.mine) || {}).label).filter(Boolean);
    return [state, mac.version ? t(S.macVersion, { version: mac.version }) : null, used.length ? t(S.holds, { label: mask(list(used)) }) : null].filter(Boolean).join(' · ');
  }

  /** An app whose sign-ins didn't work on a Mac, until somebody lets it try again. */
  const unusable = (mac, send) => (mac.unusable || []).map((app) => row(t(words().unusable, { app: AD.copy.app[app] }), null,
    button(words().tryAgain, () => send(app), { label: `${mac.name}: ${t(words().unusable, { app: AD.copy.app[app] })}. ${words().tryAgain}` }), { key: `${mac.ref} ${app}` }));

  // What the link itself has to say: the relay or the keychain is in the way.
  const trouble = ({ connection }) => (/^(ok|off|slowed)$/.test(connection.state) ? null : connection.text);
  const notice = ({ notice: all = [] }, kind) => all.find((one) => one.kind === kind);
  // The link's keys are gone for good, not only out of reach until the keychain opens.
  const keyless = (link) => { const found = notice(link, 'keys_missing'); return link.connection.state === 'keys_missing' && !!found && !(found.args || {}).waiting; };

  // ---- Not linked ------------------------------------------------------------------------------------------------

  function alone(ctx) {
    const S = words();
    const { join } = ctx.mine.link;
    return [
      el('p', 'form__note', S.macsStandaloneLead),
      group(null, [
        row(S.makeMain, S.makeMainHint, act(S.addMac, 'add-mac')),
        row(S.join, S.joinHint, act(S.joinDo, 'link-join')),
      ], { note: join && join.state === 'failed' ? join.text : null }),
      group(null, [row(S.myName, ctx.me.name, renameMe(ctx), { key: 'me' })]),
    ];
  }

  // Set up from another Mac: which of the two ways is right depends on what only the owner knows.
  function copied(ctx) {
    const S = words();
    const { args = {} } = notice(ctx.mine.link, 'copied') || {};
    const about = { mac: args.mac || AD.copy.link.otherMac };
    return [
      el('p', 'form__note', args.mac ? t(S.copiedLead, about) : S.copiedLeadUnknown),
      group(null, [
        row(t(S.copiedGone, about), S.copiedGoneHint, act(AD.copy.needs.useHere, 'link-copy-use', {}), { key: 'use' }),
        row(t(S.copiedRuns, about), t(S.copiedRunsHint, about), act(S.joinDo, 'link-join', {}), { key: 'join' }),
      ]),
      group(null, [row(S.myName, ctx.me.name, renameMe(ctx), { key: 'me' })]),
    ];
  }

  // ---- The Main Mac ------------------------------------------------------------------------------------------------

  function main(ctx) {
    const S = words();
    const { link } = ctx.mine;
    const others = link.macs.filter((mac) => !mac.this);
    const lost = notice(link, 'relay_lost');
    const add = act(S.addMac, 'add-mac', undefined, { key: 'add' });
    const again = (args) => act(AD.copy.needs.relayAgain, 'link-setup', args, { key: 'again' });
    // It isn't changed in place: without Linked Macs the link is stopped, and set up anew.
    const carrier = link.setup.carrier === 'folder' ? S.folder : S.relay;
    const stop = act(S.stop, 'link-stop', {}, { kind: 'destructive', key: 'stop' });
    // Lost keys: set up anew. A relay that deleted the link: stop it. One that forgot it: set it up again. No Linked Mac: Stop.
    const control = keyless(link) ? again({}) : lost && (lost.actions || []).includes('stop') ? stop : lost ? again({ again: true }) : !others.length ? stop : null;
    return [
      group(null, [row(ctx.me.name, S.mainHint, renameMe(ctx), { tag: S.main, key: 'me' })]),
      others.length
        ? group(S.linkedMacs, others.flatMap((mac) => [
          row(mac.name, doing(mac, ctx), act(S.remove, 'remove-mac', { mac: mac.ref }, { kind: 'destructive', label: t(AD.copy.device.remove, { mac: mac.name }), disabled: !(mac.actions || []).includes('remove') }), { key: mac.ref }),
          ...unusable(mac, (app) => ctx.action('link-lend-again', { mac: mac.ref, provider: app })),
        ]), { after: add, note: ended(link.invite) })
        : group(S.linkedMacs, [row(S.noLinked, null, add)], { note: ended(link.invite) }),
      group(null, [
        row(S.carrier, trouble(link) || (control ? carrier : null), control || el('span', 'tone-muted', carrier), { key: 'carrier' }),
        row(S.giveBack, S.giveBackHint, popup(S.giveBack, MINUTES.map((minutes, i) => [minutes, S.giveBackOptions[i]]), link.return_minutes, (minutes) => AD.api.settings({ link_return_minutes: minutes }))),
        acceptNew(ctx),
      ]),
    ];
  }

  const ended = (invite) => (invite && /^(expired|burned)$/.test(invite.state) ? invite.text : null);

  /** Whether an account another Mac added waits for the owner here (SPEC §0A A18 point 1h). The Main Mac's own setting: a
   * Linked Mac shows it off, as it reads it in the Main Mac's state. Drawn only where the state says it. */
  function acceptNew(ctx) {
    const S = words();
    const mainMac = ctx.mine.link.role === 'main';
    const on = mainMac ? ctx.mine.settings.link_accept_new : ctx.mine.link.accept_new;      // on a Linked Mac, the deck's
    if (typeof on !== 'boolean') return null;
    const label = mainMac ? S.acceptNew : t(S.acceptNewThere, { main: ctx.main });
    return row(label, mainMac ? S.acceptNewHint : t(AD.copy.picker.doThere, { mac: ctx.main }),
      toggle(label, on, (value) => AD.api.settings({ link_accept_new: value }), { disabled: !mainMac }), { key: 'accept' });
  }

  // ---- A Linked Mac ----------------------------------------------------------------------------------------------------

  function linked(ctx) {
    const S = words();
    const { link } = ctx.mine;
    const [first, me] = [link.macs.find((mac) => mac.role === 'main'), link.macs.find((mac) => mac.this)];
    const leaving = link.setup.state === 'unlinking';
    const stuck = leaving && (link.moves || []).some((move) => move.state === 'unknown');
    const state = leaving ? t(AD.copy.link.showWaiting, { main: ctx.main }) : /^(offline|update_needed)$/.test(link.connection.state) ? null : trouble(link);
    return [
      group(null, [
        row(ctx.me.name, S.linkedHint, renameMe(ctx), { tag: S.linked, key: 'me' }),
        row(t(S.linkedTo, { main: ctx.main }), state || (first ? doing(first, ctx) : null), keyless(link) ? act(S.joinDo, 'link-join', {}, { key: 'join' })
          : act(stuck ? S.unlinkAnyway : S.unlink, 'unlink', undefined, { kind: 'destructive', key: 'unlink' }), { key: 'main' }),
        ...unusable(me || {}, (app) => ctx.action('link-borrow', { provider: app, again: true })),
      ], { note: link.join && link.join.state === 'failed' ? link.join.text : null }),
      group(null, [row(S.autoBorrow, t(S.autoBorrowHint, { main: ctx.main }), toggle(S.autoBorrow, link.auto_borrow, (on) => AD.api.settings({ link_auto_borrow: on }))), acceptNew(ctx)]),
    ];
  }

  // ---- The pane ----------------------------------------------------------------------------------------------------------

  /** Settings › Macs, for the Mac you sit at. */
  function pane(ctx) {
    const { role, connection } = ctx.mine.link;
    return connection.state === 'copied' ? copied(ctx) : role === 'main' ? main(ctx) : role === 'linked' ? linked(ctx) : alone(ctx);
  }

  AD.macs = { ...AD.macs, pane };
})();
