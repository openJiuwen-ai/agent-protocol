"""Playwright smoke test for a disposable local HTTPS OPA Center.

Run with Python 3.11+, Playwright Chromium and cryptography. The supplied
certificate pins the test server only. Use a fresh, isolated database.
"""

import argparse
import base64
import hashlib
from pathlib import Path
import secrets
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def spki_pin(cert):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization as ser

    key = x509.load_pem_x509_certificate(cert.read_bytes()).public_key()
    der = key.public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")


def exercise(url, username, password, pin, preset):
    opened = preset == "open"
    origin = urlsplit(url)
    if (origin.hostname not in ("localhost", "127.0.0.1") or origin.scheme != "https"
            or origin.username or origin.path or origin.query or origin.fragment):
        raise ValueError("A disposable local HTTPS origin is required")
    employee = "ui-" + secrets.token_hex(5)
    pwd = secrets.token_urlsafe(20)
    work = employee + "-work"
    name = employee + " 的风控名片"
    errors = []

    def button(scope, text):
        scope.get_by_role("button", name=text, exact=True).click()

    def field(page, key):
        return page.locator('#fields [name="' + key + '"]')

    def save(page):
        page.locator("#save").click()
        expect(page.locator("#dialog")).not_to_be_visible()
        expect(page.locator("#status")).to_be_visible()

    def row(page, text):
        return page.locator("#items article").filter(has_text=text)

    def open_page(context, route):
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        response = page.goto(url + "/#/" + route)
        assert response.url == url + "/opa/v1/center/"
        assert response.headers["cache-control"] == "no-store"
        return page

    def login(context, route, user, secret):
        page = open_page(context, route)
        page.get_by_label("账号", exact=True).fill(user)
        page.get_by_label("密码", exact=True).fill(secret)
        button(page, "登录")
        expect(page.locator("#identity")).to_contain_text(user.lower())
        [cookie] = [c for c in context.cookies() if c["name"] == "opa_session"]
        assert cookie["path"] == "/opa/v1/center" and cookie["secure"] and cookie["httpOnly"] and cookie["sameSite"] == "Strict"
        assert "opa_session=" not in page.evaluate("document.cookie")
        return page

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin])
        try:
            # Upgrade from 0.1.0 leaves an HttpOnly cookie on the root path.
            restored = browser.new_context()
            restored.add_cookies([{"name": "opa_session", "url": url + "/",
                                   "value": "legacy-session", "httpOnly": True,
                                   "sameSite": "Lax", "secure": True}])
            admin = login(restored, "admin", username, password)
            context = browser.new_context(viewport={"width": 390, "height": 760})
            visitor = open_page(context, "me")
            expect(visitor.locator("#login")).to_be_visible()
            if opened:
                button(visitor, "注册账号")
                creator = visitor
                expect(field(visitor, "agent")).to_have_attribute("placeholder", "例如 a-sun-lan")
                expect(field(visitor, "name")).to_have_attribute("placeholder", "例如 孙岚的信贷秘书")
                expect(field(visitor, "description")).to_have_accessible_description("写清服务对象和业务范围，方便他人搜索")
                expect(field(visitor, "description")).to_have_value("")
                assert visitor.evaluate("document.querySelector('dialog').scrollWidth <= window.innerWidth")
            else:
                expect(visitor.locator("#register")).not_to_be_visible()
                admin.locator("#new-user").click()
                creator = admin
            field(creator, "username").fill(employee.upper())
            field(creator, "password").fill(pwd)
            if opened:
                expect(field(creator, "agent")).to_have_value("a-" + employee)
                expect(field(creator, "profile.create")).to_have_count(0)
            else:
                field(admin, "withAgent").check()
                field(admin, "withProfile").check()
                expect(field(admin, "user.resetPassword")).to_have_count(0)
                expect(field(admin, "profile.create")).not_to_be_checked()
            field(creator, "agent").fill(work)
            field(creator, "name").fill(name)
            field(creator, "profileTitle").fill(name)
            field(creator, "description").fill("负责北京海淀区信贷业务")
            with creator.expect_request(lambda r: r.method == "POST" and r.post_data_json["method"] == "Create") as created:
                save(creator)
            request = created.value
            params = request.post_data_json["params"]
            assert params["resource"] == "user" and "permissions" not in params["data"]
            assert params["data"]["agent"]["profile"]["displayName"] == name
            assert ("opa_session=" in request.all_headers().get("cookie", "")) != opened
            expect(creator.locator("#status")).to_contain_text(("已注册 " if opened else "已创建 ") + employee)
            assert not context.cookies()
            visitor.close()
            admin.locator("#term").fill(employee)
            button(admin, "查找")
            account = row(admin, employee)
            expect(account).to_be_visible()
            expect(account).to_contain_text("至多 1 个助手")
            expect(account.get_by_role("button", name="添加助手")).to_have_count(0)
            button(account, "编辑")
            expect(field(admin, "defaultAgent")).to_have_count(0)
            button(admin, "取消")
            button(account, "查看助手")
            button(row(admin, work), "编辑")
            field(admin, "agentDescription").fill("测试助手")
            save(admin)
            expect(row(admin, work)).to_contain_text("测试助手")

            staff = login(context, "me", employee.upper(), pwd)
            expect(staff.locator("#admin")).not_to_be_visible()
            expect(staff.locator("#register")).not_to_be_visible()
            # Reload identity from the HttpOnly cookie even with a misleading local hint.
            staff.evaluate("localStorage.setItem('opa.management.username', 'wrong-user')")
            staff.reload()
            expect(staff.locator("#identity")).to_have_text(employee)
            expect(row(staff, name)).to_be_visible()
            if not opened:
                button(row(staff, name), "编辑")
                expect(field(staff, "enabled")).to_be_disabled()
                expect(field(staff, "visible")).to_be_disabled()
                button(staff, "取消")
                button(staff, "账号")
                button(row(staff, employee), "编辑")
                expect(field(staff, "password")).to_have_count(0)
                expect(field(staff, "enabled")).to_have_count(0)
                button(staff, "取消")
                button(admin, "账号")
                admin.locator("#term").fill(employee)
                button(admin, "查找")
                button(account, "编辑")
                field(admin, "profile.create").check()
                field(admin, "profile.setEnabled").check()
                save(admin)
                button(account, "查看助手")
                staff.reload()
                expect(row(staff, name)).to_be_visible()
            # Publish a fixture connection from a separate business session.
            # The page itself always uses the management cookie.
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives import serialization as ser
            public = Ed25519PrivateKey.generate().public_key().public_bytes(
                ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
            encoded = base64.urlsafe_b64encode(public).decode().rstrip("=")
            route = "r-" + secrets.token_hex(16)
            kid = staff.evaluate("""async ([username, password, route, publicKey]) => {
                async function call(method, params, token) {
                    const headers = {"Content-Type":"application/json"};
                    if (token) headers.Authorization = "Bearer " + token;
                    const r = await fetch("/opa/v1/center", {
                       method:"POST",credentials:"omit",headers,
                       body:JSON.stringify({jsonrpc:"2.0", id:crypto.randomUUID(), method, params})});
                    return (await r.json()).result;
                }
                const {accessToken} = await call("CreateSession", {username,password});
                return (await call("ReportHeartbeat", {seq:1,route,publicKeys:[publicKey]}, accessToken)).kids[0];
            }""", [employee, pwd, route, encoded])
            button(staff, "助手")
            button(row(staff, work), "绑定与公钥")
            expect(staff.locator("#fields")).to_contain_text(encoded)
            expect(staff.locator("#fields")).to_contain_text(route)
            expect(staff.get_by_role("button", name="撤销公钥")).to_have_count(int(opened))
            assert staff.evaluate("document.querySelector('dialog').scrollWidth <= window.innerWidth")
            button(staff, "取消")
            staff.get_by_role("link", name="查找名片").click()
            expect(staff.locator("#mode")).to_have_value("text")
            staff.locator("#term").fill("负责北京海淀区信贷业务")
            button(staff, "查找")
            button(row(staff, name), "查看名片")
            expect(staff.locator("#fields")).to_contain_text("负责北京海淀区信贷业务")
            button(staff, "取消")
            staff.get_by_role("link", name="我的资料").click()
            # The list still shows the pre-login state. Opening details must re-read it.
            button(row(admin, work), "绑定与公钥")
            expect(admin.locator("#fields")).to_contain_text(encoded)
            if opened:
                button(admin, "取消")
                button(staff, "助手")
                button(row(staff, work), "绑定与公钥")
                owner = staff
            else:
                owner = admin
            button(owner, "撤销公钥")
            field(owner, "confirm").fill(kid)
            save(owner)
            expect(owner.locator("#status")).to_contain_text("已撤销公钥")
            expect(row(owner, work)).to_contain_text("离线")
            if opened:
                button(staff, "名片")
            button(row(admin, work), "绑定与公钥")
            field(admin, "kid").fill(kid)
            button(admin, "查验授权")
            expect(admin.locator("#fields")).to_contain_text("已撤销")
            button(admin, "取消")
            stale = open_page(context, "me")
            button(row(stale, name), "编辑")
            button(row(staff, name), "编辑")
            field(staff, "description").fill("组织会议并跟踪项目")
            if opened:
                field(staff, "visible").uncheck()
                expect(staff.locator("#fields")).to_contain_text("最后一张启用且公开")
            else:
                expect(field(staff, "visible")).to_be_disabled()
            field(staff, "availability").select_option("away")
            field(staff, "unreachableHint").fill("请留言")
            button(staff, "添加技能")
            field(staff, "skill-name").fill("风险分析")
            field(staff, "skill-id").fill("risk")
            field(staff, "skill-description").fill("评估授信风险")
            button(staff, "＋ 添加标签")
            field(staff, "skill-tags").fill("信贷,风控")
            staff.get_by_text("示例与输入输出格式", exact=True).click()
            for key, title, content in [
                ("examples", "示例", "一笔贷款\n两个担保方"),
                ("inputModes", "输入格式", "text/plain"),
                ("outputModes", "输出格式", "application/json"),
            ]:
                button(staff, "＋ 添加" + title)
                field(staff, "skill-" + key).fill(content)
            button(staff, "添加技能")
            field(staff, "skill-name").last.fill("临时技能")
            field(staff, "skill-id").last.fill("risk")
            staff.locator("#save").click()
            expect(staff.locator("#issue")).to_contain_text("重复")
            button(staff.locator(".skill-entry").last, "移除技能")
            with staff.expect_request(lambda r: r.method == "POST" and r.post_data_json["method"] == "Update") as updated:
                save(staff)
            patch = updated.value.post_data_json["params"]["patch"]
            assert ("visible" in patch) == opened and "enabled" not in patch
            if opened:
                expect(row(staff, name)).to_contain_text("仅本人")
            field(stale, "description").fill("过期草稿")
            stale.locator("#save").click()
            expect(stale.locator("#issue")).to_contain_text("重新读取")
            button(stale, "重新读取")
            expect(field(stale, "description")).to_have_value("组织会议并跟踪项目")
            expect(field(stale, "unreachableHint")).to_have_value("请留言")
            expect(stale.locator(".skill-entry")).to_have_count(1)
            for key, content in [
                ("id", "risk"), ("name", "风险分析"), ("description", "评估授信风险"),
                ("tags", "信贷,风控"), ("examples", "一笔贷款\n两个担保方"),
                ("inputModes", "text/plain"), ("outputModes", "application/json"),
            ]:
                expect(field(stale, "skill-" + key)).to_have_value(content)
            field(stale, "description").fill("组织会议并跟踪项目进度")
            with stale.expect_request(lambda r: r.method == "POST" and r.post_data_json["method"] == "Update") as sent:
                save(stale)
            assert "skills" not in sent.value.post_data_json["params"]["patch"]
            stale.close()

            button(staff, "助手")
            button(row(staff, work), "添加名片")
            profile = employee + " <b>内部</b>"
            field(staff, "name").fill(profile)
            with staff.expect_request(lambda r: r.method == "POST" and r.post_data_json["method"] == "Create") as created:
                save(staff)
            if not opened:
                assert "visible" not in created.value.post_data_json["params"]["data"]
            button(row(staff, work), "查看名片")
            expect(row(staff, profile)).to_contain_text("仅本人")
            expect(row(staff, profile)).to_contain_text("已停用")
            expect(staff.locator("#items b")).to_have_count(0)
            button(row(staff, profile), "编辑")
            field(staff, "enabled").check()
            save(staff)
            expect(row(staff, profile)).to_contain_text("离线")
            assert staff.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            # Seed seven more profiles using this same employee session, so
            # pagination runs against an authenticated snapshot of nine rows.
            for i in range(7):
                response = staff.evaluate("""async payload => {
                    const result = await fetch("/opa/v1/center", {
                        method: "POST", credentials: "same-origin",
                        headers: {"Content-Type": "application/json"},
                        body: JSON.stringify(payload)
                    });
                    return result.json();
                }""", {
                    "jsonrpc": "2.0", "id": "seed-" + str(i), "method": "Create",
                    "params": {"resource": "profile", "data": {"name": employee + str(i), "agent": work}},
                })
                assert "result" in response, response.get("error")
            button(staff, "重置")
            expect(staff.locator("#items article")).to_have_count(8)
            button(staff, "下一页")
            expect(staff.locator("#items article")).to_have_count(1)
            button(staff, "上一页")
            expect(staff.locator("#items article")).to_have_count(8)

            # Hold a draft across permission withdrawal. The old page must
            # not bypass the live authorization check at submission time.
            button(staff, "助手")
            button(row(staff, work), "添加名片")
            field(staff, "name").fill(employee + "-stale")
            button(admin, "账号")
            admin.locator("#term").fill(employee)
            button(admin, "查找")
            button(account, "编辑")
            field(admin, "profile.create").uncheck()
            field(admin, "profile.update").uncheck()
            if opened:
                field(admin, "profile.setVisibility").uncheck()
            save(admin)
            staff.locator("#save").click()
            expect(staff.locator("#status")).to_contain_text("权限")
            expect(staff.locator("#dialog")).not_to_be_visible()
            expect(row(staff, work)).to_be_visible()
            expect(staff.get_by_role("button", name="添加名片")).to_have_count(0)

            # Only profile.setEnabled remains among the card edit grants.
            button(staff, "名片")
            staff.locator("#mode").select_option("name")
            staff.locator("#term").fill(profile)
            button(staff, "查找")
            button(row(staff, profile), "编辑")
            expect(field(staff, "description")).to_be_disabled()
            expect(field(staff, "visible")).to_be_disabled()
            field(staff, "enabled").uncheck()
            with staff.expect_request(lambda r: r.method == "POST" and r.post_data_json["method"] == "Update") as updated:
                save(staff)
            assert updated.value.post_data_json["params"]["patch"] == {"enabled": False}
            button(admin, "刷新")

            # A reset invalidates the old HttpOnly credential. The same
            # browser can log in again without clearing site data manually.
            replacement = secrets.token_urlsafe(20)
            button(account, "编辑")
            field(admin, "password").fill(replacement)
            save(admin)
            button(staff, "刷新")
            expect(staff.locator("#login")).to_be_visible()
            assert not any(c["name"] == "opa_session" for c in context.cookies())
            staff.get_by_label("账号", exact=True).fill(employee)
            staff.get_by_label("密码", exact=True).fill(replacement)
            button(staff, "登录")
            expect(staff.locator("#identity")).to_contain_text(employee)
            button(staff, "退出")
            expect(staff.locator("#login")).to_be_visible()
            assert not any(c["name"] == "opa_session" for c in context.cookies())
            if opened:
                staff.close()
                staff = login(context, "me", employee, replacement)
                button(staff, "账号")
                button(row(staff, employee), "编辑")
                expect(field(staff, "role")).to_have_count(0)
                expect(field(staff, "user.delete")).to_have_count(0)
                changed = secrets.token_urlsafe(20)
                field(staff, "password").fill(changed)
                field(staff, "currentPassword").fill(replacement)
                with staff.expect_request(lambda r: r.method == "POST" and r.post_data_json["method"] == "Update") as updated:
                    save(staff)
                update = updated.value.post_data_json["params"]
                assert update["patch"] == {"password": changed} and update["currentPassword"] == replacement
                expect(staff.locator("#login")).to_be_visible()
                staff.close()
                staff = login(context, "me", employee, changed)
                button(staff, "账号")
                button(row(staff, employee), "编辑")
                field(staff, "enabled").uncheck()
                field(staff, "currentPassword").fill(changed)
                save(staff)
                expect(staff.locator("#status")).to_contain_text("账号已冻结")
                button(admin, "刷新")
                expect(account).to_contain_text("已冻结")
                button(account, "编辑")
                field(admin, "enabled").check()
                expect(field(admin, "currentPassword")).to_have_count(0)
                save(admin)
                staff.close()
                owner = login(context, "me", employee, changed)
                button(owner, "账号")
            else:
                owner = admin
            button(row(owner, employee), "注销")
            expect(owner.locator(".descendants li")).to_have_count(10)
            expect(owner.locator("#fields")).to_contain_text(employee + "6")
            if opened:
                # A descendant added after confirmation invalidates the account
                # revision. The next attempt must reload the entire scope.
                button(account, "查看助手")
                button(row(admin, work), "添加名片")
                extra = employee + "-new"
                field(admin, "name").fill(extra)
                save(admin)
                button(admin, "账号")
                admin.locator("#term").fill(employee)
                button(admin, "查找")
                field(owner, "currentPassword").fill(changed)
                field(owner, "confirm").fill(employee)
                field(owner, "cascade").check()
                owner.locator("#save").click()
                expect(owner.locator("#issue")).to_contain_text("重新读取")
                button(owner, "重新读取")
                expect(owner.locator(".descendants li")).to_have_count(11)
                expect(owner.locator("#fields")).to_contain_text(extra)
                expect(field(owner, "cascade")).not_to_be_checked()
                field(owner, "currentPassword").fill(changed)
            else:
                expect(field(owner, "currentPassword")).to_have_count(0)
            field(owner, "confirm").fill("wrong")
            owner.locator("#save").click()
            expect(owner.locator("#issue")).to_contain_text("不一致")
            field(owner, "confirm").fill(employee)
            owner.locator("#save").click()
            expect(owner.locator("#issue")).to_contain_text("下级")
            field(owner, "cascade").check()
            save(owner)
            if opened:
                expect(owner.locator("#login")).to_be_visible()
                button(admin, "刷新")
            expect(account).to_have_count(0)
            expect(admin.locator("#items")).to_contain_text("没有匹配")
            assert not errors, errors
        finally:
            browser.close()
    print(f"PASS {preset}: enrollment, session, key history, discovery, field permissions, conflicts, pagination and account lifecycle")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--preset", choices=["open", "regulated"], default="open")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password-file", required=True, type=Path)
    parser.add_argument("--cert", required=True, type=Path)
    args = parser.parse_args()
    exercise(args.url.rstrip("/"), args.username, args.password_file.read_text(encoding="utf-8").rstrip("\r\n"),
             spki_pin(args.cert), args.preset)
