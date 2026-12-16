/* AccountDeck 2 — appearance: Auto, Light or Dark.
 * Loaded first in <head>, before the stylesheets and without defer, so the right colours are there at the first paint.
 * <html data-theme> is always "light" or "dark"; Auto ("system") follows the Mac and keeps listening. The choice lives
 * in this browser only, localStorage["ad2.theme"]. Any element with [data-theme-value="system|light|dark"] is a radio of
 * the control: clicks and arrow keys on it are handled here, so a control drawn later needs no wiring. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const KEY = 'ad2.theme';
  const MODES = ['system', 'light', 'dark'];
  const dark = window.matchMedia('(prefers-color-scheme: dark)');
  let mode = stored();

  function stored() {
    try {
      const value = window.localStorage.getItem(KEY);
      return MODES.includes(value) ? value : 'system';
    } catch (err) {
      return 'system';
    }
  }

  function apply() {
    const shown = mode === 'system' ? (dark.matches ? 'dark' : 'light') : mode;
    document.documentElement.setAttribute('data-theme', shown);
    for (const radio of document.querySelectorAll('[data-theme-value]')) {
      const on = radio.getAttribute('data-theme-value') === mode;
      radio.setAttribute('aria-checked', String(on));
      radio.tabIndex = on ? 0 : -1;
    }
  }

  function change(next) {
    if (next === mode) return;
    mode = next;
    apply();
    document.dispatchEvent(new CustomEvent('ad:theme', { detail: { mode } }));
  }

  /** Choose 'system', 'light' or 'dark', and keep the choice for the next time. */
  function set(next) {
    if (!MODES.includes(next)) return;
    try {
      window.localStorage.setItem(KEY, next);
    } catch (err) {
      // Storage can be blocked; the choice then lasts for this page only.
    }
    change(next);
  }

  function radioOf(event) {
    return event.target.closest ? event.target.closest('[data-theme-value]') : null;
  }

  document.addEventListener('click', (event) => {
    const radio = radioOf(event);
    if (radio) set(radio.getAttribute('data-theme-value'));
  });

  document.addEventListener('keydown', (event) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
    const radio = step ? radioOf(event) : null;
    if (!radio) return;
    const radios = Array.from((radio.closest('[role="radiogroup"]') || radio.parentElement).querySelectorAll('[data-theme-value]'));
    const next = radios[(radios.indexOf(radio) + step + radios.length) % radios.length];
    event.preventDefault();
    set(next.getAttribute('data-theme-value'));
    next.focus();
  });

  dark.addEventListener('change', apply);
  window.addEventListener('storage', (event) => { if (event.key === KEY) change(stored()); });      // chosen in another tab
  apply();

  AD.theme = {
    get: () => mode,
    set,
    reducedMotion: () => window.matchMedia('(prefers-reduced-motion: reduce)').matches,
  };
})();
