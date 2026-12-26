"""ue_run_tests 테스트용 가짜 에디터. 행동은 환경 변수 FAKE_EDITOR(JSON)로 지정."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = dict(arg.lstrip("-").partition("=")[::2] for arg in sys.argv[1:] if arg.startswith("-"))
plan = json.loads(os.environ["FAKE_EDITOR"])
shared = Path(plan["shared"])
name = args["InstanceName"]
behavior = plan.get(name, "ok")
log = Path(args["abslog"])

with (shared / f"{name}.pids").open("a", encoding="utf-8") as file:
    file.write(f"{os.getpid()}\n")
starts = len((shared / f"{name}.pids").read_text(encoding="utf-8").split())


def say(text: str) -> None:
    with log.open("a", encoding="utf-8") as file:
        file.write(text + "\n")


def sleep_forever() -> None:
    time.sleep(120)


if behavior == "die_always" or (behavior == "die_once" and starts == 1):
    sys.exit(7)
if behavior == "never_ready":
    sleep_forever()
if behavior == "child":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (shared / "child.pid").write_text(str(child.pid), encoding="utf-8")

if name != "controller":
    (shared / f"{name}.ready").write_text(str(os.getpid()), encoding="utf-8")
    say("Engine is initialized. Leaving FEngineLoop::Init()")
    if behavior == "die_running":
        while not (shared / "running").exists():
            time.sleep(0.02)
        sys.exit(9)
    sleep_forever()

say("controller running")
(shared / "running").touch()
if behavior == "hang":
    sleep_forever()
if behavior == "endless":
    while True:
        say("tick")
        time.sleep(0.05)
if behavior == "wait_workers":
    sleep_forever()
if behavior == "no_report":
    sys.exit(3)

joined = {"controller": os.getpid()}
for path in shared.glob("*.ready"):
    joined[path.stem] = int(path.read_text(encoding="utf-8"))
for missing in plan.get("missing", []):
    joined.pop(missing)
guids = sorted(joined)
count = plan.get("tests", 8)
states = ["Success"] * count
if behavior == "test_fail":
    states[0] = "Fail"
report = {
    "devices": [{"instance": guid, "instanceName": f"HOST-{joined[guid]}"} for guid in guids],
    "tests": [
        {"fullTestPath": f"T.{i}", "state": state, "deviceInstance": [guids[i % len(guids)]]}
        for i, state in enumerate(states)
    ],
}
results = Path(args["ReportExportPath"])
(results / "index.json").write_text(json.dumps(report), encoding="utf-8-sig")
say("done")
sys.exit(255 if behavior == "test_fail" else 0)
