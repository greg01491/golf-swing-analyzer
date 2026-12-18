## Why

Closing the desktop window should stop recording even when the cameras remain plugged in. Today the shell can reuse a running backend without disarming it on exit, and a pending swing can keep collecting frames while the audio service waits for it to finish.

## What Changes

- Stop listening and camera buffering on desktop close or quit, including preview-only mode. Minimizing is not closing.
- Discard a swing still waiting for footage at shutdown. Let fully captured clips finish saving without recording more frames.
- Disarm a reused analyzer backend without killing it. Shut down a backend launched by this desktop instance and report any failure to confirm capture has stopped.
- Cover shutdown with simulated devices and document how to verify that capture is off.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `swing-capture`: Define the end of desktop capture, including pending clips, camera previews and backend ownership.

## Impact

Electron's main process, the local capture API and runtime, audio and camera shutdown, focused lifecycle tests and setup documentation. No changes to microphone selection, camera calibration, saved sessions, analysis algorithms or installed binaries.
