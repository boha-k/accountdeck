/* AccountDeck 2 — building the page and keeping it current.
 * The parts: el, icon, button, meter, avatar, badge, mark. Everything is text nodes and the CSSOM: account names are not
 * to be trusted as markup, and the content-security policy refuses inline styles.
 * Keeping it current: a module draws its whole part again from the state, as if for the first time; `fill` and `patch`
 * then change only what differs on the page. What is on screen stays the same nodes, so the focus, the scroll position,
 * text being typed or selected, an opened <details> and an open menu all survive. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const SVG = 'http://www.w3.org/2000/svg';            // a name, never fetched
  const SPINNER_AFTER_MS = 300;                        // a quick answer shows no spinner

  // ---- Elements ---------------------------------------------------------------------------------

  const PROPERTIES = new Set(['value', 'checked', 'disabled', 'hidden', 'selected']);

  function append(node, child) {
    if (child === null || child === undefined || child === false || child === true) return;
    if (Array.isArray(child)) child.forEach((item) => append(node, item));
    else node.appendChild(child.nodeType ? child : document.createTextNode(String(child)));
  }

  /** el('p', {class: ['note', late && 'tone-warn'], on: {click}}, 'text', node, [more]): an element.
   * Props: class (string or list), text, dataset, style (custom properties), on (listeners), key (which one of its kind
   * this is, see `fill`), value, checked, disabled, hidden, selected; anything else is an attribute. A string in place of
   * the props is the class. Empty values (null, undefined, false) are left out, as props and as children. */
  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(typeof props === 'string' ? { class: props } : props || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (name === 'class') node.className = Array.isArray(value) ? value.filter(Boolean).join(' ') : value;
      else if (name === 'text') node.textContent = value;
      else if (name === 'key') node.setAttribute('data-key', value);
      else if (name === 'dataset') for (const [key, item] of Object.entries(value)) { if (item !== null && item !== undefined) node.dataset[key] = item; }
      else if (name === 'style') for (const [key, item] of Object.entries(value)) node.style.setProperty(key, item);
      else if (name === 'on') for (const [type, handler] of Object.entries(value)) { if (handler) listen(node, type, handler); }
      else if (PROPERTIES.has(name)) node[name] = value;
      else node.setAttribute(name, value === true ? '' : value);
    }
    append(node, children);
    return node;
  }

  // SF Symbols-like glyphs on a 16 px grid, drawn with a 1.5 px stroke. C is a circle (x y radius), D a dot (x y).
  const PATHS = {
    check: ['M3.5 8.5l3 3 6-7'],
    'check-circle': ['C8 8 6.25', 'M5.4 8.2l1.8 1.8 3.4-3.8'],
    warning: ['M8 2.3l6.1 10.9H1.9z', 'M8 6.4v3', 'D8 11.3'],
    alert: ['C8 8 6.25', 'M8 4.9v3.6', 'D8 10.9'],
    info: ['C8 8 6.25', 'M8 7.4v3.7', 'D8 5.2'],
    clock: ['C8 8 6.25', 'M8 4.8V8l2.2 1.5'],
    refresh: ['M13 8a5 5 0 1 1-1.46-3.54', 'M13.1 2.7v2.9h-2.9'],
    gear: ['M6.9 1.9h2.2l.35 1.6 1.2.7 1.55-.5 1.1 1.9-1.2 1.1v1.4l1.2 1.1-1.1 1.9-1.55-.5-1.2.7-.35 1.6H6.9l-.35-1.6-1.2-.7-1.55.5-1.1-1.9 1.2-1.1V7.3L2.7 6.2l1.1-1.9 1.55.5 1.2-.7z', 'C8 8 2'],
    plus: ['M8 3.2v9.6', 'M3.2 8h9.6'],
    ellipsis: ['D3.5 8', 'D8 8', 'D12.5 8'],
    chevron: ['M6 4l4 4-4 4'],
    'chevron-down': ['M4.5 6.2L8 9.7l3.5-3.5'],
    'chevron-up': ['M4.5 9.8L8 6.3l3.5 3.5'],
    updown: ['M5.2 6.2L8 3.4l2.8 2.8', 'M5.2 9.8L8 12.6l2.8-2.8'],
    x: ['M4.5 4.5l7 7', 'M11.5 4.5l-7 7'],
    terminal: ['M2 3.5h12v9H2z', 'M4.6 6.3l1.9 1.7-1.9 1.7', 'M8 10h3.4'],
    window: ['M2 3.5h12v9H2z', 'M2 6h12'],
    braces: ['M6 3c-1.6 0-1.6 1.1-1.6 2.2S4.4 7.4 3 8c1.4.6 1.4 1.7 1.4 2.8S4.4 13 6 13', 'M10 3c1.6 0 1.6 1.1 1.6 2.2s0 2.2 1.4 2.8c-1.4.6-1.4 1.7-1.4 2.8S11.6 13 10 13'],
    float: ['C8 5.9 3.4', 'M4.7 13.2h6.6'],
    laptop: ['M3.3 4h9.4v6.3H3.3z', 'M1.5 12.4h13'],
    desktop: ['M2 3h12v7.8H2z', 'M6 13.5h4', 'M8 10.8v2.7'],
    swap: ['M3 5.5h10', 'M10.5 3L13 5.5 10.5 8', 'M13 10.5H3', 'M5.5 8L3 10.5 5.5 13'],
    arrow: ['M3 8h10', 'M9.2 4.2L13 8l-3.8 3.8'],
    reset: ['M3 8a5 5 0 1 0 1.46-3.54', 'M2.9 2.7v2.9h2.9'],
    key: ['C10.4 5.6 2.6', 'M8.6 7.5L3 13.1', 'M4.6 11.5l1.3 1.3', 'M6.1 10l1 1'],
    link: ['M6.6 9.4l2.8-2.8', 'M7.3 4.5l1-1a2.6 2.6 0 0 1 3.7 3.7l-1 1', 'M8.7 11.5l-1 1a2.6 2.6 0 0 1-3.7-3.7l1-1'],
    unlink: ['M7.3 4.5l1-1a2.6 2.6 0 0 1 3.7 3.7l-1 1', 'M8.7 11.5l-1 1a2.6 2.6 0 0 1-3.7-3.7l1-1', 'M2.5 2.5l11 11'],
    pause: ['M6 4v8', 'M10 4v8'],
    down: ['C8 8 6.25', 'M8 4.9v5.6', 'M5.6 8.3L8 10.7l2.4-2.4'],
    lock: ['M4.3 7.2h7.4v6.3H4.3z', 'M5.8 7.2V5.4a2.2 2.2 0 0 1 4.4 0v1.8'],
    copy: ['M5.5 5.5h7.5v7.5H5.5z', 'M10.5 5.5V3H3v7.5h2.5'],
    external: ['M9.2 2.8h4v4', 'M13.2 2.8L7.6 8.4', 'M11.2 9.6v3.6H2.8V4.8h3.6'],
    person: ['C8 5.6 2.4', 'M3.2 13.4c.6-2.4 2.5-3.8 4.8-3.8s4.2 1.4 4.8 3.8'],
    arrowshape: ['M9.5 3.5L13.5 8l-4 4.5', 'M13.5 8H6.5a4 4 0 0 0-4 4'],
    back: ['M6.5 3.5L2.5 8l4 4.5', 'M2.5 8h7a4 4 0 0 1 4 4'],
    bell: ['M3.2 11.6h9.6c-.9-.9-1.2-2-1.2-3.4V7a3.6 3.6 0 0 0-7.2 0v1.2c0 1.4-.3 2.5-1.2 3.4z', 'M6.8 13.9h2.4', 'M8 3.4V2.2'],
    sliders: ['M2.5 5h4.3', 'M10.4 5h3.1', 'C8.6 5 1.8', 'M2.5 11h1.6', 'M7.7 11h5.8', 'C5.9 11 1.8'],
    search: ['C7 7 4.25', 'M10.2 10.2l3.3 3.3'],
    bolt: ['M9.3 1.8L3.6 9h3.8l-.8 5.2L12.4 7H8.6z'],
    crown: ['M2.8 10.2L2 4.8l3.4 2.6L8 3.2l2.6 4.2L14 4.8l-.8 5.4z', 'M2.9 12.6h10.2'],
    card: ['M1.8 3.8h12.4v8.4H1.8z', 'M1.8 6.6h12.4', 'M4.2 9.8h2.6'],
    spark: ['M8 2.2l1.5 4.3L13.8 8 9.5 9.5 8 13.8 6.5 9.5 2.2 8l4.3-1.5z'],
  };

  function shape(tag, attributes) {
    const node = document.createElementNS(SVG, tag);
    for (const [name, value] of Object.entries(attributes)) if (value !== null && value !== undefined) node.setAttribute(name, value);
    return node;
  }

  function glyph(path) {
    if (path[0] !== 'C' && path[0] !== 'D') return shape('path', { d: path });
    const [cx, cy, r] = path.slice(1).split(' ');
    return path[0] === 'C' ? shape('circle', { cx, cy, r }) : shape('circle', { cx, cy, r: 1, fill: 'currentColor', stroke: 'none' });
  }

  /** An icon by its name in PATHS; decoration, unless `label` says what it shows. Options: small (12 px), className, label. */
  function icon(name, { small, className, label } = {}) {
    const svg = shape('svg', {
      viewBox: '0 0 16 16', class: ['icon', small && 'icon--small', className].filter(Boolean).join(' '),
      role: label ? 'img' : null, 'aria-label': label, 'aria-hidden': label ? null : 'true',
    });
    svg.append(...(PATHS[name] || []).map(glyph));
    return svg;
  }

  function spinner() {
    return el('span', { class: 'spinner', 'aria-hidden': 'true' });
  }

  /** A push button. Options: kind (primary, tint, destructive, plain, icon, round, hero; several with spaces), icon, large
   * (a sheet's buttons), popup (the up-down arrows of a pop-up button), haspopup ('menu'), label (its spoken name; an
   * icon button needs one), title, disabled, busy (a spinner in the icon's place), key, className, dataset, attrs.
   * A handler that returns a promise keeps the button busy until it settles: one click never sends an action twice. */
  function button(text, onClick, options = {}) {
    const { kind: kinds = '', popup, haspopup } = options;
    const bare = /\b(icon|round)\b/.test(kinds);
    const node = el('button', {
      type: 'button',
      class: ['btn', ...kinds.split(' ').filter(Boolean).map((name) => `btn--${name}`), options.large && 'btn--large', popup && 'btn--popup', options.className],
      key: options.key, disabled: options.disabled, title: options.title, dataset: options.dataset, on: { click: onClick },
      'aria-label': options.label, 'aria-haspopup': haspopup, 'aria-expanded': haspopup ? 'false' : null, 'aria-busy': options.busy ? 'true' : null,
      ...options.attrs,
    });
    if (options.busy) node.append(spinner());
    else if (options.icon) node.append(icon(options.icon, { small: !bare }));
    if (text && !bare) node.append(text);
    if (popup) node.append(icon('updown', { small: true }));
    return node;
  }

  /** A bar for one limit. `value` is the percentage shown (left or used, as the setting says). Options: tone ('', warn,
   * bad, unknown: no fill), label ("5-hour limit"), text (the whole sentence VoiceOver reads), className, large, out (it
   * is used up: hatched, so that it isn't read as merely full), resetting (a band runs over it), mark (the percentage
   * where auto-switch moves the terminals on: a notch), max (what a full bar stands for, 100 unless it is a total). */
  function meter(value, { tone, label, text, className, large, out, resetting, mark: at, max = 100 } = {}) {
    const shown = Math.max(0, Math.min(100, value || 0));
    const none = tone === 'unknown';
    return el('div', {
      class: ['meter', tone && `meter--${tone}`, large && 'meter--large', out && 'meter--out', resetting && 'meter--resetting', className],
      role: 'meter', 'aria-valuemin': '0', 'aria-valuemax': String(max),
      'aria-valuenow': none ? null : String(Math.round((shown * max) / 100)), 'aria-valuetext': text, 'aria-label': label,
    }, el('div', { class: 'meter__fill', style: { '--value': `${shown}%` } }),
    typeof at === 'number' && !none ? el('span', { class: 'meter__mark', 'aria-hidden': 'true', style: { '--at': `${Math.max(0, Math.min(100, at))}%` } }) : null);
  }

  /** An account's monogram, like the ones in Contacts. Options: size ('small', 'large'), active (the account in use: blue),
   * muted (one that can't be used now). Decoration: the name always stands beside it. */
  function avatar(label, { size, active, muted } = {}) {
    const letter = (String(label || '').trim().match(/[\p{L}\p{N}]/u) || ['?'])[0];
    return el('span', { class: ['avatar', size && `avatar--${size}`, active && 'avatar--active', muted && 'avatar--muted'], 'aria-hidden': 'true' }, letter);
  }

  /** A small capsule with a few words: never colour alone. kind: good, warn, bad, accent, fable or '' (grey). Options:
   * icon, dot (a round mark before the words), title. */
  function badge(kind, text, { icon: sign, dot, title } = {}) {
    return el('span', { class: ['badge', kind && `badge--${kind}`, dot && 'badge--dot'], title }, sign ? icon(sign) : null, text);
  }

  /** The app's icon, large (first run). */
  function mark() {
    return el('img', { class: 'mark', src: '/icon.svg', alt: '', width: '64', height: '64' });
  }

  // ---- Listeners, and waiting for what they start ---------------------------------------------------

  const handlers = new WeakMap();              // node → {type: handler}: a patch renews them without touching the node
  const waits = new WeakMap();                 // node → {count, next, undo, timer, fields} while a handler's promise is out
  let clicked = null;                          // the last control clicked, until a key is pressed: WebKit gives it no focus

  document.addEventListener('keydown', () => { clicked = null; }, true);

  function listen(node, type, handler) {
    const own = handlers.get(node) || {};
    if (!(type in own)) node.addEventListener(type, handle);
    own[type] = handler;
    handlers.set(node, own);
  }

  function handle(event) {
    const node = event.currentTarget;
    const handler = handlers.get(node)[event.type];
    if (!handler || (event.type === 'click' && node.getAttribute('aria-busy') === 'true')) return;
    if (event.type === 'click') clicked = node;
    const result = handler.call(node, event);
    if (result && typeof result.then === 'function') busy(node, result, event.target);
  }

  /** Keep `node` busy until `promise` settles; handlers given to `el` and `button` do this by themselves. A refusal is said
   * where it was asked for: in the open sheet, else as a toast. Then the page is drawn again ('ad:settled'), and a control
   * shows what the state says, not what was clicked. `node` is null when no control started it (a shortcut); `field` is
   * the one that was changed when the handler belongs to something around it (a group of radio buttons). */
  function busy(node, promise, field = node) {
    const free = node ? hold(node, field) : () => {};
    promise.then(free, (error) => {
      free();
      refused(error, node);
    }).finally(() => document.dispatchEvent(new CustomEvent('ad:settled')));
  }

  function hold(node, field) {
    const state = waits.get(node) || { count: 0, next: null, undo: null, timer: null, fields: new Set() };
    state.count += 1;
    if (isField(field)) state.fields.add(field);
    waits.set(node, state);
    node.setAttribute('aria-busy', 'true');
    if (state.count === 1 && node.matches('.btn')) state.timer = window.setTimeout(() => { state.undo = spin(node); }, SPINNER_AFTER_MS);
    const sheet = node.closest('dialog');
    if (sheet) AD.sheet.say(null, null, sheet);                // what it said about the last try
    return () => {
      state.count -= 1;
      if (state.count) return;
      window.clearTimeout(state.timer);
      if (state.undo) state.undo();
      node.removeAttribute('aria-busy');
      waits.delete(node);
      state.fields.forEach(chosen);
      if (state.next) patch(node, state.next);
    };
  }

  function spin(node) {
    const turning = spinner();
    const sign = node.querySelector(':scope > .icon:first-child');
    if (sign) sign.replaceWith(turning);
    else node.prepend(turning);
    return () => { if (sign) turning.replaceWith(sign); else turning.remove(); };
  }

  function refused(error, node) {
    const known = error && error.name === 'ApiError';          // anything else is a mistake in the page itself
    if (!known) console.error(error);
    const text = (known && error.message) || AD.copy.problem.failed;
    const tone = known && error.code === 'rate_limited' ? 'info' : 'bad';      // asked again too soon is no failure
    const sheet = node && node.closest('dialog');
    if (!sheet || !AD.sheet.say(text, tone, sheet)) AD.toast(text, tone);
  }

  // ---- Changing only what differs ------------------------------------------------------------------

  const drawn = new WeakMap();                 // node on the page → {attributes, value, checked} as it was last drawn

  const isField = (node) => /^(INPUT|TEXTAREA|SELECT)$/.test(node.nodeName);

  function fieldOf(node) {
    return isField(node) ? { value: node.value, checked: node.checked } : null;
  }

  // What a field shows is now the person's choice, not a drawing: noted, so that the next drawing puts the state's value
  // there. Choosing one radio button changed the others of its group, too.
  function chosen(field) {
    const all = field.type === 'radio' ? [field, ...document.getElementsByName(field.name)] : [field];
    for (const one of all) if (drawn.has(one)) Object.assign(drawn.get(one), fieldOf(one));
  }

  function record(node) {
    const attributes = {};
    for (const name of node.getAttributeNames()) attributes[name] = node.getAttribute(name);
    return { attributes, ...fieldOf(node) };
  }

  function mount(node) {
    if (node.nodeType === Node.ELEMENT_NODE) {
      drawn.set(node, record(node));
      node.childNodes.forEach(mount);
    }
    return node;
  }

  // Which one of its siblings a node is: its key or id; without one, its kind (tag and first class, and a field's label).
  function identity(node) {
    const key = node.nodeType === Node.ELEMENT_NODE && (node.getAttribute('data-key') || node.id);
    return key ? `${node.nodeName} ${key}` : null;
  }

  function kind(node) {
    if (node.nodeType !== Node.ELEMENT_NODE) return node.nodeName;
    const label = isField(node) ? node.getAttribute('aria-label') || node.name : '';
    return [node.nodeName, (node.getAttribute('class') || '').split(' ')[0], label].join('|');
  }

  const ours = (node) => node.nodeType !== Node.ELEMENT_NODE || drawn.has(node);
  const words = (node) => `${node.getAttribute('aria-label') || ''}|${node.textContent}`;

  // fresh node → the node on the page it goes to.
  function pair(parent, fresh) {
    const named = new Map();
    const loose = new Map();
    for (const node of parent.childNodes) {
      if (fresh.includes(node) || !ours(node)) continue;
      if (identity(node)) named.set(identity(node), node);
      else loose.set(kind(node), [...(loose.get(kind(node)) || []), node]);
    }
    const pairs = new Map();
    const take = (node, fits) => {
      const same = loose.get(kind(node)) || [];
      const at = same.findIndex(fits);
      if (at >= 0) pairs.set(node, same.splice(at, 1)[0]);
    };
    for (const node of fresh) {
      const name = identity(node);
      if (name && named.has(name)) {
        pairs.set(node, named.get(name));
        named.delete(name);
      } else if (!name && node.nodeName === 'BUTTON') {
        take(node, (old) => words(old) === words(node));
      }
    }
    for (const node of fresh) {
      // A button that still waits for its answer never turns into another one.
      if (!pairs.has(node) && !identity(node)) take(node, (old) => old.nodeName !== 'BUTTON' || !waits.has(old));
    }
    return pairs;
  }

  function children(parent, fresh) {
    const pairs = pair(parent, fresh);
    const stay = new Set([...pairs.values(), ...fresh]);
    for (const node of Array.from(parent.childNodes)) if (ours(node) && !stay.has(node)) node.remove();
    let place = parent.firstChild;
    return fresh.map((node) => {
      const now = pairs.has(node) ? update(pairs.get(node), node) : drawn.has(node) ? node : mount(node);
      if (now === place) place = place.nextSibling;
      else parent.insertBefore(now, place);
      return now;
    });
  }

  function setAttribute(node, name, value) {
    if (name === 'style') node.style.cssText = value || '';         // through the CSSOM: the policy refuses the attribute
    else if (value === undefined) node.removeAttribute(name);
    else node.setAttribute(name, value);
  }

  // Compared with what was drawn before, never with the page: what happened to the node since (a menu opened from it, text
  // typed into it, its <details> opened) is the person's and stays.
  function update(node, fresh) {
    if (node.nodeType !== Node.ELEMENT_NODE) {
      if (node.data !== fresh.data) node.data = fresh.data;
      return node;
    }
    const waiting = waits.get(node);
    if (waiting) {
      waiting.next = fresh;
      return node;
    }
    const before = drawn.get(node) || record(node);
    const after = record(fresh);
    for (const name of new Set([...Object.keys(before.attributes), ...Object.keys(after.attributes)])) {
      if (before.attributes[name] !== after.attributes[name]) setAttribute(node, name, after.attributes[name]);
    }
    const own = handlers.get(node) || {};
    const next = handlers.get(fresh) || {};
    for (const type of Object.keys(own)) if (!next[type]) own[type] = null;
    for (const [type, handler] of Object.entries(next)) listen(node, type, handler);
    children(node, Array.from(fresh.childNodes));
    if (after.value !== before.value && node.value !== after.value) node.value = after.value;
    if (after.checked !== before.checked) node.checked = after.checked;
    drawn.set(node, after);
    return node;
  }

  /** Remember a control, to find it again after the page was drawn anew: the node itself, or the one that took its place
   * (the same data-keep or id). Without `node` it is the one the person is at: focused, or just clicked. Answers a
   * function that gives the node, or null. */
  function bookmark(node = document.activeElement === document.body ? clicked : document.activeElement) {
    const keep = node && node.getAttribute && (node.getAttribute('data-keep') || node.id);
    return () => {
      if (!node || node === document.body) return null;
      if (node.isConnected) return node;
      return keep ? document.querySelector(`[data-keep="${CSS.escape(keep)}"], #${CSS.escape(keep)}`) : null;
    };
  }

  let holding = false;
  function keepingFocus(work) {
    if (holding) return work();
    holding = true;
    const focused = document.activeElement;
    const find = bookmark(focused);
    try {
      return work();
    } finally {
      holding = false;
      const now = document.activeElement !== focused && find();
      if (now) now.focus({ preventScroll: true });
    }
  }

  function flat(items) {
    return items.flat(Infinity).filter((item) => item !== null && item !== undefined && item !== false && item !== true)
      .map((item) => (item.nodeType ? item : document.createTextNode(String(item))));
  }

  /** Make `parent` hold exactly `fresh` (nodes, strings, lists; empty ones are left out), changing only what differs, and
   * answer the nodes now on the page. Each child goes to the one there with the same `key` (or id); without a key, to one
   * of the same kind (tag and first class) in order, a button first to one with the same words. So give a key to
   * whatever has an identity: a row its account, an item its key, the card its app and account. A node that nothing here
   * drew (an open menu) is left alone. */
  function fill(parent, ...fresh) {
    return keepingFocus(() => children(parent, flat(fresh)));
  }

  /** The same for one node: change `node` into `fresh`, and answer the node now on the page. */
  function patch(node, fresh) {
    return keepingFocus(() => {
      if (node === fresh) return node;
      if (node.nodeName === fresh.nodeName) return update(node, fresh);
      node.replaceWith(mount(fresh));
      return fresh;
    });
  }

  // ---- Saying it aloud ------------------------------------------------------------------------------

  /** Have VoiceOver say `text`, politely. Each sentence is a new node, so the same one twice is heard twice. */
  function announce(text) {
    const region = document.getElementById('announce');
    if (!region || !text) return;
    region.append(el('p', null, text));
    while (region.childElementCount > 3) region.firstElementChild.remove();
  }

  // ---- Hide email addresses ---------------------------------------------------------------------------

  const HIDE = 'ad2.hideEmails';
  const EMAIL = /([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9])[A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)*\.([A-Za-z]{2,})/g;
  let hiding = storedHiding();

  function storedHiding() {
    try {
      return window.localStorage.getItem(HIDE) === '1';
    } catch (err) {
      return false;
    }
  }

  function changeHiding(on) {
    if (on === hiding) return;
    hiding = on;
    document.dispatchEvent(new CustomEvent('ad:hide-emails', { detail: { on } }));
  }

  /** Turn Hide email addresses on or off in this browser; the page is drawn again. */
  function setHideEmails(on) {
    try {
      window.localStorage.setItem(HIDE, on ? '1' : '0');
    } catch (err) {
      // Storage can be blocked; the choice then lasts for this page only.
    }
    changeHiding(!!on);
  }

  /** `text` with every address masked ("alpha@example.test" → "a•••@e•••.test") while Hide email addresses is on. */
  function maskEmail(text) {
    const value = text === null || text === undefined ? '' : String(text);
    return hiding ? value.replace(EMAIL, '$1•••@$2•••.$3') : value;
  }

  window.addEventListener('storage', (event) => { if (event.key === HIDE) changeHiding(storedHiding()); });      // another tab

  AD.dom = {
    el, icon, button, meter, avatar, badge, mark, spinner, fill, patch, bookmark, busy, announce,
    maskEmail, setHideEmails, hideEmails: () => hiding,
  };
})();
