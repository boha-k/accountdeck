/* AccountDeck 2 — what the More menu opens: what happened lately, the last switch explained, AccountDeck's own health with
 * its log, the shortcuts, Quit, and the clock of a demo. The record of a switch, the health checks and the log never leave
 * the Mac they were made on, so those two sheets are about the Mac you sit at, whichever one is on the page. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, maskEmail: mask } = AD.dom;
  const { steps, quiet, facts, more, named } = AD.parts;
  const t = (...args) => AD.t(...args);

  const done = () => [{ text: AD.copy.sheet.done, default: true }];
  const isNum = (value) => typeof value === 'number' && Number.isFinite(value);

  // ---- Activity -------------------------------------------------------------------------------------

  function activity() {
    const W = AD.copy.activity;
    AD.sheet.open((ctx) => {
      const { events } = ctx.state;
      const { name } = ctx.device ? ctx.me : ctx.mac;                // looking at a Linked Mac, the state is this Mac's own
      return {
        view: 'activity', title: t(named(ctx, W.title, W.titleOn), { mac: name }),
        // Nothing in it takes the focus, so the list does: the arrow keys scroll it.
        body: events.length ? el('div', { tabindex: '0', role: 'group', 'aria-label': W.title }, facts(events.map((event) => [AD.clock(event.at), event.message]))) : quiet(W.none),
        actions: done(),
      };
    });
  }

  // ---- Explain Last Switch ------------------------------------------------------------------------------

  const TIMES = new Set(['at', 'started', 'finished']);
  const near = (one, other) => isNum(one) && isNum(other) && Math.abs(one - other) < 5;
  // The history keeps no app with a line (core.py events), so a line is about the record's app only when it names it, or
  // when it is auto-switch's own reason for it: another app's switch at the same time is not this one (review P3).
  const NAMES = { claude_cli: /\b(Terminals?|Claude Code)\b/, claude: /\bClaude\b(?! Code)/, codex: /\bCodex\b/, antigravity: /\b(Antigravity|agy)\b/ };
  const about = (event, record, auto) => !NAMES[record.provider] || NAMES[record.provider].test(event.message) || (!!auto && event.message === auto.reason);
  const inWords = (key) => { const text = key.replace(/[_-]+/g, ' '); return text[0].toUpperCase() + text.slice(1); };

  /** A value of the record, as it was written down: names, numbers, yes or no, lists and groups of them. */
  function value(key, item) {
    const W = AD.copy.explain;
    if (item === null || item === undefined) return W.notRecorded;
    if (typeof item === 'boolean') return item ? W.yes : W.no;
    if (isNum(item) && TIMES.has(key)) return AD.clock(item);
    if (Array.isArray(item)) {
      if (item.every((one) => one === null || typeof one !== 'object')) return item.length ? mask(item.join(', ')) : '–';
      return item.map((one) => el('div', null, value(key, one)));
    }
    if (typeof item === 'object') return el('dl', 'facts', Object.keys(item).map((name) => [el('dt', null, inWords(name)), el('dd', null, value(name, item[name]))]));
    return mask(item);
  }

  function told(record, ctx) {
    const W = AD.copy.explain;
    const { mine } = ctx;
    const report = mine.report && mine.report.op === record.op ? mine.report : null;
    const cli = record.provider === 'claude_cli' ? mine.providers.claude_cli : null;
    const auto = cli && cli.autoswitch.last && near(cli.autoswitch.last.at, record.finished) ? cli.autoswitch.last : null;
    const event = mine.events.find((one) => near(one.at, record.finished) && !['refresh', 'usage'].includes(one.kind) && about(one, record, auto));
    const hit = cli && cli.watch && cli.watch.last;
    const moved = hit && hit.counted && W.limits[hit.kind] && isNum(hit.reaction_s) && near(hit.at + hit.reaction_s, record.finished) ? hit : null;
    const whose = moved && AD.model.accounts('claude_cli', mine).find((one) => one.id === moved.account);
    const tens = (seconds) => String(Math.round(seconds * 10) / 10);
    const lines = (rows) => (rows || []).map((row) => `${row.label}: ${row.detail}`);
    return {
      lead: report ? (report.error && report.error.message) || report.summary : event && event.message,
      rows: [
        [W.when, AD.clock(record.finished || record.started)],
        [W.took, record.finished ? t(W.seconds, { n: tens(record.finished - record.started) }) : W.unfinished],
        [W.signIn, [W[(record.verification || {}).result], report && report.verify_reason].filter(Boolean)],
        [W.why, auto && auto.reason],
        [W.moved, moved && t(W.movedAfter, { n: tens(moved.reaction_s), label: whose ? whose.label : W.someone, limit: W.limits[moved.kind] })],
        [AD.copy.sheet.stays, report && lines(report.carried)],
        [AD.copy.sheet.changes, report && lines(report.account_bound)],
      ],
    };
  }

  async function explain() {
    const W = AD.copy.explain;
    let record = null;
    let none = null;
    try {
      record = await AD.api.get('/api/manifest', null, { here: true });
    } catch (error) {
      if (error.code !== 'not_found') throw error;
      none = error.message;
    }
    AD.sheet.open((ctx) => {
      const { lead, rows } = record ? told(record, ctx) : { lead: none };
      return {
        view: 'explain', size: record ? 'wide' : null, here: true, title: t(named(ctx, W.title, W.titleOn), { me: ctx.me.name }),
        body: [
          lead && el('p', null, mask(lead)), record && facts(rows),
          record && more(W.record, value('', record)),
        ],
        actions: done(),
      };
    });
  }

  // ---- Diagnostics --------------------------------------------------------------------------------------

  /** What is wrong or worth a look, worst first: the doctor's checks, then what the service reports of itself when no check
   * says it already. */
  function findings(mine) {
    const [W, N] = [AD.copy.health, AD.copy.needs];
    const { health, service } = mine;
    const words = (check) => [check.text, check.action].filter(Boolean).join(' ');
    const of = (level) => (health ? health.checks.filter((check) => check.level === level) : []);
    const failing = of('fail');
    const { watch } = mine.providers.claude_cli || {};
    return {
      bad: [
        ...failing.map(words),
        service.watchdog.state === 'braked' ? `${N.stuckTitle}. ${N.stuckDetail}` : null,
        service.db.quick_check && service.db.quick_check.result === 'damaged' && !failing.some((check) => check.id === 'db') ? `${N.damagedTitle}. ${N.damagedDetail}` : null,
      ].filter(Boolean),
      look: [
        ...of('warn').map(words),
        service.db.restored_from ? t(W.restored, { clock: AD.clock(service.db.restored_from) }) : null,
        watch && !watch.running ? AD.copy.settings.watchOff : null,
      ].filter(Boolean),
    };
  }

  function state({ health }, { bad, look }) {
    const W = AD.copy.health;
    if (!health) return ['clock', 'muted', W.waiting];
    if (bad.length) return ['warning', 'bad', AD.copy.needs.healthTitle];
    if (look.length) return ['info', 'warn', look.length === 1 ? W.okNote : t(W.okNotes, { n: look.length })];
    return ['check-circle', 'good', W.ok];
  }

  // The service itself: the watchdog that restarts it, and its database.
  function service({ watchdog, db }, ctx) {
    const W = AD.copy.health;
    const restarts = watchdog.restarts_last_hour;
    return [
      [W.watchdog, [W.watchdogStates[watchdog.state] || watchdog.state, restarts ? (restarts === 1 ? W.restartsOne : t(W.restarts, { n: restarts })) : null].filter(Boolean)],
      [W.database, [
        db.quick_check ? t(W.checked, { age: AD.age(ctx.now / 1000 - db.quick_check.at) }) : null,
        isNum(db.backups) ? (db.backups ? (db.backups === 1 ? W.backupsOne : t(W.backups, { n: db.backups })) : W.noBackup) : null,
      ].filter(Boolean)],
    ];
  }

  // The settings every account of an app shares: what is set up, never what is in it.
  function setup({ message, note, groups }) {
    const W = AD.copy.health;
    const status = (group) => (group.error ? W.review : group.servers.length ? group.servers.join(', ') : group.present ? W.kept : W.notSetUp);
    return more(W.setup, el('div', 'form__section', quiet(message), facts((groups || []).map((group) => [group.label, status(group)])), quiet(note)));
  }

  async function diagnostics() {
    const W = AD.copy.health;
    const { lines } = await AD.api.get('/api/diagnostics', { lines: 200 }, { here: true });
    AD.sheet.open((ctx) => {
      const { mine } = ctx;
      const { health } = mine;
      const found = findings(mine);
      const [sign, tone, words] = state(mine, found);
      const checks = [...(health ? health.checks.map((check) => [W.levels[check.level], check.text]) : []), ...service(mine.service, ctx)];
      return {
        view: 'diagnostics', size: 'wide', here: true, title: t(named(ctx, W.title, W.titleOn), { me: ctx.me.name }),
        body: [
          el('p', null, el('span', { class: ['status', `tone-${tone}`] }, icon(sign, { small: true }), words),
            health ? el('span', 'tone-muted', ` · ${t(W.ago, { age: AD.age(ctx.now / 1000 - health.at) })}`) : null),
          steps([...found.bad.map((text) => ({ text, icon: 'warning', tone: 'bad' })), ...found.look.map((text) => ({ text, icon: 'info', tone: 'warn' }))]),
          more(t(W.all, { n: checks.length }), checks),
          setup(mine.setup),
          el('div', 'form__section', el('h3', { class: 'section-label', id: 'log' }, W.log),
            el('pre', { class: 'log', tabindex: '0', 'aria-labelledby': 'log' }, lines.map(mask).join('\n')), quiet(W.logHint)),
        ],
        actions: done(),
      };
    });
    const log = document.querySelector('.sheet .log');
    if (log) log.scrollTop = log.scrollHeight;                        // the newest line is the last
  }

  // ---- Keyboard Shortcuts, Quit, the demo's clock --------------------------------------------------------

  function shortcuts() {
    const W = AD.copy.shortcuts;
    AD.sheet.open((ctx) => ({
      view: 'shortcuts', here: true, title: W.title,
      body: facts(Object.entries({ ...(ctx.linked ? W.withMacs : {}), ...W.keys })), actions: done(),
    }));
  }

  function quit() {
    const S = AD.copy.sheet;
    AD.sheet.open((ctx) => ({
      view: 'quit', size: 'alert', here: true, title: t(named(ctx, S.quitTitle, S.quitTitleOn), { me: ctx.me.name }),
      body: el('p', null, S.quitBody), actions: [{ text: S.cancel, default: true }, { text: S.quit, run: AD.app.quit }],
    }));
  }

  const STEP = 15 * 60 * 1000;                  // the demo's clock moves in quarters of an hour, up to a day either way

  function demoClock() {
    const W = AD.copy.demo;
    let sent = null;
    // Once the handle rests: each step is an action, and the whole page follows it.
    const move = (ms) => {
      window.clearTimeout(sent);
      sent = window.setTimeout(() => AD.dom.busy(null, AD.app.setDemoShift(ms)), 150);
    };
    const words = (ms) => (ms ? t(ms > 0 ? W.later : W.earlier, { time: AD.countdown(Math.abs(ms) / 1000) }) : W.now);
    let at = AD.app.demoShift() / STEP;
    const set = (next) => { at = next; move(next * STEP); AD.sheet.redraw(); };
    AD.sheet.open(() => ({
      view: 'demo-clock', size: 'alert', here: true, title: W.title,
      body: [
        el('input', { type: 'range', min: '-96', max: '96', step: '1', value: String(at), 'data-focus': '', 'aria-label': W.title, 'aria-valuetext': words(at * STEP), on: { input: (event) => set(Number(event.target.value)) } }),
        el('p', { class: 'num', role: 'status' }, words(at * STEP)),
      ],
      actions: [{ text: W.reset, left: true, disabled: !at, run: () => { set(0); return false; } }, ...done()],
    }));
  }

  AD.app.command('activity', { run: activity });
  AD.app.command('explain', { run: explain });
  AD.app.command('diagnostics', { run: diagnostics });
  AD.app.command('shortcuts', { run: shortcuts });
  AD.app.command('quit', { run: quit });
  AD.app.command('demo-clock', { run: demoClock, off: (ctx) => ctx.mine.mode !== 'demo' });
})();
