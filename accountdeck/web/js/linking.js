/* AccountDeck 2 — linking a Mac. On the Main Mac: how the Macs reach each other (once), the invite, and the code the new Mac
 * shows. On the new Mac: the invite, the code, and what linking does, which is confirmed there and nowhere else.
 * How far it is, says the server (link.setup, link.invite, link.join, link.merge): a sheet that is opened again goes on from
 * there. An invite is a secret. The page has it only from the answer that made it, and never shows it. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, button } = AD.dom;
  const { steps, callout, waiting, quiet, field, choices, account, list, offHere, more } = AD.parts;
  const { t } = AD;

  const CODE = 8;                              // characters of a code, without its dash
  const MASKED = 'AD2LINK1-•••• •••• •••• ••••';
  const INVITE = /AD2LINK1-[0-9A-Z]{20,}/;       // an invite's text, as protocol.INVITE_TEXT has it
  // The guide's page on the relay. A link that asks for a new window opens in the browser, from the app's own window too
  // (platform/dashboard_window.py). The repository is updates.py's REPO.
  const RELAY_GUIDE = 'https://github.com/boha-k/accountdeck/blob/main/relay/README.md';
  const SLOW = 60;                             // seconds without an answer, after which the sheet says what can be wrong
  const SAID_MS = 2000;                        // how long the button says "Copied"
  const REST_MS = 10000;                       // before the review is asked for again by itself

  const words = () => AD.copy.link;
  const run = (name, body = {}) => AD.app.context.action(name, body);      // link-… is always about the Mac you sit at
  const cancel = () => ({ text: AD.copy.sheet.cancel });
  const tell = (error) => AD.toast(error.message, 'bad');
  const mainOf = ({ join, main }) => (main || {}).name || (join || {}).main || words().theMain;

  // While one of these sheets is open the state is read every 2 s; the watcher at the end slows it down again.
  function open(spec) {
    AD.sheet.open(spec);
    AD.api.hurry('linking', true);
  }

  // ---- On the Main Mac: how the Macs reach each other ---------------------------------------------------

  /** A shared folder, the simplest and chosen first, or your own relay. Then the first invite. With `again` a relay that has
   * lost the link is set up once more; its address stays (DESIGN §0 point 24). */
  function setUp({ again } = {}) {
    let kind = 'folder';
    let made = false;                          // set up, and only the invite went wrong
    const typed = { url: '', token: '', path: '' };
    const input = (name, more) => ({ type: 'text', value: typed[name], on: { input: (event) => { typed[name] = event.target.value; AD.sheet.redraw(); } }, ...more });
    const given = (...names) => names.every((name) => typed[name].trim());

    const token = () => field(words().setupToken, words().setupTokenHint, input('token', { type: 'password', class: 'field', 'data-focus': again ? '' : null }));
    const place = {
      relay: () => el('div', 'form__fields', field(words().relayUrl, null, input('url', { type: 'url', placeholder: 'https://adeck-relay.example.workers.dev' })), token()),
      folder: () => el('div', 'form__fields', field(words().folderPath, words().folderPathHint, input('path', { placeholder: '/Volumes/Shared/AccountDeck Link' }))),
    };

    async function first() {
      const carrier = kind === 'relay' ? { kind, url: typed.url.trim() } : { kind, path: typed.path.trim() };
      if (!made) await run('link-setup', { carrier, ...(kind === 'relay' ? { setup_token: typed.token.trim() } : {}) });
      made = true;
      await invite({ step: 2 });
    }

    // The item about the relay goes away by itself. A Mac the relay doesn't know any more has to be linked again.
    async function once() {
      const { missing = [] } = await run('link-relay-again', { setup_token: typed.token.trim() });
      AD.sheet.close();
      if (missing.length) AD.toast(t(words().againMissing, { names: list(missing) }), 'warn');
    }

    return AD.sheet.open((ctx) => {
      const L = words();
      const { setup } = ctx.mine.link;
      const ready = again ? given('token') : kind === 'relay' ? given('url', 'token') : given('path');
      return {
        view: 'link-setup', here: true, title: L.setupTitle, step: again ? null : t(AD.copy.sheet.renewStep, { i: 1, n: 2 }),
        body: again ? [
          el('p', 'sheet__lead', AD.copy.needs.relayLostDetail),
          el('div', 'choice', el('div', 'form__fields', field(L.relayUrl, null, { type: 'url', value: setup.address || '', readonly: true }), token())),
        ] : [
          el('p', 'sheet__lead', L.setupLead),
          choices(AD.copy.settings.carrier, 'carrier', [
            { value: 'folder', name: L.folder, what: L.folderHint, more: kind === 'folder' ? place.folder() : null, disabled: made },
            { value: 'relay', name: L.relay, what: [`${L.relayHint} `, el('a', { href: RELAY_GUIDE, target: '_blank', rel: 'noopener noreferrer' }, L.relayGuide)], more: kind === 'relay' ? place.relay() : null, disabled: made },
          ], kind, (picked) => { kind = picked; AD.sheet.redraw(); }),
        ],
        actions: [cancel(), { text: AD.copy.sheet.continue, kind: 'primary', default: true, disabled: !ready, run: again ? once : first }],
      };
    });
  }

  // ---- On the Main Mac: the invite, then the code ----------------------------------------------------------

  let text = null;                             // the open invite, as link-invite answered it

  /** Add a Mac…: the set-up the first time; else a new invite, or the question of a Mac that has answered the last one. */
  function add() {
    const { setup, invite: last } = AD.app.context.mine.link;
    if (setup.state === 'off') return setUp();
    return last && last.state === 'code_needed' ? inviting() : invite();
  }

  async function invite({ step } = {}) {
    ({ text } = await run('link-invite'));
    return inviting({ step, since: AD.app.context.now });
  }

  function inviting({ step, since = AD.app.context.now } = {}) {
    let code = '';
    let wrong = false;
    let copied = false;
    let over = false;                          // the code was right: closing the sheet ends nothing any more

    async function copy() {
      await navigator.clipboard.writeText(text);
      copied = true;
      AD.parts.aloud(words().copied);
      window.setTimeout(() => { copied = false; AD.sheet.redraw(); }, SAID_MS);
    }

    async function confirm(mac) {
      const { ok } = await run('link-confirm', { code });
      if (ok) {
        over = true;
        AD.sheet.close();
        AD.toast(`${t(AD.copy.needs.mergeTitleThere, { mac })}. ${AD.copy.needs.mergeDetailThere}`, 'good');
        return undefined;
      }
      wrong = true;
      AD.sheet.redraw();
      const input = document.querySelector('.sheet .code-input');
      if (input) {                                                   // not after the last try: the invite is gone then
        input.focus();
        input.select();
        AD.parts.aloud(document.getElementById('code-tries').textContent);
      }
      return false;
    }

    const asking = (now) => {
      const L = words();
      const mac = now.joiner;
      const tries = now.tries_left === 1 ? L.codeTry : t(L.codeTries, { n: now.tries_left });
      const say = t(L.codeLead, { mac });
      return {
        title: t(L.codeTitle, { mac }),
        body: [
          el('label', 'form__section', el('span', null, say),
            el('input', {
              class: 'code-input', type: 'text', maxlength: String(CODE + 1), placeholder: 'XXXX-XXXX', autocomplete: 'off', autocapitalize: 'characters', spellcheck: 'false',
              'aria-label': say, 'aria-describedby': 'code-tries', 'data-focus': '', on: { input: (event) => { code = event.target.value; AD.sheet.redraw(); } },
            }),
            el('span', { class: ['form__hint', wrong && 'tone-bad'], id: 'code-tries' }, wrong ? `${t(L.codeWrong, { mac })} ${tries}` : tries)),
          quiet(t(L.codeWhat, { mac })),
        ],
        actions: [cancel(), { text: t(L.codeOk, { mac }), kind: 'primary', default: true, disabled: code.replace(/[^0-9a-z]/gi, '').length !== CODE, run: () => confirm(mac) }],
      };
    };

    const showing = (now, ctx) => {
      const L = words();
      const late = now.text && ctx.now - since > SLOW * 1000;        // why it can stay silent, once it does
      return {
        title: L.addTitle, step: step ? t(AD.copy.sheet.renewStep, { i: step, n: step }) : null,
        body: [
          el('ol', 'steps steps--numbered', L.addSteps.map((line, i) => el('li', null, el('span', { class: 'steps__number num', 'aria-hidden': 'true' }, String(i + 1)), el('span', null, line)))),
          el('div', 'invite', el('span', { class: 'invite__text', 'aria-hidden': 'true' }, MASKED), button(copied ? L.copied : L.copy, copy, { icon: copied ? 'check' : 'copy', key: 'copy' })),
          waiting(L.waiting),
          late ? quiet(now.text) : null,
          more(L.addAway, el('p', null, L.addAwayText)),               // over SSH: closed, at the bottom (DESIGN §0 point 24)
        ],
        actions: [cancel()], waits: true,                              // Cancel is all there is: the focus starts on the title
      };
    };

    // It ran out, or the code was wrong too often: the server says which.
    const ended = (now) => ({
      title: words().addTitle, body: callout(now.text),
      actions: [cancel(), { text: words().newInvite, kind: 'primary', default: true, run: () => invite({ step }) }],
    });

    let seen = false;
    return open((ctx) => {
      const now = ctx.mine.link.invite;
      if (!now && seen) return null;                                 // linked, or cancelled somewhere else
      seen = seen || !!now;
      const state = now ? now.state : 'waiting';
      return {
        view: 'link-invite', here: true,
        // Closing ends the invite, unless the code was right or the invite is gone already (the state may say so first).
        onClose: () => { text = null; if (!over && AD.app.context.mine.link.invite) run('link-invite-cancel').catch(tell); },
        ...(state === 'code_needed' ? asking(now) : state === 'waiting' ? showing(now || {}, ctx) : ended(now)),
      };
    });
  }

  // ---- On the new Mac: the invite, then its code ---------------------------------------------------------------

  const spell = (code) => code.split('-').map((half) => [...half].join(' ')).join(', ');

  /** The invite in the field, from its input event and the text it had before: a pasted one is a secret and stands there
   * shortened, as the Main Mac shows it (mocks 42, 71); one typed key by key stays as typed, and an edit of the shortened
   * one starts again from nothing. */
  function pasted(event, before) {
    const field = event.target;
    const whole = INVITE.exec(field.value);
    if (whole && (/^insertFrom/.test(event.inputType || '') || field.value.length - before.length > 1)) {
      field.value = MASKED;
      return whole[0];
    }
    if (field.value.includes('•')) field.value = '';
    return field.value;
  }

  /** Link to a Main Mac…: from where the server is with it. */
  function join() {
    let invited = '';
    let shown = '';                            // what the invite's field showed, for `pasted`
    let folder = '';
    let where = null;                          // the server's question for the shared folder, once it has asked
    let said = null;                           // the code VoiceOver has heard

    async function send() {
      try {
        await run('link-join', { invite: invited.trim(), ...(where ? { folder: folder.trim() } : {}) });
        invited = '';
      } catch (error) {
        if (error.code !== 'not_found') throw error;
        // The server names the folder the link made inside the one the owner chose; the page names the owner's, and the
        // invite doesn't carry the Main Mac's name (DESIGN §0 point 28).
        const L = words();
        if (where) throw Object.assign(error, { message: t(L.joinFolderWrong, { main: L.theMain }) });
        where = t(L.joinFolder, { main: L.theMain });
        AD.sheet.redraw();
        const input = document.querySelector('.sheet .form__field input');
        if (input) input.focus();
      }
      return false;                                                  // what comes next stands in this sheet
    }

    const paste = (failed, ctx) => {
      const L = words();
      const copy = ctx.mine.link.connection.state === 'copied' && (ctx.mine.link.notice || []).find((one) => one.kind === 'copied');
      const from = copy && copy.args && copy.args.mac;
      return {
        title: L.joinTitle,
        body: [
          failed ? callout(failed, 'bad', 'alert') : null,
          copy ? el('p', null, from ? t(L.joinCopied, { mac: from }) : L.joinCopiedUnknown) : null,
          el('p', null, L.joinLead),
          el('input', { key: 'invite', class: 'field selectable', type: 'text', placeholder: 'AD2LINK1-…', 'aria-label': L.joinField, 'data-focus': '', autocomplete: 'off', spellcheck: 'false', on: { input: (event) => { invited = pasted(event, shown); shown = event.target.value; where = null; AD.sheet.redraw(); } } }),
          where ? field(where, L.folderPathHint, { type: 'text', placeholder: '/Volumes/Shared/AccountDeck Link', on: { input: (event) => { folder = event.target.value; AD.sheet.redraw(); } } }) : null,
        ],
        actions: [cancel(), { text: AD.copy.sheet.continue, kind: 'primary', default: true, disabled: !invited.trim() || (where && !folder.trim()), run: send }],
      };
    };

    const showing = ({ code, text: line }, main) => {
      const L = words();
      if (code && code !== said) {
        said = code;
        window.setTimeout(() => AD.parts.aloud(t(L.sayCode, { code: spell(code) })), 0);      // once the sheet stands there
      }
      return {
        title: t(L.showTitle, { main }), waits: true,
        body: [
          code ? el('div', { class: 'code selectable', 'aria-label': t(L.sayCode, { code: spell(code) }) }, code) : null,
          code ? el('p', null, t(L.showLead, { main })) : null,
          waiting(code ? t(L.showWaiting, { main }) : line),
        ],
        actions: [cancel()],
      };
    };

    return open((ctx) => {
      const { link } = ctx.mine;
      const now = link.join;
      const under = now && /^(waiting|show_code)$/.test(now.state);
      if (link.role === 'linked') return deckComing(ctx);            // the code was right: the review takes over
      return {
        view: 'link-join', here: true, onClose: () => { const { join: left } = AD.app.context.mine.link; if (left && left.state !== 'done') run('link-invite-cancel').catch(tell); },
        ...(under ? showing(now, mainOf(link)) : paste(now && now.state === 'failed' ? now.text : null, ctx)),
      };
    });
  }

  // ---- On the new Mac: what linking does -------------------------------------------------------------------------

  // Before the Main Mac's deck is here nobody can say what linking would do.
  function deckComing(ctx) {
    const main = mainOf(ctx.mine.link);
    return { view: 'link-review', here: true, waits: true, title: t(words().reviewTitle, { main }), body: waiting(t(words().showWaiting, { main })), actions: [cancel()] };
  }

  const SIGNS = { retired: 'key', coming: 'arrow', signin: 'alert' };

  /** One line for each thing linking does with the sign-ins of this Mac. `again`: the owner confirmed it once. Then what is
   * different now comes first, one by one, and what is done already isn't said again. */
  function outcomes(all, ctx, again) {
    const L = words();
    const { link } = ctx.mine;
    const main = mainOf(link);
    const deck = (link.merge || {}).deck;
    const rows = all.filter((row) => !row.changed);
    const of = (outcome) => rows.filter((row) => row.outcome === outcome);
    const say = (found, one, many, sign) => (found.length ? { icon: sign, text: t(found.length === 1 ? one : many, { label: found[0].label, names: list(found.map((row) => row.label)), n: found.length, main }) } : null);
    const here = (row) => row.waits && (account(row.provider, row.account, ctx.mine) || {}).active;
    return [
      ...all.filter((row) => row.changed).map((row) => ({ icon: SIGNS[row.outcome], text: row.text })),
      deck && !again ? { icon: 'desktop', text: t(L.reviewDeck, { main, claude: deck.claude_cli || 0, codex: deck.codex || 0 }) } : null,
      say(of('retired'), L.reviewMatchOne, L.reviewMatch, SIGNS.retired),
      say(of('coming'), L.reviewMove, L.reviewMoves, SIGNS.coming),
      say(of('signin'), L.reviewSignin, L.reviewSignins, SIGNS.signin),
      // A sign-in that a session uses stays until that session has ended.
      ...rows.filter(here).map((row) => ({ icon: 'terminal', text: t(row.outcome === 'coming' ? L.reviewRunningMove : L.reviewRunning, { label: row.label, main }).replace('Claude Code', AD.copy.app[row.provider]) })),
      ...rows.filter((row) => row.waits && !here(row) && row.text).map((row) => ({ icon: 'clock', text: row.text })),
      again ? null : { icon: 'check', text: L.reviewLocal },
    ];
  }

  let asking = false;                          // the plan is on its way

  /** Review…: what linking does to this Mac, and Link. Nothing has changed until then. `still` says whether the sheet is
   * wanted when the plan has come. */
  async function review({ still } = {}) {
    const { merge } = AD.app.context.mine.link;
    if (!merge || asking) return undefined;
    if (merge.state === 'waiting') return open((ctx) => (ctx.mine.link.merge ? deckComing(ctx) : null));
    asking = true;
    try {
      return await AD.macs.planned({
        ask: 'link-merge-plan', act: 'link-merge', still,
        sheet: (plan, ctx, send) => {
          const L = words();
          const main = mainOf(ctx.mine.link);
          const rows = plan.rows || [];
          const again = rows.some((row) => row.changed);          // confirmed before, and not what it was then
          return ctx.mine.link.role === 'linked' && {
            view: 'merge', size: 'wide', title: t(again ? L.reviewAgainTitle : L.reviewTitle, { main }),
            body: [el('p', 'sheet__lead', again ? L.reviewAgainLead : L.reviewLead), steps(outcomes(rows, ctx, again))],
            actions: [cancel(), { text: again ? AD.copy.sheet.continue : t(L.reviewOk, { main }), kind: 'primary', default: true, run: send }],
          };
        },
      });
    } finally {
      asking = false;
    }
  }

  // ---- What goes on by itself ------------------------------------------------------------------------------------------

  const FOLLOWED = new Set(['link-invite', 'link-join', 'link-review']);
  let rest = 0;                                // not before then is the review asked for again

  AD.app.watch('linking a Mac', (ctx) => {
    const { view } = AD.sheet;
    AD.api.hurry('linking', FOLLOWED.has(view));
    // Once the Main Mac's deck is here, the review takes the place of the sheet that waited for it.
    const { merge } = (ctx.mine || {}).link || {};
    if (view !== 'link-review' || !merge || merge.state !== 'ready' || ctx.now < rest) return;
    review({ still: () => AD.sheet.view === 'link-review' }).catch((error) => { rest = ctx.now + REST_MS; tell(error); });
  });

  AD.app.command('link-setup', { run: setUp, off: offHere });
  AD.app.command('add-mac', { run: add, off: offHere });
  AD.app.command('link-join', { run: join, off: offHere });
  AD.app.command('merge', { run: review, off: offHere });
})();
