## 1. Stop acquisition without losing complete footage

- [x] 1.1 Add synthetic regression cases for closing with one camera still short of the end timestamp and with a complete clip blocked in the writer. Confirm the tests distinguish acquiring more frames from finishing a save.
- [x] 1.2 Signal the audio listener and all camera streams before waiting for workers, reject late reads and triggers, and unwind partial camera startup. Verify fake sources are released even if another camera fails or a complete clip is still saving.
- [x] 1.3 Interrupt incomplete extraction without writing or processing a session. Verify the short-window case exits without waiting for more frames, the complete clip saves exactly once, and existing recordings remain unchanged.
- [x] 1.4 Expose immediate shutdown through the existing disarm route without changing normal disarm, and gate starts until the next desktop launch. Test armed, preview-only, manual, already stopped and concurrent start/stop paths; verify idle status, no late restarts and successful explicit rearm.

## 2. Coordinate desktop close

- [x] 2.1 Route window close, File > Exit and update restart through one guarded main-process operation, and reopen the backend's capture-session gate before rendering at the next launch. Test that each waits for shutdown once and that minimizing, tab changes and a second rejected instance do not request a stop.
- [x] 2.2 Request immediate disarm and verify inactive status for both owned and reused backends. Test with a fake local service and child handle that only the owned process is ended and awaited, after cleanup.
- [x] 2.3 Bound shutdown waits and report failures. Test that a timeout, failed request or still-active status cannot silently pass, and that an unrelated process is never terminated.

## 3. Validate and document

- [x] 3.1 Run the focused backend capture, audio and API tests and frontend shutdown tests, lint and build. Exercise close against isolated synthetic devices for both ownership modes; confirm no sessions appear after further simulated impacts, the reused service stays idle and the owned service exits.
- [x] 3.2 Update `docs/setup.md` with close versus minimize, incomplete clip handling, the paired desktop/backend update and steps to verify device release. Check the instructions against both simulated shutdown paths.
