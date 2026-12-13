#!/usr/bin/env python3
"""Deterministic fake `codex` for harness tests.

Scenarios are controlled by environment variables so tests never spend tokens:
  STUB_IMPL_SCENARIOS   comma-separated per implementation attempt
  STUB_REVIEW_SCENARIOS comma-separated per review attempt
  STUB_LOGIN            output of `codex login status`
  STUB_LOG              JSONL invocation log
  STUB_COUNTER_DIR      counters for per-attempt scenario selection
  STUB_GH_LOG           JSONL log for the fake `gh`
"""

import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

USAGE = {
    "input_tokens": 1000,
    "cached_input_tokens": 400,
    "cache_write_input_tokens": 0,
    "output_tokens": 120,
    "reasoning_output_tokens": 0,
}


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def bump(kind):
    root = Path(os.environ.get("STUB_COUNTER_DIR", "/tmp/codex-stub-counter"))
    root.mkdir(parents=True, exist_ok=True)
    path = root / kind
    value = 0
    if path.exists():
        try:
            value = int(path.read_text().strip() or "0")
        except ValueError:
            value = 0
    value += 1
    path.write_text(str(value))
    return value


def cumulative_usage(thread_id):
    """Simulate Codex resume: turn.completed usage is the thread running total."""
    root = Path(os.environ.get("STUB_COUNTER_DIR", "/tmp/codex-stub-counter")) / "usage"
    root.mkdir(parents=True, exist_ok=True)
    path = root / hashlib.sha256(thread_id.encode()).hexdigest()
    base = {key: 0 for key in USAGE}
    if path.exists():
        try:
            base = json.loads(path.read_text())
        except json.JSONDecodeError:
            base = {key: 0 for key in USAGE}
    updated = {key: int(base.get(key) or 0) + int(USAGE.get(key) or 0) for key in USAGE}
    path.write_text(json.dumps(updated))
    return updated


def scenario(env_var, kind, default="success"):
    items = [part for part in os.environ.get(env_var, default).split(",") if part]
    if not items:
        items = [default]
    index = bump(kind) - 1
    return items[min(index, len(items) - 1)]


def catalog():
    override = os.environ.get("STUB_CATALOG")
    if override:
        return Path(override).read_text(encoding="utf-8")
    return json.dumps(
        {
            "models": [
                {
                    "slug": "stub-fast",
                    "description": "Fast coding model",
                    "visibility": "list",
                    "supported_in_api": True,
                    "context_window": 100000,
                    "default_reasoning_level": "high",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "xhigh"},
                    ],
                },
                {
                    "slug": "stub-hidden",
                    "description": "Hidden coding model",
                    "visibility": "hide",
                    "supported_in_api": True,
                    "context_window": 200000,
                },
                {
                    "slug": "stub-noapi",
                    "description": "Coding model without API support",
                    "visibility": "list",
                    "supported_in_api": False,
                    "context_window": 300000,
                },
            ]
        },
        ensure_ascii=False,
    )


def log_invocation(payload):
    path = os.environ.get("STUB_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def parse_args(argv):
    if not argv or argv[0] != "exec":
        return None
    idx = 1
    resume = False
    if idx < len(argv) and argv[idx] == "resume":
        resume = True
        idx += 1

    model = None
    sandbox = None
    schema = None
    session_id = None
    config = []

    def consume_flags():
        nonlocal idx, model, sandbox, schema, session_id, config
        while idx < len(argv) and argv[idx].startswith("-"):
            flag = argv[idx]
            idx += 1
            if flag in ("-c", "--config") and idx < len(argv):
                config.append(argv[idx])
                idx += 1
            elif flag in ("--model", "--sandbox", "--output-schema") and idx < len(argv):
                value = argv[idx]
                idx += 1
                if flag == "--model":
                    model = value
                elif flag == "--sandbox":
                    sandbox = value
                else:
                    schema = value
        if resume and session_id is None and idx < len(argv) and not argv[idx].startswith("--"):
            session_id = argv[idx]
            idx += 1

    consume_flags()
    if resume:
        consume_flags()
    prompt = argv[idx] if idx < len(argv) else ""
    return {
        "resume": resume,
        "session_id": session_id,
        "model": model,
        "sandbox": sandbox,
        "schema": schema,
        "prompt": prompt,
        "config": config,
    }


def is_review(prompt):
    return "independent reviewer" in prompt.lower()


def main():
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("codex-stub 0.172.0")
        return 0
    if argv[:1] == ["login"] and "status" in argv:
        print(os.environ.get("STUB_LOGIN", "Logged in using ChatGPT"))
        return 0
    if argv[:1] == ["debug"] and "models" in argv:
        print(catalog())
        return 0
    if argv[:1] == ["gh"]:
        log_path = os.environ.get("STUB_GH_LOG")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"argv": argv} ) + "\n")
        if argv[:2] == ["auth", "status"]:
            print("ok")
            return 0
        if argv[:2] == ["pr", "create"]:
            print("https://github.com/example/repo/pull/42")
            return 0
        if argv[:2] == ["pr", "list"]:
            print("")
            return 0
        print("stub gh: unsupported", file=sys.stderr)
        return 1

    parsed = parse_args(argv)
    if parsed is None:
        print("stub codex: unsupported arguments", file=sys.stderr)
        return 2

    session_id = parsed.get("session_id")
    review = is_review(parsed["prompt"])
    kind = "review" if review else "impl"
    scenario_name = scenario(
        "STUB_REVIEW_SCENARIOS" if review else "STUB_IMPL_SCENARIOS",
        kind,
        "approve" if review else "success",
    )

    log_invocation(
        {
            "argv": argv,
            "cwd": os.getcwd(),
            "model": parsed["model"],
            "sandbox": parsed["sandbox"],
            "resume": parsed["resume"],
            "session_id": parsed["session_id"],
            "kind": kind,
            "scenario": scenario_name,
            "config": parsed.get("config", []),
        }
    )

    thread_id = parsed["session_id"] or str(uuid.uuid4())
    usage = cumulative_usage(thread_id) if parsed["resume"] and session_id else USAGE
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})

    if review:
        if scenario_name == "slow_review":
            time.sleep(5)
            text = json.dumps({"verdict": "approve", "findings": []})
        elif scenario_name == "tamper_then_reject":
            if bump("tamper_gate") == 1:
                Path("tampered.txt").write_text("unreviewed change\n", encoding="utf-8")
                text = json.dumps({"verdict": "approve", "findings": []})
            else:
                text = json.dumps(
                    {
                        "verdict": "reject",
                        "findings": [
                            {
                                "severity": "blocking",
                                "file": "tampered.txt",
                                "issue": "stubbed rejection after tamper",
                                "suggestion": "do not ship unreviewed changes",
                            }
                        ],
                    }
                )
        elif scenario_name == "invalid":
            text = "This is not JSON."
        elif scenario_name == "reject":
            text = json.dumps(
                {
                    "verdict": "reject",
                    "findings": [
                        {
                            "severity": "blocking",
                            "file": "impl.txt",
                            "issue": "stubbed review rejection",
                            "suggestion": "fix the stubbed issue",
                        }
                    ],
                }
            )
        else:
            text = json.dumps({"verdict": "approve", "findings": []})
        emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": text}})
        # Audit/regression fixture: approve, then modify the worktree after the
        # harness staged/reviewed the diff. Current harness must detect this.
        if scenario_name == "approve_tamper":
            Path("tampered.txt").write_text("unreviewed change\n", encoding="utf-8")
        elif scenario_name == "tamper_once" and bump("tamper") == 1:
            Path("tampered.txt").write_text("unreviewed change\n", encoding="utf-8")
        emit({"type": "turn.completed", "usage": usage})
        return 0

    if scenario_name in ("timeout", "long"):
        # Harness should kill the process group before this returns.
        time.sleep(120)
        return 0

    if scenario_name == "slow":
        # Longer than a max_total_seconds budget, shorter than attempt timeout.
        time.sleep(3)

    if scenario_name == "model_unsupported":
        message = "The 'stub-fast' model is not supported when using Codex with a ChatGPT account."
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        return 1

    if scenario_name == "rate_limited":
        message = "ERROR: 429 rate limit exceeded for model stub-fast"
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        return 1

    if scenario_name == "auth_required":
        message = "Not logged in. Run `codex login` to sign in."
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        return 1

    if scenario_name == "test_fail":
        Path("impl.txt").write_text("bad\n", encoding="utf-8")
    elif scenario_name == "no_changes":
        pass
    elif scenario_name == "success_append":
        Path("impl2.txt").write_text("ok2\n", encoding="utf-8")
    elif scenario_name == "escape":
        Path("impl.txt").write_text("ok\n", encoding="utf-8")
        Path("../escaped.txt").write_text("escaped outside worktree\n", encoding="utf-8")
    else:
        Path("impl.txt").write_text("ok\n", encoding="utf-8")

    emit(
        {
            "type": "item.completed",
            "item": {
                "id": "item_0",
                "type": "agent_message",
                "text": f"Implemented {scenario_name}.",
            },
        }
    )
    emit(
        {
            "type": "item.started",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "true",
                "aggregated_output": "",
                "exit_code": None,
                "status": "in_progress",
            },
        }
    )
    emit(
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "true",
                "aggregated_output": "",
                "exit_code": 0,
                "status": "completed",
            },
        }
    )
    emit(
        {
            "type": "item.completed",
            "item": {
                "id": "item_2",
                "type": "agent_message",
                "text": f"Done with {scenario_name}.",
            },
        }
    )
    emit({"type": "turn.completed", "usage": usage})
    return 0


if __name__ == "__main__":
    sys.exit(main())