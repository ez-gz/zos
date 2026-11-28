const frame = document.querySelector("#app-frame");
const panel = document.querySelector("#app-host");
const endpoint = panel.dataset.api;
const csrf = panel.dataset.csrf;
const bootstrap = panel.dataset.boot;
const plain = value => value !== null && typeof value === "object" && Object.getPrototypeOf(value) === Object.prototype;
const identifier = value => typeof value === "string" && value.length > 0 && value.length <= 200 && !value.includes("\0");
function keys(value, required, optional = []) {
  return plain(value) && required.every(k => Object.hasOwn(value,k))
    && Object.keys(value).every(k => required.includes(k) || optional.includes(k));
}
function valid({method, args}) {
  if (!plain(args) || !identifier(args.collection)) return false;
  if (method === "get" || method === "delete") return keys(args,["collection","id"]) && identifier(args.id);
  if (method === "put") return keys(args,["collection","id","doc"],["merge"]) && identifier(args.id)
    && plain(args.doc) && (!Object.hasOwn(args,"merge") || typeof args.merge === "boolean");
  return method === "query" && keys(args,["collection"],["where","limit","cursor"])
    && (!Object.hasOwn(args,"where") || plain(args.where))
    && (!Object.hasOwn(args,"limit") || (Number.isInteger(args.limit) && args.limit >= 1 && args.limit <= 100))
    && (args.cursor == null || identifier(args.cursor));
}
function openChannel(event) {
  if (event.source !== frame.contentWindow || event.origin !== "null"
      || !keys(event.data,["kind","bootstrap"]) || event.data.kind !== "zos.apps.open"
      || event.data.bootstrap !== bootstrap || event.ports.length !== 1) return;
  window.removeEventListener("message",openChannel);
  // This port belongs to the original document. A later navigation cannot receive its replies.
  const port = event.ports[0];
  port.onmessage = async ({data}) => {
    if (!keys(data,["id","method","args"]) || !Number.isSafeInteger(data.id) || data.id < 1) return;
    try {
      if (!valid(data)) throw new Error("Invalid app data request");
      const response = await fetch(endpoint, {method:"POST", headers:{"Content-Type":"application/json",
        "X-CSRF-Token":csrf}, body:JSON.stringify({method:data.method,args:data.args})});
      const value = await response.json();
      if (!response.ok) throw new Error(value.error || "ZOS data request failed");
      port.postMessage({id:data.id,ok:true,value});
    } catch (error) {
      port.postMessage({id:data.id,ok:false,error:error.message});
    }
  };
}
window.addEventListener("message",openChannel);
frame.src = panel.dataset.entry;
