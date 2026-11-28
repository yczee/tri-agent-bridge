"""Check the complete bridge import graph, Python ledger writers and sidecar HTTP methods."""
import argparse
import ast
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
LEVELS = {
    "__init__": 0, "config": 0, "wire_reserve": 1, "event_spool": 2,
    "antigravity_target": 3, "codex_target": 3, "dsh_client": 3,
    "send_to_antigravity": 4, "send_from_antigravity": 4, "send_to_dsh": 4, "cli_manage": 4,
}

def name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return name(node.value) + "." + node.attr
    return ""

def check_module(path, source):
    tree = ast.parse(source)
    aliases, ledger = {}, set()
    errors = []
    level = LEVELS.get(path.stem, -1)
    if level < 0:
        errors.append((1, "undeclared module layer"))
    def check_import(node, module):
        parts = module.split(".")
        if parts[0] == "bridge" and len(parts) > 1:
            if LEVELS.get(parts[1], 99) >= level:
                errors.append((node.lineno, "illegal layer dependency on " + module))
        elif parts[0] not in sys.stdlib_module_names and parts[0] not in ("bridge","__future__"):
            errors.append((node.lineno, "non-stdlib or unresolved import " + module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name] = item.name
                check_import(node, item.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level:
                if node.level != 1:
                    errors.append((node.lineno, "import escapes bridge"))
                mod = "bridge." + mod if mod else "bridge"
            for item in node.names:
                qualified = mod + "." + item.name
                aliases[item.asname or item.name] = qualified
                check_import(node, qualified if mod == "bridge" else mod)
                if item.name == "NamedTemporaryFile":
                    errors.append((node.lineno, "forbidden temporary file helper"))

    def references(expr, names):
        return any(isinstance(n,ast.Constant) and isinstance(n.value,str) and "events.jsonl" in n.value
                   or isinstance(n,ast.Name) and n.id in names for n in ast.walk(expr))
    assigns = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign,ast.AnnAssign)) and n.value is not None]
    for _ in range(len(assigns)+1):
        before = len(ledger)
        for n in assigns:
            if references(n.value,ledger):
                targets = n.targets if isinstance(n,ast.Assign) else [n.target]
                ledger.update(t.id for t in targets if isinstance(t,ast.Name))
        if len(ledger) == before:
            break
    for n in ast.walk(tree):
        if not isinstance(n,ast.Call):
            continue
        target = name(n.func)
        key, _, tail = target.partition(".")
        resolved = aliases.get(key,key) + ("." + tail if tail else "")
        op = resolved.rsplit(".",1)[-1]
        if op == "NamedTemporaryFile":
            errors.append((n.lineno, "forbidden temporary file helper"))
        if resolved in {"__import__", "importlib.import_module"}:
            if n.args and isinstance(n.args[0],ast.Constant) and isinstance(n.args[0].value,str):
                check_import(n,n.args[0].value)
            else:
                errors.append((n.lineno,"unresolved dynamic import"))
        if not references(n, ledger):
            continue
        if op in {"write","write_bytes","write_text","writelines","replace","rename","atomic_write_json","touch","unlink","copy","copy2","copyfile","move"}:
            errors.append((n.lineno, "Python ledger mutation"))
        if op == "open":
            mode = next((kw.value for kw in n.keywords if kw.arg == "mode"),None)
            modes = list(n.args) + ([mode] if mode else [])
            if resolved == "os.open" or any(isinstance(m,ast.Constant) and isinstance(m.value,str)
                   and re.fullmatch(r"[waxrbt+]+",m.value) and re.search(r"[wax+]",m.value) for m in modes):
                errors.append((n.lineno, "Python opens ledger for writing"))
    return sorted(set(errors))

def check_sidecar(source):
    errors = []
    for rx in (r"\.\s*(?:post|put|patch|delete)\s*\(", r"\.\s*api\s*\([^;]*?['\x22](?:POST|PUT|PATCH|DELETE)['\x22]",r"""(?:req|request)\.method\s*={2,3}\s*['"](POST|PUT|PATCH|DELETE)['"]"""):
        for hit in re.finditer(rx,source,re.I):
            errors.append((source.count("\n",0,hit.start())+1,"sidecar mutation route"))
    return errors

def check(root):
    issues = []
    for path in sorted((root/"bridge").rglob("*.py")):
        try:
            hits = check_module(path,path.read_text("utf-8-sig"))
        except SyntaxError as exc:
            hits = [(exc.lineno,exc.msg)]
        issues.extend((path.relative_to(root),n,msg) for n,msg in hits)
    sidecar = root/"sidecar"/"main.mjs"
    issues.extend((sidecar.relative_to(root),n,msg) for n,msg in check_sidecar(sidecar.read_text("utf8")))
    return issues

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root",nargs="?",type=Path,default=ROOT)
    issues = check(parser.parse_args().root.resolve())
    for path,line,reason in issues:
        print(f"{path}:{line}: {reason}")
    print(f"Architecture violations: {len(issues)}")
    sys.exit(bool(issues))
