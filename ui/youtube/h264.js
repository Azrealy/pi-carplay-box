// YouTube may select VP9 or AV1 even when the Pi 4 can decode H.264 in hardware.
// Only narrow the advertised choices when Chromium itself reports AVC support.
(() => {
  const mse = window.MediaSource;
  if (!mse?.isTypeSupported('video/mp4; codecs="avc1.42E01E"')) return;
  const unsupported = type => typeof type === "string" && /^video\//i.test(type)
    && /\b(?:vp0?9|av01)\b/i.test(type);

  const supports = mse.isTypeSupported;
  mse.isTypeSupported = function (type) {
    return !unsupported(type) && supports.call(this, type);
  };
  const canPlay = HTMLMediaElement.prototype.canPlayType;
  HTMLMediaElement.prototype.canPlayType = function (type) {
    return unsupported(type) ? "" : canPlay.call(this, type);
  };
})();
