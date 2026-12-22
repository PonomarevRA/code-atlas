import { PatternTimeline } from './pattern-map/timeline.js';

export const FINAL_STEP = 1200;
export const ANCHOR_STEP = 200;
export const PATTERN_OPTIONS = {model: 'gierer', transport: 'graph', start: 'center'};

/** Run the same integrator and spatial grouping as Patterns, off the map's rendering thread. */
export function calculatePattern(data, publish) {
  const timeline = new PatternTimeline(data, PATTERN_OPTIONS);
  for (let step = 0; step <= FINAL_STEP; step += ANCHOR_STEP) {
    timeline.seek(step, 'interpolation');
    while (timeline.job) timeline.tick({budget: Infinity});
    const {x, y} = timeline.view;
    publish({step, x, y, groups: timeline.groups().result.small.groups});
  }
}

if (typeof WorkerGlobalScope !== 'undefined' && self instanceof WorkerGlobalScope) {
  self.addEventListener('message', ({data}) => calculatePattern(data, frame => self.postMessage(frame)));
}
