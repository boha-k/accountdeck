/* AccountDeck 2 — one account's detail, on demand, under its row: the limits the row doesn't show, each with its bar, the
 * facts, the limit resets, and what can be done with the account. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail } = AD.dom;
  const { t } = AD;

  const DAY = 86400;

  // The limits the row itself doesn't show (`shown`, their ids), and a sentence about one that needs it.
  function bars(account, ctx, shown) {
    const D = AD.copy.detail;
    const { every } = AD.model.limits(account, ctx);
    const rows = AD.model.signedOut(account, ctx) ? [] : every.filter((limit) => !shown.includes(limit.id));
    const said = [account.temporary_limit ? D.temporary : null, every.some((limit) => limit.elsewhere) ? D.locked : null].filter(Boolean);
    if (!rows.length && !said.length) return null;
    return el('div', 'detail__limits', rows.length ? el('div', 'detail__bars', rows.map((limit) => AD.accounts.limit(limit, account, ctx, { name: limit.name }))) : null,
      said.map((text) => el('p', 'tone-muted', text)));
  }

  // ---- Facts --------------------------------------------------------------------------------------------

  // "Jan 12 (in 29 days)", counted as days of the calendar. A Claude Desktop sign-in only says how many days it has left.
  function signedInUntil(account, ctx) {
    const given = (account.credential || {}).session_expires_in_days;
    const at = account.login_ends_at || (typeof given === 'number' ? ctx.now / 1000 + given * DAY : null);
    const left = at === null ? 0 : ctx.until(at);
    const midnight = (time) => new Date(time).setHours(0, 0, 0, 0) / 1000;
    const days = Math.round((midnight(at * 1000) - midnight(ctx.now)) / DAY);
    return left > 0 ? t(AD.copy.detail.until, { date: AD.date(at), countdown: AD.age(days > 1 ? days * DAY : left) }) : null;
  }

  // The Mac that has the sign-in now: the Main Mac, unless another one uses or holds the account. Nothing while that isn't
  // known, as during a move.
  function keptOn(account, ctx) {
    if (!ctx.linked || !AD.model.SHARED.has(account.provider)) return null;
    const user = AD.accounts.borrowed(account, ctx) && account.active ? ctx.mac.name : account.in_use_on;
    if (user && user !== ctx.main) return t(AD.copy.detail.movedHere, { mac: user });
    const holder = ctx.macs.find((mac) => (mac.holds || []).some((held) => held.account === account.id && held.provider === account.provider));
    return holder ? holder.name : { main: ctx.main, here: ctx.mac.name }[account.place] || null;
  }

  /** An account's usage credits, real money at API prices: {enabled, spent: "$12.50" this month or null, limit: "$50" or
   * null, share: the percentage of the monthly limit spent, or null}; null when Claude reports none for it. */
  function credit(account) {
    const one = (account.credits || []).find((row) => row && row.label === 'Usage credits');
    if (!one) return null;
    const money = (amount) => {
      const value = amount / 10 ** (one.exponent === undefined || one.exponent === null ? 2 : one.exponent);
      return value.toLocaleString('en-US', { style: 'currency', currency: one.currency || 'USD', minimumFractionDigits: Number.isInteger(value) ? 0 : 2 });
    };
    const used = typeof one.used === 'number' && one.used > 0 ? one.used : 0;
    const share = used && one.limit > 0 ? (used / one.limit) * 100 : typeof one.percent === 'number' ? one.percent : null;
    return { enabled: one.enabled === true, spent: used ? money(used) : null, limit: one.limit > 0 ? money(one.limit) : null, share };
  }

  // What Claude charged past the limits this month.
  function extraUsage(account) {
    const D = AD.copy.detail;
    const found = credit(account);
    if (!found || !found.enabled) return null;
    const text = !found.spent ? D.extraOn : found.limit ? t(D.spent, { used: found.spent, limit: found.limit }) : t(D.spentOpen, { used: found.spent });
    return el('span', { title: D.extraHelp }, text);
  }

  function allowance(details, ctx) {
    const D = AD.copy.detail;
    const { used, limit, unit = 'credit', resetsAt } = details || {};
    const numeric = (n) => (typeof n === 'number' || (typeof n === 'string' && n.trim())) && Number.isFinite(Number(n));
    if (!['credit', 'usd'].includes(unit) || !numeric(used) || !(limit === 'unlimited' || numeric(limit))) return null;
    const amount = (n) => Number(n).toLocaleString(undefined, unit === 'usd'
      ? { style: 'currency', currency: 'USD', maximumFractionDigits: 4 } : { maximumFractionDigits: 4 });
    const words = limit === 'unlimited' ? t(D.noCap, { used: amount(used) }) : t(D.allowance, { used: amount(used), limit: amount(limit) });
    const reset = Number.isFinite(resetsAt) && ctx.until(resetsAt) > 0 ? t(D.refill, { when: AD.date(resetsAt) }) : null;
    return [words, reset].filter(Boolean).join(' · ');
  }

  function codexFacts(account, ctx) {
    if (account.provider !== 'codex') return [];
    const D = AD.copy.detail;
    const facts = [];
    for (const row of account.credits || []) {
      const cap = allowance(row.details, ctx);
      if (cap) {
        facts.push([row.details.unit === 'usd' ? row.label : t(D.inCredits, { label: row.label }), cap]);
        continue;
      }
      const balance = typeof row.balance === 'number' || (typeof row.balance === 'string' && row.balance.trim())
        ? Number(row.balance) : null;
      const amount = row.unlimited === true ? D.unlimited : Number.isFinite(balance)
        ? balance.toLocaleString(undefined, { maximumFractionDigits: 4 })
        : row.hasCredits === true ? D.hasCredits : row.hasCredits === false ? D.noCredits : null;
      if (amount) facts.push([row.label, amount]);
    }
    const usage = account.tokens || {};
    const tokens = Number.isSafeInteger(usage.lifetimeTokens) ? 'lifetimeTokens' : 'totalTokens';
    for (const key of [tokens, 'peakDailyTokens', 'currentStreakDays', 'longestStreakDays', 'longestRunningTurnSec']) {
      const value = usage[key];
      if (!Number.isSafeInteger(value) || value < 0) continue;
      const text = key.endsWith('Days') ? (value === 1 ? D.day : t(D.days, { n: value }))
        : key.endsWith('Sec') ? AD.countdown(value) : value.toLocaleString();
      facts.push([D[key], text]);
    }
    return facts;
  }

  // How old its numbers are, and why they are not newer.
  function checked(account, ctx) {
    const D = AD.copy.detail;
    const now = ctx.now / 1000;
    const at = account.provider === 'antigravity' ? (account.usage || {}).at : account.last_good_at;
    const why = [
      account.live_expired ? D.whyMessage : null,
      account.paused_until > now ? t(D.whyPaused, { clock: AD.clock(account.paused_until) }) : null,
      account.error && account.error.message ? t(D.whyError, { error: maskEmail(account.error.message) }) : null,
    ].filter(Boolean);
    return [at ? `${AD.age(now - at)} ago` : AD.copy.hero.noReading, why.map((text) => el('p', 'tone-muted', text))];
  }

  function facts(account, ctx) {
    const D = AD.copy.detail;
    const plan = account.plan ? account.plan[0].toUpperCase() + account.plan.slice(1) : null;
    const rows = [
      [D.email, account.email ? el('span', 'selectable', maskEmail(account.email)) : null],
      [D.workspace, account.workspace ? maskEmail(account.workspace) : null],
      [D.restriction, account.restriction],
      [D.plan, plan],
      [D.signedIn, signedInUntil(account, ctx)],
      [D.where, keptOn(account, ctx)],
      [D.extra, extraUsage(account)],
      ...codexFacts(account, ctx),
      [D.checked, checked(account, ctx)],
    ];
    return el('dl', 'facts', rows.filter(([, value]) => value).map(([name, value]) => [el('dt', null, name), el('dd', null, value)]));
  }

  // ---- Limit resets ---------------------------------------------------------------------------------------

  function resetItem(reset, account, ctx) {
    const D = AD.copy.detail;
    const { provider, id } = account;
    const { usable } = AD.accounts.resetsOf(account, ctx);
    const what = [
      reset.restores ? t(D.refills, { what: reset.restores }) : null,
      reset.expires ? t(D.useBy, { date: AD.date(reset.expires) }) : D.never,
      reset.usable ? null : reset.reason,
    ].filter(Boolean).join(' ');
    const title = reset.count > 1 ? t(D.times, { title: reset.title, n: reset.count }) : reset.title;
    return el('div', { class: 'reset-item', key: reset.key }, icon('reset'),
      el('div', null, el('div', 'reset-item__name', maskEmail(title)), el('div', 'reset-item__what', maskEmail(what))),
      button(D.use, () => AD.app.run('use-reset', { provider, ids: [id], key: reset.key }), { disabled: ctx.off || !usable || !reset.usable }));
  }

  function resets(account, ctx) {
    const { count, doubt } = AD.accounts.resetsOf(account, ctx);
    if (!count && !doubt) return null;
    const rows = account.reset_credits || [];
    const { blocked, note } = account.resets;
    // A reason that stands beside every one of them is not said twice.
    const said = doubt ? t(AD.copy.detail.resetDoubt, { clock: AD.clock(doubt.since) }) : [blocked, note].find((text) => text && !rows.some((row) => row.reason === text));
    return el('div', 'detail__resets', said ? el('p', doubt ? 'tone-warn' : 'tone-muted', maskEmail(said)) : null, rows.map((row) => resetItem(row, account, ctx)));
  }

  // ---- What can be done ---------------------------------------------------------------------------------------

  function actions(account, ctx) {
    const asButton = ({ text, run, disabled, destructive }) => button(text, run, { disabled, kind: destructive ? 'destructive' : '' });
    if (account.saved === false) return [button(AD.copy.row.save, () => AD.accounts.save(account), { disabled: ctx.off })];
    if (AD.accounts.borrowed(account, ctx)) return AD.accounts.linkEntries(account, ctx)[1].map(asButton);
    if (AD.accounts.importing(account, ctx)) return [];
    const { rename, leaveOut, remove } = AD.accounts.deckActions(account, ctx);
    return [rename, leaveOut, remove].filter(Boolean).map(asButton);
  }

  /** The detail of one account, when it is the open one; else null. `shown`: the ids of the limits its row shows. */
  function draw(account, ctx, shown = []) {
    if (!AD.accounts.isOpen(account, ctx)) return null;
    const below = actions(account, ctx);
    return el('li', { class: 'detail', id: 'detail', key: `detail ${account.id}` },
      bars(account, ctx, shown), facts(account, ctx), resets(account, ctx), below.length ? el('div', 'detail__actions', below) : null);
  }

  AD.details = { draw, credit };
})();
