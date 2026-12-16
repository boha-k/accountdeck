/* AccountDeck 2 — the frame: the toolbar, the places for the parts of the page, its footer, and what the page has to say by
 * itself: that it is still reading, that AccountDeck doesn't answer, that this window is read-only.
 * The page is one scrolling sheet: the overview on the left (above, in a narrow window), and on the right what needs you
 * and one table of accounts per app. The other modules fill the places (AD.app.view); until one does, a place is empty. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, icon, button, badge, spinner, fill } = AD.dom;
  const { t, age } = AD;

  const MAIN = ['needs', 'accounts'];          // the places of the right-hand column, in the order Tab and VoiceOver go

  let stage = null;                            // {key, page, layout, overview, main}: a new one for each Mac, so nothing carries over
  let last = {};                               // place → the nodes standing there

  // ---- The toolbar ----------------------------------------------------------------------------------

  /** What the page says about itself in a few words: {text, tone, icon or `waits`}, and `count` when it counts the list
   * shown; null for nothing. The count is the server's: the page never counts by itself. */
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
  // this one can't talk to, and what needs doing stands in the list of the Mac that must update.
  function apart(ctx) {
    const T = AD.copy.toolbar;
    const { mac, behind } = ctx;
    const when = ctx.heard ? ago(ctx) : null;
    const text = !behind || behind.ref === mac.ref ? (when ? t(T.updateHeard, { when }) : AD.copy.picker.old) : t(when ? T.updateOnHeard : T.updateOn, { mac: behind.name, when });
    return { text, tone: 'warn', icon: 'down' };
  }

  // How old the newest reading of the Mac you look at is: "Updated 5 min ago".
  function fresh(ctx) {
    const P = AD.copy.page;
    const checked = Math.max(0, ...((ctx.state && ctx.state.accounts) || []).map((account) => account.last_good_at || 0));
    if (!checked || ctx.old || ctx.device) return null;
    const seconds = ctx.now / 1000 - checked;
    return seconds < 60 ? P.updatedNow : t(P.updatedAgo, { age: age(seconds) });
  }

  // Under the app's name: how fresh the numbers are while all is calm; what the page has to say when it isn't, and then
  // how fresh they are after it.
  function subtitle(ctx) {
    const words = line(ctx);
    const read = fresh(ctx);
    const calm = !words || (!words.waits && words.tone === 'muted' && words.count === 0);
    if (calm && read) return el('p', 'app-subtitle', el('span', null, read));
    if (!words) return null;
    return el('p', { class: ['app-subtitle', `tone-${words.tone}`], role: words.waits ? null : 'status' },
      words.waits ? spinner() : icon(words.icon, { small: true }),
      el('span', null, words.text, read && words.count ? el('span', 'app-subtitle__more', ` · ${read}`) : null));
  }

  function title(ctx) {
    return el('div', 'app-title', el('img', { class: 'app-icon', src: '/icon.svg', alt: '' }),
      el('div', 'app-title__text', el('h1', 'app-name', AD.copy.app.name), subtitle(ctx)));
  }

  function tools(ctx) {
    const T = AD.copy.toolbar;
    const lost = ctx.connection !== 'ok';
    const update = (ctx.mine && ctx.mine.update) || {};
    // The page has the button itself: in place of the accounts while two Macs can't talk, and under what needs you on the
    // Mac that must update. The update is offered once (DESIGN §0 point 25).
    const has = ctx.gap || ctx.needs.items.some((item) => (item.actions || []).some((action) => action.id === 'update'));
    const read = fresh(ctx);
    const checking = ctx.refreshing && !lost && !ctx.loading;       // while loading, the line under the name says it
    return el('div', 'toolbar__tools',
      update.available && !has
        ? button(t(T.update, { version: update.latest }), () => AD.app.run('update'), { kind: 'tint', disabled: lost }) : null,
      el('div', { class: 'glass-group', role: 'group', 'aria-label': AD.copy.page.tools },
        button('', () => AD.app.run('refresh'), {
          key: 'refresh', kind: 'icon', icon: 'refresh', busy: checking,
          label: checking ? T.checking : T.refresh, title: checking ? T.checking : `${T.refresh} (⌘R).${read ? ` ${read}.` : ''}`,
        }),
        button('', () => AD.app.run('settings'), { key: 'settings', kind: 'icon', icon: 'gear', label: T.settings, title: `${T.settings} (⌘,)`, disabled: lost }),
        button('', (event) => more(event.currentTarget, ctx), { kind: 'icon', icon: 'ellipsis', label: T.more, title: T.more, haspopup: 'menu', attrs: { id: 'more' } })));
  }

  function more(anchor, ctx) {
    const M = AD.copy.more;
    const entry = (name, text, hint = null) => {
      const off = AD.app.off(name);
      return { text, run: () => AD.app.run(name), disabled: !!off, hint: typeof off === 'string' ? off : hint };
    };
    const demo = ctx.mine && ctx.mine.mode === 'demo' && !AD.app.off('demo-clock');
    AD.menu.show(anchor, [
      entry('activity', M.activity), entry('explain', M.explain), entry('diagnostics', M.diagnostics), '-',
      ctx.away ? { text: M.importPC, disabled: true, hint: t(AD.copy.picker.doThere, { mac: ctx.mac.name }) } : entry('import', M.importPC),
      entry('shortcuts', M.shortcuts, '⌘?'), demo ? entry('demo-clock', AD.copy.page.demoClock) : null, '-',
      entry('quit', M.quit),
    ], { label: AD.copy.toolbar.more });
  }

  // ---- What the page says by itself --------------------------------------------------------------------

  const OWN = {
    app_down: ['alert', 'appDownTitle', 'appDownDetail'],
    app_quit: ['alert', 'appQuitTitle', 'appQuitDetail'],
    page_out: ['key', 'pageOutTitle', 'pageOutDetail'],
    read_only: ['lock', 'readOnlyTitle', 'readOnlyDetail'],
  };

  /** The icon and the words of an item of what needs you that the page adds itself (app_down, app_quit, page_out,
   * read_only); null for the server's kinds. */
  function own({ kind, key, level }) {
    const N = AD.copy.needs;
    return OWN[kind] ? { key, level, icon: OWN[kind][0], title: N[OWN[kind][1]], detail: N[OWN[kind][2]] } : null;
  }

  /** One thing that needs you, as a banner: level (bad, warn, wait, info, good), icon or `waits` for a spinner, title,
   * detail, `there` (where its button works) and its buttons. One with a title alone is a single line. */
  function need({ key, level, icon: sign, waits, title, detail, there, actions }) {
    return el('div', { key, class: ['banner', !detail && !there && 'banner--compact'], dataset: { level }, role: level === 'bad' ? 'alert' : null },
      el('span', 'banner__icon', waits ? spinner() : icon(sign)),
      el('div', 'banner__text', el('h2', 'banner__title', title), detail ? el('p', 'banner__message', detail) : null, there ? el('p', 'banner__there', there) : null),
      el('div', 'banner__actions', actions));
  }

  /** A view that can't be shown: one sentence in place of the page, and the button that helps. */
  function blocked({ icon: sign, title: words, detail, actions }) {
    return el('section', { class: 'welcome', 'aria-labelledby': 'blocked' },
      el('span', { class: 'welcome__icon', 'aria-hidden': 'true' }, icon(sign)),
      el('h2', { class: 'welcome__title', id: 'blocked' }, words),
      detail ? el('p', 'welcome__lead', detail) : null, actions);
  }

  // A demo, and safe mode: one slim strip over the page, not a thing that needs you.
  const STRIP = { demo: 'demo', safe_mode: 'safe' };

  /** Whether an item of the list stands in the strip over the page (and so not among the banners). */
  const inStrip = (item) => item.kind in STRIP;

  function strip(ctx) {
    const P = AD.copy.page;
    const items = ctx.needs.items.filter(inStrip);
    if (!items.length) return null;
    const said = AD.needs.words(items[0], ctx) || {};
    const clock = ctx.mine && ctx.mine.mode === 'demo' && !AD.app.off('demo-clock');
    return el('div', { class: 'dev-strip', key: 'strip' },
      el('div', 'dev-strip__text', items.map((item) => badge('', P[STRIP[item.kind]])), el('span', null, said.detail || said.title)),
      clock ? button(P.demoClock, () => AD.app.run('demo-clock')) : null);
  }

  function footer(ctx) {
    const [P, M] = [AD.copy.page, AD.copy.more];
    const { version, build } = ctx.mine || {};
    const built = build && build.commit ? t(build.dirty ? P.buildChanged : P.build, { commit: build.commit, date: AD.date(build.installed_at) }) : null;
    const link = (text, name) => button(text, () => AD.app.run(name), { kind: 'plain', disabled: !!AD.app.off(name), key: name });
    return el('footer', { class: 'footer', key: 'footer' },
      el('span', 'num selectable', [version ? t(P.version, { version }) : AD.copy.app.name, built].filter(Boolean).join(' · ')),
      el('span', null, el('kbd', null, '⌘?'), ' ', P.shortcuts),
      link(M.activity, 'activity'), link(M.diagnostics, 'diagnostics'), link(M.quit, 'quit'));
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
    document.title = ((ctx.mine && AD.app.part('title', ctx)) || AD.copy.app.name).replace(/ /g, ' ');      // a title never wraps
    const bar = document.getElementById('toolbar-inner');
    const picker = ctx.linked ? AD.app.part('picker', ctx) : null;
    fill(bar, title(ctx), picker === undefined ? bar.querySelector(':scope > .picker') : picker, tools(ctx));

    const content = document.getElementById('content');
    const instead = page(ctx);
    if (instead) {
      fill(content, el('div', { class: 'page page--alone', key: 'alone' }, instead));
      return;
    }
    if (!ctx.state) {                                    // nothing to draw from yet
      fill(content, el('div', { class: 'page', key: 'reading' }, el('p', { class: 'loading-line', role: 'status' }, spinner(), AD.copy.loading.reading)));
      return;
    }
    const whose = ctx.mac.this ? 'this' : ctx.mac.ref;
    if (!stage || stage.key !== whose) {
      const overview = el('aside', { class: 'overview', 'aria-label': AD.copy.overview.region });
      const main = el('div', 'stack main');
      const layout = el('div', 'layout', overview, main);
      stage = { key: whose, overview, main, layout, page: el('div', { class: 'page', key: whose }) };
      last = {};
    }
    fill(content, stage.page);
    fill(stage.page, strip(ctx), stage.layout, footer(ctx));
    last.overview = fill(stage.overview, standing('overview', ctx));
    stage.layout.classList.toggle('is-single', !last.overview.length);
    const parts = MAIN.map((place) => standing(place, ctx));
    const now = fill(stage.main, parts);
    MAIN.forEach((place, i) => { last[place] = now.splice(0, parts[i].length); });
  }

  // Until the modules that own these places register theirs.
  AD.app.view('needs', { name: 'the page’s own items', draw: (ctx) => {
    const items = ctx.needs.items.map(own).filter(Boolean);
    return items.length ? el('section', { class: 'stack banners', 'aria-label': AD.copy.needs.region }, items.map(need)) : null;
  } });
  AD.app.view('title', { draw: (ctx) => t(AD.copy.app.windowTitle, { mac: ctx.me.name }) });

  document.addEventListener('DOMContentLoaded', () => {
    const content = document.getElementById('content');
    content.addEventListener('scroll', () => content.parentNode.classList.toggle('is-scrolled', content.scrollTop > 2), { passive: true });
  });

  AD.frame = { draw, own, need, blocked, line, inStrip };
})();
