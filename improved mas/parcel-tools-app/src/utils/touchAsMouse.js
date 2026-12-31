// The drawings were written for a mouse. This turns finger gestures on an element into the mouse and
// wheel events they already handle: tap = click, drag = drag, pinch = scroll wheel.
import { createGestureRecognizer } from './gestures.js';

const WHEEL_STEP = 1.1; // the drawings zoom about 10% per wheel notch

// How close a tap or click must be to a point to pick it: fingers are less exact than a mouse
export const hitRadius = (event) => (event?.fromTouch ? 28 : 15);

function createState(element, pinchOnly) {
  const send = (type, x, y, extra = {}) => {
    const init = { bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0 };
    const event = type === 'wheel' ? new WheelEvent(type, { ...init, ...extra }) : new MouseEvent(type, init);
    event.fromTouch = true;
    element.dispatchEvent(event);
  };
  const drag = (from, to) => {
    send('mousedown', from.x, from.y);
    send('mousemove', to.x, to.y);
    send('mouseup', to.x, to.y);
  };
  let zoom = 1;
  const recognizer = createGestureRecognizer({
    onTap: pinchOnly ? undefined : (x, y) => { send('mousedown', x, y); send('mouseup', x, y); send('click', x, y); },
    onPanStart: pinchOnly ? undefined : (x, y) => send('mousedown', x, y),
    onPan: pinchOnly ? undefined : (x, y) => send('mousemove', x, y),
    onPanEnd: pinchOnly ? undefined : (x, y) => send('mouseup', x, y),
    onPinch: (scale, cx, cy, dx, dy) => {
      if (!pinchOnly && (dx || dy)) drag({ x: cx - dx, y: cy - dy }, { x: cx, y: cy });
      zoom *= scale;
      while (zoom >= WHEEL_STEP) { send('wheel', cx, cy, { deltaY: -100 }); zoom /= WHEEL_STEP; }
      while (zoom <= 1 / WHEEL_STEP) { send('wheel', cx, cy, { deltaY: 100 }); zoom *= WHEEL_STEP; }
    },
  });
  const forward = (action) => (event) => {
    if (!pinchOnly) event.preventDefault(); // stops the page scrolling and the browser's imitation mouse events
    for (const t of event.changedTouches) recognizer[action]({ id: t.identifier, x: t.clientX, y: t.clientY });
    element.dataset.pinching = event.touches.length >= 2 ? '1' : '';
  };
  return { recognizer, forward };
}

// The screens re-attach their listeners whenever they redraw, possibly in the middle of a gesture,
// so what the fingers are doing is remembered per element.
const states = new WeakMap();

// pinchOnly: for views that already handle one-finger dragging themselves
export function attachTouch(element, { pinchOnly = false } = {}) {
  if (!element) return () => {};
  if (!states.has(element)) states.set(element, createState(element, pinchOnly));
  const { forward } = states.get(element);
  const handlers = { touchstart: forward('down'), touchmove: forward('move'), touchend: forward('up'), touchcancel: forward('cancel') };
  for (const [type, handler] of Object.entries(handlers)) element.addEventListener(type, handler, { passive: false });
  return () => { for (const [type, handler] of Object.entries(handlers)) element.removeEventListener(type, handler); };
}
