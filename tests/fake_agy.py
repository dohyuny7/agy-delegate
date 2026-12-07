#!/usr/bin/env python3
"""Stand-in for the agy CLI, driven by environment variables.

FAKE_AGY              scenario: ok (default), timeout, timeout-then-garbage, denied, empty,
                      garbage, hang, hang-child (needs FAKE_CHILD_MARK)
FAKE_USAGE_BREAK      if this file exists, `usage` prints garbage
FAKE_QUOTA            percent printed by `usage` for both Gemini lines (default 90)
FAKE_AGY_LOG          file to which each call appends {"argv": [...], "cwd": "..."}
FAKE_AGY_SCRIPT       Python file exec'd in the working folder, to simulate agy editing files
FAKE_AGY_RESPONSE_LEN make the response that many "x" characters
"""
import json
import os
import sys
import time


def main():
    argv = sys.argv[1:]
    log = os.environ.get("FAKE_AGY_LOG")
    if log:
        with open(log, "a") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd(),
                                "git_env": sorted(k for k in os.environ if k.startswith("GIT_"))}) + "\n")

    if argv[:1] == ["usage"]:
        if os.path.exists(os.environ.get("FAKE_USAGE_BREAK", "")):
            print("usage is broken")
            return 0
        q = os.environ.get("FAKE_QUOTA", "90")
        print(f"Gemini Models\tWeekly Limit Remaining\t{q}%\t2026-12-14T08:20:58Z")
        print(f"Gemini Models\tFive Hour Limit Remaining\t{q}%\t2026-12-07T13:20:58Z")
        print("Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z")
        print("Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z")
        return 0

    scenario = os.environ.get("FAKE_AGY", "ok")
    if scenario == "hang-child":  # a grandchild that outlives a plain kill of this process
        import subprocess
        subprocess.Popen([sys.executable, "-c", "import time,sys; time.sleep(2); open(sys.argv[1],'w').write('alive')",
                          os.environ["FAKE_CHILD_MARK"]])
    if scenario in ("hang", "hang-child"):
        time.sleep(600)
    if scenario == "timeout-then-garbage" and "--conversation" in argv:
        print("not json")
        return 0
    if scenario == "garbage":
        print("not json")
        return 0

    n = os.environ.get("FAKE_AGY_RESPONSE_LEN")
    ok = {"conversation_id": "c1", "status": "SUCCESS",
          "response": "x" * int(n) if n else "fake done",
          "usage": {"total_tokens": 123}}

    if scenario in ("timeout", "timeout-then-garbage"):
        if "--conversation" not in argv:
            print(json.dumps({"conversation_id": "c1", "status": "ERROR", "response": "partial",
                              "finished_reason": "print_timeout", "error": "print timeout"}))
            return 3
        ok["response"] = "Half done.\nETA 5 minutes."
    elif scenario == "denied":
        ok.update(response="", denied_actions=[{"action": "command"}])
    elif scenario == "empty":
        ok["response"] = ""
    else:
        script = os.environ.get("FAKE_AGY_SCRIPT")
        if script:
            with open(script) as f:
                exec(f.read(), {})

    print(json.dumps(ok))
    return 0


if __name__ == "__main__":
    sys.exit(main())
