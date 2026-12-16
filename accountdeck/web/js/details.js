/* AccountDeck 2 — one account's detail, on demand: under its row, or as a card under the blue one for the account in use.
 * Every limit with its bar (under the blue card only those it doesn't show), the facts, the limit resets, and what can be
 * done with the account. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, meter, maskEmail } = AD.dom;
  const { t } = AD;

  const DAY = 86400;

  function bar(limit, ctx) {
    const value = limit.left === null ? null : AD.model.shown(limit.left, ctx);
    return el('div', { class: 'limit', key: limit.id },
      el('div', 'limit__line',
        el('strong', 'num', value === null ? limit.name : t(AD.copy.hero.other, { window: limit.name, value })),
        el('span', 'num', AD.accounts.timing(limit, ctx, 'detail'))),
      meter(value || 0, { tone: AD.model.tone(limit.left), ...AD.accounts.spoken(limit, ctx, 'detail') }),
      limit.elsewhere ? el('p', 'tone-muted', AD.copy.detail.locked) : null);
  }

  function bars(account, ctx, onCard) {
    const { every, columns, binding } = AD.model.limits(account, ctx);
    const rows = AD.model.signedOut(account, ctx) ? [] : every.filter((limit) => !onCard || ![...columns, binding].some((one) => one && one.id === limit.id));
    const temporary = account.temporary_limit ? el('p', 'tone-muted', AD.copy.detail.temporary) : null;
    return rows.length || temporary ? el('div', 'detail__limits', rows.map((limit) => bar(limit, ctx)), temporary) : null;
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

  // Real money, at API prices: what Claude charged past the limits this month.
  function extraUsage(account) {
    const D = AD.copy.detail;
    const credit = (account.credits || []).find((one) => one.label === 'Usage credits' && one.enabled);
    if (!credit) return null;
    const money = (amount) => {
      const value = amount / 10 ** (credit.exponent === undefined || credit.exponent === null ? 2 : credit.exponent);
      return value.toLocaleString('en-US', { style: 'currency', currency: credit.currency || 'USD', minimumFractionDigits: Number.isInteger(value) ? 0 : 2 });
    };
    const text = !credit.used ? D.extraOn : credit.limit ? t(D.spent, { used: money(credit.used), limit: money(credit.limit) }) : t(D.spentOpen, { used: money(credit.used) });
    return el('span', { title: D.extraHelp }, text);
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
      [D.plan, plan],
      [D.signedIn, signedInUntil(account, ctx)],
      [D.where, keptOn(account, ctx)],
      [D.extra, extraUsage(account)],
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

  /** The detail of one account, when it is the open one; else null. `onCard`: it stands under the blue card, as a card. */
  function draw(account, ctx, onCard = false) {
    if (!AD.accounts.isOpen(account, ctx)) return null;
    const below = actions(account, ctx);
    return el(onCard ? 'div' : 'li', { class: ['detail', onCard && 'panel detail--card'], id: 'detail', key: `detail ${account.id}` },
      bars(account, ctx, onCard), facts(account, ctx), resets(account, ctx), below.length ? el('div', 'detail__actions', below) : null);
  }

  AD.details = { draw };
})();
