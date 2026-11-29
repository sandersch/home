#!/usr/bin/env python3
"""Validate every PrometheusRule manifest in infrastructure/monitoring with promtool check rules."""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

import yaml

root = Path(__file__).resolve().parents[2]
monitoring_dir = root / "infrastructure/monitoring"

rule_docs = []
for path in sorted(monitoring_dir.rglob("*.yaml")):
    for index, doc in enumerate(yaml.safe_load_all(path.read_text())):
        if isinstance(doc, dict) and doc.get("kind") == "PrometheusRule":
            groups = doc.get("spec", {}).get("groups", [])
            if not groups:
                print(f"ERROR: {path.relative_to(root)}[{index}] has no rule groups", file=sys.stderr)
                sys.exit(1)
            rule_docs.append((path.relative_to(root).as_posix(), groups))

if not rule_docs:
    print("ERROR: no PrometheusRule manifests found under infrastructure/monitoring", file=sys.stderr)
    sys.exit(1)

promtool = shlex.split(os.environ.get("PROMTOOL", "promtool"))
with tempfile.TemporaryDirectory(prefix="all-alert-rules-") as directory:
    work = Path(directory)
    work.chmod(0o755)  # Allow the unprivileged promtool container to read fixtures.
    rendered = []
    total_rules = 0
    for idx, (rel, groups) in enumerate(rule_docs):
        out = work / f"{idx:02d}-{Path(rel).name}"
        out.write_text(yaml.safe_dump({"groups": groups}))
        rendered.append(str(out))
        total_rules += sum(len(group.get("rules", [])) for group in groups)
    subprocess.run(promtool + ["check", "rules", *rendered], check=True)
    print(f"promtool check rules passed ({len(rule_docs)} PrometheusRule manifests, {total_rules} rules)")
