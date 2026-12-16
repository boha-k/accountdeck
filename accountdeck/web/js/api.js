/* AccountDeck 2 — talking to the app: the local HTTP API, and following the state of one Mac or two.
 * Every request stays on this origin (the policy's connect-src 'self'). POSTs carry the headers the server asks for; the
 * session cookie is HttpOnly and the browser sends it.
 * Which Mac: while you look at another Mac than the one you sit at, reads carry mac=<its ref> and an action's body
 * carries "mac": <its ref>; without one the request is about this Mac. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};

  const HIDDEN_MS = 60000;
  const FAST_MS = 2000;                        // while something is running whose end the owner waits for
  const FAST_HIDDEN_MS = 10000;
  const RETRY_MS = 1000;
  const READ_TIMEOUT_MS = 20000;               // a stalled read must not hold up the next one for good
  // Actions that only ask: nothing changed, so no new state is read after them.
  const QUERIES = new Set(['switch-plan', 'reset-plan', 'remove-plan', 'cli-undo', 'import-bundle-preview',
    'link-merge-plan', 'link-forget-plan', 'link-remove-plan']);
  // Always this Mac's own, whatever Mac is on the page: the link itself, AccountDeck's own update, the demo's clock.
  const HERE = /^(link|demo)-|-update$/;

  /** A refusal or no answer: `message` is for the owner, in the server's words; `status` 0 means the app didn't answer. */
  class ApiError extends Error {
    constructor(message, { status = 0, code = null, retryAfter = null, plan = null } = {}) {
      super(message);
      Object.assign(this, { name: 'ApiError', status, code, retryAfter, plan });
    }
  }

  async function request(method, path, body) {
    const write = method === 'POST';
    const options = { method, credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
    if (write) {
      Object.assign(options.headers, { 'Content-Type': 'application/json', 'X-AccountDeck': '1' });
      options.body = JSON.stringify(body || {});
    }
    // Only reads time out: an answer that got lost doesn't mean that the action didn't start.
    const stop = new AbortController();
    const limit = write ? null : window.setTimeout(() => stop.abort(), READ_TIMEOUT_MS);
    const unanswered = () => new ApiError(AD.copy.problem.network, { code: 'network' });
    try {
      const response = await window.fetch(path, { ...options, signal: stop.signal }).catch(() => { throw unanswered(); });
      if (response.status === 304) return null;
      const data = await response.json().catch((error) => {
        // Cut off on its way is no answer; whole but not JSON is the server's.
        if (response.ok && !write && !(error instanceof SyntaxError)) throw unanswered();
        return null;
      });
      if (response.ok) return data;
      const info = data && typeof data === 'object' ? data : {};
      throw new ApiError(response.status === 401 ? AD.copy.needs.pageOutDetail : info.error || AD.copy.problem.failed,
        { status: response.status, code: info.code, retryAfter: info.retry_after, plan: info.plan });
    } finally {
      window.clearTimeout(limit);
    }
  }

  // ---- Which Mac ---------------------------------------------------------------------------------

  let looking = null;                          // the ref of the Mac you look at, while it is not the one you sit at

  function target({ here, mac = looking } = {}, name = '') {
    return here || HERE.test(name) ? null : mac;
  }

  /** Read a path of this app, e.g. get('/api/history', {id}); empty values are left out. Answers the JSON, null for "not
   * modified". Options: here (this Mac, whatever is on the page), mac (that one). */
  function get(path, query = {}, options = {}) {
    const asked = { ...query, mac: target(options) };
    const search = String(new URLSearchParams(Object.entries(asked).filter(([, value]) => value !== null && value !== undefined)));
    return request('GET', search ? `${path}?${search}` : path);
  }

  /** Have the app do something: POST /api/action. Options as for `get`; a `mac` in the body wins (link-remove names the Mac
   * it removes that way). The promise settles once the state after it is on the page. */
  async function action(name, body, options = {}) {
    const mac = target(options, name);
    const result = await request('POST', '/api/action', { ...(mac ? { mac } : null), ...body, action: name });
    if (!QUERIES.has(name)) await poll();
    return result;
  }

  /** Change settings. They name no Mac: the app keeps its own and passes the shared ones on to the Main Mac itself. */
  async function settings(patch) {
    const result = await request('POST', '/api/settings', { patch });
    await poll();
    return result;
  }

  // ---- Following ----------------------------------------------------------------------------------

  const followers = new Set();                 // one for each Mac whose state is read
  const hurried = new Set();                   // who waits for something to end
  let onConnection = () => {};
  let connection = null;                       // 'ok', 'offline' (no state, twice in a row) or 'signin' (the session is not known any more)
  let heard = null;                            // when the app last answered, in ms
  let pace = 10000;

  // The page is as good as the worst of what it reads: old numbers must never pass for live ones.
  function connected() {
    const all = Array.from(followers);
    const times = all.map((one) => one.heard).filter(Boolean);
    if (times.length) heard = Math.min(...times);
    const status = ['signin', 'offline', 'ok'].find((item) => all.some((one) => one.status === item));
    if (!status || status === connection) return;
    connection = status;
    onConnection(status);
  }

  function delay() {
    if (document.hidden) return hurried.size ? FAST_HIDDEN_MS : HIDDEN_MS;
    return hurried.size ? Math.min(pace, FAST_MS) : pace;
  }

  function follower(mac, onState, onRefusal) {
    let rev = null;
    let timer = null;
    let running = null;
    let after = null;
    let missed = 0;
    let stopped = false;
    const one = { status: null, heard: null, now, schedule, stop: () => { stopped = true; window.clearTimeout(timer); } };

    const answered = () => {
      missed = 0;
      one.status = 'ok';
      one.heard = Date.now();
    };

    async function read() {
      try {
        const state = await get('/api/state', { rev, visible: document.hidden ? null : 1 }, { mac });
        if (stopped) return;
        answered();
        if (state) {
          onState(state);
          rev = state.rev;
        }
      } catch (error) {
        if (stopped) return;
        if (error.status === 401) {
          one.status = 'signin';
        } else if (onRefusal && error.status >= 400 && error.status < 500) {
          answered();
          onRefusal(error);
        } else {
          if (error.status !== 0) console.error(error);
          rev = null;                          // the whole state next time, whatever the page has of this one
          missed += 1;
          // One lost answer is not a lost app: a Mac that wakes up has lost the request it slept on. Ask again first.
          if (missed > 1) one.status = 'offline';
        }
      }
      connected();
    }

    function start() {
      window.clearTimeout(timer);
      running = read().finally(() => {
        running = null;
        schedule();
      });
      return running;
    }

    function schedule() {
      window.clearTimeout(timer);
      if (!stopped && !running) timer = window.setTimeout(start, missed === 1 ? RETRY_MS : delay());
    }

    // While an answer is on its way, read once more after it: what just happened may not be in it yet.
    function now() {
      if (stopped) return Promise.resolve();
      if (!running) return start();
      after = after || running.then(() => {
        after = null;
        return stopped ? null : start();
      });
      return after;
    }

    return one;
  }

  /** Read a Mac's state again and again: `onState(state)` gets each new one, `onRefusal(error)` the server's refusal. `mac`
   * is null for the Mac you sit at. Answers a function that stops it. */
  function follow(mac, onState, onRefusal) {
    const one = follower(mac, onState, onRefusal);
    followers.add(one);
    one.now();
    return () => {
      one.stop();
      followers.delete(one);
      connected();
    };
  }

  /** Read every followed state now; settles when the answers are on the page, and never fails. */
  function poll() {
    return Promise.all(Array.from(followers, (one) => one.now())).then(() => {});
  }

  function reschedule() {
    followers.forEach((one) => one.schedule());
  }

  document.addEventListener('visibilitychange', () => { if (document.hidden) reschedule(); else poll(); });

  AD.api = {
    get, action, settings, post: (path, body) => request('POST', path, body), ApiError,
    follow, poll,
    /** Say which Mac is on the page (null: this one); app.js does. */
    look: (mac) => { looking = mac; },
    /** Read every 2 s while something runs: hurry('linking', true), and false when it is over. */
    hurry: (who, on) => {
      const before = hurried.size > 0;
      if (on) hurried.add(who);
      else hurried.delete(who);
      if (before !== hurried.size > 0) reschedule();
    },
    /** How often to read while the page is seen (the state's link.poll_ms). */
    pace: (ms) => { if (ms > 0) pace = ms; },
    onConnection: (tell) => { onConnection = tell; },
    stop: () => {
      followers.forEach((one) => one.stop());
      followers.clear();
    },
    get heard() { return heard; },
  };
})();
