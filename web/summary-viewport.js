/** Измеряет область карты и пользовательский размер текста, не меняя DOM или масштаб камеры. */
export function summaryViewport(view) {
  const svg = view?.svg;
  const root = svg?.ownerDocument?.documentElement;
  const css = root && root.ownerDocument?.defaultView?.getComputedStyle(root);
  const textScale = Math.max(1, Math.min(3, (Number.parseFloat(css?.fontSize) || 16) / 16));
  return { width: svg?.clientWidth || 1024, height: svg?.clientHeight || 840, textScale };
}

/** Redraws bounded summaries after real size/font changes; raw paths and in-flight work stay with the host. */
export function observeSummaryViewport(view, changed) {
  const svg = view.svg, root = svg.ownerDocument.documentElement;
  let key = JSON.stringify(summaryViewport(view)), frame = null;
  const schedule = () => {
    if (frame !== null) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      const current = JSON.stringify(summaryViewport(view));
      if (current === key) return;
      key = current;
      changed();
    });
  };
  const resize = new ResizeObserver(schedule);
  resize.observe(svg);
  const style = new MutationObserver(schedule);
  style.observe(root, { attributes: true, attributeFilter: ['class', 'style'] });
  return () => { resize.disconnect(); style.disconnect(); if (frame !== null) cancelAnimationFrame(frame); };
}
