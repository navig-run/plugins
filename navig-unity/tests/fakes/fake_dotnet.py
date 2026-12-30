"""A stand-in for `dotnet`. Writes a .trx so the harness has real counters to read."""
import os
import sys

if "--version" in sys.argv:
    print("8.0.999")
    sys.exit(0)
mode = os.environ.get("FAKE_DOTNET_MODE", "ok")
total, failed = {"zero": (0, 0), "fail": (5, 1)}.get(mode, (5, 0))
if mode == "compile":
    print("Model.cs(3,1): error CS0246: The type or namespace name 'Nope' could not be found")
    sys.exit(1)
out = sys.argv[sys.argv.index("--results-directory") + 1]
os.makedirs(out, exist_ok=True)
results = "".join(
    f'<UnitTestResult testName="T{i}" outcome="{"Failed" if i < failed else "Passed"}">'
    + ("<Output><ErrorInfo><Message>boom</Message></ErrorInfo></Output>" if i < failed else "") + "</UnitTestResult>"
    for i in range(total))
with open(os.path.join(out, "core.trx"), "w", encoding="utf-8") as handle:
    handle.write('<?xml version="1.0"?><TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                 f'<Results>{results}</Results><ResultSummary><Counters total="{total}" passed="{total - failed}" failed="{failed}"/></ResultSummary></TestRun>')
sys.exit(1 if failed else 0)
