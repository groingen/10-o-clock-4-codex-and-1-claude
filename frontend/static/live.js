import { currentNumber, duration, rollNumber, slidePill } from './motion.js';
import { closeFilterPopover, refreshMonthFields } from './month-picker.js';

export function plainClick(event, link) {
  return !event.defaultPrevented && event.button === 0 && !event.ctrlKey && !event.metaKey &&
    !event.shiftKey && !event.altKey && !link.hasAttribute('download') && (!link.target || link.target === '_self');
}

function pageLoader(prepare, status) {
  let pending;
  const periodKey = () => location.pathname + location.search;
  let rendered = periodKey();
  function cancel() {
    pending?.abort();
    pending = null;
    status.removeAttribute('aria-busy');
  }
  async function load(url, historyAction, { force = false, animate = true } = {}) {
    cancel();
    if (!force && url.pathname + url.search === rendered) return;
    const request = new AbortController();
    pending = request;
    status.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, { signal: request.signal });
      if (!response.ok || new URL(response.url).pathname !== url.pathname) throw new Error('Page unavailable');
      const source = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (request !== pending) return;
      const apply = prepare(source, !historyAction, animate);
      if (!apply) throw new Error('Page fragment unavailable');
      if (historyAction && url.href !== location.href) history[historyAction](null, '', url);
      apply();
      rendered = periodKey();
    } catch {
      if (request === pending) location.assign(url);
    } finally {
      if (request === pending) cancel();
    }
  }
  return { cancel, load };
}

export function bindLiveFilters(form, hydrate) {
  if (!form) return;
  const results = document.querySelector('[data-filter-results]');
  if (!results) return;
  const loader = pageLoader((source, restore) => {
    const next = source.querySelector('[data-filter-results]');
    const nextForm = source.querySelector('[data-auto-filter]');
    if (!next || !nextForm) return;
    return () => {
      if (restore) {
        for (const control of form.elements) {
          const incoming = control.name && nextForm.elements.namedItem(control.name);
          if (incoming && 'value' in control) control.value = incoming.value;
        }
        refreshMonthFields(form);
      }
      results.replaceChildren(...next.childNodes);
      const add = document.querySelector('[data-filter-context]');
      const nextAdd = source.querySelector('[data-filter-context]');
      if (add && nextAdd) add.setAttribute('href', nextAdd.getAttribute('href'));
      syncSidebar(source);
      hydrate(results);
    };
  }, results);
  let searchTimer;
  const submit = historyAction => {
    clearTimeout(searchTimer);
    if (!form.reportValidity()) return;
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form)).toString();
    loader.load(url, historyAction);
  };
  const search = () => {
    loader.cancel();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => submit('replaceState'), duration('filter-delay'));
  };
  form.addEventListener('input', event => {
    if (event.target.type === 'search' && !event.isComposing) search();
  });
  form.addEventListener('compositionend', event => { if (event.target.type === 'search') search(); });
  form.addEventListener('change', event => {
    if (event.target.matches('select, [data-month-value]')) submit('pushState');
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    submit('pushState');
  });
  addEventListener('popstate', () => {
    clearTimeout(searchTimer);
    loader.load(new URL(location.href), null);
  });
  return () => loader.load(new URL(location.href), null, { force: true });
}

function syncSidebar(source) {
  for (const selector of ['.section-nav a', '.resource-nav a', '.brand-row .sidebar-brand']) {
    const incoming = [...source.querySelectorAll(selector)];
    const links = [...document.querySelectorAll(selector)];
    if (links.length !== incoming.length) continue;
    links.forEach((link, index) => {
      link.setAttribute('href', incoming[index].getAttribute('href'));
      if (incoming[index].hasAttribute('aria-current')) link.setAttribute('aria-current', incoming[index].getAttribute('aria-current'));
      else link.removeAttribute('aria-current');
      link.replaceChildren(...incoming[index].childNodes);
    });
  }
  const currentSearch = document.querySelector('[data-search-index]');
  const nextSearch = source.querySelector('[data-search-index]');
  if (currentSearch && nextSearch) currentSearch.textContent = nextSearch.textContent;
}

export function bindLiveReports(main, chart, hydrate) {
  if (!main || !chart) return;
  const toolbar = main.querySelector('[data-report-toolbar]');
  const segments = toolbar.querySelector('.resource-segments');
  const resource = link => new URL(link.getAttribute('href'), location.href).searchParams.get('resource');
  const loader = pageLoader((source, _restore, animate) => {
    const incoming = source.querySelector('[data-live-report]');
    const nextToolbar = incoming?.querySelector('[data-report-toolbar]');
    const nextChart = incoming?.querySelector('[data-telemetry]');
    if (!nextToolbar || !nextChart) return;
    const nextSegments = nextToolbar.querySelector('.resource-segments');
    const segmentLinks = [...segments.querySelectorAll('a')];
    const newLinks = [...nextSegments.querySelectorAll('a')];
    if (segmentLinks.length !== newLinks.length || segmentLinks.some((link, index) => resource(link) !== resource(newLinks[index]))) return;
    const parts = new Map([...incoming.querySelectorAll('[data-report-part]')].map(node => [node.dataset.reportPart, node]));
    const currentParts = [...main.querySelectorAll('[data-report-part]')];
    if (currentParts.length !== parts.size || currentParts.some(node => !parts.has(node.dataset.reportPart))) return;
    const chartData = JSON.parse(nextChart.querySelector('[data-telemetry-input]').textContent);
    return () => {
      const tab = main.querySelector('.branch-tabs [aria-selected="true"]')?.id;
      const oldTriage = main.querySelector('[data-triage]');
      const newTriage = incoming.querySelector('[data-triage]');
      const signal = oldTriage?.dataset.period === newTriage?.dataset.period
        ? oldTriage?.querySelector('.queue-item.is-active')?.dataset.queueItem : undefined;
      const values = new Map([...main.querySelectorAll('[data-roll]')].map(node => [node.dataset.roll, currentNumber(node)]));
      const oldDisclosures = [...toolbar.querySelectorAll('details')];
      const focusIndex = oldDisclosures.findIndex(popover => popover.contains(document.activeElement));
      segmentLinks.forEach((link, index) => {
        link.setAttribute('href', newLinks[index].getAttribute('href'));
        if (newLinks[index].hasAttribute('aria-current')) link.setAttribute('aria-current', 'true');
        else link.removeAttribute('aria-current');
      });
      slidePill(segments, undefined, animate);
      [...toolbar.children].filter(node => node !== segments).forEach(node => node.remove());
      toolbar.append(...[...nextToolbar.children].filter(node => node !== nextSegments));
      if (focusIndex >= 0) toolbar.querySelectorAll('summary')[focusIndex]?.focus({ preventScroll: true });
      for (const part of currentParts) part.replaceWith(parts.get(part.dataset.reportPart));
      if (oldTriage && newTriage) oldTriage.dataset.period = newTriage.dataset.period;
      syncSidebar(source);
      chart.update(chartData, nextChart, animate);
      hydrate(main, { tab, signal });
      for (const node of main.querySelectorAll('[data-roll]')) {
        rollNumber(node, animate ? values.get(node.dataset.roll) : undefined, node.textContent.trim());
      }
    };
  }, main);

  document.addEventListener('click', event => {
    const link = event.target.closest('.resource-segments a, .filter-popover a, .resource-nav a, .resource-summary a');
    if (!link || !plainClick(event, link) || !link.closest('[data-report-toolbar], .resource-nav, .resource-summary')) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || url.pathname !== location.pathname || url.hash) return;
    event.preventDefault();
    const popover = link.closest('[data-filter-popover]');
    if (popover) {
      closeFilterPopover(popover);
      popover.querySelector('summary').focus({ preventScroll: true });
    }
    loader.load(url, 'pushState', { animate: event.detail > 0 });
  });
  addEventListener('popstate', () => {
    loader.load(new URL(location.href), null, { animate: false });
  });
}
