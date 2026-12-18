const http = require("node:http");

function createShutdownCoordinator(shutdown) {
  let pending;
  return (...args) => {
    if (!pending) {
      pending = Promise.resolve()
        .then(() => shutdown(...args))
        .finally(() => {
          pending = undefined;
        });
    }
    return pending;
  };
}

function runForPrimaryInstance(hasLock, start) {
  if (!hasLock) return Promise.resolve(false);
  return Promise.resolve()
    .then(start)
    .then(() => true);
}

function createExitCoordinator(shutdown, platform, onError) {
  const stopOnce = createShutdownCoordinator(shutdown);
  let pending;
  let allowWindowClose = false;
  let allowAppQuit = false;

  function exit(action, onCancelled, label) {
    if (!pending) {
      pending = stopOnce()
        .then((stopped) => {
          if (stopped) action();
          else onCancelled?.();
          return stopped;
        })
        .catch((error) => {
          onError?.(error, label);
          onCancelled?.();
          return false;
        })
        .finally(() => {
          pending = undefined;
        });
    }
    return pending;
  }

  return {
    closeWindow(event, closeWindow, onCancelled) {
      if (allowWindowClose) return Promise.resolve(true);
      event.preventDefault();
      return exit(
        () => {
          allowWindowClose = true;
          if (platform !== "darwin") allowAppQuit = true;
          closeWindow();
        },
        onCancelled,
        "window close",
      );
    },
    beforeQuit(event, quit, onCancelled, onAlreadyAllowed) {
      if (allowAppQuit) {
        onAlreadyAllowed?.();
        return Promise.resolve(true);
      }
      event.preventDefault();
      return exit(
        () => {
          allowAppQuit = true;
          allowWindowClose = true;
          quit();
        },
        onCancelled,
        "quit",
      );
    },
    beforeUpdate(restart, onCancelled) {
      return exit(
        () => {
          allowAppQuit = true;
          allowWindowClose = true;
          restart();
        },
        onCancelled,
        "update",
      );
    },
    windowOpened() {
      allowWindowClose = false;
    },
    allowsWindowClose() {
      return allowWindowClose;
    },
    allowsAppQuit() {
      return allowAppQuit;
    },
  };
}

function requestBackend(baseUrl, method, path, timeoutMs) {
  return new Promise((resolve, reject) => {
    const request = http.request(`${baseUrl}${path}`, { method }, (response) => {
      let text = "";
      response.setEncoding("utf8");
      response.on("data", (chunk) => {
        text += chunk;
      });
      response.on("end", () => {
        clearTimeout(timeout);
        let body = text;
        if (text) {
          try {
            body = JSON.parse(text);
          } catch {
            // Preserve a non-JSON backend response for the caller's error.
          }
        }
        resolve({ statusCode: response.statusCode, body });
      });
    });

    const timeout = setTimeout(
      () => request.destroy(new Error(`backend request timed out after ${timeoutMs} ms`)),
      timeoutMs,
    );
    request.once("error", (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    request.end();
  });
}

async function requestAndConfirmCaptureStop(request) {
  const disarmed = await request("POST", "/api/capture/disarm?immediate=true");
  if (disarmed.statusCode !== 200) {
    throw new Error(
      `capture stop returned HTTP ${disarmed.statusCode}: ${JSON.stringify(disarmed.body)}`,
    );
  }

  const response = await request("GET", "/api/capture/status");
  if (response.statusCode !== 200) {
    throw new Error(`capture status returned HTTP ${response.statusCode}`);
  }
  const status = response.body;
  if (
    !status ||
    status.running !== false ||
    status.armed !== false ||
    status.mic_level_db !== null ||
    !status.camera_health ||
    Object.keys(status.camera_health).length !== 0
  ) {
    throw new Error("backend did not confirm that capture devices are stopped");
  }
}

function stopOwnedProcess(child, timeoutMs) {
  if (!child || child.exitCode != null) return Promise.resolve(true);

  return new Promise((resolve) => {
    let settled = false;
    const finish = (stopped) => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      child.removeListener("exit", onExit);
      child.removeListener("error", onError);
      resolve(stopped);
    };
    const onExit = () => finish(true);
    const onError = () => finish(false);
    const timeout = setTimeout(() => finish(false), timeoutMs);

    child.once("exit", onExit);
    child.once("error", onError);
    try {
      if (!child.kill()) finish(child.exitCode != null);
    } catch {
      finish(false);
    }
  });
}

module.exports = {
  createExitCoordinator,
  createShutdownCoordinator,
  runForPrimaryInstance,
  requestAndConfirmCaptureStop,
  requestBackend,
  stopOwnedProcess,
};
