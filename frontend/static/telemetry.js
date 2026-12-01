import { FloatingTooltip, play, reducedMotion, settled, slidePill } from './motion.js';

const svgNamespace = 'http://www.w3.org/2000/svg';
const numbers = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 3 });
const ridgeWhole = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 });
const ridgeDecimal = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
const percentages = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1, signDisplay: 'exceptZero' });
const rubles = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
const shortNumbers = new Intl.NumberFormat('ru-RU', { notation: 'compact', maximumFractionDigits: 1 });
const shortMonths = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
const longMonths = ['Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь', 'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'];
const periodPill = { y: 3, height: 25 };
const anomalyPill = { y: 34, height: 23, clearance: 19 };
const pinHeight = 5;
const pinGap = 6;
let chartSequence = 0;
let sparkTooltip;
let sparkOwner;
const sparkPlots = new WeakSet();
const graphExits = new WeakMap();

/**
 * @typedef {{month: string, value: number|null, baseline: number|null, count: number, cost: number|null, priced: number,
 *   deltaPercent: number|null, anomalyCount: number, anomalyTag?: string|null, peakSite?: string|null, peakPercent?: number|null,
 *   isReference?: boolean, sourceMonth?: string}} Point
 * @typedef {{code: string, name: string, unit: string, points: Point[], seasonal: Point[], monthlyCoverage: boolean}} ResourceStream
 * @typedef {{month: string, total: number, active: string, resourceStreams: ResourceStream[]}} ChartData
 */

function svg(parent, tag, attributes = {}, text) {
  const node = document.createElementNS(svgNamespace, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  parent.append(node);
  return node;
}

function line(parent, x1, y1, x2, y2, className) {
  return svg(parent, 'line', { x1, y1, x2, y2, class: className });
}

function monthLabel(month, short = false) {
  const [year, index] = month.split('-');
  return (short ? shortMonths : longMonths)[Number(index) - 1] + ' ' + year;
}

function quantity(value, unit, formatter = numbers) {
  return value === null ? 'Нет данных' : formatter.format(value) + ' ' + unit;
}

function fitLabels(entries, width) {
  for (const { label, text } of entries) {
    if (label.textContent !== text) label.textContent = text;
  }
  const overflow = entries.filter(({ label }) => label.getComputedTextLength() > width);
  for (const { label, text, compact = text } of overflow) {
    let shortened = compact;
    label.textContent = shortened;
    while (label.getComputedTextLength() > width && shortened.length) {
      shortened = shortened.slice(0, -1).trimEnd();
      label.textContent = shortened + '…';
    }
  }
}

function bounds(points, withReference = true) {
  const observed = points.flatMap(point => withReference ? [point.value, point.baseline] : [point.value])
    .filter(value => value !== null);
  const min = Math.min(0, ...observed);
  const max = Math.max(0, ...observed);
  const rough = (max - min || 1) / 4;
  const magnitude = Math.pow(10, Math.floor(Math.log10(rough)));
  const step = ([1, 2, 2.5, 5, 10].find(value => value * magnitude >= rough) || 10) * magnitude;
  const top = Math.max(Math.ceil(max / step), Math.floor(min / step) + 1);
  const bottom = Math.floor(min / step);
  const ticks = Array.from({ length: top - bottom + 1 }, (_, index) => (bottom + index) * step);
  return { min: bottom * step, max: top * step, ticks };
}

function axisNumber(value) {
  return Math.abs(value) >= 1000 ? shortNumbers.format(value) : numbers.format(value);
}

function axis(root, layout, scale) {
  if (scale) {
    for (const tick of scale.ticks) {
      const top = layout.y(tick);
      line(root, layout.left, top, layout.right, top, tick === 0 ? 'chart-axis' : 'chart-grid');
      svg(root, 'text', { x: layout.left - 8, y: top + 3, 'text-anchor': 'end', class: 'axis-label' },
        axisNumber(tick));
    }
  }
  line(root, layout.left, layout.base, layout.right, layout.base, 'chart-axis');
  const every = layout.step >= 34 ? 2 : layout.step >= 22 ? 3 : 5;
  const labels = [];
  layout.points.forEach((point, index) => {
    const first = index === 0;
    const last = index === layout.points.length - 1;
    const current = index === layout.currentIndex;
    if (!first && !last && !current && !(point.isReference && layout.step >= 29) &&
        (Math.abs(layout.currentIndex - index) < every / 2 || index > layout.points.length - 1 - every || index % every !== 0)) return;
    const [year, month] = point.month.split('-');
    const label = month === '01' && !point.isReference ? 'Янв ' + year.slice(-2) : shortMonths[Number(month) - 1].replace(/^./, char => char.toUpperCase());
    labels.push({ index, label, priority: current ? 0 : first || last ? 1 : 2 });
  });
  const occupied = [];
  const ticks = labels.sort((a, b) => a.priority - b.priority).map(item => ({
    ...item, tick: svg(root, 'text', { y: layout.base + 17, 'text-anchor': 'middle', class: 'axis-label month-tick' }, item.label),
  }));
  const widths = ticks.map(({ tick }) => tick.getComputedTextLength() / 2);
  for (const [position, { index, tick, priority }] of ticks.entries()) {
    const halfWidth = widths[position];
    const x = priority === 0 ? layout.x(index) : Math.max(layout.left + halfWidth, Math.min(layout.right - halfWidth, layout.x(index)));
    const start = x - halfWidth;
    const end = x + halfWidth;
    if (occupied.some(range => start < range.end + 6 && end > range.start - 6)) {
      tick.remove();
    } else {
      tick.setAttribute('x', x);
      occupied.push({ start, end });
    }
  }
}

function riseDelay(index, count) {
  const remaining = 1 - index / Math.max(1, count - 1);
  return `--rise-position: ${(1 - remaining ** 2).toFixed(3)}`;
}

function plotMarks(root, layout, id, padding = 0) {
  const defs = svg(root, 'defs');
  const clip = svg(defs, 'clipPath', { id, clipPathUnits: 'userSpaceOnUse' });
  // Leave room above the scale for the top bevel, and stop the rise at the plot baseline.
  const top = layout.top - 9;
  svg(clip, 'rect', {
    x: layout.left, y: top, width: layout.right - layout.left, height: layout.base - top + padding,
  });
  return svg(root, 'g', { class: 'chart-marks', 'clip-path': `url(#${id})` });
}

function drawDots(root, layout, scale, peaks, id) {
  const marks = plotMarks(root, layout, id, 4);
  const zero = layout.y(0);
  const dot = Math.min(4.05, Math.max(2, layout.step * .18)) * (innerWidth < 480 ? .78 : 1);
  const steps = Math.max(1, Math.round((layout.base - layout.top) / 10));
  const increment = (scale.max - scale.min) / steps;
  return layout.points.map((point, index) => {
    const group = svg(marks, 'g', { class: 'plot-column dot-column' + (point.isReference ? ' seasonal-column' : ''),
      style: riseDelay(index, layout.points.length) });
    const x = layout.x(index);
    if (point.value === null) {
      line(group, x - 2.5, zero - 1, x + 2.5, zero - 1, 'chart-missing');
      return group;
    }
    const measured = layout.y(point.value);
    const count = Math.min(steps, Math.max(point.value === 0 ? 0 : 1, Math.round(Math.abs(point.value) / increment)));
    const sign = point.value < 0 ? -1 : 1;
    let hasRedDot = false;
    for (let item = 1; item <= count; item++) {
      const level = (item === count ? Math.abs(point.value) : item * increment) * sign;
      const excessive = point.anomalyCount && point.baseline !== null && level > point.baseline && point.value > point.baseline;
      const red = excessive || (point.anomalyCount && item === count && !hasRedDot);
      if (red) hasRedDot = true;
      svg(group, 'circle', { cx: x, cy: layout.y(level), r: dot, class: red ? 'dot-excess' : 'dot-fact' });
    }
    if (point.baseline !== null) {
      const expected = layout.y(point.baseline);
      const half = Math.min(layout.step * .36, dot + 2.7);
      line(group, x - half, expected, x + half, expected, 'reference-halo');
      line(group, x - half, expected, x + half, expected, 'reference-mark');
    }
    if (!count) svg(group, 'circle', { cx: x, cy: zero, r: dot * .65, class: point.anomalyCount ? 'dot-excess' : 'dot-fact' });
    if (point.anomalyCount) {
      const fact = Math.min(measured, zero) - dot;
      peaks.set(index, point.baseline === null ? fact : Math.min(fact, layout.y(point.baseline)));
    }
    return group;
  });
}

function drawBars(root, layout, peaks, id) {
  const marks = plotMarks(root, layout, id);
  const zero = layout.y(0);
  const width = Math.min(12, layout.step * .39);
  const depth = Math.min(3.5, layout.step * .14);
  const lift = depth * .75;
  return layout.points.map((point, index) => {
    const group = svg(marks, 'g', { class: 'plot-column spike-column' + (point.isReference ? ' seasonal-column' : index === layout.currentIndex ? ' is-current' : ''),
      style: riseDelay(index, layout.points.length) });
    const x = layout.x(index);
    const expected = point.baseline === null ? null : layout.y(point.baseline);
    if (expected !== null) {
      const half = Math.min(layout.step * .4, (width + depth) / 2 + 3);
      line(group, x - half, expected, x + half, expected, 'bar-reference');
    }
    if (point.value === null) {
      line(group, x - 2.5, zero, x + 2.5, zero, 'chart-missing');
      return group;
    }
    const y = layout.y(point.value);
    const top = Math.min(y, zero);
    const bottom = Math.max(top + 1, y, zero);
    const start = x - (width + depth) / 2;
    const edge = start + width;
    const prism = svg(group, 'g', { class: 'prism-rise', style: `--prism-travel: ${zero - top + lift}px` });
    const solid = svg(prism, 'g', { class: 'bar-solid' });
    svg(solid, 'path', { d: `M${edge} ${top} l${depth} ${-lift} V${bottom - lift} l${-depth} ${lift} Z`, class: 'bar-side' });
    svg(solid, 'rect', { x: start, y: top, width, height: bottom - top, class: 'bar-fact' });
    svg(solid, 'path', { d: `M${start} ${top} l${depth} ${-lift} h${width} l${-depth} ${lift} Z`, class: 'bar-top' });
    if (point.anomalyCount) peaks.set(index, Math.min(top - lift, expected ?? top));
    return group;
  });
}

function drawAnomalies(root, layout, peaks, index) {
  if (!peaks.size) return;
  const markers = svg(root, 'g', { class: 'chart-anomalies', 'pointer-events': 'none' });
  const half = Math.min(3.3, layout.step * .3);
  for (const [month, top] of peaks) {
    const x = layout.x(month);
    svg(markers, 'path', { d: `M${x} ${top - pinGap} l${-half} ${-pinHeight} h${half * 2} Z`, class: 'anomaly-pin' });
  }

  if (!peaks.has(index)) return;
  const point = layout.points[index];
  const tag = point.peakSite && point.peakPercent != null ? `${point.peakSite} ${percentages.format(point.peakPercent)}%`
    : point.anomalyTag ? `${point.anomalyTag} Выше ориентира` : 'Отклонения в отделениях';
  const peakX = layout.x(index);
  const { y, height } = anomalyPill;
  const callout = svg(markers, 'g', { class: 'chart-callout' });
  line(callout, peakX, y + height + 1, peakX, peaks.get(index) - pinGap - pinHeight - 1, 'anomaly-leader');
  const pill = svg(callout, 'rect', { y, height, rx: height / 2, class: 'chart-annotation-pill' });
  const dot = svg(callout, 'circle', { cy: y + height / 2, r: 2.6, class: 'chart-annotation-dot' });
  const label = svg(callout, 'text', { y: y + height / 2, dy: '.35em', class: 'chart-annotation' });
  fitLabels([{ label, text: tag, compact: 'Выше ориентира' }], layout.width - 34);
  const width = Math.ceil(label.getComputedTextLength()) + 26;
  const x = Math.max(4, Math.min(layout.width - width - 4, peakX - width / 2));
  pill.setAttribute('x', x);
  pill.setAttribute('width', width);
  dot.setAttribute('cx', x + 10);
  label.setAttribute('x', x + 18);
}

function curve(points) {
  let path = 'M' + points[0].x + ' ' + points[0].y;
  for (let index = 1; index < points.length; index++) {
    const previous = points[index - 1];
    const current = points[index];
    const mid = (previous.x + current.x) / 2;
    path += ' C' + mid + ' ' + previous.y + ' ' + mid + ' ' + current.y + ' ' + current.x + ' ' + current.y;
  }
  return path;
}

function drawStreams(root, layout, streams, gradient, active) {
  const marks = svg(root, 'g', { class: 'chart-marks ridge-marks' });
  const laneHeight = (layout.base - layout.top) / streams.length;
  line(marks, layout.left - 5, layout.top - 4, layout.left - 5, layout.base, 'chart-grid');
  const names = [];
  const labels = streams.map((stream, lane) => {
    const values = stream.points.map(point => point.value).filter(value => value !== null);
    const minimum = values.length ? Math.min(...values) : 0;
    // A zero baseline keeps the gas base load visible during the heating off-season.
    const min = stream.code === 'gas' && minimum >= 0 ? 0 : minimum * (minimum < 0 ? 1.15 : .85);
    const max = Math.max(min + .01, ...values);
    const y = value => layout.top + lane * laneHeight + laneHeight - 4 - (value - min) * (laneHeight - 8) / (max - min);
    const zero = y(min);
    const row = svg(marks, 'g', {
      class: 'ridge-row' + (stream.code === active ? ' is-selected-resource' : ''),
      style: `${riseDelay(lane, streams.length)}; --ridge-baseline: ${zero}px`,
    });
    const name = svg(row, 'text', { x: 1, y: layout.top + lane * laneHeight + 13, class: 'ridge-label' });
    names.push({ label: name, text: stream.name });
    const value = svg(row, 'text', { x: 1, y: layout.top + lane * laneHeight + 30, class: 'axis-label ridge-value' });
    line(row, layout.left, zero, layout.right, zero, 'chart-grid');
    const sweep = svg(row, 'g', { class: 'ridge-sweep' });
    const series = svg(sweep, 'g', { class: 'ridge-series' });
    const segments = [[]];
    stream.points.forEach((point, index) => {
      if (point.value === null) {
        if (segments.at(-1).length) segments.push([]);
        return;
      }
      segments.at(-1).push({ index, x: layout.x(index), y: y(point.value), alert: point.anomalyCount > 0 });
    });
    for (const segment of segments.filter(points => points.length)) {
      const start = segment[0];
      const last = segment.at(-1);
      const path = curve(segment);
      if (segment.length > 1) {
        svg(series, 'path', { class: 'ridge-area', d: path + ' L' + last.x + ' ' + zero + ' H' + start.x + ' Z',
          fill: 'url(#' + gradient + ')' });
        svg(series, 'path', { d: path, class: 'ridge-curve' });
      } else {
        svg(series, 'circle', { cx: start.x, cy: start.y, r: 2.2, class: 'dot-fact' });
      }
      for (const point of segment.filter(point => point.alert)) {
        const marker = svg(row, 'g', { class: 'ridge-peak' });
        line(marker, point.x, point.y + 3, point.x, zero, 'ridge-alert-stem');
        svg(marker, 'circle', { cx: point.x, cy: point.y, r: 2.7, class: 'dot-excess chart-pin' });
      }
    }
    return value;
  });
  fitLabels(names, layout.left - 11);
  return labels;
}

function ridgeGradient(root, name) {
  const defs = svg(root, 'defs');
  const ridgeId = name + '-ridge';
  const ridge = svg(defs, 'linearGradient', { id: ridgeId, x2: '0%', y2: '100%' });
  svg(ridge, 'stop', { offset: '0%', 'stop-color': '#a7a8aa' });
  svg(ridge, 'stop', { offset: '100%', 'stop-color': '#e1f0e5' });
  return ridgeId;
}

function discardGraph(root) {
  if (!root) return;
  graphExits.get(root)?.cancel();
  graphExits.delete(root);
  root.remove();
}

function animateChart(root, outgoing) {
  if (outgoing) {
    outgoing.classList.add('is-outgoing');
    outgoing.setAttribute('aria-hidden', 'true');
    // Freeze any interrupted entrance. Only marks dissolve beneath the new frame.
    [...outgoing.children].filter(node => !node.matches('defs, .chart-marks')).forEach(node => node.remove());
    outgoing.querySelectorAll('text, .chart-grid, .ridge-peak').forEach(node => node.remove());
    const exit = play(outgoing, [{ opacity: 1 }, { opacity: 0 }], 'chart-exit', { fill: 'both' });
    if (exit) graphExits.set(outgoing, exit);
    settled(exit).then(() => discardGraph(outgoing));
  }
  const finalMark = root.querySelector('.chart-anomalies') ??
    [...root.querySelectorAll('.dot-column, .prism-rise, .ridge-series')].at(-1);
  if (!finalMark) return;
  const settle = () => {
    finalMark.removeEventListener('animationend', settle);
    finalMark.removeEventListener('animationcancel', settle);
    if (!root.classList.contains('is-outgoing')) root.classList.remove('is-entering');
  };
  finalMark.addEventListener('animationend', settle);
  finalMark.addEventListener('animationcancel', settle);
  root.classList.add('is-entering');
}

class TelemetryChart {
  constructor(container, data) {
    this.container = container;
    this.overview = Boolean(container.closest('.hero-panel'));
    /** @type {ChartData} */
    this.data = data;
    this.stream = data.resourceStreams.find(item => item.code === data.active);
    this.figure = container.querySelector('[data-figure]');
    this.slider = container.querySelector('[data-period-slider]');
    this.tooltip = new FloatingTooltip(container.querySelector('[data-tooltip]'));
    this.coverageNote = container.querySelector('[data-chart-coverage]');
    this.detail = container.querySelector('[data-chart-detail]');
    this.detailDefault = this.detail.getAttribute('href');
    this.detailDestination = new URL(this.detail.dataset.chartDestination, location.href);
    this.modes = [...container.querySelectorAll('[data-chart-mode]')];
    this.mode = 'dots';
    this.container.dataset.chartView = this.mode;
    this.selected = this.stream.points.length - 1;
    this.current = this.selected;
    this.slider.max = String(this.selected);
    this.slider.value = String(this.selected);
    this.modes.forEach(button => button.addEventListener('click', event => this.setMode(button.dataset.chartMode, event.detail > 0)));
    this.figure.addEventListener('pointermove', event => {
      if (event.pointerType !== 'touch' && this.layout) this.inspect(this.pointAt(event), true);
    });
    this.figure.addEventListener('pointerleave', () => this.inspect(this.selected, document.activeElement === this.slider));
    this.figure.addEventListener('click', event => {
      if (this.layout) this.select(this.pointAt(event));
    });
    this.slider.addEventListener('input', () => this.select(Number(this.slider.value)));
    this.slider.addEventListener('focus', () => this.inspect(this.selected, true, true));
    this.slider.addEventListener('blur', () => this.inspect(this.selected, false));
    this.slider.addEventListener('keydown', event => {
      if (event.key === 'Escape' && this.inspecting) {
        event.stopPropagation();
        this.inspect(this.selected, false);
      }
    });
    window.addEventListener('scroll', () => {
      if (this.inspecting) this.inspect(this.selected, false);
    }, { capture: true, passive: true });
    const start = () => {
      this.ready = true;
      this.render(this.overview ? 'initial' : undefined);
    };
    if (document.fonts.status === 'loaded') start();
    else document.fonts.ready.then(start);
    if ('ResizeObserver' in window) {
      new ResizeObserver(() => this.render()).observe(this.figure);
    } else {
      window.addEventListener('resize', () => this.render());
    }
  }

  setMode(mode, animate) {
    if (this.mode === mode) return;
    this.mode = mode;
    this.container.dataset.chartView = mode;
    for (const button of this.modes) button.setAttribute('aria-pressed', String(button.dataset.chartMode === mode));
    this.render('mode', animate);
    slidePill(this.container.querySelector('.chart-segments'), undefined, animate);
  }

  update(data, source, animate) {
    this.data = data;
    this.stream = data.resourceStreams.find(item => item.code === data.active);
    this.selected = this.stream.points.length - 1;
    const detail = source.querySelector('[data-chart-detail]');
    this.detailDefault = detail.getAttribute('href');
    this.detailDestination = new URL(detail.dataset.chartDestination, location.href);
    this.container.querySelector('[data-telemetry-input]').textContent = source.querySelector('[data-telemetry-input]').textContent;
    const laneHeight = source.querySelector('[data-plot]').style.getPropertyValue('--lane-plot-height');
    this.figure.parentElement.style.setProperty('--lane-plot-height', laneHeight);
    this.render('data', animate);
  }

  render(change, animate = true) {
    if (!this.ready || !this.stream) return;
    const ridge = this.mode === 'ridge';
    this.coverageNote.hidden = ridge
      ? !this.data.resourceStreams.some(stream => stream.monthlyCoverage)
      : !this.stream.monthlyCoverage;
    const width = this.figure.clientWidth;
    const height = this.figure.clientHeight;
    if (!width || !height) return;
    if (!change && this.layout?.width === width && this.layout?.height === height) return;
    const currentIndex = this.stream.points.length - 1;
    const points = ridge ? this.stream.points : [...this.stream.points, ...this.stream.seasonal];
    const peakIndex = ridge ? -1 : points.reduce((best, point, index) =>
      point.anomalyCount && point.value !== null && (best < 0 || point.value > points[best].value) ? index : best, -1);
    this.selected = Math.min(this.selected, points.length - 1);
    this.slider.max = String(points.length - 1);
    const scale = bounds(points);
    const tickWidth = Math.ceil(Math.max(...scale.ticks.map(value => axisNumber(value).length)) * 7) + 9;
    const left = ridge ? Math.min(170, Math.max(126, Math.floor(width * .28)), Math.floor(width * .5)) : Math.max(37, tickWidth);
    const right = width - 9;
    const base = height - 24;
    const top = ridge ? 14 : peakIndex < 0 ? 42 : anomalyPill.y + anomalyPill.height + anomalyPill.clearance;
    const step = (right - left) / points.length;
    this.layout = { width, height, points, left, right, top, base, step, currentIndex,
      x: index => left + (index + .5) * step, y: value => base - (value - scale.min) / (scale.max - scale.min) * (base - top) };
    const previous = this.figure.querySelector('.telemetry-svg:not(.is-outgoing)');
    const motion = change && animate && !reducedMotion.matches && this.figure.animate;
    discardGraph(this.figure.querySelector('.is-outgoing'));
    const outgoing = motion ? previous : null;
    if (!outgoing) discardGraph(previous);
    const root = svg(this.figure, 'svg', {
      viewBox: '0 0 ' + width + ' ' + height, class: 'telemetry-svg', 'data-mode': this.mode,
    });
    const id = 'telemetry-' + ++chartSequence;
    axis(root, this.layout, ridge ? null : scale);
    const live = svg(root, 'g', { class: 'period-marker' });
    const currentX = this.layout.x(currentIndex);
    line(live, currentX, ridge ? top - 4 : periodPill.y + periodPill.height, currentX, base, 'period-line');
    if (!ridge) {
      const { y, height } = periodPill;
      const background = svg(live, 'rect', { y, height, rx: height / 2, class: 'period-label' });
      const label = svg(live, 'text', { y: y + height / 2, dy: '.35em', 'text-anchor': 'middle', class: 'period-label-text' }, monthLabel(this.data.month));
      const stampWidth = Math.min(width - 6, Math.ceil(Math.max(96, label.getComputedTextLength() + 24)));
      const stampX = Math.min(width - stampWidth - 3, Math.max(3, currentX - stampWidth / 2));
      background.setAttribute('x', stampX);
      background.setAttribute('width', stampWidth);
      label.setAttribute('x', stampX + stampWidth / 2);
    }
    this.columns = [];
    this.laneValues = [];
    if (ridge) {
      const gradient = ridgeGradient(root, id);
      this.laneValues = drawStreams(root, this.layout, this.data.resourceStreams, gradient, this.data.active);
    } else {
      const peaks = new Map();
      this.columns = this.mode === 'dots' ? drawDots(root, this.layout, scale, peaks, id) : drawBars(root, this.layout, peaks, id);
      drawAnomalies(root, this.layout, peaks, peakIndex);
    }
    this.cursor = line(root, currentX, top, currentX, base, 'chart-cursor');
    const hitAreas = svg(root, 'g', { class: 'chart-hits' });
    points.forEach((_, index) => svg(hitAreas, 'rect', {
      x: left + step * index, y: 0, width: step, height, fill: 'transparent', 'data-chart-slot': index
    }));
    svg(root, 'circle', { cx: currentX, cy: base, r: 5, class: 'period-dot', 'pointer-events': 'none' });
    this.updateSelection();
    this.tooltip.hide(true);
    this.inspect(this.selected, false, true);
    if (motion) animateChart(root, outgoing);
  }

  pointAt(event) {
    const slot = event.target.closest('[data-chart-slot]');
    if (slot) return Number(slot.dataset.chartSlot);
    const { left, step, points } = this.layout;
    const offset = event.clientX - this.figure.getBoundingClientRect().left - left;
    return Math.max(0, Math.min(points.length - 1, Math.floor(offset / step)));
  }

  select(index) {
    this.selected = index;
    this.updateSelection();
    this.inspect(index, true, true);
  }

  updateSelection() {
    this.slider.value = String(this.selected);
    const point = this.layout.points[this.selected];
    if (point.isReference || point.month === this.data.month) {
      this.detail.setAttribute('href', this.detailDefault);
      return;
    }
    const destination = new URL(this.detailDestination);
    destination.searchParams.set('month', point.month);
    this.detail.href = destination.href;
  }

  inspect(index, show, force = false) {
    if (!this.layout || (!force && index === this.current && show === this.inspecting)) return;
    const point = this.layout.points[index];
    const x = this.layout.x(index);
    const month = monthLabel(point.month);
    const ridge = this.mode === 'ridge';
    this.current = index;
    this.inspecting = show;
    this.cursor.setAttribute('x1', x);
    this.cursor.setAttribute('x2', x);
    this.cursor.classList.toggle('is-inspecting', show && point.month !== this.data.month);
    this.columns.forEach((column, i) => {
      column.classList.toggle('is-muted', show && i !== index);
      column.classList.toggle('is-inspected', show && i === index && !point.isReference);
    });
    const laneReadouts = this.laneValues.map((label, lane) => {
      const stream = this.data.resourceStreams[lane];
      const measurement = stream.points[index].value;
      const formatter = stream.code === 'electricity' ? ridgeWhole : ridgeDecimal;
      const value = measurement === null ? 'Нет данных' : formatter.format(measurement) + ' ' + stream.unit;
      const compact = measurement === null ? value : shortNumbers.format(measurement) + ' ' + stream.unit;
      return { label, text: value, compact };
    });
    fitLabels(laneReadouts, this.layout.left - 11);

    const tooltipValue = (value, stream) => quantity(
      value, stream.unit, this.overview && stream.code === 'electricity' && Math.abs(value) >= 1000 ? ridgeWhole : numbers,
    );
    const lines = [];
    if (ridge) {
      for (const stream of this.data.resourceStreams) {
        const monthPoint = stream.points[index];
        const volume = tooltipValue(monthPoint.value, stream);
        lines.push([stream.name, this.data.total > 1 ? `${volume} · ${monthPoint.count} из ${this.data.total}` : volume]);
      }
    } else if (point.isReference) {
      lines.push(['Сезонный ориентир', tooltipValue(point.value, this.stream)], ['Исходный месяц', monthLabel(point.sourceMonth)]);
    } else {
      lines.push(['Расход', tooltipValue(point.value, this.stream)]);
      if (point.baseline !== null) lines.push(['Ориентир', tooltipValue(point.baseline, this.stream)]);
      if (point.deltaPercent !== null) lines.push(['К ориентиру', percentages.format(point.deltaPercent) + '%']);
      if (point.cost !== null) lines.push(['Начислено', rubles.format(point.cost) + ' ₽' + (point.priced < point.count ? ' (неполный охват)' : '')]);
      lines.push(['Отделений на графике', `${point.count} из ${this.data.total}`]);
      if (point.anomalyCount) lines.push(['Выше ориентира', point.anomalyTag || 'Отделений: ' + point.anomalyCount]);
    }
    if (index === this.selected) this.slider.setAttribute('aria-valuetext', [month, ...lines.map(([key, value]) => key + ' ' + value)].join('. '));
    if (!show) {
      this.tooltip.hide();
      return;
    }
    const heading = document.createElement('strong');
    heading.textContent = month;
    const details = document.createElement('dl');
    for (const [key, value] of lines) {
      const title = document.createElement('dt');
      title.textContent = key;
      const data = document.createElement('dd');
      data.textContent = value;
      if (key === 'Выше ориентира') data.classList.add('technical-alert');
      details.append(title, data);
    }
    this.tooltip.element.replaceChildren(heading, details);
    const rect = this.figure.getBoundingClientRect();
    this.tooltip.show((width, height) => {
      const anchor = rect.left + x;
      const roomOnRight = anchor + width + 18 < innerWidth;
      const left = roomOnRight ? anchor + 12 : anchor - width - 12;
      return [Math.max(6, Math.min(innerWidth - width - 6, left)),
        Math.max(6, Math.min(innerHeight - height - 6, rect.top + 25)), roomOnRight ? 'left top' : 'right top'];
    }, force);
  }
}

function sparkBarcode(container, points) {
  const max = Math.max(1, ...points.map(point => Math.abs(point.value ?? 0)));
  const width = points.length * 10;
  const recent = points.at(-1);
  const label = container.dataset.label + '. ' + (recent
    ? monthLabel(recent.month) + ', ' + quantity(recent.value, container.dataset.unit) + (recent.anomaly ? ', выше ориентира' : '')
    : 'Нет данных');
  const plot = svg(container, 'svg', { viewBox: '0 0 ' + width + ' 34', preserveAspectRatio: 'none', width, height: 34, role: 'img', 'aria-label': label });
  if (!sparkTooltip) {
    const element = document.createElement('span');
    element.className = 'spark-tooltip';
    element.hidden = true;
    sparkTooltip = new FloatingTooltip(element);
    window.addEventListener('scroll', () => { sparkTooltip.hide(true); }, { capture: true, passive: true });
  }
  let hovered;
  points.forEach((point, index) => {
    const height = point.value === null ? 5 : 8 + Math.abs(point.value) * 22 / max;
    const x = index * 10;
    const bar = svg(plot, 'rect', { x: x + 2, y: 34 - height, width: 6, height, rx: 3,
      class: point.value === null ? 'spark-missing' : point.anomaly ? 'spark-alert' : 'spark-fact' });
    const hit = svg(plot, 'rect', { x, y: 0, width: 10, height: 34, fill: 'transparent', class: 'spark-hit' });
    const inspect = event => {
      if (event.type === 'pointerenter' && event.pointerType === 'touch') return;
      hovered?.classList.remove('is-inspected');
      hovered = bar;
      bar.classList.add('is-inspected');
      container.classList.add('is-inspecting');
      sparkOwner = container;
      sparkTooltip.element.textContent = monthLabel(point.month) + ' — ' + quantity(point.value, container.dataset.unit)
        + (point.anomaly && point.deltaPercent !== null ? ' (' + percentages.format(point.deltaPercent) + '%)' : '');
      const rect = hit.getBoundingClientRect();
      sparkTooltip.show((width, height) => [
        Math.max(6, Math.min(innerWidth - width - 6, rect.left + (rect.width - width) / 2)),
        Math.max(6, rect.top - height - 7),
      ], event.type === 'click');
    };
    hit.addEventListener('pointerenter', inspect);
    hit.addEventListener('click', inspect);
  });
  container.addEventListener('pointerleave', () => {
    if (sparkOwner === container) sparkTooltip.hide();
    hovered?.classList.remove('is-inspected');
    container.classList.remove('is-inspecting');
  });
}

export function initChart(container) {
  if (!container) return;
  const data = JSON.parse(container.querySelector('[data-telemetry-input]').textContent);
  if (data.resourceStreams.length) return new TelemetryChart(container, data);
}

export function initSparks(root) {
  if (sparkOwner && !sparkOwner.isConnected) {
    sparkTooltip.hide(true);
    sparkOwner = null;
  }
  for (const container of root.querySelectorAll('[data-spark]')) {
    if (sparkPlots.has(container)) continue;
    sparkPlots.add(container);
    sparkBarcode(container, JSON.parse(container.dataset.spark));
  }
}
