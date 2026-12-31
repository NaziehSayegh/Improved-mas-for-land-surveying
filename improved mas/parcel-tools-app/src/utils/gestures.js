// Tells a tap, a drag and a two-finger pinch apart. Positions are {id, x, y}.
export function createGestureRecognizer({ onTap, onPanStart, onPan, onPanEnd, onPinch }, tapSlop = 8) {
  const fingers = new Map();
  let start = null;
  let panning = false;
  let pinched = false; // once two fingers touched, nothing taps or pans until all are lifted

  const pair = () => {
    const [a, b] = fingers.values();
    return { distance: Math.hypot(a.x - b.x, a.y - b.y), cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2 };
  };

  const release = (p, cancelled) => {
    if (!fingers.delete(p.id)) return;
    if (panning) onPanEnd?.(p.x ?? start.x, p.y ?? start.y);
    else if (!pinched && !cancelled && fingers.size === 0 && start) onTap?.(start.x, start.y);
    panning = false;
    if (fingers.size === 0) { start = null; pinched = false; }
  };

  return {
    down(p) {
      fingers.set(p.id, { x: p.x, y: p.y });
      if (fingers.size === 1) { start = { x: p.x, y: p.y }; return; }
      if (panning) {
        const [first] = fingers.values();
        onPanEnd?.(first.x, first.y);
        panning = false;
      }
      pinched = true;
    },
    move(p) {
      const finger = fingers.get(p.id);
      if (!finger) return;
      if (fingers.size >= 2) {
        const before = pair();
        finger.x = p.x; finger.y = p.y;
        const after = pair();
        if (before.distance > 0) onPinch?.(after.distance / before.distance, after.cx, after.cy, after.cx - before.cx, after.cy - before.cy);
        return;
      }
      finger.x = p.x; finger.y = p.y;
      if (pinched) return;
      if (!panning) {
        if (Math.hypot(p.x - start.x, p.y - start.y) <= tapSlop) return;
        panning = true;
        onPanStart?.(start.x, start.y);
      }
      onPan?.(p.x, p.y);
    },
    up: (p) => release(p, false),
    cancel: (p) => release(p, true),
  };
}
