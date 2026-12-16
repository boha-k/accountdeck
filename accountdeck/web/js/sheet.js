/* AccountDeck 2 — sheets: one question or one task at a time, over the page (a modal <dialog>).
 * The default button is the safe one wherever an action can cost a sign-in or interrupt a session; where Cancel is all
 * there is, nothing is the default, so Return never cancels by accident. What goes wrong in a sheet is said in that sheet,
 * above its buttons. Closing it gives the focus back to the button that opened it. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const ARM_MS = 700;                          // a double click must not reach a button that costs something
  const CONTROLS = 'button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), a[href], summary, [tabindex="0"]';
  const SIGN = { good: ['check', 'good'], info: ['info', 'muted'], warn: ['warning', 'warn'], bad: ['alert', 'bad'] };

  let open = null;                             // the sheet on screen: {node, parts, draw, spec, about, back, said, armed}
  // Whether the last thing the owner did was with the pointer: a sheet opened so shows no focus ring until a key is pressed,
  // as macOS shows none after a click (review P1). WebKit counts the focus a sheet moves as :focus-visible.
  let pointer = false;
  document.addEventListener('pointerdown', () => { pointer = true; }, true);
  document.addEventListener('keydown', () => { pointer = false; }, true);

  /** Open a sheet, in place of the one that is open. `what` is a spec, or a function (ctx) → spec that is asked again at
   * every drawing (null closes the sheet). The spec:
   *   view      its name, as AD.sheet.view gives it
   *   title, step ("1 of 3"), size ('wide' 640, 'alert' 430; else 540), body (nodes)
   *   actions   [{text, kind, run, left, default, disabled, arm}]: the right-hand buttons, `left` for the other side.
   *             Without `run` a button closes the sheet. With it, the sheet closes when `run` (or its promise) is done,
   *             unless it answered false or opened another sheet; a refusal stays in the sheet. `default` is the one
   *             Return presses. `arm` keeps a button off for its first 700 ms.
   *   waits     Cancel is all there is: the focus starts on the title
   *   onClose   called when it is closed, not when another sheet takes its place
   *   here      it is about the Mac you sit at, and stays when the Mac you look at goes away
   *   bare      all of the sheet's content in place of title, body and actions (Settings), with className and label.
   *             It calls `said()` (the function's second argument) where a refusal may stand.
   * The focus starts on the element with data-focus, else the default button, else the first control, else the title; and
   * again when the sheet goes on to another title or step, unless it was on a choice (a radio): then it stays on the one
   * now chosen. */
  function show(what) {
    const draw = typeof what === 'function' ? what : () => what;
    const { el } = AD.dom;
    AD.menu.close();
    const back = open ? open.back : AD.dom.bookmark();
    if (open) open.node.remove();
    const parts = { head: el('div', 'sheet__head'), body: el('div', 'sheet__body'), actions: el('div', 'sheet__actions') };
    const node = el('dialog', {
      on: {
        keydown: onKey,
        pointerdown: () => { node.dataset.pointer = ''; },          // the ring follows the keyboard, not the mouse (F6)
        click: (event) => keepChoice(event.target),                   // a radio clicked, or its label
        cancel: (event) => { if (event.target === node) { event.preventDefault(); close(); } },      // a file chooser's Cancel comes by here too
        close: () => { if (open && open.node === node) close(); },
      },
    });
    open = { node, parts, draw, spec: null, about: subject(), back, said: null, armed: new Map() };
    if (pointer) node.dataset.pointer = '';
    try {
      redraw();
    } catch (error) {
      open = null;
      throw error;
    }
    if (!open || open.node !== node) return;
    document.body.append(node);
    node.showModal();
    focusFirst();
  }

  function subject() {
    const { context } = AD.app;
    return context && !context.mac.this ? context.mac.ref : null;
  }

  /** Draw the open sheet again: after every drawing of the page, and whenever what it shows has changed otherwise. */
  function redraw() {
    if (!open) return;
    const { node, parts } = open;
    const spec = open.draw(AD.app.context, said);
    if (!spec || (!spec.here && open.about !== subject())) {
      close();
      return;
    }
    const next = !!open.spec && (spec.title !== open.spec.title || spec.step !== open.spec.step);
    open.spec = spec;
    const { el, fill } = AD.dom;
    const focused = node.contains(document.activeElement);
    const choice = focused && document.activeElement.type === 'radio' ? document.activeElement.name : null;
    node.className = ['sheet', spec.size && `sheet--${spec.size}`, spec.className].filter(Boolean).join(' ');
    if (spec.bare) {
      node.setAttribute('aria-label', spec.label);
      fill(node, spec.bare);
    } else {
      node.setAttribute('aria-labelledby', 'sheet-title');
      fill(parts.head, el('h2', { class: 'sheet__title', id: 'sheet-title', tabindex: '-1' }, spec.title), spec.step ? el('span', 'sheet__step num', spec.step) : null);
      fill(parts.body, spec.body, said());
      const actions = spec.actions || [];
      fill(parts.actions, actions.filter((action) => action.left).map(make), el('span', 'spacer'), actions.filter((action) => !action.left).map(make));
      fill(node, parts.head, parts.body, actions.length ? parts.actions : null);
    }
    const chosen = choice && chosenOf(choice);
    if (chosen) {
      if (document.activeElement !== chosen) chosen.focus({ preventScroll: true });
    } else if (focused && (next || !node.contains(document.activeElement))) focusFirst();
  }

  /** The radio of the group `name` that is chosen now, if it can take the focus. */
  function chosenOf(name) {
    return open && open.node.querySelector(`input[type="radio"][name="${CSS.escape(name)}"]:checked:not(:disabled)`);
  }

  /** A radio clicked takes the focus, so the arrow keys go on from it: WebKit gives none to a radio that is clicked
   * (follow-up 7). Its ring waits for a key, as after any click in a sheet. */
  function keepChoice(target) {
    const chosen = target && target.type === 'radio' ? chosenOf(target.name) : null;
    if (chosen && document.activeElement !== chosen) chosen.focus({ preventScroll: true });
  }

  function make(action) {
    const sheet = open;
    // Its words are its key: a button never turns into another one under the pointer or the focus.
    return AD.dom.button(action.text, () => press(sheet, action), {
      key: action.text, kind: action.kind, large: true, disabled: action.disabled || (action.arm && !armed(sheet, action.text)),
      attrs: { 'data-default': action.default ? '' : null, 'data-close': action.run ? null : '' },
    });
  }

  // Counted from when the button first stood there: new words on it are a new question.
  function armed(sheet, text) {
    if (!sheet.armed.has(text)) {
      sheet.armed.set(text, false);
      window.setTimeout(() => {
        sheet.armed.set(text, true);
        if (open === sheet) redraw();
      }, ARM_MS);
    }
    return sheet.armed.get(text);
  }

  function press(sheet, action) {
    say(null);
    const done = (result) => { if (result !== false && open === sheet) close(); };
    const result = action.run ? action.run() : null;
    return result && typeof result.then === 'function' ? result.then(done) : done(result);
  }

  /** Say something in the open sheet: good, info, warn or bad; null takes it away again, as every new try does. Answers
   * false when no sheet is open (or not `dialog`). */
  function say(text, tone = 'info', dialog = null) {
    if (!open || (dialog && open.node !== dialog)) return false;
    if (!text && !open.said) return true;
    open.said = text ? { text, tone } : null;
    redraw();
    const line = open && open.node.querySelector('[data-key="said"]');
    if (line) line.scrollIntoView({ block: 'nearest' });            // the body of a long sheet scrolls
    return true;
  }

  function said() {
    if (!open.said) return null;
    const { el, icon } = AD.dom;
    const { text, tone } = open.said;
    const [sign, color] = SIGN[tone];
    return tone === 'warn' || tone === 'bad'
      ? el('div', { key: 'said', class: ['callout', tone === 'bad' && 'callout--bad'], role: 'alert' }, icon(sign), el('div', null, text))
      : el('p', { key: 'said', class: ['status', `tone-${color}`], role: 'status' }, icon(sign, { small: true }), text);
  }

  /** Close the open sheet. */
  function close() {
    if (!open) return;
    const { node, spec, back } = open;
    open = null;
    if (node.open) node.close();
    node.remove();
    if (back()) back().focus({ preventScroll: true });
    if (spec && spec.onClose) spec.onClose();
  }

  function focusFirst() {
    const { node, spec } = open;
    const field = node.querySelector('[data-focus]');
    // A default that is off hands the focus to what is left to fill in the body, else to the button that closes the sheet:
    // never to another action (review P4).
    const off = !!node.querySelector('[data-default]:disabled');
    const body = spec.waits ? null : node.querySelector(`.sheet__body :is(${CONTROLS})`);
    const target = field || node.querySelector('[data-default]:not(:disabled)') || body
      || (off ? node.querySelector('[data-close]:not(:disabled)') : spec.waits ? null : node.querySelector(CONTROLS)) || node.querySelector('.sheet__title') || node;
    target.focus();
    if (field && field.select) field.select();
  }

  function onKey(event) {
    delete open.node.dataset.pointer;
    if (event.key === '.' && event.metaKey) {
      event.preventDefault();
      close();
    } else if (event.key === 'Enter') {
      if (event.repeat) event.preventDefault();                     // the Return that opened it, still held down
      else if (!event.defaultPrevented && !event.isComposing && !event.target.closest('button, a, summary, textarea')) {
        const button = open.node.querySelector('[data-default]:not(:disabled)');
        if (!button) return;
        event.preventDefault();
        button.click();
      }
    } else if (event.key === 'Tab') {
      // Round and round inside the sheet: past the last control there is only the browser's own window.
      const all = Array.from(open.node.querySelectorAll(CONTROLS)).filter((item) => item.tabIndex >= 0 && item.offsetParent);
      const [edge, other] = event.shiftKey ? [all[0], all[all.length - 1]] : [all[all.length - 1], all[0]];
      if (!all.length || (document.activeElement !== edge && all.includes(document.activeElement))) return;
      if (!event.shiftKey && !all.includes(document.activeElement)) return;
      event.preventDefault();
      other.focus();
    }
  }

  AD.sheet = { open: show, close, redraw, say, get view() { return open && open.spec ? open.spec.view || 'sheet' : null; } };
})();
