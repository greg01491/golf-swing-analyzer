## Context

`frontend/electron/main.js` can launch a backend or attach to one already answering the health check. Closing the window clears its reference. The quit handler tries to kill only a tracked child; it does not ask a reused service to disarm or await confirmation. This is a possible path to continued capture, not proof of the cause of a particular past session.

In `api/runtime.py`, stopping audio precedes stopping cameras. `AudioTriggerService.stop()` waits for dispatched captures, which can still be collecting post-impact frames. `extract_window()` currently waits for a buffer timestamp or a timeout. Preview and manual capture can also open devices while `armed` is false.

## Goals / Non-Goals

**Goals:** Make desktop close a reliable stop boundary for acquisition, separate from completing writes. Keep the existing manual disarm behavior and allow a reused server to be armed again explicitly.

**Non-Goals:** Changing audio drivers or thresholds, disabling capture on minimize, watching arbitrary browser tabs, managing independently run CLI recorders, or guaranteeing cleanup after a forced operating-system kill.

## Decisions

1. **Coordinate close in Electron's main process.** Route main-window close, File > Exit and update restart through one guarded operation. Defer final exit until cleanup completes, preserving the original quit or update action. Stop the closing renderer from issuing more capture requests. Only the instance that opened the desktop session should disarm it; a rejected second instance must not affect the first. A renderer unload request alone can be dropped when the window disappears.

2. **Stop capture regardless of backend ownership.** Extend `POST /api/capture/disarm` with an opt-in immediate stop for desktop shutdown. Keep the default call unchanged. Immediate shutdown closes the runtime's start gate under the lifecycle lock, so delayed preview, arm or manual-trigger requests cannot reopen devices after close. Add a desktop-session-open API called by the next UI launch before rendering; it first clears any stale capture and then reopens the gate. Normal backend startup remains open for non-desktop use. Serialize teardown with capture starts, including preview and manual capture. Check the response and verify `/api/capture/status` reports no active devices before releasing the connection. Bound HTTP waits, log failures and warn visibly if shutdown cannot be confirmed. End and await only a child launched by this instance; do not kill a process by name or port. A reused backend must remain available. Killing a child alone would miss reused backends and could interrupt a write.

3. **Signal all devices before waiting for workers.** On immediate stop, block new trigger dispatches and signal the microphone and every camera to stop before joining any worker. Ignore reads that finish after the stop signal. Release devices independently of session encoding. Keep the signal scoped to the current capture service so a later arm starts cleanly. Clean up any streams already started if a later camera fails to open.

4. **Separate incomplete acquisition from completed footage.** Let extraction use already buffered frames if the required end timestamp was reached by every camera. Otherwise interrupt its wait on stop and propagate an expected cancellation before any writer, publication or processing callback runs. Never pad a short clip, publish a failed swing, or delete a session to simulate cancellation. Allow an existing complete write to drain with devices off. Do not hold locks needed by callbacks while joining them.

## Risks / Trade-offs

- A camera driver or server may hang. Use bounded waits and expose an unconfirmed stop rather than silently reporting success. Record whether shutdown involved an owned or reused backend.
- Close can race a preview start, a delayed trigger or a settings-driven preview restart. Test these orderings with controlled sources and check state again after shutdown has settled.
- An older standalone backend may ignore the immediate option. Document the need to update both components and verify the returned stop state; do not claim a confirmed immediate cancellation from an unsupported server.
- The last incomplete swing will be lost by design. Document the cutoff and distinguish a completed clip finishing its save from a new recording.

## Migration Plan

Ship Electron and the Python backend together after testing packaged and reused-server behavior. No settings or session migration is needed. Rolling back both components restores prior shutdown behavior; manually disarm before closing older builds.
