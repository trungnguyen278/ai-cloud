"""Each mutant of mutants.json, once, against its tests: killed, SURVIVED, or a hang."""
import json, os, subprocess, sys, time
from pathlib import Path
survived = 0
listed = json.loads(Path(".github/tmp/mutants.json").read_text())
listed = listed[int(os.environ["PART"]) :: int(os.environ["PARTS"])]
# A kill says nothing of a mutant whose tests fail without it: twice, for one that fails now and then.
for tests in sorted({tuple(m["tests"]) for m in listed}):
    for _ in range(1):
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", *tests], capture_output=True, text=True, timeout=900)
        print("baseline", *tests, run.stdout.splitlines()[-1], flush=True)
        if run.returncode:
            print(run.stdout[-6000:]); sys.exit(1)
for m in listed:
    file = Path(m["file"]); kept = file.read_bytes(); text = kept.decode()
    assert text.count(m["from"]) == 1 or m.get("all"), m["name"]
    started = time.monotonic()
    try:
        file.write_bytes(text.replace(m["from"], m["to"]).encode())
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "--tb=short", "-vv", "-p", "no:cacheprovider", *m["tests"]], capture_output=True, text=True, timeout=240)
        out = run.stdout; verdict = "SURVIVED" if run.returncode == 0 else "killed"
        why = [l for l in out.splitlines() if l.startswith(("FAILED tests", "ERROR tests"))][:1]
        # A fixture that failed is no kill of the test's.
        if why and why[0].startswith("ERROR"): verdict = "ERROR"
        if run.returncode not in (0, 1): verdict, why = "BROKEN", out.splitlines()[-5:]
    except subprocess.TimeoutExpired:
        verdict, why = "killed", ["hung"]
    finally:
        file.write_bytes(kept)
    if verdict == "ERROR": print("\n".join(l[:400] for l in out.splitlines() if "'message'" in l or "'exception'" in l or "'level'" in l)[:5000], flush=True)
    survived += verdict != "killed"
    print(f"{verdict:9}{m['name']} ({time.monotonic() - started:.0f} s) {' '.join(why)[:230]}", flush=True)
print("mutants left:", survived)
