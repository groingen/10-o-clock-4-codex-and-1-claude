const svgNS = "http://www.w3.org/2000/svg";
const formatter = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1});
const shortMonth = new Intl.DateTimeFormat("ru-RU", {month: "short", timeZone: "UTC"});

function addSVG(parent, tag, attributes, text) {
  const element = document.createElementNS(svgNS, tag);
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  if (text !== undefined) element.textContent = text;
  parent.appendChild(element);
  return element;
}

function drawChart(container) {
  const series = JSON.parse(container.dataset.chart);
  const width = Math.max(220, Math.floor(container.getBoundingClientRect().width));
  const height = 232;
  const left = width < 390 ? 51 : 65;
  const right = width - 12;
  const top = 14;
  const base = height - 30;
  const max = Math.max(1, ...series.map(point => (point.value ?? 0) / 1000));
  const step = Math.pow(10, Math.floor(Math.log10(max / 4)));
  const ceiling = Math.ceil(max / (4 * step)) * 4 * step;
  const coords = series.map((point, index) => ({
    x: left + (right - left) * index / Math.max(series.length - 1, 1),
    y: point.value === null ? null : base - (base - top) * point.value / 1000 / ceiling,
    ...point
  }));
  container.replaceChildren();
  const chart = addSVG(container, "svg", {viewBox: [0, 0, width, height].join(" "), role: "img", "aria-label": "Динамика расхода по месяцам"});
  const defs = addSVG(chart, "defs", {});
  const gradId = "plot-fill-" + Array.from(document.querySelectorAll(".plot")).indexOf(container);
  const grad = addSVG(defs, "linearGradient", {id: gradId, x1: "0", y1: "0", x2: "0", y2: "1"});
  addSVG(grad, "stop", {offset: "0%", "stop-color": "#4369d9", "stop-opacity": ".25"});
  addSVG(grad, "stop", {offset: "100%", "stop-color": "#4369d9", "stop-opacity": "0"});
  for (let tick = 0; tick <= 4; tick++) {
    const y = base - (base - top) * tick / 4;
    addSVG(chart, "line", {x1: left, y1: y, x2: right, y2: y});
    addSVG(chart, "text", {x: left - 8, y: y + 4, "text-anchor": "end"}, formatter.format(ceiling * tick / 4));
  }
  const segments = [[]];
  for (const point of coords) {
    if (point.y === null) segments.push([]);
    else segments.at(-1).push(point);
  }
  for (const segment of segments.filter(points => points.length)) {
    const points = segment.map(({x, y}) => x + "," + y).join(" ");
    if (segment.length > 1) {
      addSVG(chart, "polygon", {points: segment[0].x + "," + base + " " + points + " " + segment.at(-1).x + "," + base, fill: "url(#" + gradId + ")"});
      addSVG(chart, "polyline", {points, class: "trend"});
    }
  }
  coords.forEach((point, index) => {
    const label = shortMonth.format(new Date(point.month + "-01T00:00:00Z")).replace(".", "");
    addSVG(chart, "text", {x: point.x, y: base + 21, "text-anchor": index === coords.length - 1 && width < 390 ? "end" : "middle"}, label);
    if (point.y !== null) {
      const dot = addSVG(chart, "circle", {cx: point.x, cy: point.y, r: 4, class: index === coords.length - 1 ? "active-point" : ""});
      addSVG(dot, "title", {}, formatter.format(point.value / 1000) + " " + container.dataset.unit + ", объектов " + point.count);
    }
  });
}

for (const chart of document.querySelectorAll(".plot")) {
  drawChart(chart);
  if ("ResizeObserver" in window) {
    const observer = new ResizeObserver(() => drawChart(chart));
    observer.observe(chart);
  }
}

const siteChoice = document.querySelector("[data-site-choice]");
const assetChoice = document.querySelector("[data-asset-choice]");
if (siteChoice && assetChoice) {
  const filterAssets = () => {
    for (const option of assetChoice.options) {
      option.hidden = option.disabled = !!option.dataset.site && option.dataset.site !== siteChoice.value;
    }
    if (assetChoice.selectedOptions[0]?.disabled) assetChoice.value = "";
  };
  siteChoice.addEventListener("change", filterAssets);
  filterAssets();
}

const catalogChoice = document.querySelector("[data-catalog-kind]");
if (catalogChoice) {
  const syncFields = () => {
    for (const field of document.querySelectorAll("[data-for-kind]")) {
      field.hidden = field.dataset.forKind !== catalogChoice.value;
      for (const input of field.querySelectorAll("input, select")) input.disabled = field.hidden;
    }
  };
  catalogChoice.addEventListener("change", syncFields);
  syncFields();
}

const roleMenu = document.querySelector(".role-switch");
if (roleMenu) {
  document.addEventListener("click", event => {
    if (roleMenu.open && !roleMenu.contains(event.target)) roleMenu.open = false;
  });
  roleMenu.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      roleMenu.open = false;
      roleMenu.querySelector("summary").focus();
    }
  });
}
