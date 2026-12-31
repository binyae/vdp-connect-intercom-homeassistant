// Draws live WebRTC frames while iOS refuses video.play(): MediaStreamTrackProcessor -> VideoFrame -> canvas.
// Without an OffscreenCanvas from the page, the frames go back as ImageBitmaps.
let reader = null, track = null, stopped = false;
self.onmessage = async (e) => {
  if (e.data.cmd === "stop") {
    stopped = true;
    if (reader) reader.cancel().catch(() => {});
    if (track) track.stop();
    return;
  }
  track = e.data.track;
  const canvas = e.data.canvas, ctx = canvas && canvas.getContext("2d", { alpha: false });
  if (typeof self.MediaStreamTrackProcessor !== "function") return;
  reader = new self.MediaStreamTrackProcessor({ track }).readable.getReader();
  let first = true;
  while (!stopped) {
    const { done, value: frame } = await reader.read().catch(() => ({ done: true }));
    if (done) break;
    try {
      const w = frame.displayWidth, h = frame.displayHeight;
      if (ctx) {
        if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
        ctx.drawImage(frame, 0, 0, w, h);
        if (first) self.postMessage({ first });
      } else {
        const bitmap = await createImageBitmap(frame);
        self.postMessage({ first, bitmap }, [bitmap]);
      }
      first = false;
    } catch (x) { /* skip this frame */ }
    frame.close();
  }
};
