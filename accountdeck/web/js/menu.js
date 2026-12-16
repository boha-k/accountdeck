/* AccountDeck 2 — the menus the page opens, one at a time, from the button they belong to.
 * The menu stands outside the part its button is in, so a new state never closes it. ↑ ↓ Home End move, a letter jumps to
 * the next item it starts, Return or Space chooses, Esc, Tab or a click elsewhere closes; the focus goes back to the button,
 * so a sheet an item opens gives it back there too. Scrolling its button away closes it as well. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const GAP = 6;                               // between the button and its menu
  const EDGE = 8;                              // between the menu and the window's edge
  let open = null;                             // {node, anchor(), lit, top} of the open menu; lit: one of its lines is

  function items() {
    return Array.from(open.node.querySelectorAll('.menu__item:not(:disabled)'));
  }

  function line(entry) {
    const { el, icon } = AD.dom;
    if (entry === '-') return el('div', { class: 'menu__sep', role: 'separator' });
    const choice = entry.checked !== undefined;
    return el('button', {
      type: 'button', class: ['menu__item', entry.destructive && 'menu__item--destructive'], tabindex: '-1',
      role: choice ? (entry.radio ? 'menuitemradio' : 'menuitemcheckbox') : 'menuitem', 'aria-checked': choice ? String(!!entry.checked) : null,
      'aria-label': entry.say, disabled: !!entry.disabled,
      // One lit line: it follows the pointer, and the arrow keys go on from there.
      on: { click: () => choose(entry), mouseenter: (event) => light(event.currentTarget) },
    },
    el('span', 'menu__check', entry.checked ? icon('check', { small: true }) : null),
    entry.icon ? icon(entry.icon) : null,
    el('span', 'menu__label', entry.text, entry.word ? el('span', 'menu__word', entry.word) : null),
    entry.count ? el('span', { class: 'count', 'aria-hidden': 'true' }, entry.count) : null,
    entry.hint ? el('span', 'menu__hint', entry.hint) : null);
  }

  function light(item) {
    open.lit = true;
    item.focus({ preventScroll: true });
  }

  function choose(entry) {
    const anchor = open.anchor();
    close();
    const result = entry.run && entry.run();
    if (result && typeof result.then === 'function') AD.dom.busy(anchor, result);
  }

  function place(anchor, node) {
    const at = anchor.getBoundingClientRect();
    const left = Math.max(EDGE, Math.min(at.right - node.offsetWidth, window.innerWidth - node.offsetWidth - EDGE));
    const below = at.bottom + GAP;
    const fits = below + node.offsetHeight <= window.innerHeight - EDGE;
    node.style.setProperty('left', `${left}px`);
    node.style.setProperty('top', `${fits ? below : Math.max(EDGE, at.top - node.offsetHeight - GAP)}px`);
  }

  /** Open a menu from `anchor` (a button with haspopup: 'menu'); a second click on it closes the menu again. Entries: '-'
   * for a line, or {text, run, disabled, destructive, checked, radio, icon, word, hint, count, say}; empty ones are left
   * out. `checked` makes it a choice (with `radio`: one of several), `word` stands in grey after the text, `hint` at the
   * right edge, `say` replaces what VoiceOver reads. `label` names the menu; `className` is added to its own. */
  function show(anchor, entries, { label, className } = {}) {
    const again = open && open.anchor() === anchor;
    close();
    if (again) return;
    const node = AD.dom.el('div', { class: ['menu', className], role: 'menu', 'aria-label': label || anchor.getAttribute('aria-label') || anchor.textContent, on: { keydown: onKey } },
      entries.filter(Boolean).map(line));
    (anchor.closest('dialog') || document.body).append(node);      // a modal sheet makes everything outside it inert
    place(anchor, node);
    anchor.setAttribute('aria-expanded', 'true');
    open = { node, anchor: AD.dom.bookmark(anchor), lit: anchor.matches(':focus-visible'), top: anchor.getBoundingClientRect().top };
    if (items()[0]) items()[0].focus({ preventScroll: true });
  }

  /** Close the open menu. The focus goes back to its button, unless `focus` is false (a click elsewhere keeps it there). */
  function close({ focus = true } = {}) {
    if (!open) return;
    const { node, anchor } = open;
    const back = anchor();
    open = null;
    if (back) {
      back.setAttribute('aria-expanded', 'false');
      if (focus) back.focus({ preventScroll: true });
    }
    node.remove();
  }

  function onKey(event) {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const all = items();
    const at = open.lit ? all.indexOf(document.activeElement) : -1;
    const key = event.key;
    let next = null;
    if (key === 'ArrowDown') next = all[(at + 1) % all.length];
    else if (key === 'ArrowUp') next = all[at < 0 ? all.length - 1 : (at - 1 + all.length) % all.length];
    else if (key === 'Home') next = all[0];
    else if (key === 'End') next = all[all.length - 1];
    else if (key.length === 1 && key !== ' ') {
      const letter = key.toLowerCase();
      next = [...all.slice(at + 1), ...all.slice(0, at + 1)].find((item) => item.querySelector('.menu__label').textContent.toLowerCase().startsWith(letter));
    } else if (key === 'Escape' || key === 'Tab') close();
    else return;                                                    // Return and Space press the item
    event.preventDefault();
    event.stopPropagation();                                        // Esc closes the menu, not the sheet it is in
    if (next) light(next);
  }

  document.addEventListener('mousedown', (event) => {
    if (!open || open.node.contains(event.target)) return;
    const anchor = open.anchor();
    if (!anchor || !anchor.contains(event.target)) close({ focus: false });
  }, true);
  document.addEventListener('scroll', () => {
    const anchor = open && open.anchor();
    if (anchor && Math.abs(anchor.getBoundingClientRect().top - open.top) > 2) close({ focus: false });
  }, { capture: true, passive: true });
  window.addEventListener('resize', () => close());

  AD.menu = {
    show, close,
    /** After each drawing: a menu whose button is gone has nothing left to act on. */
    settle: () => { if (open && !open.anchor()) close(); },
  };
})();
