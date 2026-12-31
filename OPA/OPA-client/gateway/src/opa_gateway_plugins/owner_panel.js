(() => {
  "use strict";
  if (window.top !== window || document.getElementById("opa-owner-panel")) return;
  const host = document.createElement("aside");
  host.id = "opa-owner-panel";
  const root = host.attachShadow({mode: "open"});
  root.innerHTML = `<style>
    :host{all:initial;position:fixed;right:20px;bottom:72px;z-index:2147483000;
      font:14px/1.55 system-ui,sans-serif;color:#182a36}
    :host([hidden]){display:none!important}
    *{box-sizing:border-box}
    button,textarea{font:inherit} button{cursor:pointer;border:1px solid #d4dfe3;
      border-radius:9px;background:white;color:#164555;padding:7px 11px}
    button:hover{filter:brightness(.95)} button:focus-visible,textarea:focus-visible{outline:3px solid #82bed3}
    button:disabled{opacity:.55;cursor:wait} button.primary{background:#105c60;color:white;border-color:#105c60}
    #toggle{float:right;box-shadow:0 3px 15px #15334429;padding:10px 16px;border-radius:24px}
    section{border:1px solid #dce4e7;background:#f3f7f8;width:min(384px,calc(100vw - 40px));border-radius:16px;
      max-height:calc(100dvh - 148px);overflow:auto;margin-bottom:10px;box-shadow:0 12px 44px #142f4029}
    header{position:sticky;top:0;display:flex;align-items:center;gap:8px;padding:14px;background:white}
    strong{font-size:16px;flex:1} article{background:white;border:1px solid #e1eaed;
      border-radius:12px;margin:10px;padding:14px;overflow-wrap:anywhere}
    p{white-space:pre-wrap;margin:8px 0} small,output{display:block;color:#466573;font-size:13px;padding:8px 14px}
    output:empty{display:none} b{color:#105c60} footer{display:flex;gap:6px;flex-wrap:wrap}
    textarea{width:100%;border:1px solid #b8cbd0;border-radius:8px;resize:vertical;padding:8px;margin-bottom:6px}
  </style><section hidden aria-label="秘书待办"><header><strong>秘书待办</strong>
    <button id="refresh">刷新</button><button id="close" aria-label="收起">×</button></header>
    <output aria-live="polite"></output><div></div><small></small></section>
    <button class="primary" id="toggle" aria-expanded="false">秘书待办</button>`;
  document.body.append(host);
  const find = sel => root.querySelector(sel);
  const panel = find("section"), toggle = find("#toggle"), list = find("div"), status = find("output");
  const pending = new Map(), drafts = new Map(), busy = new Set();
  const labels = {queued:"已受理，等待交付", dispatching:"交付中", delivered:"已交付宿主",
                  failed:"交付失败", unknown:"交付结果未知，请核查原任务"};
  let socket, seq = 0, version = 0, retry = 500, last, timer, epoch, snapshot;
  Object.assign(labels, {pending:"等待处理",accepted:"已接受，等待宿主确认",consumed:"原操作已消费决定",
    expired:"已过期",withdrawn:"已撤回",rejected:"已拒绝"});
  function clearAccount() {
    drafts.clear();
    busy.clear();
    last = snapshot = null;
    clearTimeout(timer);
    list.replaceChildren();
    status.textContent = "";
    toggle.textContent = "秘书待办";
  }
  function request(name, params = {}, issued = epoch) {
    return new Promise((resolve, reject) => {
      if (socket.readyState !== 1) return reject(Error("连接中断"));
      const id = "opa-owner-" + (++seq);
      const timeout = setTimeout(() => finish({}), 10000);
      function finish(response) {
        pending.delete(id);
        clearTimeout(timeout);
        if (response.ok) resolve(response.payload);
        else reject(Error("未确认操作结果，请刷新核对"));
      }
      pending.set(id, finish);
      const method = name === "account" ? "opa.session.recover" : "opa.owner." + name;
      if (name !== "account" && issued != null) params = {...params, epoch:issued};
      socket.send(JSON.stringify({type:"req", id, method, params}));
    });
  }
  function show(open) {
    panel.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    if (open) refresh();
  }
  toggle.onclick = () => show(panel.hidden);
  find("#close").onclick = () => show(false);
  find("#refresh").onclick = () => refresh();
  host.addEventListener("keydown", e => { if (e.key === "Escape") show(false); });
  async function track(id) {
    clearTimeout(timer);
    try {
      const result = await request("status", {interaction_id:id});
      if (id !== last) return;
      const state = result.state || result.delivery;
      status.textContent = labels[state] || "请核对原任务";
      if (["queued","dispatching","accepted"].includes(state)) timer = setTimeout(() => track(id), 1600);
    } catch (err) { status.textContent = err.message; }
  }
  function card(item, grant) {
    const issued = epoch;
    const id = item.interaction_id, el = document.createElement("article");
    const title = document.createElement("b"), body = document.createElement("p");
    title.textContent = grant ? "会话授权" : ({notice:"知会",ask:"需要回答",confirm:"披露确认",permission:"工具审批",resource:"工作区操作审批"})[item.type];
    if (item.cardName || item.profile_id) title.textContent += " · " + (item.cardName || item.profile_id);
    body.textContent = item.content;
    el.append(title, body);
    const preview = item.preview;
    if (preview?.recipient) {
      const contact = preview.recipient;
      const details = document.createElement("p");
      details.textContent = ["收件人", contact.name, contact.role, contact.address, contact.card].filter(Boolean).join(" · ");
      el.insertBefore(details, body);
    }
    const actions = document.createElement("footer");
    function action(text, params, primary = false) {
      const button = document.createElement("button");
      if (primary) button.className = "primary";
      button.textContent = text;
      button.disabled = busy.has(id);
      button.onclick = async () => {
        if (issued !== epoch || busy.has(id)) return;
        const values = params();
        if (values.answer === "") return;
        busy.add(id);
        actions.querySelectorAll("button").forEach(b => b.disabled = true);
        try {
          await request(grant ? "revoke" : "action", {interaction_id:id, ...values}, issued);
          if (issued !== epoch) return;
          drafts.delete(id);
          last = grant ? null : id;
          if (grant) status.textContent = "会话授权已撤销";
          else track(id);
        } catch (err) { status.textContent = err.message; }
        finally { busy.delete(id); refresh(); }
      };
      actions.append(button);
    }
    if (grant) action("撤销授权", () => ({}));
    else if (item.type === "ask") {
      const input = document.createElement("textarea");
      input.setAttribute("aria-label","回答");
      input.value = drafts.get(id) || "";
      input.oninput = () => drafts.set(id, input.value);
      el.append(input);
      action("发送回答", () => ({answer:input.value.trim()}), true);
    } else if (["permission","confirm","resource"].includes(item.type)) {
      action("批准一次", () => ({decision:"approve"}), true);
      if (item.type === "permission" && item.scopes?.includes("session")) action("本会话批准", () => ({decision:"approve",scope:"session"}));
      action("拒绝", () => ({decision:"decline"}));
    }
    el.append(actions);
    return el;
  }
  function reception(row) {
    const issued = epoch, el = document.createElement("article");
    el.textContent = "接待中 · " + row.sender + " · " + row.cardName;
    const done = document.createElement("button");
    done.textContent = "关闭接待";
    done.onclick = async () => {
      if (issued !== epoch) return;
      done.disabled = true;
      try {
        await request("close_local", {conversation_id:row.conversation_id}, issued);
        await refresh();
      } catch (err) {
        if (issued === epoch) status.textContent = err.message;
        done.disabled = false;
      }
    };
    el.append(done);
    return el;
  }
  async function refresh(poll = false) {
    const n = ++version;
    try {
      const account = personal ? await request("account") : {agentOnline:true};
      if (n !== version) return;
      if (epoch !== account.epoch) clearAccount();
      epoch = account.epoch;
      host.hidden = !account.agentOnline;
      if (host.hidden) { clearAccount(); return; }
      const [todo, grants, active] = await Promise.all([request("snapshot"), request("grants"),
        account.personalWeb ? request("receptions") : {items:[]}]);
      if (n !== version) return;
      const next = JSON.stringify([todo, grants, active]);
      if (poll && snapshot === next) return;
      snapshot = next;
      const ids = new Set(todo.items.map(i => i.interaction_id));
      for (const id of drafts.keys()) if (!ids.has(id)) drafts.delete(id);
      toggle.textContent = "秘书待办 · " + ids.size;
      list.replaceChildren(...todo.items.map(i => card(i, false)), ...grants.items.map(i => card(i, true)), ...active.items.map(reception));
      find("small").textContent = ids.size ? "请核对操作、收件人和披露内容。" : "当前没有待处理事项";
    } catch (err) {
      if (n !== version) return;
      snapshot = null;
      list.replaceChildren();
      find("small").textContent = err.message;
    }
  }
  function connect() {
    const ws = socket = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
    ws.onopen = () => { retry = 500; refresh(); };
    ws.onmessage = ({data}) => {
      let frame;
      try { frame = JSON.parse(data); } catch { return; }
      if (frame.type === "res") pending.get(frame.id)?.(frame);
      if (frame.event === "opa.owner.changed") refresh();
    };
    ws.onclose = () => {
      version++;
      for (const finish of pending.values()) finish({});
      clearAccount();
      host.hidden = true;
      toggle.textContent = "秘书待办 · 重连中";
      find("small").textContent = "连接中断，正在重新连接";
      setTimeout(connect, retry);
      retry = Math.min(15000, 2 * retry);
    };
  }
  const personal = document.currentScript?.hasAttribute("data-personal");
  host.hidden = true;
  if (personal) setInterval(() => {
    if (socket?.readyState === 1 && !pending.size) refresh(true);
  }, 4000);
  connect();
})();
