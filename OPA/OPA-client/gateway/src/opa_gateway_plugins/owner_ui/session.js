(() => {
  if (location.hostname !== "127.0.0.1") return;
  // Gateway 0.1.2 may embed application assets without a sandbox. Reload
  // only our own same-origin frame before sending any handshake or login data.
  if (window.origin !== "null") {
    const frame = window.frameElement;
    const page = location.origin + "/api/application-plugins/opa-ui/assets/index.html";
    if (parent === top && frame?.tagName === "IFRAME" && frame.src === page &&
        location.href === page && !frame.hasAttribute("sandbox")) {
      frame.setAttribute("sandbox", "allow-scripts allow-forms");
      frame.src = page;
    }
    return;
  }
  const $ = selector => document.querySelector(selector);
  const badge = $("#badge"), input = $("#loginPassword"), select = $("#secretaryPage select");
  const element = (tag, text) => {
    const el = document.createElement(tag);
    el.textContent = text;
    return el;
  };
  const pending = new Map();
  let channel, connected = false, sequence = 0;
  const frameKey = document.currentScript.dataset.frameKey;
  function handshake() {
    if (connected) return;
    channel?.port1.close();
    channel = new MessageChannel();
    channel.port1.onmessage = receive;
    parent.postMessage({kind:"opa.owner", key:frameKey}, new URL(location.href).origin, [channel.port2]);
    setTimeout(handshake, 2500);
  }
  function receive({data}) {
    if (data.ready) {
      connected = true;
      refresh();
      return;
    }
    const item = pending.get(data.id);
    if (!item) return;
    pending.delete(data.id);
    clearTimeout(item.timer);
    if (data.ok) item.resolve(data.payload);
    else item.reject(new Error(data.payload?.reason || "rejected"));
  }
  function request(method, params) {
    if (!connected) return Promise.reject(new Error("disconnected"));
    return new Promise((resolve, reject) => {
      const id = ++sequence;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error("timeout"));
      }, params.action || params.password ? 46000 : 9000);
      pending.set(id, {resolve, reject, timer});
      channel.port1.postMessage({id, method, params});
    });
  }

  const username = $("#username");
  let dynamic = false, epoch, switching = false, canRegister = false, personal = false;
  const signup = $("#registration"), newUser = $("#newUsername"), newAgent = $("#newAgent"),
    newProfile = $("#newProfile"), newPassword = $("#newPassword"), repeatPassword = $("#repeatPassword");
  function registrationMode(show) {
    input.value = "";
    signup.reset();
    delete newAgent.dataset.edited;
    delete newProfile.dataset.edited;
    $("#registered").textContent = $("#error").textContent = "";
    signup.hidden = !show;
    $("#loginForm").hidden = show || input.disabled;
    document.body.classList.toggle("registering", show);
    $("h1").textContent = show ? "注册组织账号" : "OPA 协作";
    if (show) {
      $("#info").textContent = "将在组织中心创建账号。注册成功后，请用新账号登录 OPA。";
      newUser.value = username.value.trim();
      generateNames();
      newUser.focus();
    } else {
      $("#info").textContent = "登录组织账号后，自动载入默认 Agent 和名片。";
    }
  }
  function generateNames() {
    const name = newUser.value.trim().toLowerCase();
    if (!newAgent.dataset.edited) newAgent.value = name ? ("a-" + name.replace(/[^a-z0-9-]/g, "-")).slice(0,63) : "";
    if (!newProfile.dataset.edited) newProfile.value = name ? name + " 的名片" : "";
  }
  newUser.oninput = generateNames;
  for (const field of [newAgent,newProfile]) field.oninput = () => {
    if (field.value) field.dataset.edited = "true";
    else delete field.dataset.edited;
  };
  $("#register").onclick = () => {
    if (canRegister && !busy) registrationMode(true);
  };
  $("#backToLogin").onclick = () => {
    if (busy) return;
    registrationMode(false);
    username.focus();
  };
  signup.onsubmit = async event => {
    event.preventDefault();
    if (busy || signup.hidden || !canRegister || signedIn) return;
    const error = $("#error");
    if (newPassword.value !== repeatPassword.value) {
      error.textContent = "两次密码不一致，请重新确认。";
      repeatPassword.value = "";
      repeatPassword.focus();
      return;
    }
    const name = newUser.value.trim().toLowerCase();
    const params = {epoch, username:name, password:newPassword.value, agent:newAgent.value,
      profile:newProfile.value.trim(), visible:$("#publish").checked};
    newPassword.value = repeatPassword.value = "";
    error.textContent = "";
    busy = true;
    for (const field of signup.elements) field.disabled = true;
    $("#createAccount").textContent = "正在注册…";
    let result;
    try {
      result = await request("opa.session.register", params);
    } catch {
      // The Center may already have committed this request. Never submit it a second time.
    } finally {
      params.password = "";
      busy = false;
      for (const field of signup.elements) field.disabled = false;
      $("#createAccount").textContent = "注册账号";
    }
    if (result?.epoch) epoch = result.epoch;
    const messages = {
      taken:"账号、Agent 名称或名片名已被占用，请修改后重新输入密码。",
      invalid:"注册信息有误，请检查账号、Agent 名称和名片名，再重新输入密码。",
      closed:"组织中心未开放自助注册，请联系管理员。",
      limited:"注册请求过于频繁，请稍后再试。"
    };
    if (Object.hasOwn(messages, result?.registration)) {
      error.textContent = messages[result.registration];
      error.scrollIntoView({block:"nearest"});
      return;
    }
    registrationMode(false);
    username.value = name;
    if (result?.registration === "created" && result.username === name) {
      $("#registered").textContent = "账号 " + name + " 注册成功，请输入密码登录。";
    } else {
      error.textContent = "未能确认注册结果，请先尝试登录，避免重复注册。";
      if (!result?.epoch) refresh();
    }
    input.focus();
  };
  let tab = "account", revision = 0, signedIn = false, state, busy = false;
  const labels = {
    online:["已登录",""],
    disconnected:["连接中断","连接中断，正在重试。请检查网络及本机窗口授权。"],
    recovering:["恢复中","正在恢复 Agent 在线租约。"],
    login_required:["请重新登录","登录已失效，请输入组织密码恢复协作。"]
  };
  function presence(node, online) {
    node.textContent = online == null ? "未知" : online ? "在线" : "离线";
    node.classList.toggle("on", !!online);
  }
  const folderForm = $("#workspaceForm"), folderChoice = $("#workspaceChoice"),
    reception = $("#workspaceCard"), policyFile = $("#workspacePolicy"),
    review = $("#workspaceReview"), result = $("#workspaceResult");
  let setupVersion = 0, approval, cards = [];
  const policyErrors = new Map(Object.entries({
    invalid_card:"请选择本人的有效接待名片。",
    invalid_file:"请选择非空的 UTF-8 编码 .yaml 或 .yml 文件，最大 64 KiB。",
    invalid_yaml:"无法解析权限文件。请检查 YAML 语法，避免重复字段和别名。",
    single_profile:"此页面只支持一个接待策略。多个策略请使用外部配置。",
    invalid_policy:"请检查权限文件中的 profiles、版本、回复范围和披露规则。",
    reception_busy:"秘书正在处理旧任务。请等本轮处理结束，再重新预览并绑定。",
    unsupported_grants:"此页面不支持额外目录授权或转问，请使用外部配置。",
    example_address:"文件仍含示例地址。请将 reply.to 改成真实访客地址，并核对 send 中的账号和名片。",
    invalid_visitor:"请在 reply.to 逐一填写访客地址，格式为对方Agent短名/jiuwen@本组织域名。",
    wrong_owner:"send.agent 与当前登录的 Agent 不一致，请选择本人的权限文件。",
    invalid_target:"请检查 send.to 的对方 Agent 短名和 send.card 的公开名片名称。"
  }));
  function setupNotice(message, status = "") {
    result.dataset.status = status;
    result.textContent = message;
  }
  function invalidatePreview() {
    setupVersion++;
    approval = null;
    review.hidden = true;
    $("#workspaceSummary").textContent = $("#workspaceDetails").textContent = "";
    setupNotice("");
  }
  function resetWorkspace() {
    invalidatePreview();
    folderForm.hidden = $("#policyField").hidden = true;
    folderChoice.replaceChildren();
    reception.replaceChildren();
    $("#workspaceInputs").textContent = "";
    policyFile.value = "";
    policyFile.disabled = true;
    policyFile.required = false;
    cards = [];
  }
  async function readPolicy() {
    if (!reception.value) return "";
    const file = policyFile.files[0];
    if (!file || !/\.ya?ml$/i.test(file.name) || !file.size || file.size > 65536) throw new Error("invalid_file");
    try {
      return new TextDecoder("utf-8", {fatal:true}).decode(await file.arrayBuffer());
    } catch {
      throw new Error("invalid_file");
    }
  }
  async function workspaceRequest(action, apply) {
    const approved = approval;
    invalidatePreview();
    const version = setupVersion;
    const current = () => version === setupVersion && signedIn;
    setupNotice(action === "bind" ? "正在保存个人副本…" : "正在核对工作文件夹…");
    try {
      const params = {action, epoch};
      if (action !== "list") {
        params.choice = folderChoice.value;
        params.card = reception.value;
        params.policy = await readPolicy();
        if (!current()) return;
        if (action === "bind") params.approval = approved;
      }
      const response = await request("opa.session.workspace", params);
      if (!current()) return;
      setupNotice("");
      apply(response, params);
    } catch (error) {
      if (current()) setupNotice(policyErrors.get(error.message) || (action === "bind"
        ? "未能确认绑定。请先检查账号页的绑定状态，若未绑定，请重新预览后再确认。"
        : "无法读取工作文件夹，请检查当前账号、目录和工具依赖。"), "error");
    }
  }
  $("#chooseWorkspace").onclick = () => {
    folderForm.hidden = true;
    policyFile.value = "";
    workspaceRequest("list", data => {
      folderChoice.replaceChildren(new Option("请选择本人使用的目录", ""));
      for (const name of data.choices) folderChoice.add(new Option(name, name));
      reception.replaceChildren(new Option("仅本人使用，不启用接待策略", ""));
      if (cards.length) {
        const prompt = new Option("请选择本人使用或同时启用秘书接待", "");
        prompt.disabled = true;
        reception.prepend(prompt);
        reception.selectedIndex = 0;
        for (const card of cards) reception.add(new Option("同时启用秘书接待 · " + card, card));
      }
      reception.onchange();
      folderForm.hidden = !data.choices.length;
      if (folderForm.hidden) setupNotice("未找到可用目录。请将个人模板放在 " + data.inputs + " 下再刷新。");
      $("#workspaceInputs").textContent = data.inputs;
    });
  };
  reception.onchange = () => {
    invalidatePreview();
    policyFile.value = "";
    policyFile.required = !!reception.value;
    $("#policyField").hidden = policyFile.disabled = !reception.value;
  };
  folderChoice.onchange = policyFile.onchange = invalidatePreview;
  folderForm.onsubmit = event => {
    event.preventDefault();
    if (reception.selectedOptions[0]?.disabled) {
      setupNotice("请选择接待权限。", "error");
      return;
    }
    workspaceRequest("preview", (data, params) => {
      const lines = ["当前身份 · " + $("#agent").textContent, "工作文件夹 · " + params.choice];
      for (const [name, roles] of Object.entries(data.resources)) {
        const access = roles.filter(r => data.card || r === "owner");
        if (access.length) lines.push(name + " · " + access.map(r => r === "owner" ? "本人" : "秘书").join("、"));
      }
      for (const [tool, operations] of Object.entries(data.tools)) lines.push(tool + " · " + operations.join("、"));
      if (data.disabled.length) lines.push("已停用 · " + data.disabled.join("、"));
      if (data.policy) {
        const {profile, send, reply, disclosure} = data.policy;
        lines.push("", "权限文件 · " + policyFile.files[0].name, "接待名片 · " + data.card + " → " + profile);
        for (const rule of reply) {
          const types = (rule.types || ["ask", "final"]).map(t => t === "ask" ? "补问" : "正式回复");
          lines.push("接待 · " + rule.to + " · " + types.join("、") + " · " + rule.scope);
        }
        for (const rule of send) lines.push("主人外发 · " + rule.to + "（" + rule.card + "）· " + rule.scope);
        if (disclosure.deny.length) lines.push("禁止披露 · " + disclosure.deny.join("、"));
        if (disclosure.softdeny.length) lines.push("默认拒绝 · " + disclosure.softdeny.join("、"));
        lines.push(disclosure.allow_confirm ? "秘书外发须本人确认。" : "禁止秘书外发。");
        lines.push("确认绑定后，秘书立即按此策略接待新任务。已有任务和审批不会获得新权限。");
      } else lines.push("仅本人使用，无需上传权限文件。可发起委托、查询任务和回答补问，不启用秘书接待。");
      $("#workspaceSummary").textContent = lines.join("\n");
      $("#workspaceDetails").textContent = [data.source, params.policy, data.approval].filter(Boolean).join("\n\n");
      approval = data.approval;
      review.hidden = false;
    });
  };
  $("#bindWorkspace").onclick = () => {
    if (!approval) return;
    workspaceRequest("bind", data => {
      resetWorkspace();
      $("#workspaceSetup").hidden = true;
      setupNotice("已绑定个人副本 · " + data.folder + (data.policyConfigured ?
        "\n接待策略已启用，新任务立即生效。" : "") + "\n请新建 Work 会话使用已授权的资源。", "success");
      refresh();
    });
  };
  let resetVersion = null;
  const askReset = $("#askResetWorkspace"), confirmReset = $("#confirmResetWorkspace");
  function showResetReview(show) {
    askReset.hidden = show;
    $("#workspaceResetReview").hidden = !show;
  }
  askReset.onclick = () => {
    showResetReview(true);
    $("#cancelResetWorkspace").focus();
  };
  $("#cancelResetWorkspace").onclick = () => {
    showResetReview(false);
    askReset.focus();
  };
  confirmReset.onclick = async () => {
    if (!resetVersion || busy || confirmReset.disabled) return;
    const version = resetVersion, owner = epoch;
    busy = confirmReset.disabled = $("#cancelResetWorkspace").disabled = true;
    setupNotice("正在解除工作目录绑定…");
    try {
      const data = await request("opa.session.workspace", {action:"reset", epoch, version});
      if (owner !== epoch) return;
      render(data);
      setupNotice("已解除绑定，原文件已保留。请选择新的工作目录，绑定后请新建 Work 会话。", "success");
      $("#chooseWorkspace").focus();
    } catch (error) {
      showResetReview(false);
      setupNotice(error.message === "reset_busy"
        ? "当前有任务正在处理，请等任务结束后再重置。"
        : "未能确认重置结果，请核对当前账号和绑定状态。", "error");
    } finally {
      busy = confirmReset.disabled = $("#cancelResetWorkspace").disabled = false;
    }
  };
  function render(data) {
    const next = Object.hasOwn(labels, data?.state) ? data.state : "disconnected";
    const ownerChanged = !!data && epoch !== data.epoch;
    if (data) {
      dynamic = data.webAccountLogin === true;
      personal = data.personalWeb === true;
      epoch = data.epoch;
    }
    const changed = state !== next || ownerChanged;
    canRegister = dynamic && next === "login_required" && data?.registrationSupported === true;
    if ((!canRegister || ownerChanged) && !signup.hidden) registrationMode(false);
    $("#registerEntry").hidden = !canRegister;
    if (ownerChanged || !canRegister) $("#registered").textContent = "";
    state = next;
    signedIn = data?.userOnline ?? ["online","recovering"].includes(state);
    const initial = state === "login_required" && data.expiresAt === null;
    badge.dataset.state = state;
    badge.textContent = initial ? "请登录" : labels[state][0];
    $("#account").textContent = data?.account || "—";
    $("#agent").textContent = data?.agent || "—";
    if (data?.userRevision) $("#agent").textContent += " · 账号版本 " + data.userRevision;
    presence($("#userState"), data ? signedIn : null);
    presence($("#agentState"), data ? data.agentOnline ?? state === "online" : null);
    $(".identity").hidden = dynamic && !signedIn;
    if (signup.hidden) $("#info").textContent = initial && dynamic ? "登录组织账号后，自动载入默认 Agent 和名片。" :
      initial ? "输入组织密码以启用 OPA 协作。" : labels[state][1];
    $("#profiles").hidden = !dynamic || !signedIn;
    $("#profiles").textContent = !dynamic || !signedIn ? "" :
      data.profiles?.length ? "已启用的公开名片 · " + data.profiles.join("、") : "当前 Agent 没有已启用的公开名片。";
    if (personal && signedIn) {
      $("#profiles").hidden = false;
      const publication = data.workspaceBound == null ? "读取失败" : data.workspaceBound ? "已绑定" : "未绑定";
      $("#profiles").textContent += ($("#profiles").textContent ? " · " : "") + "个人工作文件夹" + publication +
        (data.policyConfigured ? " · 接待策略已启用" : " · 尚未配置接待策略");
    }
    const setup = data?.workspaceSetup === true && state === "online";
    const version = state === "online" && data?.workspaceBound ? data.workspaceResetVersion : null;
    if (ownerChanged || resetVersion !== version) showResetReview(false);
    resetVersion = version;
    $("#workspaceReset").hidden = !version;
    if (ownerChanged || !signedIn) resetWorkspace();
    if (setup) cards = data.profiles || [];
    $("#workspaceSetup").hidden = !setup;
    $("#switch").hidden = !dynamic;
    $("#expiry").textContent = signedIn && data.expiresAt ?
      "登录有效至 " + new Date(data.expiresAt * 1000).toLocaleString() : "";
    $("#login").textContent = initial ? "登录 OPA" : "重新登录";
    input.disabled = dynamic ? state !== "login_required" : !["login_required","recovering"].includes(state);
    $("#loginForm").hidden = input.disabled || !signup.hidden;
    $("#usernameField").hidden = username.disabled = !dynamic || input.disabled;
    username.required = !username.disabled;
    if (username.disabled || ownerChanged) username.value = "";
    if (ownerChanged) switchTab("account");
    if (input.disabled) input.value = "";
    if (changed && signedIn) $("#error").textContent = "";
    $("nav").hidden = !signedIn;
    document.body.classList.toggle("signed-in", signedIn);
    if (!signedIn && (changed || tab !== "account")) switchTab("account");
    $("#signout").hidden = data?.fixedAccount || !signedIn || !$("#confirmBox").hidden;
    if (changed && state === "online" && tab === "account" && !setup) switchTab("secretary");
  }
  async function refresh(params = {}) {
    if (busy) return;
    busy = true;
    $("#login").disabled = $("#confirm").disabled = true;
    if (params.password || params.action) $("#error").textContent = "";
    try {
      if ((dynamic || personal) && (params.action || params.password)) params.epoch = epoch;
      const data = await request("opa.session.recover", params);
      render(data);
      if (params.action) {
        if (switching) username.focus();
        $("#error").textContent = data.logoutConfirmed ? "" : "本机已退出，组织中心尚未确认下线。";
      }
    } catch {
      if (params.password) $("#error").textContent = "登录失败，请检查密码、网络和账号绑定后重试。";
      else if (params.action) $("#error").textContent = "未能确认退出，请核对登录状态。";
      else render(null);
    } finally {
      busy = $("#login").disabled = $("#confirm").disabled = false;
    }
  }
  function confirmLogout(show) {
    $("#confirmBox").hidden = !show;
    $("#signout").hidden = show || !signedIn;
  }
  function askLogout(change) {
    switching = change;
    $("#warning").textContent = (change ? "切换前会先退出当前账号。" : "退出后将停止当前 Agent 的 OPA 协作。") +
      "正在处理的任务可能中断。普通聊天和本机工作区将保留。";
    $("#confirm").textContent = change ? "退出并切换" : "确认退出";
    confirmLogout(true);
  }
  $("#switch").onclick = () => askLogout(true);
  $("#logout").onclick = () => askLogout(false);
  $("#cancel").onclick = () => confirmLogout(false);
  $("#confirm").onclick = () => refresh({action:"logout"});
  $("#loginForm").onsubmit = e => {
    e.preventDefault();
    if (busy || !input.value || input.disabled || !signup.hidden) return;
    $("#registered").textContent = "";
    $("#error").textContent = "";
    refresh(dynamic ? {username:username.value.trim(), password:input.value} : {password:input.value});
    input.value = "";
  };

  // Ignore late responses after a switch or sign-out.
  async function read(params, apply) {
    const current = ++revision;
    if (dynamic || personal) params.epoch = epoch;
    $("#notice").textContent = "正在加载…";
    try {
      const data = await request("opa.session.view", params);
      if (current !== revision || !signedIn) return;
      $("#notice").textContent = "";
      apply(data);
    } catch {
      if (current !== revision) return;
      $("#notice").textContent = tab === "calendar" ? "日历读取失败，请检查绑定和日历服务。" : "会话读取失败，请刷新重试。";
    }
  }
  function loadMessages(before) {
    const list = $("#messages");
    if (!before) list.replaceChildren();
    const params = {view:"secretary", conversation:select.value};
    if (before) params.before = before;
    read(params, data => {
      const oldHeight = list.scrollHeight;
      $("#earlier")?.remove();
      const items = document.createDocumentFragment();
      if (data.before) {
        const earlier = element("button", "加载更早的消息");
        earlier.id = "earlier";
        earlier.onclick = () => loadMessages(data.before);
        items.append(earlier);
      }
      for (const msg of data.messages) {
        const row = document.createElement("article");
        if (msg.kind !== "request") row.className = "mine";
        const label = {request:"对方", reply:"我的秘书", update:"秘书追问", event:"任务状态"}[msg.kind];
        row.append(element("small", label + " · " + new Date(msg.at).toLocaleString()),
          element("div", msg.text || "（无可展示文本）"));
        items.append(row);
      }
      if (!data.messages.length) items.append(element("p", "暂无消息"));
      list.prepend(items);
      list.scrollTop = list.scrollHeight - (before ? oldHeight : 0);
    });
  }
  select.onchange = () => loadMessages();
  function loadSessions() {
    const prior = select.value;
    select.replaceChildren();
    $("#messages").replaceChildren();
    $("#secretaryPage").hidden = true;
    $("#summary").textContent = "只读";
    read({view:"secretary"}, ({sessions}) => {
      $("#summary").textContent = sessions.length + " 个会话 · 只读";
      if (!sessions.length) {
        $("#notice").textContent = "还没有收到 OPA 会话。";
        return;
      }
      for (const s of sessions) {
        const label = [s.closed ? "已结束" : "接待中", s.id.slice(-6), s.sender, s.profile].join(" · ");
        select.add(new Option(label, s.id, false, s.id === prior));
      }
      $("#secretaryPage").hidden = false;
      loadMessages();
    });
  }

  const today = () => new Date(Date.now() + 8 * 3600000).toISOString().slice(0,10);
  const pad = n => String(n).padStart(2,"0");
  let day = today(), events = [];
  for (const w of "一二三四五六日") $("#weeks").append(element("span", w));
  function eventsOn(key) {
    return events.filter(e => e.start.slice(0,10) <= key && e.end > key + "T00:00:00+08:00");
  }
  function drawMonth() {
    const [year, month] = day.split("-").map(Number);
    $("#month").textContent = year + " 年 " + month + " 月";
    const grid = $("#days");
    grid.replaceChildren();
    const offset = (new Date(Date.UTC(year, month-1, 1)).getUTCDay() + 6) % 7;
    const days = new Date(Date.UTC(year, month, 0)).getUTCDate();
    for (let i = 1; i <= days; i++) {
      const key = day.slice(0,8) + pad(i);
      const count = eventsOn(key).length;
      const button = element("button", i);
      if (i === 1) button.style.gridColumnStart = offset + 1;
      if (key === today()) button.className = "today";
      button.setAttribute("aria-label", key + "，" + count + " 项日程");
      button.setAttribute("aria-pressed", key === day);
      if (count) button.append(element("span", count + " 项"));
      button.onclick = () => { day = key; drawMonth(); };
      grid.append(button);
    }
    const rows = eventsOn(day);
    $("#date").textContent = day + " · " + rows.length + " 项日程";
    const list = $("#events");
    list.replaceChildren();
    if (!rows.length) list.append(element("p","当天暂无日程"));
    for (const event of rows) {
      const item = document.createElement("section");
      const time = value => (value.startsWith(day) ? "" : value.slice(0,10) + " ") + value.slice(11,16);
      item.append(element("b", time(event.start) + " – " + time(event.end)), element("strong", event.title),
        element("p","组织者 " + event.organizer), element("p","参与人 " + event.participants.join("、")));
      list.append(item);
    }
  }
  function loadMonth() {
    $("#calendarPage").hidden = true;
    $("#summary").textContent = "北京时间";
    read({view:"calendar", month:day.slice(0,7)}, data => {
      if (!data.configured) {
        $("#notice").textContent = "此账号尚未绑定提供月视图的个人日历。";
        return;
      }
      events = data.events;
      const provider = data.provider === "workspace" ? "个人工作文件夹" : data.provider;
      const source = provider ? provider + " · " : "";
      $("#summary").textContent = source + "北京时间 · 本月 " + events.length + " 项";
      drawMonth();
      $("#calendarPage").hidden = false;
    });
  }
  function moveMonth(delta) {
    const [year, month] = day.split("-").map(Number);
    day = new Date(Date.UTC(year,month-1+delta,1)).toISOString().slice(0,10);
    loadMonth();
  }
  $("#prev").onclick = () => moveMonth(-1);
  $("#next").onclick = () => moveMonth(1);
  $("#today").onclick = () => { day = today(); loadMonth(); };
  function switchTab(name) {
    revision++;
    tab = name;
    confirmLogout(false);
    input.value = "";
    $("#tools").hidden = name === "account";
    $("#accountPage").hidden = name !== "account";
    $("#secretaryPage").hidden = $("#calendarPage").hidden = true;
    $("#notice").textContent = $("#summary").textContent = "";
    for (const b of document.querySelectorAll("[data-tab]")) b.setAttribute("aria-pressed", b.dataset.tab === name);
    if (name !== "secretary") {
      select.replaceChildren();
      $("#messages").replaceChildren();
    }
    if (name !== "calendar") {
      events = [];
      $("#days").replaceChildren();
      $("#events").replaceChildren();
      $("#date").textContent = "";
    }
    if (name === "secretary") loadSessions();
    if (name === "calendar") loadMonth();
  }
  for (const b of document.querySelectorAll("[data-tab]")) b.onclick = () => switchTab(b.dataset.tab);
  $("#refresh").onclick = () => switchTab(tab);
  switchTab("account");
  setInterval(() => refresh(), 5000);
  window.addEventListener("online", () => refresh());
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  handshake();
})();
