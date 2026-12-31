import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createGestureRecognizer } from './gestures.js';

const record = () => {
  const log = [];
  const g = createGestureRecognizer({
    onTap: (x, y) => log.push(['tap', x, y]),
    onPanStart: (x, y) => log.push(['start', x, y]),
    onPan: (x, y) => log.push(['pan', x, y]),
    onPanEnd: (x, y) => log.push(['end', x, y]),
    onPinch: (scale, cx, cy, dx, dy) => log.push(['pinch', scale, cx, cy, dx, dy]),
  });
  return { g, log };
};

test('a finger that barely moves is a tap where it landed', () => {
  const { g, log } = record();
  g.down({ id: 1, x: 10, y: 10 });
  g.move({ id: 1, x: 14, y: 13 });
  g.up({ id: 1, x: 14, y: 13 });
  assert.deepEqual(log, [['tap', 10, 10]]);
});

test('a finger that travels pans and does not tap', () => {
  const { g, log } = record();
  g.down({ id: 1, x: 0, y: 0 });
  g.move({ id: 1, x: 30, y: 0 });
  g.up({ id: 1, x: 40, y: 0 });
  assert.deepEqual(log, [['start', 0, 0], ['pan', 30, 0], ['end', 40, 0]]);
});

test('two fingers pinch and never tap or pan', () => {
  const { g, log } = record();
  g.down({ id: 1, x: 100, y: 100 });
  g.down({ id: 2, x: 200, y: 100 });
  g.move({ id: 2, x: 300, y: 100 });
  g.up({ id: 2, x: 300, y: 100 });
  g.move({ id: 1, x: 150, y: 150 }); // the remaining finger does nothing until all are lifted
  g.up({ id: 1, x: 150, y: 150 });
  assert.deepEqual(log, [['pinch', 2, 200, 100, 50, 0]]);
});

test('the next touch after a pinch works normally', () => {
  const { g, log } = record();
  g.down({ id: 1, x: 0, y: 0 });
  g.down({ id: 2, x: 10, y: 0 });
  g.up({ id: 1, x: 0, y: 0 });
  g.up({ id: 2, x: 10, y: 0 });
  g.down({ id: 3, x: 5, y: 5 });
  g.up({ id: 3, x: 5, y: 5 });
  assert.deepEqual(log, [['tap', 5, 5]]);
});

test('a second finger during a pan ends the pan first', () => {
  const { g, log } = record();
  g.down({ id: 1, x: 0, y: 0 });
  g.move({ id: 1, x: 20, y: 0 });
  g.down({ id: 2, x: 60, y: 0 });
  assert.deepEqual(log.at(-1), ['end', 20, 0]);
});

test('a cancelled touch does not tap', () => {
  const { g, log } = record();
  g.down({ id: 1, x: 0, y: 0 });
  g.cancel({ id: 1 });
  assert.deepEqual(log, []);
});
