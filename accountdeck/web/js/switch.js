/* AccountDeck 2 — switching: the sheet behind every Switch, with the account in use and the one you picked side by side, and
 * Switch Now… for a switch that waits until Claude is idle. The plan and its questions are plans.js's; here is what each app
 * says. Claude Code moves at its next message, so nothing is asked about sessions; Claude Desktop closes and opens again;
 * Codex and agy read their sign-in when they start, so their sessions are waited for and never interrupted. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, maskEmail: mask } = AD.dom;
  const { swap, callout, account, list, named, off } = AD.parts;
  const t = (...args) => AD.t(...args);

  const isOut = (item) => item.primary && item.state === 'out';
  // "5-hour", "weekly", "Fable 5.1 weekly", "Gemini weekly": inside a sentence.
  const limitName = (name) => name.replace(/^Weekly/, 'weekly');

  // The page's own row says more than the plan's: Antigravity's limits are only in it.
  function pair(ctx, plan, { provider, id }) {
    const rows = [plan ? account(provider, (plan.current || {}).id, ctx.state) : AD.model.inUse(provider, ctx.state), account(provider, id, ctx.state)];
    return plan ? [rows[0] || plan.current, rows[1] || plan.target] : rows;
  }

  /** The limit that keeps the account you picked from working longest, with when it is back: [{window, reset}], or []. From
   * the page's row, which has them for every app (its ring speaks for the same one), else from the plan's target. */
  function outs(ctx, plan, row) {
    if (row && row !== plan.target) {
      const { binding } = AD.model.limits(row, ctx);
      return binding && binding.state === 'out' ? [{ window: limitName(binding.name || binding.label), reset: binding.restricted ? null : binding.reset }] : [];
    }
    const found = (plan.target.windows || []).filter(isOut);
    const last = found.reduce((one, item) => (one && (one.reset === null || (item.reset !== null && one.reset >= item.reset)) ? one : item), null);
    return last ? [{ window: limitName(last.label), reset: last.reset }] : [];
  }

  /** The server's "over your auto-switch threshold", for the terminals, in the unit the page shows its numbers in. */
  function held(ctx, plan, label) {
    const found = plan.warnings.find((one) => one.code === 'rate_limited');
    if (!found) return [];
    const W = AD.copy.plan;
    const used = ctx.display === 'used';
    const point = ((ctx.state.settings || ctx.mine.settings) || {}).cli_threshold;      // kept as a share used
    const last = Number((/(\d+)%/.exec(found.message) || [])[1]) || 99;                  // the server's DRAIN_CEILING
    if (typeof point !== 'number') return [{ text: found.message }];
    return [{ text: t(used ? W.heldUsed : W.held, { label, at: used ? point : 100 - point, last: used ? last : 100 - last }) }];
  }

  const TITLES = {
    claude_cli: ['switchTerminals', 'switchTerminalsOn'], codex: ['switchCodex', 'switchCodexOn'],
    claude: ['switchDesktop', 'switchDesktopOn'], antigravity: ['switchAgy', 'switchAgyOn'],
  };

  function head(ctx, plan, asked) {
    const [before, after] = pair(ctx, plan, asked);
    const label = after ? mask(after.label) : '';
    if (asked.provider === 'codex' && ctx.state.providers.codex.new_login === asked.id) {
      return { title: t(AD.copy.sheet.codexReplace, { label }), top: AD.parts.subject(label, after && after.email), replace: true };
    }
    return {
      title: t(AD.copy.sheet[TITLES[asked.provider][ctx.linked ? 1 : 0]], { mac: ctx.mac.name, label }),
      top: swap(ctx, asked.provider, before, after),
    };
  }

  // What this app does with the sign-in, for this plan.
  const HOW = {
    claude_cli: (ctx, vars) => [t(named(ctx, AD.copy.sheet.termHow, AD.copy.sheet.termHowOn), vars)],
    codex: (ctx, vars, runs) => [runs ? AD.copy.sheet.codexHow : t(AD.copy.plan.codexNext, vars)],
    antigravity: (ctx, vars, runs) => [runs ? AD.copy.sheet.agyHow : t(AD.copy.plan.agyNext, vars)],
    claude: (ctx, vars, runs) => {
      const [S, W] = [AD.copy.sheet, AD.copy.plan];
      return [t(runs ? named(ctx, S.desktopHow, S.desktopHowOn) : named(ctx, W.desktopOpens, W.desktopOpensOn), vars)];
    },
  };
  const RUNS = {
    claude_cli: () => false, codex: (plan) => plan.running.codex_consumers.length > 0,
    antigravity: (plan) => (plan.running.agy_consumers || []).length > 0, claude: (plan) => plan.running.desktop,
  };
  const IDLE = { codex: ['codexWhen', 'codexWhenOn'], antigravity: ['agyWhen', 'agyWhenOn'] };

  function words(asked) {
    return (plan, ctx) => {
      const [S, W] = [AD.copy.sheet, AD.copy.plan];
      const { provider } = asked;
      const { title, top, replace } = head(ctx, plan, asked);
      const vars = { mac: ctx.mac.name, label: mask(plan.target.label), old: plan.current ? mask(plan.current.label) : '' };
      const when = IDLE[provider] && IDLE[provider][ctx.linked ? 1 : 0];
      if (replace) return { title, top, how: [S.codexReplaceHow], verbs: { ok: S.codexReplaceOk, idle: S.codexWhen } };
      const agy = provider === 'antigravity';
      // In the page's own words, so that they say the limit and the time as the numbers above them do; for every app.
      const out = outs(ctx, plan, pair(ctx, plan, asked)[1]);
      return {
        title, top, out: out.length > 0,
        how: [...HOW[provider](ctx, vars, RUNS[provider](plan)), plan.saves_outgoing ? t(S.savesOld, vars) : null],
        warnings: [
          ...out.map(({ window, reset }) => ({ text: t(reset ? W.out : W.outOpen, { label: vars.label, window, when: reset ? AD.clock(reset) : '' }) })),
          ...held(ctx, plan, vars.label),
        ],
        quiet: agy ? [W.agyUnseen, ctx.state.providers.antigravity.t3_code ? S.agyT3 : null] : [],
        verbs: when ? { idle: t(S[when], vars) } : {},
      };
    };
  }

  /** The sheet behind Switch, for {provider, id}; with `op` the plan of a switch that waited and asks once more. */
  function open({ provider, id, op }) {
    const ctx = AD.app.context;
    const to = account(provider, id, ctx.state);
    // On a Linked Mac's own view the sign-in comes from the Main Mac: linking does that (macs.js).
    if (to && (to.link_actions || []).includes('use_here')) return AD.app.run('borrow', { provider, id });
    const pending = ctx.state.pending;
    const waited = op && pending && pending.id === op && pending.plan;
    return AD.plans.open({
      view: 'switch', ask: { provider, id }, action: 'switch', send: { id }, details: ['claude', 'codex'].includes(provider),
      sheet: words({ provider, id }), asking: (now) => head(now, null, { provider, id }),
      // "Ask before switching when Claude is idle" is off, and Claude is idle.
      straight: (plan) => provider === 'claude' && plan.confirmation_required === false,
    }, waited ? { plan: waited, note: AD.copy.plan.waited } : {});
  }

  // ---- Switch Now…, for one that waits ----------------------------------------------------------------

  /** The wait is given up and the switch planned again, to run now. The sessions it ends are named first, and once more when
   * another one has started to work in between. {op, provider, id} of the switch that waits. */
  function interrupt({ op, provider, id }) {
    const { state, action } = AD.app.context;
    const { pending } = state;
    if (!pending || pending.id !== op) return undefined;                    // it went on by itself
    const asked = { ask: { provider, id }, act: action };
    let names = (pending.waiting_on || []).filter((one) => one.status !== 'idle').map((one) => `“${one.name}”`);
    let waits = true;
    let note = null;
    if (!names.length) return run();
    return show();

    function show() {
      AD.sheet.open((ctx) => {
        const { title, text } = AD.plans.ending(ctx, names);
        return {
          view: 'interrupt', size: 'alert', title, body: [note && callout(note), el('p', null, mask(text))],
          actions: [{ text: AD.copy.sheet.cancel, default: true }, { text: AD.plans.verbs(ctx, 'switch').anyway, kind: 'destructive', arm: true, run }],
        };
      });
    }

    async function run() {
      if (waits && (await action('cancel', { op })).queued) {
        AD.toast(t(AD.copy.needs.requestLate, { main: AD.app.context.mac.name }), 'info');
        return undefined;
      }
      waits = false;
      const plan = await AD.plans.settled(asked);
      if (plan.blockers.length) {
        const given = t(AD.copy.plan.givenUp, { label: mask(pending.label || '') });
        throw new AD.api.ApiError([given, ...plan.blockers.map((one) => one.message)].join(' '), { status: 409 });
      }
      const working = AD.plans.working(plan).map((one) => one.name);
      const more = working.filter((name) => !names.includes(name));
      if (!more.length) return void await action('switch', { provider, id, plan_id: plan.plan_id, consent: 'now' });
      note = names.length ? t(AD.copy.sheet.reconfirm, { what: list(more.map((name) => t(AD.copy.plan.workingNow, { name }))) }) : null;
      names = working;
      show();
      return false;
    }
  }

  AD.app.command('switch', { run: open, off });
  AD.app.command('interrupt', { run: interrupt, off });
})();
