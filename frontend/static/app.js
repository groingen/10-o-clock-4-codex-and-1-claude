import { currentNumber, initDisclosures, play, reducedMotion, rollNumber, settled, slidePill } from './motion.js';
import { bindLiveFilters, bindLiveReports, plainClick } from './live.js';
import { initChart, initSparks } from './telemetry.js';
import { bindTriage } from './triage.js';
import { bindAdvice } from './advice.js';
import { bindReadingForm } from './readings.js';
import { closeFilterPopover, initMonthPickers } from './month-picker.js';

(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const focusable = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), summary, [tabindex="0"]';

  document.documentElement.classList.add('has-js');
  bindAdvice();
  bindReadingForm($('#manual-reading'));
  const toast = $('[data-toast]');
  let toastTimer;
  function notify(text) {
    clearTimeout(toastTimer);
    toast.textContent = text;
    toast.hidden = false;
    toastTimer = setTimeout(() => { toast.hidden = true; }, 4500);
  }

  const frame = $('[data-frame]');
  const sidebar = $('#workspace-menu');
  const workspace = $('.workspace');
  const navToggle = $('[data-nav-toggle]');
  const scrim = $('.nav-scrim');
  const mobile = window.matchMedia('(max-width: 860px)');
  let navOpen = false;

  function syncNav() {
    if (!sidebar) return;
    sidebar.inert = mobile.matches && !navOpen;
    workspace.inert = mobile.matches && navOpen;
    frame.classList.toggle('is-nav-open', mobile.matches && navOpen);
    scrim.hidden = !mobile.matches || !navOpen;
    navToggle.hidden = !mobile.matches;
    navToggle.setAttribute('aria-expanded', String(mobile.matches && navOpen));
  }

  function setNav(open, restore = true) {
    navOpen = open;
    syncNav();
    if (open) $('.sidebar-close', sidebar)?.focus();
    else if (restore && mobile.matches) navToggle?.focus();
  }

  if (sidebar) {
    navToggle.addEventListener('click', () => setNav(true));
    $$('[data-nav-close]').forEach(button => button.addEventListener('click', () => setNav(false)));
    mobile.addEventListener('change', () => { navOpen = false; syncNav(); });
    document.addEventListener('keydown', event => {
      if (!navOpen || !mobile.matches || $('dialog[open]')) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        setNav(false);
      }
      if (event.key !== 'Tab') return;
      const options = $$(focusable, sidebar).filter(node => node.getClientRects().length && node.tabIndex >= 0);
      const first = options[0];
      const last = options.at(-1);
      if (!sidebar.contains(document.activeElement) || (event.shiftKey && document.activeElement === first) ||
          (!event.shiftKey && document.activeElement === last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    });
    syncNav();
  }

  const search = $('#search-dialog');
  const searchInput = $('[data-search-input]', search ?? document);
  const searchResults = $('[data-search-results]', search ?? document);
  const searchStatus = $('[data-search-status]', search ?? document);
  let searchTrigger;
  if (/Mac|iPhone|iPad/.test(navigator.platform)) $$('[data-search-key]').forEach(tag => { tag.textContent = '⌘K'; });

  function openUtility(dialog, trigger) {
    if (dialog.open || $('dialog[open]')) return;
    if (navOpen) setNav(false);
    dialog.showModal();
    if (dialog === search) {
      searchTrigger = mobile.matches ? navToggle : trigger;
      searchInput.focus();
      searchInput.select();
    }
  }

  $$('[data-open-dialog]').forEach(button => button.addEventListener('click', () => {
    openUtility(document.getElementById(button.dataset.openDialog), button);
  }));
  $$('.utility-dialog [data-dialog-close]').forEach(button => button.addEventListener('click', () => button.closest('dialog').close()));
  $$('.utility-dialog').forEach(dialog => dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
  }));
  if (search) {
    const normalize = value => value.toLocaleLowerCase('ru').replaceAll('ё', 'е').replace(/[\s\-–]+/g, ' ').trim();
    document.addEventListener('keydown', event => {
      if ((event.metaKey || event.ctrlKey) && event.code === 'KeyK' && !event.altKey) {
        if ($('dialog[open]') && !search.open) return;
        event.preventDefault();
        if (search.open) search.close();
        else openUtility(search, document.activeElement);
      }
    });
    search.addEventListener('close', () => {
      if (searchTrigger?.isConnected) searchTrigger.focus();
    });
    search.addEventListener('keydown', event => {
      if (event.key === 'Escape') {
        event.preventDefault();
        search.close();
      }
    });
    searchInput.addEventListener('input', () => {
      const terms = normalize(searchInput.value).split(' ').filter(Boolean);
      searchResults.replaceChildren();
      if (!terms.length) {
        searchStatus.textContent = 'Введите название или код отделения.';
        return;
      }
      const items = JSON.parse($('[data-search-index]', search).textContent);
      const scored = items.map(item => ({
        ...item, text: normalize(item.label + ' ' + item.hint),
        leading: normalize(item.hint).startsWith(normalize(searchInput.value)) || normalize(item.label).startsWith(normalize(searchInput.value)),
      })).filter(item => terms.every(term => item.text.includes(term)))
        .sort((a, b) => Number(b.leading) - Number(a.leading)).slice(0, 9);
      searchStatus.textContent = scored.length ? '' : 'Ничего не найдено. Попробуйте другой запрос.';
      for (const item of scored) {
        const li = document.createElement('li');
        const anchor = document.createElement('a');
        const title = document.createElement('strong');
        const hint = document.createElement('small');
        title.textContent = item.label;
        hint.textContent = item.hint;
        anchor.href = item.href;
        anchor.append(title, hint);
        li.append(anchor);
        searchResults.append(li);
      }
    });
    searchInput.addEventListener('keydown', event => {
      const first = $('a', searchResults);
      if (first && event.key === 'ArrowDown') {
        event.preventDefault();
        first.focus();
      }
      if (first && event.key === 'Enter') {
        event.preventDefault();
        first.click();
      }
    });
    searchResults.addEventListener('keydown', event => {
      const links = $$('a', searchResults);
      const index = links.indexOf(document.activeElement);
      if (index < 0 || !['ArrowDown', 'ArrowUp'].includes(event.key)) return;
      event.preventDefault();
      if (index === 0 && event.key === 'ArrowUp') searchInput.focus();
      else links[Math.max(0, Math.min(links.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)))]?.focus();
    });
  }

  function linkAssetChoices(root) {
    const site = $('[data-site-choice]', root);
    const assets = $('[data-asset-choice]', root);
    if (!site || !assets) return;
    const sync = () => {
      for (const option of assets.options) option.hidden = option.disabled = Boolean(option.dataset.site && option.dataset.site !== site.value);
      if (assets.selectedOptions[0]?.disabled) assets.value = '';
    };
    site.addEventListener('change', sync);
    sync();
  }
  linkAssetChoices(document);

  const catalogChoice = $('[data-catalog-kind]');
  if (catalogChoice) {
    const sync = () => {
      for (const field of $$('[data-for-kind]')) {
        field.hidden = field.dataset.forKind !== catalogChoice.value;
        for (const input of $$('input, select', field)) input.disabled = field.hidden;
      }
    };
    catalogChoice.addEventListener('change', sync);
    sync();
  }

  for (const drop of $$('[data-file-drop]')) {
    const input = $('input[type="file"]', drop);
    const message = $('[data-file-status]', drop);
    const sync = () => { message.textContent = input.files[0]?.name || 'Выберите CSV или XLSX'; };
    input.addEventListener('change', sync);
    drop.addEventListener('dragover', event => {
      event.preventDefault();
      drop.classList.add('is-dragging');
    });
    drop.addEventListener('dragleave', event => {
      if (!drop.contains(event.relatedTarget)) drop.classList.remove('is-dragging');
    });
    drop.addEventListener('drop', event => {
      event.preventDefault();
      drop.classList.remove('is-dragging');
      const file = event.dataTransfer.files[0];
      if (!file || !/\.(csv|xlsx)$/i.test(file.name) || event.dataTransfer.files.length !== 1) {
        message.textContent = 'Выберите один файл CSV или XLSX.';
        return;
      }
      input.files = event.dataTransfer.files;
      sync();
    });
  }

  const wiredTabs = new WeakSet();
  function hydrate(root, { tab, signal } = {}) {
    for (const tabs of $$('.branch-tabs', root)) {
      if (wiredTabs.has(tabs)) continue;
      wiredTabs.add(tabs);
      const options = $$('[role="tab"]', tabs);
      const select = (index, animate = true) => {
        options.forEach((option, current) => {
          const active = current === index;
          option.setAttribute('aria-selected', String(active));
          option.tabIndex = active ? 0 : -1;
          document.getElementById(option.getAttribute('aria-controls')).hidden = !active;
        });
        slidePill(tabs, options[index], animate);
      };
      const preferred = options.findIndex(option => option.id === tab || (!tab && option.getAttribute('aria-selected') === 'true'));
      select(Math.max(0, preferred), false);
      options.forEach((option, index) => {
        option.addEventListener('click', event => select(index, event.detail > 0));
        option.addEventListener('keydown', event => {
          const keys = { Home: 0, End: options.length - 1, ArrowLeft: (index - 1 + options.length) % options.length, ArrowRight: (index + 1) % options.length };
          const next = keys[event.key];
          if (next === undefined) return;
          event.preventDefault();
          select(next);
          options[next].focus();
        });
      });
    }
    for (const group of $$('.segments:not([data-pills])', root)) slidePill(group, undefined, false);
    initMonthPickers(root);
    initDisclosures(root);
    initSparks(root);
    const triage = $('[data-triage]', root);
    if (triage && $('[data-queue]', triage) !== queue?.element) queue = bindTriage(triage, signal);
  }

  function refreshPills() {
    for (const group of $$('.segments')) slidePill(group, undefined, false);
  }

  let queue;
  const chart = initChart($('[data-telemetry]'));
  hydrate(document);
  bindLiveReports($('[data-live-report]'), chart, hydrate);
  const refreshFilters = bindLiveFilters($('[data-auto-filter]'), hydrate);
  const introConsumption = $('[data-roll="consumption"]');
  const start = () => {
    refreshPills();
    if (!introConsumption?.isConnected) return;
    const value = currentNumber(introConsumption);
    if (value !== '—') rollNumber(introConsumption, '0', value);
  };
  if (document.fonts.status === 'loaded') start();
  else document.fonts.ready.then(start);
  window.addEventListener('resize', refreshPills);

  function placePopover(disclosure) {
    const panel = $('.filter-popover', disclosure);
    const month = disclosure.matches('[data-month-picker]');
    const topLayer = month && panel.hasAttribute('popover');
    if (topLayer && !panel.matches(':popover-open')) panel.showPopover();
    const anchor = $('summary', disclosure).getBoundingClientRect();
    const width = panel.offsetWidth;
    const edge = document.documentElement.clientWidth - width - 12;
    const left = Math.max(12 - anchor.left, Math.min(0, edge - anchor.left));
    panel.style.right = 'auto';
    const offset = topLayer ? anchor.left : 0;
    panel.style.left = offset + left + 'px';
    const origin = month ? anchor.width / 2 - left : left < 0 ? anchor.width - left : -left;
    panel.style.setProperty('--popover-origin-x', Math.min(width, Math.max(0, origin)) + 'px');
    if (month) {
      const below = innerHeight - anchor.bottom - 20;
      const above = anchor.top - 20;
      const upward = panel.scrollHeight + 2 > below && above > below;
      panel.classList.toggle('opens-up', upward);
      if (topLayer) {
        panel.style.top = upward ? 'auto' : anchor.bottom + 8 + 'px';
        panel.style.bottom = upward ? innerHeight - anchor.top + 8 + 'px' : 'auto';
      }
      panel.style.maxHeight = `${Math.max(40, upward ? above : below)}px`;
      panel.style.setProperty('--popover-origin-y', upward ? 'bottom' : 'top');
    }
  }
  document.addEventListener('toggle', event => {
    const disclosure = event.target;
    if (!disclosure.matches?.('[data-filter-popover][open]')) return;
    for (const other of $$('[data-filter-popover][open]')) if (other !== disclosure) closeFilterPopover(other);
    placePopover(disclosure);
  }, true);
  document.addEventListener('keydown', event => {
    const disclosure = event.target.closest?.('[data-filter-popover][open]');
    if (disclosure && event.key === 'Escape') {
      event.preventDefault();
      closeFilterPopover(disclosure);
      $('summary', disclosure).focus();
    }
  });
  document.addEventListener('pointerdown', event => {
    for (const disclosure of $$('[data-filter-popover][open]')) {
      if (!disclosure.contains(event.target)) closeFilterPopover(disclosure);
    }
  });
  window.addEventListener('resize', () => $$('[data-filter-popover][open]').forEach(placePopover));
  window.addEventListener('scroll', event => {
    const picker = $('[data-month-picker][open]:not([data-closing])');
    if (!picker || (event.target instanceof Node && picker.contains(event.target))) return;
    const anchor = $('summary', picker).getBoundingClientRect();
    if (anchor.bottom <= 0 || anchor.top >= innerHeight) closeFilterPopover(picker);
    else placePopover(picker);
  }, { capture: true, passive: true });

  const roleTrigger = $('[data-role-trigger]');
  const roleMenu = $('#role-popover');
  if (roleTrigger && roleMenu?.showPopover) {
    roleMenu.hidden = false;
    roleTrigger.setAttribute('aria-controls', roleMenu.id);
    roleTrigger.setAttribute('aria-expanded', 'false');
    roleTrigger.setAttribute('role', 'button');

    function positionRoleMenu() {
      if (!roleMenu.matches(':popover-open')) return;
      const anchor = roleTrigger.getBoundingClientRect();
      const width = roleMenu.offsetWidth;
      const height = roleMenu.offsetHeight;
      const left = Math.max(12, Math.min(innerWidth - width - 12, anchor.left));
      const above = anchor.top - height - 7;
      roleMenu.style.left = left + 'px';
      roleMenu.style.top = Math.max(12, above < 12 ? Math.min(innerHeight - height - 12, anchor.bottom + 7) : above) + 'px';
      roleMenu.style.setProperty('--popover-origin-x', Math.max(0, anchor.left - left) + 'px');
      roleMenu.style.setProperty('--popover-origin-y', above >= 12 ? 'bottom' : 'top');
    }
    roleTrigger.addEventListener('click', event => {
      if (!plainClick(event, roleTrigger)) return;
      event.preventDefault();
      if (roleMenu.matches(':popover-open')) roleMenu.hidePopover();
      else {
        roleMenu.showPopover({ source: roleTrigger });
        positionRoleMenu();
      }
    });
    roleTrigger.addEventListener('keydown', event => {
      if (event.key === ' ') {
        event.preventDefault();
        roleTrigger.click();
      } else if (event.key === 'ArrowDown' && roleMenu.matches(':popover-open')) {
        event.preventDefault();
        ($('[aria-current]', roleMenu) || $('button', roleMenu)).focus();
      }
    });
    roleMenu.addEventListener('toggle', () => roleTrigger.setAttribute('aria-expanded', String(roleMenu.matches(':popover-open'))));
    window.addEventListener('resize', positionRoleMenu);
    sidebar?.addEventListener('scroll', positionRoleMenu, { capture: true, passive: true });
  }

  const drawer = $('#work-drawer');
  if (drawer) {
    const body = $('[data-drawer-body]', drawer);
    const context = $('[data-drawer-context]', drawer);
    const close = $('[data-dialog-close]', drawer);
    const title = $('#drawer-title', drawer);
    let pending;
    let version = 0;
    let busy = false;
    let closing = false;
    let entrance;
    let formRequest;
    let outsidePressed = false;

    function message(text, error = false) {
      const block = document.createElement('p');
      block.className = error ? 'notice error' : 'drawer-loading';
      block.setAttribute('role', error ? 'alert' : 'status');
      block.textContent = text;
      return block;
    }

    function loadForm(source) {
      const parsed = new DOMParser().parseFromString(source, 'text/html');
      const form = $('[data-work-form]', parsed);
      if (!form) return false;
      const errors = $$('.main-area .notice.error', parsed);
      body.replaceChildren(...errors, form);
      form.classList.remove('panel');
      linkAssetChoices(form);
      form.addEventListener('submit', submit);
      (errors[0] ? $('input[name="title"]', form) : $('select[name="site_id"]', form))?.focus({ preventScroll: true });
      return true;
    }

    async function open(trigger) {
      if (busy || drawer.open || $('dialog[open]')) return;
      pending = { href: trigger.href, key: trigger.dataset.signalLink, queue, trigger };
      const current = ++version;
      title.textContent = trigger.dataset.context ? 'Запланировать проверку' : 'Запланировать работу';
      context.textContent = trigger.dataset.context || '';
      body.replaceChildren(message('Открываем форму…'));
      const gutter = innerWidth - document.documentElement.clientWidth;
      document.documentElement.style.setProperty('--drawer-gutter', gutter + 'px');
      drawer.showModal();
      entrance = play(drawer, [{ transform: 'translateX(100%)' }, { transform: 'translateX(0)' }], 'drawer');
      const request = new AbortController();
      formRequest = request;
      try {
        const response = await fetch(pending.href, { signal: request.signal });
        const source = await response.text();
        if (current !== version || !drawer.open) return;
        if (response.ok && loadForm(source)) return;
        throw new Error('Form unavailable');
      } catch {
        if (current !== version || !drawer.open) return;
        body.replaceChildren(message('Форма сейчас недоступна.', true));
        const fallback = document.createElement('a');
        fallback.className = 'button secondary';
        fallback.href = pending.href;
        fallback.textContent = 'Открыть форму на отдельной странице';
        body.append(fallback);
      } finally {
        if (formRequest === request) formRequest = undefined;
      }
    }

    async function closeDrawer(saved = false) {
      if (!drawer.open || closing || (busy && !saved)) return;
      closing = true;
      version++;
      formRequest?.abort();
      const trigger = pending?.trigger;
      const moves = !reducedMotion.matches;
      const start = moves ? getComputedStyle(drawer).transform : 'none';
      entrance?.cancel();
      entrance = null;
      const exit = moves ? play(drawer, [{ transform: start }, { transform: 'translateX(100%)' }], 'drawer-exit', { fill: 'both' }) : null;
      if (exit) {
        drawer.classList.add('is-closing');
        await settled(exit);
      }
      drawer.close();
      exit?.cancel();
      drawer.classList.remove('is-closing');
      closing = false;
      pending = null;
      document.documentElement.style.removeProperty('--drawer-gutter');
      trigger?.focus({ preventScroll: true });
    }

    async function submit(event) {
      event.preventDefault();
      if (busy || !pending) return;
      const request = pending;
      const form = event.currentTarget;
      const submitButton = $('[type="submit"]', form);
      busy = true;
      close.disabled = submitButton.disabled = true;
      drawer.setAttribute('aria-busy', 'true');
      submitButton.textContent = 'Сохраняем…';
      $$('.notice.error', body).forEach(error => error.remove());
      try {
        const response = await fetch(form.action, {
          method: 'POST', headers: { 'X-Energy-Drawer': '1' }, body: new URLSearchParams(new FormData(form)),
        });
        if (response.ok && response.headers.get('content-type')?.includes('application/json')) {
          const work = await response.json();
          await closeDrawer(true);
          if (request.key) {
            if (response.status === 201) for (const count of $$('[data-open-works]')) count.textContent = Number(count.textContent) + 1;
            request.queue?.dismiss(request.key, { href: work.href });
          } else {
            if (refreshFilters) await refreshFilters();
            else if (response.status === 201) for (const count of $$('[data-open-works]')) count.textContent = Number(count.textContent) + 1;
            notify('Работа запланирована.');
            const link = document.createElement('a');
            link.href = work.href;
            link.textContent = 'Открыть работу';
            toast.append(' ', link);
          }
        } else if (response.ok && loadForm(await response.text())) {
          // The server has rendered its validation message together with the filled form.
        } else {
          body.prepend(message('Не удалось сохранить работу. Проверьте соединение и попробуйте ещё раз.', true));
        }
      } catch {
        body.prepend(message('Нет ответа от сервера. Проверьте журнал работ перед повторной отправкой.', true));
      } finally {
        busy = false;
        close.disabled = submitButton.disabled = false;
        submitButton.textContent = 'Сохранить работу';
        drawer.removeAttribute('aria-busy');
      }
    }

    document.addEventListener('click', event => {
      const trigger = event.target.closest('a[data-work-drawer]');
      if (!trigger || !plainClick(event, trigger)) return;
      event.preventDefault();
      open(trigger);
    });
    function outside(event) {
      if (event.target !== drawer) return false;
      const rect = drawer.getBoundingClientRect();
      return event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
    }
    close.addEventListener('click', () => closeDrawer());
    drawer.addEventListener('pointerdown', event => { outsidePressed = outside(event); });
    drawer.addEventListener('click', event => {
      if (outsidePressed && outside(event)) closeDrawer();
      outsidePressed = false;
    });
    drawer.addEventListener('cancel', event => {
      event.preventDefault();
      closeDrawer();
    });
  }
})();
