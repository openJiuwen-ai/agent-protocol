// Trusted top-level document only. Never forward a browser credential or unsolicited Gateway events.
(() => {
  if (window !== top || location.hostname !== "127.0.0.1") return;
  const hash = document.currentScript.dataset.frameHash;
  const page = location.origin + "/api/application-plugins/opa-ui/assets/index.html";
  let ws;
  const pending = new Map();
  function connect() {
    const socket = new WebSocket("ws://" + location.host + "/ws");
    socket.onmessage = e => {
      let f;
      try { f = JSON.parse(e.data); } catch { return; }
      if (f.type === "res" && pending.get(f.id)?.socket === socket)
        pending.get(f.id).finish(f.ok, f.payload);
    };
    socket.onclose = () => {
      for (const entry of pending.values()) if (entry.socket === socket) entry.finish(false);
    };
    return socket;
  }

  window.addEventListener("message", async e => {
    if (e.origin !== "null" || e.data?.kind !== "opa.owner" || !e.ports[0] ||
        typeof e.data.key !== "string" || e.data.key.length !== 43) return;
    const frame = Array.from(document.querySelectorAll("iframe")).find(f => f.contentWindow === e.source);
    if (!frame || frame.src !== page) return;
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(e.data.key));
    if (Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,"0")).join("") !== hash) return;
    const port = e.ports[0];
    const active = () => frame.isConnected && frame.src === page && frame.contentWindow === e.source;
    port.onmessage = ({data}) => {
      if (!active() || !["opa.session.recover","opa.session.view","opa.session.register",
                         "opa.session.workspace"].includes(data?.method)) return;
      const {method, params, id:localId} = data;
      if (!params || typeof params !== "object" || !Number.isSafeInteger(localId)) return;
      if (!ws || ws.readyState >= WebSocket.CLOSING) ws = connect();
      const socket = ws, id = crypto.randomUUID();
      function finish(ok, payload) {
        clearTimeout(timer);
        pending.delete(id);
        if (active()) port.postMessage({id:localId, ok, payload});
      }
      const timer = setTimeout(() => { finish(false); socket.close(); }, params.action || params.password ? 45000 : 8000);
      pending.set(id, {socket, finish});
      const send = () => {
        if (pending.has(id) && active() && socket.readyState === WebSocket.OPEN)
          socket.send(JSON.stringify({type:"req", id, method, params}));
        else finish(false);
      };
      if (socket.readyState === WebSocket.OPEN) send();
      else socket.addEventListener("open", send, {once:true});
    };
    port.postMessage({ready:true});
  });
})();
