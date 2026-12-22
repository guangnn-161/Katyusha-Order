// Backgrounds share one policy. Pausing keeps WebGL resources alive but schedules no frames.
export function backgroundDpr(width, height) {
  const quality = document.documentElement.dataset.animationQuality || 'balanced';
  const cap = quality === 'saver' ? 0.75 : quality === 'full' ? 1.5 : 1;
  const limit = quality === 'saver' ? 1280 : 1920;
  return Math.min(window.devicePixelRatio || 1, cap, limit / Math.max(1, width, height));
}

export function startBackgroundLoop(render) {
  let frame = 0, timer = 0, stopped = false, last = 0, elapsed = 0;
  const paused = () => document.hidden || document.documentElement.dataset.backgroundPaused === 'true';
  const cancel = () => { cancelAnimationFrame(frame); clearTimeout(timer); frame = timer = 0; };
  const tick = (now) => {
    frame = 0;
    if (stopped || paused()) { last = 0; return; }
    const delta = last ? Math.min(now - last, 100) : 0;
    last = now;
    elapsed += delta;
    render(elapsed, delta);
    const quality = document.documentElement.dataset.animationQuality || 'balanced';
    const fps = quality === 'saver' ? 15 : quality === 'full' ? 60 : 30;
    timer = window.setTimeout(() => { frame = requestAnimationFrame(tick); }, Math.max(0, 1000 / fps - 4));
  };
  const wake = () => { cancel(); last = 0; if (!stopped && !paused()) frame = requestAnimationFrame(tick); };
  window.addEventListener('ace-background-state', wake);
  document.addEventListener('visibilitychange', wake);
  wake();
  return () => {
    stopped = true; cancel();
    window.removeEventListener('ace-background-state', wake);
    document.removeEventListener('visibilitychange', wake);
  };
}
