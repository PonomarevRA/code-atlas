export const FULL_MAP_MAX_SCALE = 5;

/** Build stable, logarithmically spaced camera stops. Only the final band includes the upper bound. */
export function keyMapZoomBand(start, end, finalBand = false) {
  const count = finalBand ? 12 : 6;
  return Array.from({length: count}, (_, index) => {
    if (finalBand && index === count - 1) return end;
    return start * (end / start) ** (index / (finalBand ? count - 1 : count));
  });
}

/** Locate the current stop even after a direct jump to a block or symbol. */
export function keyMapZoomStep(band, scale) {
  let index = 0;
  while (index < band.length - 1 && scale >= band[index + 1] * (1 - 1e-10)) index++;
  return index;
}

/** Select the next stop in the current band, or null at a layer boundary. */
export function nextKeyMapZoomScale(band, scale, direction) {
  const step = keyMapZoomStep(band, scale);
  if (direction < 0 && scale > band[step] * (1 + 1e-10)) return band[step];
  return band[step + direction] ?? null;
}

/** Keep the same world point under the cursor when zooming within a scene. */
export function keyMapZoomCamera(camera, scale, [x, y]) {
  if (scale === camera.scale) return {...camera};
  const ratio = scale / camera.scale;
  return {scale, x: x - (x - camera.x) * ratio, y: y - (y - camera.y) * ratio};
}

/** Accumulate trackpad deltas and require a fresh gesture to cross another layer boundary. */
export function createKeyMapWheelZoom() {
  const pixelsPerStep = 48;
  const stepIntervalMs = 80;
  const gestureGapMs = 160;
  let lastEvent = -Infinity, lastStep = -Infinity, direction = 0, pixels = 0;

  return {
    reset() {
      lastEvent = lastStep = -Infinity;
      direction = pixels = 0;
    },
    step(event, nextDirection, crossingLayer) {
      const {deltaMode, deltaY, timeStamp} = event;
      const newGesture = timeStamp - lastEvent >= gestureGapMs || direction !== nextDirection;
      if (newGesture) {
        pixels = 0;
        lastStep = -Infinity;
      }
      lastEvent = timeStamp;
      direction = nextDirection;
      if (crossingLayer && lastStep !== -Infinity) {
        pixels = 0;
        return false;
      }
      // Line-mode wheels emit a few lines per notch; page-mode wheels emit one page.
      const pixelsPerUnit = deltaMode === 1 ? 16 : deltaMode === 2 ? pixelsPerStep : 1;
      pixels = Math.min(pixelsPerStep, pixels + Math.abs(deltaY) * pixelsPerUnit);
      if (pixels < pixelsPerStep || timeStamp - lastStep < stepIntervalMs) return false;
      pixels = 0;
      lastStep = timeStamp;
      return true;
    },
  };
}
