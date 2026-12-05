import { effectScope, nextTick, shallowRef } from "vue";
import { afterEach, expect, it, vi } from "vitest";
import { useVideoFrame } from "./useVideoFrame";

let scope;
afterEach(() => scope.stop());

async function player() {
  const active = shallowRef(null);
  scope = effectScope();
  const frame = scope.run(() => useVideoFrame(active));
  let presented;
  const video = Object.assign(new EventTarget(), {
    duration: 5, currentTime: 1.8, readyState: 2, videoWidth: 320, videoHeight: 240,
    pause: vi.fn(),
    requestVideoFrameCallback: vi.fn(callback => { presented = callback; return 7; }),
    cancelVideoFrameCallback: vi.fn(),
  });
  active.value = video;
  await nextTick();
  return { active, frame, video, present: time => presented(0, { mediaTime:time }) };
}

it("pauses and rounds the displayed frame timestamp, including frame zero", async () => {
  const { video, frame, present } = await player();
  expect(frame.ready.value).toBe(true);
  present(0);
  expect(frame.pauseAtFrame()).toBe(0);
  present(1.7886);
  expect(frame.pauseAtFrame()).toBe(1789);
  expect(video.pause).toHaveBeenCalledTimes(2);
});

it("discards the old frame during a seek and when leaving the video", async () => {
  const { active, video, frame, present } = await player();
  present(1.75);
  video.seeking = true;
  video.dispatchEvent(new Event("seeking"));
  expect(frame.ready.value).toBe(false);
  expect(frame.pauseAtFrame()).toBeNull();
  video.seeking = false;
  video.currentTime = 4.5;
  video.dispatchEvent(new Event("seeked"));
  expect(frame.pauseAtFrame()).toBe(4500);
  active.value = null;
  await nextTick();
  expect(video.cancelVideoFrameCallback).toHaveBeenCalledWith(7);
  expect(frame.ready.value).toBe(false);
  expect(frame.pauseAtFrame()).toBeNull();
});

it("requires decoded pixels and a finite position inside the video", async () => {
  const { video, frame } = await player();
  video.currentTime = video.duration;
  video.dispatchEvent(new Event("ended"));
  expect(frame.ready.value).toBe(false);
  video.currentTime = 0;
  video.readyState = 1;
  video.dispatchEvent(new Event("emptied"));
  expect(frame.pauseAtFrame()).toBeNull();
  expect(video.pause).not.toHaveBeenCalled();
});
