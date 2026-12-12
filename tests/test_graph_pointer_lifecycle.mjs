/** A path arriving during an old drag must not jump back to the overview camera. */
import assert from 'node:assert/strict';
import { GraphView } from '../web/graph.js';
import { resetSvgViewport } from '../web/svg-viewport.js';
import { Svg } from './svg_fixture.mjs';

globalThis.document = { createElementNS: (_, tag) => new Svg(tag) };
globalThis.ResizeObserver = class { observe() {} };
const svg = new Svg('svg'), viewport = new Svg('g');
viewport.setAttribute('id', 'viewport'); svg.append(viewport);
const captures = new Set();
svg.setPointerCapture = id => captures.add(id);
svg.hasPointerCapture = id => captures.has(id);
svg.releasePointerCapture = id => captures.delete(id);
const view = new GraphView(svg, () => {}, () => {});
const pointer = { target: { closest: () => null }, button: 0, buttons: 1, pointerId: 1, clientX: 10, clientY: 20 };

// Real path rendering resets the same viewport after its asynchronous response.
svg.listeners.pointerdown(pointer);
view.pathRootId = 'root';
view.renderPathCards([{ id: 'root', label: 'Handler()' }], [], 'root');
view.camera = { x: 500, y: 600, scale: .7 };
svg.listeners.pointermove({ ...pointer, clientX: 30, clientY: 40 });
assert.deepEqual(view.camera, { x: 500, y: 600, scale: .7 }, 'new path keeps its camera');
assert.equal(captures.size, 0, 'scene replacement releases the previous gesture');
assert.ok(view.nodeElements.has('root'), 'the path remains in the rendered scene');

// Releasing outside the window can omit pointerup; hovering must never pan.
svg.listeners.pointerdown(pointer);
svg.listeners.pointermove({ ...pointer, buttons: 0, clientX: 100, clientY: 200 });
assert.deepEqual(view.camera, { x: 500, y: 600, scale: .7 });
assert.equal(view.drag, null);
svg.listeners.pointerdown(pointer);
svg.listeners.lostpointercapture({ pointerId: 1 });
svg.listeners.pointermove({ ...pointer, clientX: 100, clientY: 200 });
assert.equal(view.camera.x, 500);

// A second pointer cannot take over or terminate the owner's drag.
svg.listeners.pointerdown(pointer);
svg.listeners.pointerdown({ ...pointer, pointerId: 2 });
svg.listeners.pointermove({ ...pointer, pointerId: 2, clientX: 100 });
svg.listeners.pointerup({ pointerId: 2 });
svg.listeners.pointermove({ ...pointer, clientX: 35, clientY: 10 });
assert.deepEqual(view.camera, { x: 525, y: 590, scale: .7 });
svg.listeners.pointerup({ pointerId: 1 });
assert.equal(view.drag, null);
svg.listeners.pointerdown({ ...pointer, button: 2 });
assert.equal(view.drag, null, 'secondary click does not pan');
svg.listeners.pointerdown(pointer);
svg.listeners.wheel({ deltaY: -1, preventDefault() {} });
const zoomed = { ...view.camera };
svg.listeners.pointermove({ ...pointer, clientX: 300 });
assert.deepEqual(view.camera, zoomed, 'zoom invalidates the old drag baseline');
svg.listeners.pointerdown(pointer);
resetSvgViewport(view);
assert.equal(view.drag, null, 'all SVG renderers use the same gesture reset');
svg.listeners.pointerdown(pointer);
view.panCameraBy(40, 0);
const keyboardCamera = { ...view.camera };
svg.listeners.pointermove({ ...pointer, clientX: 300 });
assert.deepEqual(view.camera, keyboardCamera, 'keyboard movement invalidates the old baseline');
console.log('Graph pointer lifecycle, scene replacement and hover camera PASS');
