/* AccountDeck 2 — signing in: a new account, one again, or a week's sign-ins one after the other, for all four apps; Save,
 * for the sign-in an app uses that AccountDeck doesn't keep yet; and ending a sign-in that is open.
 * Each app signs in its own way. Claude Code and agy do it in a Terminal window, and AccountDeck saves what arrives by
 * itself. Codex reports completion from the browser or device-code page. Claude Desktop has a Save button. All of it
 * happens on the Mac you sit at, whatever Mac is on the page; a Linked Mac hands what it gets to the Main Mac.
 * Closing the sheet leaves an open sign-in open: it stands in Needs you then, and this sheet comes back to it. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, maskEmail: mask } = AD.dom;
  const { subject, steps, callout, waiting, quiet, aloud, account, named, off, offHere } = AD.parts;
  const t = (...args) => AD.t(...args);

  const PAGE = new Set(['codex', 'claude']);                 // the state has these in `login`
  const WINDOW = /^(signing_in|waiting_exit|restoring)$/;   // the phases of a Terminal window that is still there

  const S = () => AD.copy.sheet;
  const W = () => AD.copy.signin;
  const act = (name, body) => AD.api.action(name, body, { here: true });
  const same = (a, b) => !!a && !!b && a.toLowerCase() === b.toLowerCase();
  const refuse = (text) => { throw new AD.api.ApiError(text, { status: 409 }); };

  /** A plan that needs no sheet of its own: Codex and agy close nothing. What speaks against it is a refusal. */
  async function plan(body) {
    const { plan: found } = await act('switch-plan', body);
    if (found.blockers.length && found.blockers[0].code !== 'notice_required') refuse(found.blockers.map((one) => one.message).join(' '));
    return found;
  }

  // What the server says of a sign-in saved here, as 2.3 did (cli_accounts.py, switch_codex.py). Any other sentence after
  // a save on a linked Mac is the link's, about where the sign-in went (SPEC §6.5, DESIGN §0 point 22): it stands for the
  // page's own "Saved {email}.". link/moves.py has five: DELIVERING, DELIVER_WAITS, HOLDER_HAS_IT, HOLDER_SILENT, ELSEWHERE.
  const SAVED_HERE = /^(Saved \S+\.|Already saved\b.*|Codex account saved\.)$/;
  const placed = (text, mine) => !!text && (((mine || {}).link || {}).role || 'standalone') !== 'standalone' && !SAVED_HERE.test(text);

  /** The report of a job; its failure is a refusal. */
  async function finished({ op }) {
    const report = op ? await AD.plans.follow(op) : null;
    if (report && report.outcome === 'failed') refuse((report.error || {}).message || report.summary);
    return report;
  }

  /** An app's sign-in as it stands on the Mac you sit at: {open, phase, email, ends, message, url, code}. `open`: it waits
   * for somebody to sign in, or for its window to close. */
  function standing(provider, mine) {
    if (PAGE.has(provider)) {
      const { url = null, user_code: code = null, ...login } = mine.login || {};
      return login.provider === provider ? { open: true, url: /^https:/.test(url) ? url : null, code,
        automatic: login.automatic, ends: login.expires } : { open: false };
    }
    const { phase = 'idle', email, expires, message } = ((mine.providers || {})[provider] || {}).enrollment || {};
    return { open: WINDOW.test(phase), phase, email, ends: expires, message };
  }

  const isOpen = (flow) => standing(flow.provider, AD.app.context.mine).open;

  /** The account `item` of a queue as the Mac you sit at lists it, or null. On the Main Mac's page one that this Mac has
   * carries another id than here: there its email and name tell. */
  const asHere = ({ provider }, item, mine) => account(provider, item.id, mine)
    || AD.model.accounts(provider, mine).find((one) => same(one.email, item.email) && one.label === item.label) || null;

  // ---- One after the other --------------------------------------------------------------------------

  /* What the open sheet knows:
   *   queue    the accounts to sign in to, [{id, label, email, who, ends, out}]; empty for a new one. `at`: which is next
   *   results  account id → 'renewed' or 'skipped'
   *   begun    the app's sign-in is open for this sheet; the state says how it ends
   *   work     what the sheet is doing itself: 'starting' or 'saving'
   *   note     what went wrong with the last try
   *   end      what came of it all, [{good, text}], once there is nothing left to do; [] closes the sheet
   *   known    the accounts before, to tell a new one from one that was there
   *   shown, ours, visited, stopping, asks   the sheet stands · it began the sign-in itself · the page was opened · Stop was
   *            chosen · … and is being asked about */
  const kept = {};                             // app → what the sheet knew, while it is closed and its sign-in is open

  const current = (flow) => flow.queue[flow.at] || null;

  function fresh(provider, ids = []) {
    const ctx = AD.app.context;
    const rows = ids.map((id) => account(provider, id, ctx.state)).filter(Boolean);
    return {
      provider, at: 0, results: {}, begun: false, work: null, note: null, end: null, known: AD.model.accounts(provider, ctx.state),
      queue: rows.map((one) => ({ id: one.id, label: one.label, email: one.email, who: one.email || one.label, ends: one.login_ends_at, out: AD.model.signedOut(one, ctx) })),
    };
  }

  /** Open the sheet for an app: for the accounts with these ids, else for a new one. A sign-in that is open already goes on
   * here; its window or page serves any account. */
  function start(provider, ids = []) {
    const ctx = AD.app.context;
    if (ctx.away && !AD.model.SHARED.has(provider)) return false;             // "Do this on Mac Studio.", as every way here says
    const open = standing(provider, ctx.mine).open;
    const before = open && kept[provider];
    const flow = before && (!ids.length || String(before.queue.map(({ id }) => id)) === String(ids)) ? before : fresh(provider, ids);
    if (ids.length && !flow.queue.length) return false;              // none of them is there any more
    flow.begun = open;
    return next(flow);
  }

  /** Where the queue is now. Claude Desktop closes for it, so it asks first; Codex gets its page at once; the Terminal
   * windows wait for their button. */
  function next(flow) {
    if (!flow.begun && flow.provider === 'claude') return askDesktop(flow);
    const codex = !flow.begun && flow.provider === 'codex';
    if (codex) flow.work = 'starting';
    show(flow);
    if (codex) begin(flow, startCodex);
    return undefined;
  }

  function show(flow) {
    AD.sheet.open((ctx) => {
      settle(flow, ctx.mine);
      const spec = draw(flow, ctx);
      return spec && { view: `add ${flow.provider}`, here: true, onClose: () => close(flow), ...spec };
    });
    flow.shown = true;
  }

  const redraw = (flow) => { if (flow.shown && AD.sheet.view === `add ${flow.provider}`) AD.sheet.redraw(); };

  function close(flow) {
    flow.shown = false;
    kept[flow.provider] = isOpen(flow) && !flow.end ? flow : null;
    // Codex's page is got as soon as the sheet opens. Nobody went there, so there is nothing to keep open.
    if (flow.provider === 'codex' && flow.ours && !flow.visited && !flow.work && isOpen(flow)
        && !standing('codex', AD.app.context.mine).code) stop(flow).catch(() => {});
  }

  /** On to the next account: true, or false when there is none. */
  function advance(flow) {
    do flow.at += 1; while (current(flow) && flow.results[current(flow).id]);
    Object.assign(flow, { visited: false, note: null });
    if (current(flow)) return true;
    const renewed = Object.values(flow.results).includes('renewed');
    flow.end = renewed ? flow.queue.map(({ id, label }) => ({ good: flow.results[id] === 'renewed', text: t(W()[flow.results[id]], { label }) })) : [];
    return false;
  }

  /** A sign-in is saved: the one of `email`. `right` says whether it is the account that was asked for, where that is
   * known; else the email does. `text` says it for a new account. */
  function arrived(flow, { email = null, right = null, text, savedId = null }) {
    const item = current(flow);
    flow.begun = false;
    if (!item) {
      flow.end = [{ good: true, text, email }];
      aloud(mask(text));
    } else if (right === null ? !email || !item.email || same(email, item.email) : right) {
      flow.results[item.id] = 'renewed';
      aloud(mask(t(W().renewed, { label: item.label })));
      advance(flow);
    } else {
      // One email can belong to several ChatGPT workspaces. Only a local id proves
      // that a different Codex account in the queue has just been renewed.
      const other = flow.queue.find((one) => one !== item && (flow.provider === 'codex' ? savedId === one.id : same(email, one.email)));
      if (other) flow.results[other.id] = 'renewed';                // somebody else of the queue: that one is done as well
      flow.note = t(email && !same(email, item.email) ? W().wrong : W().wrongSome, { got: email, who: item.who, label: item.label });
    }
  }

  // A browser sign-in can finish while this sheet is in the background.
  function settle(flow, mine) {
    const now = standing(flow.provider, mine);
    if (flow.provider === 'claude' || !flow.begun || flow.work || now.open) return;
    if (flow.provider === 'codex') {
      if (mine.pending && mine.pending.provider === 'codex') return;
      const report = mine.report || {};
      flow.begun = false;
      if (report.provider === 'codex' && ['finish-login', 'cancel-login'].includes(report.kind)) {
        if (report.outcome === 'failed') flow.note = (report.error || {}).message || report.summary;
        else if (report.kind === 'finish-login' || report.account) {
          codexSaved(flow, report);
          // Prepare the next page after this render, as with Save Sign-In. Never
          // open another helper for a sheet the user closed or asked to stop.
          if (!flow.end && !flow.note && report.kind === 'finish-login') queueMicrotask(() => {
            if (flow.shown && !flow.work && !flow.asks && !flow.stopping && !isOpen(flow)) begin(flow, startCodex);
          });
        } else flow.end = [];
      } else flow.note = W().codexEnded;
      return;
    }
    const agy = flow.provider === 'antigravity';
    if (now.phase === 'saved' || (now.phase === 'failed' && now.email)) {                   // failed: as somebody else than asked
      const before = flow.known.find((one) => same(one.email, now.email));
      const theirs = agy || (now.phase === 'saved' && placed(now.message, mine));
      arrived(flow, { email: now.email, text: theirs ? now.message : before ? t(W().savedKnown, { label: before.label }) : t(W().saved, { email: now.email }) });
      return;
    }
    flow.begun = false;
    if (flow.stopping || (!agy && now.phase !== 'failed')) flow.end = [];
    else flow.note = agy ? now.message : W().cliFailed;
  }

  // ---- The sheet ------------------------------------------------------------------------------------

  // What each app's sheet says: {how, warn, wait, hint, actions}. `now` is the sign-in as it stands, `item` the account.
  const APPS = {
    claude_cli: (flow, ctx, now, item) => {
      const { who, email } = item || {};
      if (!now.open) {
        const how = item ? t(flow.queue.length > 1 ? S().renewHow : W().renewOne, { email: who }) : W().cli;
        return { how, wait: item ? S().renewWaiting : null, hint: W().privateWindow, actions: [openPage(flow, () => act('add', { provider: 'claude_cli' }))] };
      }
      if (now.email && email && !same(now.email, email)) return { warn: t(W().wrongOpen, { got: now.email, who }), wait: W().cliEnding };
      if (now.phase === 'waiting_exit') return { wait: now.email ? t(W().cliSigned, { email: now.email }) : W().cliEnding };
      return { how: item ? t(W().cliOpenAs, { who }) : W().cliOpen, wait: S().renewWaiting, hint: W().privateWindow };
    },

    antigravity: (flow, ctx, now, item) => {
      if (now.phase === 'restoring') return { wait: now.message };
      if (now.open) {
        const left = now.ends ? ctx.until(now.ends) : 0;
        return {
          how: item ? t(W().agyOpenAs, { who: item.who }) : W().agyOpen, hint: W().privateWindow,
          wait: [S().renewWaiting, left > 0 ? t(W().left, { countdown: AD.countdown(left) }) : null].filter(Boolean).join(' '),
        };
      }
      const runs = (((ctx.mine.providers.antigravity || {}).running || {}).consumers || []).length > 0;
      return { how: W().agy, warn: runs ? W().agyRunning : null, hint: W().privateWindow, actions: [{ ...openPage(flow, startAgy), disabled: runs }] };
    },

    codex: (flow, ctx, now, item) => {
      const [how, hint] = [item ? t(W().codexAs, { who: item.who }) : W().codex, W().privateWindow];
      const saving = (ctx.mine.pending || {}).kind === 'finish-login' && ctx.mine.pending.provider === 'codex';
      if (flow.work || saving) return { how, wait: saving || flow.work === 'saving' ? W().saving : W().codexGetting };
      const alternate = { text: now.code ? W().codexBrowser : W().codexDevice, run: () => begin(flow, () => changeMethod(flow, !now.code)) };
      if (!now.open) return { how, hint, actions: [alternate, openPage(flow, startCodex)] };
      const visit = () => {
        window.open(now.url, '_blank', 'noopener,noreferrer');
        flow.visited = true;
        AD.sheet.redraw();
        return false;
      };
      const blue = { kind: 'primary', default: true };
      const page = { text: S().openSignIn, run: visit };
      if (now.automatic) {
        const left = now.ends && ctx.until(now.ends);
        return {
          how: [how, W().codexAuto].join(' '), hint: now.code ? W().codexCodeHint : hint, code: now.code,
          wait: flow.visited || now.code ? [S().renewWaiting, left > 0 ? t(W().left, { countdown: AD.countdown(left) }) : null].filter(Boolean).join(' ') : null,
          // A missed notification must never strand an already completed login.
          check: flow.visited || now.code ? () => begin(flow, saveCodex, 'saving') : null,
          actions: [alternate, { ...page, ...blue }],
        };
      }
      const toPage = now.url && !flow.visited;                         // an older helper without login notifications
      return {
        how: now.url ? [how, W().codexManual].join(' ') : ctx.mine.mode === 'demo' ? W().codexDemo : W().codexRetry,
        hint: now.url ? hint : null, code: now.code,
        actions: [now.url && { ...page, ...(toPage ? blue : {}) },
          { text: W().saveSignIn, run: () => begin(flow, saveCodex, 'saving'), ...(toPage ? {} : blue) }].filter(Boolean),
      };
    },

    claude: (flow, ctx, now, item) => {
      if (flow.work) return { wait: flow.work === 'saving' ? W().saving : (ctx.mine.pending || {}).message || AD.copy.needs.runningSteps.stopping };
      if (now.open) {
        return { how: item ? t(W().desktopOpenAs, { who: item.who }) : W().desktopOpen, actions: [{ text: W().saveAccount, kind: 'primary', default: true, run: () => saveDesktop(flow) }] };
      }
      return { how: item ? t(W().desktopAs, { who: item.who }) : W().desktop, actions: [{ text: S().continue, kind: 'primary', default: true, run: () => askDesktop(flow).then(() => false) }] };
    },
  };

  const openPage = (flow, step) => ({ text: S().openSignIn, kind: 'primary', default: true, run: () => begin(flow, step) });

  function draw(flow, ctx) {
    const { provider, queue } = flow;
    const item = current(flow);
    const many = queue.length > 1;
    const title = many ? S().renewTitle : queue.length ? t(W().again, { label: mask(queue[0].label) }) : t(W().add, { app: AD.copy.app[provider] });
    if (flow.end) {                                                  // a step of its own: the focus goes to Done
      // A new account a Linked Mac adds waits on the Main Mac until the owner accepts it there (SPEC §0A A18 point 1 f).
      const waits = (email) => !!email && ctx.me.role === 'linked' && AD.model.accounts(provider, ctx.mine).some((one) => AD.model.waits(one) && same(one.email, email));
      const said = ({ text, email }) => (waits(email) ? `${text} ${t(W().addedWaits, { main: ctx.main })}` : text);
      return flow.end.length ? { title, step: '', body: steps(flow.end.map((one) => ({ icon: one.good ? 'check' : 'clock', tone: one.good ? 'good' : null, text: said(one) }))), actions: [{ text: S().done, default: true }] } : null;
    }
    if (flow.asks) return question(flow, () => { flow.asks = false; AD.sheet.redraw(); return false; });

    const now = standing(provider, ctx.mine);
    const { how, warn, wait, hint, code, check, actions = [] } = APPS[provider](flow, ctx, now, item);
    // On a Linked Mac a new sign-in goes to the Main Mac, but for an account this Mac holds, whose record it replaces here
    // (SPEC §6.5).
    const here = !!item && (asHere(flow, item, ctx.mine) || {}).place === 'here';
    const where = AD.model.SHARED.has(provider) && ctx.me.role === 'linked' && !here ? t(S().renewWhere, { me: ctx.me.name, main: ctx.main }) : null;
    const text = [how, where].filter(Boolean).join(' ');
    const rest = queue.slice(flow.at + 1).filter(({ id }) => !flow.results[id]);
    const busy = now.open || !!flow.work;
    const ending = flow.stopping || now.phase === 'restoring';
    const buttons = [
      busy ? { text: W().stopAsk, left: true, disabled: !now.open || !!flow.work || ending, run: () => ask(flow) } : many ? { text: S().stop, left: true } : null,
      // While agy's window is open it waits for one account only; and Skip doesn't leave a window behind that nobody needs.
      many && !(now.open && (provider === 'antigravity' || !rest.length)) ? { text: S().skip, disabled: !!flow.work, run: () => skip(flow) } : null,
      busy ? (provider === 'codex' && !flow.work ? null : { text: S().close }) : many ? null : { text: S().cancel },
      ...actions,
    ];
    return {
      title, step: many ? t(S().renewStep, { i: flow.at + 1, n: queue.length }) : null, waits: !actions.some((one) => one.default && !one.disabled),
      body: [
        item ? about(item) : null,
        flow.note ? callout(flow.note, 'bad', 'alert') : null, warn ? callout(warn) : null,
        text ? el('p', null, mask(text)) : null,
        code ? [el('p', null, W().codexCode), el('div', 'invite', el('span', 'invite__text selectable', code), button(W().copyCode, () => copy(code), { icon: 'copy' }))] : null,
        wait ? waiting(wait) : null,
        check ? button(W().codexCheck, check, { kind: 'small' }) : null,
        steps(rest.map((one) => ({ icon: 'clock', text: one.out ? t(AD.copy.card.signedOut, one) : one.ends ? t(W().endsThen, { label: one.label, when: AD.date(one.ends, { weekday: true }) }) : one.label }))),
        many && !flow.note ? null : quiet(hint),                     // in a row of them only after one went wrong
      ],
      actions: buttons.filter(Boolean),
    };
  }

  /** Who it is about, and how long that sign-in lasts. */
  function about({ label, email, out, ends }) {
    const left = out ? AD.copy.row.signedOut : ends ? t(AD.copy.row.ends, { when: AD.date(ends, { weekday: true }) }) : null;
    return subject(label, email, left ? el('span', 'tag tag--warn', left) : null);
  }

  const copy = (code) => navigator.clipboard.writeText(code).then(() => AD.toast(t(AD.copy.toast.copied, { what: W().code }), 'good'));

  // The window or page that is open serves the next account too.
  function skip(flow) {
    flow.results[current(flow).id] = 'skipped';
    if (advance(flow) && !flow.begun && PAGE.has(flow.provider)) {
      if (flow.provider === 'claude') return askDesktop(flow).then(() => false);
      begin(flow, startCodex);
    }
    AD.sheet.redraw();
    return false;
  }

  /** Do one of the sheet's own steps while the sheet says so; what goes wrong is said in it. Answers false: it stays open. */
  async function begin(flow, step, work = 'starting') {
    Object.assign(flow, { note: null, work, ours: true });
    redraw(flow);
    try {
      const went = await step(flow);
      flow.begun = went !== false && (!PAGE.has(flow.provider) || isOpen(flow));
    } catch (error) {
      flow.begun = isOpen(flow);
      flow.note = error.message;
    }
    flow.work = null;
    if (flow.shown) redraw(flow);
    else close(flow);                                                // closed meanwhile
    return false;
  }

  // ---- Codex ------------------------------------------------------------------------------------------

  async function startCodex(flow, method = flow.method || 'browser') {
    flow.method = method;
    const { plan_id: id } = await plan({ provider: 'codex', purpose: 'add' });
    await finished(await act('add', { provider: 'codex', plan_id: id, consent: 'now', method }));
  }

  async function changeMethod(flow, device) {
    if (isOpen(flow)) {
      const report = await stop(flow);
      if (report && (report.account || report.summary === 'Codex account saved.')) {
        codexSaved(flow, report);
        return;
      }
    }
    flow.visited = false;
    await startCodex(flow, device ? 'device_code' : 'browser');
  }

  // Whose sign-in it was, the report says: the account's id on the Mac you sit at, null for one that its list doesn't have
  // yet. The list alone can't tell: the Main Mac's still says "signed out" until the new sign-in has got there.
  async function saveCodex(flow) {
    const { plan_id: id } = await plan({ provider: 'codex', purpose: 'finish-login' });
    const report = await finished(await act('finish-login', { provider: 'codex', plan_id: id, consent: 'now' }));
    if (!report) refuse(W().codexEnded);
    codexSaved(flow, report);
    if (!flow.end && !flow.note) {
      flow.work = 'starting';
      redraw(flow);
      await startCodex(flow);
    }
  }

  function codexSaved(flow, report) {
    const ctx = AD.app.context;
    const rows = AD.model.accounts('codex', ctx.state);
    const added = rows.find((one) => !flow.known.some((old) => old.id === one.id));
    const whose = account('codex', report.account, ctx.mine) || added;
    const asked = current(flow) && asHere(flow, current(flow), ctx.mine);
    const theirs = placed(report.summary, ctx.mine) ? report.summary : null;
    flow.known = rows;
    arrived(flow, { email: whose && whose.email, savedId: report.account, right: !!asked && report.account === asked.id,
      text: theirs || (whose ? t(W().saved, { email: whose.email || whose.label }) : W().savedSome) });
  }

  // ---- Antigravity --------------------------------------------------------------------------------------

  async function startAgy(flow) {
    const item = current(flow);
    const body = { provider: 'antigravity', ...(item ? { id: item.id } : {}) };
    const found = await plan({ ...body, purpose: 'add' });
    if (found.blockers.length) {                                     // Google's terms first, once; then it goes on here
      AD.plans.terms(act, () => { show(flow); return begin(flow, startAgy); });
      return false;
    }
    await finished(await act('add', { ...body, plan_id: found.plan_id, consent: 'now' }));
    return true;
  }

  // ---- Claude Desktop ------------------------------------------------------------------------------------

  // Claude closes for it, so its sessions are asked about, as for a switch.
  function askDesktop(flow) {
    const item = current(flow);
    return AD.plans.open({
      view: 'add claude', here: true, ask: { provider: 'claude', purpose: 'add' }, action: 'add', send: { method: 'browser' },
      sheet: (found) => ({
        title: item ? t(W().again, { label: mask(item.label) }) : t(W().add, { app: AD.copy.app.claude }), top: item ? about(item) : null,
        how: [item ? t(W().desktopAs, { who: item.who }) : W().desktop, found.saves_outgoing && found.current ? t(S().savesOld, { old: found.current.label }) : null],
      }),
      then: (result) => followDesktop(flow, result, 'starting'),
    });
  }

  // Claude closes and opens again, and the sheet says so. A job that waits until Claude is idle goes on without the sheet.
  async function followDesktop(flow, { op }, work) {
    Object.assign(flow, { work, note: null, ours: true });
    show(flow);
    const report = await AD.plans.follow(op);
    flow.work = null;
    flow.begun = isOpen(flow);
    if (report === 'waits') {
      if (flow.shown) AD.sheet.close();
      kept.claude = flow;
    } else if (report && report.outcome === 'failed') {
      const { code, message } = report.error || {};
      flow.note = code === 'login_needed' ? W().desktopNotYet : message || report.summary;
    } else if (report && work === 'saving') {
      const { email } = AD.model.inUse('claude', AD.app.context.mine) || {};
      arrived(flow, { email, text: report.summary });
      if (current(flow) && !flow.note && flow.shown) await askDesktop(flow);
    }
    redraw(flow);
    return false;
  }

  function saveDesktop(flow) {
    kept.claude = flow;                                              // where [Finish…] comes back to, should this be given up
    return AD.plans.open({
      view: 'add claude', here: true, ask: { provider: 'claude', purpose: 'finish-login' }, action: 'finish-login',
      sheet: () => ({ title: t(W().saveTitle, { app: AD.copy.app.claude }), how: [W().saveDesktop] }), straight: (found) => found.idle,
      then: (result) => followDesktop(flow, result, 'saving'),
    }).then(() => false);
  }

  // ---- Ending a sign-in that is open ---------------------------------------------------------------------

  // Stop in the sheet, Cancel in Needs you. Return keeps waiting.
  function question(flow, back) {
    return {
      title: W().stopTitle, size: 'alert', body: el('p', null, W().stopHow[flow.provider]),
      actions: [{ text: W().keepWaiting, default: true, run: back }, { text: W().stopOk, kind: 'destructive', run: async () => { await stop(flow); return stopped(flow); } }],
    };
  }

  function ask(flow) {
    if (flow.provider === 'claude') return stopDesktop(() => show(flow));
    flow.asks = true;
    AD.sheet.redraw();
    return false;
  }

  async function stop({ provider }) {
    if (provider !== 'codex') return finished(await act('cancel-login', { provider }));
    const { plan_id: id } = await plan({ provider, purpose: 'cancel-login' });
    return finished(await act('cancel-login', { provider, plan_id: id, consent: 'now' }));
  }

  // A Terminal window that is still there has to be closed: the sheet says so, and goes when it is.
  function stopped(flow) {
    Object.assign(flow, { asks: false, stopping: true });
    if (!flow.shown || !isOpen(flow)) return undefined;
    AD.sheet.redraw();
    return false;
  }

  function stopDesktop(back) {
    return AD.plans.open({
      view: 'cancel-login', here: true, ask: { provider: 'claude', purpose: 'cancel-login' }, action: 'cancel-login', back,
      sheet: () => ({ title: W().stopTitle, how: [W().stopHow.claude], keep: W().keepWaiting }),
    });
  }

  function cancelLogin({ provider }) {
    if (!standing(provider, AD.app.context.mine).open) return undefined;
    if (provider === 'claude') return stopDesktop();
    return AD.sheet.open(() => ({ view: 'cancel-login', here: true, ...question(fresh(provider)) }));
  }

  // ---- Save ----------------------------------------------------------------------------------------------

  /** Keep the sign-in an app uses. Codex and agy go on as they are, so nothing is asked; Claude Desktop closes for it. */
  function save({ provider }) {
    const app = AD.copy.app[provider];
    return AD.plans.open({
      view: 'save', ask: { provider, purpose: 'capture' }, action: 'capture', straight: () => provider !== 'claude',
      sheet: (found, ctx) => ({ title: t(named(ctx, W().saveTitle, W().saveTitleOn), { app, mac: ctx.mac.name }), how: provider === 'claude' ? [W().saveDesktop] : [] }),
    });
  }

  // ---- Which app? ------------------------------------------------------------------------------------------

  const WHAT = { claude_cli: 'addClaudeCode', codex: 'addCodex', claude: 'addDesktop', antigravity: 'addAgy' };

  function choose() {
    AD.sheet.open((ctx) => {
      const names = { me: ctx.me.name, main: ctx.main, mac: ctx.mac.name };
      const choice = (app) => {
        const shared = AD.model.SHARED.has(app);                     // the Main Mac keeps these for every Mac, wherever they are made
        const there = ctx.away && !shared;
        const where = !ctx.linked ? null : t(shared && ctx.me.role === 'linked' ? S().addKept : S().addHere, names);
        return el('button', { type: 'button', class: 'app-choice', key: app, disabled: there, on: { click: () => start(app) } },
          el('span', 'app-choice__mark', icon(AD.app.SIGNS[app])), el('span', 'app-choice__name', AD.copy.app[app]),
          el('span', 'app-choice__what', there ? t(AD.copy.picker.doThere, names) : [S()[WHAT[app]], where].filter(Boolean).join(' ')));
      };
      return { view: 'add', title: S().addTitle, size: 'wide', body: [el('p', 'sheet__lead', S().addLead), el('div', 'apps', AD.app.APPS.map(choice))], actions: [{ text: S().cancel }] };
    });
  }

  // The summary of a Linked Mac has no list to add to.
  const here = (ctx) => offHere(ctx) || (ctx.device ? t(AD.copy.device.limits, { mac: ctx.mac.name }) : false);

  AD.app.command('add', { run: ({ provider } = {}) => (provider ? start(provider) : choose()), off: here });
  AD.app.command('renew', { run: ({ provider, ids }) => start(provider, ids), off: here });
  AD.app.command('cancel-login', { run: cancelLogin, off: here });
  AD.app.command('save', { run: save, off });
})();
