'use strict';

(() => {
  const host = acquireVsCodeApi();

  /** Данные для открытия файла остаются в расширении. Здесь известен только ключ действия. */
  function activate(button) {
    const {action, mode, depth, id} = button.dataset;
    if (mode === 'method' || mode === 'variable') {
      host.postMessage({type: 'mode', mode});
    } else if (['1', '2', '3'].includes(depth)) {
      host.postMessage({type: 'depth', depth: Number(depth)});
    } else if (action === 'refresh' || action === 'back') {
      host.postMessage({type: action});
    } else if (id && (action === 'open' || action === 'explore')) {
      host.postMessage({type: action, id});
    }
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button && !button.disabled) activate(button);
  });

  /** Центр точки в координатах SVG учитывает перенос названия и изменение шрифта. */
  function center(element, origin) {
    const rect = element.getBoundingClientRect();
    return {x: rect.left - origin.left + rect.width / 2, y: rect.top - origin.top + rect.height / 2};
  }

  /** Ведёт дорожку вниз от родителя и скругляет поворот перед дочерней точкой. */
  function draw(section) {
    if (!section.open) return;
    const svg = section.querySelector('.lanes');
    const origin = svg.getBoundingClientRect();
    const points = [center(section.querySelector('.direction'), origin)];
    const paths = [];
    for (const row of section.querySelectorAll('li')) {
      const parent = points[Number(row.dataset.parent)];
      const {x, y} = center(row.querySelector('.dot'), origin);
      const start = parent.y + (row.dataset.parent === '0' ? 10 : 4);
      paths.push(`M${parent.x} ${start}V${y - 14}Q${parent.x} ${y} ${x} ${y}`);
      points.push({x, y});
    }
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', paths.join(' '));
    svg.replaceChildren(path);
  }

  const resize = new ResizeObserver(entries => {
    for (const entry of entries) draw(entry.target);
  });
  for (const section of document.querySelectorAll('details')) {
    resize.observe(section);
    section.addEventListener('toggle', () => draw(section));
  }
})();
