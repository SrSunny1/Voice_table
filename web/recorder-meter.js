// Each worklet frame contains 16-bit mono PCM at the recording sample rate.
export function recorderMeter(canvas, clock) {
  const ctx = canvas.getContext("2d");
  const levels = new Float32Array(60);
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let samples = 0;

  function draw(active) {
    if (!ctx) return;
    const w = canvas.width, h = canvas.height, gap = w / levels.length;
    ctx.clearRect(0, 0, w, h);
    for (let i = 0; i < levels.length; i++) {
      const x = i / levels.length;
      // The idle illustration is static. During capture each bar represents one frame.
      const idle = Math.exp(-((x - .38) ** 2) * 65) * Math.abs(Math.sin(i * .83))
                 + .55 * Math.exp(-((x - .69) ** 2) * 100) * Math.abs(Math.cos(i * .74));
      const level = active ? levels[i] : idle;
      const bar = 3 + Math.min(1, level) * (h - 8);
      ctx.fillStyle = active ? "#cbebbb" : (level > .35 ? "#a7d4b7" : "#64968b");
      ctx.fillRect(i * gap + gap * .28, (h - bar) / 2, gap * .44, bar);
    }
  }

  function reset() {
    samples = 0;
    levels.fill(0);
    clock.textContent = "00:00";
    draw(false);
  }

  function update(frame, sampleRate) {
    const pcm = new Int16Array(frame);
    samples += pcm.length;
    const seconds = Math.floor(samples / sampleRate);
    const time = String(Math.floor(seconds / 60)).padStart(2, "0") + ":" + String(seconds % 60).padStart(2, "0");
    if (clock.textContent !== time) clock.textContent = time;
    if (reducedMotion.matches) return;
    let power = 0;
    for (const value of pcm) power += (value / 32768) ** 2;
    levels.copyWithin(0, 1);
    levels[levels.length - 1] = Math.min(1, Math.sqrt(power / pcm.length) * 5);
    draw(true);
  }

  reset();
  return {reset, update};
}
