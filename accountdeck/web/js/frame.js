/* AccountDeck 2 — the frame: the toolbar, the places for the parts of the page, and what the page has to say by itself:
 * that it is still reading, that AccountDeck doesn't answer, that this window is read-only.
 * The other modules fill the places (AD.app.view); until one does, a place is empty. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, ring, meter, spinner, fill } = AD.dom;
  const { t, age } = AD;

  const PLACES = ['needs', 'deck', 'list'];    // in the order Tab and VoiceOver go

  let stage = null;                            // the three places; a new one for each Mac, so nothing carries over
  let last = {};                               // place → the nodes standing there

  // ---- The toolbar ----------------------------------------------------------------------------------

  function where(ctx) {
    const name = ctx.mine ? ctx.mac.name : AD.copy.app.name;
    const words = line(ctx);
    return el('div', 'toolbar__where',
      el('h1', 'toolbar__mac', el('span', { class: 'name', title: name }, name), ctx.linked && ctx.mac.this ? [' ', el('span', 'tag', AD.copy.picker.thisMac)] : null),
      words ? el('p', { class: ['toolbar__mood', `tone-${words.tone}`], role: words.waits ? null : 'status' }, words.waits ? spinner() : icon(words.icon, { small: true }), words.text) : null);
  }

  /** What the line under the name says: {text, tone, icon or `waits`}, and `count` when it counts the list shown; null for
   * nothing. The count is the server's: the page never counts by itself. */
  function line(ctx) {
    const T = AD.copy.toolbar;
    const heard = () => ({ text: t(T.lastHeard, { when: ago(ctx) }), tone: 'warn', icon: 'unlink' });
    if (!ctx.state) return ctx.connection === 'ok' ? { text: AD.copy.loading.reading, tone: 'muted', waits: true } : null;
    if (ctx.old && ctx.heard && (!ctx.gap || ctx.connection !== 'ok')) return heard();
    if (ctx.loading && !ctx.gap) return { text: AD.copy.loading.reading, tone: 'muted', waits: true };
    if (ctx.device) return linked(ctx) || (ctx.heard ? heard() : null);
    if (ctx.gap && ctx.behind && ctx.behind.ref === ctx.mac.ref) return apart(ctx);       // the Main Mac must update
    const special = AD.app.part('line', ctx);
    if (special) return special;
    const { count } = ctx.needs;
    if (count === null || (!count && !ctx.apps.length)) return null;       // nothing here yet to need anyone: first run
    if (!count) return { text: T.calm, tone: 'muted', icon: 'check', count };
    return { text: count === 1 ? T.one : t(T.many, { n: count }), tone: 'warn', icon: 'warning', count };
  }

  const ago = (ctx) => `${age(ctx.now / 1000 - ctx.heard)} ago`;

  // A Linked Mac seen from the Main Mac. Its count is the picker's, which doesn't vanish when that Mac is looked at; what
  // the things are is said on that Mac (DESIGN §0 point 27). Null for a Mac that can't be reached.
  function linked(ctx) {
    const T = AD.copy.toolbar;
    const { mac } = ctx;
    if (mac.state === 'update_needed') return apart(ctx);
    if (mac.state !== 'ok') return null;
    const n = AD.macs.asks(mac, ctx);
    return n ? { text: n === 1 ? T.connectedOne : t(T.connectedMany, { n }), tone: 'warn', icon: 'warning' } : { text: T.connected, tone: 'muted', icon: 'check' };
  }

  // A Mac this one can't talk to because of their versions: one state, one word. "Update needed", as the picker says it
  // by the Mac that must update (named when it is not the Mac looked at), then when that Mac was last heard from; never
  // the words or the icon of a Mac that can't be reached (DESIGN §0 point 27). Not a number: the menu doesn't count a Mac
  // this one can't talk to, and what needs doing stands in the list of the Mac that must update. While this Mac must
  // update and you look at the Main Mac, the line counts that list, the item about the update with its button.
  function apart(ctx) {
    const T = AD.copy.toolbar;
    const { mac, behind } = ctx;
    const when = ctx.heard ? ago(ctx) : null;
    const text = !behind || behind.ref === mac.ref ? (when ? t(T.updateHeard, { when }) : AD.copy.picker.old) : t(when ? T.updateOnHeard : T.updateOn, { mac: behind.name, when });
    return { text, tone: 'warn', icon: 'down' };
  }

  function tools(ctx) {
    const T = AD.copy.toolbar;
    const lost = ctx.connection !== 'ok';
    const update = (ctx.mine && ctx.mine.update) || {};
    // The page has the button itself: in place of the deck while two Macs can't talk, and under Needs you on the Mac that
    // must update. The update is offered once (DESIGN §0 point 25).
    const has = ctx.gap || ctx.needs.items.some((item) => (item.actions || []).some((action) => action.id === 'update'));
    const checked = Math.max(0, ...((ctx.state && ctx.state.accounts) || []).map((account) => account.last_good_at || 0));
    const seconds = ctx.now / 1000 - checked;
    const fresh = checked ? ` ${t(T.updated, { age: seconds < 60 ? 'just now' : `${age(seconds)} ago` })}.` : '';
    const checking = ctx.refreshing && !lost && !ctx.loading;       // while loading, the line under the name says it
    return el('div', 'toolbar__tools',
      update.available && !has
        ? button(t(T.update, { version: update.latest }), () => AD.app.run('update'), { kind: 'tint', disabled: lost }) : null,
      button('', () => AD.app.run('refresh'), {
        key: 'refresh', kind: 'icon', icon: 'refresh', busy: checking,
        label: checking ? T.checking : T.refresh, title: checking ? T.checking : `${T.refresh} (⌘R).${fresh}`,
      }),
      button('', () => AD.app.run('settings'), { key: 'settings', kind: 'icon', icon: 'gear', label: T.settings, title: `${T.settings} (⌘,)`, disabled: lost }),
      button('', (event) => more(event.currentTarget, ctx), { kind: 'icon', icon: 'ellipsis', label: T.more, title: T.more, haspopup: 'menu', attrs: { id: 'more' } }));
  }

  function more(anchor, ctx) {
    const M = AD.copy.more;
    const line = (name, text, hint = null) => {
      const off = AD.app.off(name);
      return { text, run: () => AD.app.run(name), disabled: !!off, hint: typeof off === 'string' ? off : hint };
    };
    const demo = ctx.mine && ctx.mine.mode === 'demo' && !AD.app.off('demo-clock');
    AD.menu.show(anchor, [
      line('activity', M.activity), line('explain', M.explain), line('diagnostics', M.diagnostics), '-',
      ctx.away ? { text: M.importPC, disabled: true, hint: t(AD.copy.picker.doThere, { mac: ctx.mac.name }) } : line('import', M.importPC),
      line('shortcuts', M.shortcuts, '⌘?'), demo ? line('demo-clock', 'Demo Clock…') : null, '-',
      line('quit', M.quit),
    ], { label: AD.copy.toolbar.more });
  }

  // ---- What the page says by itself --------------------------------------------------------------------

  const OWN = {
    app_down: ['alert', 'appDownTitle', 'appDownDetail'],
    app_quit: ['alert', 'appQuitTitle', 'appQuitDetail'],
    page_out: ['key', 'pageOutTitle', 'pageOutDetail'],
    read_only: ['lock', 'readOnlyTitle', 'readOnlyDetail'],
  };

  /** The icon and the words of an item of Needs you that the page adds itself (app_down, app_quit, page_out, read_only);
   * null for the server's kinds. */
  function own({ kind, key, level }) {
    const N = AD.copy.needs;
    return OWN[kind] ? { key, level, icon: OWN[kind][0], title: N[OWN[kind][1]], detail: N[OWN[kind][2]] } : null;
  }

  /** One line of Needs you: level (bad, warn, wait, info, good), icon or `waits` for a spinner, title, detail and up to
   * two buttons. */
  function need({ key, level, icon: sign, waits, title, detail, there, actions }) {
    return el('div', { key, class: ['need', `need--${level}`], role: level === 'bad' ? 'alert' : null },
      el('span', 'need__mark', waits ? spinner() : icon(sign)),
      el('div', 'need__text', el('h2', 'need__title', title), detail ? el('p', 'need__detail', detail) : null, there ? el('p', 'need__there', there) : null),
      el('div', 'need__actions', actions));
  }

  /** A view that can't be shown: one sentence in place of the page, and the button that helps. */
  function blocked({ icon: sign, title, detail, actions }) {
    return el('section', { class: 'welcome', 'aria-labelledby': 'blocked' },
      el('span', { class: 'welcome__icon', 'aria-hidden': 'true' }, icon(sign)),
      el('h2', { class: 'welcome__title', id: 'blocked' }, title),
      detail ? el('p', 'welcome__lead', detail) : null, actions);
  }

  // Placeholders, in the shapes of what will stand there. The line under the Mac's name says it in words.
  const soon = (onCard) => el('span', { class: 'soon', style: onCard ? { '--track': 'var(--on-hero-track)' } : null });

  function cardsSoon(ctx) {
    const W = AD.copy.windows;
    const limit = (name, main) => el('div', ['limit', main && 'limit--main'].filter(Boolean).join(' '), meter(0, { tone: 'unknown' }), el('div', 'limit__line', el('strong', null, name)));
    return el('div', { class: 'deck', 'aria-hidden': 'true' },
      el('section', 'hero',
        el('div', 'hero__top', el('span', 'hero__app', ctx.app ? [icon(AD.app.SIGNS[ctx.app]), AD.copy.app[ctx.app]] : soon(true))),
        el('div', 'hero__main', el('p', 'hero__name', soon(true)), el('div', 'hero__number', soon())),
        el('div', 'hero__limits', limit(W.five, true), limit(W.week))),
      ctx.apps.filter((app) => app !== ctx.app).map((app) => el('div', 'app',
        ring(0, { size: 44, width: 4, tone: 'unknown', icon: AD.app.SIGNS[app] }), el('span', 'app__who', el('span', 'app__name', AD.copy.app[app]), el('span', 'app__account', soon())))));
  }

  function rowsSoon() {
    const cell = () => el('div', 'cell', soon());
    const row = () => el('li', 'row', ring(0, { tone: 'unknown' }), el('div', 'row__who', soon()), cell(), cell());
    return el('section', { class: 'panel list', 'aria-hidden': 'true' },
      el('div', 'rows', el('div', 'list__head list__head--plain', el('div', 'list__about', soon())), el('ul', 'rows__list', row(), row(), row(), row())));
  }

  // ---- Drawing ---------------------------------------------------------------------------------------

  // A part whose drawing failed keeps the picture it had.
  function standing(place, ctx) {
    const drawn = AD.app.part(place, ctx);
    return drawn === undefined ? last[place] || [] : [drawn].flat(Infinity).filter(Boolean);
  }

  // A page without readings (none yet, first run) has nothing to keep when the app is lost: then that is all it says.
  function page(ctx) {
    const instead = ctx.state ? AD.app.part('page', ctx) || null : null;
    if (ctx.connection === 'ok' || (ctx.state && !instead)) return instead;
    const lost = own(ctx.needs.items[0]);
    return blocked(ctx.connection === 'offline' ? { ...lost, detail: AD.copy.problem.appDownDetail } : lost);
  }

  function draw(ctx) {
    document.title = ((ctx.mine && AD.app.part('title', ctx)) || AD.copy.app.name).replace(/\u00a0/g, ' ');      // a title never wraps
    const picker = ctx.linked ? AD.app.part('picker', ctx) : null;
    fill(document.getElementById('toolbar'), where(ctx), picker === undefined ? document.querySelector('.toolbar > .picker') : picker, tools(ctx));

    const content = document.getElementById('content');
    const instead = page(ctx);
    if (instead) {
      fill(content, instead);
      return;
    }
    const whose = ctx.mac.this ? 'this' : ctx.mac.ref;
    if (!stage || stage.dataset.key !== whose) {
      stage = el('div', { class: 'stage', key: whose });
      last = {};
    }
    fill(content, stage);
    const parts = ctx.state ? PLACES.map((place) => standing(place, ctx)) : [[], [cardsSoon(ctx)], [rowsSoon()]];
    const now = fill(stage, parts);
    PLACES.forEach((place, i) => { last[place] = now.splice(0, parts[i].length); });
  }

  // Until the modules that own these places register theirs.
  AD.app.view('needs', { name: 'the page’s own items', draw: (ctx) => {
    const items = ctx.needs.items.map(own).filter(Boolean);
    return items.length ? el('section', { class: 'panel needs', 'aria-label': AD.copy.needs.region }, items.map(need)) : null;
  } });
  AD.app.view('deck', { name: 'the placeholder cards', draw: (ctx) => (ctx.loading ? cardsSoon(ctx) : null) });
  AD.app.view('list', { name: 'the placeholder rows', draw: (ctx) => (ctx.loading ? rowsSoon() : null) });
  AD.app.view('title', { draw: (ctx) => t(AD.copy.app.windowTitle, { mac: ctx.me.name }) });

  document.addEventListener('DOMContentLoaded', () => {
    const content = document.getElementById('content');
    content.addEventListener('scroll', () => content.parentNode.classList.toggle('is-scrolled', content.scrollTop > 2), { passive: true });
  });

  AD.frame = { draw, own, need, blocked, line };
})();
