/* AccountDeck 2 — Recover: a switch was cut short, and the sign-in the app had before it goes back in. Antigravity has a
 * choice, because agy may have been used since: the account before the switch, the one it was moving to, or what agy has
 * now. For the other apps the server plans it like a switch, and what is running is asked about the same way. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { callout, choices, named, off } = AD.parts;
  const t = (...args) => AD.t(...args);

  const W = () => AD.copy.recover;

  function recover({ provider = null } = {}) {
    if (provider === 'antigravity') return keep();
    return AD.plans.open({
      view: 'recover', ask: { ...(provider ? { provider } : {}), purpose: 'recover' }, action: 'recover',
      // The server settles the terminals first, so the plan says which app it is about.
      sheet: (plan, ctx) => ({
        title: t(named(ctx, W().title, W().titleOn), { app: AD.copy.app[plan.provider], mac: ctx.mac.name }),
        how: [W()[plan.provider]], quiet: plan.will.filter((text) => /can't be read/.test(text)),
      }),
    });
  }

  // What agy has now, for the third choice.
  function now({ store, signed_in: email }) {
    if (store.state === 'unknown') return W().nowUnknown;
    return store.state === 'ok' && email ? t(W().nowSignedIn, { email }) : W().nowSignedOut;
  }

  function keep() {
    const { action } = AD.app.context;
    let picked = null;
    AD.sheet.open((ctx) => {
      const agy = ctx.state.providers.antigravity;
      if (!agy || !agy.recovery) return null;                        // it was settled meanwhile
      const { before, after } = agy.recovery;
      const labelOf = (email) => (AD.model.accounts('antigravity', ctx.state).find((one) => one.email === email) || { label: email }).label;
      // While agy runs a sign-in can't go back in: agy would move to it.
      const runs = ((agy.running || {}).consumers || []).length > 0;
      const options = [
        { value: 'before', name: before ? t(W().before, { label: labelOf(before) }) : W().beforeNone, disabled: runs },
        after ? { value: 'after', name: t(W().after, { label: labelOf(after) }), disabled: runs } : null,
        { value: 'keep', name: W().keep, what: now(agy) },
      ].filter(Boolean);
      const value = runs ? 'keep' : picked || 'before';
      return {
        view: 'recover', title: t(named(ctx, W().agy, W().agyOn), { mac: ctx.mac.name }),
        body: [runs ? callout(W().agyRunning) : null, choices(W().choose, 'recover', options, value, (chosen) => { picked = chosen; AD.sheet.redraw(); })],
        actions: [{ text: AD.copy.sheet.cancel }, { text: AD.plans.verbs(ctx, 'recover').ok, kind: 'primary', default: true, run: () => action('recover', { provider: 'antigravity', keep: value }) }],
      };
    });
  }

  AD.app.command('recover', { run: recover, off });
})();
