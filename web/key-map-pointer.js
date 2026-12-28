/**
 * Keep the pressed SVG target mounted through the native click. A response to the
 * previous selection can otherwise replace it between pointerdown and pointerup.
 */
export function keyMapPointer(svg, repaint, clear) {
  const listeners = new AbortController();
  const options = {signal: listeners.signal, capture: true};
  let press = null;

  /** Blank canvas permits drag. Links, labels and the card are part of the scene. */
  function start(event) {
    if (event.button !== 0 || !event.isPrimary) return;
    const target = event.target.closest('.graph-node, .key-map-card');
    press = {id: event.pointerId, x: event.clientX, y: event.clientY,
      hold: !!target, background: event.target === svg};
  }

  /** A pan that comes back to its starting pixel is still a pan. */
  function move(event) {
    if (press?.id !== event.pointerId) return;
    if (!event.buttons) return cancel();
    if (Math.hypot(event.clientX - press.x, event.clientY - press.y) > 4) press.background = false;
  }

  /** Resume in the next animation frame so a pending click reaches its original target. */
  function cancel() {
    const held = press?.hold;
    press = null;
    if (held) repaint();
  }

  /** Clear only on a genuine background tap, never on a cancellation or drag. */
  function end(event) {
    if (press?.id !== event.pointerId) return;
    const tap = press.background && event.target === svg &&
      Math.hypot(event.clientX - press.x, event.clientY - press.y) <= 4;
    cancel();
    if (tap) clear();
  }

  svg.addEventListener('pointerdown', start, options);
  window.addEventListener('pointermove', move, options);
  window.addEventListener('pointerup', end, options);
  window.addEventListener('pointercancel', cancel, options);
  window.addEventListener('blur', cancel, {signal: listeners.signal});
  return {held: () => press?.hold, dispose: () => listeners.abort()};
}
