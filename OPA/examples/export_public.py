"""Export reviewed generic templates only. No traversal of private per-user copies."""
from argparse import ArgumentParser
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
SHARED = ["policy.yaml", "workspace/workspace.yaml"]
MEETING = ["workspace/playbooks/meeting-owner.md", "workspace/playbooks/meeting-secretary.md",
           "workspace/tools/calendar/main.js", "workspace/tools/calendar/tool.yaml"]
FORBIDDEN = re.compile(r"林悦|陈峰|孙岚|许言|周航|海淀支行|hd(?:linyue|chenfeng|sunlan)|"
                       r"回访企业客户|复核风险报告|核对授信材料|/Users/|/private/|BEGIN .*PRIVATE KEY|"
                       r"(?:password|api[_-]?key|access[_-]?token|secret)\s*[:=]|"
                       r"@(?!example\.invalid\b)[a-z0-9.-]+\.[a-z]{2,}", re.I)


def approved():
    yield "README.md"
    for case, roles, files in (("meeting", ["alice","bob","carol"], MEETING),
                                ("budget-qa", ["alice","bob"], ["workspace/materials/budget-2026.md"])):
        yield case + "/README.md"
        for role in roles:
            for leaf in SHARED + files:
                yield "/".join([case, role, leaf])


def collect(root=HERE):
    import yaml
    files = {}
    for name in approved():
        path = root / name
        if path.resolve(strict=True) != path or path.stat().st_nlink != 1 or path.stat().st_size > 65536:
            raise ValueError("Unsafe input " + name)
        data = path.read_bytes()
        text = data.decode("utf-8")
        if FORBIDDEN.search(text):
            raise ValueError("Private material in " + name)
        if name.endswith("/policy.yaml"):
            doc = yaml.safe_load(text)
            case, role, _ = name.split("/")
            targets = (["bob","carol"] if case == "meeting" else ["bob"]) if role=="alice" else ["alice"]
            profiles = doc["profiles"]
            if (list(profiles) != [case] or
                    [(r["agent"],r["card"],r["to"]) for r in doc["send"]] !=
                    [(role+"-agent",other+"-card",other+"-agent") for other in targets] or
                    [r["to"] for r in profiles[case]["reply"]] !=
                    [t+"-agent/jiuwen@example.invalid" for t in targets]):
                raise ValueError("Expected template identities " + name)
        files[name] = data
    return files


def export(path):
    files = collect()
    with ZipFile(path, "x", ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr("examples/" + name, data)
    with ZipFile(path) as archive:
        assert not archive.testzip() and len(archive.namelist()) == len(files)
    print(len(files), "reviewable template files")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    export(parser.parse_args().output)
