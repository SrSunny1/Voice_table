// The AudioContext is created at 16 kHz. Worklets deliver 128-sample render quanta.
class FormPCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.chunk = new Int16Array(1600);
    this.used = 0;
    this.port.onmessage = (e) => {
      if (e.data === "flush") {
        if (this.used) this.port.postMessage(this.chunk.slice(0, this.used).buffer);
        this.used = 0;
        this.port.postMessage("flushed");
      }
    };
  }
  process(inputs) {
    const input = inputs[0][0];
    if (!input) return true;
    for (const sample of input) {
      const x = Math.max(-1, Math.min(1, sample));
      this.chunk[this.used++] = Math.round(x * (x < 0 ? 32768 : 32767));
      if (this.used === this.chunk.length) {
        this.port.postMessage(this.chunk.buffer, [this.chunk.buffer]);
        this.chunk = new Int16Array(1600);
        this.used = 0;
      }
    }
    return true;
  }
}
registerProcessor("form-pcm", FormPCM);
