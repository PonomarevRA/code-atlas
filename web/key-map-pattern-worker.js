import { projectColor } from './colors.js';
import { fieldFade, sampleGrid } from './pattern-map/field.js';
import { pixel } from './pattern-map/palette.js';
import { PatternTimeline } from './pattern-map/timeline.js';

export const FINAL_STEP = 1200;
export const ANCHOR_STEP = 200;
export const PATTERN_OPTIONS = {model: 'gierer', transport: 'graph', start: 'center'};

/**
 * Mix the real Turing pigments on the solver's potential grid once at the final step.
 * Only two small RGBA tiles cross the worker boundary, independent of project count.
 */
function patternField(state, groups) {
  const {pigments, pigmentWidth, pigmentHeight, domain, potential} = state;
  const width = 80, height = 52;
  let mean = 0;
  for (const value of potential) mean += value;
  mean /= potential.length;
  const samples = pigments.map(() => new Float32Array(1));
  const field = {domain, width, height};
  const themes = ['light', 'dark'].map(mode => {
    const colors = groups.map(group => projectColor(group.label || group.id,
      {mode, unassigned: group.id === '__unassigned__' || group.id === '0'}).rgb);
    const tile = new Uint8ClampedArray(width * height * 4);
    field[mode] = tile;
    return {colors, tile};
  });
  for (let row = 0; row < height; row++) {
    const y = domain.minY + row / (height - 1) * (domain.maxY - domain.minY);
    for (let column = 0; column < width; column++) {
      const x = domain.minX + column / (width - 1) * (domain.maxX - domain.minX);
      const index = row * width + column;
      for (let g = 0; g < pigments.length; g++) {
        samples[g][0] = sampleGrid(pigments[g], pigmentWidth, pigmentHeight, x, y, domain);
      }
      const fade = fieldFade(x, y, domain);
      for (const {colors, tile} of themes) {
        const rgba = pixel(samples, 0, colors, potential[index] - mean);
        rgba[3] *= fade;
        tile.set(rgba, index * 4);
      }
    }
  }
  return field;
}

/** Run the same integrator and spatial grouping as Patterns, off the map's rendering thread. */
export function calculatePattern(data, publish) {
  const timeline = new PatternTimeline(data, PATTERN_OPTIONS);
  for (let step = 0; step <= FINAL_STEP; step += ANCHOR_STEP) {
    timeline.seek(step, 'interpolation');
    while (timeline.job) timeline.tick({budget: Infinity});
    const {x, y} = timeline.view;
    const frame = {step, x, y, groups: timeline.groups().result.small.groups};
    if (step === FINAL_STEP) frame.field = patternField(timeline.view, data.groups);
    publish(frame);
  }
}

if (typeof WorkerGlobalScope !== 'undefined' && self instanceof WorkerGlobalScope) {
  self.addEventListener('message', ({data}) => calculatePattern(data, frame => self.postMessage(frame)));
}
