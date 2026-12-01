import { duration, expandPanels, moveLayout, play, reducedMotion, settled } from './motion.js';
import { initSparks } from './telemetry.js';

const rubles = new Intl.NumberFormat('ru-RU');

export function bindTriage(root, preferred) {
  const element = root.querySelector('[data-queue]');
  const counter = root.querySelector('[data-queue-count]');
  const savings = root.querySelector('[data-queue-savings]');
  const savingsValue = savings.querySelector('[data-queue-savings-value]');
  const empty = root.querySelector('[data-queue-empty]');
  const receipt = root.querySelector('[data-queue-receipt]');
  const panel = element.parentElement;
  const surface = panel.querySelector(':scope > [data-motion-surface]');
  const footer = panel.querySelector('.queue-footer');
  const branches = root.querySelector('.branch-table tbody');
  const branchBadges = () => [...(branches?.querySelectorAll('[data-branch-signal]') ?? [])];
  const signals = [...element.querySelectorAll('[data-queue-item]')].map(row => ({
    id: row.dataset.queueItem, row,
    toggle: row.querySelector('[data-queue-toggle]'), body: row.querySelector('[data-queue-body]'),
    defer: row.querySelector('[data-defer]'), plan: row.querySelector('[data-signal-link]'),
  }));
  const key = 'energy-triage-v1:' + root.dataset.period;
  let state = {};
  const deferredOnly = entries => Object.fromEntries(Object.entries(entries).filter(([, item]) => item?.deferred));
  try { state = deferredOnly(JSON.parse(localStorage.getItem(key)) ?? {}); } catch { /* Temporary queue state still works. */ }
  let active = signals.find(signal => signal.id === preferred);
  let finishExit;
  let counterMotion;
  const confirming = new Set();

  function store() {
    try { localStorage.setItem(key, JSON.stringify(deferredOnly(state))); } catch { /* Keep the current queue state. */ }
  }

  function openReceipt(text, href, undo) {
    const message = document.createElement('span');
    message.textContent = text;
    const action = document.createElement(href ? 'a' : 'button');
    action.className = 'text-link';
    action.textContent = href ? 'Открыть работу' : 'Вернуть';
    if (href) action.href = href;
    else {
      action.type = 'button';
      action.addEventListener('click', undo);
    }
    receipt.replaceChildren(message, action);
    receipt.hidden = false;
    return action;
  }

  function visibleRows(exclude) {
    return signals.filter(item => item !== exclude && !item.row.hidden && !item.row.classList.contains('is-leaving'))
      .map(item => item.row);
  }

  function expand(signal, animate, leaving) {
    active = signal;
    const changes = [];
    for (const item of signals) {
      if (item === leaving || confirming.has(item.id)) continue;
      const open = item === signal;
      const before = item.toggle.getAttribute('aria-expanded') === 'true';
      item.row.classList.toggle('is-active', open);
      item.toggle.setAttribute('aria-expanded', String(open));
      if (open !== before) item.toggle.classList.toggle('is-instant', !animate);
      if (!animate || before !== open) changes.push({ panel: item.body, open });
    }
    expandPanels(changes, animate, [...visibleRows(leaving), receipt, footer]);
  }

  function sync(animate = false, leaving) {
    const visible = signals.filter(signal => !state[signal.id] || confirming.has(signal.id));
    for (const signal of signals) {
      signal.row.inert = Boolean(state[signal.id]);
      if (signal !== leaving) signal.row.hidden = !visible.includes(signal);
    }
    expand(visible.includes(active) ? active : visible.find(signal => !state[signal.id]), animate && !leaving, leaving);
    updateSummary(animate);
    empty.hidden = visible.length > 0;
    updateBadges();
  }

  function updateSummary(animate) {
    const pending = signals.filter(({ row }) => element.contains(row) && !row.hidden && !row.inert);
    const count = String(pending.length);
    if (counter.textContent !== count) {
      counter.textContent = count;
      counter.setAttribute('aria-label', 'Сигналов в очереди: ' + count);
      counterMotion?.cancel();
      counterMotion = animate ? play(counter, [
        { transform: 'translateY(-2px)' },
        { transform: 'translateY(1px) scale(1.075)', offset: .4 },
        { transform: 'none' },
      ], 'badge') : null;
    }
    const priced = pending.filter(({ row }) => row.hasAttribute('data-savings-cents'));
    const cents = priced.reduce((total, { row }) => total + Number(row.dataset.savingsCents), 0);
    savings.hidden = !priced.length;
    savingsValue.textContent = '≈' + rubles.format(Math.round(cents / 100)) + ' ₽ за период';
  }

  function updateBadges() {
    for (const badge of branchBadges()) {
      const work = state[badge.dataset.branchSignal];
      badge.classList.toggle('lime', Boolean(work?.href));
      badge.classList.toggle('danger', !work?.href);
      const text = work?.href ? 'Ждёт проверки' : badge.dataset.alertText;
      if (badge.textContent !== text) badge.textContent = text;
    }
  }

  function showReviewedBranch(signal) {
    if (!branches || !state[signal.id]?.href || branchBadges().some(node => node.dataset.branchSignal === signal.id)) return;
    const row = signal.row.querySelector('[data-reviewed-branch]')?.content.firstElementChild?.cloneNode(true);
    if (!row) return;
    const sameSite = [...branches.rows].find(item => item.dataset.branchSite === row.dataset.branchSite);
    (sameSite ?? branches.lastElementChild)?.remove();
    branches.prepend(row);
    initSparks(row);
  }

  function reflectScheduledWork(signal, animate) {
    const update = () => {
      showReviewedBranch(signal);
      updateBadges();
    };
    if (animate && branches) moveLayout([...branches.rows], update, 'triage');
    else update();
    if (!animate) return;
    const badge = branchBadges().find(node => node.dataset.branchSignal === signal.id);
    if (badge) play(badge, [
      { transform: 'scale(1)' }, { transform: 'scale(1.09)', offset: .42 }, { transform: 'scale(1)' },
    ], 'triage');
  }

  function restore(ids, animate) {
    finishExit?.();
    for (const id of ids) delete state[id];
    store();
    receipt.hidden = true;
    active = signals.find(signal => signal.id === ids[0]);
    sync(animate);
    active?.toggle.focus({ preventScroll: true });
  }

  function collapse(signal, showReceipt) {
    const { row } = signal;
    const siblings = visibleRows(signal);
    const cardSurfaces = siblings.map(node => node.querySelector('[data-motion-surface]'));
    const origin = element.getBoundingClientRect();
    const bounds = row.getBoundingClientRect();
    let receiptAction;
    // The exit frees the slot after confirmation, while siblings glide into its place.
    const shifts = moveLayout([...siblings, ...cardSurfaces, footer, surface], () => {
      row.classList.add('is-leaving');
      row.style.top = bounds.top - origin.top + 'px';
      row.style.left = bounds.left - origin.left + 'px';
      row.style.width = bounds.width + 'px';
      sync(true, signal);
      receiptAction = showReceipt();
    }, 'triage', true);
    const outgoing = play(row, [
      { transform: 'none', opacity: 1, clipPath: 'inset(-4px -8px -4px)' },
      { opacity: 1, offset: .34 },
      { transform: 'translateY(-6px)', opacity: 0, clipPath: 'inset(-4px -8px 100%)' },
    ], 'panel-exit', { fill: 'both' });
    for (const notice of [receipt, empty].filter(node => !node.hidden)) {
      play(notice, [{ opacity: 0, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }], 'triage');
    }
    const cleanup = () => {
      if (finishExit !== cleanup) return;
      finishExit = null;
      row.hidden = true;
      row.classList.remove('is-leaving', 'is-active');
      signal.toggle.setAttribute('aria-expanded', 'false');
      expandPanels([{ panel: signal.body, open: false }], false);
      row.style.removeProperty('top');
      row.style.removeProperty('left');
      row.style.removeProperty('width');
      outgoing?.cancel();
    };
    finishExit = cleanup;
    Promise.all([outgoing, ...shifts].map(settled)).then(cleanup);
    return receiptAction;
  }

  function dismiss(id, action, animate = true) {
    const signal = signals.find(item => item.id === id);
    if (!signal || state[id]) return;
    state[id] = action;
    store();
    if (!element.isConnected) return;
    const { row, toggle } = signal;
    const hadFocus = row.contains(document.activeElement);
    if (hadFocus) element.focus({ preventScroll: true });
    const href = action.href;
    const name = toggle.querySelector('strong').textContent.trim();
    const branch = name.includes('№') ? name : `${name} (${row.dataset.queueSiteCode})`;
    const showReceipt = () => openReceipt(href ? `${branch} — проверка запланирована` : 'Сигнал отложен.', href,
      event => restore([id], event.detail > 0));
    const moves = () => animate && !reducedMotion.matches && typeof row.animate === 'function';
    const finish = () => {
      confirming.delete(id);
      row.classList.remove('is-confirmed');
      if (!element.isConnected) return;
      finishExit?.();
      let receiptAction;
      if (moves()) receiptAction = collapse(signal, showReceipt);
      else {
        sync();
        receiptAction = showReceipt();
      }
      if (hadFocus && document.activeElement === element) {
        (active && !state[active.id] ? active.toggle : receiptAction).focus({ preventScroll: true });
      }
    };
    if (href) reflectScheduledWork(signal, moves());
    if (href && moves()) {
      confirming.add(id);
      row.inert = true;
      row.classList.add('is-confirmed');
      const badge = toggle.querySelector('.flag');
      badge.classList.replace('danger', 'lime');
      badge.textContent = 'Ждёт проверки';
      updateSummary(true);
      setTimeout(finish, duration('confirm'));
    } else {
      finish();
    }
  }

  element.tabIndex = 0;
  sync();
  const deferred = signals.filter(signal => state[signal.id]?.deferred).map(signal => signal.id);
  if (deferred.length) openReceipt('Есть отложенные сигналы.', null, event => restore(deferred, event.detail > 0));
  for (const signal of signals) {
    signal.toggle.addEventListener('click', () => {
      if (!state[signal.id] && active !== signal) expand(signal, true, signals.find(item => item.row.classList.contains('is-leaving')));
    });
    signal.defer?.addEventListener('click', event => dismiss(signal.id, { deferred: true }, event.detail > 0));
  }
  element.addEventListener('keydown', event => {
    if (!active || state[active.id] || event.repeat || document.querySelector('dialog[open]')) return;
    if (event.key === 'Escape' && active.defer) {
      event.preventDefault();
      dismiss(active.id, { deferred: true }, false);
    } else if (event.key === 'Enter' && event.target === element && active.plan) {
      event.preventDefault();
      active.plan.click();
    }
  });
  return { element, dismiss };
}
