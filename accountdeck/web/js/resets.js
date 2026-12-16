/* AccountDeck 2 — using a limit reset: one of an account's, or one of several accounts' when every one of them is out.
 * The server plans it first (reset-plan, which sends nothing to a provider); the sheet shows which reset it is, what it
 * refills, and that it can't be had back. use-reset goes out once, for the plan and the reset on screen. A plan that
 * changed is shown again. Without an answer it may have been sent, so that sheet sends nothing more. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, maskEmail: mask } = AD.dom;
  const { steps, callout, quiet, choices, account, off } = AD.parts;
  const t = (...args) => AD.t(...args);

  // Of a plan's warnings these are said otherwise: in the sheet's own words, or beside the reset they are about.
  const SAID = /^AccountDeck sends this request itself|^Some limit resets work only/;
  const BILLED = /extra usage/;                // only for an account that was charged for some
  const DOUBT = /not known yet/;

  const R = () => AD.copy.resets;
  const refuse = (text, status = 409) => { throw new AD.api.ApiError(text, { status }); };

  const nameOf = (reset) => {
    const title = reset.title || R().unnamed;
    return reset.count > 1 ? t(AD.copy.detail.times, { title, n: reset.count }) : title;
  };

  /** "Refills the weekly limits. Use by Nov 28.", and why it can't be used now, unless `said` says so already. */
  function facts(reset, said = []) {
    const D = AD.copy.detail;
    const why = reset.usable || said.includes(reset.reason) ? null : reset.reason;
    return [reset.restores ? t(D.refills, { what: reset.restores }) : null, reset.expires ? t(D.useBy, { date: AD.date(reset.expires) }) : D.never, why].filter(Boolean).join(' ');
  }

  const billed = (one) => ((one || {}).credits || []).some((credit) => credit.enabled && credit.used > 0);

  // The weekly limit of a Claude account still resets on its day; Codex starts its periods again.
  function effect(flow, one, ctx) {
    if (flow.provider === 'codex') return flow.plan.effects[0];
    const week = one && AD.model.limits(one, ctx).every.find((limit) => limit.kind === 'weekly');
    return week && week.reset && ctx.until(week.reset) > 0 ? t(AD.copy.sheet.useResetEffect, { when: AD.clock(week.reset) }) : R().effect;
  }

  // What can be chosen: the resets of the account the plan is for, and those of the other accounts as the page has them.
  function offered(flow, ctx) {
    const { plan, ids, only, provider } = flow;
    const that = plan.choices.filter((reset) => reset.key === only);
    return ids.flatMap((id) => {
      const rows = id === plan.account.id ? (that.length ? that : plan.choices) : ((account(provider, id, ctx.state) || {}).reset_credits || []).filter((reset) => reset.usable);
      return rows.map((reset) => ({ id, reset, value: `${id} ${reset.key}`, label: (account(provider, id, ctx.state) || plan.account).label }));
    });
  }

  function draw(flow, ctx) {
    const S = AD.copy.sheet;
    const { plan, key, provider } = flow;
    const one = account(provider, plan.account.id, ctx.state);
    const label = mask(plan.account.label);
    const rows = offered(flow, ctx);
    const [first] = rows;
    const blocked = plan.blockers.map((blocker) => blocker.message);
    const picture = rows.length > 1
      ? choices(R().choose, 'reset', rows.map(({ value, reset, label: whose }) => ({ value, name: flow.ids.length > 1 ? `${whose} · ${nameOf(reset)}` : nameOf(reset), what: facts(reset, blocked), disabled: !reset.usable })),
        `${plan.account.id} ${key}`, (value) => pick(flow, rows.find((row) => row.value === value)))
      : first && el('div', 'reset-item reset-item--sheet', icon('reset'), el('div', null, el('div', 'reset-item__name', nameOf(first.reset)), el('div', 'reset-item__what', facts(first.reset, blocked))));
    const spec = { view: 'use-reset', title: t(S.useResetTitle, { label }) };
    if (blocked.length) {
      return { ...spec, body: [picture, callout([S.blocked, ...blocked].map((text) => el('p', null, mask(text))))], actions: [{ text: S.ok, default: true }] };
    }
    const warnings = plan.warnings.filter((text) => !SAID.test(text) && (!BILLED.test(text) || billed(one)));
    return {
      ...spec,
      body: [
        flow.note && callout(flow.note), picture, el('p', null, effect(flow, one, ctx)),
        plan.choices.reduce((sum, reset) => sum + reset.count, 0) === 1 ? callout(S.useResetLast) : null,
        steps(warnings.filter((text) => DOUBT.test(text)).map((text) => ({ icon: 'warning', tone: 'warn', text }))),
        provider === 'codex' ? null : quiet(t(S.useResetHow, { label })), warnings.filter((text) => !DOUBT.test(text)).map(quiet),
      ],
      actions: [{ text: S.useReset, arm: true, disabled: !key || flow.sent || flow.asking, run: () => use(flow) }, { text: S.keepIt, default: true }],
    };
  }

  // Always a new sheet: its Use Limit Reset is off again for a moment, so a double click can't say yes to a new plan.
  const show = (flow) => AD.sheet.open((ctx) => draw(flow, ctx));

  async function ask(flow, id, key) {
    const { plan } = await flow.act('reset-plan', { id });
    const usable = (wanted) => plan.choices.some((reset) => reset.key === wanted && reset.usable);
    Object.assign(flow, { plan, key: [key, plan.default].find(usable) || null });
  }

  // The reset of another account needs that account's plan.
  async function pick(flow, { id, reset }) {
    if (id === flow.plan.account.id) flow.key = reset.key;
    else {
      flow.asking = true;
      AD.sheet.redraw();
      try { await ask(flow, id, reset.key); } finally { flow.asking = false; }
    }
    AD.sheet.redraw();
  }

  async function use(flow) {
    const { plan, key } = flow;
    try {
      await flow.act('use-reset', { id: plan.account.id, plan_id: plan.plan_id, choice: key });
      return undefined;
    } catch (error) {
      if (error.code === 'stale_plan' && !flow.again) {
        await ask(flow, plan.account.id, key);
        Object.assign(flow, { again: true, note: R().changed });
        show(flow);
        return false;
      }
      flow.sent = !error.status || error.code === 'stale_plan';      // no second try: look at the account first
      if (!error.status) refuse(R().noAnswer, 0);
      throw error;
    }
  }

  /** {provider, ids, key}: the accounts that can use one, the first one chosen; `key` names the very reset. */
  async function open({ provider, ids, key = null }) {
    const flow = { provider, ids, only: key, act: AD.app.context.action, plan: null, key: null, note: null, again: false, sent: false, asking: false };
    await ask(flow, ids[0], key);
    show(flow);
  }

  AD.app.command('use-reset', { run: open, off });
})();
