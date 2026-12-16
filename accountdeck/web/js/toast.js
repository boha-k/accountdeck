/* AccountDeck 2 — toasts: the result of what you just did, when nothing on the page shows it.
 * Bottom left, under the cards, where they cover nothing. Never for something the owner must act on: that is an item under
 * Needs you. With a sheet open the page behind it is out of reach, so the line goes into the sheet. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const SHOWN_MS = 6500;
  const MOST = 3;
  const ICON = { good: 'check', info: 'info', warn: 'warning', bad: 'alert' };

  /** Show `text`. tone: good, info, warn, or bad, which stays until it is dismissed; the others go after 6.5 s, but not
   * while the pointer or the focus is on them. */
  AD.toast = (text, tone = 'info') => {
    if (AD.sheet.say(text, tone)) return;
    const { el, icon, button, bookmark } = AD.dom;
    let timer = null;
    let back = () => null;
    const hold = () => window.clearTimeout(timer);
    const arm = () => {
      hold();
      if (tone !== 'bad') timer = window.setTimeout(leave, SHOWN_MS);
    };
    const leave = () => {
      hold();
      const focused = node.contains(document.activeElement);
      node.remove();
      if (focused && back()) back().focus({ preventScroll: true });
    };
    const node = el('div', {
      class: ['toast', `toast--${tone}`], role: tone === 'bad' ? 'alert' : 'status',
      on: {
        mouseenter: hold, mouseleave: arm, focusout: arm,
        focusin: (event) => { hold(); if (!node.contains(event.relatedTarget)) back = bookmark(event.relatedTarget); },
      },
    }, icon(ICON[tone]), el('p', null, text), button('', leave, { kind: 'icon', icon: 'x', label: AD.copy.toast.dismiss }));
    const region = document.getElementById('toasts');
    region.append(node);
    while (region.childElementCount > MOST) region.firstElementChild.remove();
    arm();
  };
})();
