/* AccountDeck 2 — what loosens a link or ends it: Remove a Mac, Forget This Move, Unlink and Stop Linking; what becomes of
 * the sign-ins on a copied Mac; and the name of the Mac you sit at.
 * Most of it can cost a sign-in, and what it costs only the server knows: it makes a plan, the sheet says what the plan
 * says, and your answer goes back with the plan's id. Cancel is the default everywhere. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, maskEmail: mask } = AD.dom;
  const { steps, callout, waiting, list, account, offHere } = AD.parts;
  const { t } = AD;

  const words = () => AD.copy.link;
  const run = (name, body = {}) => AD.app.context.action(name, body);      // link-… is always about the Mac you sit at
  const line = (text) => (text ? el('p', null, mask(text)) : null);
  const safe = () => ({ text: AD.copy.sheet.cancel, default: true });
  const risky = (text, send) => ({ text, kind: 'destructive', arm: true, run: send });
  const labels = (items) => (items || []).map((item) => item.label);
  const some = (names, one, many, values) => (names.length ? t(names.length === 1 ? one : many, { ...values, names: list(names), label: names[0], n: names.length }) : null);

  /** The Mac with this ref; a plan may also name it outright. */
  const named = (mac, ctx) => (ctx.mine.link.macs.find((one) => one.ref === mac) || { name: mac }).name;

  /** A question about a plan of the server's. `ask` makes the plan and `act` carries it out, both with `body`;
   * sheet(plan, ctx, send) is the sheet, null once there is nothing left to ask. A plan that ran out comes anew: if it says
   * the same as the one on screen your answer goes out with it, else the sheet shows it and asks again. `still` says
   * whether the sheet is wanted when the plan has come. */
  async function planned({ ask, act, body = {}, sheet, still = () => true }) {
    const fresh = async () => (await run(ask, body)).plan;
    const says = ({ plan_id: id, expires, ...rest }) => JSON.stringify(rest);
    let plan = await fresh();
    let note = null;
    if (!still()) return undefined;

    async function send() {
      for (let tries = 0; ; tries += 1) {
        try {
          await run(act, { ...body, plan_id: plan.plan_id });
          return undefined;
        } catch (error) {
          if (tries || !/^(stale_plan|confirm_required)$/.test(error.code)) throw error;
        }
        const before = says(plan);
        plan = await fresh();
        if (says(plan) === before) continue;
        note = AD.copy.remove.changed;
        AD.sheet.redraw();
        return false;
      }
    }

    return AD.sheet.open((ctx) => {
      const spec = sheet(plan, ctx, send);
      return spec ? { here: true, ...spec, body: [note && callout(note), spec.body] } : null;
    });
  }

  // ---- Remove a Mac -------------------------------------------------------------------------------------

  /** What the owner can do at the provider if that Mac is lost: one sentence per app, Claude's first, each naming the
   * accounts it is about (SPEC §0A A20; DESIGN §0 point 28). A Codex account never gets Claude's sentence. "If {mac} is
   * lost" is said once: after Claude's sentence, Codex's goes without it (the lead, follow-up 7). */
  function ifLost(items, about) {
    const L = words();
    const of = (provider) => [...new Set(items.filter((item) => item.provider === provider).map((item) => item.label))];
    const claude = some(of('claude_cli'), L.lostClaude, L.lostClaudeMany, about);
    const codex = claude ? some(of('codex'), L.lostCodexToo, L.lostCodexTooMany, about) : some(of('codex'), L.lostCodex, L.lostCodexMany, about);
    return [claude, codex].filter(Boolean);
  }

  /** What can't come back from that Mac by itself: what it has, and what was on its way there. Accounts that share a fate
   * share a sentence (DESIGN §0 point 28). */
  function gone(held, going, about) {
    const L = words();
    if (!going.length) return some(held, L.removeHeld, L.removeHeldMany, about);
    if (!held.length) return some(going, L.removeMoving, L.removeMovingMany, about);
    return t(held.length + going.length === 2 ? L.removeHeldMoving : L.removeHeldMovingMany, { ...about, held: list(held), moving: list(going) });
  }

  /** Accounts another Mac added, by the e-mail the provider showed (the deck's own row has it): never by a label alone,
   * which that Mac chose (SPEC §0A A21). Those the provider hasn't named yet are counted. */
  function whose(rows, ctx) {
    const L = words();
    const known = rows.map((one) => one.email || (account(one.provider, one.account, ctx.mine) || {}).email).filter(Boolean);
    const rest = rows.length - known.length;
    const unnamed = known.length ? (rest === 1 ? L.oneMore : t(L.nMore, { n: rest })) : rest === 1 ? AD.copy.needs.someAccount : t(L.nAccounts, { n: rest });
    return list(rest ? [...known, unnamed] : known);
  }

  /** What that Mac added: what you haven't accepted goes with it, the rest stays (SPEC §0A A18 point 1 g). */
  function added(rows, about, ctx) {
    const L = words();
    const [go, stay] = [rows.filter((one) => one.accepted !== true), rows.filter((one) => one.accepted === true)];
    return [go.length ? line(t(L.addedGo, { ...about, names: whose(go, ctx) })) : null, stay.length ? line(t(L.addedStay, { ...about, names: whose(stay, ctx) })) : null];
  }

  const open = (refs, ctx) => (refs || []).map((ref) => (ctx.mine.link.moves || []).find((move) => move.ref === ref)).filter(Boolean);

  function removeMac({ mac }) {
    return planned({
      ask: 'link-remove-plan', act: 'link-remove', body: { mac },
      sheet: (plan, ctx, send) => {
        const L = words();
        const one = ctx.mine.link.macs.find((item) => item.ref === mac);
        if (!one) return null;
        const about = { mac: one.name };
        const { holds = [], lately = [], back = [], brought = [] } = plan;
        const going = open(plan.moves, ctx).filter((move) => move.kind === 'lend' && !holds.some((held) => held.account === move.account));
        const said = (...parts) => parts.filter(Boolean).join(' ');
        // What can't come back, what that Mac had lately, and what comes back here that it may still have (SPEC §0A A41
        // point 2). What to do at the provider names them all, once, after the last of these, in a paragraph of its own
        // so that each can be found: in the red box when the box is the last (the lead, after 825dbfa). What it had lately
        // says "also" only after the red box, the one other sentence about accounts before it (§0A A45 point 3).
        const heldThere = gone(labels(holds), labels(going), about);
        const told = [heldThere,
          lately.length ? t(heldThere ? L.removeLately : L.removeLatelyFirst, { ...about, names: list(labels(lately)) }) : null,
          some(labels(back), L.removeBackOne, L.removeBack, about)];
        const last = told[2] ? 2 : told[1] ? 1 : 0;
        const advice = ifLost([...holds, ...going, ...lately, ...back], about).join(' ') || null;
        const [fate, had, returns] = told.map((text, at) => (text ? [text, at === last ? advice : null] : []));
        // No app can take a shared folder away from a Mac (A41 point 4).
        const folder = ctx.mine.link.setup.carrier === 'folder' && t(L.removeFolder, about);
        return {
          view: 'remove-mac', title: t(L.removeTitle, about),
          body: [
            line(said(t(L.removeLead, about), folder)),
            fate.length ? callout([line(fate[0]), fate[1] && el('p', { class: 'callout__then' }, mask(fate[1]))], 'bad', 'alert') : null,
            ...had.map(line),
            ...returns.map(line),
            ...added(brought, about, ctx),
          ],
          actions: [safe(), risky(t(L.removeOk, about), send)],
        };
      },
    });
  }

  // ---- Forget This Move ------------------------------------------------------------------------------------

  // A Linked Mac can't remove the Main Mac, so there the last sentence is shorter.
  const forgotten = (link) => (link.role === 'linked' ? words().forgetEffectHere : words().forgetEffect);

  function forgetMove({ move }) {
    return planned({
      ask: 'link-forget-plan', act: 'link-forget', body: { move },
      sheet: (plan, ctx, send) => {
        const L = words();
        const { link } = ctx.mine;
        if (!link.moves.some((one) => one.ref === move)) return null;       // confirmed after all
        const about = { label: plan.label, mac: named(plan.mac, ctx), when: AD.clock(plan.since) };
        return {
          view: 'forget-move', size: 'alert', title: mask(t(L.forgetTitle, about)),
          body: [line(t(L.forgetLead, about)), line(t(forgotten(link), about))],
          actions: [safe(), risky(L.forgetOk, send)],
        };
      },
    });
  }

  // ---- Unlink ------------------------------------------------------------------------------------------------

  function unlink() {
    const L = words();
    // What this Mac has from the deck. One that a session uses stays here; the others go back first (SPEC §6.8, U2).
    const held = (ctx) => {
      const { holds = [] } = ctx.mine.link.macs.find((mac) => mac.this) || {};
      return holds.map((one) => account(one.provider, one.account, ctx.mine)).filter(Boolean);
    };
    // While the Main Mac is away nothing has a time to go back at: then nobody says that a session uses it.
    const busy = (one, ctx) => !ctx.linkDown && one.active && !one.returns_at && !one.kept;

    const asking = (ctx) => {
      const { main } = ctx;
      const rows = held(ctx);
      const [using, going] = [rows.filter((one) => busy(one, ctx)), rows.filter((one) => !busy(one, ctx))].map(labels);
      // How many sign-ins come back is the server's to say (link.setup.put_away, asked for); until it does, "any".
      const { put_away: away } = ctx.mine.link.setup;
      return {
        title: t(L.unlinkTitle, { main }),
        body: [
          line(t(L.unlinkLead, { main })),
          steps([
            ctx.linkDown ? null : { icon: 'back', text: some(going, L.unlinkBack, L.unlinkBackMany, { main }) },
            { icon: 'key', text: some(going, L.unlinkKeep, L.unlinkKeepMany, { main }) },
            { icon: 'key', text: some(using, L.unlinkInUse, L.unlinkInUseMany, { main }) },
            away === 0 ? null : { icon: 'key', text: away === 1 ? L.unlinkPutAwayOne : away ? t(L.unlinkPutAway, { n: away }) : L.unlinkPutAwaySome },
            { icon: 'check', text: L.unlinkRest },
          ].filter((one) => one && one.text)),
        ],
        actions: [safe(), risky(L.unlinkOk, () => run('link-unlink').then(() => false))],       // it closes once this Mac is on its own
      };
    };

    // What goes back first may take a while. A move nobody confirms can be given up. Not with Forget This Move's words:
    // after Unlink Anyway this Mac never shows Sign In Again for it (the lead, after P6).
    const leaving = (link, main) => {
      const stuck = (link.moves || []).filter((move) => move.state === 'unknown');
      return {
        title: t(L.unlinking, { main }), waits: !stuck.length,
        body: [waiting(t(L.showWaiting, { main })), stuck.map((move) => line(t(L.unlinkStuck, { label: move.label, mac: main, when: AD.clock(move.since) })))],
        actions: [{ text: AD.copy.sheet.close, default: !!stuck.length }, stuck.length ? risky(L.unlinkAnyway, () => run('link-unlink', { anyway: true }).then(() => false)) : null].filter(Boolean),
      };
    };

    return AD.sheet.open((ctx) => {
      const { link } = ctx.mine;
      if (link.role !== 'linked') return null;
      return { view: 'unlink', here: true, ...(link.setup.state === 'unlinking' ? leaving(link, ctx.main) : asking(ctx)) };
    });
  }

  // ---- Stop Linking --------------------------------------------------------------------------------------------

  /** Once no Linked Mac is left: the Main Mac goes on alone, and what becomes of the link at its carrier is said no further
   * than the app can know it. The relay may not be reached, and a shared folder's files stay (SPEC §0A A41 point 4). */
  function ended(ctx) {
    const L = words();
    return `${t(L.stopLead, { main: ctx.me.name })} ${ctx.mine.link.setup.carrier === 'folder' ? L.stopFolder : L.stopRelay}`;
  }

  /** The end of a link, on the Main Mac: once no Linked Mac is left, or when the relay has deleted it under them. A plan
   * says what that costs, and which accounts another Mac added go on waiting here (SPEC §0A A21 point 3). */
  function stopLinking() {
    const { mine } = AD.app.context;
    if (mine.link.macs.some((mac) => !mac.this) || (mine.accounts || []).some(AD.model.waits)) return stopUnder();
    return AD.sheet.open((ctx) => {
      const L = words();
      return ctx.mine.link.role !== 'main' ? null : {
        view: 'link-stop', here: true, size: 'alert', title: L.stopTitle,
        body: line(ended(ctx)),
        actions: [safe(), risky(L.stopOk, () => run('link-stop'))],
      };
    });
  }

  function stopUnder() {
    return planned({
      ask: 'link-stop-plan', act: 'link-stop',
      sheet: (plan, ctx, send) => {
        const L = words();
        if (ctx.mine.link.role !== 'main') return null;
        const macs = (plan.macs || []).map((one) => ({ ...one, name: named(one.mac, ctx) }));
        // What each Mac holds, and what the owner can do at the provider if that Mac is lost (DESIGN §0 point 20).
        const held = (one) => [some(labels(one.holds), L.stopHeldOne, L.stopHeld, { mac: one.name }), ...ifLost(one.holds || [], { mac: one.name })];
        const lost = [...macs.flatMap(held), ...open(plan.moves, ctx).filter((move) => move.kind === 'lend').map((move) => t(L.removeMoving, { label: move.label, mac: named(move.to, ctx) }))].filter(Boolean);
        const names = macs.map((one) => one.name);
        const waits = plan.waiting || [];
        return {
          view: 'link-stop', title: L.stopTitle, ...(macs.length ? {} : { size: 'alert' }),
          body: [
            line(macs.length ? t(L.stopGone, { main: ctx.me.name }) : ended(ctx)),
            lost.length ? callout(lost.join(' '), 'bad', 'alert') : null,
            line(waits.length ? t(L.addedWait, { names: whose(waits, ctx) }) : null),
            line(some(names, L.stopThenOne, L.stopThen, { mac: names[0] })),
          ],
          actions: [safe(), risky(L.stopOk, send)],
        };
      },
    });
  }

  // ---- A copied Mac: use the sign-ins here ------------------------------------------------------------------------

  /** The other Mac is gone, and this one keeps the sign-ins, without a link. Only the owner can know that it is gone. */
  function useHere() {
    return planned({
      ask: 'link-copy-use-plan', act: 'link-copy-use',
      sheet: (plan, ctx, send) => {
        const L = words();
        if (ctx.mine.link.connection.state !== 'copied') return null;
        const { mac } = plan;
        const about = { mac: mac || L.otherMac };
        return {
          view: 'link-copy-use', title: mac ? t(L.useTitle, about) : L.useTitleCopied,
          body: [
            callout(`${t(L.useOnly, about)} ${L.useTwice}`),
            steps([
              plan.keeps.length ? { icon: 'check', text: some(labels(plan.keeps), L.useKeepsOne, L.useKeeps) } : null,
              plan.signin.length ? { icon: 'key', text: some(labels(plan.signin), L.useSigninOne, L.useSignin) } : null,
              plan.was_main ? { icon: 'unlink', text: t(L.useMain, about) } : null,
            ]),
          ],
          actions: [safe(), risky(L.useOk, send)],
        };
      },
    });
  }

  // ---- The name of this Mac ------------------------------------------------------------------------------------------

  function renameMac() {
    const { name } = AD.app.context.me;
    let typed = name;
    const send = () => (typed.trim() === name ? undefined : run('link-rename-mac', { name: typed.trim() }));
    return AD.sheet.open((ctx) => {
      const S = AD.copy.sheet;
      return {
        view: 'rename-mac', here: true, size: 'alert', title: t(S.rename, { label: name }),
        body: [
          el('input', { class: 'field', type: 'text', value: name, maxlength: '60', 'data-focus': '', 'aria-label': S.renameField, 'aria-describedby': 'rename-hint', autocomplete: 'off', spellcheck: 'false', on: { input: (event) => { typed = event.target.value; AD.sheet.redraw(); } } }),
          el('p', { class: 'form__hint', id: 'rename-hint' }, ctx.mine.link.role === 'standalone' ? S.renameHint : S.renameHintLinked),
        ],
        actions: [{ text: S.cancel }, { text: S.renameOk, kind: 'primary', default: true, disabled: !typed.trim(), run: send }],
      };
    });
  }

  AD.app.command('remove-mac', { run: removeMac, off: offHere });
  AD.app.command('forget-move', { run: forgetMove, off: offHere });
  AD.app.command('unlink', { run: unlink, off: offHere });
  AD.app.command('link-stop', { run: stopLinking, off: offHere });
  AD.app.command('link-copy-use', { run: useHere, off: offHere });
  AD.app.command('rename-mac', { run: renameMac, off: offHere });

  AD.macs = { ...AD.macs, planned };
})();
