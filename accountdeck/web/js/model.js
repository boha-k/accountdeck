/* AccountDeck 2 — the numbers: what each limit of an account says at this moment, which one binds, who is signed out, who
 * can be switched to, and in which order accounts stand. Nothing is drawn here, and the only clock is the ctx of the
 * drawing: asking `ctx.until` has the page drawn again in time.
 * The rules are the server's (accountdeck/rules.py: window_state, band, pick_binding); keep the two in step. Two things the
 * page adds: a limit that hasn't started counts as 100% left, and a locked one as 0%. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const HOUR = 3600;                           // how long a refill is news, and when a reading counts as old
  const DAY = 86400;                           // how far ahead Next reset looks
  const MIN_USED = 5;                          // a reset of less than this much used is no news, unless the account is out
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
   *   elsewhere    the provider locked it, but the terminals don't depend on it
   *   fable        it is the Fable 5.1 weekly limit: a model's window whose model starts with "Fable", never by its label
   *   flagged      the server marks it as the one that binds
   *   gates        a meter of another kind that holds the terminals too
   *   span         Antigravity's: the window alone, "5-hour" or "Weekly" */
  const limit = (fields) => ({ kind: 'other', left: null, state: 'unknown', reset: null, at: null, amount: null, elsewhere: false, fable: false, flagged: false, gates: false, ...fields });

  const isFable = (win) => !!win && win.kind === 'model' && /^fable/i.test(String(win.model || ''));

  function fromWindow(win, account, ctx, label = win.label) {
    const now = ctx.now / 1000;
    const read = account.last_good_at || 0;
    const reset = isNumber(win.reset) ? win.reset : null;
    const left = isNumber(win.left) ? percent(win.left) : isNumber(win.used) ? 100 - percent(win.used) : null;
    const is = (state, value, at = null) => limit({
      id: win.id, kind: win.kind, label, name: label, reset, state, left: value, at, elsewhere: win.blocked === 'locked_elsewhere',
      fable: isFable(win), flagged: !!win.binding, gates: !!win.gates, restricted: !!account.restriction,
    });
    if (win.blocked === 'locked') return is('locked', 0);
    if (win.blocked && account.provider === 'codex' && !win.started) return is('out', 0);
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

  /** The place of a Fable 5.1 weekly limit that isn't reported: an empty bar that says so. */
  const noFable = () => limit({ id: 'fable', kind: 'model', label: AD.copy.windows.model, name: AD.copy.windows.model, fable: true });

  // The Claude apps and Codex: a 5-hour and a weekly limit, and any other the provider reports. A Claude Code account has
  // a place for its Fable 5.1 weekly limit too, also while Claude reports none for it. A row of Claude Code shows, besides
  // Fable's, only what binds or holds the terminals; a row of another app every limit its provider gives.
  function windowsOf(account, ctx) {
    const W = AD.copy.windows;
    const windows = account.windows || [];
    const others = account.other_windows || [];
    const find = (kind) => windows.find((win) => win.kind === kind && !win.model);
    const [five, week] = [find('session'), find('weekly')];
    const columns = [
      five ? fromWindow(five, account, ctx, account.provider === 'codex' ? five.label : W.five) : limit({ id: 'session', kind: 'session', label: W.five, name: W.five, state: week ? 'none' : 'unknown' }),
      week ? fromWindow(week, account, ctx, account.provider === 'codex' ? week.label : W.week) : limit({ id: 'weekly', kind: 'weekly', label: W.week, name: W.week }),
    ];
    const more = (list) => list.map((win) => fromWindow(win, account, ctx));
    const binding = more([...windows.filter((win) => win !== five && win !== week), ...others.filter((win) => win.gates)]);
    const terminals = account.provider === 'claude_cli';
    const fable = binding.find((item) => item.fable) || (terminals ? noFable() : null);
    return {
      columns, fable, others: binding, extras: binding.filter((item) => !item.fable && (!terminals || item.flagged || item.gates)),
      every: [...columns.filter((item) => item.state !== 'none'), ...binding, ...more(others.filter((win) => !win.gates))],
    };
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
      every: all.flat(), fable: null, extras: [],
      // As agy reports them, for the list: each group under its own name, its windows side by side.
      groups: groups.map((group) => ({ name: group.name, limits: read(group, group.name) })).filter((group) => group.limits.length),
    };
  }

  function fromBucket(bucket, label, ctx) {
    const W = AD.copy.windows;
    const [kind, span] = bucket.window === '5h' ? ['session', W.five] : bucket.window === 'weekly' ? ['weekly', W.week] : ['other', bucket.name];
    const reset = isNumber(bucket.resets_at) ? bucket.resets_at : null;
    const is = (state, left = null) => limit({ id: bucket.id, kind, label, span, name: `${label} ${span.toLowerCase()}`, reset, state, left, amount: bucket.amount });
    if (bucket.disabled) return is('off');
    if (!isNumber(bucket.remaining)) return is(isNumber(bucket.amount) ? 'amount' : 'unknown');
    if (reset !== null && ctx.until(reset) <= 0) return is('not_started', 100);      // full again: agy has no state for it
    const left = percent(bucket.remaining * 100);
    return left <= OUT ? is('out', 0) : is('live', left);
  }

  /** The limits of an account: `columns`, its 5-hour and its weekly one; `fable`, its Fable 5.1 weekly one (for a Claude
   * Code account a place for it while Claude reports none; for another app's null then); `others`, those besides the two
   * columns that can bind too (a model's own weekly one, Fable's among them); `extras`, those a row shows besides Fable's;
   * `every` one for the detail; `groups`, Antigravity's as agy reports them; and `binding`, the one the big number speaks
   * for, or null. */
  function limits(account, ctx) {
    const found = account.provider === 'antigravity' ? groupsOf(account, ctx) : windowsOf(account, ctx);
    // The Codex picker compares account limits. A separate model pool can be empty
    // without stopping a session using another model.
    const binding = account.provider === 'codex' ? found.columns : [...found.columns, ...found.others];
    return { ...found, binding: ctx.loading || signedOut(account, ctx) ? null : tightest(binding) };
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
      fable: (found) => tightest(found.every.filter((item) => item.fable)),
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

  // ---- Across the Claude Code accounts: what the overview adds up --------------------------------------------

  const TERMINALS = 'claude_cli';

  /** An account the Mac lists but can't use: moved away, or still signed in on the PC. */
  const frozen = (account) => account.owner === 'moved' || account.owner === 'on_pc';

  /** No reset brings it back: Claude locked a limit of it, or put the account on hold. */
  const held = (account) => account.health === 'on_hold'
    || [...(account.windows || []), ...(account.other_windows || [])].some((win) => win.blocked === 'locked');

  // Percent left of one window now, as the menu bar counts it (pool.left_at); null when it isn't known. A locked one has
  // none, one that hasn't started or whose reset has passed since the reading is full.
  function leftNow(win, account, ctx) {
    if (win.blocked === 'locked') return 0;
    if (win.started === false) return 100;
    const read = account.last_good_at;
    if (isNumber(win.reset) && ctx.until(win.reset) <= 0 && (!isNumber(read) || read < win.reset)) return 100;
    if (win.blocked || win.severity === 'out') return 0;
    return isNumber(win.used) ? 100 - percent(win.used) : null;
  }

  /** What is left across the Claude Code accounts, by the menu bar's rule (pool.py): {count, out, named, limits}. An account
   * that is signed out, on hold, left out of auto-switch or not read yet is not counted, only named (`named`: signin,
   * held, leftOut, unread). `limits` are the 5-hour, the weekly and the Fable 5.1 weekly one, each {key, left, capacity,
   * reset}: 100 per account it covers (seven accounts make 700%). The weekly one covers every counted account; the 5-hour
   * one those that have one, each with no more than its weekly room; Fable's those that report it. An account whose
   * weekly limit is out has no 5-hour or Fable room either. `reset` is the soonest refill of something used, or null. */
  function totals(ctx) {
    const named = { signin: [], held: [], leftOut: [], unread: [] };
    const rows = ['session', 'weekly', 'fable'].map((key) => ({ key, left: 0, capacity: 0, reset: null }));
    let [count, out] = [0, 0];
    for (const account of accounts(TERMINALS, ctx.state)) {
      if (frozen(account) || account.excluded) { named.leftOut.push(account.label); continue; }
      if (signedOut(account, ctx)) { named.signin.push(account.label); continue; }
      if (account.health === 'on_hold') { named.held.push(account.label); continue; }
      const all = account.windows || [];
      const windows = [all.find((win) => win.kind === 'session' && !win.model), all.find((win) => win.kind === 'weekly' && !win.model), all.find(isFable)];
      const read = isNumber(account.last_good_at);
      const [five, weekly, fable] = windows.map((win) => (win && read ? leftNow(win, account, ctx) : null));
      if (weekly === null || (windows[0] && five === null)) { named.unread.push(account.label); continue; }
      const locked = held(account);
      const empty = (win) => { const left = leftNow(win, account, ctx); return left !== null && left <= OUT; };
      const isOut = locked || weekly <= OUT || !!windows[1].blocked || (account.other_windows || []).some((win) => win.gates && empty(win));
      const room = locked ? 0 : weekly;
      count += 1;
      if (isOut || account.state === 'limited' || (account.headline || {}).kind === 'out') out += 1;
      [isOut ? 0 : Math.min(five === null ? 0 : five, room), room, isOut ? 0 : fable].forEach((left, i) => {
        const win = windows[i];
        if (!win || left === null) return;
        rows[i].left += left;
        rows[i].capacity += 100;
        const used = win.severity === 'out' || (isNumber(win.used) && win.used > 0);
        if (!locked && win.started !== false && used && isNumber(win.reset) && ctx.until(win.reset) > 0 && (rows[i].reset === null || win.reset < rows[i].reset)) rows[i].reset = win.reset;
      });
    }
    for (const row of rows) row.left = Math.round(row.left);
    return { count, out, named, limits: rows };
  }

  /** The Claude Code accounts by their Fable 5.1 room, most first: [{account, limit}], only those that can be used now and
   * report it; one without a reading comes last. */
  function fableBoard(ctx) {
    const rows = accounts(TERMINALS, ctx.state).filter((account) => !frozen(account) && !signedOut(account, ctx) && !held(account))
      .map((account) => ({ account, found: limits(account, ctx) }))
      .filter(({ found }) => found.others.includes(found.fable) && !(found.binding && found.binding.left <= OUT))
      .map(({ account, found }) => ({ account, limit: found.fable }));
    const room = (row) => (row.limit.left === null ? -1 : row.limit.left);
    return rows.sort((a, b) => room(b) - room(a) || (a.account.sort_order || 0) - (b.account.sort_order || 0));
  }

  /** The id of the account that leads the board, or null: on a tie, and without a reading. */
  function fableLeader(rows) {
    const [first, second] = rows;
    if (!first || first.limit.left === null) return null;
    return second && second.limit.left !== null && Math.round(second.limit.left) === Math.round(first.limit.left) ? null : first.account.id;
  }

  /** What Next reset says, from the Claude Code accounts alone: {kind, account, limit}. kind 'refilled': a limit refilled
   * within the last hour; 'next': the soonest reset within a day of something used, or of an account that is out; 'clear':
   * none; 'unknown': before any reading. An account no reset brings back has none. */
  function nextReset(ctx) {
    const all = accounts(TERMINALS, ctx.state);
    if (ctx.loading || !all.some((account) => isNumber(account.last_good_at))) return { kind: 'unknown' };
    const rows = [];
    for (const account of all) {
      if (held(account) || frozen(account) || signedOut(account, ctx)) continue;
      const items = (account.windows || []).map((win) => fromWindow(win, account, ctx));
      const isOut = items.some((item) => item.state === 'out');
      for (const item of items) {
        const left = item.reset === null ? 0 : ctx.until(item.reset);
        if (item.state === 'refilled') rows.push({ kind: 'refilled', account, limit: item, at: item.at });
        else if (/^(live|out)$/.test(item.state) && left > 0 && left <= DAY && (isOut || 100 - item.left >= MIN_USED)) rows.push({ kind: 'next', account, limit: item, at: item.reset });
      }
    }
    const first = (kind) => rows.filter((row) => row.kind === kind).sort((a, b) => a.at - b.at)[0];
    return first('refilled') || first('next') || { kind: 'clear' };
  }

  /** The Claude Code sign-ins that have ended or end within the week, as the server lists them, most urgent first:
   * [{id, label, account, state: needs_signin · ended · soon, ends, urgent}]. One that ended since the list was made reads
   * as ended. */
  function signinsDue(ctx) {
    const due = ((ctx.state.providers || {})[TERMINALS] || {}).signin_due || [];
    const all = accounts(TERMINALS, ctx.state);
    return due.filter((row) => row && row.id).map((row) => {
      const left = isNumber(row.ends_at) ? ctx.until(row.ends_at) : null;
      const state = row.state === 'soon' && left !== null && left <= 0 ? 'ended' : row.state;
      return { id: row.id, label: row.label, account: all.find((one) => one.id === row.id) || null, state, ends: row.ends_at, urgent: state !== 'soon' || (left !== null && left <= DAY) };
    });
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

  AD.model = {
    OUT, SHARED, SORTS, limits, tightest, shown, tone, accounts, inUse, signedOut, way, waits, ranked, best, running,
    frozen, held, totals, fableBoard, fableLeader, nextReset, signinsDue, noFable,
  };
})();
