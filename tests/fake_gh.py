#!/usr/bin/env python3
"""Stand-in for `gh` (the GitHub CLI) used by the tests.

Env:
  FAKE_GH_LOG       file to append each invocation's argv (JSON) to
  FAKE_GH_FAIL      when set, print an error to stderr and exit 1
  FAKE_GH_SLEEP     seconds to sleep before answering (the timeout test)
  FAKE_GH_VIEW      JSON file printed by `pr view` (and updated by `pr merge`)
  FAKE_GH_MERGE_CMD shell command `pr merge` runs (e.g. to merge in the bare origin)
  FAKE_GH_QUEUE     when set, `pr merge` leaves the state in the view file unchanged
"""

import json
import os
import subprocess
import sys
import time


def main():
    args = sys.argv[1:]
    log = os.environ.get("FAKE_GH_LOG")
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps(args) + "\n")
    sleep = os.environ.get("FAKE_GH_SLEEP")
    if sleep:
        time.sleep(float(sleep))
    if os.environ.get("FAKE_GH_FAIL"):
        print("error: could not create pull request", file=sys.stderr)
        return 1
    if args[:2] == ["pr", "create"]:
        print("https://github.com/example/repo/pull/1")
        return 0
    if args[:2] == ["pr", "view"]:
        path = os.environ.get("FAKE_GH_VIEW")
        if not path:
            print("{}")
            return 0
        with open(path) as fh:
            sys.stdout.write(fh.read())
        return 0
    if args[:2] == ["pr", "merge"]:
        command = os.environ.get("FAKE_GH_MERGE_CMD")
        if command:
            code = subprocess.run(command, shell=True).returncode
            if code != 0:
                print(f"error: merge command exited {code}", file=sys.stderr)
                return code
        if not os.environ.get("FAKE_GH_QUEUE"):
            path = os.environ.get("FAKE_GH_VIEW")
            if path:
                with open(path) as fh:
                    data = json.load(fh)
                data["state"] = "MERGED"
                with open(path, "w") as fh:
                    json.dump(data, fh, indent=2)
                    fh.write("\n")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
