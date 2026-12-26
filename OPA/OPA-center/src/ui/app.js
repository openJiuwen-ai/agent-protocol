"use strict";

const byId = id => document.getElementById(id);
const labels = { user: "账号", agent: "助手", profile: "名片" };
const {policy, username: initialUser} = JSON.parse(byId("page-context").textContent);
const permissions = {
  "user.update": "修改姓名", "user.resetPassword": "修改密码",
  "user.disable": "冻结本人账号", "user.delete": "注销本人账号",
  "agent.create": "添加助手", "agent.update": "修改助手说明", "agent.delete": "删除助手",
  "profile.create": "添加名片", "profile.update": "修改名片资料", "profile.delete": "删除名片",
  "profile.setEnabled": "启停名片", "profile.setVisibility": "公开或隐藏名片",
  "publicKey.revoke": "撤销公钥"
};
// A sole assistant is always the default. Keep this existing grant untouched.
const visiblePermission = key => key !== "user.setDefaultAgent";
const grantable = policy.allowedUserPermissions.filter(p => visiblePermission(p) && policy.adminPermissions.includes(p));
const dialog = byId("dialog"), editor = byId("editor");
const sessions = new BroadcastChannel("opa.center.session");
let me, resource, personal, browsing, pages, next, criteria, epoch = 0;
const allowed = permission => me && (me.role === "admin" ? policy.adminPermissions : me.permissions).includes(permission);
const isMe = item => item.username === me.username && item.userRevision === me.userRevision;
function canEdit(type, item) {
  if (allowed(type + ".update")) return true;
  if (type === "profile") return allowed("profile.setEnabled") || allowed("profile.setVisibility");
  return type === "user" && ["user.disable", "user.resetPassword", "user.setRole", "user.setPermissions"].some(allowed);
}

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (className) item.className = className;
  return item;
}
function action(label, callback, className = "plain") {
  const button = node("button", label, className);
  button.type = "button";
  button.onclick = callback;
  return button;
}
function status(text = "", error = false) {
  byId("status").textContent = text;
  byId("status").classList.toggle("error", error);
}
function signedOut() {
  ++epoch;
  me = null;
  pages = next = criteria = null;
  byId("register").hidden = !policy.selfRegistration;
  document.title = "登录 · OPA 组织中心";
  byId("login-intro").textContent = policy.selfRegistration
    ? "首次使用可注册账号，创建你的首张名片。"
    : "如需新账号，请联系组织管理员。";
  dialog.close();
  byId("items").replaceChildren();
  byId("identity").textContent = "";
  for (const id of ["nav", "directory", "session"]) byId(id).hidden = true;
  byId("login").hidden = false;
}

async function rpc(method, params, id = crypto.randomUUID(), credentials = "same-origin") {
  const response = await fetch("/opa/v1/center", {
    method: "POST", credentials, cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ jsonrpc: "2.0", id, method, params })
  });
  if (!response.ok) throw new Error("请求未完成，请核对目录。HTTP " + response.status);
  const packet = await response.json();
  if (packet.id !== id) throw new Error("响应编号不匹配，请重新读取。");
  if (packet.error) {
    const code = packet.error.data.errorCode;
    if (code === "UNAUTHENTICATED" && method !== "CreateSession") {
      signedOut();
      status("会话已失效，请重新登录。", true);
    }
    throw Object.assign(new Error(packet.error.message), {code});
  }
  return packet.result;
}
async function identity(username) {
  const {items} = await rpc("Query", {resource:"user", filter:{username}});
  if (items.length !== 1 || items[0].username !== username || (me && me.userRevision !== items[0].userRevision)) {
    signedOut();
    throw new Error("当前登录身份已变化，请重新登录。");
  }
  me = items[0];
  byId("register").hidden = true;
  byId("identity").textContent = me.username + (me.role === "admin" ? " · 管理员" : "");
  byId("admin").hidden = me.role !== "admin";
  byId("login").hidden = true;
  for (const id of ["nav","session","directory"]) byId(id).hidden = false;
}
byId("login").onsubmit = async event => {
  event.preventDefault();
  const form = event.target, button = form.querySelector("button");
  const {username, password} = form.elements;
  button.disabled = byId("register").disabled = true;
  status();
  try {
    const name = username.value.trim().toLowerCase();
    // Management login must accept Set-Cookie. A pre-existing cookie is
    // replaced only after the server verifies the supplied credentials.
    await rpc("CreateSession", {username:name, password:password.value, purpose:"management"});
    sessions.postMessage("changed");
    await identity(name);
    route();
  } catch (error) {
    status(error.message, true);
  } finally {
    password.value = "";
    button.disabled = byId("register").disabled = false;
  }
};
byId("logout").onclick = async () => {
  try {
    await rpc("CloseSession", {});
    sessions.postMessage("changed");
    signedOut();
    status("已退出登录。");
  } catch (error) {
    if (me) status(error.message, true);
  }
};

function route() {
  if (!me) return;
  dialog.close();
  browsing = location.hash === "#/find";
  personal = !browsing && (location.hash !== "#/admin" || me.role !== "admin");
  byId("tabs").hidden = browsing;
  const title = browsing ? "查找名片" : personal ? "我的资料" : "组织目录";
  byId("title").textContent = title;
  document.title = title + " · OPA 组织中心";
  byId("intro").textContent = browsing
    ? (me.role === "admin" ? "按职责或关键词搜索组织内的名片。管理员也能看见隐藏、停用和离线的名片。" : "可搜索其他人的在线公开名片和自己的全部名片。")
    : personal
    ? "管理自己的资料。助手上线后，其他用户才能查到启用且公开的名片。"
    : "从账号添加助手，再为助手建立不同职责的名片。";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === (browsing ? "#/find" : personal ? "#/me" : "#/admin")) link.setAttribute("aria-current","page");
    else link.removeAttribute("aria-current");
  }
  select(personal || browsing ? "profile" : "user", browsing ? "text" : "keyword");
}
function select(type, field = "keyword", value = "") {
  resource = type;
  const choices = {keyword:"关键词"};
  if (!personal) choices.username = "账号";
  if (type === "agent") choices.name = "助手名";
  if (type === "profile") Object.assign(choices, {name:"名片名", agent:"所属助手",skills:"技能",description:"职责关键词",text:"语义搜索"});
  byId("mode").replaceChildren(...Object.entries(choices).map(([k,v]) => new Option(v,k)));
  byId("mode").value = field;
  byId("mode").onchange = () => {
    const option = byId("mode").selectedOptions[0];
    byId("term").placeholder = option.value === "text" ? "例如，负责北京海淀区信贷业务" : "输入" + option.textContent;
  };
  byId("mode").onchange();
  byId("term").value = value;
  byId("search").hidden = personal && type === "user";
  byId("new-user").hidden = personal || type !== "user" || !allowed("user.create");
  for (const tab of document.querySelectorAll(".tabs button")) {
    tab.setAttribute("aria-pressed", String(tab.dataset.type === type));
  }
  search();
}
function search() {
  const value = byId("term").value.trim(), field = byId("mode").value;
  const filter = personal ? { username:me.username } : {};
  criteria = {resource, limit:8};
  if (value && field === "text") criteria.text = value;
  else if (value) filter[field] = value;
  if (Object.keys(filter).length) criteria.filter = filter;
  loadPage([undefined]);
}
// Keep the original filter and page size on every continuation, including
// subordinate listings used to confirm the scope of a deletion.
async function collect(resource, filter) {
  const items = [];
  let cursor;
  do {
    const page = await rpc("Query", {resource, filter, limit:100, cursor});
    items.push(...page.items);
    cursor = page.nextCursor;
  } while (cursor);
  return items;
}
function row(item) {
  const card = node("article", null, "row"), copy = node("div", null, "copy");
  const name = item.displayName || item.name || item.username;
  const title = node("h3", name);
  const avatar = node("span", Array.from(name.trim())[0]?.toUpperCase(), "avatar " + resource);
  avatar.setAttribute("aria-hidden", "true");
  card.append(avatar);
  let state, on;
  if (resource === "user") {
    on = item.enabled;
    state = on ? "正常" : "已冻结";
  } else {
    on = Boolean(item.route);
    state = item.enabled === false ? "已停用" : (on ? "在线" : "离线");
  }
  title.append(node("span",state,on ? "tag on" : "tag"));
  if (item.visible === false) title.append(node("span","仅本人及管理员","tag"));
  const details = [item.username];
  if (resource === "user") {
    details.push(item.role === "admin" ? "管理员" : "普通用户", item.defaultAgent ? "默认助手 " + item.defaultAgent : "暂无助手");
  } else if (resource === "profile") {
    details.push(item.agent);
    if (item.name !== item.displayName) details.push(item.name);
  }
  copy.append(title, node("small",details.join("  /  "),"meta"));
  if (item.description && item.description !== item.name) copy.append(node("p",item.description));
  const buttons = node("div",null,"actions");
  if (resource === "profile" && item.skills.length) {
    const skills = node("div",null,"skill-tags");
    for (const skill of item.skills.slice(0,5)) skills.append(node("span",skill.name));
    if (item.skills.length>5) skills.append(node("span","另有 " + (item.skills.length-5) + " 项"));
    copy.append(skills);
  }
  if (browsing) {
    buttons.append(action("查看名片", () => inspectProfile(item), "secondary"));
    card.append(copy,buttons);
    return card;
  }
  if (resource === "user") {
    buttons.append(action("查看助手", () => select("agent", personal ? "keyword" : "username", personal ? "" : item.username)));
    if (allowed("agent.create")) {
      if (item.defaultAgent) copy.append(node("small","每个账号至多 1 个助手，可添加多张名片。"));
      else buttons.append(action("添加助手", () => edit("agent", null, item)));
    }
  }
  if (resource === "agent") {
    buttons.append(action("查看名片", () => select("profile","agent",item.name)));
    buttons.append(action("绑定与公钥", () => inspectBinding(item)));
    if (allowed("profile.create")) buttons.append(action("添加名片", () => edit("profile", null, item)));
  }
  buttons.append(action(canEdit(resource,item) ? "编辑" : "查看", () => edit(resource, item), "secondary"));
  if (allowed(resource + ".delete")) {
    buttons.append(action(resource === "user" ? "注销" : "删除", () => remove(resource,item), "plain danger"));
  }
  card.append(copy,buttons);
  return card;
}

async function loadPage(stack, notice = "") {
  const ticket = ++epoch;
  const items = byId("items");
  status(notice);
  items.replaceChildren(node("p","正在读取…","empty"));
  byId("prev").disabled = byId("next").disabled = true;
  byId("page").textContent = "";
  try {
    const reply = await rpc("Query", {...criteria,cursor:stack.at(-1)});
    if (ticket !== epoch) return;
    pages = stack;
    next = reply.nextCursor;
    const empty = personal && resource === "profile" && !criteria.text && Object.keys(criteria.filter).length === 1
      ? "暂无名片。请在助手下添加，或联系管理员创建。" : "没有匹配的资料。";
    items.replaceChildren(...(reply.items.length ? reply.items.map(row) : [node("p",empty,"empty")]));
    byId("page").textContent = "第 " + pages.length + " 页 · 本页 " + reply.items.length + " 条";
    byId("prev").disabled = pages.length === 1;
    byId("next").disabled = !next;
  } catch (error) {
    if (ticket !== epoch) return;
    items.replaceChildren(node("p","请重新查找或刷新。","empty"));
    status(error.message, true);
  }
}
for (const tab of document.querySelectorAll(".tabs button")) tab.onclick = () => select(tab.dataset.type);
byId("search").onsubmit = event => { event.preventDefault(); search(); };
byId("reset").onclick = () => select(resource,browsing ? "text" : "keyword");
byId("refresh").onclick = async () => {
  // Old revisions and actions must not remain clickable during revalidation.
  const ticket = ++epoch;
  byId("items").replaceChildren(node("p","正在读取…","empty"));
  byId("prev").disabled = byId("next").disabled = true;
  try {
    await identity(me.username);
    if (ticket !== epoch) return;
    if (!personal && !browsing && me.role !== "admin") route();
    else search();
  } catch (error) {
    if (ticket !== epoch) return;
    byId("items").replaceChildren(node("p","请重新刷新。","empty"));
    status(error.message,true);
  }
};
byId("prev").onclick = () => loadPage(pages.slice(0,-1));
byId("next").onclick = () => loadPage([...pages,next]);
byId("new-user").onclick = () => edit("user");
byId("register").onclick = () => edit("user");

// Dialog contents are constructed with DOM nodes. Never interpret directory
// data, server error messages or user-supplied skill text as HTML.
let hintId = 0;
function caption(control, title, hint) {
  const line = node("span",null,"caption"), name = node("span",title);
  line.append(name);
  control.setAttribute("aria-label", title);
  if (control.required) {
    const star = node("span","*","required");
    star.setAttribute("aria-hidden","true");
    name.append(star);
  }
  if (hint) {
    const note = node("small",hint);
    note.id = "hint-" + (++hintId);
    control.setAttribute("aria-describedby",note.id);
    line.append(note);
  }
  return line;
}
function field(parent, name, title, value = "", options = {}) {
  const label = node("label"), tag = options.kind || "input";
  const control = node(tag);
  control.name = name;
  if (options.type) control.type = options.type;
  if (options.rows) control.rows = options.rows;
  if (options.choices) {
    for (const [key,text] of Object.entries(options.choices)) control.add(new Option(text,key));
  }
  control.required = Boolean(options.required);
  control.autocomplete = name === "currentPassword" ? "current-password" : options.type === "password" ? "new-password" : "off";
  control.value = value || "";
  control.disabled = Boolean(options.disabled);
  if (options.placeholder) control.placeholder = options.placeholder;
  label.append(caption(control,title,options.hint),control);
  parent.append(label);
  return control;
}
function check(parent, name, title, checked, hint) {
  const label = node("label",null,"check"), control = node("input");
  control.type = "checkbox";
  control.name = name;
  control.checked = checked;
  label.append(control,caption(control,title,hint));
  parent.append(label);
  return control;
}
const input = name => editor.elements.namedItem(name);
const value = name => input(name).value;
const checked = name => input(name).checked;
function optional(parent, name, title) {
  const toggle = check(parent,name,title,false), group = node("div",null,"group stack");
  parent.append(group);
  const sync = () => {
    group.hidden = !toggle.checked;
    for (const child of group.querySelectorAll("input,select,textarea")) {
      child.disabled = !toggle.checked || Boolean(child.closest("[hidden]"));
    }
  };
  toggle.onchange = sync;
  return {group,sync};
}
function agentFields(root, item) {
  if (!item) {
    const agent = field(root,"agent","助手名","",{required:true,placeholder:"例如 a-sun-lan",
      hint:me ? "助手的唯一标识，创建后不可修改" : "自动生成，注册后不可修改"});
    agent.pattern = "[a-z][a-z0-9\\-]{0,62}";
    agent.title = "以小写字母开头，限小写字母、数字和连字符，最多 63 位";
  }
  field(root,"agentDescription","助手说明",item?.description,{hint:"介绍助手的用途，留空时显示助手名",placeholder:"例如 孙岚的日常办公助手"});
}
function profileFields(root,item,nested = false) {
  const editable = !item || allowed("profile.update");
  const group = node("div",null,"stack");
  root.append(group);
  if (!item) field(group,"name","名片名","",{required:true,hint:"名片的唯一标识，创建后不可修改",placeholder:"例如 孙岚的信贷秘书"});
  field(group,"profileTitle","名片展示名",item?.displayName,{hint:"他人看到的标题，留空时显示名片名",placeholder:"例如 孙岚 · 信贷客户经理"});
  field(group,"description","职责描述",item?.description,{kind:"textarea",hint:"写清服务对象和业务范围，方便他人搜索",
    placeholder:"例如 我负责北京海淀区中小企业的贷款咨询和续贷申请。"});
  profileSkills.mount(group, item?.skills ?? [], editable);
  if (item) {
    check(group,"semanticOptIn","参与语义搜索",item.semanticOptIn);
    field(group,"availability","在岗状态",item.availability,{kind:"select",choices:{"":"未设置",available:"在岗",away:"暂离"}});
    field(group,"unreachableHint","离线联系提示",item.unreachableHint);
    group.append(node("small","在岗状态和离线联系提示仅本人和管理员可见。"));
    if (!editable) {
      for (const control of group.querySelectorAll("input,select,textarea")) control.disabled = true;
    }
    check(root,"enabled","启用名片",item.enabled).disabled = !allowed("profile.setEnabled");
  }
  if (item || nested || allowed("profile.setVisibility")) {
    check(root,"visible","向其他用户公开",item?.visible ?? nested,
      nested ? "勾选后，助手上线时他人可搜到这张名片" : "").disabled = !nested && !allowed("profile.setVisibility");
  }
  if (!item && !nested) root.append(node("small","新名片初始停用，默认仅本人和管理员可见。请先设置执行策略，再启用并按需公开。"));
}
function currentPassword(root) {
  const current = field(root,"currentPassword","当前密码","",{type:"password",required:true});
  root.append(node("small","确认后将退出全部登录，助手会下线。冻结本人账号后须联系其他管理员解冻。"));
  return current;
}
function personalFields(root,item) {
  if (allowed("user.setRole")) field(root,"role","角色",item.role,{kind:"select",choices:{user:"普通用户",admin:"管理员"}});
  const enabled = allowed("user.disable") && check(root,"enabled","启用账号",item.enabled);
  const password = allowed("user.resetPassword") && field(root,"password",isMe(item) ? "新密码" : "重置密码","",
    {type:"password",placeholder:"留空保持原密码"});
  if (!password && !enabled) return;
  if (!isMe(item)) {
    root.append(node("small","重置密码或冻结账号会立即撤销该账号的所有登录和在线地址。"));
    return;
  }
  const confirm = node("div",null,"group stack");
  const current = currentPassword(confirm);
  root.append(confirm);
  const sync = () => {
    confirm.hidden = current.disabled = !((password && password.value) || (enabled && !enabled.checked));
    if (confirm.hidden) current.value = "";
  };
  if (enabled) enabled.onchange = sync;
  if (password) password.oninput = sync;
  sync();
}
function registrationFields(root,username) {
  root.append(node("h3","默认助手"));
  agentFields(root);
  root.append(node("h3","首张名片"));
  profileFields(root,null,true);
  const agent = input("agent"), profile = input("name");
  const autoload = control => {control.oninput = () => {control.dataset.manual = "true";};};
  autoload(agent);
  autoload(profile);
  username.oninput = () => {
    const name = username.value.trim().toLowerCase();
    if (!agent.dataset.manual) agent.value = name ? ("a-" + name.replace(/[^a-z0-9-]/g,"-")).slice(0,63) : "";
    if (!profile.dataset.manual) profile.value = name ? name + " 的名片" : "";
  };
}
function userFields(root,item) {
  if (!item) {
    if (!me) root.append(node("h3","账号信息"));
    field(root,"username","账号","",{required:true,hint:"英文字母、数字、点或连字符，创建后不可修改",placeholder:"例如 sun.lan"});
    field(root,"password","设置密码","",{type:"password",required:true,hint:"请勿与其他账号共用密码",placeholder:"请输入登录密码"});
  }
  field(root,"displayName","姓名",item?.displayName,{hint:"姓名或昵称，留空时显示账号",placeholder:"例如 孙岚",disabled:item && !allowed("user.update")});
  if (!me) return registrationFields(root,input("username"));
  if (item) personalFields(root,item);
  else if (allowed("agent.create")) {
    const agent = optional(root,"withAgent","同时创建默认助手");
    agentFields(agent.group);
    if (["profile.create","profile.setEnabled","profile.setVisibility"].every(allowed)) {
      const profile = optional(agent.group,"withProfile","同时创建首张名片");
      profileFields(profile.group,null,true);
      profile.sync();
    }
    agent.sync();
  }
  const enabled = item?.permissions ?? policy.defaultUserPermissions;
  if (allowed("user.setPermissions")) {
    const group = node("div",null,"group stack"), grid = node("div",null,"choices");
    group.append(node("h3","普通用户的本人权限"),grid,node("small","仅普通用户角色使用这份授权。管理员按组织配置执行操作。"));
    for (const key of grantable) check(grid,key,permissions[key],enabled.includes(key));
    root.append(group);
  } else if (item) {
    const own = me.role === "admin" && item.role === "admin" ? policy.adminPermissions : enabled;
    root.append(node("small","可执行的操作 · " + (own.filter(visiblePermission).map(k => permissions[k] || k).join("、") || "仅可查看")));
  }
}

function agentData() {
  return {name:value("agent"),description:value("agentDescription")};
}
function profileData(existing, nested = false) {
  const result = {};
  if (!existing) result.name = value("name");
  if (!existing || allowed("profile.update")) {
    result.displayName = value("profileTitle");
    result.description = value("description");
    result.skills = profileSkills.read();
    if (existing) {
      result.semanticOptIn = checked("semanticOptIn");
      result.availability = value("availability") || null;
      result.unreachableHint = value("unreachableHint") || null;
    }
  }
  if (input("visible") && !input("visible").disabled && (existing || checked("visible") !== nested)) {
    result.visible = checked("visible");
  }
  if (existing && allowed("profile.setEnabled")) result.enabled = checked("enabled");
  return result;
}
function data(type,item,parent) {
  if (type === "agent") {
    if (item) return {description:value("agentDescription")};
    return {...agentData(),username:parent.username,userRevision:parent.userRevision};
  }
  if (type === "profile") {
    if (item) return profileData(true);
    return {...profileData(false),agent:parent.name};
  }
  const result = {};
  if (!item || allowed("user.update")) result.displayName = value("displayName");
  if (input("password")?.value) result.password = value("password");
  if (allowed("user.setPermissions")) {
    const initial = item?.permissions ?? policy.defaultUserPermissions;
    const list = [...initial.filter(key => !visiblePermission(key)), ...grantable.filter(checked)];
    if (list.length !== initial.length || !list.every(key => initial.includes(key))) result.permissions = list;
  }
  if (item) {
    if (input("role")) result.role = value("role");
    if (input("enabled")) result.enabled = checked("enabled");
  } else {
    result.username = value("username").trim();
    if (!me || input("withAgent")?.checked) {
      result.agent = agentData();
      if (!me || input("withProfile")?.checked) result.agent.profile = profileData(false,true);
    }
  }
  return result;
}

function start(title,context,button) {
  const root = byId("fields");
  root.replaceChildren();
  byId("dialog-title").textContent = title;
  byId("context").textContent = context;
  byId("issue").textContent = "";
  byId("reload").hidden = true;
  byId("save").hidden = !button;
  byId("save").textContent = button;
  byId("save").className = "";
  return root;
}
function target(type,item) {
  const filter = type === "user" ? {username:item.username} : {name:item.name};
  return {resource:type,filter,revision:item.revision};
}
function edit(type,item = null,parent = null) {
  const editable = !item || canEdit(type,item);
  const title = !me ? "注册账号" : (item ? (editable ? "编辑" : "查看") : "新建") + labels[type];
  const context = item ? (type === "user" ? item.username : [item.username,item.agent,item.name].filter(Boolean).join(" / "))
    : parent ? "所属" + (type === "agent" ? "账号 " + parent.username : "助手 " + parent.name) : "";
  const root = start(title,context,editable ? (item ? "保存修改" : title) : "");
  if (type === "user") userFields(root,item);
  if (type === "agent") agentFields(root,item);
  if (type === "profile") {
    profileFields(root,item);
    if (item) protectReturnCard(root,item);
  }
  if (!editable) {
    for (const control of root.querySelectorAll("input,select,textarea")) control.disabled = true;
  }
  const reload = async () => {
    try {
      const {items} = await rpc("Query",{resource:type,filter:target(type,item).filter});
      if (!items[0] || items[0].userRevision !== item.userRevision) throw new Error("原对象已不存在，请关闭并刷新目录。");
      if (dialog.open && byId("reload").onclick === reload) edit(type,items[0]);
    } catch (error) { byId("issue").textContent = error.message; }
  };
  byId("reload").onclick = reload;
  submit(() => {
    if (!editable) return;
    const fields = data(type,item,parent);
    if (!item) return ["Create",{resource:type,data:fields}];
    const patch = {};
    for (const [key,newValue] of Object.entries(fields)) {
      if (JSON.stringify(item[key] ?? null) !== JSON.stringify(newValue)) patch[key] = newValue;
    }
    if (!Object.keys(patch).length) throw new Error("没有需要保存的修改。");
    const params = {...target(type,item),patch};
    if (type === "user" && isMe(item) && (patch.password || patch.enabled === false)) {
      params.currentPassword = value("currentPassword");
    }
    return ["Update",params];
  });
}

// Browsing never grants write permissions. A management session can also
// see its own offline cards, so show actual status on every result.
function inspectProfile(item) {
  const root = start("名片详情",item.name,"");
  root.append(node("h3",item.displayName),node("small",item.username + " / " + item.agent),
              node("p",item.description || "暂未填写职责"));
  if (item.skills.length) root.append(node("h3","技能"));
  for (const skill of item.skills) {
    const group = node("div",null,"group");
    group.append(node("strong",skill.name),node("p",skill.description));
    if (skill.tags.length) group.append(node("small",skill.tags.join(" · ")));
    for (const example of skill.examples || []) group.append(node("p",example));
    root.append(group);
  }
  if (item.route) {
    root.append(node("small","在线地址由助手维护。发消息前请通过 Gateway 重新查验绑定。"));
  } else root.append(node("small","当前无在线路由。"));
  submit(() => {});
}

async function inspectBinding(reference) {
  // A route may expire or move while the directory page is open.
  const loading = start("绑定与公钥",reference.name,"");
  const pending = node("p","正在核对最新绑定…");
  loading.append(pending);
  submit(() => {});
  let item;
  try {
    const result = await rpc("Query",{resource:"agent",filter:{name:reference.name}});
    if (!dialog.open || !loading.contains(pending)) return;
    item = result.items[0];
    if (!item || !item.revision) throw new Error("无权查看此助手的管理资料，或助手已删除。");
  } catch (error) {
    pending.textContent = error.message;
    return;
  }
  const root = start("绑定与公钥",item.username + " / " + item.name,"");
  const details = node("div",null,"group stack");
  if (item.route) {
    details.append(node("strong","在线 · 绑定版本 " + item.bindingVersion),
        node("code",item.route),node("small","租约截止 " + new Date(item.expiresAt).toLocaleString()));
  } else details.append(node("strong","离线"),node("small","当前没有可用路由。上线或重连由 Gateway 完成。"));
  root.append(details);
  const preview = node("div",null,"stack");
  const idBox = field(root,"kid","公钥编号",item.keys?.[0]?.kid,{placeholder:"输入历史 kid，或从当前公钥中选择"});
  let attempt = 0;
  const lookup = async () => {
    const request = ++attempt, kid = idBox.value.trim();
    preview.replaceChildren();
    if (!kid) {preview.append(node("p","请先输入公钥编号。")); return;}
    try {
      const {items} = await rpc("Query",{resource:"publicKey",filter:{agent:item.name,kid}});
      if (request !== attempt || !root.contains(preview)) return;
      const key = items[0];
      if (!key) {preview.append(node("p","没有查到该助手对这把公钥的授权记录。")); return;}
      const status = {active:"有效",retired:"已退役",revoked:"已撤销"}[key.status];
      const panel = node("div",null,"group stack");
      panel.append(node("strong","此助手的公钥授权 · " + status),node("code",key.publicKey),
        node("small","生效 " + new Date(key.validFrom).toLocaleString()));
      if (key.validTo) panel.append(node("small","结束 " + new Date(key.validTo).toLocaleString()));
      preview.append(panel);
      if (allowed("publicKey.revoke") && key.status !== "revoked") {
        panel.append(action("撤销公钥",()=>revokeKey(key),"plain danger"));
      }
    } catch (error) { if (request === attempt) preview.append(node("p",error.message,"warning")); }
  };
  idBox.oninput = () => {++attempt; preview.replaceChildren();};
  const tools = node("div",null,"actions");
  tools.append(action("查验授权",lookup,"secondary"));
  (item.keys || []).forEach((key,i) => {
    tools.append(action("当前公钥 " + (i+1),()=>{idBox.value=key.kid; lookup();}));
  });
  root.append(tools,preview);
  submit(() => {});
  if (item.keys?.length) lookup();
}
function revokeKey(key) {
  const root = start("撤销公钥",key.username + " / " + key.agent,"确认撤销");
  byId("save").className = "confirm";
  root.append(node("p","撤销不可恢复。如果这把公钥仍在使用，同一会话内的所有密钥都将撤销，助手会同时下线。","warning"));
  root.append(node("code",key.kid));
  field(root,"confirm","输入以上公钥编号确认","",{required:true});
  submit(()=>{
    if (value("confirm") !== key.kid) throw new Error("公钥编号不一致，请重新核对。");
    return ["Update",{resource:"publicKey",filter:{username:key.username,kid:key.kid},patch:{status:"revoked"}}];
  });
}

const noReturnCard = "这是该助手最后一张启用且公开的名片。隐藏、停用或删除后，跨账号发件、补读、取文件和关闭协作都会受影响。";

async function lastPublic(item) {
  if (!item.enabled || !item.visible) return false;
  const peers = await collect("profile", {agent:item.agent});
  return !peers.some(card => card.name !== item.name && card.enabled && card.visible);
}

function protectReturnCard(root,item) {
  const enabled = input("enabled"), visible = input("visible");
  if (!item.enabled || !item.visible || (enabled.disabled && visible.disabled)) return;
  const enabledLocked = enabled.disabled, visibleLocked = visible.disabled;
  enabled.disabled = visible.disabled = true;
  const warning = node("p","正在核对该助手的其他公开名片…","warning");
  const sync = () => {warning.hidden = enabled.checked && visible.checked;};
  enabled.onchange = visible.onchange = sync;
  root.append(warning);
  sync();
  lastPublic(item).then(last => {
    if (last) warning.textContent = noReturnCard;
    else warning.remove();
  }).catch(() => {
    warning.textContent = "未能核对其他公开名片。请先确认此助手仍有回程名片。";
  }).finally(() => {
    enabled.disabled = enabledLocked;
    visible.disabled = visibleLocked;
  });
}

async function remove(type,reference) {
  const name = type === "user" ? reference.username : reference.name;
  const action = type === "user" ? "注销" : "删除";
  const root = start(action + labels[type], name, "");
  const pending = node("p","正在核对影响范围…");
  root.append(pending);
  submit(() => {});
  byId("reload").onclick = () => remove(type, reference);
  try {
    // Fix the target revision before paging through its descendants.
    const filter = target(type,reference).filter;
    const {items:[item]} = await rpc("Query",{resource:type,filter});
    if (!item?.revision || item.userRevision !== reference.userRevision) throw new Error("原对象已不存在，请关闭并刷新目录。");
    const agents = type === "user" ? await collect("agent", filter) : [];
    const cards = type === "profile" ? [] : await collect("profile", type === "user" ? filter : {agent:name});
    const last = type === "profile" && await lastPublic(item);
    if (!dialog.open || !root.contains(pending)) return;
    pending.remove();
    root.append(node("p",type === "user"
      ? "注销将终止所有会话，原来的助手和名片名称不能再用。"
      : "删除后无法恢复，也不能再次使用这个名称。","warning"));
    if (last) root.append(node("p",noReturnCard,"warning"));
    for (const [label,rows] of [["助手",agents],["名片",cards]]) {
      if (!rows.length) continue;
      root.append(node("h3",label + " · " + rows.length));
      const list = node("ul",null,"descendants");
      for (const row of rows) list.append(node("li",row.agent ? row.agent + " / " + row.name : row.name));
      root.append(list);
    }
    if ((agents.length && !allowed("agent.delete")) || (cards.length && !allowed("profile.delete"))) {
      root.append(node("p","没有删除全部下级对象的权限，请联系管理员。","warning"));
      return;
    }
    const cascade = agents.length || cards.length;
    if (cascade) check(root,"cascade","连同以上全部下级对象一起删除",false);
    if (type === "user" && isMe(item)) currentPassword(root);
    field(root,"confirm","输入「" + name + "」确认","",{required:true});
    const save = byId("save");
    save.hidden = false;
    save.className = "confirm";
    save.textContent = "确认" + action;
    submit(() => {
      if (value("confirm") !== name) throw new Error("名称不一致，请重新核对。");
      const params = target(type,item);
      if (cascade) {
        if (!checked("cascade")) throw new Error("请核对并确认删除全部下级对象。");
        params.cascade = true;
      }
      if (type === "user" && isMe(item)) params.currentPassword = value("currentPassword");
      return ["Delete",params];
    });
  } catch (error) {
    if (!root.contains(pending)) return;
    pending.textContent = error.message;
    byId("reload").hidden = error.code !== "INVALID_CURSOR";
  }
}
function submit(request) {
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  const save = byId("save");
  let createId = crypto.randomUUID();
  editor.onsubmit = async event => {
    event.preventDefault();
    if (save.hidden || save.disabled) return;
    byId("issue").textContent = "";
    let operation;
    try {
      const [method,params] = request();
      operation = method;
      save.disabled = byId("close").disabled = byId("cancel").disabled = true;
      const result = await rpc(method,params,method === "Create" ? createId : undefined,me ? "same-origin" : "omit");
      dialog.close();
      if (!me) {
        byId("login").elements.username.value = result.username;
        byId("login").elements.password.value = "";
        byId("login").elements.password.focus();
        status("已注册 " + result.username + "，请登录管理资料。");
        return;
      }
      const key = result.username || result.name;
      const notice = params.resource === "publicKey" ? "已撤销公钥 " + result.kid : ({Create:"已创建",Update:"已保存",Delete:"已删除"})[method] + " " + key;
      if (params.resource === "user" && key === me.username) {
        if (method === "Delete" || params.patch?.password || params.patch?.enabled === false) {
          sessions.postMessage("changed");
          signedOut();
          status(method === "Delete" ? "账号已注销。" : params.patch?.enabled === false
            ? "账号已冻结，如需恢复请联系管理员。" : "密码已修改，请用新密码登录。");
          return;
        }
        await identity(me.username);
        if (!personal && me.role !== "admin") {
          route();
          status(notice);
          return;
        }
      }
      await loadPage([undefined],notice);
    } catch (error) {
      if (!dialog.open) {
        if (me) status(error.message,true);
        return;
      }
      if (error.code === "FORBIDDEN") {
        dialog.close();
        if (!me) return location.reload();
        try {
          await identity(me.username);
          if (!personal && !browsing && me.role !== "admin") route();
          else await loadPage([undefined]);
          status("未保存。请核对当前权限、本人密码及账号是否已有助手。", true);
        } catch (failure) {status(failure.message,true);}
        return;
      }
      let message = error.message;
      if (error.code) {
        createId = crypto.randomUUID();
        byId("reload").hidden = !(["Update","Delete"].includes(operation) && error.code === "REVISION_CONFLICT");
      } else if (operation) {
        if (!me) {
          save.hidden = true;
          message = "未确认注册结果。请先用提交的账号密码登录，核对助手和首张名片，不要重复注册。";
        } else if (operation === "Create") {
          message = "创建结果未确认。请用原参数重试，修改前请先核对目录。";
        } else {
          save.hidden = true;
          message = "未确认写入结果。请重新读取目录核实。本人改密后请用新密码登录，冻结或注销后请联系管理员核实。";
        }
      }
      byId("issue").textContent = message;
    } finally {
      save.disabled = byId("close").disabled = byId("cancel").disabled = false;
    }
  };
}
byId("close").onclick = byId("cancel").onclick = () => dialog.close();
dialog.oncancel = event => { if (byId("save").disabled) event.preventDefault(); };
dialog.onclose = () => {
  if (dialog.open) return;
  byId("fields").replaceChildren();
  editor.onsubmit = byId("reload").onclick = null;
};

window.addEventListener("hashchange",route);
sessions.onmessage = () => location.reload();
window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });

async function boot() {
  if (!initialUser) return signedOut();
  try {
    await identity(initialUser);
    route();
  } catch (error) {
    status(error.message,true);
  }
}
boot();
