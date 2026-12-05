import { ref, watch } from "vue";

// Keep the presentation timestamp of the displayed frame. During playback
// currentTime is the playhead and may already be between two decoded frames.
export function useVideoFrame(videoRef) {
  const ready = ref(false);
  let presentedTime = null;

  function frameTime(video) {
    if (!video || video.error || video.seeking || video.readyState < 2 ||
        !video.videoWidth || !video.videoHeight) return null;
    const time = presentedTime ?? video.currentTime;
    return Number.isFinite(time) && time >= 0 && time < video.duration ? time : null;
  }

  watch(videoRef, (video, _, onCleanup) => {
    ready.value = false;
    presentedTime = null;
    if (!video) return;
    let callback;
    function refresh() {
      if (video.seeking || video.readyState < 2 || video.error) presentedTime = null;
      ready.value = frameTime(video) !== null;
    }
    function presented(_, metadata) {
      if (videoRef.value !== video) return;
      if (!video.seeking) presentedTime = metadata.mediaTime;
      refresh();
      callback = video.requestVideoFrameCallback(presented);
    }
    const events = ["loadeddata", "seeking", "seeked", "emptied", "ended", "error"];
    for (const name of events) video.addEventListener(name, refresh);
    callback = video.requestVideoFrameCallback?.(presented);
    refresh();
    onCleanup(() => {
      for (const name of events) video.removeEventListener(name, refresh);
      if (callback !== undefined) video.cancelVideoFrameCallback(callback);
    });
  }, { flush: "post" });

  function pauseAtFrame() {
    const video = videoRef.value;
    const time = frameTime(video);
    if (time === null) return null;
    video.pause();
    return Math.round(time * 1000);
  }
  return { ready, pauseAtFrame };
}
