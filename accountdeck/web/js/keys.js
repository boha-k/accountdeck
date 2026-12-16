/* AccountDeck 2 — the keyboard: ⌘ combinations, and ↑ ↓ between the accounts. No single keys: they would also fire while
 * someone dictates or VoiceOver types.
 * ⌘1–4 the apps' tables · ⌥⌘1–9 the Macs · ⌘F filter · ⌘N add an account · ⌘R refresh · ⌘, settings · ⌘? the shortcuts ·
 * ⌘Return the button of the row the focus is in. Return and Esc belong to the sheet (sheet.js) and the menu (menu.js), ← →
 * to the picker. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const keys = new Map();                      // '⌥⌘1' → run(event)

  // Digits by their place on the keyboard: with ⌥, and on some layouts without ⇧, their character is another one. With ⌘
  // held, ⇧/ may still be called "/".
  function nameOf(event) {
    const digit = /^Digit(\d)$/.exec(event.code);
    const key = digit ? digit[1] : event.key === 'Enter' ? 'Return' : event.shiftKey && event.code === 'Slash' ? '?'
      : event.key.length === 1 ? event.key.toUpperCase() : event.key;
    const shift = event.shiftKey && /^[A-Z0-9]$/.test(key);
    return `${event.ctrlKey ? '⌃' : ''}${event.altKey ? '⌥' : ''}${shift ? '⇧' : ''}${event.metaKey ? '⌘' : ''}${key}`;
  }

  /** Add a shortcut, written the Mac way ('⌘E', '⌥⌘1', '⇧⌘D', '⌘Return'). `run(event)` answers false to leave the key to the
   * browser, or a promise, whose refusal is then said like a button's. While a sheet is open none runs, but the browser
   * doesn't get them either: ⌘R would load the page again. */
  function add(name, run) {
    keys.set(name, run);
  }

  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented || event.isComposing) return;
    const run = keys.get(nameOf(event));
    if (!run) return;
    const result = AD.sheet.view ? event.metaKey : run(event);
    if (result === false) return;
    event.preventDefault();
    if (result && typeof result.then === 'function') AD.dom.busy(null, result);
  });

  ['ArrowUp', 'ArrowDown'].forEach((key, down) => add(key, (event) => {
    if (!event.target.matches('.row__name')) return false;
    const names = Array.from(document.querySelectorAll('.row__name'));
    const next = names[names.indexOf(event.target) + (down ? 1 : -1)];
    if (next) next.focus();
    return !!next;
  }));

  add('⌘Return', (event) => {
    const row = event.target.closest('.row');
    const act = row && row.querySelector('.row__actions .btn:not(.btn--icon):not(:disabled)');
    if (act) act.click();
    return !!act;
  });

  add('⌘F', () => {
    const filter = document.querySelector('.field--search');
    if (filter) filter.focus();
    return !!filter;
  });

  add('⌘R', () => AD.app.run('refresh') || null);
  add('⌘,', () => AD.app.run('settings'));
  add('⌘N', () => AD.app.run('add'));
  add('⌘?', () => AD.app.run('shortcuts'));
  for (let n = 1; n <= 9; n += 1) {
    if (n <= 4) add(`⌘${n}`, () => AD.app.pick(AD.app.APPS[n - 1]));
    add(`⌥⌘${n}`, () => {
      const mac = AD.app.context && AD.app.context.macs[n - 1];
      return !!mac && AD.app.look(mac.ref);
    });
  }

  AD.keys = { add };
})();
