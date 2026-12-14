/* AccountDeck 2 — the numbers: what each limit of an account says at this moment, which one binds, who is signed out, who
 * can be switched to, and in which order accounts stand. Nothing is drawn here, and the only clock is the ctx of the
 * drawing: asking `ctx.until` has the page drawn again in time.
 * The rules are the server's (accountdeck/rules.py: window_state, band, pick_binding); keep the two in step. Two things the
 * page adds: a limit that hasn't started counts as 100% left, and a locked one as 0%. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const HOUR = 3600;                           // how long a refill is news, and when a reading counts as old
  const OUT = 0.5;                             // this much left, or less, is out
  const SHARED = new Set(['claude_cli', 'codex']);       // the Main Mac keeps these apps' sign-ins for every linked Mac

  const isNumber = (value) => typeof value === 'number' && Number.isFinite(value);
  const percent = (value) => Math.max(0, Math.min(100, value));

  // ---- Limits -----------------------------------------------------------------------------------------

  /* One limit, as the page shows it:
   *   id           the window's
   *   kind         session (the 5-hour one), weekly, model (a model's own weekly one) or other
   *   label, name  "5-hour", "Fable 5.1 weekly"; Antigravity's have the label of their column, "Gemini", and a name that
   *                says the window too, "Gemini 5-hour"
   *   left         percent left; null when it isn't known
   *   state        live · out · locked (by the provider) · refilled (within the last hour) · not_started · resetting, expected
   *                (its reset has passed and there is no reading since) · unknown · none (the provider gives this account no
   *                such limit) · off (not for this account) · amount (a count in place of a share)
   *   reset        when it resets, in Unix seconds, or null
   *   at           when it refilled (refilled)
   *   amount       the count (amount)
   *   elsewhere    the provider locked it, but the terminals don't depend on it */
  const limit = (fields) => ({ kind: 'other', left: null, state: 'unknown', reset: null, at: null, amount: null, elsewhere: false, ...fields });

  function fromWindow(win, account, ctx, label = win.label) {
    const now = ctx.now / 1000;
    const read = account.last_good_at || 0;
    const reset = isNumber(win.reset) ? win.reset : null;
    const left = isNumber(win.left) ? percent(win.left) : isNumber(win.used) ? 100 - percent(win.used) : null;
    const is = (state, value, at = null) => limit({ id: win.id, kind: win.kind, label, name: label, reset, state, left: value, at, elsewhere: win.blocked === 'locked_elsewhere' });
    if (win.blocked === 'locked') return is('locked', 0);
    if (!win.started) return is('not_started', 100);
    if (reset !== null && ctx.until(reset) <= 0 && read < reset) return is(now - read > HOUR ? 'expected' : 'resetting', null);
    if (win.severity === 'out') return is('out', 0);
    if (left === null) return is('unknown', null);
    if (win.refilled && now - win.refilled.confirmed <= HOUR) return is('refilled', left, win.refilled.at);
    return is('live', left);
  }

  /** The limit that binds: the known one with the least left, the first on a tie. Of those that are out it is the one that
   * resets last, because only then is the account back; one with no known reset comes after the others. Null when nothing
   * is known. */
  function tightest(limits) {
    const known = limits.filter((item) => item.left !== null);
    const out = known.filter((item) => item.left <= OUT);
    const end = (item) => (item.state === 'locked' || item.reset === null ? Infinity : item.reset);
    if (out.length) return out.reduce((last, item) => (end(item) > end(last) ? item : last));
    return known.length ? known.reduce((least, item) => (item.left < least.left ? item : least)) : null;
  }

  // The Claude apps and Codex: a 5-hour and a weekly limit, and any other the provider reports.
  function windowsOf(account, ctx) {
    const W = AD.copy.windows;
    const windows = account.windows || [];
    const others = account.other_windows || [];
    const find = (kind) => windows.find((win) => win.kind === kind && !win.model);
    const [five, week] = [find('session'), find('weekly')];
    const columns = [
      five ? fromWindow(five, account, ctx, W.five) : limit({ id: 'session', kind: 'session', label: W.five, name: W.five, state: week ? 'none' : 'unknown' }),
      week ? fromWindow(week, account, ctx, W.week) : limit({ id: 'weekly', kind: 'weekly', label: W.week, name: W.week }),
    ];
    const more = (list) => list.map((win) => fromWindow(win, account, ctx));
    const binding = more([...windows.filter((win) => win !== five && win !== week), ...others.filter((win) => win.gates)]);
    return { columns, others: binding, every: [...columns.filter((item) => item.state !== 'none'), ...binding, ...more(others.filter((win) => !win.gates))] };
  }

  // Antigravity reports groups of models, each with a 5-hour and a weekly window. A group speaks through its tighter one.
  function groupsOf(account, ctx) {
    const W = AD.copy.windows;
    const groups = (account.usage || {}).groups || [];
    const gemini = groups.find((group) => /gemini/i.test(group.name));
    const [other, ...further] = groups.filter((group) => group !== gemini);
    const read = (group, label) => [...((group || {}).buckets || [])]
      .sort((a, b) => (a.window !== '5h') - (b.window !== '5h')).map((bucket) => fromBucket(bucket, label, ctx));
    const all = [read(gemini, W.gemini), read(other, W.other), ...further.map((group) => read(group, group.name))];
    const speak = (limits, label) => tightest(limits) || limits[0] || limit({ id: label, label, name: label });
    return {
      columns: [speak(all[0], W.gemini), speak(all[1], W.other)],
      others: all.slice(2).filter((limits) => limits.length).map((limits) => speak(limits)),
      every: all.flat(),
    };
  }

  function fromBucket(bucket, label, ctx) {
    const W = AD.copy.windows;
    const [kind, span] = bucket.window === '5h' ? ['session', W.five] : bucket.window === 'weekly' ? ['weekly', W.week] : ['other', bucket.name];
    const reset = isNumber(bucket.resets_at) ? bucket.resets_at : null;
    const is = (state, left = null) => limit({ id: bucket.id, kind, label, name: `${label} ${span.toLowerCase()}`, reset, state, left, amount: bucket.amount });
    if (bucket.disabled) return is('off');
    if (!isNumber(bucket.remaining)) return is(isNumber(bucket.amount) ? 'amount' : 'unknown');
    if (reset !== null && ctx.until(reset) <= 0) return is('not_started', 100);      // full again: agy has no state for it
    const left = percent(bucket.remaining * 100);
    return left <= OUT ? is('out', 0) : is('live', left);
  }

  /** The limits of an account: `columns`, the two of the list; `others`, those without a column that can bind too (a model's
   * own weekly one); `every` one for the detail; and `binding`, the one the ring and the big number speak for, or null. */
  function limits(account, ctx) {
    const found = account.provider === 'antigravity' ? groupsOf(account, ctx) : windowsOf(account, ctx);
    return { ...found, binding: ctx.loading || signedOut(account, ctx) ? null : tightest([...found.columns, ...found.others]) };
  }

  /** What is left as the number on screen: left or used, as the setting says. The two always add up to 100. */
  function shown(left, ctx) {
    const used = Math.round(100 - left);
    return ctx.display === 'used' ? used : 100 - used;
  }

  /** '' while there is plenty, warn under 20% left, bad under 5%, unknown without a reading: the server's `severity`. */
  function tone(left) {
    if (left === null || left === undefined) return 'unknown';
    return left < 5 ? 'bad' : left < 20 ? 'warn' : '';
  }

  // ---- Accounts ---------------------------------------------------------------------------------------

  /** The accounts of an app. Antigravity's stand apart in the state and don't name their app. */
  function accounts(app, state) {
    if (app !== 'antigravity') return (state.accounts || []).filter((account) => account.provider === app);
    return (((state.providers || {}).antigravity || {}).accounts || []).map((account) => ({ ...account, provider: app }));
  }

  /** The account in use in an app, or null. */
  const inUse = (app, state) => accounts(app, state).find((account) => account.active) || null;

  /** Nothing works with this account until somebody signs in to it again. */
  function signedOut(account, ctx) {
    if (account.place === 'nowhere') return true;            // no Mac holds its sign-in any more
    if (account.provider === 'antigravity') return (account.error || {}).code === 'reauth_required';
    if ((account.credential || {}).state === 'reauth_required') return true;
    return account.provider === 'claude_cli' && (account.state === 'needs_signin' || account.health === 'needs_signin'
      || (isNumber(account.login_ends_at) && ctx.until(account.login_ends_at) <= 0));
  }

  /** The command that puts an account to use: 'switch'; 'borrow' where its sign-in comes over from the Main Mac; null when
   * it can't be, or is already. */
  function way(account, ctx) {
    if (account.active || account.saved === false || signedOut(account, ctx)) return null;
    if (ctx.own && SHARED.has(account.provider) && (account.link_actions || []).includes('use_here')) return 'borrow';
    return account.switchable && !waits(account) ? 'switch' : null;
  }

  /** E4: an account another Mac added, which no switch goes to until the owner accepts it at the Main Mac (SPEC §0A A18,
   * A21: anything but `accepted` true waits). */
  const waits = (account) => !!account.brought && account.brought.accepted !== true;

  /** The choices of the list's sort button, in the order of AD.copy.list.sorts. */
  const SORTS = ['room', 'weekly', 'session', 'fable', 'reset', 'manual'];

  /** Accounts in the order of one of SORTS. Most left first; at zero the soonest back; without a reading last, then those on
   * hold, then those signed out. 'manual' is the owner's own order, as it is, and the one that settles every tie. While the
   * first readings aren't in, the last ones known decide, so that the rows needn't move when they come. */
  function ranked(list, sort, ctx) {
    const owners = [...list].sort((a, b) => (a.sort_order || 0) - (b.sort_order || 0));
    if (sort === 'manual') return owners;
    const speaks = {
      room: (found) => found.binding,
      weekly: (found) => tightest(found.every.filter((item) => item.kind === 'weekly')),
      session: (found) => tightest(found.every.filter((item) => item.kind === 'session')),
      fable: (found) => tightest(found.every.filter((item) => item.kind === 'model' && /^fable/i.test(item.label))),
      reset: (found) => found.every.find((item) => item.kind === 'weekly') || null,
    }[sort];
    const back = (item) => (item && item.reset !== null && item.state !== 'locked' ? item.reset : Infinity);
    const rows = owners.map((account) => {
      const spoken = speaks(limits(account, { ...ctx, loading: false }));
      const left = spoken && spoken.left !== null ? spoken.left : -1;
      return { account, back: back(spoken), left: sort === 'reset' ? 0 : left, group: signedOut(account, ctx) ? 2 : account.health === 'on_hold' ? 1 : 0 };
    });
    const byBack = (a, b) => (a.back === b.back ? 0 : a.back - b.back);
    return rows.sort((a, b) => a.group - b.group || b.left - a.left || (a.left <= OUT ? byBack(a, b) : 0)).map((row) => row.account);
  }

  /** The account to offer when none is in use: the one with the most room, of those auto-switch may use. */
  function best(app, ctx) {
    const able = accounts(app, ctx.state).filter((account) => way(account, ctx) && !account.excluded && account.health !== 'on_hold');
    return ranked(able, 'room', ctx).find((account) => {
      const { binding } = limits(account, ctx);
      return !binding || binding.left > OUT;
    }) || null;
  }

  // A job no longer holds its Mac's one place for a job in these phases (operations.py TERMINAL_PHASES).
  const OVER = new Set(['done', 'unconfirmed', 'failed', 'cancelled', 'needs_reconfirm']);

  /** The job that runs on the Mac `state` describes, or null. That Mac takes one job at a time and refuses every switch
   * meanwhile (operations.py submit, the plans' `busy`), so Switch is off there and the list says why; a sign-in that is
   * asked for from the Main Mac waits for it by itself. */
  function running(state) {
    const pending = (state || {}).pending;
    return pending && !OVER.has(pending.phase) ? pending : null;
  }

  AD.model = { OUT, SHARED, SORTS, limits, tightest, shown, tone, accounts, inUse, signedOut, way, waits, ranked, best, running };
})();
