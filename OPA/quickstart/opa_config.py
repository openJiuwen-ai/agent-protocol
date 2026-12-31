"""Configuration for a single personal Web instance."""
from hashlib import sha256
import json
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit
from zipfile import ZipFile, BadZipFile

CONFIG = Path(__file__).resolve().parent / "config"
# DER fingerprint published in OPA-center/deploy/README.md.
TEST_CA = "fd082944a62647c68822817a6cfed6b0251027f9ce8c31ead1d16139d56c5e70"


def export_ca(archive, output):
    try:
        with ZipFile(archive) as bundle:
            with bundle.open("config/trust/opa-ioa-ca.crt") as stream:
                pem = stream.read(65537)
        if len(pem) > 65536:
            raise ValueError("Oversized certificate")
        der = ssl.PEM_cert_to_DER_cert(pem.decode("ascii").strip())
    except (KeyError, BadZipFile, ValueError) as exc:
        raise ValueError("Cannot read the OPA test CA from this ZIP") from exc
    if sha256(der).hexdigest() != TEST_CA:
        raise ValueError("Unexpected opa-ioa.com CA fingerprint")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as stream:
        stream.write(ssl.DER_cert_to_PEM_cert(der).encode("ascii"))
    print(f"{output.resolve()}\nSHA-256 (DER): {TEST_CA}")


def read_config(name, fields, optional=()):
    path = CONFIG / name
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or set(data).difference(fields, optional):
        raise ValueError(f"Unexpected configuration in {path}. See the example file.")
    for key in fields:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise ValueError(f"Invalid or missing {key} in {path}")
        data[key] = value.strip()
    return data


def endpoint(value, scheme, *, local=False):
    url = urlsplit(value)
    allowed = url.scheme == scheme or (local and url.scheme == "http" and
                                       url.hostname in ("localhost", "127.0.0.1", "::1"))
    if (not allowed or not url.hostname or url.port == 0 or url.username is not None
            or url.query or url.fragment or "\\" in value or any(c.isspace() for c in value)):
        raise ValueError(f"Expected a {scheme} URL without credentials, query or fragment")
    return url.hostname


def model_config():
    data = read_config("model.json", ("API_BASE", "MODEL_NAME", "MODEL_PROVIDER", "API_KEY"))
    if data:
        endpoint(data["API_BASE"], "https", local=True)
        if any(v.startswith("replace-with-") for v in data.values()):
            raise ValueError("Replace the placeholders in model.json")
    return data


def server_config():
    data = read_config("server.json", ("organization", "organization_center_url", "relay_url"), ("ca_file",))
    if not data:
        return None
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*",
                        data["organization"]):
        raise ValueError("Expected an organization domain without scheme or port")
    center = endpoint(data["organization_center_url"], "https")
    relay = endpoint(data["relay_url"], "wss")
    path = data.pop("ca_file", None)
    if path is None:
        if {center, relay} != {"opa-ioa.com"}:
            raise ValueError("Supply ca_file for a custom Center or Relay")
        return data, None
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Expected ca_file to be a PEM path or null")
    pem = (CONFIG / path).read_text(encoding="ascii")
    if "PRIVATE KEY" in pem or not ssl.create_default_context(cadata=pem).get_ca_certs():
        raise ValueError("Expected public PEM CA certificates only")
    return data, pem.encode("ascii")


def configure_server(home, selection):
    if selection is None:
        return
    data, ca = selection
    gateway = home / "instance/gateway"
    path = gateway / "settings.json"
    settings = json.loads(path.read_bytes())
    app = settings["gateway"]["opa_local_integration"]
    app["organization"] = data["organization"]
    app["organization_center_url"] = data["organization_center_url"]
    app["send"]["relay_url"] = data["relay_url"]
    # launch.py reads the instance copy. Leave the signed bundle untouched.
    if ca:
        (gateway / "resources/trust/opa-ioa-ca.crt").write_bytes(ca)
    path.write_text(json.dumps(settings, indent=2), encoding="utf8")
