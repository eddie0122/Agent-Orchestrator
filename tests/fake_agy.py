#!/usr/bin/env python3
"""Stand-in for Google's official `agy` CLI used by the tests.

Supports `agy models`, `agy login --status` and `agy -p` with stream-json event lines.
The commit job commits work.txt; an implement job appends the model slug to work.txt and
writes its report; a review job writes review-N.md.

Env:
  FAKE_AGY_FAIL       comma-separated slugs that fail (error result event, exit 1)
  FAKE_AGY_NOREPORT   comma-separated slugs that exit 0 without writing the report
  FAKE_AGY_REVIEW     comma-separated verdicts for review jobs, by round (default "approved")
  FAKE_AGY_NOREVIEW   comma-separated slugs that exit 0 without writing the review
  FAKE_AGY_LOGIN_FAIL set to make `agy login --status` exit 1
  FAKE_AGY_ARGS_LOG   file to append each invocation's argv (JSON) to
"""

import json
import os
import re
import subprocess
import sys
import uuid

MODELS = ("gemini-4-neon-high            Gemini Neon (High)\n"
          "gemini-4-neon-low             Gemini Neon (Low)\n"
          "gemini-4-neon-medium          Gemini Neon (Medium)\n")


def emit(event):
    print(json.dumps(event), flush=True)


def result(conv, text, status="SUCCESS", error=None, usage=None):
    body = {"conversation_id": conv, "status": status, "response": text, "num_turns": 1,
            "usage": usage or {"input_tokens": 100, "output_tokens": 10,
                               "thinking_tokens": 5, "cache_read_tokens": 20,
                               "total_tokens": 110}}
    if error:
        body["error"] = error
    emit({"event": "result", "result": body})


def tool_step(conv, index, name, params, output="ok", error=None, usage=None):
    info = {"name": name, "parameters": params, "output": output}
    if error:
        info["error"] = {"type": "tool_error", "message": error}
    step = {"conversation_id": conv, "step_index": index, "state": "DONE",
            "step_type": "tool", "tool_name": name, "duration_seconds": 0.07,
            "tool_info": info}
    if usage:
        step["usage"] = usage
    emit({"event": "step_update", "step_update": step})


def main():
    args = sys.argv[1:]
    if os.environ.get("FAKE_AGY_ARGS_LOG"):
        with open(os.environ["FAKE_AGY_ARGS_LOG"], "a") as fh:
            fh.write(json.dumps(args) + "\n")
    if args == ["models"]:
        sys.stdout.write(MODELS)
        return 0
    if args[:2] == ["login", "--status"]:
        return 1 if os.environ.get("FAKE_AGY_LOGIN_FAIL") else 0
    if "-p" not in args:
        return 0

    slug = args[args.index("--model") + 1]
    conv = args[args.index("--conversation") + 1] if "--conversation" in args else str(uuid.uuid4())
    prompt = args[args.index("-p") + 1]
    step_usage = {"input_tokens": 10, "output_tokens": 1}

    emit({"event": "init", "conversation_id": conv,
          "init": {"cwd": os.getcwd(), "tools": ["run_command"],
                   "permission_mode": "accept-edits"}})
    if slug in os.environ.get("FAKE_AGY_FAIL", "").split(","):
        result(conv, "", status="ERROR", error=f"{slug} unavailable", usage={})
        return 1

    if "Your only job is to create one git commit" in prompt:
        tool_step(conv, 1, "run_command", {"CommandLine": "git add work.txt"},
                  usage=step_usage)
        subprocess.run(["git", "add", "work.txt"], check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-q", "-m", "feat: fake work"], check=True)
        result(conv, "committed")
        return 0

    if "Write your review to:" in prompt:
        if slug in os.environ.get("FAKE_AGY_NOREVIEW", "").split(","):
            result(conv, "done")
            return 0
        review_file = re.search(r"Write your review to: (\S+)", prompt).group(1)
        rnd = int(re.search(r"review-(\d+)\.md", review_file).group(1))
        verdicts = os.environ.get("FAKE_AGY_REVIEW", "").split(",")
        verdict = (verdicts[rnd - 1].strip()
                   if rnd - 1 < len(verdicts) and verdicts[rnd - 1].strip() else "approved")
        with open(review_file, "w") as fh:
            fh.write(f"---\nverdict: {verdict}\nround: {rnd}\n---\n"
                     f"## Assessment\nby {slug}\n## Required changes\n1. more\n")
        tool_step(conv, 1, "write_file", {"Path": os.path.abspath(review_file)},
                  usage=step_usage)
        result(conv, "done")
        return 0

    with open("work.txt", "a") as fh:
        fh.write(f"{slug}\n")
    tool_step(conv, 1, "write_file", {"Path": os.path.abspath("work.txt")},
              usage=step_usage)
    if slug not in os.environ.get("FAKE_AGY_NOREPORT", "").split(","):
        report = re.search(r"Write your report to: (\S+)", prompt).group(1)
        rnd = re.search(r"round: (\d+)", prompt).group(1)
        with open(report, "w") as fh:
            fh.write(f"---\ntask: x\nround: {rnd}\nstatus: done\n---\n## Summary\nby {slug}\n")
        tool_step(conv, 2, "write_file", {"Path": os.path.abspath(report)},
                  usage=step_usage)
    result(conv, "done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
