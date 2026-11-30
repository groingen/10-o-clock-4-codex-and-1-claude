import { play, reducedMotion, settled } from './motion.js';

const initialized = new WeakSet();
const refreshField = new WeakMap();
const closers = new WeakMap();

export function initMonthPickers(root) {
  for (const picker of root.querySelectorAll('[data-month-picker]')) {
    if (initialized.has(picker)) continue;
    initialized.add(picker);
    bindMonthPicker(picker);
  }
}

export function refreshMonthFields(form) {
  for (const input of form.querySelectorAll('[data-month-value]')) refreshField.get(input)?.();
}

export function closeFilterPopover(disclosure) {
  const close = closers.get(disclosure);
  if (close) close();
  else disclosure.open = false;
}

function bindMonthPicker(picker) {
  const trigger = picker.querySelector('summary');
  const popover = picker.querySelector('.month-popover');
  if (popover.showPopover) popover.setAttribute('popover', 'manual');
  const display = picker.querySelector('[data-month-text]');
  const grid = picker.querySelector('.month-grid');
  const months = [...grid.querySelectorAll('[data-month-number]')];
  const yearLabel = picker.querySelector('[data-month-year]');
  const arrows = [...picker.querySelectorAll('[data-month-step]')];
  const field = picker.closest('.month-field');
  const input = field?.querySelector('[data-month-value]');
  const error = field?.querySelector('[data-month-error]');
  const { currentMonth, minYear, maxYear } = picker.dataset;
  const first = Number(minYear);
  const last = Number(maxYear);
  let selected = picker.dataset.selectedMonth;
  let year = Number((selected || currentMonth).slice(0, 4));
  let motion;
  let closing = false;

  const monthFor = option => `${year}-${option.dataset.monthNumber}`;
  const chosenMonth = () => months.find(option => monthFor(option) === selected)
    ?? months.find(option => monthFor(option) === currentMonth) ?? months[0];

  function activate(option, focus = false) {
    for (const month of months) month.tabIndex = month === option ? 0 : -1;
    if (focus) option.focus({ preventScroll: true });
  }

  const tucked = () => ({ transform: `translateY(${popover.classList.contains('opens-up') ? 4 : -4}px) scale(.96)` });
  const pose = () => ({ transform: getComputedStyle(popover).transform });
  function enter() {
    const from = closing ? pose() : tucked();
    motion?.cancel();
    closing = false;
    picker.removeAttribute('data-closing');
    popover.inert = false;
    trigger.setAttribute('aria-expanded', 'true');
    motion = play(popover, [from, { transform: 'none' }], 'menu');
  }
  function close() {
    if (!picker.open || closing) return;
    const finish = () => {
      if (popover.hasAttribute('popover') && popover.matches(':popover-open')) popover.hidePopover();
      picker.open = false;
      popover.inert = false;
      picker.removeAttribute('data-closing');
      motion?.cancel();
      motion = null;
      closing = false;
    };
    trigger.setAttribute('aria-expanded', 'false');
    if (reducedMotion.matches || !popover.animate) {
      finish();
      return;
    }
    const from = pose();
    motion?.cancel();
    closing = true;
    picker.setAttribute('data-closing', '');
    popover.inert = true;
    const exit = play(popover, [from, tucked()], 'menu-exit', { fill: 'both' });
    motion = exit;
    settled(exit).then(() => { if (motion === exit) finish(); });
  }
  function open() {
    if (closing) enter();
    else picker.open = true;
  }
  closers.set(picker, close);
  trigger.setAttribute('aria-expanded', String(picker.open));
  trigger.addEventListener('click', event => {
    if (!picker.open) return;
    event.preventDefault();
    if (closing) enter();
    else close();
  });

  function renderYear() {
    yearLabel.textContent = String(year);
    for (const arrow of arrows) arrow.disabled = Number(arrow.dataset.monthStep) < 0 ? year <= first : year >= last;
    for (const option of months) {
      const month = monthFor(option);
      const chosen = month === selected;
      const current = month === currentMonth;
      option.toggleAttribute('data-selected-month', chosen);
      option.setAttribute('aria-label', `${option.dataset.monthName} ${year}`);
      if (current || (chosen && !input)) option.setAttribute('aria-current', current ? 'date' : 'true');
      else option.removeAttribute('aria-current');
      if (input) option.setAttribute('aria-pressed', String(chosen));
      else {
        const href = new URL(option.href, location.href);
        href.searchParams.set('month', month);
        option.href = href.href;
      }
    }
    activate(chosenMonth());
  }

  function syncField() {
    const value = input.value;
    const yearValue = Number(value.slice(0, 4));
    selected = /^\d{4}-(0[1-9]|1[0-2])$/.test(value) && yearValue >= first && yearValue <= last ? value : '';
    picker.dataset.selectedMonth = selected;
    const label = selected ? `${months[Number(selected.slice(5)) - 1].dataset.monthName} ${yearValue}` : 'Выберите месяц';
    display.textContent = label;
    trigger.setAttribute('aria-label', `${trigger.dataset.monthLabel}, ${label}`);
    trigger.removeAttribute('aria-invalid');
    trigger.removeAttribute('aria-describedby');
    error.hidden = true;
    year = Number((selected || currentMonth).slice(0, 4));
    renderYear();
  }

  if (input) {
    input.classList.add('visually-hidden');
    input.tabIndex = -1;
    input.setAttribute('aria-hidden', 'true');
    picker.hidden = false;
    refreshField.set(input, syncField);
    syncField();
    field.querySelector('label')?.addEventListener('click', event => {
      event.preventDefault();
      trigger.focus();
      open();
    });
    input.addEventListener('change', syncField);
    input.addEventListener('invalid', event => {
      event.preventDefault();
      trigger.setAttribute('aria-invalid', 'true');
      trigger.setAttribute('aria-describedby', error.id);
      error.hidden = false;
      trigger.focus();
      open();
    });
    grid.addEventListener('click', event => {
      const option = event.target.closest('[data-month-number]');
      if (!option) return;
      const previous = input.value;
      input.value = monthFor(option);
      close();
      trigger.focus({ preventScroll: true });
      if (input.value !== previous) input.dispatchEvent(new Event('change', { bubbles: true }));
    });
  }

  for (const arrow of arrows) {
    arrow.hidden = false;
    arrow.addEventListener('click', () => {
      year += Number(arrow.dataset.monthStep);
      renderYear();
      if (arrow.disabled) activate(chosenMonth(), true);
    });
  }
  picker.addEventListener('toggle', () => {
    if (!picker.open) return;
    enter();
    year = Number((selected || currentMonth).slice(0, 4));
    renderYear();
    activate(chosenMonth(), true);
  });
  grid.addEventListener('keydown', event => {
    const index = months.indexOf(event.target);
    if (index < 0) return;
    const offsets = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -4, ArrowDown: 4 };
    const offset = offsets[event.key];
    if (offset === undefined && event.key !== 'Home' && event.key !== 'End') return;
    event.preventDefault();
    const destination = event.key === 'Home' ? 0 : event.key === 'End' ? months.length - 1
      : (index + offset + months.length) % months.length;
    activate(months[destination], true);
  });
}
