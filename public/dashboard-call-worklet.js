/* Mono capture at the selected call's native 8 kHz μ-law or 16 kHz PCM rate. */
class DashboardCallCapture extends AudioWorkletProcessor {
  constructor(options = {}) {
    super();
    this.configure(options.processorOptions || {});
    this.port.onmessage = event => {
      if (event.data?.event === "configure") this.configure(event.data);
    };
  }

  configure(format) {
    this.pcm = format.audio_format === "pcm_s16le" && format.sample_rate === 16000;
    this.inputPerSample = sampleRate / (this.pcm ? 16000 : 8000);
    this.remaining = this.inputPerSample;
    this.sum = 0;
    this.frameBytes = this.pcm ? 640 : 160;
    this.frame = new Uint8Array(this.frameBytes);
    this.offset = 0;
  }

  encode(value) {
    let sample = Math.round(Math.max(-1, Math.min(1, value)) * 32768);
    const sign = sample < 0 ? 0x80 : 0;
    sample = Math.min(32635, Math.abs(sample)) + 132;
    let exponent = 7;
    for (let mask = 0x4000; exponent > 0 && !(sample & mask); mask >>= 1) exponent--;
    return ~(sign | (exponent << 4) | ((sample >> (exponent + 3)) & 0x0f)) & 0xff;
  }

  process(inputs) {
    const input = inputs[0]?.[0];
    if (!input) return true;
    // Fractional weights keep 44.1 kHz and 48 kHz devices at the selected rate.
    for (const value of input) {
      let weight = 1;
      while (weight > 1e-8) {
        const used = Math.min(weight, this.remaining);
        this.sum += value * used;
        this.remaining -= used;
        weight -= used;
        if (this.remaining < 1e-8) {
          const value = this.sum / this.inputPerSample;
          if (this.pcm) {
            const sample = Math.max(-32768, Math.min(32767, Math.round(value * 32768)));
            this.frame[this.offset++] = sample & 0xff;
            this.frame[this.offset++] = (sample >> 8) & 0xff;
          } else this.frame[this.offset++] = this.encode(value);
          this.remaining = this.inputPerSample;
          this.sum = 0;
          if (this.offset === this.frameBytes) {
            this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
            this.frame = new Uint8Array(this.frameBytes);
            this.offset = 0;
          }
        }
      }
    }
    return true;
  }
}
registerProcessor("dashboard-call-capture", DashboardCallCapture);
