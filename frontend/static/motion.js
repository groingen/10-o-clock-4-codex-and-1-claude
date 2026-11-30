export const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

const tokens = getComputedStyle(document.documentElement);
const panels = new WeakMap();
const indicators = new WeakMap();
const layoutMotions = new WeakMap();
const disclosures = new WeakSet();
const activeControl = '[aria-current="true"], [aria-selected="true"], [aria-pressed="true"]';
const running = new Set();

export const duration = name => Number.parseFloat(tokens.getPropertyValue('--motion-' + name)) || 0;

export function play(element, frames, name, options = {}) {
  if (reducedMotion.matches || !element.animate) return null;
  const easing = tokens.getPropertyValue('--ease-smooth-out').trim();
  const animation = element.animate(frames, { duration: duration(name), easing, ...options });
  running.add(animation);
  settled(animation).then(() => running.delete(animation));
  return animation;
}

export const settled = animation => animation?.finished.catch(() => {}) ?? Promise.resolve();

reducedMotion.addEventListener('change', () => {
  if (reducedMotion.matches) for (const animation of running) animation.cancel();
});

export function slidePill(group, target = group.querySelector(activeControl), animate = true) {
  if (!target) return;
  let pill = group.querySelector('.sliding-pill');
  const before = animate && !reducedMotion.matches && pill ? pill.getBoundingClientRect() : null;
  const { offsetLeft: left, offsetTop: top, offsetWidth: width, offsetHeight: height } = target;
  const groupRect = before && group.getBoundingClientRect();
  const x = before && before.left - (groupRect.left + group.clientLeft + left - group.scrollLeft);
  const y = before && before.top - (groupRect.top + group.clientTop + top - group.scrollTop);
  if (!pill) {
    pill = document.createElement('span');
    pill.className = 'sliding-pill';
    pill.setAttribute('aria-hidden', 'true');
    group.prepend(pill);
    group.dataset.pills = '';
  }
  indicators.get(pill)?.cancel();
  indicators.delete(pill);
  pill.style.left = left + 'px';
  pill.style.top = top + 'px';
  pill.style.width = width + 'px';
  pill.style.height = height + 'px';
  if (!before || !width || !height) return;
  if (Math.abs(x) + Math.abs(y) + Math.abs(before.width - width) + Math.abs(before.height - height) < .5) return;
  const motion = play(pill, [
    { transform: `translate3d(${x}px, ${y}px, 0) scale(${before.width / width}, ${before.height / height})` },
    { transform: 'none' },
  ], 'indicator');
  if (motion) {
    indicators.set(pill, motion);
    settled(motion).then(() => { if (indicators.get(pill) === motion) indicators.delete(pill); });
  }
}

export const currentNumber = element => element.dataset.rollFinal ?? element.textContent.trim();

export function rollNumber(element, previous, next) {
  element.textContent = next;
  element.dataset.rollFinal = next;
  if (previous === undefined || previous === next || reducedMotion.matches || !element.animate) return;

  const slot = document.createElement('span');
  slot.className = 'roll-window';
  const incoming = document.createElement('span');
  incoming.textContent = next;
  const outgoing = document.createElement('span');
  outgoing.textContent = previous;
  outgoing.setAttribute('aria-hidden', 'true');
  slot.append(incoming, outgoing);
  element.replaceChildren(slot);

  const motion = play(incoming, [
    { opacity: 0, transform: 'translateY(62%)' },
    { opacity: 1, transform: 'translateY(0)' },
  ], 'roll');
  play(outgoing, [
    { opacity: 1, transform: 'translateY(0)' },
    { opacity: 0, transform: 'translateY(-70%)' },
  ], 'roll-exit', { fill: 'forwards' });
  settled(motion).then(() => {
    if (slot.parentElement === element) element.textContent = next;
  });
}

export function moveLayout(nodes, update, timing, revealGrowth = false) {
  const items = [...new Set(nodes)].map(node => ({ node, before: node.getBoundingClientRect() }));
  for (const { node } of items) layoutMotions.get(node)?.cancel();
  update();
  for (const item of items) item.after = item.node.getBoundingClientRect();
  return items.flatMap(({ node, before, after }) => {
    if (!before.height || !after.height) return [];
    const dy = before.top - after.top;
    const growth = after.height - before.height;
    const surface = node.hasAttribute('data-motion-surface');
    const clip = revealGrowth && growth > 1 && !surface;
    if (surface ? Math.abs(growth) < 1 : Math.abs(dy) < .5 && !clip) return [];
    const from = { transform: surface ? `scaleY(${before.height / after.height})` : `translateY(${dy}px)` };
    const to = { transform: 'none' };
    if (clip) {
      from.clipPath = `inset(-4px -8px ${growth - 4}px)`;
      to.clipPath = 'inset(-4px -8px -4px)';
    }
    const animation = play(node, [from, to], timing);
    if (!animation) return [];
    layoutMotions.set(node, animation);
    settled(animation).then(() => {
      if (layoutMotions.get(node) === animation) layoutMotions.delete(node);
    });
    return [animation];
  });
}

function resetPanel(panel, open, details) {
  panel.hidden = panel.inert = !open;
  panel.classList.remove('is-panel-exiting');
  panel.style.removeProperty('--panel-top');
  if (details) details.open = open;
}

export function expandPanels(changes, animate, siblings = []) {
  if (!changes.length) return;
  if (!animate || reducedMotion.matches || !Element.prototype.animate) {
    for (const { panel, open, details } of changes) {
      panels.get(panel)?.cancel();
      panels.delete(panel);
      resetPanel(panel, open, details);
    }
    return;
  }

  const states = changes.map(change => {
    const { panel, open } = change;
    const visible = !panel.hidden;
    const style = visible && panels.has(panel) ? getComputedStyle(panel) : null;
    const clipPath = style?.clipPath;
    return {
      ...change, visible, top: visible && !open ? panel.offsetTop : 0,
      from: { opacity: style ? Number(style.opacity) : Number(visible),
        clipPath: clipPath && clipPath !== 'none' ? clipPath : visible ? 'inset(0)' : 'inset(0 0 100%)' },
    };
  });
  const surfaces = changes.flatMap(({ panel }) =>
    [panel.closest('.queue-card'), panel.closest('.queue-panel')].filter(Boolean)
      .map(parent => parent.querySelector(':scope > [data-motion-surface]')).filter(Boolean));
  const timing = states.some(({ open }) => open) ? 'panel' : 'panel-exit';
  // Move the content into or out of flow once. Reveal it and glide the affected siblings in parallel.
  moveLayout([...siblings, ...surfaces], () => {
    for (const { panel, open, details, visible, top } of states) {
      panels.get(panel)?.cancel();
      panels.delete(panel);
      if (open || !visible) resetPanel(panel, open, details);
      else {
        panel.inert = true;
        panel.style.setProperty('--panel-top', top + 'px');
        panel.classList.add('is-panel-exiting');
      }
    }
  }, timing);
  for (const { panel, open, details, visible, from } of states) {
    if (!open && !visible) continue;
    const animation = play(panel, [from, { opacity: Number(open), clipPath: open ? 'inset(0)' : 'inset(0 0 100%)' }],
      open ? 'panel' : 'panel-exit', { fill: 'both' });
    panels.set(panel, animation);
    settled(animation).then(() => {
      if (panels.get(panel) !== animation) return;
      resetPanel(panel, open, details);
      panels.delete(panel);
      animation?.cancel();
    });
  }
}

function followingSiblings(element, boundary) {
  const siblings = [];
  for (let node = element; node && node !== boundary; node = node.parentElement) {
    for (let sibling = node.nextElementSibling; sibling; sibling = sibling.nextElementSibling) {
      if (!sibling.hidden) siblings.push(sibling);
    }
  }
  return siblings;
}

export function initDisclosures(root) {
  for (const details of root.querySelectorAll('[data-motion-disclosure]')) {
    if (disclosures.has(details)) continue;
    disclosures.add(details);
    const summary = details.querySelector('summary');
    const body = details.querySelector('.disclosure-body');
    summary.setAttribute('aria-expanded', String(details.open));
    body.hidden = !details.open;
    summary.addEventListener('click', event => {
      event.preventDefault();
      const open = summary.getAttribute('aria-expanded') !== 'true';
      summary.setAttribute('aria-expanded', String(open));
      expandPanels([{ panel: body, open, details }], true,
        followingSiblings(details, details.closest('.queue-panel, .main-area')));
    });
  }
}

export class FloatingTooltip {
  constructor(element) {
    this.element = element;
    element.classList.add('floating-tooltip');
    element.setAttribute('aria-hidden', 'true');
    document.body.append(element);
  }

  show(position, immediate = false) {
    clearTimeout(this.exitTimer);
    const tip = this.element;
    if (tip.hidden) {
      tip.classList.add('is-placing');
      tip.hidden = false;
    }
    const [x, y, origin = 'center bottom'] = position(tip.offsetWidth, tip.offsetHeight);
    tip.style.setProperty('--tooltip-x', x + 'px');
    tip.style.setProperty('--tooltip-y', y + 'px');
    tip.style.setProperty('--tooltip-origin', origin);

    if (tip.classList.contains('is-placing')) {
      void tip.offsetWidth;
      tip.classList.remove('is-placing');
    }
    if (tip.classList.contains('is-visible')) return;
    if (immediate || reducedMotion.matches || this.exiting) {
      clearTimeout(this.enterTimer);
      this.enterTimer = null;
      tip.classList.add('is-visible');
    } else if (!this.enterTimer) {
      this.enterTimer = setTimeout(() => {
        this.enterTimer = null;
        tip.classList.add('is-visible');
      }, duration('tooltip-delay'));
    }
    this.exiting = false;
  }

  hide(immediate = false) {
    clearTimeout(this.enterTimer);
    clearTimeout(this.exitTimer);
    this.enterTimer = null;
    const tip = this.element;
    const wasVisible = tip.classList.contains('is-visible') || this.exiting;
    tip.classList.remove('is-visible');
    this.exiting = wasVisible && !immediate && !reducedMotion.matches;
    if (this.exiting) {
      this.exitTimer = setTimeout(() => {
        tip.hidden = true;
        this.exiting = false;
      }, duration('tooltip-exit'));
    } else {
      tip.hidden = true;
    }
  }
}
