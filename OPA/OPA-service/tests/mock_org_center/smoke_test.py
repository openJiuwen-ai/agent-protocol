"""Exercise the local mock of the legacy organization center HTTP contract."""

import secrets
from pathlib import Path

import httpx
import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

DEFAULT_URL = "http://127.0.0.1:9081"
SPEC = Path(__file__).with_name("openapi.yaml")
SESSIONS = "/opa/v1/sessions"
MEMBERS = "/opa/v1/members"
CARD = "/opa/v1/me/card"
BINDINGS = "/opa/v1/me/bindings"
LEASE = "/opa/v1/leases/{username}/{bindingVersion}"
AGENTS = "/ard/v1/agents"
SEARCH = "/ard/v1/search"


class CheckFailed(Exception):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


class Suite:
    def __init__(self, client):
        self.client = client
        self.spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
        self.covered = set()
        self.failed = 0

    def resolve(self, entry):
        if "$ref" in entry:
            section, name = entry["$ref"].removeprefix("#/components/").split("/")
            return self.spec["components"][section][name]
        return entry

    def request(self, method, path, status, *, url=None, **kwargs):
        label = f"{method} {path}"
        self.covered.add((method.lower(), path))
        try:
            response = self.client.request(method, url or path, **kwargs)
            require(response.status_code == status,
                    f"expected HTTP {status}, got {response.status_code}")
            contract = self.resolve(
                self.spec["paths"][path][method.lower()]["responses"][str(status)]
            )
            for name, header in contract.get("headers", {}).items():
                if self.resolve(header).get("required"):
                    require(bool(response.headers.get(name)), f"missing {name} header")
            schema = contract.get("content", {}).get("application/json", {}).get("schema")
            data = None
            if schema is not None:
                content_type = response.headers.get("content-type", "").split(";")[0].strip()
                require(content_type.lower() == "application/json", "expected application/json")
                data = response.json()
                Draft202012Validator(
                    {"components": self.spec["components"], "allOf": [schema]}
                ).validate(data)
            elif status == 204:
                require(not response.content, "expected an empty response body")
        except ValidationError as exc:
            location = ".".join(map(str, exc.absolute_path)) or "(root)"
            self.record_failure(label, f"schema validation failed at {location} ({exc.validator})")
        except httpx.HTTPError as exc:
            self.record_failure(label, type(exc).__name__)
        except ValueError:
            self.record_failure(label, "invalid JSON")
        except CheckFailed as exc:
            self.record_failure(label, str(exc))
        else:
            print(f"PASS {label} -> {status}")
            return data
        return None

    def record_failure(self, label, message):
        self.failed += 1
        print(f"FAIL {label} - {message}")

    def anonymous(self, probe):
        self.request("GET", AGENTS, 200, params={"filter": f"displayName = '{probe}'"})
        self.request("POST", SEARCH, 200, json={"query": {"text": probe}})
        self.request("POST", SESSIONS, 400, json={"username": probe, "password": ""})
        for method, path, body in (
            ("POST", MEMBERS, {"agentCard": {"name": probe}, "initialPassword": secrets.token_urlsafe(24)}),
            ("GET", CARD, None),
            ("PATCH", CARD, {"revision": "probe", "description": probe}),
            ("POST", BINDINGS, binding_request()),
            ("PUT", LEASE, {"seq": 2}),
            ("DELETE", LEASE, None),
        ):
            self.request(method, path, 401, json=body,
                         url=lease_url(probe, 1) if path == LEASE else None,
                         headers={"Idempotency-Key": probe} if path == BINDINGS else None)

    def run(self):
        probe = "api-smoke-" + secrets.token_hex(8)
        self.anonymous(probe)
        operations = {
            (method, path)
            for path, entry in self.spec["paths"].items()
            for method in entry
            if method in {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
        }
        for method, path in sorted(operations - self.covered):
            self.record_failure("coverage", f"missing {method.upper()} {path}")
        print(f"{len(operations & self.covered)}/{len(operations)} operations attempted, "
              f"{self.failed} failures")
        return int(bool(self.failed))


def lease_url(username, version):
    return LEASE.format(username=username, bindingVersion=version)


def binding_request():
    return {
        "supportedInterfaces": [
            {"url": "https://gateway.example.invalid/a2a",
             "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "messagePublicKey": "MCowBQYDK2VwAyEAm09ffd1RWvw7SYSNyWIyEXNMxlcsyVHM44EDRwygKms",
    }


def main():
    with httpx.Client(
        base_url=DEFAULT_URL,
        timeout=10,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        return Suite(client).run()


if __name__ == "__main__":
    raise SystemExit(main())
