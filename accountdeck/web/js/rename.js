/* AccountDeck 2 — the name of an account, and taking an account out of AccountDeck. Only AccountDeck's own: nothing here
 * signs anybody out or touches the account itself. What a removal does, the server says in its plan (remove-plan); from
 * another Mac a removal needs that plan's id. */
(function () {
  'use strict';
  const AD = window.AD = window.AD || {};
  const { el, maskEmail: mask } = AD.dom;
  const { callout, account, off } = AD.parts;
  const t = (...args) => AD.t(...args);

  function rename({ provider, id }) {
    const { state, linked, action } = AD.app.context;
    const one = account(provider, id, state);
    if (!one) return false;
    const S = AD.copy.sheet;
    const everywhere = linked && AD.model.SHARED.has(provider);      // the Main Mac's deck is the one every Mac shows
    let typed = one.label;
    const send = () => (typed.trim() === one.label ? undefined : action('rename', { provider, id, label: typed.trim() }));
    return AD.sheet.open(() => ({
      view: 'rename', size: 'alert', title: t(S.rename, { label: mask(one.label) }),
      body: [
        el('input', { class: 'field', type: 'text', value: one.label, maxlength: '80', 'data-focus': '', 'aria-label': S.renameField, 'aria-describedby': 'rename-hint', autocomplete: 'off', spellcheck: 'false', on: { input: (event) => { typed = event.target.value; AD.sheet.redraw(); } } }),
        el('p', { class: 'form__hint', id: 'rename-hint' }, everywhere ? S.renameHintLinked : S.renameHint),
      ],
      actions: [{ text: S.cancel }, { text: S.renameOk, kind: 'primary', default: true, disabled: !typed.trim(), run: send }],
    }));
  }

  async function remove({ provider, id }) {
    const { state, away, action } = AD.app.context;
    const one = account(provider, id, state);
    if (!one) return false;
    const [S, W] = [AD.copy.sheet, AD.copy.remove];
    // An AccountDeck without remove-plan refuses the name; on this Mac it removes without one, and still refuses what it can't.
    const ask = async () => {
      try {
        return (await action('remove-plan', { id })).plan;
      } catch (error) {
        if (away || !['invalid', 'unsupported'].includes(error.code)) throw error;
        return { effects: [W.effect], blockers: [] };
      }
    };
    let plan = await ask();
    let note = null;
    const send = async () => {
      try {
        await action('remove', { id, ...(plan.plan_id ? { plan_id: plan.plan_id } : {}) });
        return undefined;
      } catch (error) {
        if (!['stale_plan', 'confirm_required'].includes(error.code) || note) throw error;
        plan = await ask();
        note = W.changed;
        show();
        return false;
      }
    };
    // An account another Mac added and the owner hasn't accepted: the bigger step, once (DESIGN §0 point 28).
    const ctx = AD.app.context;
    const brought = AD.model.waits(one) && ctx.mine.link && ctx.mine.link.role === 'main' && !away
      ? (ctx.mine.link.macs || []).find((mac) => mac.ref === one.brought.mac && !mac.this) : null;
    const show = () => AD.sheet.open(() => {
      const blocked = plan.blockers.length > 0;
      return {
        view: 'remove', size: 'alert', title: t(W.title, { label: mask(one.label) }),
        body: [note && callout(note), blocked ? callout([el('p', null, S.blocked), plan.blockers.map((blocker) => el('p', null, mask(blocker.message)))]) : el('p', null, mask(plan.effects.join(' '))),
          !blocked && brought ? el('p', null, t(W.addedBy, { mac: brought.name })) : null],
        actions: blocked ? [{ text: S.ok, default: true }] : [{ text: S.cancel, default: true }, { text: W.ok, kind: 'destructive', arm: true, run: send }],
      };
    });
    return show();
  }

  AD.app.command('rename', { run: rename, off });
  AD.app.command('remove', { run: remove, off });
})();
