/* AccountDeck 2 — the deck: the app you picked as the big card, with the account in use and how much it has left, and every
 * other app as a small card that opens it. With no account at all, the first-run page.
 * The card is blue while what it says is live and the account has room. It is drained when the account is out, signed out or
 * on hold, and when the page isn't live; a dashed outline says nothing is in use. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, ring, meter, mark, maskEmail } = AD.dom;
  const { t } = AD;

  const TERMINALS = 'claude_cli';
  const AGY = 'antigravity';

  const unitOf = (ctx) => (ctx.display === 'used' ? AD.copy.hero.used : AD.copy.hero.left);

  // ---- The big card's parts --------------------------------------------------------------------------------

  /** The card's first line: the app, then what stands at its right end. */
  function top(app, ...extras) {
    return el('div', 'hero__top', el('h2', { class: 'hero__app', id: 'open-app', tabindex: '-1' }, icon(AD.app.SIGNS[app]), AD.copy.app[app]), extras);
  }

  /** The big number: what is left of the limit that binds. VoiceOver hears it in one piece, not in three. */
  function number(binding, ctx) {
    if (ctx.loading) return el('div', 'hero__number', el('span', 'soon'));
    const value = binding ? String(AD.model.shown(binding.left, ctx)) : '–';
    const seen = (name, text) => el('span', { class: name, 'aria-hidden': 'true' }, text);
    return el('p', 'hero__number num', el('span', 'visually-hidden', binding ? `${value}% ${unitOf(ctx)}` : AD.copy.hero.noReading),
      seen('hero__digits', value), binding ? [seen('hero__percent', '%'), seen('hero__unit', unitOf(ctx))] : null);
  }

  /** The card's bars: first the limit the big number speaks for, then the two of the columns. */
  function bars(account, ctx) {
    const { columns, binding } = AD.model.limits(account, ctx);
    const given = columns.filter((limit) => limit.state !== 'none');
    const main = binding || given[0];
    const rest = given.filter((limit) => limit.id !== main.id);
    return el('div', 'hero__limits', [main, ...rest].map((limit) => {
      const value = ctx.loading || limit.left === null ? null : AD.model.shown(limit.left, ctx);
      const { label, text } = AD.accounts.spoken(limit, ctx, 'card');
      return el('div', { class: ['limit', limit === main && 'limit--main'], key: limit.id },
        meter(value || 0, { tone: value === null ? 'unknown' : '', label, text: ctx.loading ? AD.copy.loading.reading : text }),
        el('div', 'limit__line',
          el('strong', 'num', limit === main || value === null ? limit.name : t(AD.copy.hero.other, { window: limit.name, value })),
          el('span', 'num', ctx.loading ? '' : AD.accounts.timing(limit, ctx, 'card'))));
    }));
  }

  // ---- Its last line: what happens next, or the one thing to do about this account -----------------------------

  function foot(text, actions, help) {
    return el('div', 'hero__foot', el('span', { class: 'hero__next', title: help }, text), actions ? el('span', 'hero__actions', actions) : null);
  }

  // Antigravity is read only when the owner asks: how old the reading is, and the button that reads it again.
  function reading(account, ctx) {
    const H = AD.copy.hero;
    const { refresh = {} } = ctx.state.providers[AGY];
    const read = (account.usage || {}).at;
    const wait = refresh.next_allowed ? ctx.until(refresh.next_allowed) : 0;
    const again = button(wait > 0 ? t(H.againIn, { countdown: AD.countdown(wait) }) : H.refreshUsage, () => ctx.action('refresh', { provider: AGY }),
      { kind: 'hero', key: 'refresh-usage', title: H.agyHow, busy: refresh.busy, disabled: ctx.off || wait > 0 });
    if (account.saved === false) return [AD.copy.row.notSaved, [again, saveButton(account, ctx)]];
    return [read ? t(H.read, { age: `${AD.age(ctx.now / 1000 - read)} ago` }) : H.noReading, again];
  }

  const saveButton = (account, ctx) => button(AD.copy.row.save, () => AD.accounts.save(account), { kind: 'hero', key: 'save', disabled: ctx.off });

  // The server's reason is a sentence of its own ("Checking Beta before switching"); here it goes on after a colon.
  const goingOn = (reason, names) => (names.some((name) => name && reason.startsWith(name)) ? reason : reason[0].toLowerCase() + reason.slice(1));

  // What auto-switch does next, and for ten minutes the way back from what it just did.
  function autoSwitch(ctx) {
    const H = AD.copy.hero;
    const auto = (ctx.state.providers[TERMINALS] || {}).autoswitch;
    const all = AD.model.accounts(TERMINALS, ctx.state);
    if (!auto || ctx.readOnly || all.length < 2) return null;
    const name = (id) => (all.find((account) => account.id === id) || {}).label;
    const { last, hold } = auto;
    if (last && !ctx.old && name(last.from) && last.undo_until && ctx.until(last.undo_until) > 0) {
      return foot(t(H.switched, { label: maskEmail(name(last.from)), clock: AD.clock(last.at) }),
        button(H.undo, () => AD.app.run('switch', { provider: TERMINALS, id: last.from }), { kind: 'hero', disabled: ctx.off }), maskEmail(last.reason));
    }
    if (auto.enabled && hold && !ctx.old) {
      // Waiting for a job is not "On hold", which is what Claude does to an account (review P6).
      const job = ctx.running;
      if (job && hold.startsWith('Waiting for the ')) return foot(job.kind === 'switch' && AD.copy.app[job.provider] ? t(H.autoWaits, { app: AD.copy.app[job.provider] }) : H.autoWaitsAction);
      return foot(t(H.autoHold, { reason: maskEmail(goingOn(hold, ['AccountDeck', 'Claude', 'Codex', ...all.map((account) => account.label)])) }));
    }
    const next = (auto.next_up || []).find((row) => !row.skip);
    // Nothing can take its place: all are out, or on a Linked Mac the Main Mac has none to send (`hold` is null then).
    const stuck = ctx.needs.items.some(({ kind, provider }) => kind === 'all_out' || (kind === 'keeping' && provider !== 'codex'));
    const at = ctx.display === 'used' ? auto.threshold : 100 - auto.threshold;
    const text = !auto.enabled ? H.autoOff
      : stuck ? H.autoNone
        : next ? t(H.auto, { next: maskEmail(next.label), at, unit: unitOf(ctx) }) : t(H.autoAlone, { at, unit: unitOf(ctx) });
    if (ctx.old) return foot(text);
    return el('button', { type: 'button', class: 'hero__foot hero__foot--link', on: { click: () => AD.app.run('settings', 'autoswitch') } },
      el('span', 'hero__next', text), icon('chevron', { small: true }));
  }

  function lastLine(account, ctx) {
    const link = ctx.linked && AD.macs ? AD.macs.foot(account, ctx) : null;       // E4's: it goes back, it was asked for
    if (link) return link;
    if (account.provider === AGY) return foot(...reading(account, ctx));
    if (account.saved === false) return foot(AD.copy.row.notSaved, saveButton(account, ctx));
    return account.provider === TERMINALS ? autoSwitch(ctx) : null;
  }

  // ---- The big card ------------------------------------------------------------------------------------------------

  function hero(app, ctx) {
    const account = AD.model.inUse(app, ctx.state);
    if (!account) return empty(app, ctx);
    const own = AD.accounts.borrowed(account, ctx);
    const card = (drained, ...parts) => el('section', { class: ['hero', drained && 'hero--drained'], 'aria-labelledby': 'open-app', key: `${app} ${account.id}` }, parts);
    const name = AD.accounts.nameButton(account, ctx, 'hero__name');
    // Nothing works with it: words where the number was. The item beside the card has the button; a Linked Mac's own view
    // has no such item for the Main Mac's sign-in, so there the card says where to sign in. One this Mac holds is signed
    // in again here, as on a Mac on its own (SPEC §6.5).
    const signedOut = AD.model.signedOut(account, ctx);
    if (!ctx.loading && (signedOut || account.health === 'on_hold')) {
      const why = !signedOut ? maskEmail((account.error || {}).message) : own && account.place !== 'here' ? t(AD.copy.hero.signedOutThere, { main: ctx.main }) : null;
      return card(true, top(app, AD.accounts.more(account, ctx)),
        el('div', 'hero__none', name, el('p', 'hero__state', signedOut ? AD.copy.hero.signedOut : AD.copy.row.onHold), why ? el('p', 'hero__lead', why) : null));
    }
    const { binding } = AD.model.limits(account, ctx);
    return card(ctx.old || (binding && binding.left <= AD.model.OUT),
      top(app, AD.accounts.chip(account, ctx), AD.accounts.more(account, ctx)),
      el('div', 'hero__main', name, number(binding, ctx)), bars(account, ctx), lastLine(account, ctx));
  }

  // Nothing in use: an empty place for the card, and the one button that fills it.
  function empty(app, ctx) {
    const H = AD.copy.hero;
    const own = ctx.own && AD.model.SHARED.has(app);
    const best = own ? null : AD.model.best(app, ctx);
    const able = AD.model.accounts(app, ctx.state).some((account) => AD.model.way(account, ctx));
    const fill = () => [
      able ? el('p', 'hero__lead', H.noneLead) : null,
      best ? button(t(H.switchTo, { label: AD.accounts.label(best) }), () => AD.app.run('switch', { provider: app, id: best.id }), { kind: 'primary', large: true, disabled: ctx.off }) : null,
    ];
    return el('section', { class: 'hero hero--empty', 'aria-labelledby': 'open-app', key: `${app} empty` }, top(app),
      el('div', 'hero__none', el('p', 'hero__title', own ? H.noneHere : ctx.away ? H.noneThere : H.none), !own ? fill() : AD.macs ? AD.macs.foot(null, ctx) : null));
  }

  // ---- The other apps --------------------------------------------------------------------------------------------------

  // What needs the owner about an app: the first bad or warn item that names it, so the card and the list agree.
  const asks = (app, ctx) => ctx.needs.items.find((item) => /^(bad|warn)$/.test(item.level) && (item.provider === app || ((item.args || {}).providers || []).includes(app)));

  function small(app, ctx) {
    const C = AD.copy.card;
    const account = AD.model.inUse(app, ctx.state);
    const { pending } = ctx.state;
    const coming = pending && pending.kind === 'switch' && pending.provider === app ? maskEmail(pending.label) : null;
    const label = account ? AD.accounts.label(account) : '';
    const who = coming ? t(C.switching, { label: coming })
      : !account ? (ctx.own && AD.model.SHARED.has(app) ? C.notInUseHere : ctx.away ? C.notInUseThere : C.notInUse)
        : AD.model.signedOut(account, ctx) ? t(C.signedOut, { label }) : account.health === 'on_hold' ? t(C.onHold, { label }) : label;
    const binding = account && account.health !== 'on_hold' ? AD.model.limits(account, ctx).binding : null;
    const out = !!binding && binding.left <= AD.model.OUT;
    const tone = binding ? AD.model.tone(binding.left) : 'unknown';
    const value = binding ? AD.model.shown(binding.left, ctx) : 0;
    const soon = out ? AD.accounts.when(binding.reset, ctx) : '';
    const under = !binding ? null : !out ? binding.label : binding.state === 'locked' ? AD.copy.row.locked : soon ? t(C.back, { when: soon }) : binding.label;
    const item = asks(app, ctx);
    const said = item ? AD.needs.words(item, ctx) : null;
    return el('button', {
      type: 'button', class: ['app', !account && 'app--empty'], id: `app-${app}`, title: `⌘${AD.app.APPS.indexOf(app) + 1}`,
      'aria-label': [AD.copy.app[app], who, binding ? (out ? C.out : `${value}% ${unitOf(ctx)}`) : null, under, said ? said.title : null].filter(Boolean).join(', '),
      on: { click: () => AD.app.pick(app) },
    },
    ring(value, { size: 44, width: 4, tone, icon: AD.app.SIGNS[app] }),
    el('span', 'app__who',
      el('span', 'app__name', AD.copy.app[app], item ? icon(item.level === 'bad' ? 'alert' : 'warning', { small: true, className: `tone-${item.level}` }) : null),
      el('span', { class: 'app__account', title: who }, who)),
    binding ? el('span', 'app__left num',
      out ? el('span', 'app__out tone-bad', C.out) : el('span', { class: ['app__number', tone && `tone-${tone}`] }, String(value), el('span', 'app__percent', '%')),
      el('span', 'app__limit', under)) : null);
  }

  function draw(ctx) {
    const account = AD.model.inUse(ctx.app, ctx.state);
    return el('div', { class: 'deck', role: 'group', 'aria-label': AD.copy.card.region },
      hero(ctx.app, ctx), account ? AD.details.draw(account, ctx, true) : null,
      ctx.apps.filter((app) => app !== ctx.app).map((app) => small(app, ctx)));
  }

  // ---- First run ----------------------------------------------------------------------------------------------------------

  function welcome(ctx) {
    const [W, S] = [AD.copy.welcome, AD.copy.sheet];
    const what = { claude_cli: S.addClaudeCode, codex: S.addCodex, claude: S.addDesktop, antigravity: S.addAgy };
    return el('section', 'welcome', AD.needs.draw(ctx), mark(),
      el('h2', 'welcome__title', W.title), el('p', 'welcome__lead', W.lead),
      el('div', 'apps', AD.app.APPS.map((app) => el('button', { type: 'button', class: 'app-choice', key: app, disabled: ctx.off, on: { click: () => AD.app.run('add', { provider: app }) } },
        el('span', 'app-choice__mark', icon(AD.app.SIGNS[app])), el('span', 'app-choice__name', AD.copy.app[app]), el('span', 'app-choice__what', what[app])))),
      el('p', 'tone-muted', W.second, ' ', button(W.join, () => AD.app.run('link-join'), { kind: 'plain', disabled: ctx.off })));
  }

  AD.app.view('deck', { name: 'the cards', when: (ctx) => !!ctx.app, draw });
  AD.app.view('page', { name: 'the first-run page', when: (ctx) => !ctx.loading && !ctx.linked && !ctx.apps.length, draw: welcome });

  // The card's parts, for the summary of a Linked Mac (macs.js).
  AD.deck = { top, number, bars };
})();
