// Installed at the start of a raw HTML document, before application code.
(() => {
  "use strict";
  const bootstrap = new URL(location.href).searchParams.get("_boot");
  const channel = new MessageChannel();
  const pending = new Map();
  let sequence = 0;
  channel.port1.onmessage = ({ data }) => {
    const waiter = pending.get(data?.id);
    if (!waiter) return;
    pending.delete(data.id);
    clearTimeout(waiter.timer);
    if (data.ok) waiter.resolve(data.value);
    else waiter.reject(new Error(data.error));
  };
  if (bootstrap && parent !== window) {
    parent.postMessage(
      { kind: "zos.apps.open", bootstrap },
      new URL(location.href).origin,
      [channel.port2],
    );
  }
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[data-zos-page]");
    if (!bootstrap || !link || event.defaultPrevented || event.button !== 0)
      return;
    event.preventDefault();
    channel.port1.postMessage({ page: link.dataset.zosPage });
  });
  function request(method, args) {
    return new Promise((resolve, reject) => {
      if (!bootstrap || parent === window)
        throw new Error("Open this app from its ZOS host page");
      const id = ++sequence;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error("ZOS data request timed out"));
      }, 30000);
      pending.set(id, { resolve, reject, timer });
      channel.port1.postMessage({ id, method, args });
    });
  }
  async function subscribe(collection, callback) {
    if (typeof callback !== "function")
      throw new TypeError("Expected a callback");
    let active = true,
      revision = -1,
      timer;
    async function poll() {
      const page = await request("query", { collection });
      if (active && page.revision !== revision) {
        revision = page.revision;
        await callback(page);
      }
    }
    async function tick() {
      try {
        await poll();
      } catch (error) {
        console.warn("ZOS subscription:", error.message);
      } finally {
        if (active) timer = setTimeout(tick, 3500);
      }
    }
    await poll();
    timer = setTimeout(tick, 3500);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }
  window.zos = Object.freeze({
    db: Object.freeze({
      get: (collection, id) => request("get", { collection, id }),
      put: (collection, id, doc, { merge = false } = {}) =>
        request("put", { collection, id, doc, merge }),
      delete: (collection, id) => request("delete", { collection, id }),
      query: (collection, { where = {}, limit = 50, cursor = null } = {}) =>
        request("query", { collection, where, limit, cursor }),
      subscribe,
    }),
  });
})();
