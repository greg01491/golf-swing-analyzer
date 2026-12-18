import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  createExitCoordinator,
  createShutdownCoordinator,
  requestAndConfirmCaptureStop,
  requestBackend,
  runForPrimaryInstance,
  stopOwnedProcess,
} = require("../electron/shutdown.cjs");

test("shutdown coordination shares one in-flight cleanup", async () => {
  let finish!: () => void;
  let calls = 0;
  const coordinated = createShutdownCoordinator(
    () =>
      new Promise<void>((resolve) => {
        calls += 1;
        finish = resolve;
      }),
  );

  const first = coordinated();
  const second = coordinated();
  await Promise.resolve();
  assert.equal(calls, 1);
  finish();
  assert.equal(await first, undefined);
  assert.equal(await second, undefined);
});

test("a rejected second instance cannot start or stop the primary app backend", async () => {
  let started = false;
  assert.equal(await runForPrimaryInstance(false, () => (started = true)), false);
  assert.equal(started, false);

  assert.equal(await runForPrimaryInstance(true, () => (started = true)), true);
  assert.equal(started, true);
});

test("window close waits for capture cleanup and allows the resulting app quit", async () => {
  let finish!: (stopped: boolean) => void;
  let closed = false;
  let prevented = false;
  const coordinator = createExitCoordinator(
    () =>
      new Promise<boolean>((resolve) => {
        finish = resolve;
      }),
    "win32",
  );

  const closing = coordinator.closeWindow(
    { preventDefault: () => (prevented = true) },
    () => (closed = true),
  );
  await Promise.resolve();
  assert.equal(prevented, true);
  assert.equal(closed, false);

  finish(true);
  assert.equal(await closing, true);
  assert.equal(closed, true);
  assert.equal(coordinator.allowsWindowClose(), true);
  assert.equal(coordinator.allowsAppQuit(), true);
});

test("File Exit waits for capture cleanup and cancellation keeps the window open", async () => {
  let finish!: (stopped: boolean) => void;
  let quit = false;
  let keptOpen = false;
  const coordinator = createExitCoordinator(
    () =>
      new Promise<boolean>((resolve) => {
        finish = resolve;
      }),
    "win32",
  );

  const exiting = coordinator.beforeQuit(
    { preventDefault() {} },
    () => (quit = true),
    () => (keptOpen = true),
  );
  await Promise.resolve();
  assert.equal(quit, false);
  finish(false);
  assert.equal(await exiting, false);
  assert.equal(quit, false);
  assert.equal(keptOpen, true);
  assert.equal(coordinator.allowsAppQuit(), false);
});

test("update restart waits for capture cleanup", async () => {
  let finish!: (stopped: boolean) => void;
  let restarted = false;
  const coordinator = createExitCoordinator(
    () =>
      new Promise<boolean>((resolve) => {
        finish = resolve;
      }),
    "win32",
  );

  const update = coordinator.beforeUpdate(() => (restarted = true));
  await Promise.resolve();
  assert.equal(restarted, false);
  finish(true);
  assert.equal(await update, true);
  assert.equal(restarted, true);
});

test("capture shutdown requires immediate disarm and a fully idle status", async () => {
  const requests: string[] = [];
  await requestAndConfirmCaptureStop(async (method: string, path: string) => {
    requests.push(`${method} ${path}`);
    if (method === "POST") return { statusCode: 200, body: { armed: false } };
    return {
      statusCode: 200,
      body: {
        running: false,
        armed: false,
        mic_level_db: null,
        camera_health: {},
      },
    };
  });

  assert.deepEqual(requests, [
    "POST /api/capture/disarm?immediate=true",
    "GET /api/capture/status",
  ]);
});

test("capture shutdown rejects a non-idle backend rather than reporting success", async () => {
  await assert.rejects(
    requestAndConfirmCaptureStop(async (_method: string, path: string) =>
      path.includes("/disarm")
        ? { statusCode: 200, body: {} }
        : {
            statusCode: 200,
            body: {
              running: true,
              armed: false,
              mic_level_db: null,
              camera_health: {},
            },
          },
    ),
    /did not confirm/,
  );
});

test("backend requests have a bounded timeout", async (context) => {
  const server = createServer((_request, _response) => {});
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  context.after(() => server.close());
  const address = server.address();
  assert.ok(address && typeof address !== "string");

  await assert.rejects(
    requestBackend(`http://127.0.0.1:${address.port}`, "GET", "/pending", 30),
    /timed out/,
  );
});

test("only an explicitly owned child is stopped and awaited", async () => {
  let killCalls = 0;
  const child = {
    exitCode: null,
    once(event: string, listener: (...args: unknown[]) => void) {
      if (event === "exit") {
        this.exitListener = listener;
      }
    },
    removeListener() {},
    kill() {
      killCalls += 1;
      this.exitCode = 0;
      this.exitListener?.();
      return true;
    },
    exitListener: undefined as (() => void) | undefined,
  };

  assert.equal(await stopOwnedProcess(child, 100), true);
  assert.equal(killCalls, 1);
  assert.equal(await stopOwnedProcess(null, 100), true);
});

test("owned process shutdown reports a timeout", async () => {
  const child = {
    exitCode: null,
    once() {},
    removeListener() {},
    kill() {
      return true;
    },
  };
  assert.equal(await stopOwnedProcess(child, 20), false);
});
