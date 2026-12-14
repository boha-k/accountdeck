/* AccountDeck 2 — updating AccountDeck on the Mac you sit at (state.update, accountdeck/updates.py): the question before
 * it, What's New, skipping a version, and what Settings › About says about the last check.
 * The service keeps nothing of GitHub's answer but a version, which it checks, and that version's release page. The page
 * checks both again: a version is dotted numbers, the release page is
 * https://github.com/<owner>/<repo>/releases/tag/v<that version> and nothing else.
 * start-update names the version on screen; the service refuses any other. It opens a Terminal window with the installer,
 * which stops and starts AccountDeck by itself: the page loses its connection, and the app's own window closes with it. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, maskEmail: mask } = AD.dom;
  const { callout, named } = AD.parts;
  const t = (...args) => AD.t(...args);

  const VERSION = /^[0-9]+(?:\.[0-9]+){1,3}$/;
  const RELEASE = /^\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/releases\/tag\/v([0-9]+(?:\.[0-9]+){1,3})$/;
  const OWN_WINDOW = navigator.userAgent.includes('AccountDeck2App');      // how platform/dashboard_window.py names it
  const SILENT = new Set(['off', 'unavailable']);                          // GitHub isn't asked

  const W = () => AD.copy.update;
  const act = (name, body) => AD.app.context.action(name, body, { here: true });
  const valid = (version) => typeof version === 'string' && version.length <= 32 && VERSION.test(version);

  /** The update block while it offers a version, else null. */
  const offered = ({ mine: { update } }) => (update.status === 'available' && valid(update.latest) ? update : null);

  /** The release page of the version on offer, or null for anything that isn't exactly that. */
  function releasePage({ url, latest }) {
    let page;
    try { page = new URL(url); } catch (error) { return null; }
    const tag = RELEASE.exec(page.pathname);
    const plain = page.protocol === 'https:' && page.hostname === 'github.com' && !page.port && !page.username && !page.password && !page.search && !page.hash;
    return plain && tag && tag[1] === latest ? page.href : null;
  }

  async function open() {
    // "Update AccountDeck on MacBook Pro" can stand under Needs you before this Mac has heard of the new version.
    if (!offered(AD.app.context) && !SILENT.has(AD.app.context.mine.update.status)) await act('check-update', {});
    if (!offered(AD.app.context)) return AD.app.run('settings', 'about');
    const S = AD.copy.sheet;
    return AD.sheet.open((ctx) => {
      const update = offered(ctx);
      if (!update) return null;                                      // skipped, or not offered any more
      const { latest: version, blocked } = update;
      const page = releasePage(update);
      return {
        view: 'update', here: true, title: t(named(ctx, S.updateTitle, S.updateTitleOn), { me: ctx.me.name, version }),
        body: [el('p', null, S.updateBody), blocked ? callout([el('p', null, S.blocked), el('p', null, mask(blocked))]) : null],
        actions: [
          { text: S.skipVersion, left: true, run: () => skip(version) },
          page ? { text: S.whatsNew, left: true, run: () => { window.open(page, '_blank', 'noopener'); return false; } } : null,
          { text: S.cancel }, { text: S.updateOk, kind: 'primary', default: true, disabled: !!blocked, run: () => start(version) },
        ].filter(Boolean),
      };
    });
  }

  async function skip(version) {
    await act('skip-update', { version });
    AD.sheet.close();
    AD.toast(t(W().skippedNow, { version }), 'info');
  }

  async function start(version) {
    const { started } = await act('start-update', { version });
    const to = valid(started) ? started : version;
    AD.sheet.open((ctx) => ({
      view: 'update', size: 'alert', here: true, title: t(named(ctx, W().started, W().startedOn), { me: ctx.me.name, version: to }),
      body: el('p', null, OWN_WINDOW ? W().window : W().page), actions: [{ text: AD.copy.sheet.done, default: true }],
    }));
  }

  // ---- Settings › About ---------------------------------------------------------------------------------

  let asking = false;                          // Check Now waits for its answer

  /** The last check in words: {text, hint, busy, off}; `off` says why Check Now can't be used. */
  function status(ctx) {
    const { update } = ctx.mine;
    const ago = (at, words) => (at ? t(words, { age: AD.age(ctx.now / 1000 - at) }) : null);
    const says = (text, ...hint) => ({ text: t(text, { version: update.latest }), hint: hint.filter(Boolean).join(' ') || null });
    if (asking || update.checking) return { text: W().checking, busy: true };
    const checked = ago(update.checked_at, W().checked);
    switch (valid(update.latest) || !['available', 'skipped'].includes(update.status) ? update.status : 'unavailable') {
      case 'available': return says(W().available, t(W().have, { current: update.current }), checked);
      case 'skipped': return says(W().skipped, W().again, checked);
      case 'current': return says(AD.copy.settings.upToDate, checked);
      case 'never': return says(W().never, W().neverHint);
      case 'failed': return says(W().failed, W().failedHint, ago(update.failed_at, W().tried));
      case 'off': return { ...says(W().off, W().offHint), off: true };
      default: return { ...says(W().unavailable, mask(update.reason || '')), off: true };
    }
  }

  /** Check Now: one check (the service waits a few seconds for GitHub); then the line says what it found. */
  async function check() {
    asking = true;
    AD.sheet.redraw();
    try {
      await act('check-update', {});
    } finally {
      asking = false;
      AD.sheet.redraw();
    }
    const { text, hint } = status(AD.app.context);
    AD.dom.announce([text, hint].filter(Boolean).join(' '));
  }

  AD.app.command('update', { run: open });
  AD.update = { status, check, offered };
})();
