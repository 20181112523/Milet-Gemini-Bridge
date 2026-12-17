// Shared by the extension and the local Windows renderer. No DOM or host APIs.
export function slideFrame(start, goal, elapsed) {
  const t = Math.min(1, elapsed / 0.29);
  return start + (goal - start) * t * t * (3 - 2 * t);
}

export function liquidFrame(x, speed, dx, dt) {
  if (Math.abs(dx) > 240) return [0, 0, 0];
  const decay = Math.exp(-12 * dt), sine = Math.sin(27 * dt), cosine = Math.cos(27 * dt);
  const kick = Math.min(36, Math.abs(dx) * 1.1) / 2;
  const v = speed + kick;
  const stretch = decay * (x * cosine + (v + 12 * x) * sine / 27);
  const velocity = decay * (v * cosine - (12 * v + 873 * x) * sine / 27) + kick;
  if (Math.abs(stretch) < 0.009 && Math.abs(velocity) < 0.3) return [0, 0, 0];
  return [stretch, velocity, Math.round(Math.max(-0.22, Math.min(1, stretch)) * 48) / 48];
}

export function flightAxis(position, velocity, target, dt, home, width = false) {
  const k = width ? (home ? 210 : 220) : (home ? 225 : 240);
  const c = width ? (home ? 24.5 : 16.5) : (home ? 21 : 20);
  const h = Math.min(dt, 0.025) / 2;
  for (let i = 0; i < 2; i++) {
    velocity += (k * (target - position) - c * velocity) * h;
    position += velocity * h;
  }
  return [position, velocity];
}

export function flightScale(speed, overshoot) {
  const v = Math.min(1, Math.abs(speed) / 3000);
  const p = Math.max(-1, Math.min(1, overshoot / 10));
  return [1 - 0.052 * v + 0.058 * p, 1 + 0.095 * v - 0.095 * p];
}

export function capsuleOutline(w, h, stretch, direction, samples = 128) {
  const r = h / 2, line = w - h, half = line + Math.PI * r;
  const points = [];
  for (let i = 0; i <= samples / 2; i++) {
    const t = (i * 2 / samples) * half - Math.PI * r / 2;
    const a = (t < 0 ? t : Math.max(0, t - line)) / r;
    const x = r + Math.max(0, Math.min(t, line)) + r * Math.sin(a);
    const u = direction > 0 ? 1 - x / w : x / w;
    const taper = u * u * (3 - 2 * u);
    const squeeze = stretch * (stretch > 0 ? 0.5 * taper - 0.06 : 0.38);
    const y = r * Math.cos(a) * (1 - squeeze);
    points.push([x, r - y]);
    points.unshift([x, r + y]);
  }
  return points;
}


// Keep the native taskbar and web ring on the same gradient and clock.
export function orbitStops(high) {
  return high ? [
    [0, 235, 92, 82, 0.14],
    [195, 235, 92, 82, 0.16],
    [248, 229, 73, 63, 0.58],
    [286, 244, 128, 118, 0.88],
    [312, 255, 184, 176, 0.96],
    [338, 235, 92, 82, 0.62],
    [360, 235, 92, 82, 0.14],
  ] : [
    [0, 62, 118, 255, 0.14],
    [195, 62, 118, 255, 0.16],
    [248, 59, 113, 243, 0.56],
    [286, 104, 162, 255, 0.88],
    [312, 168, 208, 255, 0.98],
    [338, 68, 126, 255, 0.62],
    [360, 62, 118, 255, 0.14],
  ];
}

export function orbitDuration(pending) {
  return pending ? 5600 : 3400;
}
