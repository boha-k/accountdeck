/* AccountDeck 2 — plans. A job that changes an app's sign-in is planned by the server first (switch-plan). The sheet shows
 * the plan, and your answer goes back with the plan's id and a consent: "now", or "idle" (once nothing would be interrupted
 * any more). The server checks it once more; a plan that ran out, or no longer holds, comes back fresh in the same sheet.
 * One sheet serves every such job: switching (switch.js), saving, adding, recovering (signin.js, recover.js). What can
 * interrupt a session asks a second time, in that sheet too. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, button, maskEmail: mask } = AD.dom;
  const { steps, callout, waiting, quiet, more, sessions, check, list, named } = AD.parts;
  const t = (...args) => AD.t(...args);

  const PATIENCE_MS = 400;                     // another Mac may need longer to answer: the sheet then opens without its plan
  const SETTLE_MS = 10000;                     // a job that was just ended is out of the way by then
  const PAUSE_MS = 400;
  // Warnings that stand elsewhere in the sheet: under "Running now", in the numbers, or under what stays.
  const SAID = new Set(['busy', 'unknown', 'consumers', 'foreign', 'limited', 'rate_limited']);

  const pause = (ms) => new Promise((done) => { window.setTimeout(done, ms); });
  const sheetWords = () => AD.copy.sheet;
  const words = () => AD.copy.plan;
  // The Mac a flow runs on: the one on the page, or the one you sit at.
  const macOf = (flow, ctx) => (flow.here ? ctx.me : ctx.mac).name;

  /** What the buttons say for what a job does ("Switch", "Save"). They name the Mac while Macs are linked. */
  function verbs(ctx, purpose, mac = ctx.mac.name) {
    const S = sheetWords();
    const say = (plain, withMac) => t(named(ctx, plain, withMac), { verb: words().verbs[purpose], mac });
    return { ok: say('{verb}', S.verbOn), idle: say(S.whenIdle, S.whenIdleOn), now: say(S.rightNow, S.rightNow), anyway: say(S.interruptOk, S.interruptOkOn) };
  }

  // ---- What is running ------------------------------------------------------------------------------

  /** The processes a plan waits for: Claude Desktop's sessions, Codex's, agy's. */
  function running(plan) {
    const found = plan.running || {};
    if (plan.provider === 'claude') return (found.sessions || []).map((one) => ({ pid: one.pid, name: `“${one.name}”`, status: one.status }));
    const codex = plan.provider === 'codex' && plan.purpose === 'switch' ? found.codex_consumers || [] : [];
    const agy = plan.provider === 'antigravity' && plan.purpose !== 'capture' ? found.agy_consumers || [] : [];
    return [...codex, ...agy].map((one) => ({
      ...one, name: words().kinds[one.kind] || words().kinds.other, status: 'busy',
    }));
  }

  /** The sessions a switch right now would interrupt: those at work, or whose state nobody knows. */
  const working = (plan) => running(plan).filter((one) => one.status !== 'idle');

  function runningRows(flow, plan) {
    const S = sheetWords();
    const state = { busy: S.working, idle: S.idle };
    return running(plan).map((one) => ({
      key: String(one.pid), name: plan.provider === 'codex' ? `${one.name} (PID ${one.pid})` : one.name,
      busy: plan.provider === 'claude' && one.status !== 'idle',
      state: plan.provider !== 'claude' ? (one.started ? t(words().since, { clock: AD.clock(one.started) }) : null) : state[one.status] || words().unknown,
      action: plan.provider === 'codex' && ['tui', 'app_server_child'].includes(one.kind)
        ? button(S.codexEnd, () => stage(flow, { name: 'end', pid: one.pid }), { kind: 'destructive' }) : null,
    }));
  }

  /** What is different in `plan` from the one that was on screen, in words; '' when nothing the sheet shows is. */
  function changes(before, plan) {
    const W = words();
    const found = [];
    const [was, is] = [before.current, plan.current];
    if ((was && was.id) !== (is && is.id)) found.push(is ? t(W.inUse, { label: mask(is.label) }) : W.noneInUse);
    const [old, now] = [before, plan].map((one) => new Map(running(one).map((session) => [session.pid, session])));
    for (const [pid, { name, status }] of now) {
      if (!old.has(pid)) found.push(t(W.started, { name }));
      else if (old.get(pid).status !== status) found.push(t(status === 'idle' ? W.idleNow : W.workingNow, { name }));
    }
    for (const [pid, { name }] of old) if (!now.has(pid)) found.push(t(W.ended, { name }));
    return list(found);
  }

  // ---- The sheet ------------------------------------------------------------------------------------

  function show(flow) {
    if (flow.open) AD.sheet.redraw();
    else AD.sheet.open((ctx) => ({ onClose: () => { flow.open = false; flow.over = true; }, ...draw(flow, ctx) }));
    flow.open = true;
  }

  /** Go to a question inside the flow ({name: 'sure'} or {name: 'end', pid}), or back to the plan (null). Answers false: the
   * sheet stays. */
  function stage(flow, next) {
    flow.stage = next;
    AD.sheet.redraw();
    return false;
  }

  function draw(flow, ctx) {
    const { plan } = flow;
    const view = flow.view || 'plan';
    if (!plan) {
      const spec = flow.asking(ctx);
      return { view, waits: true, title: spec.title, body: [spec.top, flow.failed ? null : waiting(t(sheetWords().asking, { mac: ctx.mac.name }))], actions: [{ text: sheetWords().cancel }] };
    }
    if (flow.stage) return { view, size: 'alert', ...(flow.stage.name === 'end' ? endSession(flow, ctx) : sure(flow, ctx)) };
    return { view, ...review(flow, ctx) };
  }

  function review(flow, ctx) {
    const S = sheetWords();
    const { plan } = flow;
    const spec = flow.sheet(plan, ctx);
    const note = flow.note && callout(flow.note);
    if (plan.blockers.length) {
      const why = callout([el('p', null, S.blocked), plan.blockers.map((one) => el('p', null, mask(one.message)))]);
      return { title: spec.title, body: [spec.top, why], actions: [{ text: S.ok, default: true }] };
    }
    const rows = runningRows(flow, plan);
    const busy = plan.provider === 'claude' ? working(plan) : rows;
    const say = { ...verbs(ctx, plan.purpose, macOf(flow, ctx)), ...spec.verbs };
    const out = !!spec.out;                                         // to an account that is out, Return is Cancel
    const actions = [];
    if (spec.keep) {                                                // it ends something: the safe answer is the default
      actions.push({ text: spec.keep, default: true, run: flow.back }, { text: busy.length ? say.idle : say.ok, kind: 'destructive', arm: true, run: () => go(flow, busy.length ? 'idle' : 'now') });
    } else if (busy.length && say.idle) {
      if (plan.provider === 'claude') actions.push({ text: say.now, left: true, run: () => stage(flow, { name: 'sure' }) });
      actions.push({ text: S.cancel, default: out }, { text: say.idle, kind: out ? '' : 'primary', default: !out, run: () => go(flow, 'idle') });
    } else {
      actions.push({ text: S.cancel, default: out }, { text: say.ok, kind: out ? '' : 'primary', default: !out, run: () => go(flow, 'now', flow.remember ? { remember_idle: true } : {}) });
    }
    const unseen = plan.provider === 'claude' && plan.invisible && !busy.length && !/login/.test(plan.purpose);      // at its sign-in screen there are none
    return {
      title: spec.title,
      body: [
        note, spec.top, spec.how && spec.how.filter(Boolean).length ? el('p', null, mask(spec.how.filter(Boolean).join(' '))) : null, spec.steps,
        sessions(rows),
        plan.provider === 'claude' && busy.length && !spec.keep
          ? callout(t(busy.length === 1 ? S.desktopWarn : S.desktopWarnMany, { doing: words().doing[plan.purpose], n: busy.length })) : null,
        steps([...(spec.warnings || []), ...plan.warnings.filter((one) => !SAID.has(one.code)).map((one) => ({ text: one.message }))].map((one) => ({ icon: 'warning', tone: 'warn', ...one }))),
        more(S.moreTitle, stays(flow, plan)),
        quiet(unseen ? words().unseen : null), (spec.quiet || []).map(quiet), quiet(plan.tip),
        plan.remember_available && plan.provider === 'claude' && plan.purpose === 'switch' ? check(S.dontAsk, flow.remember, (on) => { flow.remember = on; }) : null,
      ],
      actions,
    };
  }

  // What the job leaves alone and what goes with the account.
  function stays(flow, plan) {
    if (!flow.details) return [];
    const S = sheetWords();
    if (plan.provider === 'codex') return [[S.stays, plan.preserved], [S.changes, plan.account_bound]];
    if (plan.provider !== 'claude') return [];
    const foreign = plan.warnings.filter((one) => one.code === 'foreign').map((one) => one.message);
    return [[S.stays, [...plan.preserved, ...foreign]], [S.changes, plan.account_bound], [words().closing, plan.stop_tier === 'managed' ? words().closingForced : '']];
  }

  // ---- What asks a second time ------------------------------------------------------------------------

  /** The words that name the sessions which end (Claude Desktop's, in quotes): {title, text}. */
  function ending(ctx, names, purpose = 'switch', mac = ctx.mac.name) {
    const S = sheetWords();
    const one = names.length === 1;
    const vars = { n: names.length, mac, doing: words().doing[purpose], session: names.join('').replace(/^“|”$/g, ''), sessions: list(names) };
    return {
      title: t(one ? named(ctx, S.interruptTitle, S.interruptTitleOn) : named(ctx, S.interruptMany, S.interruptManyOn), vars),
      text: t(one ? S.interruptBody : S.interruptBodyMany, vars),
    };
  }

  function sure(flow, ctx) {
    const { plan } = flow;
    const mac = macOf(flow, ctx);
    const { title, text } = ending(ctx, working(plan).map((one) => one.name), plan.purpose, mac);
    return {
      title, body: [flow.note && callout(flow.note), el('p', null, mask(text))],
      actions: [{ text: sheetWords().cancel, default: true, run: () => stage(flow, null) },
        { text: verbs(ctx, plan.purpose, mac).anyway, kind: 'destructive', arm: true, run: () => go(flow, 'now') }],
    };
  }

  function endSession(flow, ctx) {
    const W = words();
    return {
      title: t(named(ctx, W.endCodex, W.endCodexOn), { mac: ctx.mac.name }), body: el('p', null, W.endCodexBody),
      actions: [{ text: sheetWords().cancel, default: true, run: () => stage(flow, null) },
        { text: W.endCodexOk, kind: 'destructive', arm: true, run: () => end(flow, flow.stage.pid) }],
    };
  }

  async function end(flow, pid) {
    const { plan } = flow;
    await flow.act('stop-consumer', { provider: plan.provider, pid, plan_id: plan.plan_id });
    flow.plan = await settled(flow);                                // ending it has used the plan up
    flow.note = null;
    return stage(flow, null);
  }

  // ---- Asking and carrying out ------------------------------------------------------------------------

  const ask = async (flow) => (await flow.act('switch-plan', flow.ask)).plan;

  /** A plan made once the job before it is out of the way: that one is the "busy" in it. */
  async function settled(flow) {
    const from = performance.now();
    for (;;) {
      const plan = await ask(flow);
      if (!plan.blockers.some((one) => one.code === 'busy') || performance.now() - from > SETTLE_MS) return plan;
      await pause(PAUSE_MS);
    }
  }

  /** Carry the plan out with your consent. Answers false while the sheet has something new to say. */
  async function go(flow, consent, extra = {}) {
    const { plan } = flow;
    let result;
    try {
      result = await flow.act(flow.action, { provider: plan.provider, plan_id: plan.plan_id, consent, ...flow.send, ...extra });
    } catch (error) {
      if (await again(flow, error)) return false;
      throw error;
    }
    return flow.then ? flow.then(result) : undefined;
  }

  // A refusal that only wants you to look again: the notice about Google's terms, or a plan that no longer holds.
  async function again(flow, error) {
    if (error.code === 'notice_required') {
      notice(flow);
      return true;
    }
    if (!['needs_reconfirm', 'confirm_required', 'stale_plan'].includes(error.code)) return false;
    const plan = error.plan || await ask(flow);
    const what = changes(flow.plan, plan);
    flow.note = what ? t(sheetWords().reconfirm, { what }) : error.code === 'stale_plan' ? words().expired : words().changed;
    flow.plan = plan;
    flow.stage = null;
    show(flow);
    return true;
  }

  /** Ask for a plan and show it. The promise settles when its sheet is open (or nothing had to be asked), so the button that
   * was pressed stays busy until then. The flow:
   *   ask        what switch-plan needs: {provider, id} or {provider, purpose}
   *   action     the action that carries the plan out; `send`: what it needs besides the plan, the consent and the app
   *   view       the sheet's name
   *   sheet(plan, ctx)   its words: {title, top, how: [texts], steps, warnings, quiet: [texts], verbs: {ok, idle} where they
   *              aren't the usual ones, keep: the safe answer of a job that ends something}
   *   details    show "What stays and what changes"
   *   asking(ctx)   {title, top} for the sheet while another Mac still works the plan out
   *   straight(plan)   true when there is nothing to ask: it is carried out at once
   *   back       what the safe answer `keep` does; without it the sheet closes
   *   here       it runs on the Mac you sit at, whatever Mac is on the page
   *   then(result)   what follows once it was sent; what it answers is a button's answer
   * `plan` is one that is there already, and `note` what the sheet says about it. */
  async function open(flow, { plan = null, note = null } = {}) {
    const ctx = AD.app.context;
    Object.assign(flow, { act: (name, body) => ctx.action(name, body, flow.here ? { here: true } : {}), plan: null, note, stage: null, open: false, over: false, failed: false });
    let fresh = plan;
    if (!fresh) {
      const late = ctx.away && !flow.here && flow.asking ? window.setTimeout(() => show(flow), PATIENCE_MS) : null;
      try {
        fresh = await ask(flow);
      } catch (error) {
        flow.failed = true;
        if (flow.open) AD.sheet.redraw();
        if (error.code === 'notice_required') return notice(flow);
        throw error;
      } finally {
        window.clearTimeout(late);
      }
      if (flow.over) return undefined;                              // closed before the answer came
    }
    if (fresh.blockers.length && fresh.blockers[0].code === 'notice_required') return notice(flow);
    flow.plan = fresh;
    if (!fresh.blockers.length && flow.straight && flow.straight(fresh)) {
      const stay = await go(flow, 'now');
      if (stay !== false && flow.open) AD.sheet.close();
      return undefined;
    }
    return show(flow);
  }

  /** Google's terms for Antigravity, once, before the first Save, Add or Switch; then `next`. `act` sends to the Mac it is
   * about; `mac` names it, when it isn't the one you sit at. */
  function terms(act, next, mac = null) {
    const N = AD.copy.terms;
    AD.sheet.open({
      view: 'terms', title: N.title, body: [el('p', null, N.forbidden), el('p', null, t(N.how, { here: mac || N.here })), callout(N.risk)],
      actions: [{ text: sheetWords().cancel, default: true }, { text: sheetWords().continue, run: async () => { await act('agy-accept-notice', {}); await next(); } }],
    });
  }

  function notice(flow) {
    const { away, mac } = AD.app.context;
    return terms(flow.act, () => open(flow), away && !flow.here ? mac.name : null);
  }

  /** Follow a job this page started on the Mac you sit at: its report once it ended, 'waits' when it waits for sessions to end
   * (Needs you shows it then), null when nobody can say any more. */
  async function follow(op) {
    for (let missing = 0; missing < 8; missing += 1) {
      const { pending, report } = AD.app.context.mine;
      if (report && report.op === op) return report;
      if (pending && pending.id === op) {
        if (/^(waiting_idle|needs_reconfirm)$/.test(pending.phase)) return 'waits';
        missing = 0;
      }
      await pause(PAUSE_MS);
      await AD.api.poll();
    }
    return null;
  }

  AD.plans = { open, settled, working, ending, verbs, terms, follow };
})();
