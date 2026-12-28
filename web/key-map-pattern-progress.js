import { FINAL_STEP } from './key-map-pattern-worker.js';
import { patternBounds, patternProgress } from './key-map-pattern-scene.js';
import { cameraWindow } from './svg-viewport.js';
import { separateDenseFiles } from './key-map-density.js';

/** Fit the overview without applying a camera transition in the shared map view. */
function fittedCamera(bounds, width, height) {
  const scale = Math.max(.000001, Math.min((width - 70) / bounds.width, (height - 130) / bounds.height));
  return {scale, x: (width - (2 * bounds.x + bounds.width) * scale) / 2,
    y: (height - 50 - (2 * bounds.y + bounds.height) * scale) / 2};
}

/** Run one worker and display smooth transitions between its 200-step anchors. */
export function preparePatternOverview(data, layer, view, signal, progress) {
  return new Promise((resolve, reject) => {
    const worker = new Worker(new URL('./key-map-pattern-worker.js', import.meta.url), {type: 'module'});
    const draw = patternProgress(layer, data.files);
    const frames = [];
    const duration = globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 0 : 300;
    let previous, frameId;

    function finish(error, result) {
      worker.terminate();
      if (frameId) cancelAnimationFrame(frameId);
      signal.removeEventListener('abort', abort);
      if (error) reject(error);
      else resolve(result);
    }

    function abort() {
      finish(new DOMException('Подготовка карты остановлена', 'AbortError'));
    }

    /** Interpolate positions and camera only while the next exact frame is being displayed. */
    function advance() {
      const next = frames.shift();
      if (!next) return;
      const bounds = patternBounds(next);
      const target = fittedCamera(bounds, view.svg.clientWidth, view.svg.clientHeight);
      const start = previous ? {...view.camera} : target;
      const span = previous ? duration : 0;
      let began;
      function display(now) {
        began ??= now;
        const fraction = span ? Math.min(1, (now - began) / span) : 1;
        const interpolate = key => start[key] + (target[key] - start[key]) * fraction;
        view.camera = {x: interpolate('x'), y: interpolate('y'), scale: interpolate('scale')};
        view.transform();
        const area = cameraWindow(view.camera, view.svg.clientWidth, view.svg.clientHeight, 0);
        if (area) draw(previous || next, next, fraction, view.camera.scale, area);
        if (fraction < 1) {
          frameId = requestAnimationFrame(display);
          return;
        }
        frameId = null;
        previous = next;
        progress(next.step);
        if (next.step === FINAL_STEP) finish(null, {frame: next, bounds});
        else advance();
      }
      frameId = requestAnimationFrame(display);
    }

    signal.addEventListener('abort', abort, {once: true});
    if (signal.aborted) {
      abort();
      return;
    }
    worker.addEventListener('error', () => finish(new Error('Не удалось рассчитать узоры Тьюринга.')), {once: true});
    worker.addEventListener('message', ({data: frame}) => {
      frames.push(frame.step === FINAL_STEP ? separateDenseFiles(data, frame) : frame);
      if (!frameId) advance();
    });
    // The integrator only needs the group index. Block geometry stays in the UI thread.
    worker.postMessage({sceneToken: data.snapshotId, groups: data.groups, files: data.files.map(file => ({g: file.g})),
      edges: data.edges, links: data.links});
  });
}
