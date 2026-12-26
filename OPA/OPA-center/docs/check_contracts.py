"""离线核对 OPA-center 与 OPA-relay 的契约和样例。依赖 PyYAML、jsonschema>=4.18 和 rfc3339-validator。
在本目录运行 python -B check_contracts.py，不连接服务。
"""

import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker

FORMATS = FormatChecker()
if "date-time" not in FORMATS.checkers:
    raise SystemExit("缺少时间格式校验，请安装 PyYAML、jsonschema>=4.18 和 rfc3339-validator。")

ROOT = Path(__file__).resolve().parent
SPEC = yaml.safe_load((ROOT / "openapi.yaml").read_text(encoding="utf-8"))
SCHEMAS = SPEC["components"]["schemas"]
CENTER_PATH = "/opa/v1/center"
METHODS = SPEC["paths"][CENTER_PATH]["post"]["x-opa-rpc-methods"]
FENCES = re.compile(r"^```json[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)


def validator(schema):
    return Draft202012Validator({"components": SPEC["components"], **schema}, format_checker=FORMATS)


def check(schema, value, where):
    error = next(validator(schema).iter_errors(value), None)
    if error:
        raise ValueError(f"{where} {error.json_path} {error.message}")


def check_unique(items, key, where):
    if len(items) != len({item[key] for item in items}):
        raise ValueError(f"{where} {key} 重复")


def check_query_page(params, result, where):
    items, target = result["items"], params.get("filter", {})
    if len(items) > params.get("limit", 5):
        raise ValueError(f"{where} 结果超过请求的页大小")
    # 历史公钥按 agent 和 kid 精确查，单条且无游标由 HistoricalKeyPage 保证。
    if params["resource"] == "publicKey":
        return
    key = "username" if params["resource"] == "user" else "name"
    check_unique(items, key, where)
    if key in target and (len(items) > 1 or "nextCursor" in result):
        raise ValueError(f"{where} 按唯一键查询最多一条且无下一页")
    for item in items:
        for field in ("kid", "publicKey"):
            check_unique(item.get("keys", []), field, where)
        if params["resource"] == "profile":
            check_unique(item["skills"], "id", where)
            if params.get("text", "").strip() and (item.get("semanticOptIn") is False
                    or not (item["description"].strip() or item["skills"])):
                raise ValueError(f"{where} 语义查询返回未启用检索或缺少职责和技能的名片")


def check_result(method, params, result, where):
    """先校验响应结构，再核对只有结合原请求才能确定的约束。"""
    resource = params.get("resource")
    contract = METHODS[method]
    check(contract["result"], result, where)
    if resource is not None:
        check(contract["resultByResource"][resource], result, where)

    if method == "CreateSession":
        if result["purpose"] != params.get("purpose", "binding"):
            raise ValueError(f"{where} 登录用途与请求不符")
        if "agents" in params and set(result["agents"]) != set(params["agents"]):
            raise ValueError(f"{where} 登录助手与显式选择不符")
    elif method == "CloseSession":
        # 空参数的凭据在 HTTP 头中。管理退出和取消待激活登录均合法。
        if "sig" in params and "agents" not in result:
            raise ValueError(f"{where} 签名退出应返回空助手列表")
    elif method == "ReportHeartbeat":
        if "publicKeys" in params and len(result["kids"]) != len(params["publicKeys"]):
            raise ValueError(f"{where} 公钥数量与返回的编号数不同")
    else:
        if method == "Query":
            items = result["items"]
            target = params.get("filter", {})
            check_query_page(params, result, where)
        else:
            items = [result]
            target = params["data" if method == "Create" else "filter"]
        for item in items:
            for key in ("username", "name", "agent", "kid"):
                if key not in target or key not in item:
                    continue
                expected = target[key]
                if key == "username":
                    expected = expected.lower()
                elif key == "name" and resource == "profile":
                    expected = unicodedata.normalize("NFC", expected)
                if item[key] != expected:
                    raise ValueError(f"{where} {method} 的 {key} 与请求目标不符")


def check_document(path):
    text = path.read_text(encoding="utf-8")
    pending = {}
    count = 0
    for block in FENCES.finditer(text):
        line = text.count("\n", 0, block.start()) + 1
        where = f"{path.relative_to(ROOT)}:{line}"
        try:
            msg = json.loads(block[1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"{where} {exc}") from exc
        if not isinstance(msg, dict):
            continue
        if "jsonrpc" not in msg and msg.get("method") not in METHODS:
            continue
        key = msg.get("id")
        method = msg.get("method")
        if method == "opa.event":
            continue
        if "method" in msg:
            if key in pending:
                raise ValueError(f"{where} 重复的未完成请求 {key!r}")
            if method == "opa.send":
                pending[key] = None  # 业务回执可能与多轮目录查询交错
                continue
            check(SCHEMAS["CenterRpcRequest"], msg, where)
            check(METHODS[method]["params"], msg["params"], where)
            if method in ("Create", "Update"):
                fields = msg["params"]["data" if method == "Create" else "patch"]
                if msg["params"]["resource"] == "user" and method == "Create":
                    fields = fields.get("agent", {}).get("profile", {})
                check_unique(fields.get("skills", []), "id", where)
            # 凭据在 HTTP 头中。按用例区分匿名开户和管理员开户。
            if (path.name, key) in {("README.md", "2-01"), ("rpc.md", "r1")}:
                if method != "Create":
                    raise ValueError(f"{where} 匿名开户应使用 Create user")
                check(METHODS["Create"]["anonymousParams"], msg["params"], where)
            pending[key] = method, msg["params"], where
            continue
        if key not in pending:
            raise ValueError(f"{where} 找不到请求 {key!r}")
        request = pending.pop(key)
        if request is None:
            continue
        method, params, origin = request
        check(SCHEMAS["CenterRpcResponse"], msg, where)
        if "result" in msg:
            check_result(method, params, msg["result"], f"{where} 对应 {origin}")
        count += 1
    for key, request in pending.items():
        if request is not None:
            raise ValueError(f"{request[2]} 请求 {key!r} 缺少响应")
    return count


def check_transport():
    """核对两份 OpenAPI 的操作名、连接号和同一次业务往来的内外报文。"""
    if set(SPEC["paths"]) != {CENTER_PATH} or SPEC["paths"][CENTER_PATH]["post"]["operationId"] != "centerRpc":
        raise ValueError("组织中心入口不匹配")
    relay = ROOT.parents[1] / "OPA-relay/docs"
    spec = yaml.safe_load((relay / "openapi.yaml").read_text(encoding="utf-8"))
    expected = {("/opa/v1/relay", "get"): "relaySubscribe",
                ("/opa/v1/relay/{route}", "post"): "relayPublish"}
    actual = {(path, verb): op["operationId"] for path, item in spec["paths"].items()
              for verb, op in item.items() if verb in {"get", "post", "put", "delete", "patch", "head", "trace", "options"}}
    if actual != expected or spec["components"]["schemas"]["ConnectionRoute"]["pattern"] != SCHEMAS["Route"]["pattern"]:
        raise ValueError("转发接口或连接号格式不匹配")
    schema = json.loads((relay / "frame.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    frame = Draft202012Validator(schema, format_checker=FORMATS)
    for name, good, bad in (
        ("AgentAddress", "linyue-work/jiuwen@bank.example", [".bad/jiuwen@bank.example"]),
        ("MemberAddress", "hdlinyue@bank.example", [".@bank.example", "..@bank.example"]),
    ):
        address = frame.evolve(schema=schema["$defs"][name])
        address.validate(good)
        if any(address.is_valid(value) for value in bad):
            raise ValueError(f"{name} 错误接受非法地址")
    messages = (ROOT / "examples/收发报文.md").read_text(encoding="utf-8")
    examples = [json.loads(block[1]) for block in FENCES.finditer(messages)]
    for name in ("request", "receipt", "reply"):
        obj = json.loads((relay / f"examples/{name}.json").read_text(encoding="utf-8"))
        frame.validate(obj)
        if obj["payload"] not in examples:
            raise ValueError(f"{name} 内层报文与组织中心示例不一致")


def check_boundaries():
    expected = {"CreateSession", "Create", "Query", "Update", "Delete", "ReportHeartbeat", "CloseSession"}
    if set(METHODS) != expected:
        raise ValueError("组织中心方法与接口清单不一致")
    for method in ("Create", "Update", "Delete", "Query"):
        params = SCHEMAS[method + "Params"]["oneOf"]
        resources = {option["properties"]["resource"]["const"] for option in params}
        if set(METHODS[method]["resultByResource"]) != resources:
            raise ValueError(f"{method} 的请求和响应资源不一致")

    agent = {"name": "work", "profile": {"name": "工作名片"}}
    credentials = {"username": "Alice", "password": "<示例>"}
    signup = {"resource": "user", "data": {**credentials, "agent": agent}}
    create = METHODS["Create"]["params"]
    anonymous = METHODS["Create"]["anonymousParams"]
    check(create, signup, "创建个人账号")
    check(anonymous, signup, "匿名注册")
    check(anonymous, {"resource": "user", "data": {
        **credentials, "displayName": "Alice", "agent": {
            "name": "work", "profile": {"name": "工作名片", "visible": False},
        },
    }}, "匿名注册私有名片")
    # 两种开户共用 Create user，管理开户可省略助手、首卡或显式指定授权。
    card = {"resource": "profile", "data": {"name": "名片", "agent": "work"}}
    management_only = [
        {"resource": "user", "data": credentials},
        {"resource": "user", "data": {**credentials, "agent": {"name": "work"}}},
        {"resource": "user", "data": {**signup["data"], "permissions": []}},
        {"resource": "user", "data": {**signup["data"], "permissions": ["agent.create"]}},
        {"resource": "agent", "data": {"name": "work", "username": "alice", "userRevision": "u1"}},
        card,
    ]
    for params in management_only:
        check(create, params, "管理创建")
        if validator(anonymous).is_valid(params):
            raise ValueError(f"匿名创建错误接受管理参数 {params}")
    for params in (
        signup["data"], {"data": signup["data"]}, {**signup, "resource": "agent"},
        {**signup, "role": "admin"}, {**signup, "permissions": []},
        {**signup, "data": {"agent": agent, "password": "<示例>"}},
        {**signup, "data": {"agent": agent, "username": "alice"}},
    ):
        if validator(anonymous).is_valid(params):
            raise ValueError(f"匿名注册错误接受缺项、资源错误或顶层越权参数 {params}")
    for patch in (
        {"enabled": False},
        {"defaultAgent": "work"},
        {"userRevision": "u1"},
        {"agent": {"name": "work", "username": "other", "profile": agent["profile"]}},
        {"agent": [agent, {"name": "lab", "profile": {"name": "测试"}}]},
        {"agent": {"name": "work", "profile": {"name": "名片", "agent": "work"}}},
        {"agent": {"name": "work", "profile": {"name": "名片", "enabled": False}}},
        {"permissionMode": "personal"},
        {"permission": {"preset": "regulated"}},
        {"adminPermissions": ["user.create"]},
        {"allowedUserPermissions": ["agent.create"]},
        {"currentPassword": "<当前密码>"},
        {"role": "admin"},
    ):
        params = {**signup, "data": {**signup["data"], **patch}}
        if validator(anonymous).is_valid(params):
            raise ValueError(f"匿名注册错误接受 {patch}")

    for data in ({"name": "名片"}, {**card["data"], "enabled": True}):
        if validator(create).is_valid({**card, "data": data}):
            raise ValueError(f"独立建卡错误接受 {data}")

    user = {"resource": "user", "filter": {"username": "alice"}, "revision": "v1"}
    confirmation = {**user, "currentPassword": "<当前密码>"}
    update = METHODS["Update"]["params"]
    for patch in ({"password": "<新密码>"}, {"enabled": False}):
        check(update, {**confirmation, "patch": patch}, "本人确认")
        check(update, {**user, "patch": patch}, "管理员操作其他账号")
    check(METHODS["Delete"]["params"], {**confirmation, "cascade": True}, "本人注销")
    for data in (
        {**confirmation, "patch": {"displayName": "新名称"}},
        {**confirmation, "patch": {"enabled": True}},
        {**confirmation, "currentPassword": "", "patch": {"password": "<新密码>"}},
        {**user, "patch": {"password": "<新密码>", "currentPassword": "<当前密码>"}},
    ):
        if validator(update).is_valid(data):
            raise ValueError("错误接受不适用、为空或位置错误的 currentPassword")

    query = METHODS["Query"]["params"]
    for resource in ("agent", "user"):
        for text in ("", "   ", "职责"):
            if validator(query).is_valid({"resource": resource, "text": text}):
                raise ValueError(f"{resource} 错误接受 text 字段")
    for field, schema, params in (
        ("data", create, card),
        ("patch", update, {"resource": "profile", "filter": {"name": "名片"}, "revision": "v1"}),
        ("filter", query, {"resource": "profile"}),
    ):
        fields = params.get(field, {})
        check(schema, {**params, field: {**fields, "displayName": "信贷"}}, "名片展示名")
        if validator(schema).is_valid({**params, field: {**fields, "display_name": "信贷"}}):
            raise ValueError(f"{field} 错误接受旧字段 display_name")

    agent_item = {"name": "work", "username": "alice", "description": "工作", "route": None, "revision": "v1"}
    binding = {"purpose": "binding", "agents": ["work"], "accessToken": "<令牌>",
               "sessionExpiresAt": "2026-12-21T14:00:00Z"}
    account = {"username": "alice", "userRevision": "u1", "revision": "v1"}
    check_result("Create", signup, account, "规范账号")
    check_result("CreateSession", {}, binding, "默认业务登录")
    login = METHODS["CreateSession"]["params"]
    check(login, {**credentials, "agents": ["work"]}, "显式登录唯一助手")
    for names in ([], ["work", "lab"], ["work", "work"]):
        if validator(login).is_valid({**credentials, "agents": names}):
            raise ValueError("显式登录只能指定唯一助手")
    key = {"kid": "k1", "publicKey": "MCowBQYDK2VwAyEADB9zI4ekYf9ZviyWCIIKWNMQr0N83qGckXAP1GCj8RY"}
    online = {**agent_item, "route": "r-" + "a" * 32, "keys": [key], "bindingVersion": 1,
              "expiresAt": "2026-12-21T02:01:30Z"}
    skill = {"id": "loan", "name": "信贷", "description": "", "tags": []}
    profile = {"name": "名片", "agent": "work", "username": "alice", "displayName": "信贷",
               "description": "", "skills": [skill], "route": None, "enabled": True, "revision": "v1",
               "visible": True, "semanticOptIn": True}
    search = {"resource": "profile", "text": "信贷"}
    public = {k: profile[k] for k in ("name", "agent", "username", "displayName", "description", "skills")}
    public.update({k: online[k] for k in ("route", "bindingVersion", "keys", "expiresAt")})
    check_result("Query", {"resource": "agent"}, {"items": [online]}, "在线助手")
    check_result("Query", search, {"items": [profile]}, "管理页按技能查询")
    check_result("Query", search, {"items": [public]}, "跨账号按技能查询")
    wrong = [
        ("Query", {"resource": "agent"}, {"items": [agent_item, {**agent_item, "description": "新说明"}]}),
        ("Query", {"resource": "agent", "filter": {"name": "work"}}, {"items": [online], "nextCursor": "c"}),
        ("Query", {"resource": "agent"}, {"items": [{**online, "keys": [key, {**key, "kid": "k2"}]}]}),
        ("Query", {"resource": "profile"}, {"items": [{**profile, "skills": [skill, {**skill, "name": "借款"}]}]}),
        ("Query", search, {"items": [{**profile, "semanticOptIn": False}]}),
        ("Query", search, {"items": [{**public, "skills": []}]}),
        ("CreateSession", {}, {**binding, "agents": ["work", "lab"]}),
        ("CreateSession", {}, {**binding, "sessionExpiresAt": "不是时间"}),
        ("Create", {"resource": "agent"}, {"name": "中文卡名", "revision": "v1"}),
        ("Delete", {"resource": "agent"}, {"name": "中文卡名"}),
        ("Update", {"resource": "profile"}, {"username": "alice", "kid": "k1", "status": "revoked"}),
        ("Query", {"resource": "user"}, {"items": [agent_item]}),
        ("Query", {"resource": "agent", "filter": {"username": "bob"}}, {"items": [agent_item]}),
        ("Create", signup, {**account, "username": "bob"}),
        ("CreateSession", {"purpose": "management"}, binding),
        ("CreateSession", {}, {"purpose": "management"}),
        ("CreateSession", {"agents": ["other"]}, binding),
        ("CloseSession", {"sig": {}}, {"closed": True}),
        ("CloseSession", {}, {"agents": ["work"]}),
        ("CloseSession", {"sig": {}, "agents": ["work"]}, {"agents": ["other"]}),
    ]
    for method, params, result in wrong:
        try:
            check_result(method, params, result, "反例")
        except ValueError:
            continue
        raise ValueError(f"{method} 错误接受 {result}")


def check_field_permissions(presets):
    """按契约核对每个补丁字段的授权，不从示例中的角色猜测服务端身份。"""
    mapping = METHODS["Update"]["permissionByField"]
    expected = {key for key in presets["open"]["adminPermissions"]
                if not key.endswith((".create", ".delete"))}
    if set(mapping) != set(METHODS["Update"]["resultByResource"]):
        raise ValueError("Update 资源与权限映射不一致")
    for branch in SCHEMAS["UpdateParams"]["oneOf"]:
        props = branch["properties"]
        resource = props["resource"]["const"]
        patch = props["patch"]
        if "$ref" in patch:
            patch = SCHEMAS[patch["$ref"].split("/")[-1]]
        fields = mapping[resource]
        if (set(fields) != set(patch["properties"])
                or set(fields.values()) != {k for k in expected if k.startswith(resource + ".")}):
            raise ValueError(f"{resource} 补丁字段与权限不匹配")

    profile = mapping["profile"]
    if (profile["enabled"] != "profile.setEnabled" or profile["visible"] != "profile.setVisibility"
            or any(v != "profile.update" for k, v in profile.items() if k not in {"enabled", "visible"})):
        raise ValueError("名片资料、启停和可见性应独立核权")
    text = (ROOT / "企业场景.md").read_text(encoding="utf-8")
    messages = [json.loads(block[1]) for block in FENCES.finditer(text)]
    requests = {d["id"]: d["params"] for d in messages if d.get("method") in METHODS}
    results = {d["id"]: d for d in messages if "result" in d or "error" in d}
    user = results["E2-01"]["result"]
    second = requests["E2-03"]
    if (second["resource"] != "agent" or second["data"]["username"] != user["username"]
            or second["data"]["userRevision"] != user["userRevision"]
            or second["data"]["name"] == requests["E2-01"]["data"]["agent"]["name"]
            or results["E2-03"]["error"]["data"]["errorCode"] != "FORBIDDEN"):
        raise ValueError("监管模式也应拒绝管理员创建第二个助手")
    before, granted, after = (set(requests[k]["patch"]["permissions"])
                              for k in ("E2-02", "E9-02", "E9-09"))
    needed = {"profile.create"} | {profile[k] for k in requests["E9-05"]["patch"]}
    if (before != after or before != set(presets["regulated"]["defaultUserPermissions"])
            or granted != before | needed or granted - before != {"profile.create", "profile.setEnabled"}
            or requests["E9-04"]["data"].get("visible", False)):
        raise ValueError("企业私有名片样例与授予、收回的权限不一致")


def check_presets():
    """核对设计表与预设定义，不模拟服务端鉴权。"""
    presets = yaml.safe_load((ROOT / "permission-presets.yaml").read_text(encoding="utf-8"))
    guide = (ROOT / "目录与权限.md").read_text(encoding="utf-8")
    own = set(SCHEMAS["Permissions"]["items"]["enum"])
    basic = {"user.update", "profile.update"}
    delegated = basic | {
        "agent.create", "agent.update", "agent.delete",
        "profile.create", "profile.setEnabled", "profile.setVisibility", "profile.delete",
    }
    if own != delegated | {"user.resetPassword", "user.disable", "user.delete", "user.setDefaultAgent", "publicKey.revoke"}:
        raise ValueError("本人权限枚举不完整或混入管理员专属项")
    actions = own | {"user.create", "user.setRole", "user.setPermissions"}
    settings = {"open": True, "regulated": False}
    deployment = yaml.safe_load((ROOT / "center.yaml").read_text(encoding="utf-8"))
    official = yaml.safe_load(
        (ROOT.parent / "deploy/center.production.yaml").read_text(encoding="utf-8")
    )
    if [official["publicUrl"], deployment["publicUrl"]] != [
        server["url"].rstrip("/") + CENTER_PATH for server in SPEC["servers"]
    ]:
        raise ValueError("中心 publicUrl 与 OpenAPI 不一致")
    if any(cfg["permission"] != {"preset": "open"} for cfg in (official, deployment)):
        raise ValueError("新部署样例应使用默认开放模式")
    if set(presets) != set(settings):
        raise ValueError("预设名称与文档不一致")
    check_field_permissions(presets)
    # Markdown 中的 HTML 表头将两套预设各自的四个身份列分组。
    table = ET.fromstring(guide[guide.index("<table>"):guide.index("</table>") + len("</table>")])
    groups, actors = table.findall("./thead/tr")
    roles = ["管理员", "当前用户", "其他用户", "非用户"]
    if (groups[0].get("rowspan") != "2" or groups[0].text != "权限"
            or [(g.text, g.get("colspan")) for g in groups[1:]] != [("开放模式（默认）", "4"), ("监管模式", "4")]
            or [cell.text for cell in actors] != roles * 2):
        raise ValueError("预设分组或身份列顺序不符")
    endpoints = {
        "创建账号": ["Create user"],
        "查询账号资料": ["Query user"],
        "查询 Agent 和名片": ["Query agent", "Query profile"],
        "查验历史公钥": ["Query publicKey"],
    }
    for permission in actions - {"user.create"}:
        resource, action = permission.split(".")
        method = {"create": "Create", "delete": "Delete"}.get(action, "Update")
        endpoints[permission] = [f"{method} {resource}"]
    rows = {}
    for tr in table.findall("./tbody/tr"):
        label, *cells = tr.findall("td")
        key = (label.findtext("code") or label.text or "").strip()
        calls = [code.text for code in label.findall("small/code")]
        if calls != endpoints.get(key):
            raise ValueError(f"{key} 权限与接口不匹配 {calls}")
        for call in calls:
            method, _, resource = call.partition(" ")
            if method not in METHODS or (resource and resource not in METHODS[method]["resultByResource"]):
                raise ValueError(f"{key} 接口未在 OpenAPI 中定义 {call}")
        if key in rows or len(cells) != 8:
            raise ValueError(f"权限行重复或未对齐 {key}")
        values = ["".join(c.itertext()) for c in cells]
        for i, cell in enumerate(cells):
            different = values[i] != values[(i + 4) % 8]
            if different != (cell.find("strong") is not None):
                raise ValueError(f"权限差异标记不符 {key} {roles[i % 4]}")
        rows[key] = values

    for index, (name, signup) in enumerate(settings.items()):
        cfg = presets[name]
        if set(cfg) != {"selfRegistration", "defaultUserPermissions", "allowedUserPermissions", "adminPermissions"}:
            raise ValueError(f"{name} 预设配置项不符")
        if cfg["selfRegistration"] is not signup:
            raise ValueError(f"{name} 注册开关不符")
        defaults = cfg["defaultUserPermissions"]
        check(SCHEMAS["Permissions"], defaults, name)
        allowed = cfg["allowedUserPermissions"]
        check(SCHEMAS["Permissions"], allowed, name)
        if set(defaults) != (own if name == "open" else basic):
            raise ValueError(f"{name} 初始本人权限不符")
        if set(allowed) != (own if name == "open" else delegated):
            raise ValueError(f"{name} 本人可授权范围不符")
        admin = set(cfg["adminPermissions"])
        if len(admin) != len(cfg["adminPermissions"]) or admin != actions:
            raise ValueError(f"{name} 管理员权限重复、缺失或未知")
        if not set(defaults) <= (set(allowed) & admin):
            raise ValueError(f"{name} 默认权限、可授权范围与管理员权限冲突")

        expected = {
            "创建账号": [
                "允许" if "user.create" in admin else "禁止", "禁止", "禁止", "允许" if signup else "禁止",
            ],
            "查询账号资料": ["全组织", "本人", "禁止", "禁止"],
            "查询 Agent 和名片": ["全组织", "本人全部", "公开在线", "禁止"],
            "查验历史公钥": ["全组织", "本人", "须可读", "禁止"],
        }
        for key in actions - {"user.create"}:
            owner = "禁止"
            if key in defaults:
                owner = "默认允许" if "user.setPermissions" in admin else "允许"
            elif key in allowed and key in admin and "user.setPermissions" in admin:
                owner = "默认禁止"
            expected[key] = ["允许" if key in admin else "禁止", owner, "禁止", "禁止"]

        for i in (0, 1):
            expected["agent.create"][i] += "（至多 1 个）"
        if "user.disable" in defaults:
            expected["user.disable"][1] = "仅冻结本人"

        if rows.keys() != expected.keys():
            raise ValueError(f"权限行缺失或未知 {rows.keys() ^ expected.keys()}")
        for key, cells in expected.items():
            if rows[key][4 * index:4 * (index + 1)] != cells:
                raise ValueError(f"{name} 权限行与预设不符 {key}")


def check_self_service():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    docs = [json.loads(m[1]) for m in FENCES.finditer(text)]
    params = {d["id"]: d["params"] for d in docs if d.get("method") in METHODS}
    results = {d["id"]: d for d in docs if "result" in d or "error" in d}
    initial, extra = params["2-01"]["data"]["agent"], params["2-06"]["data"]
    if (params["2-05"]["resource"] != "agent" or params["2-06"]["resource"] != "profile"
            or extra["agent"] != initial["name"] or extra["name"] == initial["profile"]["name"]
            or results["2-05"]["error"]["data"]["errorCode"] != "FORBIDDEN"):
        raise ValueError("第二张名片与第二个助手的用例不符")
    for prev, key in (("2-06", "2-07"), ("2-07", "2-08")):
        if (params[key]["filter"]["name"] != extra["name"]
                or params[key]["revision"] != results[prev]["result"]["revision"]):
            raise ValueError(f"{key} 操作目标或版本不符")
    if "visible" in extra or params["2-07"]["patch"] != {"enabled": True, "visible": True}:
        raise ValueError("第二张名片应先私有，再显式启用并公开")
    account = results["2-09"]["result"]["items"][0]
    if set(account["permissions"]) != set(SCHEMAS["Permissions"]["items"]["enum"]):
        raise ValueError("开放模式默认用户样例授权不全")
    for key in ("2-10", "2-11"):
        req = params[key]
        if (not req.get("currentPassword") or req["revision"] != account["revision"]
                or req["filter"]["username"] != account["username"]):
            raise ValueError(f"{key} 缺少本人确认或目标不匹配")
    if not params["2-11"].get("cascade") or "password" not in params["2-10"]["patch"]:
        raise ValueError("本人改密或含助手的注销示例缺少必要字段")


def check_error_table():
    text = (ROOT / "examples/rpc.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| (-\d+) \| `([A-Z_]+)` \|", text, re.M)
    pairs = {(int(code), name) for code, name in rows}
    error = SCHEMAS["Error"]
    declared = {
        (p["code"]["const"], name)
        for branch in error["oneOf"]
        for p in [branch["properties"]]
        for name in p["data"]["properties"]["errorCode"]["enum"]
    }
    if not pairs or len(pairs) != len(rows) or pairs != declared:
        raise ValueError("错误码表含重复项或与 OpenAPI 不一致")
    schema = validator(error)
    for code in {value for value, _ in pairs}:
        for _, name in pairs:
            msg = {"code": code, "message": "示例", "data": {"errorCode": name}}
            if schema.is_valid(msg) != ((code, name) in pairs):
                raise ValueError(f"错误码组合校验不符 {code} {name}")


if __name__ == "__main__":
    for name in ("openapi.yaml", "center.yaml", "permission-presets.yaml"):
        if (ROOT / name).read_text(encoding="utf-8") != (ROOT.parent / name).read_text(encoding="utf-8"):
            raise ValueError(f"中心发布副本与设计不一致 {name}")
    check_boundaries()
    check_transport()
    check_presets()
    check_error_table()
    paths = [*ROOT.glob("*.md"), *ROOT.glob("examples/*.md")]
    pairs = sum(check_document(path) for path in sorted(paths))
    check_self_service()
    if not pairs:
        raise ValueError("未找到组织中心 JSON-RPC 样例")
    print(f"{pairs} 组组织中心请求和响应通过，权限表与两套预设一致，转发接口、3 份帧和契约边界检查通过。")
