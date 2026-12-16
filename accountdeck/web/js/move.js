/* AccountDeck 2 — Import from PC: the Mac's side of the one-time move from AccountDeck 2 on Windows (move_import.py). Open
 * the encrypted bundle, see what would happen to each account, import it, then type the code it gives on the PC. The
 * passphrase lives only in the open form and in the two requests that need it.
 * The result stays under Needs you until it is dismissed; its Review… opens it here again, and so it can say the code once
 * more. Accounts are imported on the Mac you sit at, which must be the one that keeps the sign-ins. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el } = AD.dom;
  const { facts, steps, callout, waiting, quiet, field, named, offHere } = AD.parts;
  const t = (...args) => AD.t(...args);

  const W = () => AD.copy.importing;
  const act = (name, body) => AD.app.context.action(name, body, { here: true });
  const appOf = (provider) => AD.copy.app[provider] || provider;

  // ---- The bundle, and what it would do -------------------------------------------------------------

  function form(flow, title) {
    const type = (name) => ({ input: (event) => { flow[name] = event.target.value; AD.sheet.redraw(); } });
    return {
      title,
      body: [
        el('p', null, W().lead),
        field(W().file, W().fileHint, { type: 'text', value: flow.path, placeholder: W().filePlace, 'data-focus': '', on: type('path') }),
        field(W().passphrase, null, { type: 'password', value: flow.passphrase, on: type('passphrase') }),
        quiet(W().storage),
      ],
      actions: [{ text: AD.copy.sheet.cancel }, { text: W().preview, kind: 'primary', default: true, disabled: !flow.path.trim() || !flow.passphrase, run: () => preview(flow) }],
    };
  }

  async function preview(flow) {
    flow.preview = (await act('import-bundle-preview', { path: flow.path.trim(), passphrase: flow.passphrase })).preview;
    AD.sheet.redraw();
    return false;
  }

  function plan(flow, ctx) {
    const { accounts, message, refused } = flow.preview;
    const what = (one) => [`${appOf(one.provider)} · ${W().does[one.action] || one.action}`, one.desktop === 'deferred' ? W().later : null, one.reason].filter(Boolean);
    const words = facts(accounts.map((one) => [one.label, what(one)]));
    if (refused) return { title: W().refused, body: [callout(message), words], actions: [{ text: AD.copy.sheet.ok, default: true }] };
    return {
      title: W().review, size: accounts.length > 6 ? 'wide' : null,
      body: [el('p', null, message), words],
      actions: [{ text: AD.copy.sheet.cancel }, { text: named(ctx, W().ok, t(AD.copy.sheet.verbOn, { verb: W().ok, mac: ctx.me.name })), kind: 'primary', default: true, run: () => start(flow) }],
    };
  }

  // The service answers when it is done, or after half a minute while it still works.
  async function start(flow) {
    const { path, passphrase } = flow;
    const { op, result } = await act('import-bundle', { path: path.trim(), passphrase });
    Object.assign(flow, { op, result, passphrase: '', bundle: flow.preview.bundle_id });
    AD.sheet.redraw();
    return false;
  }

  // ---- How it ended ---------------------------------------------------------------------------------

  const moved = ({ mine }) => mine.move_import || { imports: [], deferred: { count: 0 } };

  function ended(flow, ctx) {
    const { imports, deferred } = moved(ctx);
    const result = imports.find((one) => one.bundle_id === flow.bundle) || flow.result;
    if (flow.standing && flow.bundle && !result) return null;         // dismissed
    const done = { text: AD.copy.sheet.done, default: true };
    const later = deferred.count ? steps([{ icon: 'clock', text: deferred.message }, deferred.problem ? { icon: 'warning', tone: 'warn', text: deferred.problem } : null]) : null;
    if (!flow.bundle) return deferred.count ? { title: W().unfinished, body: later, actions: [done] } : null;
    if (!result) {
      const { report } = ctx.mine;
      const failed = report && report.op === flow.op && report.error;
      return failed ? { title: W().failed, body: callout(report.error.message, 'bad', 'alert'), actions: [done] }
        : { title: W().running, waits: true, body: [waiting(W().saving), quiet(W().runningHint)], actions: [{ text: AD.copy.sheet.close }] };
    }
    const dismiss = { text: AD.copy.needs.dismiss, run: () => act('import-bundle-dismiss', { bundle_id: result.bundle_id }) };
    if (result.complete) {
      return {
        title: W().done,
        body: [el('p', null, W().typeIt), el('output', { class: 'code selectable', 'aria-label': `${W().codeSay} ${result.code.split('').join(' ')}` }, result.code), later, quiet(W().stays)],
        actions: [{ text: AD.copy.signin.copyCode, left: true, run: () => copy(result.code) }, dismiss, done],
      };
    }
    return {
      title: result.failures.length ? W().failed : W().stopped,
      body: [result.failures.length ? [facts(result.failures.map((one) => [one.label, [`${appOf(one.provider)} · ${one.reason}`]])), el('p', null, W().again)] : el('p', null, W().resume), later, quiet(W().stays)],
      actions: [dismiss, done],
    };
  }

  const copy = (code) => navigator.clipboard.writeText(code).then(() => { AD.toast(t(AD.copy.toast.copied, { what: AD.copy.signin.code }), 'good'); return false; });

  // ---- The command ----------------------------------------------------------------------------------

  /** From the More menu and Settings: a new import. From Needs you, whose buttons pass their arguments: how the last one
   * ended, or what still waits. */
  function open(review) {
    const { imports, deferred } = moved(AD.app.context);
    const flow = { path: '', passphrase: '', preview: null, bundle: null, op: null, result: null, standing: !!review && (imports.length || deferred.count) > 0 };
    if (flow.standing && imports.length) flow.bundle = imports[0].bundle_id;
    AD.sheet.open((ctx) => {
      const spec = flow.standing || flow.bundle ? ended(flow, ctx) : flow.preview ? plan(flow, ctx) : form(flow, t(named(ctx, W().title, W().titleOn), { me: ctx.me.name }));
      return spec && { view: 'import', here: true, onClose: () => { flow.passphrase = ''; }, ...spec };
    });
  }

  // On a Linked Mac the Main Mac keeps the sign-ins, so they are imported there.
  const off = (ctx) => (ctx.me.role === 'linked' ? t(AD.copy.picker.doThere, { mac: ctx.main }) : offHere(ctx));

  AD.app.command('import', { run: open, off });
})();
