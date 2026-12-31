"""Bundle the service subset of the repository schemas for offline installs."""
import json
import re

import yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def schema():
    selected = {}

    def include(path, prefix, pending):
        definitions = yaml.safe_load((ROOT / path).read_text("utf8"))["components"]["schemas"]
        while pending:
            key = pending.pop()
            name = prefix + key
            if name in selected:
                continue
            body = json.dumps(definitions[key])
            pending.extend(re.findall(r"#/components/schemas/(\w+)", body))
            selected[name] = json.loads(body.replace("#/components/schemas/", "#/$defs/" + prefix))

    include("OPA-center/docs/openapi.yaml", "Registry", [
        method + suffix for method in ("CreateSession", "ReportHeartbeat", "Query", "CloseSession")
        for suffix in ("Params", "Result")])

    messages = json.loads((ROOT / "OPA-service/schemas/opa-message-v2.schema.json").read_text("utf8"))["$defs"]
    pending = ["Message", "ReceiptEvent", "SyncAuthToken", "MessageEvent", "TaskPage", "RelayFrame"]
    while pending:
        key = pending.pop()
        if key in selected:
            continue
        selected[key] = messages[key]
        pending.extend(re.findall(r"#/\$defs/(\w+)", json.dumps(messages[key])))

    frame = json.loads((ROOT / "OPA-relay/docs/frame.schema.json").read_text("utf8"))
    # Keep the transport schema independent of internal tool/ledger representations.
    selected["OPA3Frame"] = {k: v for k, v in frame.items() if k not in ("$schema", "$defs")}
    selected.update({"OPA3" + k: v for k, v in frame["$defs"].items()})
    for key, body in selected.items():
        if key.startswith("OPA3"):
            selected[key] = json.loads(json.dumps(body).replace("#/$defs/", "#/$defs/OPA3"))
    tools = (ROOT / "OPA-service/schemas/opa-tools.schema.json").read_text("utf8")
    selected.update(json.loads(tools.replace("opa-message-v2.schema.json#", "#"))["$defs"])
    return {"$defs": selected}


if __name__ == "__main__":
    target = ROOT / "OPA-service/src/opa_service/core/contracts.json"
    target.write_text(json.dumps(schema(), ensure_ascii=False, indent=2) + "\n", "utf8")
