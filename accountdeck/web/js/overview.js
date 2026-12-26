/* AccountDeck 2 — the overview: the answers that matter at a glance, for the Claude Code accounts of the Mac you look at.
 *   Usage left   what is left across the accounts, 100% per account each limit covers, per limit (5-hour, weekly, Fable
 *                5.1 weekly), how long it lasts at the recent pace, and the limit resets the accounts hold;
 *   Sign-ins due the sign-ins that have ended or end within the week, most urgent first, each with its button;
 *   In use       the account every terminal uses, how much it has left and when its limits reset;
 *   Auto-switch  on or off (a switch right there), who takes over next and when, and why the others wait;
 *   Next reset   the soonest refill across the accounts;
 *   Fable 5.1    which account has the most Fable 5.1 weekly room.
 * A Linked Mac's own view has the account in use here alone: the rest is the Main Mac's to say. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, meter, avatar, badge, maskEmail: mask } = AD.dom;
  const { t } = AD;

  const TERMINALS = 'claude_cli';
  const DUE_SHOWN = 5;                         // the rest wait in the table, each with its own button
  const QUEUE_SHOWN = 4;
  const BOARD_SHOWN = 3;                       // the whole ranking is the table's "Most Fable 5.1 Room" order
  const DAY = 86400;
  const HOUR = 3600;
  // The forecast's urgency, as the alert judges it: a warning within a day, critical within 3 hours, and calm when a
  // refill comes within the hour after the room runs out.
  const RUNWAY_CRITICAL = 3 * HOUR;
  const RUNWAY_GAP = HOUR;
  const HEADLINES = { ready: 'good', watch: 'accent', low: 'warn', critical: 'bad', out: 'bad', signin: 'warn', on_hold: 'bad' };

  const isNumber = (value) => typeof value === 'number' && Number.isFinite(value);
  const provider = (ctx) => (ctx.state.providers || {})[TERMINALS] || {};
  const terminals = (ctx) => AD.model.accounts(TERMINALS, ctx.state);
  const many = (n, one, more) => (n === 1 ? one : t(more, { n }));

  const codex = (ctx) => AD.model.accounts('codex', ctx.state);
  const shows = (ctx) => !!ctx.state && !ctx.device && (terminals(ctx).length > 0 || codex(ctx).length > 0);

  /** An account's name; a click brings its row into view. */
  function nameLink(label, id) {
    const name = mask(label);
    return el('button', { type: 'button', class: 'name-link', title: t(AD.copy.overview.show, { label: name }), on: { click: () => AD.rows.spotlight(id) } }, name);
  }

  function card(key, heading, parts, { aside, dataset } = {}) {
    const id = `ov-${key}-title`;
    return el('section', { class: ['card', `ov-${key}`], key, 'aria-labelledby': id, dataset },
      el('div', 'card__head', el('h2', { class: 'card__heading', id }, heading), aside || null), parts);
  }

  const fableMark = () => el('span', { class: 'fable-mark', 'aria-hidden': 'true' });

  // ---- Usage left ---------------------------------------------------------------------------------------

  /** The forecast (providers.claude_cli.runway) as one line: {text, tone, icon, tip}; null before the first one. tone:
   * quiet (too little recent use to say), calm, warn or bad. */
  function runwayLine(ctx) {
    const O = AD.copy.overview;
    const { runway } = provider(ctx);
    if (!runway || typeof runway !== 'object' || !runway.accounts) return null;
    if (runway.confidence !== 'ok') return { text: O.runwayLow, tone: 'quiet', icon: 'clock', tip: null };
    const tip = t(O.runwayTip, {
      pace: Math.round(runway.pace_per_hour * 10) / 10, room: Math.round(runway.room), span: AD.countdown(runway.basis_s),
      accounts: many(runway.accounts, O.accountsOne, O.accounts),
    });
    if (!isNumber(runway.runs_out_at)) return { text: isNumber(runway.next_refill_at) ? O.runwayLasts : O.runwayWeek, tone: 'calm', icon: 'check-circle', tip };
    const when = AD.needs.around(runway.runs_out_at);
    const text = !isNumber(runway.refill_after_out_at) ? t(O.runwayOutNoRefill, { when })
      : t(runway.refill_label ? O.runwayOut : O.runwayOutBare, { when, clock: AD.clock(runway.refill_after_out_at), label: mask(runway.refill_label) });
    const away = ctx.until(runway.runs_out_at);
    const calm = away >= DAY || (isNumber(runway.gap_s) && runway.gap_s <= RUNWAY_GAP);
    const tone = calm ? 'calm' : away < RUNWAY_CRITICAL ? 'bad' : 'warn';
    return { text, tone, icon: calm ? 'check-circle' : 'warning', tip };
  }

  function totalLimit(row, label, ctx) {
    const [O, W] = [AD.copy.overview, AD.copy.windows];
    const left = row.reset === null ? 0 : ctx.until(row.reset);
    const note = left > 0 ? el('span', { class: 'limit__note', title: t(W.resetsAt, { clock: AD.clock(row.reset) }) }, t(O.totalRefill, { countdown: AD.countdown(left) })) : null;
    const share = row.capacity ? Math.min(100, (row.left / row.capacity) * 100) : 0;
    return el('div', { class: 'limit limit--compact', key: row.key },
      el('div', 'limit__head',
        el('span', 'limit__lead', el('span', 'limit__label', row.key === 'fable' ? fableMark() : null, label), note),
        el('span', 'limit__value', t(O.left, { n: row.left }))),
      meter(share, { label: t(W.gauge, { window: label }), text: t(O.totalValue, { left: row.left, total: row.capacity }), max: row.capacity || 100 }));
  }

  function totalCard(ctx) {
    const [O, W] = [AD.copy.overview, AD.copy.windows];
    const sum = AD.model.totals(ctx);
    const { named } = sum;
    const said = (text, who) => `${text} (${who.map(mask).join(', ')})`;
    const notes = [many(sum.count, O.accountsOne, O.accounts)];
    if (sum.out) notes.push(t(O.totalOut, { n: sum.out }));
    if (named.signin.length) notes.push(said(many(named.signin.length, O.totalSigninOne, O.totalSignin), named.signin));
    if (named.held.length) notes.push(said(t(O.totalHeld, { n: named.held.length }), named.held));
    if (named.leftOut.length) notes.push(said(t(O.totalLeftOut, { n: named.leftOut.length }), named.leftOut));
    if (named.unread.length && !ctx.loading) notes.push(said(t(O.totalUnread, { n: named.unread.length }), named.unread));
    const resets = terminals(ctx).reduce((all, account) => all + AD.accounts.resetsOf(account, ctx).count, 0);
    if (resets) notes.push(many(resets, O.resetsOne, O.resets));
    // A limit no account has is left out, so a 5-hour limit none reports stands nowhere; the weekly one always does.
    const labels = { session: W.five, weekly: W.week, fable: W.model };
    const shown = sum.limits.filter((row) => row.key === 'weekly' || row.capacity > 0);
    // The figure, like the menu bar's, is the tighter of 5-hour and weekly, each over the accounts it covers.
    const share = (row) => (row.capacity ? row.left / row.capacity : 0);
    const tight = shown.filter((row) => row.key !== 'fable').reduce((low, row) => (share(row) < share(low) ? row : low));
    const runway = sum.count ? runwayLine(ctx) : null;
    return card('total', O.total, [
      el('div', 'who', el('span', { class: 'avatar avatar--large', 'aria-hidden': 'true' }, String(sum.count)),
        el('div', 'who__text', el('p', 'who__name', O.totalWho), el('p', 'who__meta', notes.join(' · ')))),
      sum.count ? el('div', 'figure-row',
        el('p', 'figure-line', el('span', 'figure', `${tight.left}%`), el('span', 'figure__unit', AD.copy.hero.left)),
        el('p', 'figure-caption', t(O.totalCaption, { window: labels[tight.key], n: tight.capacity })))
        : el('p', 'figure-caption', ctx.loading ? AD.copy.loading.reading : O.waiting),
      sum.count ? el('div', 'limits', shown.map((row) => totalLimit(row, labels[row.key], ctx))) : null,
      runway ? el('p', { class: 'ov-runway', title: runway.tip, dataset: { tone: runway.tone } }, icon(runway.icon, { small: true }), el('span', null, runway.text)) : null,
    ]);
  }

  // ---- Sign-ins due -------------------------------------------------------------------------------------

  /** Whether an item of what needs you is said by the Sign-ins due card, with its button: the banners then leave it out.
   * Only one whose accounts all stand in that card's list. */
  function takes(item, ctx) {
    if (!shows(ctx) || ctx.own || item.provider !== TERMINALS || !/^(signed_out|signins_end)$/.test(item.kind)) return false;
    const due = new Set(AD.model.signinsDue(ctx).map((row) => row.id));
    const about = ((item.args || {}).accounts || []).map((account) => account.id);
    return about.length > 0 && about.every((id) => due.has(id));
  }

  function dueCard(ctx) {
    const O = AD.copy.overview;
    const rows = AD.model.signinsDue(ctx);
    if (!rows.length) return null;
    const off = ctx.off || !!AD.app.off('renew');
    const words = { needs_signin: () => O.dueNeeds, ended: () => O.dueEnded, soon: (row) => t(O.dueEnds, { clock: AD.clock(row.ends) }) };
    const line = (row) => {
      const email = row.account && row.account.email ? mask(row.account.email) : null;
      return el('li', { class: 'due__row', key: row.id, dataset: { urgent: row.urgent ? 'true' : null } },
        avatar(row.label, { size: 'small', muted: row.state !== 'soon' }),
        el('div', 'due__text', el('span', 'due__name', nameLink(row.label, row.id)), el('span', 'due__when', (words[row.state] || words.needs_signin)(row)),
          email ? el('span', { class: 'due__email', title: email }, email) : null),
        button(AD.copy.row.signIn, () => AD.app.run('renew', { provider: TERMINALS, ids: [row.id] }),
          { kind: 'small', disabled: off, label: t(O.signInSay, { label: mask(row.label) }), dataset: { keep: `due ${row.id}` } }));
    };
    // Several at once: the server's own button, which renews them in one go.
    const batches = ctx.needs.items.filter((item) => takes(item, ctx) && (item.args || {}).n > 1);
    return card('due', O.due, [
      el('ul', { class: 'due', role: 'list', 'aria-labelledby': 'ov-due-title' }, rows.slice(0, DUE_SHOWN).map(line)),
      rows.length > DUE_SHOWN ? el('p', 'ov-line', t(O.dueMore, { n: rows.length - DUE_SHOWN })) : null,
      batches.map((item) => el('div', { class: 'card__foot', key: item.key },
        el('span', null, t(item.kind === 'signed_out' ? O.dueOut : O.dueSoon, { n: item.args.n })), el('span', 'card__actions', AD.needs.buttons(item, ctx)))),
    ]);
  }

  // ---- In use -----------------------------------------------------------------------------------------------

  function headline(account, ctx) {
    if (ctx.loading) return null;
    // On hold has no headline of its own: Claude's message is its title.
    const said = account.health === 'on_hold' ? { kind: 'on_hold', text: AD.copy.row.onHold, title: mask((account.error || {}).message) || null } : account.headline || {};
    if (!said.text) return null;
    const tone = HEADLINES[said.kind] || '';
    return badge(tone, mask(said.text), { dot: tone === 'good', icon: /^(warn|bad)$/.test(tone) ? 'warning' : null, title: said.title });
  }

  // Usage credits of the account in use: "Credits on", and the money spent this month when there is any.
  function creditLine(account) {
    const O = AD.copy.overview;
    const credit = AD.details.credit(account);
    const words = credit ? [credit.enabled ? O.creditsOn : null, credit.spent ? t(O.creditsSpent, { amount: credit.spent }) : null].filter(Boolean) : [];
    if (!words.length) return null;
    return el('p', { class: 'who__money', title: O.creditsTip, dataset: { tone: credit.spent && credit.share >= 50 ? 'high' : null } }, icon('card', { small: true }), el('span', null, words.join(' · ')));
  }

  // The big figure: what is left (or used) of the limit that binds, and when that one resets.
  function figure(account, ctx) {
    const O = AD.copy.overview;
    const { binding } = AD.model.limits(account, ctx);
    if (!binding) return el('p', 'figure-caption', ctx.loading ? AD.copy.loading.reading : O.waiting);
    const left = binding.reset === null || AD.model.held(account) ? 0 : ctx.until(binding.reset);       // no reset brings a held one back
    return el('div', 'figure-row',
      el('p', 'figure-line', el('span', { class: 'figure', dataset: { tone: AD.model.tone(binding.left) || null } }, `${AD.model.shown(binding.left, ctx)}%`),
        el('span', 'figure__unit', AD.accounts.unitOf(ctx))),
      el('p', 'figure-caption', t(O.limitCaption, { window: binding.name }),
        left > 0 ? ` · ${t(binding.state === 'out' && !binding.restricted ? O.backIn : O.resetsIn, { countdown: AD.countdown(left) })}` : null));
  }

  function inUseCard(ctx, app = TERMINALS) {
    const [O, H] = [AD.copy.overview, AD.copy.hero];
    const isCodex = app === 'codex';
    const key = isCodex ? 'codex' : 'inuse';
    const heading = ctx.away ? t(isCodex ? O.codexInUseOn : O.inUseOn, { mac: ctx.mac.name }) : isCodex ? O.codexInUse : O.inUse;
    const account = AD.model.inUse(app, ctx.state);
    if (!account) {
      // In a Linked Mac's own view: the server's pick of an account that can come here, or its reason that none can.
      const link = ctx.own && AD.macs ? AD.macs.nothing(app, ctx) : null;
      return card(key, heading, el('div', 'figure-block', el('p', 'ov-title', ctx.own ? O.nobodyHere : ctx.away ? O.nobodyThere : O.nobody),
        link || (ctx.own ? null : el('p', 'ov-line', isCodex ? O.codexNone : O.nobodyLine))));
    }
    const signedOut = AD.model.signedOut(account, ctx);
    const down = !ctx.loading && (signedOut || account.health === 'on_hold');
    const plan = account.plan ? account.plan[0].toUpperCase() + account.plan.slice(1) : null;
    const meta = [account.workspace ? mask(account.workspace) : null, plan, account.email ? mask(account.email) : null].filter(Boolean).join(' · ');
    const chip = AD.accounts.chip(account, ctx);
    const who = el('div', 'who', avatar(account.label, { size: 'large', active: !down, muted: down }),
      el('div', 'who__text', el('p', 'who__name', nameLink(account.label, account.id)), meta ? el('p', { class: 'who__meta', title: meta }, meta) : null,
        isCodex ? null : creditLine(account), chip ? el('p', 'who__chip', chip) : null));
    const found = AD.model.limits(account, ctx);
    const limits = [...found.columns.filter((limit) => limit.state !== 'none'), found.fable, ...found.extras].filter(Boolean);
    // Nothing works with it: words where the number was. The Sign-ins due card has the button; a Linked Mac's own view
    // has none for the Main Mac's sign-in, so there the card says where to sign in.
    const why = !signedOut ? mask((account.error || {}).message) : AD.accounts.borrowed(account, ctx) && account.place !== 'here' ? t(H.signedOutThere, { main: ctx.main }) : null;
    const foot = !isCodex && ctx.linked && AD.macs ? AD.macs.foot(account, ctx) : null;
    return card(key, heading, [
      who,
      isCodex && account.restriction && !down ? el('p', 'ov-line tone-warn', account.restriction) : null,
      down ? el('div', 'figure-block', el('p', 'ov-title', signedOut ? H.signedOut : AD.copy.row.onHold), why ? el('p', 'ov-line', why) : null)
        : [figure(account, ctx), el('div', 'limits', (isCodex ? limits.slice(0, 2) : limits).map((limit) => AD.accounts.limit(limit, account, ctx, { compact: true })))],
      foot,
      account.saved === false ? el('div', 'card__foot', el('span', null, AD.copy.row.notSaved),
        el('span', 'card__actions', button(AD.copy.row.save, () => AD.accounts.save(account), { kind: 'small', key: 'save', disabled: ctx.off }))) : null,
    ], { aside: isCodex ? codexStatus(ctx) : headline(account, ctx) });
  }

  function codexStatus(ctx) {
    const O = AD.copy.overview;
    const running = ctx.state.providers.codex.running;
    const n = running.consumers.length;
    const status = running.daemon === null ? O.codexUnknown : n ? many(n, O.codexRunning, O.codexRunningMany)
      : running.daemon ? O.codexDaemon : O.codexClosed;
    return el('span', 'ov-codex__status', icon('terminal', { small: true }), status);
  }

  function codexNext(ctx) {
    const O = AD.copy.overview;
    const auto = ctx.state.providers.codex.autoswitch;
    if (!auto || ctx.own || ctx.away) return null;
    const rows = codex(ctx);
    const pick = rows.find((one) => one.id === auto.next_up);
    const limit = pick && AD.model.limits(pick, ctx).binding;
    const alone = rows.every((one) => one.active);
    const at = ctx.display === 'used' ? auto.threshold : 100 - auto.threshold;
    const unit = AD.accounts.unitOf(ctx);
    const then = auto.ready.slice(1, 1 + QUEUE_SHOWN).map((id) => rows.find((row) => row.id === id)).filter(Boolean)
      .map((row) => {
        const tight = AD.model.limits(row, ctx).binding;
        const room = tight ? t(O.codexPick, { n: AD.model.shown(tight.left, ctx), unit, limit: tight.name }) : null;
        return { ...row, detail: room };
      });
    const waits = rows.filter((row) => !row.active && auto.skipped[row.id]).slice(0, QUEUE_SHOWN)
      .map((row) => ({ ...row, skip: auto.skipped[row.id] }));
    const tools = el('div', 'card__tools',
      button('', () => AD.app.run('settings', 'codex'), { kind: 'icon', icon: 'gear', label: O.codexSettings, title: O.codexSettings, key: 'codex-settings', disabled: ctx.connection !== 'ok' }),
      AD.parts.toggle(O.codexToggle, auto.enabled, (on) => AD.api.settings({ codex_autoswitch: on }),
        { disabled: ctx.off || ctx.readOnly || ctx.connection !== 'ok' }));
    return card('codex-next', O.codexNext, [
      pick ? el('div', 'ov-next', avatar(pick.label), el('div', 'who__text',
        el('p', 'who__name', nameLink(pick.label, pick.id)), limit ? el('p', 'who__meta', t(O.codexPick, { n: AD.model.shown(limit.left, ctx), unit, limit: limit.name })) : null),
        AD.accounts.act(pick, ctx, { primary: true }))
        : el('p', 'ov-line', ctx.loading ? AD.copy.loading.reading : alone ? O.codexAlone : O.codexUnavailable),
      !alone && pick ? el('p', 'ov-line', auto.enabled ? t(O.codexOn, { at, unit }) : O.codexOff) : null,
      auto.enabled && pick && auto.hold ? hold(auto, ctx) : null,
      !ctx.loading && then.length ? queueList('codex-then', O.then, then, true) : null,
      !ctx.loading && waits.length ? queueList('codex-waits', O.waitingList, waits, false) : null,
    ], { aside: tools });
  }

  // ---- Auto-switch ------------------------------------------------------------------------------------------

  // The last limit error auto-switch answered (providers.claude_cli.watch.last, counted and with its reaction time):
  // "Moved 2.2 s after Delta hit its weekly limit · 5:13 PM", or null.
  function reaction(ctx) {
    const O = AD.copy.overview;
    const last = (provider(ctx).watch || {}).last;
    const limit = last && O.reactionLimits[last.kind];
    if (!last || !last.counted || !isNumber(last.reaction_s) || !limit) return null;
    const account = terminals(ctx).find((one) => one.id === last.account);
    const seconds = String(Math.round(last.reaction_s * 10) / 10);
    return el('p', { class: 'ov-reaction', title: t(O.reactionTip, { seconds }) }, icon('bolt', { small: true }),
      el('span', null, t(O.reaction, { seconds, limit, label: account ? mask(account.label) : O.reactionSomeone, clock: AD.clock(last.at) })));
  }

  // For ten minutes, the way back from what auto-switch just did.
  function undo(auto, ctx) {
    const H = AD.copy.hero;
    const { last } = auto;
    const from = last && terminals(ctx).find((account) => account.id === last.from);
    if (!from || ctx.old || !last.undo_until || ctx.until(last.undo_until) <= 0) return null;
    return el('div', { class: 'card__foot', title: mask(last.reason) || null },
      el('span', null, t(H.switched, { label: mask(from.label), clock: AD.clock(last.at) })),
      el('span', 'card__actions', button(H.undo, () => AD.app.run('switch', { provider: TERMINALS, id: last.from }), { kind: 'small', key: 'undo', disabled: ctx.off })));
  }

  // Why auto-switch waits. Waiting for a job is not "On hold", which is what Claude does to an account.
  function hold(auto, ctx) {
    const O = AD.copy.overview;
    if (!auto.hold || ctx.old) return null;
    const job = ctx.running;
    const text = job && auto.hold.startsWith('Waiting for the ')
      ? (job.kind === 'switch' && AD.copy.app[job.provider] ? t(O.waitsSwitch, { app: AD.copy.app[job.provider] }) : O.waitsAction)
      : t(O.hold, { reason: mask(auto.hold) });
    return el('p', 'ov-hold', icon('pause', { small: true }), el('span', null, text));
  }

  function queueRow(row) {
    const why = row.detail || (row.skip ? mask(row.skip) : isNumber(row.room) ? t(AD.copy.overview.room, { n: Math.round(row.room) }) : '');
    return el('li', { class: 'queue__row', key: row.id }, nameLink(row.label, row.id), el('span', { class: 'queue__why', title: why }, why));
  }

  // One list of the queue. What takes over next is numbered; what auto-switch passes over is not.
  function queueList(key, heading, rows, numbered) {
    const id = `ov-queue-${key}`;
    return el('div', { key }, el('p', { class: 'queue__head', id }, heading),
      el(numbered ? 'ol' : 'ul', { class: ['queue', !numbered && 'queue--plain'], 'aria-labelledby': id }, rows.map(queueRow)));
  }

  function autoCard(ctx) {
    const [O, P] = [AD.copy.overview, AD.parts];
    const auto = provider(ctx).autoswitch;
    if (!auto) return null;
    const active = AD.model.inUse(TERMINALS, ctx.state);
    const parts = [];
    if (!auto.enabled) {
      parts.push(el('div', 'figure-block', el('p', 'ov-title', O.autoOff),
        el('p', 'ov-line', active ? t(O.autoOffLine, { label: mask(active.label) }) : O.autoOffNone)));
      const best = bestPick(ctx);
      if (best) {
        parts.push(el('p', 'ov-line', `${O.best} `, el('strong', null, nameLink(best.account.label, best.account.id)),
          isNumber(best.headroom) ? ` · ${t(O.left, { n: Math.round(best.headroom) })}` : null));
      }
    } else {
      // The account in use is never a target, so the queue leaves it out. The server's order is the order of use
      // (the soonest weekly reset first, unless set otherwise), so accounts it passes over can stand before the pick.
      // What takes over after the pick is listed first; the accounts passed over follow, each with its reason.
      const queue = (auto.next_up || []).filter((row) => !active || row.id !== active.id);
      const ready = queue.filter((row) => !row.skip);
      const pick = ready[0] || null;
      const then = ready.slice(1, 1 + QUEUE_SHOWN);
      const waits = queue.filter((row) => row.skip).slice(0, QUEUE_SHOWN);
      const at = ctx.display === 'used' ? auto.threshold : 100 - auto.threshold;
      const unit = AD.accounts.unitOf(ctx);
      if (pick) {
        parts.push(el('div', 'ov-next', avatar(pick.label), el('p', 'who__name', nameLink(pick.label, pick.id)),
          isNumber(pick.room) ? badge('accent', t(O.room, { n: Math.round(pick.room) }), { title: t(O.roomTip, { n: Math.round(pick.room), t: auto.threshold }) }) : null));
        parts.push(el('p', 'ov-line', active ? t(O.takesOver, { label: mask(active.label), at, unit }) : t(O.takesOverPlain, { at, unit })));
      } else {
        parts.push(el('div', 'figure-block', el('p', 'ov-title', O.noNext), el('p', 'ov-line', waits.length ? O.noNextLine : O.noNextAlone)));
      }
      parts.push(hold(auto, ctx));
      if (then.length) parts.push(queueList('then', O.then, then, true));
      if (waits.length) parts.push(queueList('waits', O.waitingList, waits, false));
      parts.push(reaction(ctx));
    }
    parts.push(undo(auto, ctx));
    const cut = ctx.off || ctx.linkDown || ctx.connection !== 'ok';
    const tools = el('div', 'card__tools',
      button('', () => AD.app.run('settings', 'autoswitch'), { kind: 'icon', icon: 'gear', label: O.autoSettings, title: O.autoSettings, key: 'auto-settings', disabled: ctx.connection !== 'ok' }),
      P.toggle(O.autoToggle, auto.enabled, (on) => AD.api.settings({ cli_autoswitch: on }), { disabled: cut }));
    return card('auto', O.auto, parts, { aside: tools });
  }

  /** The server's "most room right now" pick of a Claude Code account (auto-switch off): {account, headroom}, or null. */
  function bestPick(ctx) {
    const best = ((ctx.state.now_band || {}).best || {})[TERMINALS];
    if (!best || !best.account || best.state !== 'ok') return null;
    const account = terminals(ctx).find((one) => one.id === best.account);
    if (!account || account.active || account.excluded || !AD.model.way(account, ctx)) return null;
    return { account, headroom: isNumber(best.headroom) ? best.headroom : null };
  }

  // ---- Next reset ---------------------------------------------------------------------------------------------

  function resetCard(ctx) {
    const O = AD.copy.overview;
    const pick = AD.model.nextReset(ctx);
    const block = (...parts) => el('div', 'figure-block', parts);
    if (pick.kind === 'next') {
      const { account, limit } = pick;
      const left = ctx.until(limit.reset);
      const known = limit.left !== null;
      const out = limit.state === 'out';
      return card('reset', O.nextReset, [
        block(el('div', 'figure-row',
          el('p', 'figure-line', el('span', { class: 'figure', role: 'timer', 'aria-live': 'off' }, AD.countdown(left))),
          el('p', 'figure-caption', t(O.refillsAt, { clock: AD.clock(limit.reset) }))),
        el('p', 'ov-line', el('strong', null, nameLink(account.label, account.id)), ` · ${t(O.limitCaption, { window: limit.name })} · ${AD.accounts.valueOf(limit, ctx)}`)),
        meter(known ? AD.model.shown(limit.left, ctx) : 0, { large: true, out, tone: !known ? 'unknown' : out ? 'bad' : AD.model.tone(limit.left), ...AD.accounts.spoken(limit, ctx, 'card') }),
      ], { dataset: { kind: 'next', tier: left <= HOUR ? 'soon' : null } });
    }
    if (pick.kind === 'refilled') {
      return card('reset', O.nextReset, block(el('p', 'ov-title ov-title--icon', icon('check-circle'), O.refilled),
        el('p', 'ov-line', t(O.refilledLine, { label: mask(pick.account.label), window: String(pick.limit.name || '').toLowerCase() }))), { dataset: { kind: 'refilled' } });
    }
    const [title, text] = pick.kind === 'clear' ? [O.allClear, O.allClearLine] : [O.unknownTitle, O.unknownLine];
    return card('reset', O.nextReset, block(el('p', 'ov-title', title), el('p', 'ov-line', text)), { dataset: { kind: pick.kind } });
  }

  // ---- Fable 5.1 room -----------------------------------------------------------------------------------------

  function fableCard(ctx) {
    const [O, W] = [AD.copy.overview, AD.copy.windows];
    const board = ctx.loading ? [] : AD.model.fableBoard(ctx);
    const label = board.length ? board[0].limit.label : W.model;
    const heading = [fableMark(), t(O.fableRoom, { label })];
    if (!board.length) return card('fable', heading, el('p', 'ov-line', el('strong', null, O.noFable), ` — ${O.noFableLine}`));
    const leader = AD.model.fableLeader(board);
    const [top] = board;
    const room = (limit) => Math.round(limit.left);
    const row = ({ account, limit }, i) => el('li', { class: 'board__row', key: account.id, dataset: { leader: account.id === leader ? 'true' : null } },
      el('span', 'board__rank', account.id === leader ? icon('crown', { label: O.fableTag }) : String(i + 1)),
      el('span', 'board__name', nameLink(account.label, account.id)),
      meter(limit.left === null ? 0 : limit.left, { tone: limit.left === null ? 'unknown' : '', label: t(W.gauge, { window: limit.name }) }),
      el('span', 'board__value', limit.left === null ? O.notReported : t(O.left, { n: room(limit) })));
    return card('fable', heading, [
      leader ? el('div', 'figure-block', el('p', 'ov-title', nameLink(top.account.label, top.account.id)),
        el('p', 'ov-line', top.limit.reset !== null && ctx.until(top.limit.reset) > 0 ? t(O.leaderLine, { n: room(top.limit), clock: AD.clock(top.limit.reset) }) : t(O.left, { n: room(top.limit) })))
        : el('p', 'ov-title', O.tie),
      el('ol', { class: 'board', 'aria-label': t(O.fableRoom, { label }) }, board.slice(0, BOARD_SHOWN).map(row)),
    ]);
  }

  // ---- The column ---------------------------------------------------------------------------------------------

  function draw(ctx) {
    if (!shows(ctx)) return null;
    const cli = terminals(ctx).length > 0;
    const openai = codex(ctx).length ? [inUseCard(ctx, 'codex'), codexNext(ctx)] : [];
    if (!cli) return openai;
    if (ctx.own) return [inUseCard(ctx), ...openai];
    return [totalCard(ctx), dueCard(ctx), inUseCard(ctx), autoCard(ctx), ...openai, resetCard(ctx), fableCard(ctx)];
  }

  AD.app.view('overview', { name: 'the overview', draw });

  AD.overview = { shows, takes, bestPick };
})();
